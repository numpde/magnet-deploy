# Magnet

**[Paper](https://numpde.github.io/magnet-deploy/paper1/main.pdf) · [Supporting information](https://numpde.github.io/magnet-deploy/paper1/si/)**

The Magnet suite offers molecular structure inference and chemical-shift
prediction through the [Molecular debugger](https://nmr.dapp32.com/).
Researchers and software agents can submit jobs and inspect results through
the web interface or the [API](https://nmr.dapp32.com/.well-known/api-catalog).

| Model | Input | Output |
| --- | --- | --- |
| [Magnet-HF](models/e_01_jvae_nmrexp/provider/magnet_provider_bindings/e_01_jvae_nmrexp/about/hello.md) | Molecular formula, unassigned ¹H NMR peak list with integrals, solvent and spectrometer frequency | Candidate structures as SMILES |
| [Magnet-CHF](models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/about/hello.md) | Molecular formula or atom inventory, plus unassigned ¹H and ¹³C NMR peak lists | Candidate structures as SMILES |
| [Magnet-Forward](models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/about/hello.md) | Molecular structure (SMILES) and solvent | Atom-specific ¹H and ¹³C chemical shifts, ¹H multiplicities and candidate coupling constants |

[Molecular debugger and computational NMR](https://numpde.github.io/magnet-deploy/)

## Provider deployment

The [local deployment](deployments/localhost/) includes Magnet-HF and Magnet-CHF.
The [ProArt deployment](deployments/nmr-dapp32-com/) also includes Magnet-Forward.
Run `make help` for build, test and deployment commands.
