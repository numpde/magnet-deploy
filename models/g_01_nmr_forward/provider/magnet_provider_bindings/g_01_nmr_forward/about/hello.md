G01 predicts proton and carbon-13 NMR properties from molecular SMILES in one
shared solvent. Provide explicit SMILES and a solvent in your request text;
the interpreter extracts supplied values, without resolving molecule names or
guessing structures or solvents. Both nuclei are always requested; use separate
jobs for different solvents. An atom index i
corresponds to map number i+1 in the returned projected CXSMILES, not to an
original-input index; use CXSMILES-aware parsing that preserves hydrogens.
Results include shifts in ppm for eligible atoms. For each eligible hydrogen
atom, results also include eight reported-J candidates in Hz, probabilities
for 0–8 reported J values and a multiplicity label. Candidates are not established
couplings or assigned coupling partners; probabilities are not claimed to be
calibrated. Predictions are not experimental measurements or simulated spectra.
