11 - Extend the matrix-only rate reduction

Delta from 10: initialize from its epoch-one weights and run four local epochs
with source-selection offset 30. Rates remain Muon 0.00015625 and AdamW-rest
0.0000046875. Keep the population, dropout, objectives and cache unchanged.

Reason: establish whether the one-epoch validation gain persists before changing
another setting. The later plateau prompted separate tests; rejected alternatives
are outside this endpoint's initialization chain.

Evidence: journal lines 1440-1535; original run log.
Source locations and revision: ../../README.txt.
