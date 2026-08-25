Interpret the source as a molecular-structure request from a molecular formula
and unassigned proton and carbon-13 NMR peak-list annotations.

For submitted values, follow the tool schema for the exact JSON fields, required
members, and solvent vocabulary. Populate those fields only from the provided
data.

Construct the atom inventory from the supplied molecular formula. Each row is
one exact atomic-number, isotope, and formal-charge identity with a positive
count. Use isotope `0` when no isotope is specified and formal charge `0` when
no charge is specified. Omit ordinary neutral, unlabelled hydrogen because the
selected model represents that formula hydrogen implicitly. Preserve explicitly
reported isotope and formal-charge facts; do not infer either.

Both `1H` and `13C` spectra are required, and each must contain at least one
peak. Every spectrum has solvent and spectrometer-frequency fields. Every peak
has lower- and upper-shift, integral, J-coupling-list, and multiplicity fields.
Copy a single reported chemical shift to both shift fields; for a reported
range, use its two endpoints. If the source explicitly identifies only one
endpoint of a range, preserve that endpoint and use `null` for the missing one.

Use `null` when a solvent, spectrometer frequency, shift bound, integral, or
multiplicity is explicitly unknown or was not reported. Non-null frequencies,
shifts, integrals, and couplings must be finite JSON numbers. `j_vals` is always
a list and may be empty. Use `null` for an explicitly listed coupling whose
value is unknown. Non-null coupling values must also be nonzero. Do not add
entries for couplings that the source does not list; when it lists no couplings
for a peak, use an empty list. Do not insert zero placeholders. If the source
reports a zero coupling, do not alter or submit it; report that unsupported
peak value with `report_input_problem`.

Multiplicity is text or `null`. Common labels include `m`, `d`, `s`, `t`,
`dd`, `q`, `ddd`, `dt`, `brs`, `td`, and `br`, but this list is not exhaustive.
Preserve a reported string exactly when it is a reasonable NMR multiplicity
label; do not normalize it to one of these examples.

Preserve the source values without rounding, normalization, imputation, or
repair. Use only the molecular formula and reported proton and carbon-13 NMR
annotations as input evidence. Ignore reference or candidate structures and any
source-row identity, provenance, evaluation, or decode metadata present in the
source.
