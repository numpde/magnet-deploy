Predicts proton and carbon-13 chemical shifts from a molecular structure.

Provide one SMILES string and an exact supported solvent label, such as CDCl3.
Molecule names are not converted to SMILES; solvent deuteration is not inferred.
Both nuclei are predicted in that solvent; use separate jobs for different solvents.

The molecule must contain carbon and unlabelled or 1H-labelled hydrogen, with
at most 160 atoms including hydrogens. Deuterium and tritium receive no proton
predictions.

Shifts are in ppm. Each eligible hydrogen also has eight J candidates (Hz,
largest first), a multiplicity label, and probabilities for each possible
count of J values in a peak report (0–8). J candidates are not established couplings
and have no assigned partners. Probability calibration is unverified.
Predictions are not experimental measurements or simulated spectra.

Result atom index i maps to atom-map number i+1 in the returned CXSMILES, not the
input index. Preserve explicit hydrogens when parsing it.
