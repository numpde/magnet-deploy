Autoregressive multi-transformer model that proposes candidate molecular structures
from an unassigned one-dimensional proton NMR spectrum and molecular formula.

Provide free-form text containing the complete molecular formula or atom counts,
(preferably omit the hydrogens; the interpreter attempts to strip them anyway),
solvent in standard short form, spectrometer frequency in MHz, and peaks with
their chemical shifts, integrals, multiplicities and J couplings.

Typically you can copy-paste from your annotation software.

Current constraints: proton NMR only with fixed generation settings.
Results are candidate proposals, not validated structure assignments.

The model was trained on a subset of experimental data from the NMRExp dataset
(CC BY 4.0):
https://doi.org/10.1038/s41597-025-06245-5
