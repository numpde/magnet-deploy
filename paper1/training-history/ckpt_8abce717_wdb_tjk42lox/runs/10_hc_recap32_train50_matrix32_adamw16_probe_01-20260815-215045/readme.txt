10 - Reduce only the matrix learning rate

Delta from 09: run one epoch from its epoch-four weights, halving Muon to
0.00015625 while keeping AdamW-rest at 0.0000046875. Offset is 29. Replace
the older dataset-level prepared-molecule lookup with the canonical run artifact
f95b57155d7f and record its identity. Population, dropout and objectives stay fixed.

Reason: validation drift coincided with substantial matrix motion while the
other parameter group moved much less. Test less matrix motion without further
reducing the AdamW-rest rate. Both held-out branches improved, reversing the drift.

Evidence: journal lines 1347-1482; original run log.
Source locations and revision: ../../README.txt.
