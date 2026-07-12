# magnet-deploy

Deployment repository for verified Magnet model providers.

The current implementation provides the hardened CPU verification lane and the
strict canonical JSON serializer used by later provider contracts. The active
implementation contract is
`notes/001_gpu_provider_pull_worker_design_20260710.txt`.

## Supported command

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
checkout.

Production provider, OpenAI, GPU, and polling entrypoints do not exist yet.
