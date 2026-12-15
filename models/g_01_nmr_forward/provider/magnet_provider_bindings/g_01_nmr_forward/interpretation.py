"""Keep G01's source-supported molecule and shared-solvent interpretation."""
from functools import cache
from importlib.resources import files
import json
from pathlib import Path
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput

_INTERPRETER_PROMPT_PATH = Path(__file__).with_name("prompts") / "interpreter.md"
SUBMIT_INTERPRETATION_STRICT = True
SUBMIT_INTERPRETATION_DESCRIPTION = (
    "Submit one molecular SMILES and one shared solvent. Resolve unambiguous molecule "
    "names/formulas and solvent aliases without changing scientific meaning or deuteration; "
    "preserve explicit SMILES. Both prediction heads use the same solvent."
)
REPORT_INTERPRETATION_PROBLEM_DESCRIPTION = (
    "Explain why you cannot produce a source-supported molecular interpretation. "
    "Ask for clarification when interpretations would change the prediction; "
    "do not reject an unambiguous molecule name or formula merely for lacking SMILES. "
    "Different requested solvents require separate jobs."
)


@cache
def _supported_solvents() -> tuple[str, ...]:
    """Read the immutable release resource on use, never during product import."""

    # The package maps the original JSON directly; ForwardInference excludes
    # its mixed/unknown categories from single-solvent prediction.
    resource = files(__package__ + ".solvent_vocabulary").joinpath("solvent_vocab.json")
    return tuple(sorted(json.loads(resource.read_text(encoding="utf-8"))["label_to_id"].keys()
                        - {"mixed", "not_known"}))


def submit_interpretation_value_schema() -> dict[str, object]:
    """Advertise the pinned release's solvent labels without copying their authority."""

    return {
        "type": "object",
        "properties": {
            "smiles": {"type": "string", "minLength": 1},
            "solvent": {"type": "string", "enum": list(_supported_solvents())},
        },
        "required": ["smiles", "solvent"],
        "additionalProperties": False,
    }

def _construct_model_input(value: object) -> ForwardInput:
    """Request both model heads with the interpreter's single unchanged solvent."""

    if type(value) is not dict or set(value) != {"smiles", "solvent"}:
        raise ValueError(
            "Cannot submit G01 interpretation: an object containing exactly smiles and solvent is required."
        )
    if type(value["solvent"]) is not str:
        raise TypeError("Cannot submit G01 interpretation: solvent must be a string.")
    if not value["solvent"] or type(value["smiles"]) is not str or not value["smiles"]:
        raise ValueError("Cannot submit G01 interpretation: smiles and solvent must be nonempty strings.")
    if value["solvent"] not in _supported_solvents():
        raise ValueError(
            "Cannot submit G01 interpretation: the supplied solvent is not a supported single-solvent label. "
            "Resolve only an unambiguous alias with the same deuteration; otherwise use "
            "report_interpretation_problem without substituting a different solvent."
        )
    return ForwardInput(
        smiles=value["smiles"], h_solvent=value["solvent"], c_solvent=value["solvent"],
    )
