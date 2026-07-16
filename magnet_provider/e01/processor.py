"""E01 interpretation policy and its generic provider processor."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Protocol, cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    ClientInputError,
)

from magnet_provider.controller import (
    AnalysisFailed,
    AnalysisIndeterminate,
    AnalysisProcessorIdentity,
    AnalysisRequest,
    AnalysisSucceeded,
)
from magnet_provider.e01.provider_input import (
    ProviderInputError,
    parse_provider_freeform_input,
)
from magnet_provider.interpreter import (
    InterpretationCapability,
    InterpreterCall,
    InterpreterProtocolError,
    InterpreterUnavailable,
    REPORTED_INPUT_PROBLEM_CODE,
    ReportedInputProblem,
    interpret,
)
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.e01.runner_session import (
    project_model_input,
)
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerTerminalOutcome,
)


INTERPRETATION_UNAVAILABLE = "interpretation_unavailable"
INVALID_PROVIDER_INPUT = "invalid_provider_input"
MODEL_REQUEST_REJECTED = "model_request_rejected"
MODEL_EXECUTION_FAILED = "model_execution_failed"
E01_ANALYSIS_KIND_REF = "mol_from_1h_peaks"
RESULT_SCHEMA_ID = "magnet.e01.generation_observation.v1"
_INVALID_PROVIDER_INPUT_MESSAGE = (
    "The submitted analysis input is not a supported E01 freeform request."
)
_INTERPRETATION_UNAVAILABLE_MESSAGE = (
    "The analysis input could not be interpreted reliably; retry later."
)
_SMILES_NOT_SUPPORTED_MESSAGE = (
    "This analysis accepts NMR evidence and a molecular formula, not SMILES."
)
_MODEL_REQUEST_REJECTED_MESSAGE = (
    "The interpreted request is not supported by the loaded E01 model."
)
_MODEL_EXECUTION_FAILED_MESSAGE = (
    "The E01 model could not complete the analysis."
)


class E01GenerationSession(Protocol):
    """One serialized, deadline-bounded exchange with the ready E01 runner.

    A successful return is the exact correlated response already validated by
    ``exchange_generate_request``; protocol drift is raised, never returned.
    """

    async def generate(
        self,
        *,
        model_input: dict[str, JsonValue],
        seed: int,
        decode: dict[str, JsonValue],
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]: ...


@dataclass(frozen=True, slots=True)
class _E01InterpretationCapability(InterpretationCapability[Client1HNmrInput]):
    """Runtime-injected prompt plus the authoritative E01 constructor."""

    # The model can echo prompt text into a caller-visible problem report, so
    # composition must supply only disclosable instructions—never credentials
    # or confidential prose. repr=False also prevents incidental local logging.
    system_prompt: str = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.system_prompt) is not str or not self.system_prompt:
            raise TypeError("system_prompt must be non-empty text")

    def construct_interpretation(self, value: object, /) -> Client1HNmrInput:
        try:
            return Client1HNmrInput.from_json_dict(value)
        except ClientInputError:
            # The authoritative JSON boundary normalizes its documented shape
            # and value rejections without exposing input-bearing diagnostics.
            raise InterpreterProtocolError(
                "submitted_value_not_constructible"
            ) from None


class E01AnalysisProcessor:
    """Convert one verified freeform Job input into one provider outcome."""

    def __init__(
        self,
        *,
        system_prompt: str,
        interpreter_call: InterpreterCall,
        generation_session: E01GenerationSession,
    ) -> None:
        self._identity = AnalysisProcessorIdentity(E01_ANALYSIS_KIND_REF)
        if not callable(interpreter_call):
            raise TypeError("interpreter_call must be callable")
        if not callable(getattr(generation_session, "generate", None)):
            raise TypeError("generation_session.generate must be callable")
        self._capability = _E01InterpretationCapability(system_prompt)
        self._interpreter_call = interpreter_call
        self._generation_session = generation_session

    @property
    def identity(self) -> AnalysisProcessorIdentity:
        return self._identity

    async def process(
        self,
        request: AnalysisRequest,
        /,
    ) -> AnalysisSucceeded | AnalysisFailed | AnalysisIndeterminate:
        if type(request) is not AnalysisRequest:
            raise TypeError("request must be an AnalysisRequest")
        try:
            source = parse_provider_freeform_input(
                request.job_input.canonical_input
            )
        except ProviderInputError:
            return AnalysisFailed(
                INVALID_PROVIDER_INPUT,
                _INVALID_PROVIDER_INPUT_MESSAGE,
            )

        try:
            interpreted = await interpret(
                source_text=source.text,
                capability=self._capability,
                call=self._interpreter_call,
            )
        except ReportedInputProblem as problem:
            return AnalysisFailed(REPORTED_INPUT_PROBLEM_CODE, problem.message)
        except InterpreterUnavailable:
            return AnalysisFailed(
                INTERPRETATION_UNAVAILABLE,
                _INTERPRETATION_UNAVAILABLE_MESSAGE,
            )
        if interpreted.smiles is not None:
            # This is a valid facade value outside the current NMR-only product
            # capability, not a malformed model response worth retrying.
            return AnalysisFailed(
                REPORTED_INPUT_PROBLEM_CODE,
                _SMILES_NOT_SUPPORTED_MESSAGE,
            )
        model_input = cast(
            dict[str, JsonValue],
            project_model_input(interpreted.as_json_dict()),
        )
        seed = _seed_for(request.provider_attempt_key)
        decode = _decode_policy()
        try:
            outcome, response = await self._generation_session.generate(
                model_input=model_input,
                seed=seed,
                decode=decode,
            )
        except RunnerRequestIndeterminate:
            return AnalysisIndeterminate()

        match outcome:
            case RunnerTerminalOutcome.REQUEST_REJECTED:
                return AnalysisFailed(
                    MODEL_REQUEST_REJECTED,
                    _MODEL_REQUEST_REJECTED_MESSAGE,
                )
            case RunnerTerminalOutcome.EXECUTION_FAILED:
                return AnalysisFailed(
                    MODEL_EXECUTION_FAILED,
                    _MODEL_EXECUTION_FAILED_MESSAGE,
                )
            case RunnerTerminalOutcome.SUCCEEDED:
                return _generation_result(
                    provider_attempt_key=request.provider_attempt_key,
                    response=response,
                )
            case _:
                raise RuntimeError("unexpected E01 generation outcome")


def _seed_for(provider_attempt_key: str) -> int:
    digest = sha256(
        b"magnet.e01.seed.v1\0" + provider_attempt_key.encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)


def _decode_policy() -> dict[str, JsonValue]:
    return {
        "do_sample": True,
        "max_new_tokens": 96,
        "min_new_tokens": 1,
        "num_beams": 1,
        "num_return_sequences": 10,
        "temperature": "0.9",
        "top_k": None,
        "top_p": "0.95",
        "use_cache": True,
    }


def _generation_result(
    *,
    provider_attempt_key: str,
    response: dict[str, JsonValue],
) -> AnalysisSucceeded:
    candidates = cast(list[JsonValue], response["candidates"])
    document: dict[str, JsonValue] = {
        "branch": response["branch"],
        "candidates": [
            {"index": index} | cast(dict[str, JsonValue], candidate)
            for index, candidate in enumerate(candidates)
        ],
        "decode": response["decode"],
        "model_input": response["model_input"],
        "provider_attempt_key": provider_attempt_key,
        "schema_id": RESULT_SCHEMA_ID,
        "seed": response["seed"],
    }
    return AnalysisSucceeded(RESULT_SCHEMA_ID, canonical_json_bytes(document))
