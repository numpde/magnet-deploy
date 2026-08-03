from __future__ import annotations

import asyncio
from hashlib import sha256
import unittest
from unittest.mock import AsyncMock, Mock, patch, sentinel

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.attempt_progress import AttemptProgressPhase
from magnet_provider.analysis_contract import (
    AnalysisIndeterminate,
    AnalysisRequest,
    ClassifiedAnalysisFailure,
)
from magnet_provider.interpreter import InterpretationResult
from magnet_provider.job_input import VerifiedJobInput
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GeneratedCandidate,
    E01GenerationFailure,
    E01GenerationIndeterminate,
    E01GenerationResult,
    E01GenerationSucceeded,
    E01GenerationUnavailable,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner import E01Runtime


_RUNTIME_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner"
_PROCESSOR_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.processor"


class _EndpointOwner:
    endpoints = (sentinel.endpoint,)

    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self._events = events
        self._fail = fail

    async def join_response_releases(self) -> None:
        self._events.append("release_join")
        if self._fail:
            raise RuntimeError("release join failed")


class _CloseOwner:
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail: bool = False,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self._name = name
        self._events = events
        self._fail = fail
        self._started = started
        self._release = release
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        if self._started is not None:
            self._started.set()
        if self._release is not None:
            await self._release.wait()
        await asyncio.sleep(0)
        self._events.append(self._name)
        if self._fail:
            raise RuntimeError(f"{self._name} failed")


class _InMemoryBackend(_CloseOwner):
    def __init__(
        self,
        events: list[str],
        *,
        result: E01GenerationResult | E01GenerationIndeterminate | None = None,
        readiness_error: E01GenerationUnavailable | None = None,
        **options: object,
    ) -> None:
        super().__init__("backend_close", events, **options)
        self.result = (
            E01GenerationFailure.REQUEST_REJECTED
            if result is None
            else result
        )
        self.readiness_error = readiness_error
        self.readiness_calls = 0
        self.generation_calls: list[
            tuple[Client1HNmrInput, GenerationIntent, str]
        ] = []

    async def ensure_ready(self) -> None:
        self.readiness_calls += 1
        if self.readiness_error is not None:
            raise self.readiness_error

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        generation_intent: GenerationIntent,
        provider_attempt_key: str,
    ) -> E01GenerationResult:
        self.generation_calls.append(
            (client_input, generation_intent, provider_attempt_key)
        )
        if isinstance(self.result, E01GenerationIndeterminate):
            raise self.result
        return self.result


class E01RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unactivated_owners_support_both_cleanup_ports(self) -> None:
        await E01Runtime().interrupt()
        await E01Runtime().aclose()

    def test_activation_retains_exact_backend_after_interpreter(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        backend = _InMemoryBackend(events)

        def open_http(**_arguments: object) -> object:
            events.append("http")
            return sentinel.http

        def bind(**_arguments: object) -> _EndpointOwner:
            events.append("bind")
            return endpoints

        def open_backend() -> _InMemoryBackend:
            events.append("backend")
            return backend

        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            side_effect=open_http,
        ) as http, patch(
            f"{_RUNTIME_MODULE}.E01AnalysisProcessor",
            return_value=sentinel.processor,
        ) as construct_processor:
            result = E01Runtime().activate(
                bind_interpreter_endpoints=bind,
                interpretation_timeout_seconds=7,
                open_generation_backend=open_backend,
            )

        self.assertIs(result, sentinel.processor)
        self.assertEqual(events, ["http", "bind", "backend"])
        http.assert_called_once_with(timeout=None, trust_env=False)
        construct_processor.assert_called_once_with(
            interpreter_endpoints=endpoints.endpoints,
            interpretation_timeout_seconds=7,
            generation_backend=backend,
        )

    async def test_alternate_backend_runs_through_the_processor_and_closes(
        self,
    ) -> None:
        events: list[str] = []
        backend = _InMemoryBackend(
            events,
            result=E01GenerationSucceeded(
                candidates=(E01GeneratedCandidate("C", (7,), ("C",)),),
                decode={"num_return_sequences": 1},
                model_input={"atom_counts": {"C": 1, "H": 4}},
                seed=41,
            ),
        )
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        model_input = Client1HNmrInput.from_json_dict(
            {
                "atom_counts": {"C": 1, "H": 4},
                "nmr": {
                    "mhz": 400.0,
                    "peaks": [
                        {
                            "integral": 4.0,
                            "j_vals": [],
                            "multiplicity": "s",
                            "shift_hi": 1.0,
                            "shift_lo": 1.0,
                        }
                    ],
                    "solvent": "CDCl3",
                },
            }
        )
        interpreted = Mock(
            model_input=model_input,
            generation_intent=GenerationIntent(),
        )
        interpretation = InterpretationResult(
            value=interpreted,
            configuration_id="memory",
            attempted_configuration_ids=("memory",),
            model="in-memory",
        )
        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ):
            runtime = E01Runtime()
            processor = _activate(runtime, Mock(return_value=endpoints), backend)

        self.assertTrue(await processor.ensure_ready())
        progress = AsyncMock()
        with patch(
            f"{_PROCESSOR_MODULE}.interpret",
            new=AsyncMock(return_value=interpretation),
        ):
            result = await processor.process(
                _analysis_request(),
                progress=progress,
            )

        self.assertEqual(
            result.canonical_result,
            b'{"branch":"nmr","candidates":[{"index":0,"text":"C",'
            b'"token_ids":[7],"tokens":["C"]}],"decode":'
            b'{"num_return_sequences":1},"interpretation":'
            b'{"attempted_configuration_ids":["memory"],'
            b'"configuration_id":"memory","model":"in-memory"},'
            b'"model_input":{"atom_counts":{"C":1,"H":4}},'
            b'"provider_attempt_key":"runtime-backend-test",'
            b'"schema_id":"magnet.e01.generation_observation.v1",'
            b'"seed":41}',
        )
        self.assertEqual(backend.readiness_calls, 1)
        self.assertEqual(
            backend.generation_calls,
            [(model_input, GenerationIntent(), "runtime-backend-test")],
        )
        self.assertEqual(
            [item.args[0] for item in progress.report.await_args_list],
            [AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING],
        )
        await runtime.aclose()
        self.assertEqual(backend.close_calls, 1)

    async def test_alternate_backend_uses_every_semantic_absence_result(
        self,
    ) -> None:
        model_input = Client1HNmrInput.from_json_dict(
            {
                "atom_counts": {"C": 1, "H": 4},
                "nmr": {
                    "mhz": 400.0,
                    "peaks": [
                        {
                            "integral": 4.0,
                            "j_vals": [],
                            "multiplicity": "s",
                            "shift_hi": 1.0,
                            "shift_lo": 1.0,
                        }
                    ],
                    "solvent": "CDCl3",
                },
            }
        )
        interpretation = InterpretationResult(
            value=Mock(
                model_input=model_input,
                generation_intent=GenerationIntent(),
            ),
            configuration_id="memory",
            attempted_configuration_ids=("memory",),
            model="in-memory",
        )
        cases = (
            (
                E01GenerationFailure.REQUEST_REJECTED,
                ClassifiedAnalysisFailure,
                "runner_request_rejected",
            ),
            (
                E01GenerationFailure.EXECUTION_FAILED,
                ClassifiedAnalysisFailure,
                "runner_execution_failed",
            ),
            (E01GenerationIndeterminate(), AnalysisIndeterminate, None),
        )
        for generation, expected_type, expected_kind in cases:
            with self.subTest(generation=generation):
                events: list[str] = []
                backend = _InMemoryBackend(events, result=generation)
                runtime = E01Runtime()
                with patch(
                    f"{_RUNTIME_MODULE}.httpx.AsyncClient",
                    return_value=_CloseOwner("http_close", events),
                ):
                    processor = _activate(
                        runtime,
                        Mock(return_value=_EndpointOwner(events)),
                        backend,
                    )
                with patch(
                    f"{_PROCESSOR_MODULE}.interpret",
                    new=AsyncMock(return_value=interpretation),
                ):
                    result = await processor.process(
                        _analysis_request(),
                        progress=AsyncMock(),
                    )

                self.assertIs(type(result), expected_type)
                if expected_kind is not None:
                    self.assertEqual(result.kind, expected_kind)
                await runtime.aclose()

        events = []
        unavailable_backend = _InMemoryBackend(
            events,
            readiness_error=E01GenerationUnavailable(),
        )
        runtime = E01Runtime()
        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=_CloseOwner("http_close", events),
        ):
            processor = _activate(
                runtime,
                Mock(return_value=_EndpointOwner(events)),
                unavailable_backend,
            )
        self.assertFalse(await processor.ensure_ready())
        await runtime.aclose()

    async def test_interpreter_failure_prevents_backend_construction(self) -> None:
        events: list[str] = []
        http = _CloseOwner("http_close", events)
        open_backend = Mock()
        runtime = E01Runtime()
        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ), self.assertRaisesRegex(ValueError, "endpoints invalid"):
            runtime.activate(
                bind_interpreter_endpoints=Mock(
                    side_effect=ValueError("endpoints invalid")
                ),
                interpretation_timeout_seconds=7,
                open_generation_backend=open_backend,
            )

        open_backend.assert_not_called()
        await runtime.aclose()
        self.assertEqual(events, ["http_close"])

    async def test_backend_construction_failure_retains_interpreter(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        runtime = E01Runtime()
        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ), self.assertRaisesRegex(ValueError, "backend invalid"):
            runtime.activate(
                bind_interpreter_endpoints=Mock(return_value=endpoints),
                interpretation_timeout_seconds=7,
                open_generation_backend=Mock(
                    side_effect=ValueError("backend invalid")
                ),
            )

        await runtime.aclose()
        self.assertEqual(events, ["release_join", "http_close"])

    async def test_invalid_backend_is_rejected_before_processor(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        invalid_backend = Mock(ensure_ready=AsyncMock(), generate=AsyncMock())
        invalid_backend.aclose = None
        runtime = E01Runtime()
        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ), patch(f"{_RUNTIME_MODULE}.E01AnalysisProcessor") as processor:
            with self.assertRaisesRegex(
                TypeError,
                "E01 generation backend aclose must be callable",
            ):
                runtime.activate(
                    bind_interpreter_endpoints=Mock(return_value=endpoints),
                    interpretation_timeout_seconds=7,
                    open_generation_backend=Mock(
                        return_value=invalid_backend
                    ),
                )

        processor.assert_not_called()
        await runtime.aclose()
        self.assertEqual(events, ["release_join", "http_close"])

    def test_rejects_repeated_activation(self) -> None:
        runtime = E01Runtime()
        first_backend = Mock()
        first_factory = Mock(return_value=first_backend)
        second_factory = Mock()
        with patch(f"{_RUNTIME_MODULE}.httpx.AsyncClient"), patch(
            f"{_RUNTIME_MODULE}.E01AnalysisProcessor"
        ):
            runtime.activate(
                bind_interpreter_endpoints=Mock(
                    return_value=_EndpointOwner([])
                ),
                interpretation_timeout_seconds=7,
                open_generation_backend=first_factory,
            )
            with self.assertRaisesRegex(
                RuntimeError,
                "preparation is not available",
            ):
                runtime.activate(
                    bind_interpreter_endpoints=Mock(
                        return_value=_EndpointOwner([])
                    ),
                    interpretation_timeout_seconds=7,
                    open_generation_backend=second_factory,
                )

        first_factory.assert_called_once_with()
        second_factory.assert_not_called()

    async def test_processor_failure_keeps_backend_closable(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        backend = _InMemoryBackend(events)
        runtime = E01Runtime()
        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ), patch(
            f"{_RUNTIME_MODULE}.E01AnalysisProcessor",
            side_effect=ValueError("processor invalid"),
        ), self.assertRaisesRegex(ValueError, "processor invalid"):
            _activate(runtime, Mock(return_value=endpoints), backend)

        await runtime.aclose()
        self.assertEqual(events[0], "release_join")
        self.assertEqual(set(events[1:]), {"http_close", "backend_close"})
        self.assertEqual(backend.close_calls, 1)

    async def test_graceful_close_attempts_all_children_and_names_failures(
        self,
    ) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events, fail=True)
        http = _CloseOwner("http_close", events, fail=True)
        backend = _InMemoryBackend(events, fail=True)
        runtime = _activated_runtime(http, endpoints, backend)

        with self.assertRaises(AnalysisRuntimeCleanupError) as raised:
            await runtime.aclose()

        self.assertEqual(events[0], "release_join")
        self.assertEqual(set(events[1:]), {"http_close", "backend_close"})
        self.assertEqual(
            raised.exception.operations,
            (
                "interpreter_response_release_join",
                "interpreter_http_close",
                "generation_backend_close",
            ),
        )

    async def test_interrupt_precedes_release_join_and_local_close_is_once(
        self,
    ) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        backend = _InMemoryBackend(events)
        runtime = _activated_runtime(http, endpoints, backend)

        await runtime.interrupt()
        self.assertNotIn("release_join", events)
        await runtime.aclose()

        self.assertEqual(events[-1], "release_join")
        self.assertEqual((http.close_calls, backend.close_calls), (1, 1))

    async def test_backend_and_interpreter_close_start_together(self) -> None:
        events: list[str] = []
        http_started = asyncio.Event()
        backend_started = asyncio.Event()
        release = asyncio.Event()
        http = _CloseOwner(
            "http_close",
            events,
            started=http_started,
            release=release,
        )
        backend = _InMemoryBackend(
            events,
            started=backend_started,
            release=release,
        )
        runtime = _activated_runtime(http, _EndpointOwner(events), backend)

        closing = asyncio.create_task(runtime.aclose())
        await asyncio.gather(http_started.wait(), backend_started.wait())
        self.assertFalse(closing.done())
        release.set()
        await closing

    async def test_cancelled_close_joins_both_children_once(self) -> None:
        events: list[str] = []
        http_started = asyncio.Event()
        backend_started = asyncio.Event()
        release = asyncio.Event()
        http = _CloseOwner(
            "http_close",
            events,
            started=http_started,
            release=release,
        )
        backend = _InMemoryBackend(
            events,
            started=backend_started,
        )
        runtime = _activated_runtime(http, _EndpointOwner(events), backend)

        closing = asyncio.create_task(runtime.aclose())
        await asyncio.gather(http_started.wait(), backend_started.wait())
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        self.assertFalse(closing.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        await runtime.aclose()
        self.assertEqual((http.close_calls, backend.close_calls), (1, 1))


def _activate(
    runtime: E01Runtime,
    bind_endpoints: Mock,
    backend: object,
):
    return runtime.activate(
        bind_interpreter_endpoints=bind_endpoints,
        interpretation_timeout_seconds=7,
        open_generation_backend=Mock(return_value=backend),
    )


def _activated_runtime(
    http: object,
    endpoints: _EndpointOwner,
    backend: object,
) -> E01Runtime:
    runtime = E01Runtime()
    with patch(
        f"{_RUNTIME_MODULE}.httpx.AsyncClient",
        return_value=http,
    ), patch(f"{_RUNTIME_MODULE}.E01AnalysisProcessor"):
        _activate(runtime, Mock(return_value=endpoints), backend)
    return runtime


def _analysis_request() -> AnalysisRequest:
    source = "runtime backend substitution"
    exact = source.encode("utf-8")
    return AnalysisRequest(
        provider_attempt_key="runtime-backend-test",
        job_input=VerifiedJobInput(
            job_ref="job:runtime-backend-test",
            input_fingerprint="sha256:" + sha256(exact).hexdigest(),
            input_byte_length=len(exact),
            specification_text=source,
        ),
    )


if __name__ == "__main__":
    unittest.main()
