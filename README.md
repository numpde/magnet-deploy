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

### Production connection material

`nmr-api-v1` owns provider credential issuance and public registration; follow
`~/repos/nmr-api-v1/secrets/README.md` for that workflow and its current provider
inventory. After the API has imported the public registration, securely copy
the one private signing artifact for this provider from the API profile's
`starter-provider-api-credentials/` directory to:

```text
secrets/provider.signing.private.json
```

Do not copy the aggregate `providers.registration.json` or API runtime secrets:
the former is imported by the API and the latter never belong in the provider.
Set the deployed API's HTTPS origin in `config/provider.toml`. Publicly trusted
deployments need no copied CA; the `/localhost` deployment modifier documents
the narrower same-host private-CA case. Run `make provider/secrets/prepare`
after installing or replacing any provider secret.

The supported verification command is:

```text
make check
```

The command rebuilds current source in the reviewed CPU test image and runs
without network access, credentials, OpenAI, a GPU, or a Docker socket inside
the container. Host Python is not a supported verification lane. Dependency
resolution and runner-image construction are explicit networked operations
documented by `make help`.

Interpreter access is separate from the API credential handoff.
`secrets/openai-chat-completions.d/10-remote.toml.example` is the safe,
non-secret template for one interpreter endpoint file. Ignored live endpoint
files sit beside it on development and deployment hosts. The model-behavior lane
receives that directory as `CONFIG_DIR`; the production provider container
mounts it read-only at
`/run/secrets/magnet-provider/openai-chat-completions.d/`.

## Design map

- `notes/000_analysis_lifecycle.html` teaches the current and target processes,
  boundaries, responsibilities, and value flow.
- `notes/011_provider_process_vertical_slice_20260717.txt` is the authoritative
  provider-process and deployment design.

Notes 001 through 010 retain work-package reasoning and historical evidence;
they are not parallel current-state authorities. The checked-in code and
`make help` remain authoritative for current commands.
