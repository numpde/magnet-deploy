"""Dependency-light caller facts for G01 forward NMR inference.

Provenance: E02's separation of caller values from loaded-model admission.
Adaptation: G01 accepts unchanged SMILES and independent H/C solvent labels,
not atom inventories or observed spectra. Chemistry, graph projection and
solvent-vocabulary support belong to the loaded predictor, not this constructor.
"""

from dataclasses import dataclass, fields


@dataclass(frozen=True, slots=True)
class ForwardInput:
    """SMILES and independent nucleus requests; None leaves that head unrequested.

    Construction rejects wrong field types with TypeError and absence of any
    requested nucleus with ValueError. Strings are retained exactly; constructing
    this value does not establish chemical or loaded-vocabulary representability.
    """

    smiles: str
    h_solvent: str | None
    c_solvent: str | None

    def __post_init__(self) -> None:
        for field in fields(self):
            name = field.name
            value = getattr(self, name)
            if (name != "smiles") and (value is None):
                continue
            if type(value) is not str:
                raise TypeError(
                    f"ForwardInput: cannot create prediction input: {name} must be a built-in "
                    f"string (str); received type={type(value).__name__}",
                )
        if (self.h_solvent is None) and (self.c_solvent is None):
            raise ValueError(
                "ForwardInput: cannot create prediction input because neither hydrogen nor carbon "
                "was requested; provide h_solvent and/or c_solvent.",
            )
