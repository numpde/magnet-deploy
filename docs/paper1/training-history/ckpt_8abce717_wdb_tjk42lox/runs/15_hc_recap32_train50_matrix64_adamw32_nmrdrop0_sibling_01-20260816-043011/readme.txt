15 - Resume coordinated learning-rate reductions

Delta from 14: run one epoch with offset 37, halving both rates to Muon
0.000078125 and AdamW-rest 0.00000234375. Keep targeted dropout, population
and objective settings unchanged.

Reason: unchanged exposure and a stronger-NMR-SIGReg sibling failed to improve
held-out NMR. Test smaller steps from the retained parent instead. Validation
NMR KL improved by 0.004775 and the checkpoint audit passed.

Evidence: journal lines 1910-1994; original run log.
Source locations and revision: ../../README.txt.
