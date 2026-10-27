**Structure candidates from ¹H and ¹³C NMR**

Proposes ranked molecular structures as SMILES from a molecular formula and
unassigned 1D ¹H and ¹³C peak lists.

**Provide:** free-form text with the formula or atom counts and both peak
lists, each with at least one peak. Include shifts or ranges (ppm), integrals,
multiplicities, J couplings (Hz), solvent and frequency (MHz) for each
spectrum when known; missing values are allowed. The formula's ordinary
hydrogen count is omitted from model input. Preserve isotope and charge
information.

**Results:** candidates ranked by mean token log-probability. Reported scores
sum natural-log token probabilities, including the first end-token if emitted;
they are not probabilities of chemical correctness. Generation settings are
fixed.

**Detail:** add `verbosity: low` for structures and scores; `medium` (default)
adds parsed input; `max` also includes tokens.

Trained on a subset of [NMRExp](https://doi.org/10.1038/s41597-025-06245-5)
(CC BY 4.0).
