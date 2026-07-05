"""
Shared lazy dataset primitives for parquet-backed dataset readers.

A reader built on `LazyDataset` can play either role in a dataset plan:

* source / left side: `reader.lazy_source_rows(...)` starts the sample stream;
* lookup / right side: `reader.lazy_join(samples, ...)` enriches an existing
  sample stream without changing its cardinality.

The join contract is intentionally narrow. Source rows own output cardinality.
Lookup rows are dimension-table payloads keyed by one column. Duplicate source
keys are allowed; duplicate lookup keys are invalid and should be checked by an
explicit contract validation before hot iteration.

This module is only for deterministic lazy Polars plans. It deliberately avoids
Python-streaming joins, per-batch `map_batches` validation, and stochastic
augmentation. Dataset iterators should finish the lazy plan here, then stream it
with `LazyFrame.collect_batches(...)`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar

import polars as pl
from torch.utils.data import get_worker_info

from magnet.utils.misc import Require, stable_hash_digest, stable_hash_fraction

SOURCE_INDEX_COL = "__magnet_source_index"  # Temporary row number for restoring order and worker sharding.
HASH_FRACTION_COL = "__magnet_hash_fraction"  # Temporary float in [0, 1) for hash-range splits/fraction samples.
HASH_DIGEST_COL = "__magnet_hash_digest"  # Temporary stable digest for exact-N deterministic sampling.
LOOKUP_KEY_COL = "__magnet_lookup_key"  # Temporary renamed lookup key to avoid collisions with source columns.
LOOKUP_MATCHED_COL = "__magnet_lookup_matched"  # Temporary sentinel: null after a left join means no lookup match.
LOOKUP_COUNT_COL = "__magnet_lookup_count"  # Preflight count; values >1 mean the lookup key is not unique.
LOOKUP_COL_PREFIX = "__magnet_lookup__"  # Prefix for temporary lookup payload columns before struct packing.


class LazyDatasetError(ValueError):
    """Base class for lazy dataset contract failures."""


class DuplicateLookupKeyError(LazyDatasetError):
    """Raised when one lookup key maps to more than one lookup row."""


class MissingLookupKeyError(LazyDatasetError):
    """Raised when a strict source row has no lookup match."""


class NullLookupPayloadError(LazyDatasetError):
    """Raised when a matched lookup row has a null required payload field."""


class LazyDataset:
    """
    Generic lazy parquet-backed dataset reader.

    Subclasses declare only physical schema:

        file_name = "by_smiles.parquet"
        key_col = "smiles"
        required_payload_columns = (...)
        optional_payload_columns = (...)

    The base class scans the parquet lazily, validates the declared schema, and
    exposes two role-specific operations: source rows and lookup joins.
    """

    file_name: ClassVar[str]
    key_col: ClassVar[str]
    required_payload_columns: ClassVar[tuple[str, ...]]
    optional_payload_columns: ClassVar[tuple[str, ...]] = ()

    def __init__(self, path: str | Path, *, assume_sorted: bool = False) -> None:
        self.path = self._resolve_path(Path(path))
        self.assume_sorted = assume_sorted
        (self._rows, self._payload_columns) = self._scan_rows()

    @property
    def rows(self) -> pl.LazyFrame:
        """Normalized lazy table: key column plus payload columns."""

        return self._rows

    @property
    def lookup(self) -> pl.LazyFrame:
        """Alias for `rows` when this reader is used as a right-side lookup."""

        return self._rows

    @property
    def payload_columns(self) -> tuple[str, ...]:
        """Required payload columns plus optional payload columns found on disk."""

        return self._payload_columns

    def _resolve_path(self, path: Path) -> Path:
        """Accept either the parquet file itself or the directory containing it."""

        if path.is_dir():
            path = path / self.file_name

        if not path.exists():
            raise FileNotFoundError(path)

        return path

    def _scan_rows(self) -> tuple[pl.LazyFrame, tuple[str, ...]]:
        """
        Scan the parquet into the one shape used by both source and lookup roles.

        Output columns are:

            key_col, *payload_columns

        No match sentinel is added here. Join-specific temporary columns belong
        to `lazy_join_by_key(...)`, not to file readers.
        """

        rows = pl.scan_parquet(self.path)
        schema_names = set(_schema_names(rows))

        required_columns = (self.key_col, *self.required_payload_columns)
        missing = sorted(set(required_columns).difference(schema_names))
        if missing:
            raise ValueError(f"{self.path = !r} missing required column(s): {missing = !r}")

        payload_columns = (
            *self.required_payload_columns,
            *(column for column in self.optional_payload_columns if column in schema_names),
        )

        rows = (
            rows
            .filter(pl.col(self.key_col).is_not_null())
            .select(self.key_col, *payload_columns)
        )
        if self.assume_sorted:
            rows = rows.set_sorted(self.key_col)

        return rows, payload_columns

    def lazy_source_rows(
            self,
            *,
            columns: Sequence[str],
            dst_field: str,
    ) -> pl.LazyFrame:
        """
        Use this reader as the source/left side of a dataset plan.

        This is not a join. It selects public columns from the table and packs
        this reader's payload columns into `dst_field`. Apply split/subsample
        and worker sharding after this step, before expensive lookup joins.
        """

        columns = tuple(columns)
        available_columns = _schema_names(self.rows)

        Require(dst_field not in columns) | ValueError(f"{dst_field = !r} already selected")
        Require(dst_field not in available_columns) | ValueError(f"{dst_field = !r} already exists")
        _require_columns(available_columns, owner=str(self.path), columns=columns)

        return self.rows.select(
            *columns,
            pl.struct([pl.col(column) for column in self.payload_columns]).alias(dst_field),
        )

    def lazy_join(
            self,
            samples: pl.LazyFrame,
            *,
            key_col: str,
            dst_field: str,
            allow_missing: bool = False,
            validate_lookup_keys: bool = False,
            preserve_sample_order: bool = True,
            assume_sorted: bool = False,
    ) -> pl.LazyFrame:
        """
        Use this reader as a lookup/right side and attach its payload to samples.

        The returned plan is a left join from `samples` to this reader's rows.
        Missing lookup matches become `None` in `dst_field`; call
        `validate_join_contract(..., join_cfg=cfg)` first when missing matches
        should be rejected.
        """

        return lazy_join_by_key(
            samples,
            lookup=self.lookup,
            sample_key_col=key_col,
            lookup_key_col=self.key_col,
            payload_columns=self.payload_columns,
            dst_field=dst_field,
            allow_missing=allow_missing,
            validate_lookup_keys=validate_lookup_keys,
            preserve_sample_order=preserve_sample_order,
            assume_sorted=assume_sorted,
        )

    def validate_join_contract(
            self,
            samples: pl.LazyFrame,
            *,
            join_cfg: Mapping[str, Any],
            preflight_cfg: Mapping[str, Any],
    ) -> None:
        """
        Eager preflight for using this reader as a lookup/right side.

        Run this before training/eval when the hot iterator should stay a pure
        lazy Polars plan without Python validation hooks.
        """

        if not preflight_cfg["enabled"]:
            return

        join_cfg = _as_kwargs(join_cfg)
        preflight_cfg = _as_kwargs(preflight_cfg)

        max_examples = int(preflight_cfg["max_examples"])
        Require(max_examples >= 1) | ValueError(f"{max_examples = !r} must be positive")

        validate_lookup_join_contract(
            samples,
            lookup=self.lookup,
            sample_key_col=str(join_cfg["key_col"]),
            lookup_key_col=self.key_col,
            payload_columns=self.payload_columns,
            allow_missing=bool(join_cfg["allow_missing"]),
            validate_payload_not_null=bool(preflight_cfg["payload_not_null"]),
            max_examples=max_examples,
            engine=str(preflight_cfg["engine"]),
        )


def _lookup_col(column: str) -> str:
    """Private joined-column name for lookup-owned data."""

    return f"{LOOKUP_COL_PREFIX}{column}"


def _schema_names(frame: pl.LazyFrame) -> tuple[str, ...]:
    """Read the lazy schema without collecting data rows."""

    return tuple(frame.collect_schema().names())


def _as_kwargs(mapping: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize optional config nodes before splatting into helper calls."""

    if mapping is None:
        return { }

    return { str(key): value for key, value in mapping.items() }


def _as_column_tuple(columns: str | Sequence[str]) -> tuple[str, ...]:
    """Accept either one column name or a sequence of column names."""

    if isinstance(columns, str):
        return (columns,)

    return tuple(columns)


def _require_columns(
        frame_columns: Sequence[str],
        *,
        owner: str,
        columns: Sequence[str],
) -> None:
    """Fail early when config references columns absent from a lazy schema."""

    missing = [column for column in columns if column not in frame_columns]
    Require(not missing) | ValueError(f"{owner = !r} is missing required column(s): {missing = !r}")


def _require_private_columns_available(
        frame_columns: Sequence[str],
        private_columns: Sequence[str],
) -> None:
    """Keep helper-owned temporary names out of user-facing schemas."""

    collisions = sorted(set(frame_columns).intersection(private_columns))
    Require(not collisions) | ValueError(f"input already contains reserved lazy-dataset column(s): {collisions = !r}")


def _stable_hash_fraction_expr(*, key_col: str, seed: object | None) -> pl.Expr:
    """Stable float hash in [0, 1), suitable for range filters."""

    return pl.col(key_col).map_elements(
        lambda key: stable_hash_fraction(key, key=seed),
        return_dtype=pl.Float64,
        skip_nulls=False,
    )


def _stable_hash_digest_expr(*, key_col: str, seed: object | None) -> pl.Expr:
    """Stable hex digest, suitable for exact-N hash ordering."""

    return pl.col(key_col).map_elements(
        lambda key: stable_hash_digest(key, key=seed).hex(),
        return_dtype=pl.String,
        skip_nulls=False,
    )


def hash_range(
        samples: pl.LazyFrame,
        *,
        key_col: str,
        lower: float,
        upper: float,
        seed: object | None = None,
) -> pl.LazyFrame:
    """
    Keep rows whose stable key hash lies in `[lower, upper)`.

    This is the split/partition primitive. It changes membership, not row order,
    so it is appropriate for deterministic train/validation/test intervals.
    Rows with the same key receive the same hash, so fraction-style selection
    keeps or drops duplicate keys as a group.
    """

    lower = float(lower)
    upper = float(upper)
    Require(0.0 <= lower <= upper <= 1.0) | ValueError(f"invalid hash range: [{lower}, {upper})")

    sample_columns = _schema_names(samples)
    _require_columns(sample_columns, owner="samples", columns=(key_col,))
    _require_private_columns_available(sample_columns, (HASH_FRACTION_COL,))

    if lower == 0.0 and upper == 1.0:
        return samples

    if lower == upper:
        return samples.head(0)

    return (
        samples
        .with_columns(_stable_hash_fraction_expr(key_col=key_col, seed=seed).alias(HASH_FRACTION_COL))
        .filter((lower <= pl.col(HASH_FRACTION_COL)) & (pl.col(HASH_FRACTION_COL) < upper))
        .drop(HASH_FRACTION_COL)
    )


def hash_head(
        samples: pl.LazyFrame,
        *,
        key_col: str,
        n: int | None,
        seed: object | None = None,
        preserve_order: bool = True,
) -> pl.LazyFrame:
    """
    Take exactly `n` rows by deterministic key hash.

    This is exact-size random subsampling. It globally sorts by a stable digest,
    so it is more expensive than fraction sampling. Ties are broken by source
    row index so duplicated keys remain deterministic. This is row-count
    sampling, not unique-key sampling: a duplicated key can be split at the
    cutoff when exact cardinality matters more than key-group membership.
    """

    if n is None:
        return samples

    n = int(n)
    Require(n >= 0) | ValueError(f"{n = !r} must be non-negative")

    sample_columns = _schema_names(samples)
    _require_columns(sample_columns, owner="samples", columns=(key_col,))
    _require_private_columns_available(sample_columns, (SOURCE_INDEX_COL, HASH_DIGEST_COL))

    if n == 0:
        return samples.head(0)

    sampled = (
        samples
        .with_row_index(SOURCE_INDEX_COL)
        .with_columns(_stable_hash_digest_expr(key_col=key_col, seed=seed).alias(HASH_DIGEST_COL))
        .sort(HASH_DIGEST_COL, SOURCE_INDEX_COL)
        .head(n)
    )

    # Sampling decides membership. Preserve source order afterward unless the
    # caller explicitly wants deterministic random output order.
    if preserve_order:
        sampled = sampled.sort(SOURCE_INDEX_COL)

    return sampled.drop(HASH_DIGEST_COL, SOURCE_INDEX_COL)


def hash_sample(
        samples: pl.LazyFrame,
        *,
        key_col: str,
        seed: object | None = None,
        n: int | None = None,
        fraction: float | None = None,
        preserve_order: bool = True,
) -> pl.LazyFrame:
    """
    Deterministically subsample rows by key.

    Use `n` for exact cardinality. Use `fraction` for a cheaper approximate-size
    sample. `preserve_order` only applies to exact-`n` sampling because
    fraction sampling is just a stable hash filter. Passing neither returns the
    input plan unchanged.
    """

    Require(n is None or fraction is None) | ValueError("hash_sample accepts either n or fraction, not both")

    if n is not None:
        return hash_head(
            samples,
            key_col=key_col,
            n=n,
            seed=seed,
            preserve_order=preserve_order,
        )

    if fraction is None:
        return samples

    fraction = float(fraction)
    Require(0.0 <= fraction <= 1.0) | ValueError(f"{fraction = !r} must be in [0, 1]")

    return hash_range(samples, key_col=key_col, lower=0.0, upper=fraction, seed=seed)


def apply_hash_selection(
        samples: pl.LazyFrame,
        *,
        partition: Mapping[str, Any] | None = None,
        subsample: Mapping[str, Any] | None = None,
) -> pl.LazyFrame:
    """
    Apply split/partition selection first, then deterministic subsampling.

    The split defines the population. The subsample then chooses from that
    population. Reversing the order changes phase membership semantics.
    """

    if partition_kwargs := _as_kwargs(partition):
        samples = hash_range(samples, **partition_kwargs)

    if subsample_kwargs := _as_kwargs(subsample):
        samples = hash_sample(samples, **subsample_kwargs)

    return samples


def shard_by_row_index(
        samples: pl.LazyFrame,
        *,
        shard_id: int,
        num_shards: int,
) -> pl.LazyFrame:
    """
    Split an already-selected stream into DataLoader-worker row shards.

    Apply this after split/subsample and before joining heavy lookup payloads,
    so each worker joins only the rows it will actually emit.
    """

    shard_id = int(shard_id)
    num_shards = int(num_shards)

    Require(num_shards >= 1) | ValueError(f"{num_shards = !r} must be positive")
    Require(0 <= shard_id < num_shards) | ValueError(f"invalid shard {shard_id} of {num_shards}")

    if num_shards == 1:
        return samples

    sample_columns = _schema_names(samples)
    _require_private_columns_available(sample_columns, (SOURCE_INDEX_COL,))

    return (
        samples
        .with_row_index(SOURCE_INDEX_COL)
        .filter((pl.col(SOURCE_INDEX_COL) % num_shards) == shard_id)
        .drop(SOURCE_INDEX_COL)
    )


def shard_for_current_worker(rows: pl.LazyFrame) -> pl.LazyFrame:
    """
    Give each PyTorch IterableDataset worker a disjoint row-index shard.

    Shard after split/subsample membership is fixed. Shard before the
    PreparedMol join so each worker avoids joining payloads for rows owned
    by other workers.
    """

    worker = get_worker_info()

    if worker is None or worker.num_workers <= 1:
        return rows

    return shard_by_row_index(
        rows,
        shard_id=worker.id,
        num_shards=worker.num_workers,
    )


def lazy_join_by_key(
        samples: pl.LazyFrame,
        *,
        lookup: pl.LazyFrame,
        sample_key_col: str,
        lookup_key_col: str,
        payload_columns: str | Sequence[str],
        dst_field: str,
        allow_missing: bool = False,
        validate_lookup_keys: bool = False,
        preserve_sample_order: bool = True,
        assume_sorted: bool = False,
) -> pl.LazyFrame:
    """
    Return `samples` enriched with one nullable lookup payload struct.

    This is the hot path: project lookup columns, left-join them to the selected
    source rows, pack lookup columns into `dst_field`, and drop temporary
    columns. It does not run Python validators inside the lazy plan.

    `allow_missing` is accepted for config symmetry. The lazy plan always
    represents missing matches as `None`; strictness is enforced by
    `validate_lookup_join_contract(..., allow_missing=False)` before iteration.
    """

    del allow_missing

    payload_columns = _as_column_tuple(payload_columns)
    sample_columns = _schema_names(samples)
    lookup_columns = _schema_names(lookup)

    Require(payload_columns != ()) | ValueError("payload_columns must contain at least one column")
    Require(len(set(payload_columns)) == len(payload_columns)) | ValueError(f"duplicate {payload_columns = !r}")
    Require(lookup_key_col not in payload_columns) | ValueError("lookup_key_col must not also be a payload column")
    Require(dst_field not in sample_columns) | ValueError(f"{dst_field = !r} already exists in samples")

    _require_columns(sample_columns, owner="samples", columns=(sample_key_col,))
    _require_columns(lookup_columns, owner="lookup", columns=(lookup_key_col, *payload_columns))

    lookup_payload_by_name = {
        payload_column: _lookup_col(payload_column)
        for payload_column in payload_columns
    }
    private_payload_columns = tuple(lookup_payload_by_name.values())

    _require_private_columns_available(
        sample_columns,
        (LOOKUP_KEY_COL, LOOKUP_MATCHED_COL, *private_payload_columns),
    )

    # Rename lookup-owned columns before joining. The final struct uses public
    # payload names, while intermediate columns stay collision-safe.
    projected_lookup = lookup.select(
        pl.col(lookup_key_col).alias(LOOKUP_KEY_COL),
        pl.lit(True).alias(LOOKUP_MATCHED_COL),
        *(
            pl.col(payload_column).alias(private_payload_column)
            for payload_column, private_payload_column in lookup_payload_by_name.items()
        ),
    )

    if assume_sorted:
        samples = samples.set_sorted(sample_key_col)
        projected_lookup = projected_lookup.set_sorted(LOOKUP_KEY_COL)

    joined = samples.join(
        projected_lookup,
        left_on=sample_key_col,
        right_on=LOOKUP_KEY_COL,
        how="left",
        validate="m:1" if validate_lookup_keys else "m:m",
        coalesce=False,
        maintain_order="left" if preserve_sample_order else "none",
    )

    payload_expr = (
        pl.when(pl.col(LOOKUP_MATCHED_COL).is_null())
        .then(None)
        .otherwise(
            pl.struct(
                [
                    pl.col(private_payload_column).alias(payload_column)
                    for payload_column, private_payload_column in lookup_payload_by_name.items()
                ],
            ),
        )
        .alias(dst_field)
    )

    return (
        joined
        .with_columns(payload_expr)
        .drop(LOOKUP_KEY_COL, LOOKUP_MATCHED_COL, *private_payload_columns)
    )


def duplicate_lookup_keys(
        lookup: pl.LazyFrame,
        *,
        lookup_key_col: str,
        max_examples: int = 20,
) -> pl.LazyFrame:
    """Return up to `max_examples` lookup keys that are not unique."""

    Require(max_examples >= 1) | ValueError(f"{max_examples = !r} must be positive")
    _require_columns(_schema_names(lookup), owner="lookup", columns=(lookup_key_col,))

    return (
        lookup
        .select(lookup_key_col)
        .group_by(lookup_key_col)
        .agg(pl.len().alias(LOOKUP_COUNT_COL))
        .filter(pl.col(LOOKUP_COUNT_COL) > 1)
        .head(max_examples)
    )


def missing_lookup_keys(
        samples: pl.LazyFrame,
        *,
        lookup: pl.LazyFrame,
        sample_key_col: str,
        lookup_key_col: str,
        max_examples: int = 20,
) -> pl.LazyFrame:
    """Return up to `max_examples` selected source keys with no lookup row."""

    Require(max_examples >= 1) | ValueError(f"{max_examples = !r} must be positive")
    _require_columns(_schema_names(samples), owner="samples", columns=(sample_key_col,))
    _require_columns(_schema_names(lookup), owner="lookup", columns=(lookup_key_col,))

    lookup_keys = lookup.select(pl.col(lookup_key_col).alias(LOOKUP_KEY_COL)).unique()

    return (
        samples
        .select(sample_key_col)
        .join(
            lookup_keys,
            left_on=sample_key_col,
            right_on=LOOKUP_KEY_COL,
            how="anti",  # Keep source keys absent from the lookup; this finds missing matches.
            maintain_order="left",
        )
        .head(max_examples)
    )


def null_lookup_payload_rows(
        lookup: pl.LazyFrame,
        *,
        lookup_key_col: str,
        payload_columns: str | Sequence[str],
        samples: pl.LazyFrame | None = None,
        sample_key_col: str | None = None,
        max_examples: int = 20,
) -> pl.LazyFrame:
    """
    Return lookup rows whose required payload fields are null.

    If `samples` is provided, inspect only lookup rows referenced by the selected
    source plan. That keeps validation scoped to the dataset being iterated.
    """

    payload_columns = _as_column_tuple(payload_columns)

    Require(max_examples >= 1) | ValueError(f"{max_examples = !r} must be positive")
    Require(payload_columns != ()) | ValueError("payload_columns must contain at least one column")
    Require((samples is None) == (sample_key_col is None)) | ValueError("samples and sample_key_col must be provided together")
    _require_columns(_schema_names(lookup), owner="lookup", columns=(lookup_key_col, *payload_columns))

    candidate_lookup = lookup

    if samples is not None:
        _require_columns(_schema_names(samples), owner="samples", columns=(sample_key_col,))
        sample_keys = samples.select(pl.col(sample_key_col).alias(LOOKUP_KEY_COL)).unique()
        candidate_lookup = candidate_lookup.join(
            sample_keys,
            left_on=lookup_key_col,
            right_on=LOOKUP_KEY_COL,
            how="semi",  # Keep only lookup rows referenced by the selected source keys.
        )

    null_payload = pl.any_horizontal([pl.col(column).is_null() for column in payload_columns])

    return (
        candidate_lookup
        .select(lookup_key_col, *payload_columns)
        .filter(null_payload)
        .head(max_examples)
    )


def validate_lookup_join_contract(
        samples: pl.LazyFrame,
        *,
        lookup: pl.LazyFrame,
        sample_key_col: str,
        lookup_key_col: str,
        payload_columns: str | Sequence[str] | None = None,
        allow_missing: bool = False,
        validate_payload_not_null: bool = True,
        max_examples: int = 20,
        engine: str = "auto",
) -> None:
    """
    Eagerly validate lookup correctness before the hot iterator runs.

    This is where strictness belongs. After this succeeds, the iterator can use
    the pure lazy join path without per-chunk Python validation.
    """

    duplicates = duplicate_lookup_keys(
        lookup,
        lookup_key_col=lookup_key_col,
        max_examples=max_examples,
    ).collect(engine=engine)

    if duplicates.height:
        raise DuplicateLookupKeyError(
            "lookup key is not unique; "
            f"lookup_key_col={lookup_key_col!r}, examples={duplicates.to_dicts()!r}",
        )

    if not allow_missing:
        missing = missing_lookup_keys(
            samples,
            lookup=lookup,
            sample_key_col=sample_key_col,
            lookup_key_col=lookup_key_col,
            max_examples=max_examples,
        ).collect(engine=engine)

        if missing.height:
            raise MissingLookupKeyError(
                "strict lookup join has source keys without lookup rows; "
                f"sample_key_col={sample_key_col!r}, lookup_key_col={lookup_key_col!r}, "
                f"examples={missing.to_dicts()!r}",
            )

    if payload_columns is not None and validate_payload_not_null:
        null_payloads = null_lookup_payload_rows(
            lookup,
            lookup_key_col=lookup_key_col,
            payload_columns=payload_columns,
            samples=samples,
            sample_key_col=sample_key_col,
            max_examples=max_examples,
        ).collect(engine=engine)

        if null_payloads.height:
            raise NullLookupPayloadError(
                "matched lookup rows have null required payload fields; "
                f"examples={null_payloads.to_dicts()!r}",
            )
