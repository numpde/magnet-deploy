"""Keep E01's scientific interpretation schema and source-admission rules."""
from pathlib import Path
from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput, ClientInputError

_INTERPRETER_PROMPT_PATH = Path(__file__).with_name("prompts") / "interpreter.md"
SUBMIT_INTERPRETATION_DESCRIPTION = (
    "Use only when the source reliably supports the molecular formula, solvent, "
    "spectrometer frequency, and at least one proton-NMR peak, with reported "
    "chemical shift and integral for every peak. Never complete a required "
    "field by guessing."
)
REPORT_INTERPRETATION_PROBLEM_DESCRIPTION = (
    "Use when you cannot produce a complete source-supported interpretation. "
    "Explain the difficulty, including any molecular formula, solvent, frequency "
    "or proton-NMR peak information that needs clarification."
)
# Strict tool generation cannot represent the existing dynamic atom-count map.
# Keep that scientific wire contract and validate submitted values locally.
SUBMIT_INTERPRETATION_STRICT = False
SUBMIT_INTERPRETATION_VALUE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "atom_counts": {
            "type": "object",
            "minProperties": 1,
            "additionalProperties": {"type": "integer", "minimum": 1},
        },
        "nmr": {
            "type": "object",
            "properties": {
                "solvent": {
                    "type": ["string", "null"],
                    "description": (
                        "Solvent stated in the source. If it is absent or "
                        "uncertain, never choose a fallback. Null is only a "
                        "repairable missing-value marker, not final model input. "
                        "Use mixed only when the source reports mixed solvents."
                    ),
                    "enum": [
                        None,
                        "CDCl3",
                        "D2O",
                        "DMSO-d6",
                        "C6D6",
                        "CD3COCD3",
                        "CD3CN",
                        "PhMe-d8",
                        "CD2Cl2",
                        "CD3OD",
                        "THF-d8",
                        "CF3CO2D",
                        "mixed",
                        "C2D2Cl4",
                        "DMF-d7",
                        "pyridine-d5",
                        "CD3CO2D",
                    ],
                },
                "mhz": {
                    "type": ["number", "null"],
                    "exclusiveMinimum": 0,
                    "description": (
                        "Positive spectrometer frequency stated in the source. If "
                        "it is absent or uncertain, never infer it. Null is only a "
                        "repairable missing-value marker, not final model input."
                    ),
                },
                "peaks": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "shift_lo": {"type": "number"},
                            "shift_hi": {"type": "number"},
                            "integral": {"type": "number"},
                            "j_vals": {
                                "type": "array",
                                "items": {"type": "number"},
                            },
                            "multiplicity": {
                                "type": ["string", "null"]
                            },
                        },
                        "required": [
                            "shift_lo",
                            "shift_hi",
                            "integral",
                            "j_vals",
                            "multiplicity",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["solvent", "mhz", "peaks"],
            "additionalProperties": False,
        },
    },
    "required": ["atom_counts", "nmr"],
    "additionalProperties": False,
}


class E01InterpretationCapability:
    """Own the per-interpretation E01 prompt and typed constructor."""

    @property
    def interpreter_prompt_path(self) -> Path:
        return _INTERPRETER_PROMPT_PATH

    def construct_interpretation(self, value: object, /) -> Client1HNmrInput:
        """Construct typed input while keeping malformed tool output repairable."""

        try:
            interpretation = Client1HNmrInput.from_json_dict(value)
        except ClientInputError as error:
            # Repair consumes this same diagnostic text. Retaining the client
            # error as a cause would only repeat it in local tracebacks.
            raise ValueError(str(error)) from None
        if interpretation.smiles is not None:
            # The shared typed facade admits a SMILES branch, but this selected
            # capability does not. Rejecting it here lets the interpreter repair
            # its own tool output instead of turning an assistant protocol
            # violation into a caller rejection.
            raise ValueError(
                "This interpretation accepts molecular formula and proton-NMR "
                "input only, but "
                f"smiles = {interpretation.smiles!r} "
                f"(type={type(interpretation.smiles).__name__})"
            )
        if interpretation.solvent == "not_known":
            # The checkpoint vocabulary has an unknown-solvent category, but
            # this source interpreter requires reported solvent evidence.
            raise ValueError(
                "This interpretation requires a source-reported solvent, but "
                f"solvent = {interpretation.solvent!r} "
                f"(type={type(interpretation.solvent).__name__}) is the "
                "model-internal missing-solvent category"
            )
        return interpretation
