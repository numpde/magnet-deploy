"""Project G01 caller facts onto the dependency-light private runner wire.

Provenance: E02's typed input codec in its runner-session contract.
G01 needs only unchanged SMILES and independent H/C solvent requests; the
pinned ForwardInput constructor owns value validity. Loaded chemistry and
vocabulary admission remain in the predictor, and canonical JSON owns bytes.
"""

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.canonical_json import JsonValue


def encode_model_input(value: ForwardInput) -> dict[str, JsonValue]:
    """Project an exact ForwardInput without revalidating or changing strings."""

    if type(value) is not ForwardInput:
        raise TypeError(
            "Cannot encode G01 prediction input: a ForwardInput value is required."
        )
    return {
        "smiles": value.smiles,
        "h_solvent": value.h_solvent,
        "c_solvent": value.c_solvent,
    }


def decode_model_input(value: JsonValue) -> ForwardInput:
    """Decode the exact wire shape through the authoritative input constructor.

    Wrong containers raise TypeError; missing or extra fields raise ValueError.
    Constructor errors propagate unchanged, without exposing received values.
    """

    if type(value) is not dict:
        raise TypeError("Cannot decode G01 prediction input: an object is required.")
    if set(value) != {"smiles", "h_solvent", "c_solvent"}:
        raise ValueError(
            "Cannot decode G01 prediction input: an object containing exactly "
            "smiles, h_solvent and c_solvent is required."
        )
    return ForwardInput(
        smiles=value["smiles"],
        h_solvent=value["h_solvent"],
        c_solvent=value["c_solvent"],
    )
