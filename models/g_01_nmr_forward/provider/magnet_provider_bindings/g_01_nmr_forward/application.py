"""Interpret G01 requests and retain its existing decimal-text public report."""

from dataclasses import asdict
from pathlib import Path

from provider_core.contribution_errors import ScientificRejection
from provider_core.payload import EncodedPayload
from magnet_provider.generation_result import GenerationResultTooLarge
from magnet_provider.interpretation import interpret as interpret_input, tools
from magnet_provider.report import JsonReportCodec, MAX_REPORT_BYTES, decimal_text
from magnet_provider.result_verbosity import result_fields
from . import interpretation, scientific
from .identity import ANALYSIS_KIND_REF, IMPLEMENTATION_REF
from .provider_input import SourceTextError, admit_source_text
from magnet_runner_contracts.runner_g_01_nmr_forward.identity import RUNNER_REF, RUNNER_CONTRACT_ID

DESCRIPTION = Path(__file__).with_name("about") / "hello.md"


RESULT_FORMAT = "magnet.g01.prediction_observation.v2"


async def interpret(interpreter, calls, source, *, require_execution, endpoints):
    try:
        source = admit_source_text(source)
    except SourceTextError as error:
        raise ScientificRejection(scientific.RejectionCode.INPUT_REJECTED, "G01 source text does not meet the offering's input requirements.") from error
    return await interpret_input(
        interpreter, calls, source, require_execution=require_execution, endpoints=endpoints,
        prompt=interpretation._INTERPRETER_PROMPT_PATH,
        tools=tools(
            schema=interpretation.submit_interpretation_value_schema(),
            description=interpretation.SUBMIT_INTERPRETATION_DESCRIPTION,
            problem_description=interpretation.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
            strict=interpretation.SUBMIT_INTERPRETATION_STRICT,
        ),
        construct_input=interpretation._construct_model_input, validate_method=None,
    )


async def calculate(calls, interpretation, *, attempt_key, require_execution):
    prediction = await calls.invoke(
        method=scientific.Inference.predict, scientific_input=interpretation.value,
        require_execution=require_execution,
    )
    fields = asdict(prediction)
    for name in ("h_shifts_ppm", "c_shifts_ppm"):
        fields[name] = [decimal_text(value) for value in fields[name]]
    for name in ("h_reported_j_candidates_hz", "h_reported_j_count_probabilities"):
        fields[name] = [[decimal_text(value) for value in row] for row in fields[name]]
    document = {
        "schema_id": RESULT_FORMAT,
        "provider_attempt_key": attempt_key,
        "model_input": asdict(interpretation.value),
        "verbosity": interpretation.verbosity.value,
        "interpretation": interpretation.provenance,
        "limitations": [
            "G01 predicts from one molecular graph and solvent. It does not generate, "
            "select or average conformers; requested conformer counts are not applied."
        ],
        "prediction": result_fields(
            fields, interpretation.verbosity,
            low=("projected_atom_mapped_cxsmiles", "h_atom_indices", "h_shifts_ppm", "h_multiplicity", "c_atom_indices", "c_shifts_ppm"),
            medium=("h_reported_j_candidates_hz", "h_reported_j_count_probabilities"),
        ),
    }
    result = EncodedPayload(codec=JsonReportCodec(RESULT_FORMAT), value=document)
    if len(result.content) > MAX_REPORT_BYTES:
        raise GenerationResultTooLarge
    return result
