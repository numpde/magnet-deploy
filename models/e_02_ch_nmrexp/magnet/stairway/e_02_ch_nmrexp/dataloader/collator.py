"""
Batch collation for graph, preprocessed NMR, and optional GRIMACE supervision.

Dataset transforms own deterministic sample enrichment. The collator owns
source-to-model nucleus remapping, padding, and conversion to torch tensors.
"""

from __future__ import annotations

import numpy as np
import torch

from magnet.stairway.e_02_ch_nmrexp.data.molecule_graph import ATOM_IDENTITY_FIELD_NAMES
from magnet.stairway.e_02_ch_nmrexp.data.molecule_inputs import pyg_batch_from_preprocessed_mols
from magnet.stairway.e_02_ch_nmrexp.data.nmr_schema import NMR_FEATURE_NAMES
from magnet.stairway.e_02_ch_nmrexp.data.transform_preprocess_nmr import PreprocessedNmrEntry
from magnet.stairway.e_02_ch_nmrexp.dataloader.batch_contract import BatchContract
from magnet.utils import timing
from magnet.utils.misc import Require

# `kernprof -l` injects a global `profile` decorator. Keep a no-op fallback so
# this module can be imported normally outside line-profiling runs.
try:
    profile  # type: ignore[name-defined]
except NameError:  # pragma: no cover
    def profile(fn):  # type: ignore[no-redef]
        return fn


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


def _features_with_model_nucleus_id(
        entry: PreprocessedNmrEntry,
        *,
        model_nuc_id_by_source_id: dict[int, int],
) -> dict[str, np.ndarray]:
    features = dict(entry.features)

    # Selection uses source-vocabulary ids. The encoder consumes dense ids in
    # the order declared by `model_nucleus_labels`.
    features["nuc_ids"] = np.full_like(features["nuc_ids"], model_nuc_id_by_source_id[int(entry.nuc_id)])

    return features


def collate_nmr(
        entry_lists: list[tuple[PreprocessedNmrEntry, ...]],
        *,
        model_nuc_id_by_source_id: dict[int, int],
) -> tuple[dict[str, torch.Tensor], torch.Tensor]:
    """Pad selected NMR peaks into dense tensors plus an active-peak mask."""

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
            entry_features = _features_with_model_nucleus_id(
                entry,
                model_nuc_id_by_source_id=model_nuc_id_by_source_id,
            )

            for name in NMR_FEATURE_NAMES:
                feature_parts[name].append(entry_features[name])

        for name in NMR_FEATURE_NAMES:
            nmr_np[name][b, :n, ...] = np.concatenate(feature_parts[name], axis=0)

    nmr_batch = { key: torch.from_numpy(value) for (key, value) in nmr_np.items() }

    return nmr_batch, torch.from_numpy(nmr_mask_np)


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
        model_nuc_id_by_source_id: dict[int, int],
):
    """
    Collate graph + NMR samples and, when configured, GRIMACE supervision.

    The collator concatenates already selected spectra, pads dense views, and
    returns tensors with ragged masks.
    `collate_grimace=False` is an explicit encoder-only data contract.
    """
    nominal_size = len(batch)

    selected_entries = []
    for sample in batch:
        selected = sample["selected_nmr_entries"]
        Require(selected) | AssertionError(
            "every collated row must contain selected NMR source entries",
        )
        selected_entries.append(selected)

    B = nominal_size
    smiles = [sample["smiles"] for sample in batch]
    mols = []

    for sample in batch:
        mol = sample["preprocessed_mol"]
        assert mol is not None
        mols.append(mol)

    # GRIMACE and NMR are independent views of the same surviving rows. Keep the
    # decoder view explicitly optional so encoder-only objectives can skip the
    # expensive GRIMACE sampling path without changing graph/NMR collation.
    if collate_grimace:
        with timing.timed("collate.grimace"):
            grimace_batch = _collate_grimace(
                batch,
                trigger_token_id=trigger_token_id,
                eos_token_id=eos_token_id,
                pad_token_id=pad_token_id,
                add_bos=add_bos,
                add_eos=add_eos,
            )
    else:
        grimace_batch = _no_grimace_batch()

    with timing.timed("collate.nmr"):
        nmr_batch, nmr_mask = collate_nmr(
            selected_entries,
            model_nuc_id_by_source_id=model_nuc_id_by_source_id,
        )

    with timing.timed("collate.graph"):
        pyg_data = pyg_batch_from_preprocessed_mols(mols)

    with timing.timed("collate.finalize"):
        # Final public batch shape: trainer accounting fields first, aligned
        # molecule/NMR views next, then optional GRIMACE supervision.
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
            # Per-row projected graph size for cumulative cohort reductions.
            "graph_node_count": pyg_data.ptr.diff(),
            # Atom inventory for NMR candidate initialization, derived from the
            # aligned graph nodes in this collated batch.
            "atom_inventory": {
                **{
                    name: getattr(pyg_data, name)
                    for name in ATOM_IDENTITY_FIELD_NAMES
                },
                "batch": pyg_data.batch,
            },
            # Kept for probes and run artifacts.
            "smiles": smiles,
            # Optional GRIMACE decoder inputs and sparse token supervision.
            **grimace_batch,
        }

    timing.count("collate.batches")
    timing.count("collate.nominal_samples", nominal_size)
    timing.count("collate.samples", B)

    return batch
