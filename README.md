# magnet-deploy

Deployment repository for verified Magnet model providers.

The current implementation is intentionally narrow: it provides the
containerized repository-posture lane needed before provider contracts and
runtime code are added. The active implementation contract is
`notes/001_gpu_provider_pull_worker_design_20260710.txt`.

## Supported command

```text
make check
```

The command builds a copied-context CPU image and runs its checks without
network access, elevated capabilities, a writable root filesystem, credentials,
OpenAI, or a GPU. Host Python is not a supported verification lane.

Production provider, OpenAI, GPU, and polling entrypoints do not exist yet.
