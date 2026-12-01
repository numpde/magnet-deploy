"""Export molecular generation once, before opaque result transport."""

from dataclasses import asdict

from provider_core.result_verbosity import ResultVerbosity
from magnet_provider.result_verbosity import result_fields


class GenerationResultTooLarge(Exception):
    """The generated public document exceeds the result byte limit."""


def generation_result(candidates, *, context, model_input, decode, seed, verbosity: ResultVerbosity) -> dict:
    """Project the public report independently of its scientific transport."""
    document = {
        **context,
        "verbosity": verbosity.value,
        "branch": "nmr",
        "candidates": [
            result_fields({"smiles": candidate.text, **asdict(candidate)}, verbosity,
                          low=("smiles", "log_probability", "token_count", "terminated"))
            for candidate in candidates
        ],
        "model_input": model_input,
        "decode": decode,
        "seed": seed,
    }
    return result_fields(document, verbosity, low=(
        "schema_id", "provider_attempt_key", "branch", "interpretation",
        "decode", "seed", "verbosity", "candidates",
    ), medium=("model_input",))
