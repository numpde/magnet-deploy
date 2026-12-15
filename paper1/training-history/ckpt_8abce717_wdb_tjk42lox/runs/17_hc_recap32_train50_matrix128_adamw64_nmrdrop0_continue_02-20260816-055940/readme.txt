17 - Check persistence of the colder-rate gain

Delta from 16: load its epoch-one weights and advance source-selection offset
to 39. Run one epoch at unchanged rates, dropout, population and objectives.

Reason: the preceding gain came from a single epoch. This continuation improved
validation NMR KL by another 0.001437 while preserving the other targets.
A subsequent same-rate child was flat and rejected; run 18 branches from this
retained endpoint rather than that rejected child.

Evidence: journal lines 2044-2164; original run log.
Source locations and revision: ../../README.txt.
