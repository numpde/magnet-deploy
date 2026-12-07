Magnet-CHF training configuration history

Checkpoint SHA-256:
8abce717213ffc658db60e5da5c591237c0ca238d0b52904cd162c555e7fc375
Final W&B run: tjk42lox

The runs/ directory contains the 19 original saved configurations in the
checkpoint's declared initialization chain, from fresh initialization to the
retained endpoint. Each config.yaml is a byte-for-byte copy from Magnet.
The ckpt_<hash>_wdb_<run> label and numbered run names follow Magnet's
training_settings_ckpt_8abce717_wdb_tjk42lox directory.

Source repository: https://github.com/numpde/magnet
Source revision: f45cbde9c0772c50467aa017fdd29bad6f97b5b1
Source base: src/magnet/stairway/e_02_ch_nmrexp/
Source configs: runs/proart/<original-run-id>/config.yaml
Remove the two-digit prefix and underscore from each directory name here
to obtain its original run ID. Historical paths inside the YAML are unchanged.

The source history index is:
config/experiment/serialization_and_supervision/
training_settings_ckpt_8abce717_wdb_tjk42lox/README.md
It records the run order and links the original logs and training journal.

Each run has a readme.txt summarizing its changes and recorded rationale.
Continuations load weights only and reset the optimizer; their source-selection
offset advances by the epochs retained from their parent. Summaries omit
routine run-name/path changes. Exact settings remain in config.yaml.

Evidence paths below are relative to Source base at Source revision:
  Run log: runs/proart/<original-run-id>/main.py.level=info.log
  Journal: notes/20260815-025041_training_paired_recap32_family_01.txt
The per-run readmes identify journal line ranges; journal times are CEST.
Pinned journal:
https://github.com/numpde/magnet/blob/f45cbde9c0772c50467aa017fdd29bad6f97b5b1/src/magnet/stairway/e_02_ch_nmrexp/notes/20260815-025041_training_paired_recap32_family_01.txt

Epochs retained from each run, in directory order:
  01-06 (full population): 1 + 3 + 4 + 4 + 3 + 4 = 19
  07    (20% subset):     5
  08-19 (50% subset):     1 + 4 + 1 + 4 + 1 + 1 + 1 + 1 + 1 + 1 + 1 + 1 = 18
  Total: 42 epochs across 19 runs.

Count the parent checkpoint selected by the next run, rather than the planned
epoch budget. In particular, run 05 planned seven epochs, but run 06 selects
its epoch-three checkpoint. The final run contributes its single epoch.

These are saved run configurations, not reconstructed launch recipes.
The initialization links record declared parents; intermediate checkpoint
tensors are not included in this snapshot.
