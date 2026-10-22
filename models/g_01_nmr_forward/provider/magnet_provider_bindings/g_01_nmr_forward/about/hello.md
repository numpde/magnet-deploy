Predicts proton and carbon-13 shifts (ppm). In development.

Provide one SMILES and one shared solvent from:
CDCl3, DMSO-d6, CD3OD, CD3COCD3, CD2Cl2, C6D6, CD3CN, D2O, THF-d8, PhMe-d8, DMF-d7, pyridine-d5, C2D2Cl4, CF3CO2D, CD3CO2D.
No name conversion or solvent aliases; separate jobs for different solvents.
Requires carbon and unlabelled or 1H-labelled hydrogen; at most 160 atoms including hydrogens. No proton predictions for deuterium/tritium. Frequency unused.

Eligible hydrogens get multiplicities, eight J candidates (Hz, largest first) and probabilities for 0–8 J values in a peak report. J candidates have no assigned partners and are not established couplings. Calibration is unverified. Predictions are not measurements or simulated spectra.

Zero-based index i maps to atom-map i+1 in CXSMILES, not input indices. Keep explicit H when parsing.

verbosity: low | medium | max. Low: shifts and multiplicities; medium (default): adds J candidates and count probabilities; max: all fields. Field filtering only.
