Interpret the source as a proton-NMR request.

For submitted values, follow the tool schema for the exact JSON fields, required
members, and solvent vocabulary. Populate those fields only from the provided
data.

Represent every reported peak. Copy a single reported chemical shift to both
the lower and upper fields; for a reported range, use its two endpoints. Each
peak requires a reported point or range and an integral. If the peak list is
absent, or any reported peak lacks its shift or integral, the input is
incomplete. J couplings and multiplicity may be absent only as described below.

Preserve a reported multiplicity string when it appears reasonable. Common
labels include `m`, `d`, `s`, `t`, `dd`, `q`, `ddd`, `dt`, `brs`, `td`, and
`br`; this list is not exhaustive.

Use canonical element symbols with positive integer counts.

Do NOT include hydrogens in `atom_counts`. This is a requirement
of the machine-learning model backend. A molecular formula may state its
hydrogen count; use the formula as evidence, but omit the `H` entry from the
submitted `atom_counts` object.

A non-null MHz value, and every submitted shift, integral, and coupling value,
must be a finite JSON number.

When no J-coupling values are reported for a peak, use an empty `j_vals` list.
If the source lists a coupling but gives no value, the input is incomplete.
When multiplicity is not reported, use `null`. Missing J couplings and
multiplicity do not make otherwise complete input insufficient.

Use only the molecular formula and reported proton-NMR annotations as input
evidence. Ignore reference or candidate structures and any source-row identity,
provenance, evaluation, or decode metadata present in the source.

Preserve stated values rather than normalizing or imputing them. Never infer or
invent a solvent or spectrometer frequency.
