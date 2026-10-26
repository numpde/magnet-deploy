"""Prove product configuration and normalization over the shared chat carrier."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import FrozenInstanceError
import json
import ssl
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx
from provider_core.transport import ExchangeFailed, HttpResponse

from magnet_provider.provider_events import InterpreterEndpointFailed, render_provider_event
from magnet_provider.interpreter import (
    InterpreterTransportError, InterpreterRetirementError, interpret,
)
from magnet_provider.local_input import LocalInputFailureReason, LocalInputSnapshotError
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatCallPolicy, OpenAIChatEndpointSpec, OpenAIChatEndpoints,
    bind_openai_chat_endpoints, load_openai_chat_endpoint_specs,
)

_SUBMIT_VALUE_SCHEMA = {
    "type": "object", "properties": {"answer": {"type": "integer"}},
    "required": ["answer"], "additionalProperties": False,
}
_SUBMIT_DESCRIPTION = "Submit the fixture value."
_REPORT_DESCRIPTION = "Report why the fixture value is unavailable."


class OpenAIChatInterpreterTests(unittest.IsolatedAsyncioTestCase):
    async def test_loads_resource_free_redacted_specs_in_filename_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            _write_config(
                directory / "20-local.toml",
                configuration_id="local",
                api_key="local-secret",
            )
            _write_config(
                directory / "10-remote.toml",
                configuration_id="remote",
                api_key="remote-secret",
            )

            with patch(
                "magnet_provider.openai_chat_interpreter._OpenAIChatCall"
            ) as live_call:
                specs = load_openai_chat_endpoint_specs(directory, OpenAIChatCallPolicy(request_timeout_seconds=4, turn_timeout_seconds=10))

        self.assertEqual(
            [spec.endpoint.configuration_id for spec in specs],
            ["remote", "local"],
        )
        self.assertTrue(all(type(spec) is OpenAIChatEndpointSpec for spec in specs))
        self.assertNotIn("remote-secret", repr(specs))
        self.assertNotIn("local-secret", repr(specs))
        live_call.assert_not_called()
        with self.assertRaises(FrozenInstanceError):
            specs[0].endpoint.model = "changed"


    async def test_call_policy_rejects_nonpositive_and_nonfinite_timeouts(self) -> None:
        for request_timeout, turn_timeout in (
            (True, 10),
            (0, 10),
            (float("inf"), 10),
            (10**1000, 10),
            (4, False),
            (4, 0),
            (4, float("nan")),
            (4, 10**1000),
        ):
            with self.subTest(
                request_timeout=request_timeout,
                turn_timeout=turn_timeout,
            ), self.assertRaisesRegex(ValueError, "must be positive and finite"):
                OpenAIChatCallPolicy(
                    request_timeout_seconds=request_timeout,
                    turn_timeout_seconds=turn_timeout,
                )


    async def test_binding_uses_the_immutable_snapshot_without_file_reads(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            config_path = directory / "10-only.toml"
            _write_config(config_path, model="prepared-model")
            specs = load_openai_chat_endpoint_specs(directory, OpenAIChatCallPolicy(request_timeout_seconds=4, turn_timeout_seconds=10))
            config_path.write_text("invalid =", encoding="utf-8")

            with _transport_factory():
                endpoints = bind_openai_chat_endpoints(
                    specs,
                    OpenAIChatCallPolicy(
                        request_timeout_seconds=4,
                        turn_timeout_seconds=10,
                    ),
                    submit_interpretation_description=_SUBMIT_DESCRIPTION,
                    submit_interpretation_value_schema=_SUBMIT_VALUE_SCHEMA,
                    report_input_problem_description=_REPORT_DESCRIPTION,
                )

        self.assertEqual(endpoints.endpoints[0].model, "prepared-model")


    async def test_binding_snapshots_the_capability_tool_contract(self) -> None:
        requests: list[httpx.Request] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return _response(
                200,
                document=_completion("submit_interpretation", {"value": {}}),
            )

        schema = deepcopy(_SUBMIT_VALUE_SCHEMA)
        async with _loaded_endpoints(handle, value_schema=schema) as (endpoints, transport):
            schema["properties"]["answer"]["type"] = "string"
            await endpoints.endpoints[0].call([])

        body = json.loads(requests[0].content)
        self.assertEqual(
            body["tools"][0]["function"]["parameters"]["properties"]["value"],
            _SUBMIT_VALUE_SCHEMA,
        )
        self.assertEqual(
            body["tools"][0]["function"]["description"],
            _SUBMIT_DESCRIPTION,
        )
        self.assertEqual(
            body["tools"][1]["function"]["description"],
            _REPORT_DESCRIPTION,
        )


    async def test_binding_rejects_an_invalid_submit_value_schema(self) -> None:
        with _transport_factory():
            for schema, error in (
                ([], TypeError),
                ({"minimum": float("nan")}, ValueError),
                ({"items": object()}, ValueError),
            ):
                with self.subTest(schema=schema), self.assertRaises(error):
                    bind_openai_chat_endpoints(
                        (),
                        OpenAIChatCallPolicy(
                            request_timeout_seconds=4,
                            turn_timeout_seconds=10,
                        ),
                        submit_interpretation_description=_SUBMIT_DESCRIPTION,
                        submit_interpretation_value_schema=schema,
                        report_input_problem_description=_REPORT_DESCRIPTION,
                    )


    async def test_binding_rejects_empty_capability_tool_descriptions(self) -> None:
        with _transport_factory():
            for submit, report in (("", _REPORT_DESCRIPTION), (_SUBMIT_DESCRIPTION, " ")):
                with self.subTest(submit=submit, report=report), self.assertRaises(
                    ValueError
                ):
                    bind_openai_chat_endpoints(
                        (),
                        OpenAIChatCallPolicy(
                            request_timeout_seconds=4,
                            turn_timeout_seconds=10,
                        ),
                        submit_interpretation_description=submit,
                        submit_interpretation_value_schema=_SUBMIT_VALUE_SCHEMA,
                        report_input_problem_description=report,
                    )


    async def test_duplicate_ids_fail_during_resource_free_loading(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            _write_config(directory / "10-first.toml", configuration_id="same")
            _write_config(directory / "20-second.toml", configuration_id="same")

            with self.assertRaisesRegex(ValueError, "IDs must be unique"):
                load_openai_chat_endpoint_specs(directory, OpenAIChatCallPolicy(request_timeout_seconds=4, turn_timeout_seconds=10))


    async def test_rejects_empty_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            (directory / "10-only.toml").write_text(
                'id = "only"\nbase_url = "https://example.test"\n'
                'api_key = ""\nmodel = "model"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "header-safe API key"):
                load_openai_chat_endpoint_specs(directory, OpenAIChatCallPolicy(request_timeout_seconds=4, turn_timeout_seconds=10))


    async def test_reasoning_survives_a_tool_result_request(self) -> None:
        requests = []
        message = _completion_message("submit_interpretation", "not JSON", call_id="repair")
        message["reasoning_content"] = "Fixture reasoning retained across repair."

        async def handle(request):
            requests.append(json.loads(request.content))
            return _response(200, document={"choices": [{"message": message}]})

        async with _loaded_endpoints(handle) as (endpoints, transport):
            endpoint = endpoints.endpoints[0]
            first = await endpoint.call([{"role": "user", "content": "fixture"}])
            self.assertIsNone(first.invocation)
            await endpoint.call([first.assistant_message,
                                 {"role": "tool", "tool_call_id": "repair", "content": "Rejected"}])
        self.assertEqual(first.assistant_message, message)
        self.assertEqual(requests[1]["messages"][0]["reasoning_content"], message["reasoning_content"])


    async def test_optional_reasoning_rejects_non_text_values(self) -> None:
        for value in (False, 1, [], {}):
            with self.subTest(value=value):
                response = _completion("submit_interpretation", {"value": {"answer": 1}})
                response["choices"][0]["message"]["reasoning_content"] = value

                async def handle(_request):
                    return _response(200, document=response)

                async with _loaded_endpoints(handle) as (endpoints, transport):
                    with self.assertRaises(InterpreterTransportError) as caught:
                        await endpoints.endpoints[0].call([])
                self.assertEqual(caught.exception.reason, "invalid_response_envelope")


    async def test_null_reasoning_does_not_change_the_message_contract(self) -> None:
        response = _completion("submit_interpretation", {"value": {"answer": 1}})
        response["choices"][0]["message"]["reasoning_content"] = None

        async def handle(_request):
            return _response(200, document=response)

        async with _loaded_endpoints(handle) as (endpoints, transport):
            turn = await endpoints.endpoints[0].call([])
        self.assertNotIn("reasoning_content", turn.assistant_message)


    async def test_invalid_arguments_keep_repairable_assistant_turn(self) -> None:
        message = _completion_message(
            "submit_interpretation",
            "not JSON",
            call_id="broken-call",
        )

        async def handle(_request: httpx.Request) -> httpx.Response:
            return _response(200, document={"choices": [{"message": message}]})

        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            _write_config(directory / "10-only.toml")
            with _transport_factory(handle):
                endpoint = _load_and_bind_endpoints(
                    directory,
                    request_timeout_seconds=4,
                    turn_timeout_seconds=10,
                ).endpoints[0]
                turn = await endpoint.call(
                    [{"role": "system", "content": "generic"}]
                )

        self.assertIsNone(turn.invocation)
        self.assertEqual(turn.tool_call_ids, ("broken-call",))
        self.assertEqual(turn.assistant_message, message)


    async def test_plain_assistant_turn_requires_no_tool_results(self) -> None:
        message = {
            "role": "assistant",
            "content": "I need to correct that response.",
        }

        async def handle(_request: httpx.Request) -> httpx.Response:
            return _response(200, document={"choices": [{"message": message}]})

        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            _write_config(directory / "10-only.toml")
            with _transport_factory(handle):
                endpoint = _load_and_bind_endpoints(
                    directory,
                    request_timeout_seconds=4,
                    turn_timeout_seconds=10,
                ).endpoints[0]
                turn = await endpoint.call(
                    [{"role": "system", "content": "generic"}]
                )

        self.assertIsNone(turn.invocation)
        self.assertEqual(turn.tool_call_ids, ())
        self.assertEqual(turn.assistant_message, message)


    async def test_rejects_unknown_reasoning_effort(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            _write_config(
                directory / "10-only.toml",
                reasoning_effort="turbo",
            )
            with _transport_factory():
                with self.assertRaisesRegex(
                    ValueError,
                    "invalid interpreter reasoning effort",
                ):
                    _load_and_bind_endpoints(
                        directory,
                        request_timeout_seconds=4,
                        turn_timeout_seconds=10,
                    )


    async def test_rejects_unusable_base_urls_while_loading_config(self) -> None:
        for base_url in (
            " https://models.example/v1",
            "https://models.example/v1\t",
            "https://models.exa\tmple/v1",
            "https://models.exa mple/v1",
            "https://models.example:bad/v1",
            "https://models.example:0/v1",
            "https://models.example:65536/v1",
            "https://models.exa\u00a0mple/v1",
            "https://models.exa\u200bmple/v1",
        ):
            with self.subTest(base_url=base_url):
                with tempfile.TemporaryDirectory() as temporary_directory:
                    directory = Path(temporary_directory)
                    _write_config(directory / "10-only.toml", base_url=base_url)
                    with _transport_factory():
                        with self.assertRaisesRegex(
                            ValueError,
                            "invalid interpreter base URL",
                        ):
                            _load_and_bind_endpoints(
                                directory,
                                request_timeout_seconds=4,
                                turn_timeout_seconds=10,
                            )


    async def test_rejects_invalid_generic_endpoint_identity(self) -> None:
        for configuration_id, model in (("UPPER", "model"), ("only", " ")):
            with self.subTest(configuration_id=configuration_id, model=model):
                with tempfile.TemporaryDirectory() as temporary_directory:
                    directory = Path(temporary_directory)
                    _write_config(
                        directory / "10-only.toml",
                        configuration_id=configuration_id,
                        model=model,
                    )
                    with _transport_factory():
                        with self.assertRaisesRegex(
                            TypeError,
                            "configuration_id|model",
                        ):
                            _load_and_bind_endpoints(
                                directory,
                                request_timeout_seconds=4,
                                turn_timeout_seconds=10,
                            )


    async def test_rejects_non_regular_and_oversized_endpoint_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            path = directory / "10-only.toml"
            with _transport_factory():
                def assert_rejected() -> None:
                    with self.assertRaisesRegex(
                        ValueError,
                        "invalid interpreter endpoint configuration",
                    ):
                        _load_and_bind_endpoints(
                            directory,
                            request_timeout_seconds=4,
                            turn_timeout_seconds=10,
                        )

                target = directory / "config-target"
                _write_config(target)
                path.symlink_to(target)
                assert_rejected()
                path.unlink()
                target.unlink()

                path.write_bytes(b"#" * (1024 * 1024))
                assert_rejected()


    async def test_maps_directory_snapshot_limits_to_honest_diagnostics(self) -> None:
        cases = (
            (
                LocalInputFailureReason.TOO_MANY_SELECTED_FILES,
                "at most 4 interpreter endpoints are supported",
            ),
            (
                LocalInputFailureReason.TOO_MANY_DIRECTORY_ENTRIES,
                "interpreter configuration directory has too many entries",
            ),
        )
        with _transport_factory():
            for reason, message in cases:
                with self.subTest(reason=reason.value), patch(
                    "magnet_provider.openai_chat_interpreter."
                    "read_ordered_bounded_regular_files",
                    side_effect=LocalInputSnapshotError(reason),
                ):
                    with self.assertRaisesRegex(ValueError, f"^{message}$"):
                        _load_and_bind_endpoints(
                            Path("unused"),
                            request_timeout_seconds=4,
                            turn_timeout_seconds=10,
                        )


    async def test_call_policy_covers_one_request_without_a_resend_budget(self):
        policy = OpenAIChatCallPolicy(request_timeout_seconds=5, turn_timeout_seconds=5)
        self.assertEqual(policy.request_timeout_seconds, 5.0)
        self.assertEqual(policy.turn_timeout_seconds, 5.0)
        with self.assertRaisesRegex(ValueError, "cover one request"):
            OpenAIChatCallPolicy(request_timeout_seconds=5, turn_timeout_seconds=4)

    async def test_ordered_configs_keep_product_tools_and_endpoint_identity(self):
        requests = []
        async def handle(request):
            requests.append(request)
            return _response(200, document=_completion("submit_interpretation", {"value": {"answer": 1}}))

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            _write_config(directory / "20-local.toml", configuration_id="local", model="local-model")
            _write_config(directory / "10-remote.toml", configuration_id="remote", model="remote-model")
            with _transport_factory(handle) as transports:
                owner = _load_and_bind_endpoints(directory, request_timeout_seconds=4, turn_timeout_seconds=10)
                try:
                    turns = [await endpoint.call([]) for endpoint in owner.endpoints]
                finally:
                    await owner.retire()
        self.assertEqual([endpoint.configuration_id for endpoint in owner.endpoints], ["remote", "local"])
        self.assertEqual([endpoint.model for endpoint in owner.endpoints], ["remote-model", "local-model"])
        self.assertEqual(len({id(transport) for transport in transports}), 2)
        tools = json.loads(requests[0].content)["tools"]
        self.assertEqual([tool["function"]["name"] for tool in tools], ["submit_interpretation", "report_input_problem"])
        parameters = tools[0]["function"]["parameters"]
        self.assertEqual(parameters["properties"]["value"], _SUBMIT_VALUE_SCHEMA)
        self.assertEqual(parameters["properties"]["verbosity"]["enum"], ["low", "medium", "max"])
        self.assertEqual(parameters["required"], ["value", "verbosity"])
        self.assertFalse(parameters["additionalProperties"])
        self.assertTrue(all(turn.invocation.arguments == {"value": {"answer": 1}} for turn in turns))
        self.assertTrue(all(transport.maximum_bytes == [256 * 1024] for transport in transports))
        self.assertTrue(all(transport.settings.exchange_seconds == 4 for transport in transports))
        self.assertTrue(all(transport.settings.retirement_seconds == 5 for transport in transports))

    async def test_optional_ca_is_captured_with_the_resource_free_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            ca = directory / "endpoint-ca.pem"
            certificate = ssl.create_default_context().get_ca_certs(binary_form=True)[0]
            ca.write_text(ssl.DER_cert_to_PEM_cert(certificate), encoding="ascii")
            path = directory / "10-only.toml"
            _write_config(path)
            with path.open("a") as output:
                output.write("ca_file = " + json.dumps(str(ca)) + "\n")
            with patch("magnet_provider.openai_chat_interpreter.HttpsSettings.new_transport") as transport:
                specs = load_openai_chat_endpoint_specs(directory, OpenAIChatCallPolicy(request_timeout_seconds=4, turn_timeout_seconds=10))
            ca.unlink()
        self.assertIn(certificate, specs[0].http.trust.get_ca_certs(binary_form=True))
        transport.assert_not_called()

    async def test_failed_model_reply_does_not_publish_remote_text_or_credentials(self):
        marker = "private-model-input-and-reply"
        key = "fixture-secret-key"
        async def handle(_request):
            return _response(400, headers={"x-request-id": "request:chat-fixture"},
                             document={"error": {"message": marker + key, "param": marker}})
        async with _loaded_endpoints(handle, api_key=key) as (owner, transport):
            with self.assertRaises(InterpreterTransportError) as caught:
                await owner.endpoints[0].call([])
        event = InterpreterEndpointFailed(
            configuration_id="fixture", failure_kind="transport", failure_reason=caught.exception.reason,
            diagnostic=caught.exception.diagnostic, provider_attempt_key="fixture-attempt",
        )
        rendered = render_provider_event(event)
        self.assertEqual(caught.exception.reason, "http_status")
        self.assertIn("400", rendered)
        self.assertIn("request:chat-fixture", rendered)
        self.assertNotIn(marker, rendered)
        self.assertNotIn(key, rendered)
        self.assertLessEqual(len(caught.exception.diagnostic), 4096)

    async def test_lost_reply_is_not_blindly_resent(self):
        async def handle(_request):
            raise ExchangeFailed("Fixture reply lost", primary=TimeoutError("private timeout marker"))
        async with _loaded_endpoints(handle) as (owner, transport):
            with self.assertRaises(InterpreterTransportError) as caught:
                await owner.endpoints[0].call([])
        self.assertEqual(caught.exception.reason, "exchange_failed")
        self.assertEqual(len(transport.requests), 1)
        self.assertGreaterEqual(transport.retire_calls, 1)
        self.assertNotIn("private timeout marker", caught.exception.diagnostic)

    async def test_turn_deadline_retires_without_resending(self):
        async def handle(_request):
            await asyncio.Future()
        async with _loaded_endpoints(handle, request_timeout=0.01, turn_timeout=0.01) as (owner, transport):
            with self.assertRaises(InterpreterTransportError) as caught:
                await owner.endpoints[0].call([])
            self.assertEqual(caught.exception.reason, "endpoint_unavailable")
            self.assertEqual(len(transport.requests), 1)
            self.assertEqual(transport.retire_calls, 1)
            self.assertTrue(transport.retirement_confirmed)

    async def test_cancellation_retires_the_actual_endpoint_owner(self):
        started = asyncio.Event()
        async def handle(_request):
            started.set()
            await asyncio.Future()
        async with _loaded_endpoints(handle) as (owner, transport):
            task = asyncio.create_task(owner.endpoints[0].call([]))
            await started.wait()
            task.cancel("caller cancellation")
            with self.assertRaises(asyncio.CancelledError) as caught:
                await task
            self.assertEqual(caught.exception.args, ("caller cancellation",))
            self.assertEqual(transport.retire_calls, 1)
            self.assertTrue(transport.retirement_confirmed)
        with self.assertRaises(asyncio.CancelledError):
            await owner.endpoints[0].call([])
        self.assertEqual(len(transport.requests), 1)

    async def test_unconfirmed_retirement_stops_fallback_and_keeps_safe_evidence(self):
        async def reply(_request):
            return _response(200, document=_completion("submit_interpretation", {"value": {"answer": 1}}))
        first = _Transport(reply, retirement_error=ExchangeFailed(
            "Fixture retirement unconfirmed", primary=PermissionError(13, "private-retirement-marker", "/private/chat-path"),
        ))
        second = _Transport(reply)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            _write_config(directory / "10-first.toml", configuration_id="first")
            _write_config(directory / "20-second.toml", configuration_id="second")
            with patch("magnet_provider.openai_chat_interpreter.HttpsSettings.new_transport", side_effect=(first, second)):
                owner = _load_and_bind_endpoints(directory, request_timeout_seconds=4, turn_timeout_seconds=10)
            events = []
            with patch("magnet_provider.interpreter._read_prompt", return_value="fixture prompt"):
                with self.assertRaises(InterpreterRetirementError) as caught:
                    await interpret(
                        source_text="private source marker",
                        capability=SimpleNamespace(interpreter_prompt_path=Path("/fixture"), construct_interpretation=lambda value: value),
                        endpoints=owner.endpoints, interpretation_timeout_seconds=10,
                        report_endpoint_failure=events.append,
                    )
            with self.assertRaises(BaseExceptionGroup):
                await owner.retire()
        self.assertEqual(len(first.requests), 1)
        self.assertEqual(second.requests, [])
        self.assertEqual(len(events), 1)
        rendered = render_provider_event(events[0])
        self.assertIn("retirement_unconfirmed", rendered)
        self.assertIn('"errno": 13', caught.exception.diagnostic)
        for private in ("private source marker", "private-retirement-marker", "/private/chat-path"):
            self.assertNotIn(private, rendered)


def _load_and_bind_endpoints(
    directory, *, request_timeout_seconds, turn_timeout_seconds,
    submit_interpretation_description=_SUBMIT_DESCRIPTION,
    submit_interpretation_value_schema=_SUBMIT_VALUE_SCHEMA,
    report_input_problem_description=_REPORT_DESCRIPTION,
):
    policy = OpenAIChatCallPolicy(
        request_timeout_seconds=request_timeout_seconds, turn_timeout_seconds=turn_timeout_seconds,
    )
    return bind_openai_chat_endpoints(
        load_openai_chat_endpoint_specs(directory, policy),
        policy,
        submit_interpretation_description=submit_interpretation_description,
        submit_interpretation_value_schema=submit_interpretation_value_schema,
        report_input_problem_description=report_input_problem_description,
    )


class _Transport:
    retirement_confirmed = True
    last_failure = None

    def __init__(self, handler, *, retirement_error=None):
        self.handler, self.retirement_error = handler, retirement_error
        self.requests, self.maximum_bytes = [], []
        self.owner, self.retire_calls = None, 0

    async def exchange(self, request, *, maximum_bytes, owner):
        if self.owner is not None and owner is not self.owner:
            raise AssertionError("Exchange owner changed")
        self.owner = owner
        self.requests.append(request)
        self.maximum_bytes.append(maximum_bytes)
        return await self.handler(request)

    async def retire(self, *, owner):
        if self.owner is not None and owner is not self.owner:
            raise AssertionError("Retirement owner changed")
        self.retire_calls += 1
        if self.retirement_error is not None:
            self.retirement_confirmed = False
            raise self.retirement_error
        self.retirement_confirmed = True


def _response(status, *, document=None, content=b"", headers=None):
    if document is not None:
        for choice in document.get("choices", []):
            choice.setdefault("finish_reason", "tool_calls" if choice.get("message", {}).get("tool_calls") else "stop")
        content = json.dumps(document).encode()
    return HttpResponse(status, tuple((key.encode(), value.encode()) for key, value in (headers or {}).items()), content)


@contextmanager
def _transport_factory(handler=None):
    if handler is None:
        async def handler(_request):
            return _response(200, document=_completion("submit_interpretation", {"value": {}}))
    transports = []
    def create(_settings):
        transport = _Transport(handler)
        transport.settings = _settings
        transports.append(transport)
        return transport
    with patch("magnet_provider.openai_chat_interpreter.HttpsSettings.new_transport", create):
        yield transports


@asynccontextmanager
async def _loaded_endpoints(handler, *, request_timeout=4, turn_timeout=10, value_schema=_SUBMIT_VALUE_SCHEMA, api_key="secret"):
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        _write_config(directory / "10-only.toml", api_key=api_key)
        with _transport_factory(handler) as transports:
            owner = _load_and_bind_endpoints(
                directory, request_timeout_seconds=request_timeout, turn_timeout_seconds=turn_timeout,
                submit_interpretation_value_schema=value_schema,
            )
        try:
            yield owner, transports[0]
        finally:
            await owner.retire()


def _write_config(
    path: Path,
    *,
    configuration_id: str = "only",
    base_url: str = "https://models.example/v1",
    api_key: str = "secret",
    model: str = "model",
    reasoning_effort: str | None = None,
) -> None:
    optional = (
        ()
        if reasoning_effort is None
        else (f'reasoning_effort = "{reasoning_effort}"',)
    )
    path.write_text(
        "\n".join(
            (
                f'id = "{configuration_id}"',
                f'base_url = "{base_url}"',
                f'api_key = "{api_key}"',
                f'model = "{model}"',
                *optional,
                "",
            )
        ),
        encoding="utf-8",
    )


def _completion(name: str, arguments: object) -> dict[str, object]:
    return {
        "choices": [
            {
                "message": _completion_message(
                    name,
                    json.dumps(arguments),
                )
            }
        ]
    }


def _completion_message(
    name: str,
    arguments: str,
    *,
    call_id: str = "call-1",
) -> dict[str, object]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        ],
    }


if __name__ == "__main__":
    unittest.main()
