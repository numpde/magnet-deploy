"""Check Magnet-owned endpoint admission and shared interpreter ownership."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
import ssl
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.local_input import LocalInputFailureReason, LocalInputSnapshotError
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatEndpoints, bind_openai_chat_endpoints, load_openai_chat_endpoint_specs,
)


class EndpointAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'key').write_text('fixture-secret')
        self.document = self.root / '10-primary.toml'

    def write_config(self, extra=''):
        self.document.write_text('url = "https://model.example/v1/chat/completions"\n'
                                 'model = "model"\nkey_file = "key"\n' + extra)

    def test_reasoning_model_and_legacy_fields_fail_closed(self):
        for document in (
            'url = "https://model.example/v1"\nmodel = ""\nkey_file = "key"\n',
            'url = "https://model.example/v1"\nmodel = "model"\nkey_file = "key"\nreasoning_effort = "unsupported"\n',
            'id = "old"\nbase_url = "https://model.example"\napi_key = "secret"\nmodel = "model"\n',
        ):
            self.document.write_text(document)
            with self.subTest(document=document), self.assertRaises((TypeError, ValueError)):
                load_openai_chat_endpoint_specs(self.root)

    def test_snapshot_refuses_symlink_and_oversized_toml(self):
        actual = self.root / 'actual'
        actual.write_text('fixture')
        self.document.symlink_to(actual)
        with self.assertRaises(ValueError):
            load_openai_chat_endpoint_specs(self.root)
        self.document.unlink()
        self.document.write_bytes(b'x' * (64 * 1024 + 1))
        with self.assertRaises(ValueError):
            load_openai_chat_endpoint_specs(self.root)

    def test_directory_limits_have_distinct_safe_diagnostics(self):
        cases = ((LocalInputFailureReason.TOO_MANY_SELECTED_FILES, 'at most'),
                 (LocalInputFailureReason.TOO_MANY_DIRECTORY_ENTRIES, 'too many entries'),
                 (LocalInputFailureReason.INVALID_SELECTED_FILE, 'invalid interpreter endpoint'),
                 (LocalInputFailureReason.DIRECTORY_UNREADABLE, 'directory is unreadable'))
        for reason, message in cases:
            with self.subTest(reason=reason), patch(
                'magnet_provider.openai_chat_interpreter.read_ordered_files_with_references',
                side_effect=LocalInputSnapshotError(reason),
            ), self.assertRaisesRegex(ValueError, message):
                load_openai_chat_endpoint_specs(self.root)

    def test_ca_is_captured_before_files_change(self):
        certificate = ssl.create_default_context().get_ca_certs(binary_form=True)[0]
        (self.root / 'ca.pem').write_text(ssl.DER_cert_to_PEM_cert(certificate))
        self.write_config('ca_file = "ca.pem"\n')
        specs = load_openai_chat_endpoint_specs(self.root)
        (self.root / 'ca.pem').unlink()
        (self.root / 'key').write_text('changed-secret')
        self.assertIn(certificate, specs[0].trust.get_ca_certs(binary_form=True))
        self.assertEqual(specs[0].endpoint.api_key, 'fixture-secret')
        self.assertNotIn('fixture-secret', repr(specs))

    def test_binding_advertises_product_tools(self):
        self.write_config()
        specs = load_openai_chat_endpoint_specs(self.root)
        schema = {'type': 'object', 'properties': {'answer': {'type': 'integer'}},
                  'required': ['answer'], 'additionalProperties': False}
        endpoints = bind_openai_chat_endpoints(
            specs, submit_interpretation_description='Submit the value.',
            submit_interpretation_value_schema=schema,
            report_interpretation_problem_description='Report interpretation difficulty.',
        )
        functions = [tool['function'] for tool in endpoints.tools]
        self.assertEqual([item['name'] for item in functions],
                         ['submit_interpretation', 'report_interpretation_problem'])
        self.assertEqual(functions[0]['parameters']['properties']['value'], schema)
        self.assertEqual(functions[0]['description'], 'Submit the value.')
        self.assertEqual(functions[1]['description'], 'Report interpretation difficulty.')
        self.assertNotIn('fixture-secret', repr(specs))


class EndpointOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_retirement_reaches_created_sdk_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / '10.toml').write_text('url = "https://model.example/v1"\nmodel = "model"\nkey_file = "key"\n')
            (root / 'key').write_text('secret')
            endpoints = bind_openai_chat_endpoints(
                load_openai_chat_endpoint_specs(root), submit_interpretation_description='Submit.',
                submit_interpretation_value_schema={'type': 'object'},
                report_interpretation_problem_description='Report difficulty.',
            )
        owner = endpoints.new_interpretation(timeout_seconds=1)
        await endpoints.retire()
        with self.assertRaisesRegex(ValueError, 'already ran or retired'):
            await owner.run([], [], None)

    async def test_failed_endpoint_event_excludes_private_source_error_and_key(self):
        from provider_core.chat_errors import ChatFailed
        from provider_core.interpreter import Interpreter
        from magnet_provider.interpreter import InterpreterUnavailable, interpret
        from magnet_provider.provider_events import render_provider_event

        private_source, private_error, key = 'private-source-marker', 'private-error-marker', 'fixture-secret'
        class Model:
            identity = b'{}'
            retirement_confirmed = True
            async def complete(self, messages, tools, *, not_after):
                raise ChatFailed('http_status', 'Model request failed.', cause=ValueError(private_error + key))
            async def retire(self):
                pass
        class Endpoints:
            identities = (('fixture', 'model'),)
            secrets = (key,)
            tools = ()
            def new_interpretation(self, *, timeout_seconds):
                return Interpreter((lambda **_: Model(),), timeout_seconds=timeout_seconds,
                                   context_bytes=1024 * 1024, secrets=self.secrets)
            def release_interpretation(self, owner, task):
                assert task.done() and owner.retirement_confirmed
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / 'prompt'
            prompt.write_text('Choose a value.')
            capability = SimpleNamespace(interpreter_prompt_path=prompt, construct_interpretation=lambda value: value)
            events = []
            with self.assertRaises(InterpreterUnavailable):
                await interpret(source_text=private_source, capability=capability, endpoints=Endpoints(),
                                interpretation_timeout_seconds=5, report_endpoint_failure=events.append,
                                retain_diagnostic_failure=lambda error: self.fail(f"Unexpected event failure: {error}"))
        self.assertTrue(events, 'An endpoint failure must emit its safe diagnostic event')
        rendered = ' '.join(map(render_provider_event, events))
        for private in (private_source, private_error, key):
            self.assertNotIn(private, rendered)

    async def test_release_requires_run_completion_and_model_retirement(self):
        endpoints = OpenAIChatEndpoints((), (), ())
        # Identity-based owner mirrors the SDK's retained owner.
        class Owner:
            retirement_confirmed = False
            def __init__(self):
                self.retire = AsyncMock()
        owner = Owner()
        endpoints._interpretations.add(owner)
        task = asyncio.create_task(asyncio.Event().wait())
        try:
            with self.assertRaisesRegex(RuntimeError, 'run task or endpoint cleanup'):
                endpoints.release_interpretation(owner, task)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            with self.assertRaisesRegex(RuntimeError, 'run task or endpoint cleanup'):
                endpoints.release_interpretation(owner, task)
            owner.retirement_confirmed = True
            endpoints.release_interpretation(owner, task)
            await endpoints.retire()
            owner.retire.assert_not_awaited()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_retirement_retains_independent_owner_failures_and_stops_new_work(self):
        endpoints = OpenAIChatEndpoints((), (), ())
        class Owner:
            def __init__(self, error):
                self.retire = AsyncMock(side_effect=error)
        first, second = Owner(RuntimeError('first')), Owner(RuntimeError('second'))
        endpoints._interpretations.update((first, second))
        with self.assertRaises(BaseExceptionGroup) as caught:
            await endpoints.retire()
        self.assertEqual({str(error) for error in caught.exception.exceptions}, {'first', 'second'})
        first.retire.assert_awaited_once()
        second.retire.assert_awaited_once()
        first.retire.side_effect = second.retire.side_effect = None
        await endpoints.retire()
        self.assertEqual(first.retire.await_count, 2)
        self.assertEqual(second.retire.await_count, 2)
        with self.assertRaisesRegex(RuntimeError, 'runtime is stopping'):
            endpoints.new_interpretation(timeout_seconds=1)


if __name__ == '__main__':
    unittest.main()
