G01 predicts proton and/or carbon-13 NMR properties from molecular SMILES.
Each requested nucleus has its own supported solvent label. An atom index i
corresponds to map number i+1 in the returned projected CXSMILES, not to an
original-input index; use CXSMILES-aware parsing that preserves hydrogens.
Results include shifts in ppm for eligible atoms. For each eligible hydrogen
atom, results also include eight reported-J candidates in Hz, probabilities
for 0–8 reported J values and a multiplicity label. Candidates are not established
couplings or assigned coupling partners; probabilities are not claimed to be
calibrated. This is a local deployment fixture, not an offering in the public
API catalog.
