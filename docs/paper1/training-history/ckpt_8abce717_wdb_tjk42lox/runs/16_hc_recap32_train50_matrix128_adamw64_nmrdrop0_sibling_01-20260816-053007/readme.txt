16 - Halve both rates after the unchanged continuation stalled

Delta from 15: run one epoch with offset 38 at Muon 0.0000390625 and
AdamW-rest 0.000001171875, half the previous rates. Other settings are unchanged.

Reason: a same-rate child improved training NMR but worsened validation NMR.
Branch again from run 15, matching that child's source-selection epoch while
reducing only the rates. This sibling improved validation NMR KL by 0.003031
against its parent and passed the checkpoint audit.

Evidence: journal lines 1995-2091; original run log.
Source locations and revision: ../../README.txt.
