"""Exercise G01's prepared binding with one checkpoint-backed runner boot.

Adapt E02's dependency-light probe for independent H/C prediction requests,
rejection and reuse. Atom correspondence must remain stable; numerical parity
and CUDA repeatability are separate proofs, not inferred from valid frames.
Failure policy resolution is checked locally; terminal API bytes and HTTP
delivery are not exercised. This probe reads the reviewed in-tree config
example, not IMPLEMENTATION.prepare's installed absolute operator document,
and does not run AnalysisLaneService or publish provider hello.
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import cast

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.analysis_contract import (
    AnalysisFailed, AnalysisFailurePolicy, AnalysisOutcome, AnalysisRequest,
    AnalysisSucceeded, ClassifiedAnalysisFailure,
)
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes, parse_canonical_json_bytes
from magnet_provider.job_input import VerifiedJobInput
from magnet_provider.text_provenance import UserProvidedText
from magnet_provider_bindings.g_01_nmr_forward.binding import IMPLEMENTATION, prepare_binding
from magnet_provider_bindings.g_01_nmr_forward.binding_config_v1 import parse_binding_config_v1
from magnet_provider_bindings.g_01_nmr_forward.processor import AnalysisProcessor
from magnet_runner_contracts.runner_g_01_nmr_forward.session import encode_model_input


def main() -> None:
    """Attach once, exercise the loaded session, then signal owner closure."""

    asyncio.run(_main())


async def _main() -> None:
    """Close the constructed owner even if activation or prediction fails."""

    started = monotonic()
    config = parse_binding_config_v1(
        (Path(__file__).parents[1] / "provider" / "g01.toml.example").read_bytes()
    )
    failure_policy = IMPLEMENTATION.parse_failure_policy(
        IMPLEMENTATION.failure_policy_path.read_bytes()
    )
    prepared = prepare_binding(config)
    owner = cast(AnalysisProcessor, prepared.construct_owner())
    try:
        processor = cast(AnalysisProcessor, prepared.activate_owner(owner))
        if processor is not owner:
            raise AssertionError("Cannot complete G01 binding check: activation must retain the constructed processor owner.")
        if not await processor.ensure_ready():
            raise AssertionError(
                "Cannot complete G01 runner check: runner attachment timed out "
                f"with a {config.startup_timeout_seconds:g}-second startup budget."
            )
        print(f"G01 attachment/readiness elapsed: {monotonic() - started:.3f} s", flush=True)
        await _check(processor, failure_policy)
    finally:
        await owner.aclose()
    print("G01 repeated H/C/joint prediction, rejection and reuse OK", flush=True)


async def _check(processor: AnalysisProcessor, failure_policy: AnalysisFailurePolicy) -> None:
    """Keep one owner through repeated valid requests and loaded rejections."""

    inputs = (
        ForwardInput("CCO", "CDCl3", None),
        ForwardInput("CCO", None, "DMSO-d6"),
        ForwardInput("CCO", "CDCl3", "DMSO-d6"),
    )
    results = [await _predict(processor, failure_policy, value, request_id=index) for index, value in enumerate(inputs, 1)]
    joint = results[-1]
    for single, index_field in zip(results[:2], ("h_atom_indices", "c_atom_indices")):
        if (
            single["projected_atom_mapped_cxsmiles"] != joint["projected_atom_mapped_cxsmiles"]
            or single[index_field] != joint[index_field]
        ):
            raise AssertionError("Cannot complete G01 runner check: single-head and joint atom correspondence differ.")
    for index, (value, baseline) in enumerate(zip(inputs, results), len(inputs) + 1):
        repeated = await _predict(processor, failure_policy, value, request_id=index)
        _require_correspondence(repeated, baseline, request_id=index)

    request_id = 2 * len(inputs) + 1
    for rejected, reason in (
        (ForwardInput("CCO", "not-in-loaded-vocabulary", None), "h_solvent does not identify a supported single solvent"),
        (ForwardInput("not-a-valid-smiles", "CDCl3", None), "molecular input could not be projected or encoded"),
    ):
        outcome = await _exchange(processor, failure_policy, rejected, request_id=request_id)
        if not isinstance(outcome, ClassifiedAnalysisFailure) or outcome.kind != "model_input_rejected":
            raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: loaded input rejection was not returned.")
        publication = failure_policy.resolve(outcome)
        if reason not in publication.failure_message or rejected.smiles in publication.failure_message:
            raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: the admitted rejection reason was lost or molecular input was disclosed.")
        request_id += 1
        reused = await _predict(processor, failure_policy, inputs[-1], request_id=request_id)
        _require_correspondence(reused, joint, request_id=request_id)
        request_id += 1


async def _exchange(
    processor: AnalysisProcessor, failure_policy: AnalysisFailurePolicy,
    value: ForwardInput, *, request_id: int,
) -> AnalysisOutcome:
    """Carry structured input through verified Job facts, without API activation."""

    raw = canonical_json_bytes(encode_model_input(value))
    request = AnalysisRequest(
        provider_attempt_key=f"g01-runtime-check-{request_id}",
        job_input=VerifiedJobInput(
            job_ref=f"job:g01-runtime-check-{request_id}",
            input_fingerprint="sha256:" + sha256(raw).hexdigest(),
            input_byte_length=len(raw),
            specification_text=UserProvidedText(raw.decode("utf-8")),
        ),
    )
    outcome = await processor.process(request, progress=_NoPublicationProgress())
    if isinstance(outcome, ClassifiedAnalysisFailure):
        publication = failure_policy.resolve(outcome)
        if not isinstance(publication, AnalysisFailed):
            raise AssertionError("Cannot complete G01 binding check: a determinate failure must resolve to a public failure code and message.")
    return outcome


async def _predict(
    processor: AnalysisProcessor, failure_policy: AnalysisFailurePolicy,
    value: ForwardInput, *, request_id: int,
) -> dict[str, JsonValue]:
    """Require success without printing returned predictions or diagnostics."""

    outcome = await _exchange(processor, failure_policy, value, request_id=request_id)
    if not isinstance(outcome, AnalysisSucceeded):
        raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: prediction did not succeed.")
    document = cast(dict[str, JsonValue], parse_canonical_json_bytes(outcome.canonical_result))
    return cast(dict[str, JsonValue], document["prediction"])


class _NoPublicationProgress:
    """Observe no API effects in this explicitly local runtime fixture."""

    async def report(self, phase) -> None:
        """Accept processor phases without publishing an Attempt update."""

    async def report_condition(self, condition_code) -> None:
        """Accept conditions without contacting the API."""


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
