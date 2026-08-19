import rdkit.Chem
from rdkit.Chem import rdchem

import magnet.mol.mol_and_smiles
from magnet.twig2 import get_logger

log = get_logger("magnet")


def mol_to_graph(mol, dangerously_skip_normalization: bool = False):
    if not dangerously_skip_normalization:
        mol = magnet.mol.mol_and_smiles.normalize_mol(mol)

    atoms = [
        {
            'atomic_num': atom.GetAtomicNum(),
            'formal_charge': atom.GetFormalCharge(),
            'chiral_tag': int(atom.GetChiralTag()),
            'had_chiral_tag': atom.GetChiralTag() != rdkit.Chem.rdchem.ChiralType.CHI_UNSPECIFIED,
            'is_aromatic': atom.GetIsAromatic(),
            'isotope': atom.GetIsotope(),
            'atom_no_implicit': atom.GetNoImplicit(),
            'atom_ex_h': atom.GetNumExplicitHs(),
            'atom_im_h': atom.GetNumImplicitHs(),
            'degree': atom.GetTotalDegree(),  # total number of directly bonded neighbors
            'num_radical_electrons': atom.GetNumRadicalElectrons(),
            'hybridization': int(atom.GetHybridization()),
            'is_in_ring': atom.IsInRing(),
            'atom_map_num': atom.GetAtomMapNum(),
            'neighbor_map_nums': [n.GetIdx() for n in atom.GetNeighbors()],
        }
        for atom in mol.GetAtoms()
    ]

    bonds = [
        (
            bond.GetBeginAtomIdx(),
            bond.GetEndAtomIdx(),
            {
                'bond_type': int(bond.GetBondType()),
                'is_conjugated': bond.GetIsConjugated(),
                'is_aromatic': bond.GetIsAromatic(),
                'stereo': int(bond.GetStereo()),
                'had_stereo': bond.GetStereo() != rdkit.Chem.rdchem.BondStereo.STEREONONE,
                'stereo_atoms': list(bond.GetStereoAtoms()),
                'bond_dir': int(bond.GetBondDir()),
                'is_in_ring': bond.IsInRing(),
            },
        )
        for bond in mol.GetBonds()
    ]

    return {
        'atoms': atoms,
        'bonds': bonds,
    }


def graph_to_mol(graph_data):
    mol = rdchem.RWMol()

    # 1) Add atoms (unchanged)
    for ad in graph_data['atoms']:
        a = rdchem.Atom(ad['atomic_num'])
        a.SetFormalCharge(ad['formal_charge'])
        a.SetChiralTag(rdchem.ChiralType(ad['chiral_tag']))
        a.SetIsAromatic(ad['is_aromatic'])
        a.SetIsotope(ad['isotope'])
        a.SetNoImplicit(ad['atom_no_implicit'])
        a.SetNumExplicitHs(ad['atom_ex_h'])
        a.SetNumRadicalElectrons(ad['num_radical_electrons'])
        a.SetHybridization(rdchem.HybridizationType(ad['hybridization']))
        a.SetAtomMapNum(ad['atom_map_num'])
        mol.AddAtom(a)

    # Add bonds
    for (i, j, bd) in graph_data['bonds']:
        mol.AddBond(i, j, rdchem.BondType(bd['bond_type']))

    # Add bond‑props
    for (i, j, bd) in graph_data['bonds']:
        b = mol.GetBondBetweenAtoms(i, j)
        b.SetIsConjugated(bd['is_conjugated'])
        b.SetIsAromatic(bd['is_aromatic'])
        b.SetStereo(rdchem.BondStereo(bd['stereo']))
        b.SetBondDir(rdchem.BondDir(bd['bond_dir']))

        if bd.get('had_stereo', False):
            stereo_atoms = bd.get('stereo_atoms', [])
            if len(stereo_atoms) == 2:
                # collect the direct neighbors of begin/end atoms
                nbrs_i = { nbr.GetIdx() for nbr in mol.GetAtomWithIdx(i).GetNeighbors() }
                nbrs_j = { nbr.GetIdx() for nbr in mol.GetAtomWithIdx(j).GetNeighbors() }

                a0, a1 = stereo_atoms
                # check which way around matches connectivity
                if (a0 in nbrs_i) and (a1 in nbrs_j):
                    b.SetStereoAtoms(a0, a1)
                elif (a1 in nbrs_i) and (a0 in nbrs_j):
                    b.SetStereoAtoms(a1, a0)
                else:
                    log.warning(f"Stereo atoms {a0}, {a1} do not match neighbors {nbrs_i}, {nbrs_j}")

    # 4) Finalize: recompute rings, degrees, etc.
    mol.UpdatePropertyCache(strict=False)
    final = mol.GetMol()
    rdkit.Chem.SanitizeMol(final)
    return final
