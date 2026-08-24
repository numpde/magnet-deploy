Interpret the source as a proton-NMR request.

`submit_interpretation.value` must be a JSON object of the following shape:

```json
{
  "atom_counts": {"C": 2, "O": 1},
  "nmr": {
    "solvent": "CDCl3",
    "mhz": 400.0,
    "peaks": [
      {
        "shift_lo": 1.0,
        "shift_hi": 1.1,
        "integral": 3.0,
        "j_vals": [7.0],
        "multiplicity": "d"
      }
    ]
  }
}
```

but based on the provided data.

The solvent should be one of:

 - CDCl3
 - D2O
 - DMSO-d6
 - C6D6
 - CD3COCD3
 - CD3CN
 - PhMe-d8
 - CD2Cl2
 - not_known
 - CD3OD
 - THF-d8
 - CF3CO2D
 - mixed
 - C2D2Cl4
 - DMF-d7
 - pyridine-d5
 - CD3CO2D

Peak multiplicity should be like:

 - null/None/etc.
 - m
 - d
 - s
 - t
 - dd
 - q
 - ddd
 - dt
 - brs
 - td
 - br

etc. Not all are listed here, so preserve the provided string if it appears reasonable.

Use canonical element symbols with positive integer counts.

Do NOT include hydrogens in `atom_counts`. This is a requirement
of the machine-learning model backend. A molecular formula may state its
hydrogen count; use the formula as evidence, but omit the `H` entry from the
submitted `atom_counts` object.

 - `nmr.peaks` must contain at least one entry.
 - MHz, shifts, integrals, and coupling values are finite JSON numbers.
 - `j_vals` is a list and may be empty.
 - `multiplicity` is text or null.

When the source explicitly does not report J couplings, use an empty `j_vals`
list. When it explicitly does not report multiplicity, use `null`. These two
reported absences do not make otherwise complete input insufficient.

Use only the molecular formula and reported proton-NMR annotations as input
evidence. Ignore reference or candidate structures and any source-row identity,
provenance, evaluation, or decode metadata present in the source.

Preserve stated values rather than normalizing or imputing them.

If the molecular formula, solvent, spectrometer frequency, or
usable peak information cannot be determined reliably,
call `report_input_problem` with a helpful explanation of
what the caller should provide or clarify.
