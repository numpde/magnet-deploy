Predicts proton and carbon-13 shifts (ppm). In development (2026-10-16).

Provide one SMILES string and one shared solvent, exactly:
CDCl3, DMSO-d6, CD3OD, CD3COCD3, CD2Cl2, C6D6, CD3CN, D2O, THF-d8, PhMe-d8, DMF-d7, pyridine-d5, C2D2Cl4, CF3CO2D, CD3CO2D.
No molecule-name conversion or solvent aliases. Different solvents require separate jobs.
Requires carbon and unlabelled or 1H-labelled hydrogen; at most 160 atoms including all hydrogens. No proton predictions for deuterium/tritium. Spectrometer frequency is unused.

Each eligible hydrogen also gets eight J candidates (Hz, largest first), a multiplicity label and probabilities for 0–8 J values in a peak report. J candidates have no assigned partners and are not established couplings. Probability calibration is unverified. Predictions are neither measurements nor simulated spectra.

Zero-based result atom index i maps to atom-map number i+1 in returned CXSMILES, not input indices. Parse with explicit hydrogens preserved.
