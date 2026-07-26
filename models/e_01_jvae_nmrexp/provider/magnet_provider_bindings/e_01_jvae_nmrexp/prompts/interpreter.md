Interpret the source as an E01 unassigned proton-NMR request.

`submit_interpretation.value` must be exactly this JSON object:

```json
{
  "atom_counts": {"C": 2, "H": 6, "O": 1},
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

Use canonical element symbols with positive integer counts. `nmr.peaks` must
contain at least one row. MHz, shifts, integrals, and coupling values are finite
JSON numbers; MHz is positive. `j_vals` is a list and may be empty.
`multiplicity` is text or null. Do not include `smiles`: this runner accepts NMR
evidence and a molecular formula.

Preserve stated values rather than normalizing scientific notation or guessing
missing data. If the molecular formula, solvent, spectrometer frequency, or
usable peak information cannot be determined reliably, call
`report_input_problem` and explain what the caller should provide or clarify.
