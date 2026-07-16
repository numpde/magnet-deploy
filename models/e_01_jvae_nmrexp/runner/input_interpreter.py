"""Temporary direct-JSON interpreter for the existing E01 client input."""

from __future__ import annotations

import json
from typing import Any, NoReturn

from magnet.stairway.e_01_jvae_nmrexp.inference import Client1HNmrInput
from magnet_provider.e01.provider_input import ProviderFreeformInput


class InputInterpretationError(ValueError):
    """Freeform text could not produce one E01 client input."""


def interpret_freeform_json(value: ProviderFreeformInput) -> Client1HNmrInput:
    """Parse temporary JSON and construct the model facade's owned value."""

    try:
        document = json.loads(
            value.text,
            object_pairs_hook=_object_without_duplicates,
            parse_constant=_reject_non_json_number,
        )
        # Source text may be valid UTF-8 while JSON escapes decode to lone
        # surrogates. This discarded render validates decoded scalar text, not
        # the source document's canonical spelling.
        json.dumps(document, ensure_ascii=False).encode(
            "utf-8",
            errors="strict",
        )
        client_input = Client1HNmrInput.from_json_dict(document)
        # The copied facade is broader than this NMR-only analysis path. This
        # temporary interpreter is the earliest admission point today, but a
        # future accepted-semantic-input boundary may own the rule; the runner's
        # exact-shape rejection remains a defensive check.
        if client_input.smiles is not None:
            raise ValueError("SMILES is outside the NMR-only analysis input")
        return client_input
    except (KeyError, RecursionError, TypeError, ValueError):
        # Normalize parser, facade, and this temporary admission failure only.
        # Dependency or runtime faults remain distinguishable from rejected input.
        raise InputInterpretationError(
            "freeform text is not a valid E01 client input"
        ) from None


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON object key")
        value[key] = item
    return value


def _reject_non_json_number(_value: str) -> NoReturn:
    raise ValueError("non-standard JSON number")
