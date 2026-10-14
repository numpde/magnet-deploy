G01 predicts proton and carbon-13 NMR properties from explicit SMILES and one
shared solvent. Use an exact supported single-solvent label, such as CDCl3.
Molecule names are not converted to SMILES; solvent labels are copied unchanged,
without inferred deuteration. Different solvents require separate jobs.

Every job requests both nuclei. The hydrogen-expanded molecule must contain
carbon and ordinary hydrogen (unlabelled or 1H-labelled), with at most 160 atoms.
Deuterium and tritium are excluded from proton outputs. Shifts are in ppm; each
ordinary hydrogen also has eight J candidates (Hz, largest first), probabilities
for 0–8 reported J values, and a multiplicity label.

Result atom index i maps to atom-map number i+1 in the returned CXSMILES, not the
input index; preserve explicit hydrogens when parsing it. J candidates are not
established couplings or assigned partners. Count probabilities are not claimed
calibrated. Predictions are not experimental measurements or simulated spectra.
