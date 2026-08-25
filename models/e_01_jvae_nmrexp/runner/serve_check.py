"""Exercise the provider-to-runner production composition with one real boot."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.analysis_contract import (
    AnalysisRequest,
    AnalysisSucceeded,
)
from magnet_provider.attempt_progress import AttemptProgressPhase
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import E01AnalysisProcessor
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01ModelInputRejected,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend import (
    E01UnixRunnerBackend,
)
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.identity import (
    RUNNER_SOCKET_PATH,
)
from magnet_provider.interpreter import (
    InterpreterEndpoint,
    InterpreterToolInvocation,
    InterpreterTurn,
)
from magnet_provider.job_input import VerifiedJobInput


_INPUT_PATH = Path(__file__).with_name("serve-check-input.json")
_SOURCE_TEXT = "E01 composition check input"


async def _check() -> None:
    semantic_value = json.loads(_INPUT_PATH.read_bytes())
    interpreted = Client1HNmrInput.from_json_dict(semantic_value)
    backend = E01UnixRunnerBackend(
        socket_path=RUNNER_SOCKET_PATH,
        # This proof owns the measured provider-attach boundary. Inference may
        # still consume the independent request timeout below.
        startup_timeout=45,
        request_timeout=180,
    )
    try:
        # Time the provider-owned readiness boundary, after Compose has already
        # started this check container; Docker setup is not runner boot time.
        attach_started = monotonic()
        await backend.ensure_ready()
        attach_seconds = monotonic() - attach_started
        print(
            "E01 provider attach-to-ready (Docker startup excluded): "
            f"{attach_seconds:.3f} s",
            flush=True,
        )

        # A loaded-vocabulary rejection is terminal for this request but must
        # preserve the boot. The following full processor call proves reuse.
        rejected = Client1HNmrInput.from_json_dict(
            semantic_value
            | {
                "nmr": semantic_value["nmr"]
                | {"solvent": "not-in-loaded-vocabulary"}
            }
        )
        result = await backend.generate(
            client_input=rejected,
            generation_intent=GenerationIntent(),
            provider_attempt_key="serve-check-rejected",
        )
        if not isinstance(result, E01ModelInputRejected):
            raise AssertionError("loaded-vocabulary rejection was not classified")
        if (
            "solvent='not-in-loaded-vocabulary' has no loaded mapping"
            not in result.diagnostic
            or "Loaded solvent values are " not in result.diagnostic
            or not result.diagnostic.endswith(
                "do not guess or replace a known value with a missing value."
            )
        ):
            raise AssertionError(
                "loaded-vocabulary rejection lost its diagnostic evidence"
            )

        async def interpreter_call(
            prompt: list[dict[str, object]],
        ) -> InterpreterTurn:
            if (
                [message.get("role") for message in prompt]
                != ["system", "user", "user"]
                or prompt[-1].get("content") != _SOURCE_TEXT
            ):
                raise AssertionError("processor passed unexpected interpreter facts")
            arguments = {"value": interpreted.as_json_dict()}
            assistant_message: dict[str, object] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "serve-check-call",
                        "type": "function",
                        "function": {
                            "name": "submit_interpretation",
                            "arguments": json.dumps(arguments),
                        },
                    }
                ],
            }
            return InterpreterTurn(
                assistant_message=assistant_message,
                invocation=InterpreterToolInvocation(
                    "submit_interpretation",
                    arguments,
                ),
                tool_call_ids=("serve-check-call",),
            )

        processor = E01AnalysisProcessor(
            interpreter_endpoints=(
                InterpreterEndpoint(
                    "serve-check",
                    "scripted",
                    interpreter_call,
                ),
            ),
            interpretation_timeout_seconds=30,
            generation_backend=backend,
        )
        progress = _RecordingProgress()
        result = await processor.process(
            _analysis_request(),
            progress=progress,
        )
        if type(result) is not AnalysisSucceeded:
            raise AssertionError("production composition did not return success")
        if progress.phases != [
            AttemptProgressPhase.PREPARING,
            AttemptProgressPhase.RUNNING,
        ]:
            raise AssertionError("processor progress phases drifted")
    finally:
        # Closing the Unix backend is the production shutdown signal. The
        # host check subsequently requires the supervisor's owner-loss status.
        await backend.aclose()


def _analysis_request() -> AnalysisRequest:
    exact_input = _SOURCE_TEXT.encode("utf-8")
    return AnalysisRequest(
        provider_attempt_key="serve-check-succeeded",
        job_input=VerifiedJobInput(
            job_ref="job:serve-check",
            input_fingerprint="sha256:" + sha256(exact_input).hexdigest(),
            input_byte_length=len(exact_input),
            specification_text=_SOURCE_TEXT,
        ),
    )


class _RecordingProgress:
    def __init__(self) -> None:
        self.phases: list[AttemptProgressPhase] = []

    async def report(self, phase: AttemptProgressPhase) -> None:
        self.phases.append(phase)


def main() -> None:
    asyncio.run(_check())
    print("E01 provider-to-runner composition OK", flush=True)


if __name__ == "__main__":
    main()
