19 - Final controlled rate reduction and retained checkpoint

Delta from 18: run one epoch with offset 41, halving rates to Muon 0.000009765625
and AdamW-rest 0.00000029296875. All other scientific settings remain unchanged.

Reason: the matched same-rate continuation improved validation NMR only slightly
and still missed the 0.15 goal. Test one colder sibling from run 18 at the same
source-selection epoch. This run achieved GNN train/validation KL below 0.04
and NMR train/validation KL below 0.15 on one checkpoint; its completion audit
passed. Retain checkpoint 8abce717, W&B tjk42lox, and stop this training chain.

Evidence: journal lines 2207-2317; original run log.
Source locations and revision: ../../README.txt.
