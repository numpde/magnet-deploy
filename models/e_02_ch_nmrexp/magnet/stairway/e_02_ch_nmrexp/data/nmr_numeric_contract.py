"""Own the scientific compatibility contract for E02 numeric normalization."""

from __future__ import annotations

import hashlib
import json
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omegaconf import OmegaConf

from magnet import PATHS
from magnet.stairway.e_02_ch_nmrexp.data.nmr_selection import resolve_source_nucleus_ids
from magnet.utils.files import resolve_path
from magnet.utils.misc import Require, is_positive_int

NMR_NUMERIC_ARTIFACT_KIND = "nmr_numeric_trafo.v6"
NMR_NUMERIC_FIELD_SPECS = {
    "midpoint": {"width": 1, "normalization": "mean_std"},
    "width": {"width": 1, "normalization": "zero_rms"},
    "integral": {"width": 1, "normalization": "mean_std"},
    "mhz": {"width": 1, "normalization": "mean_std"},
    "j_vals": {"width": "j_slots", "normalization": "mean_std"},
}


def _finite_float32(value: Any, *, location: str) -> float:
    """Return the exact model value, rejecting numbers float32 cannot preserve as finite."""

    Require(type(value) in (int, float) and math.isfinite(value)) | ValueError(
        f"non-finite {location} transform",
    )
    try:
        value_float32 = struct.unpack("f", struct.pack("f", value))[0]
    except OverflowError as error:
        raise ValueError(f"non-finite {location} transform after float32 conversion") from error
    Require(math.isfinite(value_float32)) | ValueError(
        f"non-finite {location} transform after float32 conversion",
    )
    return value_float32


def validated_normalizer_matrices(
        artifact: dict[str, Any],
        *,
        nucleus_labels: tuple[str, ...],
        j_slots: int,
) -> dict[str, dict[str, list[list[float]]]]:
    """Validate one executable transform and return its numeric matrices."""

    Require(artifact.get("kind") == NMR_NUMERIC_ARTIFACT_KIND) | ValueError(
        f"unexpected normalizer kind: {artifact.get('kind')!r}",
    )
    artifact_labels = tuple(
        nucleus["label"]
        for nucleus in artifact["compatibility"]["nuclei"]
    )
    Require(artifact_labels == nucleus_labels) | ValueError(
        f"normalizer nucleus rows {artifact_labels!r} do not match model {nucleus_labels!r}",
    )
    Require(set(NMR_NUMERIC_FIELD_SPECS).issubset(artifact["fields"])) | ValueError(
        "normalizer is missing semantic input fields",
    )

    matrices: dict[str, dict[str, list[list[float]]]] = { }
    for (name, spec) in NMR_NUMERIC_FIELD_SPECS.items():
        width = j_slots if spec["width"] == "j_slots" else spec["width"]
        field = artifact["fields"][name]

        matrices[name] = { }
        for matrix_name in ("center", "scale"):
            matrix = field[matrix_name]
            Require(
                isinstance(matrix, list)
                and len(matrix) == len(nucleus_labels)
                and all(isinstance(row, list) and len(row) == width for row in matrix)
            ) | ValueError(f"bad {name}.{matrix_name} shape")
            matrices[name][matrix_name] = [
                [
                    _finite_float32(value, location=f"{name}.{matrix_name}")
                    for value in row
                ]
                for row in matrix
            ]

        Require(all(
            value > 0.0
            for row in matrices[name]["scale"]
            for value in row
        )) | ValueError(f"non-positive {name} scale")

    return matrices


def sha256_file(path: Path) -> str:
    """Return the content identity of one fitted-data input."""

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class NumericNucleus:
    label: str
    source_id: int
    measurement_limits: dict[str, Any]


@dataclass(frozen=True)
class ResolvedNumericDomain:
    source_path: Path
    train_partition: dict[str, Any]
    nuclei: tuple[NumericNucleus, ...]

    def compatibility(self, *, source_sha256: str) -> dict[str, Any]:
        return {
            "source_sha256": source_sha256,
            "train_partition": self.train_partition,
            "nuclei": [
                {
                    "label": nucleus.label,
                    "source_id": nucleus.source_id,
                    "measurement_limits": nucleus.measurement_limits,
                }
                for nucleus in self.nuclei
            ],
        }


def _resolve_input_mode(*, transforms, model_labels: tuple[str, ...]) -> tuple[tuple[str, ...], bool]:
    """Resolve one view's coherent presentation and admission policy."""

    presented_labels = tuple(transforms.select_nmr_source_entries.nuclei)
    Require(presented_labels) | ValueError("NMR input must present at least one nucleus.")
    Require(len(set(presented_labels)) == len(presented_labels)) | ValueError(
        "NMR input nuclei must be unique.",
    )
    Require(set(presented_labels).issubset(model_labels)) | ValueError(
        "NMR input nuclei must be supported by the model.",
    )

    admission = transforms.require_reported_nmr
    requirements = (admission.at_least_one_of, admission.all_of)
    Require(sum(value is not None for value in requirements) == 1) | ValueError
    admission_labels = tuple(value for value in requirements if value is not None)[0]
    Require(len(set(admission_labels)) == len(admission_labels)) | ValueError(
        "NMR molecule admission nuclei must be unique.",
    )
    Require(set(admission_labels) == set(presented_labels)) | ValueError(
        "NMR molecule admission and presented nuclei must describe one input mode.",
    )

    canonical_presented = tuple(label for label in model_labels if label in presented_labels)
    require_all = admission.all_of is not None and len(canonical_presented) > 1
    return canonical_presented, require_all


def resolve_numeric_domain(cfg) -> ResolvedNumericDomain:
    """Resolve the training source and ordered nucleus domain used by normalization."""

    source_path = Path(resolve_path(cfg.dataset.source.nmrexp.init.path, base=PATHS.DATASETS))
    vocabulary_path = Path(resolve_path(cfg.nmr_vocab.path, base=PATHS.DATASETS))
    limits_vocabulary_path = Path(resolve_path(
        cfg.nmr_measurement_limits.nuc_vocab_path,
        base=PATHS.DATASETS,
    ))
    Require(limits_vocabulary_path == vocabulary_path) | ValueError(
        "NMR selection and measurement limits must use the same nucleus vocabulary.",
    )

    labels = tuple(cfg.model.nmr_encoder.nucleus_labels)
    source_ids = resolve_source_nucleus_ids(labels, nuc_vocab_path=vocabulary_path)
    limits_by_label = OmegaConf.to_container(cfg.nmr_measurement_limits.by_label, resolve=True)
    Require(isinstance(limits_by_label, dict)) | TypeError
    Require(set(limits_by_label) == set(labels)) | ValueError(
        "NMR measurement limits must cover exactly the model nuclei.",
    )

    return ResolvedNumericDomain(
        source_path=source_path,
        train_partition=OmegaConf.to_container(cfg.dataset.views.train.partition, resolve=True),
        nuclei=tuple(
            NumericNucleus(
                label=label,
                source_id=source_id,
                measurement_limits=limits_by_label[label],
            )
            for (label, source_id) in zip(labels, source_ids, strict=True)
        ),
    )


def require_consistent_nmr_input_views(cfg, *, domain: ResolvedNumericDomain) -> None:
    """Require every runtime view to project one coherent NMR input mode."""

    labels = tuple(nucleus.label for nucleus in domain.nuclei)
    source_ids = tuple(nucleus.source_id for nucleus in domain.nuclei)
    limits_by_label = {
        nucleus.label: nucleus.measurement_limits
        for nucleus in domain.nuclei
    }
    train_mode = _resolve_input_mode(
        transforms=cfg.dataset.views.train.transforms,
        model_labels=labels,
    )
    for (view_name, view) in cfg.dataset.views.items():
        if view is None:
            continue
        transforms = view.transforms
        view_mode = _resolve_input_mode(transforms=transforms, model_labels=labels)
        Require(view_mode == train_mode) | ValueError(
            f"dataset view {view_name!r} does not use the configured NMR input mode",
        )
        view_limits = OmegaConf.to_container(
            transforms.preprocess_nmr.measurement_limits,
            resolve=True,
        )
        Require(
            isinstance(view_limits, dict)
            and view_limits.get("by_label") == limits_by_label
        ) | ValueError(
            f"dataset view {view_name!r} does not use the configured NMR measurement limits",
        )
        presented_labels = view_mode[0]
        expected_presented_ids = tuple(
            source_ids[labels.index(label)]
            for label in presented_labels
        )
        view_vocabulary_contracts = (
            (labels, source_ids, view_limits.get("nuc_vocab_path")),
            (presented_labels, expected_presented_ids, transforms.require_reported_nmr.nuc_vocab_path),
            (presented_labels, expected_presented_ids, transforms.select_nmr_source_entries.nuc_vocab_path),
        )
        Require(all(
            resolve_source_nucleus_ids(
                required_labels,
                nuc_vocab_path=Path(resolve_path(path, base=PATHS.DATASETS)),
            ) == expected_ids
            for (required_labels, expected_ids, path) in view_vocabulary_contracts
        )) | ValueError(
            f"dataset view {view_name!r} does not use the configured NMR vocabulary",
        )


def require_compatible_numeric_domain(*, actual: Any, expected: dict[str, Any]) -> None:
    """Require the exact source domain promised by a v6 artifact."""

    Require(actual == expected) | ValueError(
        "normalizer was fitted for a different data domain",
    )


def require_training_normalizer_artifact(cfg) -> None:
    """Require an executable transform fitted for the configured E02 data domain."""

    configured_path = cfg.model.nmr_encoder.numeric_normalization.path
    Require(type(configured_path) is str) | ValueError(
        "E02 training requires a fitted numeric-normalization artifact.",
    )
    domain = resolve_numeric_domain(cfg)
    require_consistent_nmr_input_views(cfg, domain=domain)
    nucleus_labels = tuple(nucleus.label for nucleus in domain.nuclei)
    artifact_path = Path(resolve_path(configured_path, base=PATHS.PACKAGE_ROOT))
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    expected = domain.compatibility(source_sha256=sha256_file(domain.source_path))
    require_compatible_numeric_domain(
        actual=artifact.get("compatibility"),
        expected=expected,
    )
    j_slots = cfg.model.nmr_encoder.j_slots
    Require(is_positive_int(j_slots)) | ValueError(
        f"model.nmr_encoder.j_slots must be a positive integer, got {j_slots!r}",
    )
    validated_normalizer_matrices(
        artifact,
        nucleus_labels=nucleus_labels,
        j_slots=j_slots,
    )
