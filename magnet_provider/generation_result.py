"""Export molecular generation once, before opaque result transport."""

from dataclasses import asdict
import json


class GenerationResultTooLarge(Exception):
    """The generated public document exceeds the result byte limit."""


def generation_result_json(candidates, *, context, model_input, decode, seed, maximum_bytes) -> str:
    """Retain Magnet's stored fields and order in one bounded public document."""

    document = {
        **context,
        "branch": "nmr",
        "candidates": [
            {"smiles": candidate.text, **asdict(candidate)}
            for candidate in candidates
        ],
        "model_input": model_input,
        "decode": decode,
        "seed": seed,
    }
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
