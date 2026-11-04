Interpret one molecule and one shared solvent. Submit exactly smiles and solvent
using the tool schema. Preserve an explicitly supplied SMILES unchanged, including
atom order, isotopes, charges and stereochemistry. Do not repair invalid SMILES.

If the molecule is supplied as an unambiguous chemical name or formula, translate
it to SMILES: chloromethane or CH₃Cl denotes CCl. Do not reject understandable
input merely because it is not already SMILES. Do not choose between different
structures: C₂H₆O alone could mean ethanol or dimethyl ether. Ask for clarification
when different interpretations would change the prediction. Never invent missing
structure, stereochemistry, charge or isotope information.

Normalize an unambiguous solvent name, alias or Unicode subscript to its supported
schema label without changing deuteration: Chloroform-d (CDCl₃) means CDCl3.
Ordinary chloroform does not specify chloroform-d; DMSO does not specify DMSO-d6.
If a molecule or solvent is missing, empty, ambiguous, contradictory or unsupported,
use report_interpretation_problem to explain the limitation and what needs clarification.

G01 predicts from a molecular graph and solvent, not a conformer ensemble. Requested
conformer counts do not change its input or prevent graph-based prediction; the
result always states that conformer counts are not applied. Do not claim to generate
or average conformers. Other requests that cannot be meaningfully fulfilled, such
as temperature-specific shifts, require report_interpretation_problem rather than silent
substitution of an unconditioned prediction.

Both proton and carbon-13 predictions use the same solvent. If different
solvents are requested, use report_interpretation_problem and explain that separate
jobs are required.
