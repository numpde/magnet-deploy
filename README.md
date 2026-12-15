# Model provider deployment

Deployment and runtime for NMR model providers.

The [Molecular debugger and computational NMR](https://numpde.github.io/magnet-deploy/)
site hosts the draft paper and interactive supporting information.

The repository composes the shared provider SDK with Magnet's E01 and E02
molecular generators and G01 spectrum predictor. The SDK owns Job discovery,
Attempt lifecycle, interpretation, scientific process dispatch and delivery.
Magnet owns model inputs, inference and public result meaning. CPU and CUDA
targets use the same declared package, build, test and retirement owners.
Execution qualification of this infrastructure cutover is still required;
the source change alone does not qualify or activate either host.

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

`make up` validates startup configuration offline before retiring the current
provider. It uses the existing `validate-startup` command, which reads the
same configuration, credentials and offering declarations without contacting
the API. The explicit `check-api` command remains available for a signed
discovery check, but API availability is no longer a deployment precondition.
A successful `up` confirms local startup; an accepted Hello confirms online
registration.

The source port uses the same checked-in Compose and small launcher as Chef/Mol.
Choose `deployments/localhost` on fw or `deployments/nmr-dapp32-com` on ProArt:
Use one canonical checkout for each deployment on its selected engine, as a
non-root operator. Lifecycle changes refuse containers labelled for another
checkout; a second checkout must not concurrently manage the same project.

```sh
make config DEPLOYMENT=localhost DOCKER_CONTEXT=science
make up DEPLOYMENT=localhost DOCKER_CONTEXT=science
make status DEPLOYMENT=localhost DOCKER_CONTEXT=science
make logs DEPLOYMENT=localhost DOCKER_CONTEXT=science
make down DEPLOYMENT=localhost DOCKER_CONTEXT=science
```

Required local image references must exist, and all parent/runner images must
support the selected SDK composition. Qualification is scoped to localhost CPU
execution; ProArt service activation is separate. No CUDA grants or scientific
settings are changed by this deployment-owner cutover.

The offline startup check does not initialize science or claim a Job. Up
selects each role's immutable image from the shared published build record and
requires the actual Compose image reference to resolve to that same ID. It then
compares the installed provider product's contract inventory with the identities
read from its selected native images. Host-generated source hashes and image
labels do not independently redeclare these facts.

One shared checkout lease covers admission, cooperative provider retirement and
Compose replacement. Down uses the same owner and refuses uncertain retirement.
Neither operation builds, pulls, rotates credentials or removes state volumes.
Use status and logs with the same deployment and context after interrupted work.

### Configuration and credentials

The complete provider policy and API references are in
`deployments/<name>/config/provider.toml`, mounted through the read-only
`/config` directory. E01/E02/G01 TOMLs in its `implementations/` directory retain their actual
scientific host and interpreter policies. The image chooses its fixed offering
roster: local default E01/E02; ProArt E01/E02/G01.

The same provider TOML contains SDK `[logging]` and `[diagnostics]` settings.
Each new Attempt captures its own reporting snapshot and keeps it through
interpretation, science and terminal handoff. Model-authored explanations remain
`external` diagnostics: the operator policy retains them, while each destination's
configured categories control display. Configured credentials are redacted by
the SDK reporting path.

The provider mounts its own canonical signer file and each selected
implementation's ordered endpoint directory read-only from
`~/.local/share/nmr/credentials/<api-hostname>/<profile>/<provider>/`.
Numeric endpoint prefixes retain their order, and key/CA references name sibling
files. No generation freezer, secret volume or per-up copy remains. The SDK
validates each file under the actual runtime UID. Native workers receive no
API credentials or interpreter keys, and their provider-side IPC mounts are
read-only.

For rotation, the API owner registers a new credential reference. Require a
clean `make down`, explicitly install that issued key atomically with its
mapped runtime owner and mode 0400/0600, then recreate with `make up`. Confirm
signed API acceptance and review pending outbox work before revoking the old
credential. Ordinary up is not hot rotation.

### Dependencies and retained work

`compose/images.yaml` declares every provider product, E01/E02/G01 CPU and
CUDA environment, and the test image. Each x-package selection references its
project, groups, issued SDK constraints and one complete `wheelhouse.lock`.
Wheelhouse owns resolution and acquisition. The shared builder installs that
complete environment before the domain Dockerfile adds product or scientific
assembly. ANTLR comes from its immutable published wheel, rather than an sdist
build inside a runtime image.

```sh
make packages/tool PROFILE=runner-e01-cpu WHEELHOUSE=/path/to/pool DOCKER_CONTEXT=science NETWORK_INTERFACE=system
make packages/prepare PROFILE=runner-e01-cpu WHEELHOUSE=/path/to/pool DOCKER_CONTEXT=science NETWORK_INTERFACE=system
make packages/lock PROFILE=runner-e01-cpu WHEELHOUSE=/path/to/pool DOCKER_CONTEXT=science NETWORK_INTERFACE=system
make packages/acquire PROFILE=runner-e01-cpu WHEELHOUSE=/path/to/pool DOCKER_CONTEXT=science NETWORK_INTERFACE=system
make packages/check PROFILE=runner-e01-cpu WHEELHOUSE=/path/to/pool DOCKER_CONTEXT=science
make build PROFILE=runner-e01-cpu WHEELHOUSE=/path/to/pool DOCKER_CONTEXT=science
make test PROFILE=test TEST_SUITE=unit DOCKER_CONTEXT=science
make test/model DEPLOYMENT=localhost DOCKER_CONTEXT=science
make images/retire DOCKER_CONTEXT=science
```

Use packages/stage followed by packages/apply with an explicit completed STAGE
for a reviewed lock change. The corresponding CUDA profile is runner-e01-cuda13;
the other model targets follow the names in the declaration. Build and test
operations select exact images from retained outputs. Test input is a captured
checkout mounted read-only; common lifecycle regressions belong to the SDK,
while this repository retains product and scientific contract tests.

`test/model` runs each selected provider's actual native dependencies with their
existing `runner/serve_check.py` and `serve-check.compose.yml` declarations.
Current build inputs select immutable provider/runner images. Each check gets a
fresh isolated socket volume and read-only model check source, without API or
interpreter credentials. The existing shared owner joins and removes the check
project and its fresh session volumes on completion or cancellation; unconfirmed
retirement leaves the common run unfinished. Checks cover initialization, typed real
inference and retirement; they do not establish predictive accuracy. Select
`DEPLOYMENT=nmr-dapp32-com` to include that deployment's additional G01 runner.

The initial complete environment locks must be resolved through these ordinary
lanes before building this source cutover. Old pip selections and separate SDK
install graphs have been removed. CPU and CUDA import/protocol/scientific checks,
public artifact adoption and actual host acceptance remain qualification gates.

Host operations keep captured inputs, results and bounded private logs in dated
`tmp/` runs. `make tmp/clean` and its daily timer own expiration of settled,
unborrowed captures; unfinished or borrowed work remains protected. Model
releases and the external wheel pool remain durable scientific inputs. Source
closure and checkpoint publication keep their scientific identity and recovery
rules while the shared host operation owns their lease, command lifetime and
terminal record.

## Terminal delivery

The provider submits the exact prepared COMPLETE/FAIL bytes to the shared outbox.
A matching durable local acknowledgment transfers publication ownership; it does
not prove API completion. The shared service owns publication, retries and
pending or held obligations. Scientific execution is never replayed to recover a
terminal report.

While intake is full or temporarily unavailable, the SDK retains the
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

Host operation records, output suggestions and cleanup use the verified archive
selected by [hub/release.json](hub/release.json). The existing
daily cleanup timer follows that pin through the cold bootstrap. Run
`make hub/setup` to install it and `make hub/verify` to verify it. Runtime SDK
locks are separate.

The provider uses the shared `/run/nmr-api-proxy/proxy.sock` socket for both API and interpreter HTTPS and has no IP network. Offering transport settings must omit `proxy_socket`; the shared deployment owns that route. There is no private interpreter proxy service.

The shared service must admit `api.openai.com:443` before activating this source. ProArt activation with this topology remains unqualified; this change does not synchronize or restart that deployment.
