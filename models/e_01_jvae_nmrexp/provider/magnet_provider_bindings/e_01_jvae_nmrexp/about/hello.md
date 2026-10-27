**Structure candidates from ¹H NMR**

Proposes ranked molecular structures as SMILES from a molecular formula and an
unassigned 1D ¹H peak list.

**Provide:** free-form text with the formula or atom counts and at least one
¹H peak. Include shifts or ranges (ppm), integrals, solvent and frequency
(MHz); these are required. Add multiplicities and J couplings (Hz) when known.
The formula's hydrogen count is omitted from model input.

**Results:** candidates ranked by mean token log-probability. Reported scores
sum natural-log token probabilities, including the first end-token if emitted;
they are not probabilities of chemical correctness. Generation settings are
fixed.

**Detail:** add `verbosity: low` for structures and scores; `medium` (default)
adds parsed input; `max` also includes tokens.

Trained on a subset of [NMRExp](https://doi.org/10.1038/s41597-025-06245-5)
experimental data (CC BY 4.0).
