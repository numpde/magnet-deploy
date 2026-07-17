# magnet-deploy

Deployment repository for verified Magnet model providers.

The repository currently contains the signed Server A client and one-Job
lifecycle, bounded Job discovery and input handling, generic interpretation
dispatch, the E01 processor, and CPU/CUDA images for the private E01 runner
service. The production runner process boundary is composed and exercised; the
production provider entrypoint, recurring discovery loop, and concrete LLM
transport remain deliberately absent.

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

## Design map

- `notes/000_analysis_lifecycle.html` teaches the current and target process,
  boundary, and value flow.
- `notes/001_gpu_provider_pull_worker_design_20260710.txt` is the parent
  architecture and records open production decisions.
- Notes 002 through 006 record the implemented controller, model closure,
  runner declaration, Job discovery, and interpreter slices.
- `notes/007_e01_runner_runtime_composition_20260717.txt` owns the implemented
  E01 runner process and container composition.

These notes explain intent and evidence. The checked-in code and `make help`
remain authoritative for current commands.
