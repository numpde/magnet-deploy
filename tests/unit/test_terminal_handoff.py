"""Exercise terminal handoff through the shared client and contained Unix IPC."""

import asyncio
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import unittest
import tempfile
from unittest.mock import AsyncMock, Mock, patch

from provider_core.delivery_client import DeliveryClient, DeliveryEndpoint, DeliveryUnavailable
from provider_core.attempt_record import TerminalOperation
from provider_core.delivery_ipc import DeliveryInbox
from provider_core.delivery_store import DeliveryConflict, DeliveryOutcome, DeliveryQueue, QueueLimits

from magnet_provider.attempt_outcome import (
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.analysis_lane_control import TerminalRetryCutoff
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import render_provider_event
from magnet_provider.run_outcome import (
    FatalRunError,
    TerminalHandoffAccepted,
    is_authoritative_terminal_outcome,
    is_terminal_delivery_uncertainty,
)
from magnet_provider.terminal_handoff import TerminalHandoff


ATTEMPT = "execution_attempt:sha256:" + "2" * 64
KEY = "magnet-provider.v1:" + "a" * 64
JOB = "job:handoff-fixture"
ORIGIN = "https://api.example.test"
PROVIDER = "provider:handoff-fixture"


def commands():
    return (
        prepare_attempt_complete(
            execution_attempt_ref=ATTEMPT,
            result_schema_id="test.result.v1",
            canonical_result=canonical_json_bytes({"fixture": True}),
        ),
        prepare_attempt_fail(
            execution_attempt_ref=ATTEMPT,
            failure_code="model_output_invalid",
            failure_message="The fixture result could not be interpreted.",
        ),
    )


def reply(command, operation):
    return SimpleNamespace(status=200, body=canonical_json_bytes({
        "api_origin": ORIGIN, "provider_ref": PROVIDER, "job_ref": JOB,
        "execution_attempt_ref": ATTEMPT, "operation": operation,
        "body_sha256": "sha256:" + sha256(command.canonical_body).hexdigest(),
    }))


class TerminalHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_inbox_recovers_and_deduplicates_after_lost_ack(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        (root / "ipc").mkdir(mode=0o700)
        (root / "state").mkdir(mode=0o700)
        queue = DeliveryQueue(root / "state", limits=QueueLimits(1, 4096, 1, 4096))
        self.addCleanup(queue.close)
        endpoint = DeliveryEndpoint(ORIGIN, PROVIDER, root / "ipc/api.sock")
        accepted = Mock()
        inbox = DeliveryInbox(
            queue, (endpoint,), request_seconds=1,
            on_accepted=accepted, on_failure=Mock(),
            binding_status=lambda endpoint: {"state": "inbox_only"},
        )
        self.addAsyncCleanup(inbox.close)
        client = DeliveryClient(endpoint, exchange_seconds=1, retirement_seconds=0.2)
        handoff = TerminalHandoff(client)
        self.addAsyncCleanup(handoff.retire)
        command = commands()[0]
        expected = DeliveryOutcome(
            ORIGIN, PROVIDER, JOB, ATTEMPT, TerminalOperation.COMPLETE,
            command.canonical_body,
        )
        respond = inbox._respond
        dropped = False

        async def lose_first_ack(connection, writer, status, document):
            nonlocal dropped
            if not dropped and status == 200 and document == expected.acceptance():
                self.assertEqual(queue.next_pending(ORIGIN, PROVIDER), expected)
                dropped = True
                writer.close()
                await writer.wait_closed()
                return
            await respond(connection, writer, status, document)

        waits = 0

        async def retry():
            nonlocal waits
            waits += 1
            self.assertTrue(handoff.admission_paused)
            self.assertTrue(client.retirement_confirmed)
            if waits == 1:
                self.assertEqual(len(queue.inventory(ORIGIN, PROVIDER)), 0)
                await inbox.start()
            else:
                self.assertEqual(waits, 2)
                self.assertTrue(dropped)
                self.assertEqual(len(queue.inventory(ORIGIN, PROVIDER)), 1)
                self.assertEqual(queue.next_pending(ORIGIN, PROVIDER), expected)
            return True

        with patch.object(inbox, "_respond", side_effect=lose_first_ack):
            outcome = await asyncio.wait_for(handoff.submit(
                command, job_ref=JOB, provider_attempt_key=KEY,
                wait_before_retry=retry,
            ), timeout=5)
        self.assertIs(type(outcome), TerminalHandoffAccepted)
        self.assertFalse(is_authoritative_terminal_outcome(outcome))
        self.assertFalse(handoff.admission_paused)
        self.assertEqual(waits, 2)
        self.assertEqual(accepted.call_count, 2)
        self.assertEqual(len(queue.inventory(ORIGIN, PROVIDER)), 1)
        self.assertEqual(queue.next_pending(ORIGIN, PROVIDER), expected)
        self.assertFalse(inbox.failed.is_set())

    def setUp(self):
        self.client = DeliveryClient(
            DeliveryEndpoint(ORIGIN, PROVIDER, Path("/run/delivery/api.sock"), 65531),
            exchange_seconds=2, retirement_seconds=1,
        )
        self.handoff = TerminalHandoff(self.client)

    async def submit(self, command, wait):
        return await self.handoff.submit(
            command, job_ref=JOB, provider_attempt_key=KEY, wait_before_retry=wait,
        )

    async def test_exact_complete_and_fail_acknowledge_handoff_without_api_receipt(self):
        for command, operation in zip(commands(), ("complete", "fail")):
            with self.subTest(operation=operation):
                wait = AsyncMock()
                with patch.object(self.client._transport, "exchange", new_callable=AsyncMock) as exchange:
                    exchange.return_value = reply(command, operation)
                    outcome = await self.submit(command, wait)
                request = exchange.await_args.args[0]
                self.assertEqual(request.content, command.canonical_body)
                self.assertEqual(request.headers["NMR-Job-Ref"], JOB)
                self.assertEqual(request.headers["NMR-Provider-Ref"], PROVIDER)
                self.assertEqual(request.headers["NMR-API-Origin"], ORIGIN)
                self.assertEqual(request.url.path, f"/submit/{operation}/{ATTEMPT}")
                self.assertIs(type(outcome), TerminalHandoffAccepted)
                self.assertEqual(outcome.terminal_command_sha256, "sha256:" + sha256(command.canonical_body).hexdigest())
                self.assertFalse(is_authoritative_terminal_outcome(outcome))
                wait.assert_not_awaited()

    async def test_full_and_unavailable_retry_identical_body_until_acceptance(self):
        command = commands()[0]
        wait = AsyncMock(return_value=True)
        with patch.object(self.client._transport, "exchange", new_callable=AsyncMock) as exchange:
            exchange.side_effect = (
                SimpleNamespace(status=429), SimpleNamespace(status=503),
                reply(command, "complete"),
            )
            outcome = await self.submit(command, wait)
        self.assertIs(type(outcome), TerminalHandoffAccepted)
        self.assertEqual(wait.await_count, 2)
        self.assertEqual([call.args[0].content for call in exchange.await_args_list], [command.canonical_body] * 3)

    async def test_stop_before_acceptance_preserves_uncertainty_without_switching_command(self):
        command = commands()[1]
        with patch.object(self.client._transport, "exchange", new_callable=AsyncMock) as exchange:
            exchange.return_value = SimpleNamespace(status=503)
            outcome = await self.submit(command, AsyncMock(return_value=False))
        self.assertTrue(is_terminal_delivery_uncertainty(outcome))
        self.assertEqual(outcome.execution_attempt_ref, ATTEMPT)
        self.assertEqual(outcome.terminal_command_sha256, "sha256:" + sha256(command.canonical_body).hexdigest())
        self.assertEqual(exchange.await_count, 1)

    async def test_retry_cutoff_reports_unresolved_intake_without_replacing_control_failure(self):
        cutoff = TerminalRetryCutoff("private-wait-message")
        command = commands()[0]
        with patch.object(self.client._transport, "exchange", new_callable=AsyncMock) as exchange:
            exchange.return_value = SimpleNamespace(status=503)
            with patch.object(ProviderEventLogging, "emit") as emit:
                with self.assertRaises(TerminalRetryCutoff) as raised:
                    await self.submit(command, AsyncMock(side_effect=cutoff))
        self.assertIs(raised.exception, cutoff)
        self.assertEqual(exchange.await_count, 1)
        self.assertTrue(self.handoff.admission_paused)
        event = emit.call_args.args[0]
        self.assertEqual(event.EVENT_CODE, "terminal_handoff_failed")
        self.assertEqual(event.execution_attempt_ref, ATTEMPT)
        self.assertEqual(event.terminal_command_sha256, "sha256:" + sha256(command.canonical_body).hexdigest())
        rendered = render_provider_event(event)
        self.assertIn('"status": 503', rendered)
        self.assertNotIn("private-wait-message", rendered)
        self.assertNotIn(command.canonical_body.decode(), rendered)

    async def test_mismatched_ack_or_conflict_retains_identity_without_publishing_diagnostics(self):
        command = commands()[0]
        for response in (reply(command, "fail"), SimpleNamespace(status=409)):
            with self.subTest(status=response.status):
                with patch.object(self.client._transport, "exchange", new_callable=AsyncMock) as exchange:
                    exchange.return_value = response
                    with self.assertRaises(FatalRunError) as raised:
                        await self.submit(command, AsyncMock())
                self.assertTrue(is_terminal_delivery_uncertainty(raised.exception.evidence))
                self.assertIsNotNone(raised.exception.__cause__)
                self.assertNotIn(command.canonical_body.decode(), str(raised.exception))
                self.assertEqual(exchange.await_count, 1)

    async def test_invalid_ack_keeps_protected_cause_and_renders_safe_operator_evidence(self):
        private = b"private-result-do-not-publish"
        with patch.object(self.client._transport, "exchange", new_callable=AsyncMock) as exchange:
            exchange.return_value = SimpleNamespace(status=200, body=private)
            with patch.object(ProviderEventLogging, "emit") as emit:
                with self.assertRaises(FatalRunError) as raised:
                    await self.submit(commands()[0], AsyncMock())
        cause = raised.exception.__cause__
        self.assertIsNotNone(cause)
        self.assertIsNotNone(cause.__cause__)
        rendered = render_provider_event(emit.call_args.args[0])
        self.assertIn("invalid acknowledgement", rendered)
        self.assertIn("DeliveryRejected", rendered)
        self.assertIn(ATTEMPT, rendered)
        self.assertNotIn(private.decode(), rendered)

    async def test_failed_diagnostic_preserves_primary_handoff_and_original_refusal(self):
        diagnostic_failure = RuntimeError("fixture diagnostic sink failed")
        with patch.object(self.client._transport, "exchange", new_callable=AsyncMock) as exchange:
            exchange.return_value = SimpleNamespace(status=409)
            with patch.object(ProviderEventLogging, "emit", side_effect=diagnostic_failure):
                with self.assertRaises(FatalRunError) as raised:
                    await self.submit(commands()[0], AsyncMock())
        self.assertEqual(raised.exception.reason, "terminal_handoff_rejected")
        self.assertTrue(is_terminal_delivery_uncertainty(raised.exception.evidence))
        self.assertIs(type(raised.exception.__cause__), DeliveryConflict)
        self.assertIs(raised.exception.__context__, diagnostic_failure)
        self.assertIs(diagnostic_failure.__context__, raised.exception.__cause__)

    async def test_operator_diagnostic_keeps_native_errno_without_private_error_text(self):
        failure = DeliveryUnavailable(
            "Cannot confirm local delivery acceptance.",
            cause=PermissionError(13, "private-transport-message", "/private/socket"),
        )
        with patch.object(self.client, "submit", side_effect=failure):
            with patch.object(ProviderEventLogging, "emit") as emit:
                with self.assertRaises(FatalRunError) as raised:
                    await self.submit(commands()[0], AsyncMock())
        self.assertIs(raised.exception.__cause__, failure)
        rendered = render_provider_event(emit.call_args.args[0])
        self.assertIn('"errno": 13', rendered)
        self.assertIn("Permission denied", rendered)
        self.assertNotIn("private-transport-message", rendered)
        self.assertNotIn("/private/socket", rendered)

    async def test_parallel_lanes_serialize_ipc_and_lock_wait_cancellation_does_not_resubmit(self):
        command = commands()[0]
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def exchange(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return reply(command, "complete")

        with patch.object(self.client._transport, "exchange", side_effect=exchange):
            first = asyncio.create_task(self.submit(command, AsyncMock()))
            await entered.wait()
            second = asyncio.create_task(self.submit(command, AsyncMock()))
            await asyncio.sleep(0)
            self.assertEqual(calls, 1)
            second.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await second
            release.set()
            self.assertIs(type(await first), TerminalHandoffAccepted)
            self.assertEqual(calls, 1)

    async def test_cancellation_after_request_bytes_retires_socket_without_resubmitting(self):
        command = commands()[0]
        entered, peer_closed = asyncio.Event(), asyncio.Event()
        requests, writers, handlers = [], set(), set()

        async def handle(reader, writer):
            handlers.add(asyncio.current_task())
            writers.add(writer)
            try:
                await reader.readuntil(b"\r\n\r\n")
                requests.append(await reader.readexactly(len(command.canonical_body)))
                entered.set()
                await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
                writers.discard(writer)
                peer_closed.set()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api.sock"
            server = await asyncio.start_unix_server(handle, path=path)
            client = DeliveryClient(
                DeliveryEndpoint(ORIGIN, PROVIDER, path),
                exchange_seconds=10, retirement_seconds=1,
            )
            handoff = TerminalHandoff(client)
            wait = AsyncMock()
            task = asyncio.create_task(handoff.submit(
                command, job_ref=JOB, provider_attempt_key=KEY, wait_before_retry=wait,
            ))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                with patch.object(ProviderEventLogging, "emit") as emit:
                    task.cancel("fixture-cancel")
                    with self.assertRaises(asyncio.CancelledError) as raised:
                        await task
                self.assertEqual(raised.exception.args, ("fixture-cancel",))
                self.assertIs(raised.exception.__cause__, client.last_failure)
                self.assertIs(type(client.last_failure), DeliveryUnavailable)
                self.assertTrue(handoff.admission_paused)
                self.assertTrue(client.retirement_confirmed)
                await asyncio.wait_for(peer_closed.wait(), 2)
                self.assertEqual(requests, [command.canonical_body])
                wait.assert_not_awaited()
                event = emit.call_args.args[0]
                self.assertEqual(event.execution_attempt_ref, ATTEMPT)
                self.assertEqual(event.terminal_command_sha256, "sha256:" + sha256(command.canonical_body).hexdigest())
                self.assertNotIn(command.canonical_body.decode(), render_provider_event(event))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await handoff.retire()
                server.close()
                await server.wait_closed()
                for writer in tuple(writers):
                    writer.close()
                if handlers:
                    await asyncio.gather(*handlers, return_exceptions=True)
