from magnet.datasets_read._lazy_dataset import LazyDataset


class NMRExpDataset(LazyDataset):
    file_name = "by_smiles.parquet"
    key_col = "smiles"
    required_payload_columns = ("n_entries", "n_peaks", "entries")
    optional_payload_columns = ()
