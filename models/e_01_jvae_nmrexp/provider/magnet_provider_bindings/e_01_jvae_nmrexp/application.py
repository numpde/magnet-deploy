"""Bind E01 interpretation and reporting to SDK-owned calls."""

from functools import partial
from pathlib import Path

from provider_core.contribution_errors import ScientificRejection
from magnet_provider.interpretation import interpret as interpret_input, tools
from magnet_provider.molecular_generation import generate
from magnet_provider.report import e01_input_document
from magnet_provider.scientific_generation import RejectionCode
from . import interpretation, scientific
from .identity import ANALYSIS_KIND_REF, IMPLEMENTATION_REF
from .provider_input import ProviderInputError, admit_provider_input
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.identity import RUNNER_REF, RUNNER_CONTRACT_ID

DESCRIPTION = Path(__file__).with_name("about") / "hello.md"


def construct_input(value):
    admitted = interpretation.E01InterpretationCapability().construct_interpretation(value)
    return scientific.NmrInput(
        peaks=admitted.peaks, atom_counts=dict(admitted.atom_counts),
        solvent=admitted.solvent, mhz=admitted.mhz, smiles=admitted.smiles,
    )


async def interpret(interpreter, calls, source, *, require_execution, endpoints):
    try:
        source = admit_provider_input(source)
    except ProviderInputError as error:
        raise ScientificRejection(RejectionCode.INPUT_REJECTED, "E01 source text does not meet the offering's input requirements.") from error
    return await interpret_input(
        interpreter, calls, source, require_execution=require_execution, endpoints=endpoints,
        prompt=interpretation.E01InterpretationCapability().interpreter_prompt_path,
        tools=tools(
            schema=interpretation.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
            description=interpretation.SUBMIT_INTERPRETATION_DESCRIPTION,
            problem_description=interpretation.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
            strict=interpretation.SUBMIT_INTERPRETATION_STRICT,
        ),
        construct_input=construct_input, validate_method=scientific.Inference.validate,
    )


def public_input(value):
    return e01_input_document(value.semantic_input())


calculate = partial(
    generate, implementation=IMPLEMENTATION_REF,
    request_type=scientific.GenerationRequest, method=scientific.Inference.generate,
    result_format="magnet.e01.generation_observation.v4", model_input=public_input,
)
