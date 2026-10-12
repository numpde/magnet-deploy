"""Exercise G01's provider processor with one checkpoint-backed runner boot.

Adapt E02's dependency-light probe for independent H/C prediction requests,
rejection and reuse. Atom correspondence must remain stable; numerical parity
and CUDA repeatability are separate proofs, not inferred from valid frames.
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
from time import monotonic
from typing import cast

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.analysis_contract import (
    AnalysisOutcome, AnalysisRequest, AnalysisSucceeded, ClassifiedAnalysisFailure,
)
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes, parse_canonical_json_bytes
from magnet_provider.job_input import VerifiedJobInput
from magnet_provider.text_provenance import UserProvidedText
from magnet_provider_bindings.g_01_nmr_forward.processor import AnalysisProcessor
from magnet_runner_contracts.runner_g_01_nmr_forward.identity import RUNNER_SOCKET_PATH
from magnet_runner_contracts.runner_g_01_nmr_forward.session import encode_model_input


def main() -> None:
    """Attach once, exercise the loaded session, then signal owner closure."""

    asyncio.run(_main())


async def _main() -> None:
    """Keep the real processor owner alive through all checkpoint requests."""

    started = monotonic()
    processor = AnalysisProcessor(
        analysis_kind_ref="g01_local_runtime_fixture",
        socket_path=RUNNER_SOCKET_PATH,
        startup_timeout=45,
        request_timeout=180,
    )
    try:
        if not await processor.ensure_ready():
            raise AssertionError("Cannot complete G01 runner check: runner attachment timed out with a 45-second startup budget.")
        print(f"G01 attachment/readiness elapsed: {monotonic() - started:.3f} s", flush=True)
        await _check(processor)
    finally:
        await processor.aclose()
    print("G01 repeated H/C/joint prediction, rejection and reuse OK", flush=True)


async def _check(processor: AnalysisProcessor) -> None:
    """Keep one owner through repeated valid requests and loaded rejections."""

    inputs = (
        ForwardInput("CCO", "CDCl3", None),
        ForwardInput("CCO", None, "DMSO-d6"),
        ForwardInput("CCO", "CDCl3", "DMSO-d6"),
    )
    results = [await _predict(processor, value, request_id=index) for index, value in enumerate(inputs, 1)]
    joint = results[-1]
    for single, index_field in zip(results[:2], ("h_atom_indices", "c_atom_indices")):
        if (
            single["projected_atom_mapped_cxsmiles"] != joint["projected_atom_mapped_cxsmiles"]
            or single[index_field] != joint[index_field]
        ):
            raise AssertionError("Cannot complete G01 runner check: single-head and joint atom correspondence differ.")
    for index, (value, baseline) in enumerate(zip(inputs, results), len(inputs) + 1):
        repeated = await _predict(processor, value, request_id=index)
        _require_correspondence(repeated, baseline, request_id=index)

    request_id = 2 * len(inputs) + 1
    for rejected in (
        ForwardInput("CCO", "not-in-loaded-vocabulary", None),
        ForwardInput("not-a-valid-smiles", "CDCl3", None),
    ):
        outcome = await _exchange(processor, rejected, request_id=request_id)
        if not isinstance(outcome, ClassifiedAnalysisFailure) or outcome.kind != "model_input_rejected":
            raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: loaded input rejection was not returned.")
        request_id += 1
        reused = await _predict(processor, inputs[-1], request_id=request_id)
        _require_correspondence(reused, joint, request_id=request_id)
        request_id += 1


async def _exchange(
    processor: AnalysisProcessor, value: ForwardInput, *, request_id: int,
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
    return await processor.process(request, progress=_NoPublicationProgress())


async def _predict(
    processor: AnalysisProcessor, value: ForwardInput, *, request_id: int,
) -> dict[str, JsonValue]:
    """Require success without printing returned predictions or diagnostics."""

    outcome = await _exchange(processor, value, request_id=request_id)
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
