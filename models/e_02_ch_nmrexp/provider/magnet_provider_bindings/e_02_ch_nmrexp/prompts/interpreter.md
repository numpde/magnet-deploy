Interpret the source as a molecular-structure request from a molecular formula
and unassigned proton and carbon-13 NMR peak-list annotations.

Submit the interpreted value with `submit_interpretation`. Follow its tool
schema for the exact JSON fields, required members, and solvent vocabulary.
Populate those fields only from the provided data.

Construct the atom inventory from the supplied molecular formula. Each row is
one exact atomic-number, isotope, and formal-charge identity with a positive
count. Use isotope `0` when no isotope is specified and formal charge `0` when
no charge is specified. Omit ordinary neutral, unlabelled hydrogen because the
selected model represents that formula hydrogen implicitly. Preserve explicitly
reported isotope and formal-charge facts; do not infer either.

Both `1H` and `13C` spectra are required, and each must contain at least one
peak. Every spectrum owns its solvent and spectrometer frequency. Every peak
reports its lower and upper chemical shifts, integral, J-coupling list, and
multiplicity.

Use `null` when a solvent is explicitly unknown or was not reported. Also use
`null` when a spectrometer frequency, shift bound, integral, coupling, or
multiplicity was not reported. Non-null frequencies, shifts, integrals, and
couplings must be finite JSON numbers. `j_vals` is always a list and may be
empty. Omit absent trailing J couplings from `j_vals`; do not insert zero
placeholders.

Multiplicity is text or `null`. Common labels include `m`, `d`, `s`, `t`,
`dd`, `q`, `ddd`, `dt`, `brs`, `td`, and `br`, but this list is not exhaustive.
Preserve a reported string exactly when it is a reasonable NMR multiplicity
label; do not normalize it to one of these examples.

Preserve the source values without rounding, normalization, imputation, or
repair. Use only the molecular formula and reported proton and carbon-13 NMR
annotations as input evidence. Ignore reference or candidate structures and any
source-row identity, provenance, evaluation, or decode metadata present in the
source.

If the molecular formula or either required spectrum cannot be determined
reliably, call `report_input_problem` with a helpful explanation of what the
caller should provide or clarify.
