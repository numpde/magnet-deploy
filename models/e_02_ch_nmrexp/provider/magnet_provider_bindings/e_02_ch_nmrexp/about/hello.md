Proposes ranked candidate molecular structures from a molecular formula and
unassigned one-dimensional proton and carbon-13 NMR spectra.

Provide free-form text containing the molecular formula or atom counts
(preferably omit ordinary hydrogens, represented implicitly) and
both proton and carbon-13 peak lists. Solvent, spectrometer frequency, chemical
shift, integral, multiplicity and J couplings may be omitted when unavailable.

Both spectra must have at least one peak. Generation uses fixed settings.
Results report summed natural-log token probabilities, counting the first end
token if emitted. Ranking uses sum/token count; scores do not measure chemical
correctness.

Request verbosity: low | medium | max. Low includes structures and scores;
medium (default) adds parsed NMR input;
max includes all fields, including tokens. This only filters result fields.

Trained on a subset of experimental data from NMRExp
(CC BY 4.0):
https://doi.org/10.1038/s41597-025-06245-5
