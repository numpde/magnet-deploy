# AGENTS.md

Scope: this repository except where a deeper `AGENTS.md` overrides it.

## Engineering posture

- Keep changes on the critical path to the active delivery capability.
- Prefer explicit contracts, local failure, and small replacement seams over
  framework-shaped abstractions.
- Add a file, target, dependency, container, or interface only with its first
  real consumer.
- Preserve unrelated dirty-worktree changes. Stage and commit explicit paths.
- Reviewed product prompt templates are code and may be committed. Never commit
  credentials, private keys, captured user prompts or model responses, raw
  proprietary scientific data, or unreviewed model artifacts.

## Verification

- The host shell orchestrates through `make`; routine Python checks run in the
  reviewed containers.
- Default checks must not require network access, credentials, OpenAI, a GPU,
  or the Docker socket inside a container.
- Generated artifacts require deterministic write and no-write check lanes.
- Use focused checks while iterating and widen only at capability boundaries.

## Design records

- Keep durable design and operational notes under `notes/`.
- Update the active design when implementation establishes a different fact.
- Record unresolved product or scientific questions explicitly; do not hide
  them behind defaults or placeholders.
