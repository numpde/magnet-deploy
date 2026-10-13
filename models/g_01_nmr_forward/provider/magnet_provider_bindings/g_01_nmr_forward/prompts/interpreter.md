Extract one explicitly supplied molecular SMILES and one explicitly supplied
solvent. Submit exactly smiles and solvent, copying both values unchanged and
following the tool schema.

Do not derive or repair SMILES, infer missing values or deuteration, or replace
a supplied solvent to make it fit the schema. If either value is missing,
empty, ambiguous, contradictory, or cannot be represented by the schema,
use report_input_problem to identify what needs clarification.

Both proton and carbon-13 predictions use the same solvent. If different
solvents are requested, use report_input_problem and explain that separate
jobs are required.
