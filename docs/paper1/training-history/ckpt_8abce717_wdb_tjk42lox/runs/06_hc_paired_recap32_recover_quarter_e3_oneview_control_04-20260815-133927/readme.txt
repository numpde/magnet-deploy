06 - Restart the one-view control from the preserved parent

Delta from 05: initialize from its epoch-three checkpoint with a fresh optimizer;
run four local epochs at unchanged quarter rates with source-selection offset 15.
Inline validation is absent during this leg (every_n_epochs=5, no epoch zero).

Reason: the original continuing one-view process retained optimizer state while
the x4 alternative reset it, confounding that comparison. Restart both from the
same preserved weights. Four one-view epochs match the route exposure of one
x4 epoch, while retaining the different spectrum-selection policies. This
one-view control, rather than the x4 alternative, enters the retained chain.

Evidence: journal lines 853-938 and 964-1039; original run log.
Source locations and revision: ../../README.txt.
