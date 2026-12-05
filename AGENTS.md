# AGENTS.md

Scope: this repository except where a deeper `AGENTS.md` overrides it.

## Engineering posture

- Keep changes on the critical path to the active delivery capability.
- Prefer explicit contracts, local failure, and small replacement seams over
  framework-shaped abstractions.
- Add a file, target, dependency, container, or interface only with its first
  real consumer.
- Preserve unrelated dirty-worktree changes. Stage explicit paths and use
  `git commit -- FILE...` so parallel staged work stays out of the commit.
- Give every commit a body explaining the change and its rationale, including
  meaningful verification when applicable.
- Reviewed product prompt templates are code and may be committed. Never commit
  credentials, private keys, captured user prompts or model responses, raw
  proprietary scientific data, or unreviewed model artifacts.

## Verification

- The host shell orchestrates through `make`; routine Python checks run in the
  reviewed containers.
- Direct shell entrypoints require Git mode `100755`. Keep shell libraries and
  interpreted helpers non-executable, and call them with `bash`, `sh`, or
  `source` explicitly. Use shared-owner syntax and entrypoint admission during qualification; do not
  recreate a provider-local script parser.
- Default checks must not require network access, credentials, OpenAI, a GPU,
  or the Docker socket inside a container.
- Generated artifacts require deterministic write and no-write check lanes.
- Use focused checks while iterating and widen only at capability boundaries.
- In a deliberately failing external-command test, capture the child diagnostic,
  prove the specific expected refusal (not merely a nonzero exit), and emit a
  concise `EXPECTED REJECTION` marker. Unexpected errors must remain diagnosable.
- Exercise real product adapters in fault-injection tests; replace the smallest
  stable external port and autospec its interface. Do not duplicate evolving
  private processor method signatures in fixtures.
- In asynchronous lifecycle tests, signal at the owner of the asserted fact:
  relay ACK confirms report intake, not SDK controller retirement, claim release
  or completed lane traversal. Assert these at the post-terminal owner boundary
  or after joining the actual controller; do not repair timing with sleeps.

## Error messages

- Apply the `improve-user-facing-text` and `write-helpful-errors` skills to every
  new or changed human-readable error surface, including exceptions, CLI stderr,
  logs, worker/protocol diagnostics and public errors.
- Inspect the failing condition, owner, caller/catch site, actual renderer and
  recipient. Name the blocked operation, show safe relevant evidence and explain
  why it is blocked. Report effects or uncertainty only when the boundary knows
  them; preserve exception classes, causes, protocol, retry and disclosure rules.
- Never copy secrets, raw private input, arbitrary object representations or
  unbounded text into publishable diagnostics. A generic public message does not
  make a private cause or traceback safe to publish.
- Obtain independent source-aware review and, for consequential or ambiguous
  wording, context-isolated reader teach-back. Test important facts, privacy and
  the rendered failure path without freezing incidental prose.
- Do not add a generic error framework or broad catch merely to improve wording.

## Design records

- Keep durable design and operational notes under `notes/`.
- Update the active design when implementation establishes a different fact.
- Record unresolved product or scientific questions explicitly; do not hide
  them behind defaults or placeholders.
