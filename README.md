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

### Shared API and delivery binding

The API owns provider credential issuance and public registration. The
[shared delivery service](https://github.com/numpde/nmr-provider-tools/tree/v0.2.1)
owns the operator binding definition and terminal publication. Install that
service before starting a provider; keep the original API-issued credential and
optional CA paths in its binding. This repository no longer installs a second
API credential or owns a terminal outbox.

Initialize the scientific deployment and review its policy, implementation
inputs and runner targets:

```sh
make provider/deployment/init DEPLOYMENT=example
```

`config/deployments/example/provider.toml` owns process/lane policy and local
handoff time budgets. API origin, signing identity, trust, socket and group come
from the selected shared binding. Interpreter credentials remain separate under
`secrets/deployments/example/implementations/<implementation>/`.

Config preview and startup capture the same selected definition and inputs,
using the installed provider image. The signing credential must be owned by the
operator with mode 0400 or 0600; configuration and CA inputs must be owned by
root or the operator and must not allow group/other writes. The provider mounts
its frozen generation, which is retained for container restart.

The producer owns Hello, START, progress and reads; the shared service owns
terminal HTTP delivery. For `local` and `mapped` routes, the producer preserves
the API hostname and maps an explicit loopback peer address to Docker's
`host-gateway`. The API must listen on an address reachable through that gateway;
a host listener bound only to loopback is insufficient. `local` also joins the
binding's selected Docker network. For `external` routes, the producer uses its
own container network and DNS; the publisher's interface and resolver grants
remain with the shared service. Literal loopback API origins and unspecified
peer addresses are refused. These settings preserve the configured API origin
and TLS trust; successful input freezing does not establish API reachability.

### Build and inspect

Prepare dependencies in an explicit common wheelhouse. The acquisition command
offers declared runners or `all`, then their supported targets or `all`, using
the existing inventory. Supply both selectors in unattended commands. Each
selected environment keeps its own locks, Python image and package catalogs;
common provider/test dependencies are prepared independently. Cached files are
reused, new files are added, and conflicting existing bytes are preserved.

The shared SDK uses the exact GitHub wheel identified by the checked-in release
pin and install lock, or its verified cached copy. Scientific packages use their
selected target's declared package catalogs. Prepare the declared Python and
build-frontend images separately. Provider, test-base and native dependency
installation then runs offline from WHEELHOUSE; missing or mismatched files
fail locally. SDK installation refuses conflicting scientific package versions.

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

Select the same shared definition and binding for preview and startup:

```sh
make provider/deployment/config DEPLOYMENT=example \
  DELIVERY_BINDINGS=/absolute/bindings.toml DELIVERY_BINDING=example
make provider/deployment/up DEPLOYMENT=example \
  DELIVERY_BINDINGS=/absolute/bindings.toml DELIVERY_BINDING=example
```

Preview requires the input-matched provider image because it executes its
freezer. It prints a composition for inspection; its temporary captured input
paths are removed afterward. Before stopping the incumbent, startup validates
frozen inputs and performs one signed Jobs read from the candidate container to
check its API route, TLS trust and read access. The probe does not announce the
provider, start an Attempt or run a model. Startup then starts the selected
runners and provider.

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
`make packages/images/retire`. Successful `provider/deployment/up` also invokes
that same operation after releasing its deployment locks. If retirement cannot
finish, the deployment remains successful and the command tells you to retry
the retirement target separately.

Retirement preserves images referenced by any container, every retained frozen
deployment recipe in this checkout (including stopped deployments), and the current committed
product/runner inputs and test-image references. It removes only positively
owned obsolete images, without force or parent-image pruning. Volumes,
wheelhouses, build caches and unrelated images are outside this operation.
Unlabelled historical test images and images with unfamiliar aliases are kept.

Use one canonical checkout for this image family on the selected Docker engine.
Cooperating builds, image-using proofs and deployments hold a shared checkout
directory lock; retirement holds it exclusively. Direct Engine commands and
other checkouts do not participate. Retained selected-build operations must be
reconciled by their existing owner before images can be retired.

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
runs the existing composition proof and reads Linux `memory.peak` after child
retirement, before stopping its supervisor. This measures whole-container
charged memory, including the worker, supervisor and accounted file cache.
For E01/E02, the scope includes cold loading and the same authored fixture at
three result verbosity levels with the production decode policy. It does not
measure GPU memory or qualify every input and internal protocol limit.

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

## Terminal delivery

The provider submits the exact prepared COMPLETE/FAIL bytes to the shared outbox.
A matching durable local acknowledgment transfers publication ownership; it does
not prove API completion. The shared service owns publication, retries and
pending or held obligations. Scientific execution is never replayed to recover a
terminal report.

While intake is full or temporarily unavailable, the provider retains the result
in memory, retries the same bytes and pauses new admissions across lanes. A lost
acknowledgment can be retried safely: the shared queue deduplicates exact outcomes.
If the producer dies before receiving an acknowledgment, the Attempt may remain
unresolved. The provider does not infer failure from a missing queue row or
synthesize an orphan FAIL. API expiry remains server-owned; this work does not
qualify production expiry maintenance.

Before adopting shared delivery, replacement checks the old private terminal
volume offline and read-only. Unresolved or unrecognized state refuses startup
and preserves the volume. Closed history may remain; it is never imported,
republished or deleted by this cutover. Recover unresolved old obligations with
the previous owning revision before adopting the new producer.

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
