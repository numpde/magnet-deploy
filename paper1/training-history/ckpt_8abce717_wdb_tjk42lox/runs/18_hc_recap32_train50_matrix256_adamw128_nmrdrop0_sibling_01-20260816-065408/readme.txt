18 - Another controlled halving from the retained parent

Delta from 17: run one epoch with offset 40 at Muon 0.00001953125 and
AdamW-rest 0.0000005859375. Other scientific settings remain unchanged.

Reason: an unchanged sibling had flat held-out NMR despite improving training.
Earlier controlled rate reductions had helped and the retained checkpoint was
healthy. This colder sibling improved validation NMR KL by 0.002711 but remained
0.001461 above the 0.15 goal.

Evidence: journal lines 2124-2206; original run log.
Source locations and revision: ../../README.txt.
