"""Keep E02's combined-spectrum interpretation schema and scientific rules."""
from pathlib import Path
from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput, ClientInputError

REQUIRED_NUCLEI = ("1H", "13C")
_INTERPRETER_PROMPT_PATH = Path(__file__).with_name("prompts") / "interpreter.md"
SUBMIT_INTERPRETATION_DESCRIPTION = (
    "Use when the molecular formula and both required spectra are available, "
    "with at least one peak in each spectrum. Represent absent nullable fields "
    "within spectra and peaks with the schema's null."
)
REPORT_INTERPRETATION_PROBLEM_DESCRIPTION = (
    "Use when you cannot produce a complete source-supported interpretation. "
    "Explain if you cannot identify the formula or either required nonempty peak list, "
    "or if a source-supported value cannot be represented by the schema. "
    "Nullable facts alone do not prevent interpretation."
)
_NULLABLE_NUMBER_SCHEMA = {"type": ["number", "null"]}
_NULLABLE_NONZERO_NUMBER_SCHEMA = {
    "anyOf": [
        {"type": "number", "exclusiveMaximum": 0},
        {"type": "number", "exclusiveMinimum": 0},
        {"type": "null"},
    ]
}
_SPECTRUM_SCHEMA = {
    "type": "object",
    "properties": {
        "solvent": {
            "type": ["string", "null"],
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
        "mhz": _NULLABLE_NUMBER_SCHEMA,
        "peaks": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "shift_lo": _NULLABLE_NUMBER_SCHEMA,
                    "shift_hi": _NULLABLE_NUMBER_SCHEMA,
                    "integral": _NULLABLE_NUMBER_SCHEMA,
                    "j_vals": {
                        "type": "array",
                        "items": _NULLABLE_NONZERO_NUMBER_SCHEMA,
                    },
                    "multiplicity": {"type": ["string", "null"]},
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
}
SUBMIT_INTERPRETATION_STRICT = True
SUBMIT_INTERPRETATION_VALUE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "atom_inventory": {
            "type": "array",
            "description": (
                "Formula identities and counts, excluding ordinary neutral "
                "unlabelled hydrogen (atomic_number=1, isotope=0, formal_charge=0), "
                "which this model represents implicitly. Preserve labelled or "
                "charged hydrogen."
            ),
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "atomic_number": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 118,
                    },
                    "isotope": {"type": "integer", "minimum": 0},
                    "formal_charge": {"type": "integer"},
                    "count": {"type": "integer", "minimum": 1},
                },
                "required": [
                    "atomic_number",
                    "isotope",
                    "formal_charge",
                    "count",
                ],
                "additionalProperties": False,
            },
        },
        "nmr": {
            "type": "object",
            "properties": {
                "1H": _SPECTRUM_SCHEMA,
                "13C": _SPECTRUM_SCHEMA,
            },
            "required": list(REQUIRED_NUCLEI),
            "additionalProperties": False,
        },
    },
    "required": ["atom_inventory", "nmr"],
    "additionalProperties": False,
}


class InterpretationCapability:
    """Admit only the exact combined-NMR input promised by this analysis kind."""

    @property
    def interpreter_prompt_path(self) -> Path:
        return _INTERPRETER_PROMPT_PATH

    def construct_interpretation(self, value: object, /) -> ClientNmrInput:
        """Construct typed input while keeping malformed tool output repairable."""

        try:
            model_input = ClientNmrInput.from_json_dict(value)
        except ClientInputError as error:
            # Repair consumes this same diagnostic text. Retaining the client
            # error as a cause would only repeat it in local tracebacks.
            raise ValueError(str(error)) from None
        nuclei = tuple(spectrum.nucleus for spectrum in model_input.spectra)
        # The shared facade can represent explicit hydrogen, but this selected
        # model's ordinary neutral hydrogen is implicit. Enforce the existing
        # prompt contract here instead of silently accepting a wrong inventory
        # or deleting a model-supplied value behind the interpreter's back.
        if any(atom.atomic_number == 1 and atom.isotope == 0 and atom.formal_charge == 0
               for atom in model_input.atom_inventory):
            raise ValueError(
                "Ordinary neutral unlabelled hydrogen is implicit in this model; "
                "omit its atom_inventory row (atomic_number=1, isotope=0, formal_charge=0). "
                "Preserve labelled or charged hydrogen and all other source-supported values."
            )
        if nuclei != REQUIRED_NUCLEI:
            missing_nuclei = tuple(
                nucleus for nucleus in REQUIRED_NUCLEI if nucleus not in nuclei
            )
            raise ValueError(
                "submit_interpretation is missing required NMR spectra, "
                f"but submitted nuclei = {nuclei!r}, "
                f"missing nuclei = {missing_nuclei!r}"
            )
        unknown_solvents = tuple(
            (spectrum.nucleus, spectrum.solvent)
            for spectrum in model_input.spectra
            if spectrum.solvent == "not_known"
        )
        if unknown_solvents:
            # The codec owns translation from public null to the checkpoint's
            # unknown-solvent category; the interpreter must not expose it.
            raise ValueError(
                "submit_interpretation requires null when a solvent is "
                "unknown, but submitted model-internal solvent values = "
                f"{unknown_solvents!r}"
            )
        return model_input
