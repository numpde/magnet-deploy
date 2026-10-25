Predicts proton and carbon-13 shifts (ppm). In development.

Supply SMILES or an unambiguous molecule name/formula, and one shared solvent:
CDCl3, DMSO-d6, CD3OD, CD3COCD3, CD2Cl2, C6D6, CD3CN, D2O, THF-d8, PhMe-d8, DMF-d7, pyridine-d5, C2D2Cl4, CF3CO2D, CD3CO2D.
Aliases must preserve deuteration. Different solvents need separate jobs.
Graph-based: no conformer generation or averaging; requested conformer counts are not applied.
Requires carbon and unlabelled or 1H-labelled hydrogen; at most 160 atoms including H. No proton predictions for deuterium/tritium. Frequency unused.

Eligible H get multiplicities, eight J candidates (Hz, largest first) and probabilities for 0–8 reported J values. Partners unassigned; candidates are not established couplings. Calibration unverified. Predictions are not measurements or simulated spectra.

Zero-based index i maps to atom-map i+1 in CXSMILES, not input indices. Keep explicit H when parsing.

verbosity: low | medium | max (default medium).
