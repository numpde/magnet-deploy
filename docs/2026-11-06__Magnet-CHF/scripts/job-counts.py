"""Count vanillin recovery in the three provider reports supplied as a JSON array.

Run through make job/counts, which saves this deterministic JSON report under
the selected capture's counts/summary.json. make check/job-counts verifies it
without writing. ChefNMR2 weights candidates by votes; other reports list draws.
"""

from collections import Counter
import json
import sys

from rdkit import Chem, RDLogger
from rdkit.Chem.rdMolDescriptors import CalcMolFormula

RDLogger.DisableLog('rdApp.error')
documents = json.load(sys.stdin)
assert len(documents) == 3
reference = Chem.MolToSmiles(Chem.MolFromSmiles('COc1cc(C=O)ccc1O'))
reports = []
for document in documents:
    if 'elucidation' in document:
        name = 'ChefNMR2'
        entries = [(c['smiles'], c['votes']) for c in document['elucidation']['candidates']]
        assert sum(weight for _, weight in entries) == document['elucidation']['n_samples']
    elif document['schema_id'] == 'magnet.e02.generation_observation.v3':
        name = 'Magnet-CHF'
        entries = [(c['smiles'], 1) for c in document['candidates']]
    else:
        assert document['schema_id'] == 'nmrpeak.structure_candidates.result.v1'
        name = 'NMRPeak'
        entries = [(c['generated_smiles'], 1) for c in document['candidates']]
    invalid = wrong_formula = exact = 0
    retained = Counter()
    for smiles, weight in entries:
        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            invalid += weight
            continue
        canonical = Chem.MolToSmiles(mol)
        if canonical == reference:
            exact += weight
        if CalcMolFormula(mol) != 'C8H8O3':
            wrong_formula += weight
            continue
        retained[canonical] += weight
    total = sum(weight for _, weight in entries)
    assert total == invalid + wrong_formula + retained.total()
    reports.append({
        'provider': name, 'before': total, 'invalid': invalid,
        'wrong_formula': wrong_formula, 'retained': retained.total(),
        'distinct': len(retained), 'exact': exact,
        'first_returned': entries[0][0],
        'structures': retained.most_common(),
    })

print(json.dumps(reports, indent=2))
