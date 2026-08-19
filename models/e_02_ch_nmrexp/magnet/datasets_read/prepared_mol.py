"""Read only complete, self-identifying PreparedMol artifacts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
from rdkit import rdBase

from magnet.datasets_read._lazy_dataset import LazyDataset


PREPARED_MOL_MANIFEST_VERSION = 3
MANIFEST_FILE = "manifest.json"


def prepared_mol_identity_sha256(identity: Mapping[str, Any]) -> str:
    """Return the canonical digest used in the artifact directory name."""

    payload = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class PreparedMolDataset(LazyDataset):
    """Expose PreparedMol bytes only after verifying their generating contract.

    ``expected_identity`` binds the artifact to the caller's complete generating
    contract. Sorted lookup is enabled only when the manifest records sorted
    output.
    """

    file_name = "prepared_mol.parquet"
    key_col = "smiles"
    required_payload_columns = ("prepared",)
    optional_payload_columns = ("n_atoms", "n_bonds", "n_bytes")

    def __init__(
            self,
            path: str | Path,
            *,
            expected_identity: Mapping[str, Any] | None = None,
            expected_prepare: Mapping[str, bool] | None = None,
            assume_sorted: bool = False,
    ) -> None:
        parquet_path = self._resolve_path(Path(path))
        manifest = self._read_manifest(parquet_path.parent / MANIFEST_FILE)
        self._verify_manifest(
            manifest,
            parquet_path=parquet_path,
            expected_identity=expected_identity,
            expected_prepare=expected_prepare,
            assume_sorted=assume_sorted,
        )
        self.manifest = manifest
        self.identity_sha256 = str(manifest["identity_sha256"])
        super().__init__(parquet_path, assume_sorted=assume_sorted)

    @staticmethod
    def _read_manifest(path: Path) -> dict[str, Any]:
        if not path.exists():
            raise FileNotFoundError(f"PreparedMol manifest is missing: {path}")

        manifest = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError(f"PreparedMol manifest must contain an object: {path}")
        return manifest

    @staticmethod
    def _verify_manifest(
            manifest: Mapping[str, Any],
            *,
            parquet_path: Path,
            expected_identity: Mapping[str, Any] | None,
            expected_prepare: Mapping[str, bool] | None,
            assume_sorted: bool,
    ) -> None:
        version_number = manifest.get("version")
        if version_number != PREPARED_MOL_MANIFEST_VERSION:
            raise ValueError(
                f"PreparedMol manifest requires version {PREPARED_MOL_MANIFEST_VERSION}, "
                f"found {version_number!r}: {parquet_path.parent / MANIFEST_FILE}",
            )

        identity = manifest.get("identity")
        if not isinstance(identity, dict):
            raise ValueError("PreparedMol manifest is missing its identity object.")
        if expected_identity is not None and identity != dict(expected_identity):
            raise ValueError(
                "PreparedMol artifact identity does not match the expected generating contract.",
            )
        actual_identity_sha256 = prepared_mol_identity_sha256(identity)
        recorded_identity_sha256 = manifest.get("identity_sha256")
        if recorded_identity_sha256 != actual_identity_sha256:
            raise ValueError(
                "PreparedMol manifest identity_sha256 does not match its identity object.",
            )

        output = manifest.get("output")
        if not isinstance(output, dict):
            raise ValueError("PreparedMol manifest is missing its output object.")
        settings = output.get("settings")
        expected_settings_suffix = f"PreparedMolConfig={actual_identity_sha256[:12]}"
        if (
                not isinstance(settings, str)
                or not settings.endswith(expected_settings_suffix)
                or settings not in {parent.name for parent in parquet_path.parents}
        ):
            raise ValueError(
                "PreparedMol manifest identity does not match the artifact path.",
            )

        prepare = identity.get("prepare")
        if expected_prepare is not None and prepare != dict(expected_prepare):
            raise ValueError(
                f"PreparedMol prepare settings do not match the consumer: "
                f"artifact={prepare!r}, expected={dict(expected_prepare)!r}.",
            )

        grimace_version = identity.get("grimace_py_version")
        installed_grimace_version = version("grimace-py")
        if grimace_version != installed_grimace_version:
            raise ValueError(
                "PreparedMol grimace-py version does not match the running environment: "
                f"artifact={grimace_version!r}, installed={installed_grimace_version!r}.",
            )
        rdkit_version = identity.get("rdkit_version")
        if rdkit_version != rdBase.rdkitVersion:
            raise ValueError(
                "PreparedMol RDKit version does not match the running environment: "
                f"artifact={rdkit_version!r}, installed={rdBase.rdkitVersion!r}.",
            )

        source = manifest.get("source")
        if not isinstance(source, dict):
            raise ValueError("PreparedMol manifest is missing its source object.")
        if assume_sorted and source.get("sort_output") is not True:
            raise ValueError("PreparedMol reader cannot assume sorted rows without generator proof.")

        expected_size = output.get("parquet_size_bytes")
        actual_size = parquet_path.stat().st_size
        if expected_size != actual_size:
            raise ValueError(
                f"PreparedMol Parquet size does not match the manifest: "
                f"artifact={actual_size}, manifest={expected_size!r}.",
            )
        expected_sha256 = output.get("sha256")
        actual_sha256 = _sha256_file(parquet_path)
        if expected_sha256 != actual_sha256:
            raise ValueError("PreparedMol Parquet SHA-256 does not match the manifest.")

        parquet_metadata = pq.ParquetFile(parquet_path).metadata
        actual_columns = parquet_metadata.schema.to_arrow_schema().names
        if output.get("columns") != actual_columns:
            raise ValueError(
                f"PreparedMol Parquet columns do not match the manifest: "
                f"artifact={actual_columns!r}, manifest={output.get('columns')!r}.",
            )
        stats = manifest.get("stats")
        if not isinstance(stats, dict) or stats.get("rows_written") != parquet_metadata.num_rows:
            raise ValueError(
                f"PreparedMol Parquet row count does not match the manifest: "
                f"artifact={parquet_metadata.num_rows}, "
                f"manifest={None if not isinstance(stats, dict) else stats.get('rows_written')!r}.",
            )
