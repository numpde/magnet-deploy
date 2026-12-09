01 - Fresh paired H/C training

Start from fresh weights on the full eligible cap-32 population for one epoch.
Muon learning rate is 0.005; AdamW-rest learning rate is 0.000075.
Dropout is 0.0625. Both decoder objectives retain KL/off-support weights 1/1;
graph/NMR SIGReg weights are 3/5. Use one sampled serialization per molecule.

Reason: establish the paired 1H/13C competence baseline with corrected E02
optimizer rates, then check numerical and representation health before extending
training. This is the first run, so there is no parent-config delta.

Evidence: journal lines 1-66 and 149-211; original run log.
Source locations and revision: ../../README.txt.
