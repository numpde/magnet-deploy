"""Offline reported-molecule controls; no predictor, credential or network."""
import copy
import unittest
from rdkit import Chem
from run_g01_public_api import load_cases, verify_structure

SOURCE = '[O-]C(=O)[C@@H]([NH3+])[13CH3]'


class ReportedStructureTests(unittest.TestCase):
    def setUp(self):
        self.case = load_cases()[2]
        self.assertEqual(self.case['expected_interpretation']['smiles'], SOURCE)
        self.molecule = Chem.AddHs(Chem.MolFromSmiles(SOURCE))

    def record(self, molecule):
        molecule = Chem.Mol(molecule)
        for index, atom in enumerate(molecule.GetAtoms(), 1):
            atom.SetAtomMapNum(index)
        return {
            'projected_atom_mapped_cxsmiles': Chem.MolToCXSmiles(molecule),
            'h_atom_indices': [a.GetIdx() for a in molecule.GetAtoms() if a.GetAtomicNum() == 1 and a.GetIsotope() in (0, 1)],
            'c_atom_indices': [a.GetIdx() for a in molecule.GetAtoms() if a.GetAtomicNum() == 6],
        }

    def test_accepts_actual_map_correspondence_and_equivalent_serialization(self):
        molecule = Chem.RenumberAtoms(self.molecule, list(reversed(range(self.molecule.GetNumAtoms()))))
        record = self.record(molecule)
        verify_structure(self.case, record)
        self.assertTrue(record['reported_structure_verified'])

    def test_rejects_isotope_charge_stereo_and_missing_explicit_hydrogen(self):
        for change in ('isotope', 'charge', 'stereo', 'hydrogen'):
            with self.subTest(change=change):
                molecule = Chem.RWMol(self.molecule)
                if change == 'isotope':
                    next(a for a in molecule.GetAtoms() if a.GetIsotope() == 13).SetIsotope(0)
                elif change == 'charge':
                    next(a for a in molecule.GetAtoms() if a.GetFormalCharge() == -1).SetFormalCharge(0)
                elif change == 'stereo':
                    next(a for a in molecule.GetAtoms() if a.GetChiralTag() != Chem.ChiralType.CHI_UNSPECIFIED).InvertChirality()
                else:
                    molecule.RemoveAtom(next(a.GetIdx() for a in molecule.GetAtoms() if a.GetAtomicNum() == 1))
                with self.assertRaises(AssertionError):
                    verify_structure(self.case, self.record(molecule))

    def test_rejects_duplicate_maps_and_incorrect_prediction_indices(self):
        record = self.record(self.molecule)
        wrong = copy.deepcopy(record)
        wrong['h_atom_indices'] = wrong['h_atom_indices'][:-1]
        with self.assertRaises(AssertionError):
            verify_structure(self.case, wrong)
        molecule = Chem.Mol(self.molecule)
        for atom in molecule.GetAtoms():
            atom.SetAtomMapNum(1)
        record['projected_atom_mapped_cxsmiles'] = Chem.MolToCXSmiles(molecule)
        with self.assertRaises(AssertionError):
            verify_structure(self.case, record)
