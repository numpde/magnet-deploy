# magnet-deploy

Deployment repository for verified Magnet model providers.

The repository contains the production provider process, signed NMR API
lifecycle, recurring bounded Job discovery, generic OpenAI-compatible
interpretation, E01 analysis processor, and private E01 runner service. CPU and
CUDA runner targets are declared; the complete provider composition is exercised
with the CPU target through a network-isolated fake peer.

## Result detail

Include `verbosity: low`, `verbosity: medium`, or `verbosity: max` in the Job
text to choose returned fields. Omission selects medium. This changes result
detail only; model inputs, generation settings, candidate count and ranking
stay unchanged. Max returns the complete public document without filtering.

For E01/E02, low retains candidate structures, summed log-probabilities, token
counts, termination flags, interpreter provenance, generation settings and seed.
Medium adds the interpreted NMR input. Max also retains token IDs, token strings
and additional exported fields.

For G01, every level retains the interpreted molecular/solvent input and
interpreter provenance. Low returns the mapped structure, atom indices, shifts
and hydrogen multiplicities. Medium adds the full J-candidate and J-count
probability arrays. Max retains all exported fields. Atom correspondence and
values are preserved at every level; no summary or derived scientific value is
created.

## Operator map

`make help` is the authoritative operator surface. It lists the current runner
selectors and examples, networked maintenance lanes, local runtime operations,
and the checkout artifacts each command may replace. Do not infer commands from
older design notes.

### Connection material

`nmr-api-v1` owns provider credential issuance and public registration; follow
`~/repos/nmr-api-v1/secrets/README.md` for that workflow and its current provider
inventory. After the API has imported the public registration, initialize one
local deployment and install its matching private signing artifact:

```sh
make provider/deployment/init DEPLOYMENT=localhost
make provider/image/build
make provider/credential/install DEPLOYMENT=localhost
```

The installer discovers API-issued provider credentials under
`~/repos/nmr-api-v1/secrets/<profile>/providers/<provider-id>/` by default,
validates each `signing.private.json` with the provider's production parser from
the exact input-matched provider image, and prompts if more than one is
compatible. Use `PROFILE` and `PROVIDER_REF` for unattended selection, plus
`CREDENTIAL_REF` when one provider has multiple issued artifacts. Use
`NMR_API_V1_DIR` when the sibling checkout is elsewhere. A different installed
credential is never replaced silently.

Do not copy the sibling provider `registration.json` or API runtime secrets into
Magnet: the former is imported by the API authority and the latter never belong
in the provider. Interpreter credentials are separate: copy the initialized
deployment's `00-remote.toml.example` to an ignored `*.toml` file in the same
directory and fill in one usable endpoint under
`secrets/deployments/localhost/implementations/e01/openai-chat-completions.d/`.

Under `config/deployments/localhost/`, review `provider.toml`,
`deployment.toml`, and `implementations/e01.toml`. The process document owns
generic process and lane policy, the deployment document selects the E01
target, and the implementation document owns E01 runner and interpreter policy.
The provider never mounts these live inputs. Deployment startup copies the
exact selected inputs into a private provider-readable generation, validates
that generation, and retains it for container restart. Each deployment name
owns its config, credentials, Compose project, lifecycle lock, containers, and
retained runner state; provider and runner images remain shared.

### Build the deployment images

Both connection modes use the same independently identified provider and runner
images. The checkout must be clean when a build captures its revision. The build
then consumes only those committed Git bytes, so later checkout movement cannot
alter or revoke a verified artifact; matching existing images may be reused:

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
  DEPLOYMENT=localhost \
  LOCALHOST_CA_CERTIFICATE="$HOME/repos/traefik-nmr-api/state/dev-local/tls/ca.crt"

make provider/deployment/up/localhost \
  DEPLOYMENT=localhost \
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

Repeat the connection-material setup with `DEPLOYMENT=prod` and the production
credential before starting it; the `localhost` and `prod` trees are independent.

```sh
make provider/deployment/init DEPLOYMENT=prod
make provider/credential/install DEPLOYMENT=prod
# Review provider.toml, deployment.toml, and implementations/e01.toml.
# Then add the production interpreter endpoint.
make provider/deployment/config DEPLOYMENT=prod

make provider/deployment/up DEPLOYMENT=prod
```

There is no separate `prod` target: the ordinary target is the production path.
The `/localhost` suffix is the narrow exception that adds same-host routing and
private-CA trust.

For either mode, use the deployment name that was started. For example, inspect
the production deployment above with:

```sh
make provider/deployment/status DEPLOYMENT=prod
make provider/logs DEPLOYMENT=prod
make runner/logs DEPLOYMENT=prod
```

### Stop and clean up

Both connection modes use the same idempotent teardown command; pass the name
that was started. It does not need the target, CA, configuration, or credentials:

```sh
make provider/deployment/down DEPLOYMENT=prod
```

`down` stops and removes the provider, its selected runner containers, and their
project network. It preserves images, operator-owned configuration and secrets,
model artifacts, and runner volumes. A later `up` recreates the deployment from
those retained inputs.

There is deliberately no blanket `clean` target. Removing project volumes,
images, or operator-owned secrets is a separate administrative decision. Use
`down` for normal cleanup; complete host retirement requires those retained
resources to be reviewed and removed explicitly.

For NVIDIA driver, Container Toolkit, or host kernel upgrades, follow the
[host GPU upgrade procedure](notes/004_runner_declaration_and_target_locks_20260714.txt).
Stop affected deployments before the upgrade and exercise each deployment's
CUDA runner/GPU pairings before restarting it.

The supported verification command is:

```text
make test
```

The command rebuilds current source in the reviewed CPU test image and runs
without network access, credentials, OpenAI, a GPU, or a Docker socket inside
the container. Host Python is not a supported verification lane. Dependency
resolution and runner-image construction are explicit networked operations
documented by `make help`.

The model-behavior lane receives the interpreter endpoint directory as
`CONFIG_DIR`; the production provider container mounts it read-only at
`/run/secrets/magnet-provider/implementations/e01/openai-chat-completions.d/`.

For slower local reasoning models, the same live-test lane accepts explicit
request and overall interpretation budgets, for example:

```sh
make interpreter/model-behavior IMPLEMENTATION=e02 CONFIG_DIR=/private/local-model \
    REQUEST_TIMEOUT_SECONDS=90 INTERPRETATION_TIMEOUT_SECONDS=600 SHOW_MODEL_OUTPUT=0
```

Defaults remain 25 and 240 seconds. The turn budget is twice the request budget
plus 10 seconds, covering the transport's retry, backoff and cleanup. The total
budget bounds the whole interpretation, including repair turns. Both options
must be set on the Make command line; they affect qualification tests only, not
production deployment policy. The lane prints effective budgets with results.

Interpreter endpoints are tried in lexical filename order. Only files ending
in `.toml` are active; `.toml.disabled` files are ignored. For a local primary
and remote fallback, use an earlier filename for the local endpoint. Deployment
startup snapshots these files, so changing their order requires redeployment.
The interpretation deadline is shared across endpoints and repairs: budget for
fallback as well as the primary's three possible turns. With 190-second turns,
a 900-second aggregate leaves 330 seconds after three full primary turns.

`make test/integration` deterministically checks endpoint ordering, bounded
connection/429/timeout retries, repair exhaustion, reasoning replay, fresh
fallback history, E02 hydrogen correction, and terminal input-problem behavior.
It uses the real transport and interpreter with simulated HTTP responses,
without network access or credentials. `make interpreter/model-behavior`
separately qualifies each configured live model against the shared fixtures;
it measures model behavior, not automatic fallback. A reported input problem
or an incorrect answer that passes validation does not trigger fallback.

Diagnostic mode records each request's messages and the assistant reply,
including preceding tool-rejection feedback. It also retains the request when
transport fails before a reply. Configured keys and recognizable credential
forms are redacted before a 1,048,576-character limit per turn; truncation is marked.
Use `SHOW_MODEL_OUTPUT=0` to suppress transcripts. Keep captured diagnostics
private; they may contain fixture inputs and model reasoning.

## Terminal lifecycle contracts

Complete and fail commands are retained before sending in the private
`terminal-outbox` deployment volume. Restart restores the exact bytes and claims
their Attempt keys before generic interruption reconciliation. A matching
validated receipt confirms delivery; later refusals preserve earlier uncertainty.
Held reports stop startup admission and retain their result or failure payload.
Do not delete the volume or edit records to clear a hold. Operator
inspection/reconciliation/archive commands are the next required slice and are
not implemented yet; see `notes/023_durable_terminal_outbox_20260914.txt`.

The API remains authoritative for Attempt state. Generic reconciliation may fail
an abandoned in-progress Attempt only when no retained terminal obligation owns
its key. Provider computations are not resumed or regenerated from the outbox.

`run_outcome.py` is the single exact-type runtime membership authority for both
authoritative terminal outcomes and terminal reconciliation evidence. Delivery,
recovery, and lane-service consumers use those predicates instead of maintaining
parallel carrier inventories.

## Design map

- `notes/000_analysis_lifecycle.html` teaches the current and target processes,
  boundaries, responsibilities, and value flow.
- `notes/011_provider_process_vertical_slice_20260717.txt` is the authoritative
  provider-process and runtime-composition design.
- `notes/012_named_provider_deployments_20260721.txt` records the named-deployment
  isolation and credential-installation design.
- `notes/013_proart_provider_operation_20260721.txt` is the host-specific runbook
  for the public ProArt CUDA deployment.

Notes 001 through 010 retain work-package reasoning and historical evidence;
they are not parallel current-state authorities. The checked-in code and
`make help` remain authoritative for current commands.

Inspect retained terminal work after stopping the owning deployment with
`make provider/deployment/down DEPLOYMENT=<name>`, then run
`make provider/deployment/journal/inspect DEPLOYMENT=<name>`. The command requires
the current committed provider image locally (`make provider/image/build`). It
checks deployment and volume ownership and uses an offline, read-only reader
without credentials. Output describes retained terminal obligations only; it is
not an inventory of starts or active computations. Recorded ownership identifies
the journal's existing owner, without asserting agreement with current credentials.
The output distinguishes stopped automation from permitted recovery on restart.
Preserve retained commands; inspection neither replays nor resolves held reports
and does not establish that an end user received an update.

After investigating a held terminal report, stop the deployment and inspect its
journal. If a fresh authenticated API read proves the exact Attempt closed,
archive that one obligation with the full `record_digest` from inspection:

```sh
make provider/deployment/journal/archive-closed DEPLOYMENT=<name> \
  PROVIDER_ATTEMPT_KEY='<retained key>' EXECUTION_ATTEMPT_REF='<Attempt reference>' \
  RECORD_DIGEST='sha256:<full record digest>' REASON='<investigation and disposition>'
```

This uses the locally installed image matching the checkout, the deployment's
provider configuration and signing credential, and its exclusively owned outbox.
For private TLS trust, put the CA at
`config/deployments/<name>/server-a-ca.crt` and configure the standard container CA
path. No interpreter credentials are mounted. Live, unverified, foreign, stale,
or legacy records without retained Job identity remain held.

The command retains exact report bytes, identity, uncertainty, original evidence,
reason and verified snapshot inside `terminal.sqlite3`; its output identifies the
archive key and digest. Archival changes no API state, proves no report delivery,
and sends no end-user update. The provider stays stopped. Restart resumes eligible
work and will not resend the archived command. If the command or cleanup fails,
archive state can be uncertain: preserve the volume, inspect it, and retry only
the same investigated selection after confirming the temporary container stopped.
