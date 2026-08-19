from rdkit import Chem
from rdkit.Chem import RegistrationHash


def _registration_hash_key(mol: Chem.Mol, scheme: RegistrationHash.HashScheme) -> str:
    mol = Chem.AddHs(Chem.Mol(mol), explicitOnly=False)
    layers = RegistrationHash.GetMolLayers(mol)
    return RegistrationHash.GetMolHash(layers, scheme)


def are_mols_the_same(mol1: Chem.Mol, mol2: Chem.Mol) -> bool:
    """
    Compare two RDKit molecules by RDKit's strict registration hash.

    Intended as the repo-wide authoritative comparator. It answers chemical
    identity while preserving stereochemistry under `HashScheme.ALL_LAYERS`.
    Expanding hydrogens before hashing makes hydrogen-only molecules such as
    `[HH]` and `[H][H]` compare consistently with the explicit-H representation
    returned by `normalize_mol`.
    """

    return _registration_hash_key(mol1, RegistrationHash.HashScheme.ALL_LAYERS) == _registration_hash_key(
        mol2,
        RegistrationHash.HashScheme.ALL_LAYERS,
    )


def are_mols_the_same_ignoring_stereo(mol1: Chem.Mol, mol2: Chem.Mol) -> bool:
    """
    Compare molecule identity while deliberately ignoring stereochemistry.

    Generation audits need this beside the strict comparator because some
    GRIMACE teacher-forcing configs are non-isomeric. A candidate can therefore
    match the supervised molecule language while still losing stereo.
    """

    return _registration_hash_key(
        mol1,
        RegistrationHash.HashScheme.STEREO_INSENSITIVE_LAYERS,
    ) == _registration_hash_key(
        mol2,
        RegistrationHash.HashScheme.STEREO_INSENSITIVE_LAYERS,
    )


def is_valid_smiles(smiles):
    return Chem.MolFromSmiles(smiles) is not None


def to_smiles(mol):
    return Chem.MolToSmiles(mol, allHsExplicit=True, canonical=True, isomericSmiles=True)


def from_smiles(smiles):
    return Chem.MolFromSmiles(to_smiles(Chem.MolFromSmiles(smiles)))


def from_smiles_or_none(smiles):
    mol = Chem.MolFromSmiles(smiles)
    return mol and Chem.MolFromSmiles(to_smiles(mol))


def canonical_atom_order(mol):
    # Generate canonical atom ordering directly from canonical atom ranks
    atom_ranks = list(Chem.CanonicalRankAtoms(mol))
    atom_order = sorted(range(len(atom_ranks)), key=lambda x: atom_ranks[x])

    return atom_order


def normalize_mol(mol):
    normalized = from_smiles(to_smiles(mol))
    normalized = Chem.AddHs(normalized, explicitOnly=False)

    assert are_mols_the_same(mol, normalized)

    return normalized
