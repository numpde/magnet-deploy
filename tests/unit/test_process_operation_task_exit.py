"""Raw process-operation exits cannot bypass sibling cleanup or expose private text."""

import asyncio
import subprocess
import sys
import textwrap
import unittest


_PROGRAM = textwrap.dedent('''
    import asyncio, sys
    from unittest.mock import patch
    from magnet_provider import provider_process, provider_supervision

    async def run_provider(product, path, *, maximum_shutdown_drain_seconds):
        started = asyncio.Event()
        fatal = (SystemExit if sys.argv[1] == 'SystemExit' else KeyboardInterrupt)('PRIVATE_PROCESS_FATAL')

        async def hello(_pace):
            await started.wait()
            raise fatal

        async def sibling(_pace):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.02)
                print('SIBLING_JOINED', file=sys.stderr, flush=True)

        async def pace(_interrupt, _interval):
            return False

        try:
            return await provider_supervision.run_process_operations(
                pace, operations=(('hello', hello), ('other', sibling)), stop_event=asyncio.Event(),
            )
        finally:
            print('OWNER_FINALLY', file=sys.stderr, flush=True)

    with patch.object(provider_process, '_run_provider', run_provider):
        raise SystemExit(provider_process.main(None, [
            'run', '/unused', '--maximum-shutdown-drain-seconds', '2',
        ]))
''')

_FORCED_CLEANUP_PROGRAM = textwrap.dedent('''
    import asyncio, sys
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from magnet_provider import provider_process

    fatal = (SystemExit if sys.argv[1] == 'SystemExit' else KeyboardInterrupt)('PRIVATE_CLEANUP_FATAL')
    shared = SimpleNamespace(delivery=SimpleNamespace(endpoint=object(), exchange_seconds=1, retirement_seconds=1),
                             shutdown_drain_timeout_seconds=1, server_a_origin='https://api.example.test',
                             server_a_topology='dev-local', server_a_http_io_timeout_seconds=1,
                             server_a_retirement_seconds=1)
    lane = SimpleNamespace(implementation=SimpleNamespace(identity=SimpleNamespace(implementation_ref='fixture')))
    configured = SimpleNamespace(shared=shared, lanes=(lane,))
    settings = SimpleNamespace(identity=object(), http=SimpleNamespace(new_transport=Mock(return_value=object())),
                               expected_topology='dev-local')
    credential = SimpleNamespace(provider_ref='provider:fixture', profile='run')

    async def force_campaign(*args, force_close, **kwargs):
        await force_close()
        return 0

    async def failed_cleanup(*args, **kwargs):
        raise fatal

    async def final_cleanup(*args, **kwargs):
        print('FINAL_CLEANUP_JOINED', file=sys.stderr, flush=True)
        return ()

    def status(_path, _lanes, stop_event):
        return SimpleNamespace(stop_event=stop_event)

    with (patch.object(provider_process, '_load_startup_inputs', return_value=(configured, credential, b'credential')),
          patch.object(provider_process, '_load_server_https_settings', return_value=(object(), None)),
          patch.object(provider_process, '_prepare_api_settings', return_value=settings),
          patch.object(provider_process.AttemptClaims, 'live', return_value=Mock()),
          patch.object(provider_process, 'ProviderLifetime', return_value=Mock()),
          patch.object(provider_process, 'ProviderStatusBoard', side_effect=status),
          patch.object(provider_process, 'ProviderAPI', return_value=Mock()),
          patch.object(provider_process, 'AnalysisLaneService', return_value=Mock()),
          patch.object(provider_process, 'run_with_shutdown_drain', side_effect=force_campaign),
          patch.object(provider_process, 'close_server_and_services', side_effect=failed_cleanup),
          patch.object(provider_process, '_finish_provider_lifetime', side_effect=final_cleanup)):
        raise SystemExit(provider_process.main(None, [
            'run', '/unused', '--maximum-shutdown-drain-seconds', '2',
        ]))
''')

_CHECK_API_PROGRAM = textwrap.dedent('''
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock, patch
    from magnet_provider import provider_process
    fatal = (SystemExit if sys.argv[1] == 'SystemExit' else KeyboardInterrupt)('PRIVATE_API_RETIRE')
    async def retire(*args, **kwargs):
        print('API_RETIRE_ENTERED', file=sys.stderr, flush=True)
        raise fatal
    api = SimpleNamespace(jobs=AsyncMock(), retire=retire)
    lane = SimpleNamespace(implementation=SimpleNamespace(identity=SimpleNamespace(analysis_kind_ref='fixture')))
    configured = SimpleNamespace(shared=object(), lanes=(lane,))
    settings = SimpleNamespace(identity=object(), http=SimpleNamespace(new_transport=Mock(return_value=object())),
                               expected_topology='dev-local')
    with (patch.object(provider_process, '_load_startup_inputs', return_value=(configured, object(), b'credential')),
          patch.object(provider_process, '_load_server_https_settings', return_value=(object(), None)),
          patch.object(provider_process, '_prepare_api_settings', return_value=settings),
          patch.object(provider_process, 'ProviderAPI', return_value=api)):
        raise SystemExit(provider_process.main(None, [
            'check-api', '/unused', '--maximum-shutdown-drain-seconds', '2',
        ]))
''')

_BOOT_CLOSE_PROGRAM = textwrap.dedent('''
    import sys
    from unittest.mock import patch
    from magnet_provider import provider_process
    from magnet_provider.single_runner_boot_owner import SingleRunnerBootOwner
    fatal = (SystemExit if sys.argv[1] == 'SystemExit' else KeyboardInterrupt)('PRIVATE_BOOT_CLOSE')
    class Boot:
        is_reusable = True
        def observe_reusability(self): pass
        async def aclose(self):
            print('BOOT_CLOSE_ENTERED', file=sys.stderr, flush=True)
            raise fatal
    async def run_provider(product, path, *, maximum_shutdown_drain_seconds):
        async def open_boot(**kwargs): return Boot()
        owner = SingleRunnerBootOwner(resource_key='fixture', startup_timeout=1, open_boot=open_boot)
        await owner.ensure_ready()
        try:
            await owner.aclose()
        finally:
            print('BOOT_OWNER_FINALLY', file=sys.stderr, flush=True)
        return 0
    with patch.object(provider_process, '_run_provider', run_provider):
        raise SystemExit(provider_process.main(None, [
            'run', '/unused', '--maximum-shutdown-drain-seconds', '2',
        ]))
''')

_PHASE_PROGRAM = textwrap.dedent('''
    import importlib, sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock, patch
    sys.path.insert(0, '/test-suites/unit')
    from test_e01_e02_live_sessions import _admission
    from magnet_provider import provider_process
    label = sys.argv[2]
    binding = {
        'e01': 'e_01_jvae_nmrexp',
        'e02': 'e_02_ch_nmrexp',
        'g01': 'g_01_nmr_forward',
    }[label]
    processor = importlib.import_module('magnet_provider_bindings.' + binding + '.processor')
    identity = importlib.import_module('magnet_provider_bindings.' + binding + '.identity')
    fatal = (SystemExit if sys.argv[1] == 'SystemExit' else KeyboardInterrupt)('PRIVATE_PHASE_FATAL')

    async def run_provider(product, path, *, maximum_shutdown_drain_seconds):
        acknowledged, instructions = _admission(identity.ANALYSIS_KIND_REF)
        # Exercise the real product adapter, including its retained interpreter
        # callback contract. Only the shared model interpretation is injected.
        backend = Mock(ensure_ready=AsyncMock(), validate_model_input=AsyncMock(),
                       generate=AsyncMock(), predict=AsyncMock(), aclose=AsyncMock())
        endpoints = SimpleNamespace(retry_seconds=0)
        if label == 'g01':
            analysis = processor.AnalysisProcessor(
                analysis_kind_ref=identity.ANALYSIS_KIND_REF,
                interpreter_endpoints=endpoints, interpretation_timeout_seconds=1,
                runner_backend=backend,
            )
        else:
            adapter = (processor.E01AnalysisProcessor if label == 'e01'
                       else processor.AnalysisProcessor)
            analysis = adapter(
                interpreter_endpoints=endpoints, interpretation_timeout_seconds=1,
                generation_backend=backend,
            )
        session = analysis.create_session(
            authority=object(), report_availability=AsyncMock(),
            wait_before_retry=AsyncMock(),
        )
        try:
            # Autospec the actual shared interpreter, not a hand-written
            # duplicate of either the SDK or product-private call signature.
            with patch.object(processor, 'interpret', autospec=True,
                              side_effect=fatal) as shared_interpretation:
                await session.prepare(acknowledged, instructions, report_condition=AsyncMock())
        finally:
            await session.retire()
            print('PHASE_JOINED_' + label, file=sys.stderr, flush=True)
            assert session._request.job_input is instructions
            shared_interpretation.assert_awaited_once()
            kwargs = shared_interpretation.await_args.kwargs
            assert kwargs['provider_attempt_key'] == 'session-test-key'
            assert callable(kwargs['retain_interpretation'])
            assert callable(kwargs['retain_diagnostic_failure'])
            assert callable(kwargs['wait_for_interpreter_retirement'])
            backend.validate_model_input.assert_not_awaited()
            backend.generate.assert_not_awaited()
            backend.predict.assert_not_awaited()
        return 0

    with patch.object(provider_process, '_run_provider', run_provider):
        raise SystemExit(provider_process.main(None, [
            'run', '/unused', '--maximum-shutdown-drain-seconds', '2',
        ]))
''')

_RUNTIME_CLEANUP_PROGRAM = textwrap.dedent('''
    import asyncio, sys
    from unittest.mock import patch
    from magnet_provider import provider_process
    from magnet_provider.openai_chat_generation_runtime import OpenAIChatGenerationRuntime
    fatal = (SystemExit if sys.argv[1] == 'SystemExit' else KeyboardInterrupt)('PRIVATE_RUNTIME_FATAL')
    entered = asyncio.Event()
    class Endpoints:
        async def retire(self):
            await entered.wait()
            raise fatal
    class Backend:
        async def aclose(self):
            entered.set()
            await asyncio.sleep(0.05)
            print('BACKEND_RETIRED', file=sys.stderr, flush=True)
    async def run_provider(product, path, *, maximum_shutdown_drain_seconds):
        runtime = OpenAIChatGenerationRuntime()
        runtime.acquire(bind_interpreter_endpoints=Endpoints, open_generation_backend=Backend)
        await runtime.aclose()
        return 0
    with patch.object(provider_process, '_run_provider', run_provider):
        raise SystemExit(provider_process.main(None, [
            'run', '/unused', '--maximum-shutdown-drain-seconds', '2',
        ]))
''')

_ENDPOINT_CLEANUP_PROGRAM = textwrap.dedent('''
    import asyncio, sys
    from types import SimpleNamespace
    from unittest.mock import patch
    from magnet_provider import provider_process
    from magnet_provider.openai_chat_interpreter import OpenAIChatEndpoints
    fatal = (SystemExit if sys.argv[1] == 'SystemExit' else KeyboardInterrupt)('PRIVATE_ENDPOINT_FATAL')
    entered = asyncio.Event()
    class Call:
        def __init__(self, name, failing):
            self.endpoint = SimpleNamespace(spec=SimpleNamespace(configuration_id=name, model='fixture-model'))
            self.failing = failing
        def stop(self): pass
        async def complete(self, *args): pass
        async def retire(self):
            if self.failing:
                await entered.wait()
                raise fatal
            entered.set()
            await asyncio.sleep(0.05)
            print('SECOND_ENDPOINT_RETIRED', file=sys.stderr, flush=True)
    async def run_provider(product, path, *, maximum_shutdown_drain_seconds):
        endpoints = OpenAIChatEndpoints((), (), ())
        endpoints._interpretations.update((Call('first', True), Call('second', False)))
        await endpoints.retire()
        return 0
    with patch.object(provider_process, '_run_provider', run_provider):
        raise SystemExit(provider_process.main(None, [
            'run', '/unused', '--maximum-shutdown-drain-seconds', '2',
        ]))
''')

_NATIVE_BRIDGE_PROGRAM = textwrap.dedent('''
    import asyncio, sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from magnet_provider import interpreter, provider_process
    from magnet_provider.runner_session import NativeWorkerExited
    fatal = (SystemExit if sys.argv[1] == 'SystemExit' else KeyboardInterrupt)('PRIVATE_BRIDGE_FATAL')
    native = NativeWorkerExited(object(), EOFError('authored native exit'))
    class Owner:
        accepted_result = None
        retirement_confirmed = False
        failures = ()
        correction_failures = ()
        async def run(self, *args):
            raise native
        async def retire(self):
            print('BRIDGE_RETIRE_ENTERED', file=sys.stderr, flush=True)
            raise fatal
    class Endpoints:
        tools = ()
        secrets = ()
        identities = (('fixture', 'fixture-model'),)
        def new_interpretation(self, *, timeout_seconds):
            return Owner()
        def release_interpretation(self, owner, task):
            raise AssertionError('unconfirmed cleanup must remain owned')
    capability = SimpleNamespace(interpreter_prompt_path=interpreter._SYSTEM_PROMPT_PATH)
    async def run_provider(product, path, *, maximum_shutdown_drain_seconds):
        try:
            await interpreter.interpret(source_text='fixture', capability=capability,
                                        endpoints=Endpoints(), interpretation_timeout_seconds=1,
                                        report_endpoint_failure=lambda event: None,
                                        retain_diagnostic_failure=lambda failure: None)
        except NativeWorkerExited as observed:
            assert observed is native and observed.endpoint_cleanup is not None
            try:
                await asyncio.shield(observed.endpoint_cleanup)
            finally:
                print('BRIDGE_OWNER_FINALLY', file=sys.stderr, flush=True)
        return 0
    with patch.object(provider_process, '_run_provider', run_provider):
        raise SystemExit(provider_process.main(None, [
            'run', '/unused', '--maximum-shutdown-drain-seconds', '2',
        ]))
''')


class ProcessOperationTaskExitTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_endpoint_cleanup_after_native_exit_stays_owned(self):
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                result = await asyncio.to_thread(
                    subprocess.run, [sys.executable, '-B', '-c', _NATIVE_BRIDGE_PROGRAM, kind],
                    text=True, capture_output=True, timeout=8,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn('BRIDGE_RETIRE_ENTERED', output)
                self.assertIn('BRIDGE_OWNER_FINALLY', output)
                self.assertIn(kind, output)
                self.assertNotIn('PRIVATE_BRIDGE_FATAL', output)

    async def test_raw_endpoint_retirement_does_not_abandon_peer_endpoint(self):
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                result = await asyncio.to_thread(
                    subprocess.run, [sys.executable, '-B', '-c', _ENDPOINT_CLEANUP_PROGRAM, kind],
                    text=True, capture_output=True, timeout=8,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn('SECOND_ENDPOINT_RETIRED', output)
                self.assertIn(kind, output)
                self.assertNotIn('PRIVATE_ENDPOINT_FATAL', output)

    async def test_raw_endpoint_exit_does_not_abandon_backend_retirement(self):
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                result = await asyncio.to_thread(
                    subprocess.run, [sys.executable, '-B', '-c', _RUNTIME_CLEANUP_PROGRAM, kind],
                    text=True, capture_output=True, timeout=8,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn('BACKEND_RETIRED', output)
                self.assertIn(kind, output)
                self.assertNotIn('PRIVATE_RUNTIME_FATAL', output)

    async def test_raw_scientific_phase_exit_retains_owned_retirement(self):
        for label in ('e01', 'e02', 'g01'):
            for kind in ('SystemExit', 'KeyboardInterrupt'):
                with self.subTest(binding=label, kind=kind):
                    result = await asyncio.to_thread(
                        subprocess.run, [sys.executable, '-B', '-c', _PHASE_PROGRAM, kind, label],
                        text=True, capture_output=True, timeout=8,
                    )
                    output = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 2, output)
                    self.assertIn('PHASE_JOINED_' + label, output)
                    self.assertIn(
                        '"exception_type": "' + kind + '"', output,
                        "The provider must classify the injected process exit, not an earlier "
                        "fixture signature or adapter failure.",
                    )
                    self.assertNotIn('PRIVATE_PHASE_FATAL', output)

    async def test_raw_api_retirement_exit_uses_private_process_failure_boundary(self):
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                result = await asyncio.to_thread(
                    subprocess.run, [sys.executable, '-B', '-c', _CHECK_API_PROGRAM, kind],
                    text=True, capture_output=True, timeout=8,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn('API_RETIRE_ENTERED', output)
                self.assertIn(kind, output)
                self.assertNotIn('PRIVATE_API_RETIRE', output)

    async def test_raw_boot_retirement_exit_uses_private_process_failure_boundary(self):
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                result = await asyncio.to_thread(
                    subprocess.run, [sys.executable, '-B', '-c', _BOOT_CLOSE_PROGRAM, kind],
                    text=True, capture_output=True, timeout=8,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn('BOOT_CLOSE_ENTERED', output)
                self.assertIn('BOOT_OWNER_FINALLY', output)
                self.assertIn(kind, output)
                self.assertNotIn('PRIVATE_BOOT_CLOSE', output)

    async def test_raw_forced_cleanup_exit_still_joins_final_owner(self):
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                result = await asyncio.to_thread(
                    subprocess.run, [sys.executable, '-B', '-c', _FORCED_CLEANUP_PROGRAM, kind],
                    text=True, capture_output=True, timeout=8,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn('FINAL_CLEANUP_JOINED', output)
                self.assertIn(kind, output)
                self.assertNotIn('PRIVATE_CLEANUP_FATAL', output)

    async def test_raw_process_exit_waits_for_sibling_and_private_failure_reporting(self):
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                result = await asyncio.to_thread(
                    subprocess.run, [sys.executable, '-B', '-c', _PROGRAM, kind],
                    text=True, capture_output=True, timeout=8,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn('SIBLING_JOINED', output)
                self.assertIn('OWNER_FINALLY', output)
                self.assertIn(kind, output)
                self.assertNotIn('PRIVATE_PROCESS_FATAL', output)
