# magnet-deploy

Deployment repository for verified Magnet model providers.

The current implementation provides strict provider identity and run-one
lifecycle mechanics, a byte-checked projection of the pinned Server A provider
contracts, and explicit CPU/CUDA E01 checkpoint-inference checks. The normative
architecture is `notes/001_gpu_provider_pull_worker_design_20260710.txt`;
implemented run-one, E01 closure, and runner-target facts live in notes 002,
003, and 004 respectively.

## Operator map

Run `make help` for the current hot path, runner inventory, maintenance lanes,
their network behavior, and the checkout artifacts they may replace.

The supported verification command is:

```text
make check
```

The command installs the package into a copied-context CPU image and executes
its checks without network access, elevated capabilities, a writable root
filesystem, credentials, OpenAI, or a GPU. Building from an empty cache may
fetch the digest/hash-pinned base image and build tooling. Host Python is not a
supported verification lane.

Dependency resolution is an explicit networked maintenance action:

```text
make lock/write
make lock/check
```

Both commands use the same digest-pinned uv/Python container and fixed target
platform. `lock/check` renders into temporary storage and never updates the
checkout. Both serialize one checkout, resolve from an immutable intent
snapshot, reject drift in live lock/build inputs, use checkout-qualified
Compose state and bounded phases, and require successful teardown before
comparison or atomic publication.

Each model runner owns a separate target lock. Maintain it through the generic
selector boundary documented in
`notes/004_runner_declaration_and_target_locks_20260714.txt`:

```text
make runner/list
make runner/lock/write RUNNER=<runner> TARGET=<target>
make runner/lock/check RUNNER=<runner> TARGET=<target>
make runner/lock/upgrade RUNNER=<runner> TARGET=<target>
```

`runner/list` derives copyable selector pairs from the current filesystem
declaration tree. It does not choose a target or inspect host CPU/GPU
capabilities.

E01 owns explicit CPU and CUDA checkpoint-compatibility lanes:

```text
make runner/e_01_jvae_nmrexp/cpu-x86_64/checkpoint-inference/check
make runner/e_01_jvae_nmrexp/cuda13-x86_64/checkpoint-inference/check GPU_DEVICE=GPU-<uuid>
```

Cold builds may fetch only locked inputs; inference execution is networkless.
The CUDA lane requires one canonical NVIDIA GPU UUID on the Make command line
and exposes only that device. These commands prove mechanical import,
checkpoint-load, and inference compatibility for the reviewed six-file
development bundle. They do not establish scientific acceptance or an
aggregate production release.

Verify the upstream contract projection against the pinned Git object in an
explicit sibling checkout (the checkout itself may be newer or dirty):

```text
make upstream-contracts/check NMR_API_V1_DIR=/absolute/path/to/nmr-api-v1
```

Production provider, OpenAI, and polling entrypoints do not exist yet.
