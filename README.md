# magnet-deploy

Deployment repository for verified Magnet model providers.

The repository contains the production provider process, signed Server A
lifecycle, recurring bounded Job discovery, generic OpenAI-compatible
interpretation, E01 analysis processor, and private E01 runner service. CPU and
CUDA runner targets are declared; the complete provider composition is exercised
with the CPU target through a network-isolated fake peer.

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
receives that directory as `CONFIG_DIR`; the production provider container
mounts it read-only at
`/run/secrets/magnet-provider/openai-chat-completions.d/`.
`make provider/secrets/prepare` explains and confirms the exact host ACL required
by the fixed non-root provider before either use. Run it again after adding or
replacing a live secret file; it deliberately installs no inheritable ACL.

## Design map

- `notes/000_analysis_lifecycle.html` teaches the current and target processes,
  boundaries, responsibilities, and value flow.
- `notes/011_provider_process_vertical_slice_20260717.txt` is the authoritative
  provider-process and deployment design.

Notes 001 through 010 retain work-package reasoning and historical evidence;
they are not parallel current-state authorities. The checked-in code and
`make help` remain authoritative for current commands.
