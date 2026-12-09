12 - Halve configured dropout

Delta from 11: run one epoch from its epoch-four weights with offset 34.
Halve every configured dropout from 0.0625 to 0.03125, including the encoders,
pooler, decoder attention and nested slot branches. Keep rates and losses fixed.

Reason: a replay on identical molecules and routes found a substantial
training-mode penalty, motivating a controlled dropout test. All four ordinary
branch KLs improved, including validation, and the checkpoint audit passed.

Evidence: journal lines 1681-1765; original run log.
Source locations and revision: ../../README.txt.
