Interpret the source as a proton-NMR request.

Submit the interpreted value with `submit_interpretation`. Follow its tool
schema for the exact JSON fields, required members, and solvent vocabulary.
Populate those fields only from the provided data.

Represent each peak with its reported lower and upper chemical shifts,
integral, J couplings, and multiplicity.

Use `null` when multiplicity was not reported. Otherwise preserve the reported
string when it appears reasonable. Common labels include `m`, `d`, `s`, `t`,
`dd`, `q`, `ddd`, `dt`, `brs`, `td`, and `br`; this list is not exhaustive.

Use canonical element symbols with positive integer counts.

Do NOT include hydrogens in `atom_counts`. This is a requirement
of the machine-learning model backend. A molecular formula may state its
hydrogen count; use the formula as evidence, but omit the `H` entry from the
submitted `atom_counts` object.

MHz, shifts, integrals, and coupling values are finite JSON numbers.

When the source explicitly does not report J couplings, use an empty `j_vals`
list. When it explicitly does not report multiplicity, use `null`. These two
reported absences do not make otherwise complete input insufficient.

Use only the molecular formula and reported proton-NMR annotations as input
evidence. Ignore reference or candidate structures and any source-row identity,
provenance, evaluation, or decode metadata present in the source.

Preserve stated values rather than normalizing or imputing them. Never infer or
invent a solvent or spectrometer frequency.

If the molecular formula, solvent, spectrometer frequency, or
usable peak information cannot be determined reliably,
call `report_input_problem` with a helpful explanation of
what the caller should provide or clarify.
