"""Export molecular generation once, before opaque result transport."""

from dataclasses import asdict
import json

from provider_core.result_verbosity import ResultVerbosity
from magnet_provider.result_verbosity import result_fields


class GenerationResultTooLarge(Exception):
    """The generated public document exceeds the result byte limit."""


def generation_result_json(candidates, *, context, model_input, decode, seed, maximum_bytes, verbosity: ResultVerbosity) -> str:
    """Export the requested fields without changing scientific values or order."""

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
    document = result_fields(document, verbosity, low=(
        "schema_id", "provider_attempt_key", "branch", "interpretation",
        "decode", "seed", "verbosity", "candidates",
    ), medium=("model_input",))
    result = json.dumps(
        document,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(result.encode("utf-8")) > maximum_bytes:
        raise GenerationResultTooLarge
    return result
