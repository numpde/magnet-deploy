from functools import lru_cache
from itertools import pairwise

import pandas as pd
import torch
import torch.nn.functional as F
from inclusive import range
from torch_geometric.data import Data

from magnet.twig import log

# Canonical vocabularies
CHARGES = tuple(range[-7, 7])
CHIRAL_TAGS = tuple([0, 1, 2])  # None, R, S
EXPL_HS = tuple(range[0, 4])
IMPL_HS = tuple(range[0, 3])
DEGREES = tuple(range[0, 11])
RADICAL_ELECTRONS = tuple(range[0, 4])
HYBRIDIZATIONS = tuple(range[0, 7])  # RDKit HybridizationType enums

BOND_TYPES = tuple([0, 1, 2, 3, 4, 12])  # UNSPECIFIED … AROMATIC
BOND_STEREO = tuple(range[0, 5])  # NONE, E, Z, …
BOND_DIR = tuple(range[0, 7])  # NONE, UP, DOWN, …


def make_slices(vocab_sizes: dict):
    c = pd.Series(vocab_sizes).cumsum()
    return dict(zip(c.index, pairwise([0, *c])))


# Slice map for atom vector layout
ATOM_VOCAB_SIZES = {
    'atomic_num': 118,
    'formal_charge': len(CHARGES),
    'chiral_tag': len(CHIRAL_TAGS),
    'had_chiral_tag': 1,
    'is_aromatic': 1,
    'atom_ex_h': len(EXPL_HS),
    'atom_im_h': len(IMPL_HS),
    'isotope': 1,
    'atom_no_implicit': 1,
    'degree': len(DEGREES),
    'num_radical_electrons': len(RADICAL_ELECTRONS),
    'hybridization': len(HYBRIDIZATIONS),
    'is_in_ring': 1,
}

ATOM_VOCAB_SIZES_TOTAL = sum(ATOM_VOCAB_SIZES.values())

BOND_VOCAB_SIZES = {
    'bond_type': len(BOND_TYPES),
    'is_conjugated': 1,
    'is_aromatic': 1,
    'stereo': len(BOND_STEREO),
    'had_stereo': 1,
    'bond_dir': len(BOND_DIR),
    'is_in_ring': 1,
}

BOND_VOCAB_SIZES_TOTAL = sum(BOND_VOCAB_SIZES.values())

ATOM_SLICE = make_slices(ATOM_VOCAB_SIZES)
BOND_SLICE = make_slices(BOND_VOCAB_SIZES)
ATOM_RANGE = tuple(range[1, ATOM_VOCAB_SIZES['atomic_num']])


def one_hot(x, vocab):
    try:
        idx = list(vocab).index(x)
    except ValueError:
        raise ValueError(f"Unknown value: {x = } not in `vocab`")

    return F.one_hot(torch.tensor(idx), num_classes=len(vocab)).float()


@lru_cache(maxsize=None)
def _one_hot(x, vocab):
    return one_hot(x, vocab)


def encode_atom_ref(atom):
    return torch.cat(
        [
            # 1. atomic number 1…118 → one‑hot
            _one_hot(atom['atomic_num'], ATOM_RANGE),
            # 2. charge, chirality
            _one_hot(atom['formal_charge'], CHARGES),
            _one_hot(atom['chiral_tag'], CHIRAL_TAGS),
            torch.tensor([float(atom['had_chiral_tag'])]),
            # 3. aromatic?
            torch.tensor([float(atom['is_aromatic'])]),
            # 4. H counts
            _one_hot(atom['atom_ex_h'], EXPL_HS),
            _one_hot(atom['atom_im_h'], IMPL_HS),
            # 5. isotope, no‑implicit flag
            torch.tensor([float(atom['isotope'])]),
            torch.tensor([float(atom['atom_no_implicit'])]),
            # 6. degree, radical electrons, hybridization
            _one_hot(atom['degree'], DEGREES),
            _one_hot(atom['num_radical_electrons'], RADICAL_ELECTRONS),
            _one_hot(atom['hybridization'], HYBRIDIZATIONS),
            # 7. in‑ring?
            torch.tensor([float(atom['is_in_ring'])]),
        ],
    )


def encode_bond_ref(bond):
    return torch.cat(
        [
            _one_hot(bond['bond_type'], BOND_TYPES),
            torch.tensor([float(bond['is_conjugated'])]),
            torch.tensor([float(bond['is_aromatic'])]),
            _one_hot(bond['stereo'], BOND_STEREO),
            torch.tensor([float(bond['had_stereo'])]),
            _one_hot(bond['bond_dir'], BOND_DIR),
            torch.tensor([float(bond['is_in_ring'])]),
        ],
    )


def encode_atom(
        atom: dict,
        # cache the zero vector template:
        z=torch.zeros(max(e for (s, e) in ATOM_SLICE.values()), dtype=torch.float32),
) -> torch.Tensor:
    f = z.clone()

    # categorical → one-hot by direct index assignment
    (s, _) = ATOM_SLICE['atomic_num']
    f[s + (int(atom['atomic_num']) - 1)] = 1.0

    (s, _) = ATOM_SLICE['formal_charge']
    f[s + CHARGES.index(int(atom['formal_charge']))] = 1.0

    (s, _) = ATOM_SLICE['chiral_tag']
    f[s + CHIRAL_TAGS.index(int(atom['chiral_tag']))] = 1.0

    (s, _) = ATOM_SLICE['atom_ex_h']
    f[s + EXPL_HS.index(int(atom['atom_ex_h']))] = 1.0

    (s, _) = ATOM_SLICE['atom_im_h']
    f[s + IMPL_HS.index(int(atom['atom_im_h']))] = 1.0

    (s, _) = ATOM_SLICE['degree']
    f[s + DEGREES.index(int(atom['degree']))] = 1.0

    (s, _) = ATOM_SLICE['num_radical_electrons']
    f[s + RADICAL_ELECTRONS.index(int(atom['num_radical_electrons']))] = 1.0

    (s, _) = ATOM_SLICE['hybridization']
    f[s + HYBRIDIZATIONS.index(int(atom['hybridization']))] = 1.0

    # scalar / boolean slots
    f[ATOM_SLICE['had_chiral_tag'][0]] = 1.0 if atom['had_chiral_tag'] else 0.0
    f[ATOM_SLICE['is_aromatic'][0]] = 1.0 if atom['is_aromatic'] else 0.0
    f[ATOM_SLICE['isotope'][0]] = float(atom['isotope'])
    f[ATOM_SLICE['atom_no_implicit'][0]] = 1.0 if atom['atom_no_implicit'] else 0.0
    f[ATOM_SLICE['is_in_ring'][0]] = 1.0 if atom['is_in_ring'] else 0.0

    return f


def encode_bond(
        bond: dict,
        # cache the zero vector template:
        z=torch.zeros(max(e for (s, e) in BOND_SLICE.values()), dtype=torch.float32),
) -> torch.Tensor:
    f = z.clone()

    (s, _) = BOND_SLICE['bond_type']
    f[s + BOND_TYPES.index(int(bond['bond_type']))] = 1.0

    f[BOND_SLICE['is_conjugated'][0]] = 1.0 if bond['is_conjugated'] else 0.0
    f[BOND_SLICE['is_aromatic'][0]] = 1.0 if bond['is_aromatic'] else 0.0

    (s, _) = BOND_SLICE['stereo']
    f[s + BOND_STEREO.index(int(bond['stereo']))] = 1.0

    f[BOND_SLICE['had_stereo'][0]] = 1.0 if bond['had_stereo'] else 0.0

    (s, _) = BOND_SLICE['bond_dir']
    f[s + BOND_DIR.index(int(bond['bond_dir']))] = 1.0

    f[BOND_SLICE['is_in_ring'][0]] = 1.0 if bond['is_in_ring'] else 0.0

    return f


def graph_dict_to_pyg_dict(graph):
    if graph['atoms']:
        x = torch.stack([encode_atom(a) for a in graph['atoms']])
    else:
        x = torch.empty((0, ATOM_VOCAB_SIZES_TOTAL), dtype=torch.float32)

    (edge_index, edge_attr) = ([], [])

    for (i, j, bond) in graph['bonds']:
        feat = encode_bond(bond)
        for u, v in ((i, j), (j, i)):
            edge_index.append([u, v])
            edge_attr.append(feat)

    if edge_index:
        edge_index = torch.tensor(edge_index).t().contiguous()
        edge_attr = torch.stack(edge_attr)
    else:
        edge_index = torch.empty((2, 0), dtype=torch.long)
        dummy = {
            'bond_type': 0, 'is_conjugated': False, 'is_aromatic': False,
            'stereo': 0, 'had_stereo': False, 'bond_dir': 0, 'is_in_ring': False,
        }
        edge_attr = torch.empty((0, encode_bond(dummy).size(0)))

    return { 'x': x, 'edge_index': edge_index, 'edge_attr': edge_attr }


def graph_dict_to_pyg(graph):
    return Data(**graph_dict_to_pyg_dict(graph))


def pyg_to_graph_dict(data: Data | dict) -> dict:
    def to_int(x):
        return int(x.item() if hasattr(x, 'item') else x)

    atoms = []

    for f in data['x']:
        atoms.append(
            {
                'atomic_num': to_int(torch.argmax(f[slice(*ATOM_SLICE['atomic_num'])])) + 1,
                'formal_charge': CHARGES[to_int(torch.argmax(f[slice(*ATOM_SLICE['formal_charge'])]))],
                'chiral_tag': to_int(torch.argmax(f[slice(*ATOM_SLICE['chiral_tag'])])),
                'had_chiral_tag': bool(f[ATOM_SLICE['had_chiral_tag'][0]] > 0.5),
                'is_aromatic': bool(f[ATOM_SLICE['is_aromatic'][0]] > 0.5),
                'atom_ex_h': to_int(torch.argmax(f[slice(*ATOM_SLICE['atom_ex_h'])])),
                'atom_im_h': to_int(torch.argmax(f[slice(*ATOM_SLICE['atom_im_h'])])),
                'isotope': to_int(f[ATOM_SLICE['isotope'][0]]),
                'atom_no_implicit': bool(f[ATOM_SLICE['atom_no_implicit'][0]] > 0.5),
                'degree': DEGREES[to_int(torch.argmax(f[slice(*ATOM_SLICE['degree'])]))],
                'num_radical_electrons': RADICAL_ELECTRONS[
                    to_int(torch.argmax(f[slice(*ATOM_SLICE['num_radical_electrons'])]))],
                'hybridization': HYBRIDIZATIONS[to_int(torch.argmax(f[slice(*ATOM_SLICE['hybridization'])]))],
                'is_in_ring': bool(f[ATOM_SLICE['is_in_ring'][0]] > 0.5),
                # fields not encoded here:
                'atom_map_num': 0,
                'neighbor_map_nums': [],
            },
        )

    bonds = []

    if data['edge_index'].numel() == 0:
        return { 'atoms': atoms, 'bonds': bonds }

    seen = set()

    for idx in range(data['edge_index'].size(1)):
        (a, b) = map(to_int, data['edge_index'][:, idx])

        if (b, a) in seen:
            continue

        seen.add((a, b))

        f = data['edge_attr'][idx]

        bond = {
            'bond_type': BOND_TYPES[to_int(torch.argmax(f[slice(*BOND_SLICE['bond_type'])]))],
            'is_conjugated': bool(f[BOND_SLICE['is_conjugated'][0]] > 0.5),
            'is_aromatic': bool(f[BOND_SLICE['is_aromatic'][0]] > 0.5),
            'stereo': BOND_STEREO[to_int(torch.argmax(f[slice(*BOND_SLICE['stereo'])]))],
            'had_stereo': bool(f[BOND_SLICE['had_stereo'][0]] > 0.5),
            'bond_dir': BOND_DIR[to_int(torch.argmax(f[slice(*BOND_SLICE['bond_dir'])]))],
            'is_in_ring': bool(f[BOND_SLICE['is_in_ring'][0]] > 0.5),
            'stereo_atoms': [],  # not recovered from pyg features
        }

        bonds.append((a, b, bond))

    return { 'atoms': atoms, 'bonds': bonds }


if __name__ == '__main__':
    log.info(f"ATOM_VOCAB_SIZES = \n{ATOM_VOCAB_SIZES}")
    log.info(f"BOND_VOCAB_SIZES = \n{BOND_VOCAB_SIZES}")
