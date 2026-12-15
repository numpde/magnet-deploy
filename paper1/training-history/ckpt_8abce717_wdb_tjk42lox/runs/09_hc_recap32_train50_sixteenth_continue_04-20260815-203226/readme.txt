09 - Test whether the lower-rate expansion keeps improving

Delta from 08: initialize from its epoch-one weights; extend the local budget
to four epochs with source-selection offset 25. Keep the 50% cohort, rates,
dropout, objectives, cache and per-epoch validation unchanged.

Reason: the one-epoch expansion result needed a longer continuation before
another intervention. Training improved, but validation peaked then drifted;
the next retained child therefore reduces only the matrix learning rate.

Evidence: journal lines 1292-1439; original run log.
Source locations and revision: ../../README.txt.
