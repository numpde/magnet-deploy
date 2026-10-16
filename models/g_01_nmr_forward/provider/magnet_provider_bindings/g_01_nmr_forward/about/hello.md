Predicts proton and carbon-13 chemical shifts from a molecular structure.

This model is still in development (as of 2026-10-16).

Input:

Provide one SMILES string and one solvent using an exact label from this list:
CDCl3, DMSO-d6, CD3OD, CD3COCD3, CD2Cl2, C6D6, CD3CN, D2O,
THF-d8, PhMe-d8, DMF-d7, pyridine-d5, C2D2Cl4, CF3CO2D, CD3CO2D.
Solvent names or non-deuterated formulas are not recognized:
`chloroform` and `CHCl3` are not changed to `CDCl3`.
Both nuclei are predicted in that solvent; use separate jobs for different solvents.

Molecule names are not converted to SMILES.

The molecule must contain carbon and unlabelled or 1H-labelled hydrogen, with 
at most 160 atoms including hydrogens. 
Deuterium and tritium receive no proton predictions.

Spectrometer frequency is not used in the prediction.

Output:

Shifts are in ppm. Each eligible hydrogen also has eight J candidates (Hz,
largest first), a multiplicity label, and probabilities for each possible
count of J values in a peak report (0–8). J candidates are not established couplings
and have no assigned partners. Probability calibration is unverified.
Predictions are not experimental measurements or simulated spectra.

Result atom index i maps to atom-map number i+1 in the returned CXSMILES, not the
input index. Preserve explicit hydrogens when parsing it.
