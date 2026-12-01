# Model provider deployment

Deployment and runtime for NMR model providers.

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

Docker-backed Make commands accept `DOCKER_CONTEXT=<name>`. If it is omitted
from an interactive command, Make offers the contexts Docker lists with local
Unix-socket endpoints; unattended commands must pass the name explicitly. The
selected socket stays fixed through nested builds, deployment checks and cleanup.
Remote Docker contexts and ambient `DOCKER_HOST` settings are not used. This
operator environment's selected local context is `science`. For example:

```sh
make provider/deployment/status DEPLOYMENT=example DOCKER_CONTEXT=science
```

Commands that do not contact Docker, such as `make help`, `make runner/list` and
deployment initialization, do not ask for a context.

### Shared API and delivery binding

The API issues provider credentials. The [shared provider tools](https://github.com/numpde/nmr-provider-tools)
run the host API proxy and durable result outbox. Install both services before
starting a provider.

Initialize the scientific deployment and review its policy, implementation
inputs and runner targets:

```sh
make provider/deployment/init DEPLOYMENT=example
```

`config/deployments/example/provider.toml` owns process and lane policy. Create
`secrets/deployments/example/api.toml` with the API settings and paths to the
issued provider credential and optional CA. For example, using placeholder values:

```toml
[api]
origin = "https://api.example.invalid"
profile = "run"
topology = "dev-local"
provider_ref = "provider:example"
credential_file = "/home/operator/.local/share/nmr/credentials/api.example.invalid/run/example/credential.json"
exchange_seconds = 30
retirement_seconds = 5
# ca_file = "/absolute/private/api-ca.pem"
```

The shared operator settings select the socket volumes and access group.
Interpreter credentials remain separate under
`secrets/deployments/example/implementations/<implementation>/`.
The API profile and provider reference must match the issued credential; the
topology must match the API deployment.

Config preview and startup capture the same selected settings and inputs,
using the installed provider image. The private API settings must be owned by
the operator with mode 0400 or 0600. The signing credential is installed under
`~/.local/share/nmr/credentials/<API-hostname>/<profile>/<provider-id>/credential.json`
on the Docker host, owned by the mapped provider UID with mode 0400 or 0600.
The runtime-UID helper admits it and passes only its public identity to the
generation freezer. The provider receives the original credential through a
read-only file bind; generations contain no signing-key copy. Other
configuration and CA inputs must be owned by root or the operator and must not
allow group/other writes. The provider mounts its frozen generation, which is
retained for container restart.

Changing the installed signing key requires an API-authorized credential change,
provider recreation, and a signed-request check. Retained outbox work must be
considered before retiring the previous credential.

The provider owns Hello, START, progress and reads; the outbox owns terminal
HTTP delivery after its durable acknowledgement. Both use the shared API proxy.
Freezing inputs does not establish API reachability.

Test-base wheel selection, production input freezing and disposable provider
proofs all use the pinned
`linux-idmap` implementation carried by the verified provider-core acquisition
release. The selected Docker engine is probed before any private bind-mount
access is granted; container helper IDs and provider ACL IDs are translated
separately. An unmapped or unconfirmed identity stops the operation. Host-owned
fixture directories remain private; do not loosen their modes to accommodate
rootless Docker.

### Build and inspect

Prepare dependencies in an explicit common wheelhouse. The acquisition command
offers declared runners or `all`, then their supported targets or `all`, using
the existing inventory. Supply both selectors in unattended commands. Each
selected environment keeps its own locks, Python image and package catalogs;
common provider/test dependencies are prepared independently. Matching locked
files are reused; missing files are acquired into the selected shared pool.
When acquisition is needed, its worker has no direct network route. A shared
proxy sends its HTTP traffic through the selected interface; `system` uses the
host's normal route and configured resolver, including a local DNS stub. Named
interfaces retain their link-specific resolver selection. Cached-input checks
do not start the proxy.

The shared SDK uses the exact GitHub wheel identified by the checked-in release
pin and install lock, or its verified cached copy. Scientific packages use their
selected target's declared package catalogs. Prepare the declared Python and
build-frontend images separately. Provider, test-base and native dependency
installation then runs offline from WHEELHOUSE; missing or mismatched files
fail locally. SDK installation refuses conflicting scientific package versions.

The shared wheelhouse tool reuses matching files and verifies downloads against
their locks before publishing them in the pool. It preserves a conflicting
same-name file and reports the conflict instead of replacing it. An interrupted
download may leave a temporary file; offline builds still check the selected
package hashes. Do not run an image build against the same pool while
acquisition is active.

```sh
make packages/wheelhouse WHEELHOUSE=cache/wheels NETWORK_INTERFACE=system RUNNER=all TARGET=cpu-x86_64
make test-image/base/build WHEELHOUSE=cache/wheels
make provider/image/build WHEELHOUSE=cache/wheels
make runner/image/build RUNNER=e_01_jvae_nmrexp TARGET=cpu-x86_64 WHEELHOUSE=cache/wheels
```

Build capture requires a clean committed checkout. Provider and runner images
have independent input identities; a matching image can be reused across
unrelated commits. Image builds use `--pull=false --network none` and do not
request a network-interface choice. Acquisition owns `NETWORK_INTERFACE`.

The deployment's `config/deployments/<name>/provider.toml` selects the shared
socket project and group under `[delivery]`. Preview and startup use that same
provider-owned file; provider API identity and credentials remain under
`secrets/deployments/<name>/`.

```sh
make provider/deployment/config DEPLOYMENT=localhost
make provider/deployment/up DEPLOYMENT=localhost
```

Preview requires the input-matched provider image because it executes its
freezer. It prints a composition for inspection; its temporary captured input
paths are removed afterward. Before stopping the incumbent, startup validates
frozen inputs and performs one signed Jobs read from the candidate container to
check its API route, TLS trust and read access. The probe does not announce the
provider, start an Attempt or run a model. Startup then starts the selected
runners and provider.

If an owned local tmpfs provider-lifetime or runner socket volume has different
tmpfs options from the selected deployment, startup can repair it automatically
after the provider has drained and the affected containers have stopped cleanly.
It checks that no other container uses the volume before replacing it. A foreign,
persistent, or unverified volume is left untouched and startup reports what could
not be confirmed. The shared delivery queue is not part of this repair.

```sh
make provider/deployment/status DEPLOYMENT=example
make provider/logs DEPLOYMENT=example
make runner/logs DEPLOYMENT=example IMPLEMENTATION=e01
```

### Stop and clean up

Use the idempotent teardown command; pass the name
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

Retire obsolete provider, runner and labelled test images with
`make packages/images/retire`. Successful image builds, test-image preparation,
and `provider/deployment/up` also invoke that operation after releasing their
image locks. If retirement cannot finish, the completed build or deployment
remains successful and the command tells you how to retry retirement.

Retirement preserves images referenced by any container, every retained frozen
deployment recipe in this checkout (including stopped deployments), and the current committed
product/runner inputs and test-image references. It removes only positively
owned obsolete images, without force or parent-image pruning. Volumes,
wheelhouses, build caches and unrelated images are outside this operation.
Images less than 24 hours old are also retained. Docker's creation time is not
the time a cached image was last tagged, so this is an age buffer, not a
24-hour reservation after each build. Retain a staged image through a saved
deployment recipe or a separate intentional alias when its inputs may stop
being current before deployment.
Unlabelled historical test images and images with unfamiliar aliases are kept.

Use one canonical checkout for this image family on the selected Docker engine.
Cooperating builds, image-using proofs and deployments hold a shared checkout
directory lock; retirement holds it exclusively. Direct Engine commands and
other checkouts do not participate.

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
resolution and package acquisition are explicit networked operations documented
by `make help`. Image construction consumes the prepared dependencies offline.

With a built runner image, `make runner/test/memory RUNNER=<runner> TARGET=<target>`
runs the composition proof and reads Linux `memory.peak` after child retirement,
before stopping its supervisor. This measures whole-container charged memory,
including the worker, supervisor and accounted file cache; it does not measure
GPU memory. Failed or uncertain proof operations retain their resources for
inspection. See [note 046](notes/046_acquisition_and_proof_boundaries_20261029.txt).

The model-behavior lane receives the interpreter endpoint directory as
`CONFIG_DIR`; the production provider container mounts it read-only at
`/run/secrets/magnet-provider/implementations/e01/openai-chat-completions.d/`.

Interpreter endpoints are tried in lexical filename order. Only files ending
in `.toml` are active; `.toml.disabled` files are ignored. For a local primary
and remote fallback, use an earlier filename for the local endpoint. Deployment
startup snapshots each endpoint document and its sibling key and optional CA
files, so changing them requires redeployment. The TOML filename identifies the
endpoint; `url` is the complete HTTPS Chat Completions URL, and `key_file` and
optional `ca_file` name sibling files. See the implementation's example.

The shared interpreter divides the overall interpretation deadline among the
remaining models and manages retries and corrections within those windows. A
model's report that it cannot interpret the input is unverified and can hand
off to the next model when one remains within the deadline. It is not itself
proof that the caller's input is invalid. If every model is exhausted, the job receives an operational
interpretation failure. An incorrect interpretation that passes validation
cannot be identified by this fallback mechanism.

Diagnostic mode records each request's messages and the assistant reply,
including preceding tool-rejection feedback. It also retains the request when
transport fails before a reply. Configured keys and recognizable credential
forms are redacted before a 1,048,576-character limit per turn; truncation is marked.
Use `SHOW_MODEL_OUTPUT=0` to suppress transcripts. Keep captured diagnostics
private; they may contain fixture inputs and model reasoning.

## Terminal delivery

The provider submits the exact prepared COMPLETE/FAIL bytes to the shared outbox.
A matching durable local acknowledgment transfers publication ownership; it does
not prove API completion. The shared service owns publication, retries and
pending or held obligations. Scientific execution is never replayed to recover a
terminal report.

While intake is full or temporarily unavailable, the affected lane retains the
result in memory and retries the same handoff. A lost
acknowledgment can be retried safely: the shared queue deduplicates the identical
outcome and publication inputs.
If the producer dies before receiving an acknowledgment, the Attempt may remain
unresolved. The provider does not infer failure from a missing queue row or
synthesize an orphan FAIL. API expiry remains server-owned; this work does not
qualify production expiry maintenance.

See `notes/040_shared_terminal_handoff_20261026.txt` for the current boundary and
qualification limits. Older journal/reconciliation notes record displaced
implementations and do not define current commands.

## Design map

- `notes/000_analysis_lifecycle.html` illustrates the earlier lifecycle and its
  target responsibilities; note 040 owns the current delivery boundary.
- `notes/011_provider_process_vertical_slice_20260717.txt` records the
  historical provider-process design; note 040 supersedes terminal ownership.
- `notes/012_named_provider_deployments_20260721.txt` records the earlier named-deployment
  isolation and credential-installation design.
- `notes/013_proart_provider_operation_20260721.txt` records earlier host-specific operations
  for the public ProArt deployment.

Notes 001 through 010 retain work-package reasoning and historical evidence;
they are not parallel current-state authorities. The checked-in code and
`make help` remain authoritative for current commands.
