04 - Halve both learning rates

Delta from 03: run four epochs from its epoch-four weights at Muon 0.0025 and
AdamW-rest 0.0000375, half the previous rates. Source-selection offset is 8.
Swap the training/validation GPU assignments; other scientific settings stay fixed.

Reason: compare half rates against an unchanged-rate sibling from the same
parent while the held-out NMR gap persists. Fixed-route validation favored this
branch; a second route seed confirmed its promotion into the retained chain.

Evidence: journal lines 434-496 and 625-649; original run log.
Source locations and revision: ../../README.txt.
