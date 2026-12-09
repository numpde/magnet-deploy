"""Send bounded molecular fixtures and exact Python decoder choices to the JS check."""

import json
from collections import deque

import grimace
from rdkit import Chem

MAX_PREFIXES_PER_FIXTURE = 20_000


def reference(smiles: str) -> dict:
    """Enumerate each reachable prefix and verify every accepted molecular identity."""
    molecule = Chem.MolFromSmiles(smiles)

    Chem.RemoveStereochemistry(molecule)

    initial_decoder = grimace.MolToSmilesDeterminizedDecoder(
        mol=grimace.PrepareMol(molecule, isomericSmiles=False),
        isomericSmiles=False,
        canonical=False,
        doRandom=True,
        rootedAtAtom=-1,
    )

    pending_prefixes = deque([initial_decoder])
    seen_prefixes = {""}
    prefixes = {}
    reference_identity = Chem.MolToSmiles(molecule, isomericSmiles=False)

    while pending_prefixes:
        prefix_decoder = pending_prefixes.popleft()
        token_choices = sorted(prefix_decoder.next_choices, key=lambda token_choice: token_choice.text)

        prefixes[prefix_decoder.prefix] = {
            "choices": [
                token_choice.text
                for token_choice in token_choices
            ],
            "terminal": prefix_decoder.is_terminal,
        }

        if prefix_decoder.is_terminal:
            reconstructed_molecule = Chem.MolFromSmiles(prefix_decoder.prefix)

            assert reconstructed_molecule is not None
            assert Chem.MolToSmiles(reconstructed_molecule, isomericSmiles=False) == reference_identity

        for token_choice in token_choices:
            successor_decoder = token_choice.next_state

            if successor_decoder.prefix not in seen_prefixes:
                seen_prefixes.add(successor_decoder.prefix)
                pending_prefixes.append(successor_decoder)

        assert len(seen_prefixes) < MAX_PREFIXES_PER_FIXTURE, "Walkthrough fixture exceeds the bounded exhaustive check."

    return {
        "smiles": smiles,
        "molecule": json.loads(Chem.MolToJSON(molecule)),
        "molblock": Chem.MolToMolBlock(molecule),
        "prefixes": prefixes,
    }


print(
    json.dumps(
        [
            reference(smiles)
            for smiles in (
                "CCO",
                "CC(C)O",
                "C1CC1",
                "c1ccccc1",
                "c1cc[nH]c1",
                "O=C(O)C",
                "CCl",
                "[NH4+]",
                "C[O-]",
                "CC.Cl",
                "[CH3:7]O",
                "[CH2]C",
                "[13CH3]O",
                "*CC",
                "N->[Cu+2]",
                "C1=CCC1",
                "C1CC2(C1)CC2",
                "c1ccccc1-c2ccccc2",
                "C1CC2CCC1C2",
                "CC(=O)Oc1ccccc1C(=O)O",
            )
        ]
    )
)
