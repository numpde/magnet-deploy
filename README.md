# Model provider deployment

Deployment and runtime for NMR model providers.

The repository composes the shared provider SDK with Magnet's E01 and E02
molecular generators and G01 spectrum predictor. The SDK owns Job discovery,
Attempt lifecycle, interpretation, scientific process dispatch and delivery.
Magnet owns model inputs, inference and public result meaning. CPU and CUDA
targets are declared; this migration qualifies CPU execution only. See
[note 041](notes/041_deferred_20261026.txt) for changed behavior and deferred
responsibilities before upgrading a deployment.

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

The offline startup check does not initialize science or claim a Job.
Before that check, up admits every selected image against the existing build
owner's committed input ID for the selected product/runner and platform, plus
its native runner reference, contract and target labels.
Missing or stale input labels refuse before drain; documentation-only commits
do not invalidate an unchanged source closure. This checks declared image
compatibility; it is not independent image attestation or model initialization.
It holds the existing image-owner
directory lease, requests SIGTERM on the exact provider ID without imposing a
kill deadline, and requires clean SDK retirement before worker replacement.
Down uses the same lease and refuses uncertain retirement. Neither operation
builds, pulls, rotates keys, removes state volumes, or guesses at rollback.
After interrupted or failed replacement, inspect status/logs using the same
deployment and context before another mutation.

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

Existing acquisition and dependency-lock owners remain. For example,
`make packages/wheelhouse WHEELHOUSE=<pool> NETWORK_INTERFACE=system RUNNER=all TARGET=cpu-x86_64`
acquires missing exact locked artifacts. The shared proxy routes through the
selected interface; `system` uses the host's route and configured resolver,
including a local DNS stub. Named interfaces retain link-specific DNS. Runtime
services receive none of this acquisition authority.

`make build PROFILE=<profile> WHEELHOUSE=<pool> DOCKER_CONTEXT=science` builds
offline from a clean committed checkout. Profiles are `provider-default`,
`provider-proart`, `runner-e01-cpu`, `runner-e02-cpu` and `runner-g01-cpu`.
The builder reuses the committed-source materializer and restricted wheel
stager. Pip in the selected Dockerfile admits platform, dependency and hash
requirements, including the existing locked Antlr source exception. Only a
successful image with matching source labels receives the Compose local tag.
The shared checkout lease excludes lifecycle changes during tag publication.
Builds retain their captured inputs, private build log and inspected immutable
image ID in `tmp/<UTC-date-and-time>_build/`. The profile prompt offers recent
successful build outputs first, within the same supported profile list.
`make tmp/clean` removes unprotected captured payloads after seven days and whole
completed runs after thirty days. Latest outputs, unfinished runs and their
dependencies remain protected. `make tmp/timer/install` installs the same cleanup
as a daily user timer; it does not remove Docker images, volumes or wheel caches.
Test-base builds, wheel acquisition, lock transactions, upstream projections and
authored source/checkpoint release preparation use the same dated layout.
Installed model releases and the external wheel pool retain their existing
destinations; tmp cleanup only owns the retained operation records and captures.
On 2026-12-02, the localhost CPU images were built and started on fw's rootless
`science` engine, and the API accepted the provider's signed Hello. The provider's
credential mounts are read-only; native workers receive no credentials or GPU
grants. The installed unit, contract and SDK integration tests pass. Repository
checks cover the retained-output publication and retirement boundaries; no new live
scientific Jobs have been submitted.
Both static deployments select the corresponding local build tags; missing tags
refuse before incumbent retirement.
Existing ProArt workers retain their original image IDs until a separately
authorized and qualified replacement.

The old frozen bundles, images, model artifacts and private source files remain
intact. Their retention does not imply that this source port has activated them.
Automatic image preparation, whole-generation execution attestations, generation rollback,
volume repair and disposable runner-proof coordination are explicitly deferred
in [note 041](notes/041_deferred_20261026.txt), rather than rebuilt locally.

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
selected by [make/bootstrap/release.json](make/bootstrap/release.json). The existing
daily cleanup timer invokes that archived owner; runtime SDK locks are separate.

The provider uses the shared `/run/nmr-api-proxy/proxy.sock` socket for both API and interpreter HTTPS and has no IP network. Offering transport settings must omit `proxy_socket`; the shared deployment owns that route. There is no private interpreter proxy service.

The shared service must admit `api.openai.com:443` before activating this source. ProArt activation with this topology remains unqualified; this change does not synchronize or restart that deployment.
