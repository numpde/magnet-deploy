"""
Batch collation for graph, preprocessed NMR, and optional GRIMACE supervision.

Dataset transforms own deterministic sample enrichment. The collator owns
stochastic spectrum selection, data-quality policy enforcement, padding, and
conversion to torch tensors.
"""

from __future__ import annotations

from typing import Iterable, NamedTuple

import numpy as np
import torch
from torch_geometric.data import Batch, Data

from magnet.stairway.e_01_jvae_nmrexp.data.transform_preprocess_mol import PreprocessedMol
from magnet.stairway.e_01_jvae_nmrexp.data.transform_preprocess_nmr import (
    NMR_FEATURE_NAMES,
    PreprocessedNmr,
    PreprocessedNmrEntry,
)
from magnet.stairway.e_01_jvae_nmrexp.dataloader.batch_contract import BatchContract
from magnet.utils import timing
from magnet.utils.misc import Require

# `kernprof -l` injects a global `profile` decorator. Keep a no-op fallback so
# this module can be imported normally outside line-profiling runs.
try:
    profile  # type: ignore[name-defined]
except NameError:  # pragma: no cover
    def profile(fn):  # type: ignore[no-redef]
        return fn


def _mol_to_pyg_data(mol: PreprocessedMol) -> Data:
    graph = mol.graph

    if __debug__:
        Require(set(graph) == { "x", "edge_index", "edge_attr", "atom_z" }) | KeyError

        Require(graph["x"].dtype == np.float16) | TypeError
        Require(graph["edge_index"].dtype == np.int16) | TypeError
        Require(graph["edge_attr"].dtype == np.float16) | TypeError
        Require(graph["atom_z"].dtype == np.int16) | TypeError

    # Pre-memo graph payloads are compact. The collator is the first PyG/model
    # boundary, so each field widens to the dtype required by its consumer.
    return Data(
        # Node features feed ordinary `nn.Linear` projections. Keep the model
        # boundary fp32; AMP can still choose lower-precision GPU kernels later.
        x=torch.from_numpy(graph["x"]).to(dtype=torch.float32),

        # PyG message-passing kernels treat `edge_index` as tensor indices.
        # PyTorch indexing/scatter convention is int64 (`torch.long`).
        edge_index=torch.from_numpy(graph["edge_index"]).to(dtype=torch.long),

        # Edge features feed the GNN edge projection, same precision boundary as
        # node features.
        edge_attr=torch.from_numpy(graph["edge_attr"]).to(dtype=torch.float32),

        # Atom-Z filtering indexes a module buffer with `batch.atom_z`; index
        # tensors need to be int64.
        atom_z=torch.from_numpy(graph["atom_z"]).to(dtype=torch.long),
    )


def _collate_graph(mols: list[PreprocessedMol]) -> Batch:
    """Build the graph view for the same rows kept by the collator."""

    return Batch.from_data_list([_mol_to_pyg_data(mol) for mol in mols])


class _NmrPolicy(NamedTuple):
    """Batch-local missing-data policy resolved from config."""

    default_missing_mhz: float | None
    default_missing_integral: float | None
    missing_mhz_policy: str
    missing_integral_policy: str
    missing_shift_policy: str


class _SelectedNmrDecision(NamedTuple):
    """Outcome of applying spectra selection and missing-data policy to one row."""

    keep_sample: bool
    mask_nmr: bool
    counter_key: str | None = None


def _select_spectra(nmr: PreprocessedNmr, *, spectra_policy: dict[int, float], rng) -> list[PreprocessedNmrEntry]:
    """Choose the per-nucleus spectra that will condition this training sample."""

    selected: list[PreprocessedNmrEntry] = []

    for (nuc_id, include_proba) in spectra_policy.items():
        if include_proba <= 0:
            continue

        if nuc_id not in nmr.entries_by_nuc_id:
            continue

        if 0 < include_proba < 1:
            if rng is None:
                raise ValueError(f"spectra_policy '{include_proba = }' requires non-null rng.")

            if rng.random() >= include_proba:
                continue

        options = nmr.entries_by_nuc_id[nuc_id]
        chosen = options[0] if (rng is None or len(options) == 1) else rng.choice(options)

        selected.append(chosen)

    return selected


def _selected_has_missing_shift(selected: Iterable[PreprocessedNmrEntry]) -> bool:
    return any(entry.has_missing_shift for entry in selected)


def _selected_has_missing_mhz(selected: Iterable[PreprocessedNmrEntry]) -> bool:
    return any(entry.has_missing_mhz for entry in selected)


def _selected_nmr_decision(
        selected: list[PreprocessedNmrEntry],
        *,
        policy: _NmrPolicy,
        sample_idx: int,
) -> _SelectedNmrDecision:
    """Decide whether a selected NMR view is usable under the batch policy."""

    if not selected:
        return _SelectedNmrDecision(keep_sample=False, mask_nmr=False)

    if _selected_has_missing_mhz(selected):
        match policy.missing_mhz_policy:
            case BatchContract.MISSING_MHZ_POLICY_RAISE:
                raise ValueError(f"Missing nmr_frequency_mhz in selected spectrum (sample_idx={sample_idx}).")
            case BatchContract.MISSING_MHZ_POLICY_DROP_SAMPLE:
                return _SelectedNmrDecision(
                    keep_sample=False,
                    mask_nmr=False,
                    counter_key=BatchContract.BATCH_COUNTER_N_DROPPED_MISSING_MHZ,
                )
            case BatchContract.MISSING_MHZ_POLICY_IMPUTE:
                pass
            case _:
                raise AssertionError(policy.missing_mhz_policy)

    if _selected_has_missing_shift(selected):
        match policy.missing_shift_policy:
            case BatchContract.MISSING_SHIFT_POLICY_RAISE:
                raise ValueError(f"Missing shift values in selected spectrum (sample_idx={sample_idx}).")
            case BatchContract.MISSING_SHIFT_POLICY_DROP_SAMPLE:
                return _SelectedNmrDecision(
                    keep_sample=False,
                    mask_nmr=False,
                    counter_key=BatchContract.BATCH_COUNTER_N_DROPPED_MISSING_SHIFT,
                )
            case BatchContract.MISSING_SHIFT_POLICY_MASK_SAMPLE:
                return _SelectedNmrDecision(keep_sample=True, mask_nmr=True)
            case _:
                raise AssertionError(policy.missing_shift_policy)

    return _SelectedNmrDecision(keep_sample=True, mask_nmr=False)


def _validate_policy(name: str, value: str, allowed: tuple[str, ...]) -> None:
    if value not in allowed:
        expected = ", ".join(repr(policy) for policy in allowed)
        raise ValueError(f"Unsupported {name}={value!r} (expected one of: {expected}).")


def _validate_spectra_policy(policy: dict[int, float]) -> None:
    assert policy

    for (nuc_id, include_proba) in policy.items():
        assert isinstance(nuc_id, int), nuc_id
        if not 0 <= include_proba <= 1:
            raise ValueError(f"Unsupported spectra_policy value: {include_proba} (expected 0..1).")


def _validate_model_nuc_id_by_source_id(model_nuc_id_by_source_id: dict[int, int], spectra_policy: dict[int, float]) -> None:
    Require(model_nuc_id_by_source_id.keys() == spectra_policy.keys()) | ValueError(
        f"{model_nuc_id_by_source_id.keys()=} {spectra_policy.keys()=}",
    )

    for (source_nuc_id, model_nuc_id) in model_nuc_id_by_source_id.items():
        Require(type(source_nuc_id) is int) | TypeError
        Require(type(model_nuc_id) is int) | TypeError
        Require(model_nuc_id >= 0) | ValueError(f"{model_nuc_id=}")


def _validate_imputation_contract(
        *,
        policy_name: str,
        policy: str,
        impute_policy: str,
        default_name: str,
        default_value: float | None,
) -> None:
    if policy == impute_policy:
        if default_value is None:
            raise ValueError(f"{policy_name}={impute_policy!r} requires non-null {default_name}.")
    elif default_value is not None:
        raise ValueError(f"{default_name} is only valid when {policy_name}={impute_policy!r}.")


def _collate_grimace(
        samples: list[dict],
        *,
        trigger_token_id: int,
        eos_token_id: int,
        pad_token_id: int,
        add_bos: bool,
        add_eos: bool,
) -> dict:
    """
    Collate native GRIMACE walks into LM inputs and sparse supervision.

    BOS/EOS live at this LM boundary, not in `grimace["tokens"]`. Capped
    prefixes are non-terminal, so they train the legal emitted prefix without
    claiming EOS is legal at the cap. If BOS is disabled, the first emitted
    token has no left context and is not sparsely supervised.
    """

    B = len(samples)
    tok_np = []
    choice_ids_np = []
    choice_counts_np = []
    choice_probs_np = []
    is_terminal_np = np.empty((B,), dtype=np.bool_)

    for (b, sample) in enumerate(samples):
        grimace = sample["grimace"]
        tokens = grimace["tokens"].astype(BatchContract.GRIMACE_TOKEN_ID_DTYPE, copy=False)
        choice_ids = grimace["choice_ids"].astype(BatchContract.GRIMACE_TOKEN_ID_DTYPE, copy=False)
        choice_counts = grimace["choice_counts"].astype(BatchContract.GRIMACE_COUNT_DTYPE, copy=False)
        choice_probs = grimace["choice_probs"].astype(BatchContract.GRIMACE_PROB_DTYPE, copy=False)
        is_terminal = bool(grimace["is_terminal"])

        assert tokens.ndim == 1
        assert choice_ids.ndim == 1
        assert choice_counts.ndim == 1
        assert choice_probs.ndim == 1
        assert tokens.size > 0, "Empty GRIMACE tokens."
        assert choice_counts.size == tokens.size
        assert choice_ids.size == int(choice_counts.sum(initial=0))
        assert choice_probs.size == choice_ids.size

        tok_np.append(tokens)
        choice_ids_np.append(choice_ids)
        choice_counts_np.append(choice_counts)
        choice_probs_np.append(choice_probs)
        is_terminal_np[b] = is_terminal

        starts = np.cumsum(choice_counts, dtype=BatchContract.GRIMACE_COUNT_DTYPE) - choice_counts
        for (token_id, start, n_choices) in zip(tokens, starts, choice_counts, strict=True):
            assert n_choices > 0
            assert int(token_id) in choice_ids[int(start):int(start + n_choices)]
            prefix_probs = choice_probs[int(start):int(start + n_choices)]
            assert np.all(prefix_probs >= 0.0)
            assert np.isclose(float(prefix_probs.sum(dtype=np.float32)), 1.0, rtol=0.0, atol=5e-3)

    tlen = np.fromiter((t.size for t in tok_np), dtype=BatchContract.GRIMACE_COUNT_DTYPE, count=B)
    bos_width = int(add_bos)
    eos_mask_np = is_terminal_np & bool(add_eos)
    lengths_np = (tlen + bos_width + eos_mask_np.astype(BatchContract.GRIMACE_COUNT_DTYPE)).astype(
        BatchContract.GRIMACE_COUNT_DTYPE,
        copy=False,
    )
    T = int(lengths_np.max(initial=0))

    input_ids_np = np.full((B, T), int(pad_token_id), dtype=np.int64)

    if add_bos:
        input_ids_np[:, 0] = int(trigger_token_id)

    for (b, t) in enumerate(tok_np):
        if n := int(t.size):
            input_ids_np[b, bos_width:bos_width + n] = t

    if eos_mask_np.any():
        eos_pos = (bos_width + tlen[eos_mask_np]).astype(np.intp, copy=False)
        input_ids_np[np.where(eos_mask_np)[0].astype(np.intp, copy=False), eos_pos] = int(eos_token_id)

    attention_mask_np = (np.arange(T, dtype=BatchContract.GRIMACE_COUNT_DTYPE)[None, :] < lengths_np[:, None])
    has_padding = bool(np.any(lengths_np != T))

    labels_np = input_ids_np.copy()
    labels_np[~attention_mask_np] = -100

    # Sparse KL reads logits at `pos_idx - 1`, so `pos_idx` names the target
    # token's input position. BOS gives the first emitted token a left-context
    # logit; without BOS, that first native target is intentionally skipped.
    n_choice_targets = np.fromiter(
        (
            int(counts.sum(initial=0)) if add_bos else int(counts[1:].sum(initial=0))
            for counts in choice_counts_np
        ),
        dtype=BatchContract.GRIMACE_COUNT_DTYPE,
        count=B,
    )
    counts = (n_choice_targets + eos_mask_np.astype(BatchContract.GRIMACE_COUNT_DTYPE)).astype(
        BatchContract.GRIMACE_COUNT_DTYPE,
        copy=False,
    )
    N = int(counts.sum(initial=0))
    assert N > 0, "No GRIMACE sparse targets."

    batch_idx_np = np.repeat(np.arange(B, dtype=BatchContract.GRIMACE_INDEX_DTYPE), counts)
    pos_idx_np = np.empty((N,), dtype=BatchContract.GRIMACE_INDEX_DTYPE)
    tok_idx_np = np.empty((N,), dtype=BatchContract.GRIMACE_TOKEN_ID_DTYPE)
    probs_np = np.empty((N,), dtype=BatchContract.GRIMACE_PROB_DTYPE)

    cursor = 0

    for (b, (sample_choice_ids, sample_choice_counts, sample_choice_probs, has_eos)) in enumerate(
            zip(
                choice_ids_np,
                choice_counts_np,
                choice_probs_np,
                eos_mask_np,
                strict=True,
            ),
    ):
        if not add_bos:
            first_count = int(sample_choice_counts[0])
            sample_choice_ids = sample_choice_ids[first_count:]
            sample_choice_probs = sample_choice_probs[first_count:]
            sample_choice_counts = sample_choice_counts[1:]

        n_sup = int(sample_choice_ids.size)
        dst = slice(cursor, cursor + n_sup)

        pos_idx_np[dst] = np.repeat(
            np.arange(
                1,
                1 + sample_choice_counts.size,
                dtype=BatchContract.GRIMACE_INDEX_DTYPE,
            ),
            sample_choice_counts,
        )
        tok_idx_np[dst] = sample_choice_ids
        # `choice_probs` is authored by SampleGrimaceTrafo. The collator only
        # shifts BOS/EOS framing; it must not rederive the target law.
        probs_np[dst] = sample_choice_probs
        cursor += n_sup

        if has_eos:
            pos_idx_np[cursor] = BatchContract.GRIMACE_INDEX_DTYPE(bos_width + tlen[b])
            tok_idx_np[cursor] = BatchContract.GRIMACE_TOKEN_ID_DTYPE(eos_token_id)
            probs_np[cursor] = BatchContract.GRIMACE_PROB_DTYPE(1.0)
            cursor += 1

    assert cursor == N

    return {
        "alt_smiles_sup": {
            "batch_idx": torch.from_numpy(batch_idx_np),
            "pos_idx": torch.from_numpy(pos_idx_np),
            "tok_idx": torch.from_numpy(tok_idx_np),
            "probs": torch.from_numpy(probs_np),
        },
        "input_ids": torch.from_numpy(input_ids_np),
        "attention_mask": torch.from_numpy(attention_mask_np),
        "labels": torch.from_numpy(labels_np),
        "lengths": torch.from_numpy(lengths_np),
        "trigger_positions": (
            {
                int(trigger_token_id): torch.stack(
                    [torch.arange(B, dtype=torch.long), torch.zeros((B,), dtype=torch.long)],
                    dim=1,
                ),
            }
            if add_bos
            else { }
        ),
        "has_padding": has_padding,
    }


def _no_grimace_batch() -> dict:
    """
    Publish the decoder-supervision keys without attaching decoder tensors.

    Encoder-only objectives should be able to consume the normal graph/NMR
    batch contract without paying for GRIMACE roots or sampled walks. Keeping
    the keys present makes accidental decoder-term use fail at the objective
    boundary instead of silently training on stale defaults.
    """

    return {
        "alt_smiles_sup": None,
        "input_ids": None,
        "attention_mask": None,
        "labels": None,
        "lengths": None,
        "trigger_positions": { },
        "has_padding": False,
    }


def _nmr_entry_features(
        entry: PreprocessedNmrEntry,
        *,
        policy: _NmrPolicy,
        model_nuc_id_by_source_id: dict[int, int],
        quality_counters: dict[str, int],
) -> dict[str, np.ndarray]:
    features = dict(entry.features)

    # Selection uses source-vocabulary ids. The encoder consumes local ids so
    # the same 1H-only checkpoint can read either HQ rows (`1H -> 0`) or raw
    # nmrexp rows (`1H -> 4`) as model id 0.
    features["nuc_ids"] = np.full_like(features["nuc_ids"], model_nuc_id_by_source_id[int(entry.nuc_id)])

    if entry.n_missing_integral:
        if policy.missing_integral_policy == BatchContract.MISSING_INTEGRAL_POLICY_RAISE:
            raise ValueError("Missing integrals in selected spectrum.")

        quality_counters[BatchContract.BATCH_COUNTER_N_DEFAULTED_MISSING_INTEGRAL] += entry.n_missing_integral
        features["integral"] = np.nan_to_num(features["integral"], nan=float(policy.default_missing_integral))

    if entry.has_missing_mhz:
        if policy.missing_mhz_policy != BatchContract.MISSING_MHZ_POLICY_IMPUTE:
            raise ValueError("Missing nmr_frequency_mhz in selected spectrum.")

        quality_counters[BatchContract.BATCH_COUNTER_N_DEFAULTED_MISSING_MHZ] += entry.peak_count
        features["mhz"] = np.full_like(features["mhz"], float(policy.default_missing_mhz))

    return features


def _collate_nmr(
        entry_lists: list[list[PreprocessedNmrEntry]],
        mask_nmr_sample: list[bool],
        *,
        policy: _NmrPolicy,
        model_nuc_id_by_source_id: dict[int, int],
) -> tuple[dict[str, torch.Tensor], torch.Tensor, dict[str, int]]:
    """Pad selected NMR peaks into dense tensors plus an active-peak mask."""

    quality_counters = BatchContract.zero_batch_quality_counters()
    lengths = [sum(entry.peak_count for entry in entry_list) for entry_list in entry_lists]

    B = len(entry_lists)
    N_peaks = max(lengths) if lengths else 0
    assert N_peaks > 0

    first_features = entry_lists[0][0].features

    nmr_np = {
        name: np.zeros(
            (B, N_peaks, *first_features[name].shape[1:]),
            dtype=first_features[name].dtype,
        )
        for name in NMR_FEATURE_NAMES
    }

    nmr_mask_np = np.zeros((B, N_peaks), dtype=np.bool_)

    for (b, entry_list) in enumerate(entry_lists):
        n = lengths[b]
        nmr_mask_np[b, :n] = True

        feature_parts = { name: [] for name in NMR_FEATURE_NAMES }

        for entry in entry_list:
            entry_features = _nmr_entry_features(
                entry,
                policy=policy,
                model_nuc_id_by_source_id=model_nuc_id_by_source_id,
                quality_counters=quality_counters,
            )

            for name in NMR_FEATURE_NAMES:
                feature_parts[name].append(entry_features[name])

        for name in NMR_FEATURE_NAMES:
            nmr_np[name][b, :n, ...] = np.concatenate(feature_parts[name], axis=0)

    mask_sample = np.asarray(mask_nmr_sample, dtype=np.bool_)

    if mask_sample.any() and (policy.missing_shift_policy == BatchContract.MISSING_SHIFT_POLICY_MASK_SAMPLE):
        mask_idx = np.where(mask_sample)[0]
        quality_counters[BatchContract.BATCH_COUNTER_N_MASKED_SAMPLES] = int(mask_sample.sum())

        # Sample-level masking: keep sample in batch but disable all NMR peaks.
        nmr_mask_np[mask_idx, :] = False

    nmr_batch = { key: torch.from_numpy(value) for (key, value) in nmr_np.items() }

    return nmr_batch, torch.from_numpy(nmr_mask_np), quality_counters


@profile
def collate_fn(
        batch,
        *,
        trigger_token_id: int,
        eos_token_id: int,
        pad_token_id: int,
        add_bos: bool,
        add_eos: bool,
        collate_grimace: bool,
        default_missing_mhz: float | None,
        default_missing_integral: float | None,
        missing_mhz_policy: str,
        missing_integral_policy: str,
        missing_shift_policy: str,
        spectra_selection_policy: dict[int, float],
        model_nuc_id_by_source_id: dict[int, int],
        rng,
):
    """
    Collate graph + NMR samples and, when configured, GRIMACE supervision.

    The collator selects spectra using spectra_policy, concatenates peaks across
    selected spectra, pads dense views, and returns tensors with ragged masks.
    `collate_grimace=False` is an explicit encoder-only data contract.
    """
    # `nominal_size` is the loader's consumed row count. `size` below is the
    # number of rows that survive spectra selection and configured data-quality
    # policies, so the trainer can account for dropped rows explicitly.
    nominal_size = len(batch)

    # Validate policy names and imputation contracts once at the batch boundary.
    # After this point, branches can compare strings directly without repeating
    # "maybe invalid config" checks inside the hot parsing path.
    _validate_policy("missing_shift_policy", missing_shift_policy, BatchContract.MISSING_SHIFT_POLICIES)
    _validate_policy("missing_mhz_policy", missing_mhz_policy, BatchContract.MISSING_MHZ_POLICIES)
    _validate_policy("missing_integral_policy", missing_integral_policy, BatchContract.MISSING_INTEGRAL_POLICIES)
    _validate_spectra_policy(spectra_selection_policy)
    _validate_model_nuc_id_by_source_id(model_nuc_id_by_source_id, spectra_selection_policy)
    _validate_imputation_contract(
        policy_name="missing_mhz_policy",
        policy=missing_mhz_policy,
        impute_policy=BatchContract.MISSING_MHZ_POLICY_IMPUTE,
        default_name="default_missing_mhz",
        default_value=default_missing_mhz,
    )
    _validate_imputation_contract(
        policy_name="missing_integral_policy",
        policy=missing_integral_policy,
        impute_policy=BatchContract.MISSING_INTEGRAL_POLICY_IMPUTE,
        default_name="default_missing_integral",
        default_value=default_missing_integral,
    )

    kept_samples = []
    kept_entries = []
    kept_mask_nmr_sample = []
    quality_counters = BatchContract.zero_batch_quality_counters()
    nmr_policy = _NmrPolicy(
        default_missing_mhz,
        default_missing_integral,
        missing_mhz_policy,
        missing_integral_policy,
        missing_shift_policy,
    )

    # First pass: choose spectra stochastically after memoization, while all
    # deterministic NMR parsing/casting/grouping has already happened upstream.
    with timing.timed("collate.select_spectra"):
        for (sample_idx, sample) in enumerate(batch):
            nmr = sample["preprocessed_nmr"]
            assert nmr is not None

            selected = _select_spectra(nmr, spectra_policy=spectra_selection_policy, rng=rng)
            decision = _selected_nmr_decision(selected, policy=nmr_policy, sample_idx=sample_idx)

            if not decision.keep_sample:
                if decision.counter_key is not None:
                    quality_counters[decision.counter_key] += 1
                continue

            kept_samples.append(sample)
            kept_entries.append(selected)
            kept_mask_nmr_sample.append(decision.mask_nmr)

    B = len(kept_samples)
    assert B > 0

    smiles = [s["smiles"] for s in kept_samples]
    mols = []

    for sample in kept_samples:
        mol = sample["preprocessed_mol"]
        assert mol is not None
        mols.append(mol)

    # GRIMACE and NMR are independent views of the same surviving rows. Keep the
    # decoder view explicitly optional so encoder-only objectives can skip the
    # expensive GRIMACE sampling path without changing graph/NMR collation.
    if collate_grimace:
        with timing.timed("collate.grimace"):
            grimace_batch = _collate_grimace(
                kept_samples,
                trigger_token_id=trigger_token_id,
                eos_token_id=eos_token_id,
                pad_token_id=pad_token_id,
                add_bos=add_bos,
                add_eos=add_eos,
            )
    else:
        grimace_batch = _no_grimace_batch()

    with timing.timed("collate.nmr"):
        nmr_batch, nmr_mask, nmr_quality_counters = _collate_nmr(
            kept_entries,
            kept_mask_nmr_sample,
            policy=nmr_policy,
            model_nuc_id_by_source_id=model_nuc_id_by_source_id,
        )

    with timing.timed("collate.graph"):
        pyg_data = _collate_graph(mols)

    # Some counters are known during sample selection, while others are only
    # visible while parsing individual peaks. Add them after both passes so the
    # final batch reports the total data-quality effects of collation.
    with timing.timed("collate.finalize"):
        quality_counters = {
            key: quality_counters[key] + nmr_quality_counters[key]
            for key in quality_counters
        }

        # Final public batch shape: trainer accounting fields first, row
        # identity and NMR tensors next, then quality counters and optional
        # GRIMACE decoder/supervision tensors.
        batch = {
            # Needed by `step_fn`/Trainer for weighted metric accounting.
            "size": B,
            # Needed by Trainer progress accounting when raw rows are dropped during collation.
            "nominal_size": nominal_size,
            # NMR encoder inputs.
            "nmr": nmr_batch,
            # Needed by the NMR encoder to ignore padded peak rows.
            "nmr_mask": nmr_mask,
            # Graph encoder inputs for the same surviving row order as NMR/GRIMACE.
            "pyg_data": pyg_data,
            # Formula view of the same atom rows.
            # Keys intentionally match PyG: `atom_z` is the atomic number per
            # row, and `batch` maps each atom row to its sample.
            # This training collator derives the view from `pyg_data`;
            # NMR+formula inference should publish the same `{atom_z, batch}`
            # contract from formula metadata, without graph edges or graph atom
            # order.
            "atom_formula": {
                "atom_z": pyg_data.atom_z,
                "batch": pyg_data.batch,
            },
            # Kept for probes and run artifacts.
            "smiles": smiles,
            # NMR parser/data-quality counters.
            **quality_counters,
            # Optional GRIMACE decoder inputs and sparse token supervision.
            **grimace_batch,
        }

    timing.count("collate.batches")
    timing.count("collate.nominal_samples", nominal_size)
    timing.count("collate.samples", B)

    return batch
