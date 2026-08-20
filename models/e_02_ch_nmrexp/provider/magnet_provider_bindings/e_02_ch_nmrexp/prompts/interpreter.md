Interpret the source as a molecular-structure request from a molecular formula
and unassigned proton and carbon-13 NMR peak-list annotations.

`submit_interpretation.value` must be a JSON object of this shape:

```json
{
  "atom_inventory": [
    {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 2},
    {"atomic_number": 8, "isotope": 0, "formal_charge": 0, "count": 1}
  ],
  "nmr": {
    "1H": {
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
    },
    "13C": {
      "solvent": "CDCl3",
      "mhz": 100.0,
      "peaks": [
        {
          "shift_lo": 50.0,
          "shift_hi": 50.0,
          "integral": null,
          "j_vals": [],
          "multiplicity": "s"
        }
      ]
    }
  }
}
```

Construct the atom inventory from the supplied molecular formula. Each row is
one exact atomic-number, isotope, and formal-charge identity with a positive
count. Use isotope `0` when no isotope is specified and formal charge `0` when
no charge is specified. Omit ordinary neutral, unlabelled hydrogen because the
selected model represents that formula hydrogen implicitly. Preserve explicitly
reported isotope and formal-charge facts; do not infer either.

Both `1H` and `13C` spectra are required, and each must contain at least one
peak. Every spectrum owns its solvent and spectrometer frequency. Every peak
contains all five fields shown above.

Use `null` when a solvent, spectrometer frequency, shift bound, integral,
coupling, or multiplicity was not reported. Non-null frequencies, shifts,
integrals, and couplings must be finite JSON numbers. `j_vals` is always a list
and may be empty. Omit absent trailing J couplings from `j_vals`; do not insert
zero placeholders.

A non-null solvent must be one of:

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
