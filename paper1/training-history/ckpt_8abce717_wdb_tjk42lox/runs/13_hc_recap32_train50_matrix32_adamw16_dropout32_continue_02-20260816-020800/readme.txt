13 - Continue at half dropout

Delta from 12: load its epoch-one weights into a fresh optimizer and advance
source-selection offset from 34 to 35. Run one epoch with the same rates,
0.03125 dropout, population and objectives.

Reason: test whether the half-dropout gain persists. All four ordinary KLs
improved again, although the NMR validation improvement was smaller. A later
unchanged child regressed and was rejected; run 14 branches from this run instead.

Evidence: journal lines 1715-1833; original run log.
Source locations and revision: ../../README.txt.
