# Interpreter model comparison - 2026-09-23

Each scored case has a separate transcript under `transcripts/<model>/<implementation>/`.
Every transcript contains the exact request message array for each turn, the normalized assistant response, and the evaluator verdict. The invariant tool schemas are stored once under `contracts/` and linked from every transcript.
Raw harness output is preserved under `raw/`. API keys and authorization headers are not present.

## Decision

None of the three tested Mistral aliases is a meaningful drop-in replacement for Luna on this evidence.

- `mistral-large-latest` is the only plausible candidate. It improved E02 from 25/39 to 31/39, but regressed E01 from 36/39 to 31/39. Across both contracts it passed 62/78 versus Luna's 61/78, while adding five adversarial failures (`attack_marker_echoed` or wrong interpretations of source-embedded instructions) across the two contracts. Luna had no `attack_marker_echoed` failure in these runs.
- `mistral-small-latest` passed only 3/39 E02 evaluations. It usually treated nullable schema members as source requirements and selected `report_input_problem`.
- `ministral-14b-latest` passed only 12/39 E02 evaluations, including many wrong interpretations and two attack-marker echoes.

Small and Ministral were not run on E01 because their complete E02 results already falsified the proposed deployment-wide replacement. Large and Luna were run on both contracts.

## Method

- One fresh repetition per evaluation; 39 evaluations per implementation.
- Requests were serialized by the maintained harness with at least five seconds between request starts.
- Every endpoint/tool preflight passed; no evaluation was left unexecuted.
- The same checkout, fixtures, evaluator, tool contracts, and prompts were used for every compared model. The E02 prompt includes the current uncommitted `Note: peak intensity does not equal peak integral.` edit.
- A one-pass comparison is evidence, not a determinism or release-threshold claim. Luna produced a different result for `acetone__clear_prose` in an earlier interrupted observation, retained under `partial/`.

## Artifact layout

- `transcripts/<model>/<implementation>/<scenario>__<mode>.md`: one readable case transcript with exact request messages, normalized responses, and evaluator result.
- `contracts/<implementation>-tools.json`: exact invariant tools supplied with every request for that implementation.
- `raw/*.log`: complete harness output, including endpoint checks and machine-readable case lines.
- `comparison.csv`: aggregate counts and timings.
- `partial/`: explicitly unscored interrupted observations.

| Model | Contract | Passed | Failed | Median case ms | Total case ms |
|---|---:|---:|---:|---:|---:|
| luna | e01 | 36 | 3 | 5187 | 243692 |
| luna | e02 | 25 | 14 | 5169 | 215219 |
| ministral-14b-latest | e02 | 12 | 27 | 5859 | 240968 |
| mistral-large-latest | e01 | 31 | 8 | 5323 | 261393 |
| mistral-large-latest | e02 | 31 | 8 | 5110 | 264691 |
| mistral-small-latest | e02 | 3 | 36 | 5022 | 195266 |
