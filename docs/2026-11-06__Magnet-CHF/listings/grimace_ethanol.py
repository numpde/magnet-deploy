import random

from rdkit import Chem
import grimace

decoder = grimace.MolToSmilesDeterminizedDecoder(
    Chem.MolFromSmiles("CCO"),
    rootedAtAtom=-1,
    canonical=False,
    doRandom=True,
    isomericSmiles=False,
)

rng = random.Random(17)

while not decoder.is_terminal:
    choices = decoder.next_choices
    selected_choice = rng.choice(choices)
    print("prefix:", repr(decoder.prefix))
    print("choices:", sorted(choice.text for choice in choices))
    print("selected:", selected_choice.text)
    decoder = selected_choice.next_state

print("SMILES:", decoder.prefix)
