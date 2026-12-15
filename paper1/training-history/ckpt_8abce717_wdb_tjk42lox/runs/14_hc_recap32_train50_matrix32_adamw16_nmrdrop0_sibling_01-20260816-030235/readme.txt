14 - Remove dropout only from the NMR input path

Delta from 13: run one epoch with offset 36, setting NMR-encoder and peak-to-atom
dropout from 0.03125 to zero. Keep graph, pooler and decoder dropout at 0.03125;
rates, objectives and population remain unchanged.

Reason: an unchanged sibling improved training but worsened held-out NMR.
Test targeted dropout removal from the same parent and source-selection epoch.
This sibling improved validation NMR against that control while preserving the
GNN targets, and its checkpoint audit passed.

Evidence: journal lines 1793-1860; original run log.
Source locations and revision: ../../README.txt.
