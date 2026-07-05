from functools import lru_cache
from itertools import pairwise

import numpy as np
import pandas as pd
from inclusive import range

from magnet.twig2 import get_logger

log = get_logger("magnet")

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

    return np.eye(len(vocab), dtype=np.float16)[idx]


@lru_cache(maxsize=None)
def _one_hot(x, vocab):
    return one_hot(x, vocab)


def encode_atom(
        atom: dict,
        # cache the zero vector template (Numpy):
        z=np.zeros(max(e for (s, e) in ATOM_SLICE.values()), dtype=np.float16),
) -> np.ndarray:
    f = z.copy()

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
        z=np.zeros(max(e for (s, e) in BOND_SLICE.values()), dtype=np.float16),
) -> np.ndarray:
    f = z.copy()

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


def graph_dict_to_pyg_dict(graph) -> dict:
    """
    Encodes a magnet graph dictionary into a dictionary of Numpy arrays.
    keys: x, edge_index, edge_attr, atom_z
    """
    if graph['atoms']:
        x = np.stack([encode_atom(a) for a in graph['atoms']]).astype(np.float16)
        atom_z = np.fromiter((int(a['atomic_num']) for a in graph['atoms']), dtype=np.int16)
    else:
        x = np.zeros((0, ATOM_VOCAB_SIZES_TOTAL), dtype=np.float16)
        atom_z = np.zeros((0,), dtype=np.int16)

    (edge_index_list, edge_attr_list) = ([], [])

    for (i, j, bond) in graph['bonds']:
        feat = encode_bond(bond)
        for u, v in ((i, j), (j, i)):
            edge_index_list.append([u, v])
            edge_attr_list.append(feat)

    if edge_index_list:
        # Transpose to shape (2, E)
        edge_index = np.array(edge_index_list, dtype=np.int16).T
        edge_attr = np.stack(edge_attr_list)
    else:
        edge_index = np.empty((2, 0), dtype=np.int16)

        dummy = {
            'bond_type': 0, 'is_conjugated': False, 'is_aromatic': False,
            'stereo': 0, 'had_stereo': False, 'bond_dir': 0, 'is_in_ring': False,
        }

        edge_attr = np.zeros((0, encode_bond(dummy).shape[0]), dtype=np.float16)

    return { 'x': x, 'edge_index': edge_index, 'edge_attr': edge_attr, 'atom_z': atom_z }


def graph_dict_to_pyg(graph):
    """
    Converts the internal Numpy dict to a Torch Geometric Data object.
    """
    import torch
    from torch_geometric.data import Data

    d = graph_dict_to_pyg_dict(graph)

    # Zero-copy conversion where possible (requires arrays to be writable/contiguous)
    return Data(
        x=torch.from_numpy(d['x']),
        edge_index=torch.from_numpy(d['edge_index']),
        edge_attr=torch.from_numpy(d['edge_attr']),
        atom_z=torch.from_numpy(d['atom_z']).long(),
    )


def pyg_to_graph_dict(data) -> dict:
    """
    Decodes PyG Data (or dict of arrays) back to graph dict.
    Supports both Numpy arrays and PyTorch tensors.
    """

    def _ensure_numpy(obj):
        if hasattr(obj, 'detach'):
            return obj.detach().cpu().numpy()

        if hasattr(obj, 'numpy') and not isinstance(obj, np.ndarray):
            return obj.numpy()

        return np.asarray(obj)

    # Sanitize inputs to Numpy
    x_arr = _ensure_numpy(data['x'])
    edge_index_arr = _ensure_numpy(data['edge_index'])
    edge_attr_arr = _ensure_numpy(data['edge_attr'])

    def to_int(val):
        # Handle 0-d array or scalar
        if hasattr(val, 'item'):
            return int(val.item())

        return int(val)

    atoms = []

    for f in x_arr:
        atoms.append(
            {
                'atomic_num': to_int(np.argmax(f[slice(*ATOM_SLICE['atomic_num'])])) + 1,
                'formal_charge': CHARGES[to_int(np.argmax(f[slice(*ATOM_SLICE['formal_charge'])]))],
                'chiral_tag': to_int(np.argmax(f[slice(*ATOM_SLICE['chiral_tag'])])),
                'had_chiral_tag': bool(f[ATOM_SLICE['had_chiral_tag'][0]] > 0.5),
                'is_aromatic': bool(f[ATOM_SLICE['is_aromatic'][0]] > 0.5),
                'atom_ex_h': to_int(np.argmax(f[slice(*ATOM_SLICE['atom_ex_h'])])),
                'atom_im_h': to_int(np.argmax(f[slice(*ATOM_SLICE['atom_im_h'])])),
                'isotope': to_int(f[ATOM_SLICE['isotope'][0]]),
                'atom_no_implicit': bool(f[ATOM_SLICE['atom_no_implicit'][0]] > 0.5),
                'degree': DEGREES[to_int(np.argmax(f[slice(*ATOM_SLICE['degree'])]))],
                'num_radical_electrons': RADICAL_ELECTRONS[
                    to_int(np.argmax(f[slice(*ATOM_SLICE['num_radical_electrons'])]))],
                'hybridization': HYBRIDIZATIONS[to_int(np.argmax(f[slice(*ATOM_SLICE['hybridization'])]))],
                'is_in_ring': bool(f[ATOM_SLICE['is_in_ring'][0]] > 0.5),
                # fields not encoded here:
                'atom_map_num': 0,
                'neighbor_map_nums': [],
            },
        )

    bonds = []

    if edge_index_arr.size == 0:
        return { 'atoms': atoms, 'bonds': bonds }

    seen = set()

    # edge_index_arr shape is (2, E)
    for idx in range(edge_index_arr.shape[1]):
        (a, b) = map(to_int, edge_index_arr[:, idx])

        if (b, a) in seen:
            continue

        seen.add((a, b))

        f = edge_attr_arr[idx]

        bond = {
            'bond_type': BOND_TYPES[to_int(np.argmax(f[slice(*BOND_SLICE['bond_type'])]))],
            'is_conjugated': bool(f[BOND_SLICE['is_conjugated'][0]] > 0.5),
            'is_aromatic': bool(f[BOND_SLICE['is_aromatic'][0]] > 0.5),
            'stereo': BOND_STEREO[to_int(np.argmax(f[slice(*BOND_SLICE['stereo'])]))],
            'had_stereo': bool(f[BOND_SLICE['had_stereo'][0]] > 0.5),
            'bond_dir': BOND_DIR[to_int(np.argmax(f[slice(*BOND_SLICE['bond_dir'])]))],
            'is_in_ring': bool(f[BOND_SLICE['is_in_ring'][0]] > 0.5),
            'stereo_atoms': [],  # not recovered from pyg features
        }

        bonds.append((a, b, bond))

    return { 'atoms': atoms, 'bonds': bonds }


if __name__ == '__main__':
    log.info(f"ATOM_VOCAB_SIZES = \n{ATOM_VOCAB_SIZES}")
    log.info(f"BOND_VOCAB_SIZES = \n{BOND_VOCAB_SIZES}")
