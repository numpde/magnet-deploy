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

Use canonical element symbols with positive integer counts.

Do NOT include hydrogens in `atom_counts`; this is a requirement
of the machine-learning model backend.

 - `nmr.peaks` must contain at least one entry.
 - MHz, shifts, integrals, and coupling values are finite JSON numbers.
 - `j_vals` is a list and may be empty.
 - `multiplicity` is text or null.

Do not include the `smiles` or other information.
The analysis accepts NMR evidence and a molecular formula (w/o H).

Preserve stated values rather than normalizing or imputing them.

If the molecular formula, solvent, spectrometer frequency, or
usable peak information cannot be determined reliably,
call `report_input_problem` with a helpful explanation of
what the caller should provide or clarify.
