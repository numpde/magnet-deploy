import random
import rdkit.Chem

import grimace

preparation_settings = dict(
    isomericSmiles=False,
    kekuleSmiles=False,
)

# With preparation, repeated sampling is more efficient
mol = grimace.PrepareMol(
    rdkit.Chem.MolFromSmiles("CCO"),
    **preparation_settings,
)

# The interface takes the same parameters as rdkit's MolToSmiles
decoder = grimace.MolToSmilesDeterminizedDecoder(
    mol=mol,
    **preparation_settings,
    rootedAtAtom=-1,
    canonical=False,
    doRandom=True,
)

while not decoder.is_terminal:
    choices = decoder.next_choices
    selected_choice = random.choice(choices)

    print(
        "Prefix:", repr(decoder.prefix),
        "Choices:", sorted(choice.text for choice in choices),
        "Selected:", selected_choice.text,
    )

    decoder = selected_choice.next_state

    print("SMILES:", decoder.prefix)

# Possible output:

"""
Prefix: '' Choices: ['C', 'O'] Selected: C
SMILES: C
Prefix: 'C' Choices: ['(', 'C'] Selected: C
SMILES: CC
Prefix: 'CC' Choices: ['O'] Selected: O
SMILES: CCO
"""