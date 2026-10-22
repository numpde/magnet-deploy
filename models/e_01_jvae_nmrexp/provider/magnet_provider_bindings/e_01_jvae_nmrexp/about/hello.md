Proposes candidate molecular structures from an unassigned one-dimensional
proton NMR spectrum and molecular formula.

Provide free-form text containing the complete molecular formula or atom counts,
(preferably omit ordinary hydrogens, represented implicitly),
solvent in standard short form, spectrometer frequency in MHz, and peaks with
their chemical shifts, integrals, multiplicities and J couplings.

Current constraints: proton NMR only with fixed generation settings.
Results report summed natural-log token probabilities, counting the first end
token if emitted. Ranking uses sum/token count; scores do not measure chemical
correctness.

Request verbosity: low | medium | max. Low includes structures and scores;
medium (default) adds parsed NMR input;
max includes all fields, including tokens. This only filters result fields.

Trained on a subset of experimental data from NMRExp
(CC BY 4.0):
https://doi.org/10.1038/s41597-025-06245-5
