"""Verify the displayed generation classifications with offline RDKit."""

import json
import re
import sys
from pathlib import Path

from rdkit import Chem, rdBase
from rdkit.Chem.rdMolDescriptors import CalcMolFormula


def identity(molecule: Chem.Mol) -> str:
    """Return the canonical identity after removing stereochemistry."""
    molecule = Chem.Mol(molecule)

    Chem.RemoveStereochemistry(molecule)

    return Chem.MolToSmiles(molecule, canonical=True, isomericSmiles=True)


si_html = Path(sys.argv[1]).read_text(encoding="utf-8")

funnel = json.loads(
    re.search(r'<script id="generation-data" type="application/json">([\s\S]*?)</script>', si_html)[1]
)

with rdBase.BlockLogs():
    reference_molecule = Chem.MolFromSmiles(funnel["sample"]["smiles"])

assert (reference_molecule is not None) and reference_molecule.GetNumAtoms(), (
    "Cannot verify generation outputs: the reference SMILES does not describe a nonempty molecule."
)

assert CalcMolFormula(reference_molecule) == funnel["sample"]["formula"], (
    "Cannot verify generation outputs: the sample formula differs from the reference molecule."
)

reference_identity = identity(reference_molecule)

for (output_number, generation_output) in enumerate(funnel["attempts"], 1):
    with rdBase.BlockLogs():
        molecule = Chem.MolFromSmiles(generation_output["smiles"])

    is_valid = (molecule is not None) and (molecule.GetNumAtoms() > 0)
    canonical_smiles = identity(molecule) if is_valid else None

    rdkit_classification = {
        "is_valid": is_valid,
        "canon_smiles": canonical_smiles,
        "is_sum_ok": is_valid and (CalcMolFormula(molecule) == funnel["sample"]["formula"]),
        "is_match": is_valid and (canonical_smiles == reference_identity),
    }

    misclassified_fields = [
        classification_field
        for (classification_field, expected_classification) in rdkit_classification.items()
        if generation_output[classification_field] != expected_classification
    ]

    assert not misclassified_fields, (
        f"Cannot verify generation output {output_number}: RDKit disagrees with {', '.join(misclassified_fields)}."
    )

print(f"RDKit {rdBase.rdkitVersion}: {len(funnel['attempts'])} generation outputs independently verified.")
