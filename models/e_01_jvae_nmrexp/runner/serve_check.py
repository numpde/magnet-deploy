"""Exercise SDK scientific sessions and runner composition with one real boot.

The acknowledgement is an authored local fixture. No API START, progress update
or publication occurs; interpretation uses the fixed scripted endpoint below.
"""

from __future__ import annotations

from magnet_provider_bindings.e_01_jvae_nmrexp import processor as tool_owner
from magnet_provider.openai_chat_interpreter import _interpreter_tools

from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, INPUT_SCHEMA

from provider_core.result_verbosity import ResultVerbosity

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import json
import math
from pathlib import Path
from time import monotonic

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.analysis_contract import RunAuthority
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity
from provider_core.analysis import AnalysisFailure, AnalysisSuccess
from provider_core.attempt_record import RecoveryScope, StartPending, acknowledge_start
from provider_core.adapters.nmr.v1.attempt_request import start_body
from provider_core.validation.upstream.nmr.v1.attempt_response import AttemptAdmission
from provider_core.adapters.nmr.v1.attempt_request import complete_body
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
from provider_core.interpreter import Interpreter
from provider_core.validation.upstream.nmr.v1.job_input import VerifiedJobInput
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import POLICY_PATH, parse_e01_analysis_failure_policy


_INPUT_PATH = Path(__file__).with_name("serve-check-input.json")
_SOURCE_TEXT = "composition check input"


class _AuthoredContext:
    """This scripted proof endpoint owns no sockets or background I/O."""

    def __init__(self, configuration_id, model, complete):
        self.identities = ((configuration_id, model),)
        self._complete = complete
        self.identity = json.dumps({"configuration_id": configuration_id, "model": model}).encode()
        self.tools = _interpreter_tools(
            submit_interpretation_description=tool_owner.SUBMIT_INTERPRETATION_DESCRIPTION,
            submit_interpretation_strict=tool_owner.SUBMIT_INTERPRETATION_STRICT,
            submit_interpretation_value_schema=tool_owner.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
            report_interpretation_problem_description=tool_owner.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
        )
        self.secrets = ()

    def new_interpretation(self, *, timeout_seconds):
        return Interpreter((lambda **_grant: self,), timeout_seconds=timeout_seconds,
                           context_bytes=1024 * 1024, secrets=())

    def release_interpretation(self, owner, run_task):
        assert run_task.done() and owner.retirement_confirmed

    async def complete(self, messages, tools, *, not_after):
        return await self._complete(messages, tools)

    @property
    def retirement_confirmed(self):
        return True

    async def retire(self):
        pass


async def _check() -> None:
    semantic_value = json.loads(_INPUT_PATH.read_bytes())
    interpreted = Client1HNmrInput.from_json_dict(semantic_value)
    backend = E01UnixRunnerBackend(
        max_retries=0,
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
            report_condition=_local_condition,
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
                [message.get("role") for message in prompt[:3]]
                != ["system", "user", "user"]
                or prompt[2].get("content") != _SOURCE_TEXT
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
            interpreter_endpoints=_AuthoredContext("serve-check", "scripted", interpreter_call),
            interpretation_timeout_seconds=30,
            generation_backend=backend,
        )
        failure_policy = parse_e01_analysis_failure_policy(POLICY_PATH.read_bytes())
        documents = {}
        for verbosity in ResultVerbosity:
            acknowledged, instructions, authority = _local_attempt(processor.analysis_kind_ref, failure_policy)
            session = processor.create_session(
                authority=authority, report_availability=_report_availability, wait_before_retry=_stop_retry,
            )
            try:
                prepared = await session.prepare(acknowledged, instructions, report_condition=_local_condition)
                if type(prepared) is AnalysisFailure:
                    result = prepared
                else:
                    result = await session.execute(prepared, report_condition=_local_condition)
            finally:
                await session.retire()
            if type(result) is not AnalysisSuccess:
                raise AssertionError("production composition did not return success")
            document = json.loads(result.content)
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
            command = complete_body(
                execution_attempt_ref="execution_attempt:sha256:" + "a" * 64,
                result_schema_id=result.result_schema_id, result=result.content,
            )
            assert b64decode(json.loads(command)["canonical_result_base64"]) == result.content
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


def _local_attempt(analysis_kind_ref, failure_policy):
    """Author one local admission without claiming an API-issued acknowledgement."""
    exact_input = _SOURCE_TEXT.encode("utf-8")
    facts = FeedInputFacts(
        job_ref="job:serve-check", input_schema_id=INPUT_SCHEMA,
        input_fingerprint="sha256:" + sha256(exact_input).hexdigest(), input_byte_length=len(exact_input),
    )
    instructions = VerifiedJobInput(identity=facts, specification_bytes=exact_input)
    scope = RecoveryScope("https://serve-check.invalid", "provider:serve-check", "serve-check", "serve-check")
    pending = StartPending(scope, analysis_kind_ref, facts, start_body(facts.job_ref, "serve-check-succeeded"))
    admitted_at = datetime(2026, 10, 27, tzinfo=UTC)
    acknowledged = acknowledge_start(pending, AttemptAdmission(
        execution_attempt_ref="execution_attempt:sha256:" + "a" * 64,
        job_ref=facts.job_ref, analysis_kind_ref=analysis_kind_ref, provider_ref=scope.provider_ref,
        state="in_progress", started_at=admitted_at, replayed=False,
    ))
    authority = RunAuthority(
        RunGenerationIdentity(scope.provider_ref, analysis_kind_ref, scope.generation_id, CreatedAtWindow(admitted_at)),
        tool_owner.RESULT_SCHEMA_ID, tool_owner.MAX_RESULT_BYTES, failure_policy,
    )
    return acknowledged, instructions, authority


async def _report_availability(_available: bool) -> bool:
    return True


async def _stop_retry() -> bool:
    return False


class _LocalCondition:
    """Own permission and condition reporting for this standalone proof."""

    async def __call__(self, _condition_code) -> None:
        """The proof has no Server A condition to publish."""

    def require_execution(self) -> None:
        task = asyncio.current_task()
        if task is None or task.cancelling():
            raise RuntimeError("Cannot submit the standalone runner check: its owning task is stopping.")


_local_condition = _LocalCondition()


def main() -> None:
    asyncio.run(_check())
    print("provider-to-runner composition OK", flush=True)


if __name__ == "__main__":
    main()
