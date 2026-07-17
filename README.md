# magnet-deploy

Deployment repository for verified Magnet model providers.

The repository currently contains the signed Server A client and one-Job
lifecycle, bounded Job discovery and input handling, generic interpretation
dispatch, the E01 processor, and CPU/CUDA images for the private E01 runner
service. The OpenAI-compatible interpreter transport, hot-loaded prompts, and
ordered endpoint fallback are implemented. The production runner process
boundary is composed and exercised; the production provider entrypoint and
recurring discovery loop remain deliberately absent.

## Operator map

`make help` is the authoritative operator surface. It lists the current runner
selectors and examples, networked maintenance lanes, local runtime operations,
and the checkout artifacts each command may replace. Do not infer commands from
older design notes.

The supported verification command is:

```text
make check
```

The command rebuilds current source in the reviewed CPU test image and runs
without network access, credentials, OpenAI, a GPU, or a Docker socket inside
the container. Host Python is not a supported verification lane. Dependency
resolution and runner-image construction are explicit networked operations
documented by `make help`.

`secrets/openai-chat-completions.d/10-remote.toml.example` is the safe,
non-secret template for one interpreter endpoint file. Ignored live endpoint
files sit beside it on development and deployment hosts. The model-behavior lane
receives that directory as `CONFIG_DIR`; the intended provider container mounts
it read-only at `/run/secrets/magnet-provider/openai-chat-completions.d/`.
`make provider/secrets/prepare` explains and confirms the exact host ACL required
by the fixed non-root provider before either use. Run it again after adding or
replacing a live secret file; it deliberately installs no inheritable ACL.

## Design map

- `notes/000_analysis_lifecycle.html` teaches the current and target process,
  boundary, and value flow.
- `notes/001_gpu_provider_pull_worker_design_20260710.txt` is the parent
  architecture and records open production decisions.
- Notes 002 through 006 record the implemented controller, model closure,
  runner declaration, Job discovery, and interpreter slices.
- `notes/007_e01_runner_runtime_composition_20260717.txt` owns the implemented
  E01 runner process and container composition.
- `notes/008_openai_chat_interpreter_transport_20260717.txt` owns interpreter
  endpoint configuration, prompt loading, repair, fallback, and provenance.
- `notes/009_e01_interpreter_model_behavior_20260717.txt` designs the separate,
  opt-in real-model qualification lane and its measured 1H fixture boundary.

These notes explain intent and evidence. The checked-in code and `make help`
remain authoritative for current commands.
