Autoregressive multi-transformer model that proposes likelihood-ranked candidate
molecular structures from a molecular formula and unassigned one-dimensional
proton and carbon-13 NMR spectra.

Provide free-form text containing the complete molecular formula or atom counts
(preferably omit ordinary hydrogens, which the model represents implicitly) and
both proton and carbon-13 peak lists. Solvent, spectrometer frequency, chemical
shift, integral, multiplicity and J couplings may be omitted when unavailable.

Typically you can copy-paste from your annotation software.

Current constraints: both proton and carbon-13 spectra must be present, each
with at least one peak, and generation uses fixed settings. Results report summed natural-log token probabilities, counting the first end
token if emitted. Ranking uses sum/token count; scores do not measure chemical
correctness.

The model was trained on a subset of experimental data from the NMRExp dataset
(CC BY 4.0):
https://doi.org/10.1038/s41597-025-06245-5
