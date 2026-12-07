05 - Quarter-rate recovery branch

Delta from 04: halve rates again to Muon 0.00125 and AdamW-rest 0.00001875.
Plan seven epochs from its epoch-four weights with source-selection offset 12
and endpoint-only validation. The retained path uses only the first three epochs.

Reason: bracket continued half-rate training against lower rates after the
half-rate branch won. This process was stopped after epoch three so the next
one-view/x4 comparison could restart both children with fresh optimizers.
Its epoch-two checkpoint had already been rotated away, so epoch three became
the preserved common parent. Partial epoch-four work is outside this chain.

Evidence: journal lines 625-671 and 853-938; original run log.
Source locations and revision: ../../README.txt.
