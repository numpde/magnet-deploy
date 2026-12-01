"""Bind E02's combined-spectrum admission and reports to SDK-owned calls."""

from functools import partial
from pathlib import Path

from provider_core.contribution_errors import ScientificRejection
from magnet_provider.interpretation import interpret as interpret_input, tools
from magnet_provider.molecular_generation import generate
from magnet_provider.report import e02_input_document
from magnet_provider.scientific_generation import RejectionCode
from . import interpretation, scientific
from .identity import ANALYSIS_KIND_REF, IMPLEMENTATION_REF
from magnet_runner_contracts.runner_e_02_ch_nmrexp.identity import RUNNER_REF, RUNNER_CONTRACT_ID

DESCRIPTION = Path(__file__).with_name("about") / "hello.md"
from .provider_input import SourceTextError, admit_source_text


async def interpret(interpreter, calls, source, *, require_execution, endpoints):
    try:
        source = admit_source_text(source)
    except SourceTextError as error:
        raise ScientificRejection(RejectionCode.INPUT_REJECTED, "E02 source text does not meet the offering's input requirements.") from error
    capability = interpretation.InterpretationCapability()
    return await interpret_input(
        interpreter, calls, source, require_execution=require_execution, endpoints=endpoints,
        prompt=capability.interpreter_prompt_path,
        tools=tools(
            schema=interpretation.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
            description=interpretation.SUBMIT_INTERPRETATION_DESCRIPTION,
            problem_description=interpretation.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
            strict=interpretation.SUBMIT_INTERPRETATION_STRICT,
        ),
        construct_input=capability.construct_interpretation, validate_method=scientific.Inference.validate,
    )


calculate = partial(
    generate, implementation=IMPLEMENTATION_REF,
    request_type=scientific.GenerationRequest, method=scientific.Inference.generate,
    result_format="magnet.e02.generation_observation.v3", model_input=e02_input_document,
)
