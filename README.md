# magnet-deploy

Deployment repository for verified Magnet model providers.

The repository contains the production provider process, signed NMR API
lifecycle, recurring bounded Job discovery, generic OpenAI-compatible
interpretation, E01 analysis processor, and private E01 runner service. CPU and
CUDA runner targets are declared; the complete provider composition is exercised
with the CPU target through a network-isolated fake peer.

## Operator map

`make help` is the authoritative operator surface. It lists the current runner
selectors and examples, networked maintenance lanes, local runtime operations,
and the checkout artifacts each command may replace. Do not infer commands from
older design notes.

### Connection material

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
Interpreter credentials are separate: copy
`secrets/openai-chat-completions.d/10-remote.toml.example` to an ignored
`*.toml` file in the same directory and fill in one usable endpoint.

Before the first deployment, copy `config/provider.toml.example` to the ignored
`config/provider.toml`, set its run generation and NMR API connection, then run
`make provider/secrets/prepare`. Run the preparation command again after
installing or replacing any provider secret.

### Build the deployment images

Both connection modes use the same independently identified provider and runner
images. Build them from a clean committed checkout; matching existing images may
be reused:

```sh
make provider/image/build
make runner/image/build \
  RUNNER=e_01_jvae_nmrexp \
  TARGET=cpu-x86_64
```

### Same-host `nmr.localhost`

Use this mode when the provider container and the dev-local edge run on the same
Docker host. Configure the provider with the edge's HTTPS origin and the stable
in-container CA path:

```toml
[server_a]
origin = "https://nmr.localhost:10443"
tls_ca_certificate_path = "/run/config/magnet-provider/server-a-ca.crt"
```

Optionally render the deployment first, then start it with the edge repository's
public CA:

```sh
make provider/deployment/config/localhost \
  RUNNER=e_01_jvae_nmrexp \
  TARGET=cpu-x86_64 \
  LOCALHOST_CA_CERTIFICATE="$HOME/repos/traefik-nmr-api/state/dev-local/tls/ca.crt"

make provider/deployment/up/localhost \
  RUNNER=e_01_jvae_nmrexp \
  TARGET=cpu-x86_64 \
  LOCALHOST_CA_CERTIFICATE="$HOME/repos/traefik-nmr-api/state/dev-local/tls/ca.crt"
```

The edge must already publish HTTPS on Docker's host-gateway interface. This
mode maps `nmr.localhost` to that gateway and mounts only the CA certificate;
the provider does not join the edge or API-private network. The command-line
path is on the host, while `tls_ca_certificate_path` is its fixed location
inside the provider container.

### Production or other public HTTPS deployment

Set `[server_a].origin` to the reachable provider API origin and omit
`tls_ca_certificate_path` when its certificate chains to the provider image's
normal public trust roots. Start it with the ordinary deployment target:

```sh
make provider/deployment/config \
  RUNNER=e_01_jvae_nmrexp \
  TARGET=cpu-x86_64

make provider/deployment/up \
  RUNNER=e_01_jvae_nmrexp \
  TARGET=cpu-x86_64
```

There is no separate `prod` target: the ordinary target is the production path.
The `/localhost` suffix is the narrow exception that adds same-host routing and
private-CA trust.

For either mode, inspect the two processes independently with:

```sh
make provider/deployment/status RUNNER=e_01_jvae_nmrexp
make provider/logs RUNNER=e_01_jvae_nmrexp
make runner/logs RUNNER=e_01_jvae_nmrexp
```

### Stop and clean up

Both connection modes use the same idempotent teardown command; it does not need
the target, CA, configuration, or credentials:

```sh
make provider/deployment/down RUNNER=e_01_jvae_nmrexp
```

`down` stops and removes both containers and their project network. It preserves
images, operator-owned configuration and secrets, model artifacts, and the
project volume that may contain an exact terminal API delivery awaiting
reconciliation. A later `up` can therefore resume safely.

There is deliberately no blanket `clean` target. Removing that retained volume
could discard the provider's sole local copy of an undelivered terminal command;
removing images or operator-owned secrets is also a different administrative
decision. Use `down` for normal cleanup. Complete host retirement requires those
resources to be reviewed and removed explicitly after confirming that no
terminal delivery remains outstanding.

The supported verification command is:

```text
make check
```

The command rebuilds current source in the reviewed CPU test image and runs
without network access, credentials, OpenAI, a GPU, or a Docker socket inside
the container. Host Python is not a supported verification lane. Dependency
resolution and runner-image construction are explicit networked operations
documented by `make help`.

The model-behavior lane receives the interpreter endpoint directory as
`CONFIG_DIR`; the production provider container mounts it read-only at
`/run/secrets/magnet-provider/openai-chat-completions.d/`.

## Design map

- `notes/000_analysis_lifecycle.html` teaches the current and target processes,
  boundaries, responsibilities, and value flow.
- `notes/011_provider_process_vertical_slice_20260717.txt` is the authoritative
  provider-process and deployment design.

Notes 001 through 010 retain work-package reasoning and historical evidence;
they are not parallel current-state authorities. The checked-in code and
`make help` remain authoritative for current commands.
