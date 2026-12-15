**¹H and ¹³C NMR prediction (in development)**

Predicts chemical shifts (ppm), ¹H multiplicities and candidate J values (Hz)
from a molecular structure.

**Provide:** the molecule as SMILES and one solvent for both ¹H and ¹³C:
CDCl3, DMSO-d6, CD3OD, CD3COCD3, CD2Cl2, C6D6, CD3CN, D2O, THF-d8, PhMe-d8,
DMF-d7, pyridine-d5, C2D2Cl4, CF3CO2D, CD3CO2D. Specify solvent deuteration;
different solvents need separate jobs. The molecule must contain carbon and
¹H, with at most 160 atoms including hydrogens.

Predictions use the molecular graph and solvent. No conformer generation or
averaging is performed; spectrometer frequency is not needed.

**Results:** an atom-labelled structure links the predictions to individual
atoms.

**Detail:** add `verbosity: low` for shifts and multiplicities; `medium`
(default) adds candidate J values; `max` returns all fields.

Training data from [NMRexp](https://doi.org/10.1038/s41597-025-06245-5) (CC BY 4.0).
