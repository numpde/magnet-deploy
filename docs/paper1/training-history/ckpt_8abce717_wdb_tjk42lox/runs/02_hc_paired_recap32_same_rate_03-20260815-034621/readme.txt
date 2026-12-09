02 - Three more epochs at the starting rates

Delta from 01: load its epoch-one weights into a fresh optimizer; run three
epochs with source-selection offset 1. Make selection offsets explicit and fix
evaluation source selection at epoch zero. Validate only at the leg's endpoint.
Keep rates, dropout, objectives and the full training population unchanged.

Reason: the first checkpoint was healthy and still early in training. Continue
the improving direction before testing lower learning rates.

Evidence: journal lines 196-253; original run log.
Source locations and revision: ../../README.txt.
