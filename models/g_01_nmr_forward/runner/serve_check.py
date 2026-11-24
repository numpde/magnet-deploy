"""Exercise G01's interpreted SDK session with one warm native runner boot.

Adapt E02's dependency-light probe for shared-solvent H/C prediction requests,
rejection and reuse. Atom correspondence must remain stable; numerical parity
and CUDA repeatability are separate proofs, not inferred from valid frames.
Failure reasons are checked in locally encoded Attempt-fail command bytes.
Acknowledgements below are authored fixtures; no START or terminal API command
is sent and no API receipt is observed. This probe reads the reviewed in-tree config
example, not IMPLEMENTATION.prepare's installed absolute operator document,
and does not run AnalysisLaneService or publish provider hello. An explicitly
scripted interpreter keeps this runner proof offline and credential-free;
the composed provider proof establishes the HTTP interpreter handoff.
"""

from __future__ import annotations

from magnet_provider_bindings.g_01_nmr_forward import processor as tool_owner
from magnet_provider.openai_chat_interpreter import _interpreter_tools

from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, INPUT_SCHEMA

import asyncio
from datetime import UTC, datetime
import json
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import cast

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput

from magnet_provider.analysis_contract import (
    AnalysisFailurePolicy, ClassifiedAnalysisFailure, RunAuthority,
)
from provider_core.adapters.nmr.v1.attempt_request import fail_body
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity
from provider_core.analysis import AnalysisFailure, AnalysisSuccess
from provider_core.attempt_record import RecoveryScope, StartPending, acknowledge_start
from provider_core.adapters.nmr.v1.attempt_request import start_body
from provider_core.validation.upstream.nmr.v1.attempt_response import AttemptAdmission
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes, parse_canonical_json_bytes
from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS
from provider_core.validation.upstream.nmr.v1.job_input import VerifiedJobInput
from provider_core.interpreter import Interpreter
from magnet_provider.runner_session import RunnerTerminalOutcome
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.g_01_nmr_forward.binding import IMPLEMENTATION
from magnet_provider_bindings.g_01_nmr_forward.binding_config_v2 import parse_binding_config_v2
from magnet_provider_bindings.g_01_nmr_forward.processor import AnalysisProcessor, UnixRunnerBackend
from magnet_provider_bindings.g_01_nmr_forward.identity import IMPLEMENTATION_REF
from magnet_runner_contracts.runner_g_01_nmr_forward.identity import RUNNER_SOCKET_NAME


_PRIVATE = "private-g01-runtime-rejection-marker"


def main() -> None:
    """Attach once, exercise the loaded session, then signal owner closure."""

    asyncio.run(_main())


async def _main() -> None:
    """Close the constructed owner even if activation or prediction fails."""

    started = monotonic()
    config = parse_binding_config_v2(
        (Path(__file__).parents[1] / "provider" / "g01.toml.example").read_bytes()
    )
    failure_policy = IMPLEMENTATION.parse_failure_policy(
        IMPLEMENTATION.failure_policy_path.read_bytes()
    )
    owner = UnixRunnerBackend(
        socket_path=str(Path("/run/magnet/implementations") / IMPLEMENTATION_REF / RUNNER_SOCKET_NAME),
        startup_timeout=config.startup_timeout_seconds,
        request_timeout=config.request_timeout_seconds,
    )
    try:
        processor = AnalysisProcessor(
            analysis_kind_ref=IMPLEMENTATION.identity.analysis_kind_ref,
            interpreter_endpoints=_AuthoredContext("g01-runner-proof", "scripted", _interpret_authored_job),
            interpretation_timeout_seconds=config.interpretation_timeout_seconds,
            runner_backend=owner,
        )
        # This is a native-runner proof with an authored interpreter, not a
        # live prose-service admission check. Probe the scientific owner itself.
        if not await owner.ensure_ready():
            raise AssertionError(
                "Cannot complete G01 runner check: runner attachment timed out "
                f"with a {config.startup_timeout_seconds:g}-second startup budget."
            )
        print(f"G01 attachment/readiness elapsed: {monotonic() - started:.3f} s", flush=True)
        await _check(processor, failure_policy, backend=owner)
    finally:
        await owner.aclose()
    print("G01 repeated shared-solvent H/C prediction, rejection and reuse OK", flush=True)


async def _interpret_authored_job(prompt: list[dict[str, object]], _tools) -> dict[str, object]:
    """Submit authored fixture values; do not claim model extraction accuracy."""

    # Shared interpretation places the immutable source after system and
    # capability instructions; later repair messages must not replace it.
    source = prompt[2]["content"]
    value = json.loads(source)
    verbosity = value.pop("verbosity", "max")
    arguments = {"value": value, "verbosity": verbosity}
    return {"role": "assistant", "content": None, "tool_calls": [{
            "id": "g01-runner-proof-call", "type": "function", "function": {
                "name": "submit_interpretation", "arguments": json.dumps(arguments),
            },
        }]}


class _AuthoredContext:
    """This scripted proof endpoint owns no sockets or background I/O."""

    def __init__(self, configuration_id, model, complete):
        self.identities = ((configuration_id, model),)
        self._complete = complete
        self.identity = json.dumps({"configuration_id": configuration_id, "model": model}).encode()
        self.tools = _interpreter_tools(
            submit_interpretation_description=tool_owner.SUBMIT_INTERPRETATION_DESCRIPTION,
            submit_interpretation_strict=tool_owner.SUBMIT_INTERPRETATION_STRICT,
            submit_interpretation_value_schema=tool_owner.submit_interpretation_value_schema(),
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


async def _check(processor: AnalysisProcessor, failure_policy: AnalysisFailurePolicy, *, backend: UnixRunnerBackend) -> None:
    """Prove interpreted success and direct loaded rejection on the same owner.

    Solvent admission now rejects before prediction in the interpreter. Direct
    backend requests retain independent proof of the loaded model's rejection.
    """

    inputs = (
        {"smiles": "CCO", "solvent": "CDCl3"},
        {"smiles": "CCO", "solvent": "DMSO-d6"},
        {"smiles": "CCO", "solvent": "CDCl3"},
    )
    results = [await _predict(processor, failure_policy, value, request_id=index) for index, value in enumerate(inputs, 1)]
    joint = results[-1]
    for result in results[:2]:
        _require_correspondence(result, joint, request_id=3)
    for index, (value, baseline) in enumerate(zip(inputs, results), len(inputs) + 1):
        repeated = await _predict(processor, failure_policy, value, request_id=index)
        _require_correspondence(repeated, baseline, request_id=index)

    request_id = 2 * len(inputs) + 1
    for rejected, reason_facts in (
        ({"smiles": "CCO", "solvent": _PRIVATE + "-solvent"}, ("h_solvent does not identify a supported single solvent",)),
        ({"smiles": _PRIVATE + "-smiles", "solvent": "CDCl3"}, ("molecular input could not be projected or encoded",)),
        ({"smiles": "CCO", "solvent": "mixed"}, ("h_solvent does not identify a supported single solvent",)),
        # Carbon count alone exceeds the reviewed release's 160-atom limit;
        # native hydrogen projection may increase it further.
        ({"smiles": "C" * 161, "solvent": "CDCl3"}, ("exceeds", "max_graph_atoms=160 ", "after hydrogen projection")),
        ({"smiles": "[2H]O[2H]", "solvent": "CDCl3"}, ("no eligible 1H atoms",)),
        ({"smiles": "N", "solvent": "DMSO-d6"}, ("no carbon atoms",)),
    ):
        terminal, response = await backend.predict(ForwardInput(
            smiles=rejected["smiles"], h_solvent=rejected["solvent"], c_solvent=rejected["solvent"],
        ))
        if terminal != RunnerTerminalOutcome.REQUEST_REJECTED:
            raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: loaded input rejection was not returned.")
        outcome = ClassifiedAnalysisFailure("model_input_rejected", ProviderDiagnosticText(response["diagnostic"]))
        publication = failure_policy.resolve(outcome)
        command = fail_body(
            execution_attempt_ref=f"execution_attempt:sha256:{request_id:064x}",
            failure_code=publication.failure_code, failure_message=publication.failure_message,
        )
        rendered = cast(dict[str, JsonValue], json.loads(command))
        message = cast(str, rendered["failure_message"])
        if (
            rendered["failure_code"] != "input_rejected"
            or not all(fact in message for fact in reason_facts)
            or len(message) > MAX_FAILURE_MESSAGE_CHARS
            or _PRIVATE.encode("ascii") in command
        ):
            raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: the terminal rejection lost its bounded reason or disclosed private input.")
        request_id += 1
        reused = await _predict(processor, failure_policy, inputs[-1], request_id=request_id)
        _require_correspondence(reused, joint, request_id=request_id)
        request_id += 1

    for index, verbosity in enumerate(("low", "medium", "max"), request_id):
        filtered = await _predict(processor, failure_policy,
            {**inputs[-1], "verbosity": verbosity}, request_id=index)
        expected_keys = {
            "projected_atom_mapped_cxsmiles", "h_atom_indices", "h_shifts_ppm",
            "h_multiplicity", "c_atom_indices", "c_shifts_ppm",
        }
        if verbosity != "low":
            expected_keys |= {"h_reported_j_candidates_hz", "h_reported_j_count_probabilities"}
        assert filtered == {key: joint[key] for key in expected_keys}


async def _exchange(
    processor: AnalysisProcessor, failure_policy: AnalysisFailurePolicy,
    value: dict[str, JsonValue], *, request_id: int,
) -> AnalysisSuccess | AnalysisFailure:
    """Use an authored acknowledgement and verified input without API activation."""

    raw = canonical_json_bytes(value)
    facts = FeedInputFacts(
        job_ref=f"job:g01-runtime-check-{request_id}", input_schema_id=INPUT_SCHEMA,
        input_fingerprint="sha256:" + sha256(raw).hexdigest(), input_byte_length=len(raw),
    )
    instructions = VerifiedJobInput(identity=facts, specification_bytes=raw)
    scope = RecoveryScope("https://serve-check.invalid", "provider:serve-check", IMPLEMENTATION_REF, "serve-check")
    pending = StartPending(
        scope, processor.analysis_kind_ref, facts,
        start_body(facts.job_ref, f"g01-runtime-check-{request_id}"),
    )
    admitted_at = datetime(2026, 10, 27, tzinfo=UTC)
    acknowledged = acknowledge_start(pending, AttemptAdmission(
        execution_attempt_ref=f"execution_attempt:sha256:{request_id:064x}",
        job_ref=facts.job_ref, analysis_kind_ref=processor.analysis_kind_ref, provider_ref=scope.provider_ref,
        state="in_progress", started_at=admitted_at, replayed=False,
    ))
    authority = RunAuthority(
        RunGenerationIdentity(scope.provider_ref, processor.analysis_kind_ref, scope.generation_id, CreatedAtWindow(admitted_at)),
        tool_owner.RESULT_SCHEMA_ID, tool_owner.MAX_RESULT_BYTES, failure_policy,
    )
    session = processor.create_session(
        authority=authority, report_availability=_report_availability, wait_before_retry=_stop_retry,
    )
    try:
        prepared = await session.prepare(acknowledged, instructions, report_condition=_local_condition)
        if type(prepared) is AnalysisFailure:
            return prepared
        return await session.execute(prepared, report_condition=_local_condition)
    finally:
        await session.retire()


async def _predict(
    processor: AnalysisProcessor, failure_policy: AnalysisFailurePolicy,
    value: dict[str, JsonValue], *, request_id: int,
) -> dict[str, JsonValue]:
    """Require success without printing returned predictions or diagnostics."""

    outcome = await _exchange(processor, failure_policy, value, request_id=request_id)
    if type(outcome) is not AnalysisSuccess:
        raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: prediction did not succeed.")
    document = cast(dict[str, JsonValue], parse_canonical_json_bytes(outcome.content))
    return cast(dict[str, JsonValue], document["prediction"])


async def _report_availability(_available: bool) -> bool:
    return True


async def _stop_retry() -> bool:
    return False


async def _local_condition(_condition_code) -> None:
    """Observe no API effects in this explicitly local scientific check."""


def _require_correspondence(
    actual: dict[str, JsonValue], baseline: dict[str, JsonValue], *, request_id: int,
) -> None:
    """Compare graph identity, not numerical stability across executions."""

    if any(actual[field] != baseline[field] for field in (
        "projected_atom_mapped_cxsmiles", "h_atom_indices", "c_atom_indices",
    )):
        raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: projected atom correspondence changed within one boot.")


if __name__ == "__main__":
    main()
