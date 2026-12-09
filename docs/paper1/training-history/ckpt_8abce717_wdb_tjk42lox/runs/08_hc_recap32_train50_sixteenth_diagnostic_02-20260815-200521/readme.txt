08 - Expand to 50% and halve both rates

Delta from 07: expand the fixed training slice from 20% to 50% under the same
seed. Run one epoch from its epoch-five weights at Muon 0.0003125 and AdamW-rest
0.0000046875, with offset 24. Restore split-GPU train/validation. Use the upgraded
source-bound PreparedMol cache with explicit preparation compatibility settings;
remove the superseded preparation arguments from the preprocessing transforms.

Reason: the user requested a larger stable cohort. An unchanged-rate expansion
regressed, so a sibling from the same parent tested halving both rates. This
branch improved all four validation components and became the retained parent.

Evidence: journal lines 1158-1346; original run log.
Source locations and revision: ../../README.txt.
