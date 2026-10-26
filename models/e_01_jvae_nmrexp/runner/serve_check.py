"""Exercise the provider-to-runner production composition with one real boot."""

from __future__ import annotations

from magnet_provider_bindings.e_01_jvae_nmrexp import processor as tool_owner
from magnet_provider.openai_chat_interpreter import _interpreter_tools

from provider_core.job_input import FeedInputFacts, INPUT_SCHEMA

from provider_core.result_verbosity import ResultVerbosity

import asyncio
from hashlib import sha256
import json
import math
from pathlib import Path
from time import monotonic

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.analysis_contract import (
    AnalysisRequest,
    AnalysisSucceeded,
)
from magnet_provider.attempt_progress import AttemptProgressPhase
from magnet_provider.attempt_outcome import prepare_attempt_complete
from magnet_provider.canonical_json import parse_canonical_json_bytes
from base64 import b64decode
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import E01AnalysisProcessor
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01ModelInputRejected,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend import (
    E01UnixRunnerBackend,
)
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.identity import (
    RUNNER_SOCKET_PATH,
)
from magnet_provider.interpreter import (
    InterpreterEndpoint,
)
from provider_core.job_input import VerifiedJobInput


_INPUT_PATH = Path(__file__).with_name("serve-check-input.json")
_SOURCE_TEXT = "composition check input"


class _AuthoredContext:
    """This scripted proof endpoint owns no sockets or background I/O."""

    def __init__(self, configuration_id, model):
        self.identity = json.dumps({"configuration_id": configuration_id, "model": model}).encode()
        self.tools = _interpreter_tools(
            submit_interpretation_description=tool_owner.SUBMIT_INTERPRETATION_DESCRIPTION,
            submit_interpretation_value_schema=tool_owner.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
            report_input_problem_description=tool_owner.REPORT_INPUT_PROBLEM_DESCRIPTION,
        )
        self.secrets = ()

    @property
    def retirement_confirmed(self):
        return True

    async def retire(self):
        pass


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
            "provider attach-to-ready (Docker startup excluded): "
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
            provider_attempt_key="serve-check-rejected",
            result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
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
            _tools,
        ) -> dict[str, object]:
            if (
                [message.get("role") for message in prompt]
                != ["system", "user", "user"]
                or prompt[-1].get("content") != _SOURCE_TEXT
            ):
                raise AssertionError("processor passed unexpected interpreter facts")
            arguments = {"value": interpreted.as_json_dict(), "verbosity": verbosity.value}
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
            return assistant_message

        processor = E01AnalysisProcessor(
            interpreter_endpoints=(
                InterpreterEndpoint(
                    "serve-check",
                    "scripted",
                    interpreter_call,
                    conversation=_AuthoredContext("serve-check", "scripted"),
                ),
            ),
            interpretation_timeout_seconds=30,
            generation_backend=backend,
        )
        documents = {}
        for verbosity in ResultVerbosity:
            progress = _RecordingProgress()
            result = await processor.process(
                _analysis_request(),
                progress=progress,
            )
            if type(result) is not AnalysisSucceeded:
                raise AssertionError("production composition did not return success")
            document = json.loads(result.canonical_result)
            candidates = document["candidates"]
            assert candidates
            for candidate in candidates:
                assert math.isfinite(candidate["log_probability"])
                assert type(candidate["token_count"]) is int and candidate["token_count"] > 0
                assert type(candidate["terminated"]) is bool
                assert "smiles" in candidate
                assert ("token_ids" in candidate) == (verbosity is ResultVerbosity.MAX)
                assert ("tokens" in candidate) == (verbosity is ResultVerbosity.MAX)
            means = [row["log_probability"] / row["token_count"] for row in candidates]
            assert means == sorted(means, reverse=True)
            command = prepare_attempt_complete(
                execution_attempt_ref="execution_attempt:sha256:" + "a" * 64,
                result_schema_id=result.result_schema_id, canonical_result=result.canonical_result,
            )
            assert b64decode(parse_canonical_json_bytes(command.canonical_body)["canonical_result_base64"]) == result.canonical_result
            if progress.phases != [
                AttemptProgressPhase.PREPARING,
                AttemptProgressPhase.RUNNING,
            ]:
                raise AssertionError("processor progress phases drifted")
            assert document["verbosity"] == verbosity.value
            assert ("model_input" in document) == (verbosity is not ResultVerbosity.LOW)
            documents[verbosity] = document
        complete = documents[ResultVerbosity.MAX]["candidates"]
        for document in documents.values():
            assert len(document["candidates"]) == len(complete)
            for actual, full in zip(document["candidates"], complete, strict=True):
                assert actual == {key: full[key] for key in actual}
    finally:
        # Closing the Unix backend is the production shutdown signal. The
        # host check subsequently requires the supervisor's owner-loss status.
        await backend.aclose()


def _analysis_request() -> AnalysisRequest:
    exact_input = _SOURCE_TEXT.encode("utf-8")
    return AnalysisRequest(
        provider_attempt_key="serve-check-succeeded",
        job_input=VerifiedJobInput(
            identity=FeedInputFacts(
                job_ref="job:serve-check",
                input_schema_id=INPUT_SCHEMA,
                input_fingerprint="sha256:" + sha256(exact_input).hexdigest(),
                input_byte_length=len(exact_input),
            ),
            specification_bytes=_SOURCE_TEXT.encode("utf-8"),
        ),
    )


class _RecordingProgress:
    def __init__(self) -> None:
        self.phases: list[AttemptProgressPhase] = []

    async def report(self, phase: AttemptProgressPhase) -> None:
        self.phases.append(phase)


def main() -> None:
    asyncio.run(_check())
    print("provider-to-runner composition OK", flush=True)


if __name__ == "__main__":
    main()
