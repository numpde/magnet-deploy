07 - Screen lower rates on a fixed 20% training subset

Delta from 06: use a fixed 20% training hash slice (seed 20260815), five epochs,
Muon 0.000625 and AdamW-rest 0.000009375. Offset is 19. Add the bounded
PreparedMol cache and training memoization; halve train sorting/batch limits
to 2048/4096/256 (sort buffer/total tokens/max examples). Disable timing logs,
use one GPU for train and validation, and restore epoch-zero/per-epoch validation.

Reason: the full-population path plateaued and preprocessing made rate brackets
too costly. The cache and smaller cohort enable a bounded rate screen. The
eighth-rate endpoint improved held-out NMR; the next retained run expands to 50%.

Evidence: journal lines 1003-1208; original run log.
Source locations and revision: ../../README.txt.
