"""Latent-side building blocks for decoder cross-attention conditioning.

The decoder token tower consumes one K/V table per decoder layer. This module
keeps the conditioning path explicit:

source tensor -> initial slots `[B, S, W]` -> layer slots -> K/V `[B, H, S, D]`.

Slotizers and layer-slot producers stay row-major because `S` is the latent
memory row axis configured by the experiment. Only `LatentKVAdapter` changes
layout: it is the decoder-attention boundary where slots become head-major
K/V tensors.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import torch
from torch import Tensor, nn

from magnet.stairway.e_01_jvae_nmrexp.model.transformer import (
    ProjectedSDPA,
    RMSNormSDPASwiGLUBlock,
    RMSNormSDPASwiGLUConfig,
)
from magnet.utils.misc import Require, is_positive_int, unlist1
from magnet.utils.shape import R as ℝ
from magnet.utils.torch import RMSNormFp32


# =============================================================================
# Slotizers
# =============================================================================
# A slotizer is the first local decision: it says how one source tensor becomes
# the initial decoder slot table. The output is always `[B, S, W]`,
# independent of whether the source is a pooled vector or row sequence.

class Slotizer(nn.Module):
    """Abstract contract: one source tensor in, decoder slots `[B, S, W]` out."""

    def __init__(self, *, n_out_slots: int, out_slot_dim: int) -> None:
        super().__init__()

        Require(is_positive_int(n_out_slots)) | ValueError
        Require(is_positive_int(out_slot_dim)) | ValueError

        self.n_out_slots = n_out_slots
        self.out_slot_dim = out_slot_dim

    def forward(self, source: Tensor) -> Tensor:
        raise NotImplementedError


class LinearSlotizer(Slotizer):
    """
    Slotize one pooled conditioning vector with a single affine map.

    Input: `source [B, input_dim]`.
    Output: `out_slots [B, S, W]`.
    """

    def __init__(
            self,
            *,
            input_dim: int,
            n_out_slots: int,
            out_slot_dim: int,
            with_bias: bool,
    ) -> None:
        super().__init__(n_out_slots=n_out_slots, out_slot_dim=out_slot_dim)

        Require(is_positive_int(input_dim)) | ValueError
        Require(type(with_bias) is bool) | TypeError

        self.input_dim = input_dim
        self.proj = nn.Linear(input_dim, n_out_slots * out_slot_dim, bias=with_bias)

    def forward(self, source: Tensor) -> Tensor:
        if __debug__:
            source << ℝ[:, self.input_dim]

        return self.proj(source).reshape(source.shape[0], self.n_out_slots, self.out_slot_dim)


class SequenceSlotizer(Slotizer):
    """
    Read a row-structured source into a fixed number of output slots.

    Input: `source [B, N, input_dim]`, where `N` is the source row axis.
    Output: `out_slots [B, S, W]`, where learned queries define `S`.
    """

    def __init__(
            self,
            *,
            input_dim: int,
            n_out_slots: int,
            out_slot_dim: int,
            num_heads: int,
            dropout: float,
            with_bias: bool,
    ) -> None:
        super().__init__(n_out_slots=n_out_slots, out_slot_dim=out_slot_dim)

        Require(is_positive_int(input_dim)) | ValueError
        Require(is_positive_int(num_heads)) | ValueError
        Require(out_slot_dim % num_heads == 0) | ValueError
        Require(type(dropout) in (float, int)) | TypeError
        Require(0.0 <= dropout < 1.0) | ValueError
        Require(type(with_bias) is bool) | TypeError

        self.input_dim = input_dim
        self.source_projection = nn.Linear(input_dim, out_slot_dim, bias=with_bias)
        self.out_queries = nn.Parameter(torch.empty(n_out_slots, out_slot_dim))

        self.attn = ProjectedSDPA(
            hidden_dim=out_slot_dim,
            num_query_heads=num_heads,
            num_kv_heads=num_heads,
            dropout=dropout,
            with_bias=with_bias,
        )

        # Output slots should start as distinct queries; ordinary Linear
        # layers keep PyTorch defaults unless we have a stronger reason.
        nn.init.orthogonal_(self.out_queries)

    def forward(self, source: Tensor) -> Tensor:
        if __debug__:
            source << ℝ[:, :, self.input_dim]

        source = self.source_projection(source)

        query = self.out_queries.unsqueeze(0).expand(
            source.shape[0],
            self.n_out_slots,
            self.out_slot_dim,
        )

        # Learned slot queries read every source row supplied by the caller.
        # Upstream source construction owns which rows belong in this latent path.
        out_slots = self.attn(
            query=query,
            key=source,
            value=source,
        )

        # Keep each learned query as the slot identity; attention adds source
        # content without letting identical source rows erase slot distinction.
        return query + out_slots


# =============================================================================
# Layer-slot producers
# =============================================================================
# A layer-slot producer owns layer alignment. It receives initial slots
# `[B, S, W]` and returns `L` slot tables, one for each decoder block. It
# preserves the slot axis `S`; layer alignment changes when slots are exposed,
# not how many slots exist.

class LayerSlotsProducer(nn.Module):
    """Map `initial_slots [B, S, W]` to `slots_by_layer[ell] [B, S, W]`."""

    def __init__(self, *, num_layers: int) -> None:
        super().__init__()

        Require(is_positive_int(num_layers)) | ValueError

        self.num_layers = num_layers

    def forward(self, initial_slots: Tensor) -> list[Tensor]:
        raise NotImplementedError


class BroadcastLayerSlots(LayerSlotsProducer):
    """
    Reuse one slot table at every decoder layer.

    Input: `initial_slots [B, S, W]`.
    Output: `slots_by_layer`, length `num_layers`, each `[B, S, W]` with the same `S`.
    """

    def forward(self, initial_slots: Tensor) -> list[Tensor]:
        if __debug__:
            initial_slots << ℝ[:, :, :]

        return [initial_slots for _ in range(self.num_layers)]


class TransformerLayerSlots(LayerSlotsProducer):
    """
    Refine slots with a transformer tower aligned to decoder layers.

    Input: `initial_slots [B, S, W]`.
    Output: `slots_by_layer`, length `num_layers`, where `slots_by_layer[ell]` is the slot
    table after transformer layer `ell`, still with shape `[B, S, W]`.
    """

    def __init__(
            self,
            *,
            num_layers: int,
            slot_dim: int,
            num_heads: int,
            num_kv_heads: int,
            ffn_dim: int,
            dropout: float,
            ffn_type: str,
            with_bias: bool,
    ) -> None:
        super().__init__(num_layers=num_layers)

        Require(ffn_type == "swiglu") | ValueError(f"{ffn_type=}")

        # ModuleList registers the layers while keeping intermediate outputs
        # explicit; the producer returns one slot table per decoder layer.
        self.layers = nn.ModuleList(
            [
                RMSNormSDPASwiGLUBlock(
                    RMSNormSDPASwiGLUConfig(
                        hidden_dim=slot_dim,
                        num_query_heads=num_heads,
                        num_kv_heads=num_kv_heads,
                        ffn_dim=ffn_dim,
                        dropout=dropout,
                        with_bias=with_bias,
                    ),
                )
                for _ in range(num_layers)
            ],
        )

    def forward(self, initial_slots: Tensor) -> list[Tensor]:
        if __debug__:
            initial_slots << ℝ[:, :, self.layers[0].config.hidden_dim]

        slots = initial_slots
        slots_by_layer = []

        for layer in self.layers:
            slots = layer(slots)
            slots_by_layer.append(slots)

        return slots_by_layer


# =============================================================================
# Producer composition
# =============================================================================
# One producer branch handles one already-selected conditioning source.
# Its slotizer creates `initial_slots_i [B, S_i, W]`; its layer-slot producer
# turns those into `slots_by_layer_i[ell] [B, S_i, W]` for ell in `[0, L)`.
# The composite producer is the merger: at each ell, concatenate all branch
# slots along the slot axis, producing `slots_by_layer[ell] [B, sum_i S_i, W]`.

class LatentBranch(nn.Module):
    """
    One named source path through slotization and layer alignment.

    Input: `sources[source_name]`, with shape owned by the slotizer.
    Output: `slots_by_layer`, length `L`, each `[B, S_i, W]`.
    """

    def __init__(
            self,
            *,
            source_name: str,
            slotizer: Slotizer,
            layer_slots_producer: LayerSlotsProducer,
    ) -> None:
        super().__init__()

        Require(type(source_name) is str and bool(source_name)) | ValueError

        self.source_name = source_name
        self.slotizer = slotizer
        self.layer_slots_producer = layer_slots_producer
        self.num_layers = self.layer_slots_producer.num_layers

    def forward(self, sources: Mapping[str, Tensor]) -> list[Tensor]:
        initial_slots = self.slotizer(sources[self.source_name])
        slots_by_layer = self.layer_slots_producer(initial_slots)

        if __debug__:
            Require(len(slots_by_layer) == self.num_layers) | ValueError

            for layer_slots in slots_by_layer:
                Require(layer_slots.shape == initial_slots.shape) | ValueError

        return slots_by_layer


class CompositeLatentBranch(nn.Module):
    """
    Merge named latent branches into one slot stream per decoder layer.

    Input branch `i` returns `[B, S_i, W]` at each decoder layer.

    The composite output keeps layer count and width fixed, and
    concatenates branch slots into `[B, sum_i S_i, W]`.
    """

    def __init__(self, branches: Mapping[str, LatentBranch]) -> None:
        super().__init__()

        Require(bool(branches)) | ValueError

        self.num_layers = unlist1({ branch.num_layers for branch in branches.values() })
        self.branches = nn.ModuleDict(branches)

    def forward(self, sources: Mapping[str, Tensor]) -> list[Tensor]:
        branch_slots_by_layer = [
            branch(sources)
            for branch in self.branches.values()
        ]

        return [
            torch.cat(
                [slots_by_layer[layer_idx] for slots_by_layer in branch_slots_by_layer],
                dim=1,
            )
            for layer_idx in range(self.num_layers)
        ]


# =============================================================================
# Latent K/V adapter
# =============================================================================
# The adapter is the boundary between latent-side state and decoder attention.
# For each decoder layer, it maps `layer_slots [B, S, W]` to K/V tensors
# shaped for cross-attention, with `W = num_kv_heads * head_dim`.

class LatentKVAdapter(nn.Module):
    """
    Adapt layer-indexed slot tables to decoder cross-attention K/V.

    Input: `slots_by_layer`, length `L`, each `[B, S, W]`.
    Output: `kv_by_layer`, length `L`; each item is `(k, v)`, both shaped
    `[B, H_kv, S, D_h]` for decoder cross-attention.

    This is the one place the latent side exposes head-major layout. Upstream
    modules should remain slot-table modules; decoder attention needs the
    split-head K/V representation.
    """

    def __init__(
            self,
            *,
            num_layers: int,
            slot_dim: int,
            num_kv_heads: int,
            head_dim: int,
            do_slot_rmsnorm: bool,
            with_bias: bool,
    ) -> None:
        super().__init__()

        Require(is_positive_int(num_layers)) | ValueError
        Require(is_positive_int(slot_dim)) | ValueError
        Require(is_positive_int(num_kv_heads)) | ValueError
        Require(is_positive_int(head_dim)) | ValueError
        Require(type(do_slot_rmsnorm) is bool) | TypeError
        Require(type(with_bias) is bool) | TypeError
        Require(slot_dim == num_kv_heads * head_dim) | ValueError

        self.num_layers = num_layers
        self.num_kv_heads = num_kv_heads
        self.head_dim = head_dim
        self.slot_dim = slot_dim
        self.slot_norm = RMSNormFp32(slot_dim) if do_slot_rmsnorm else nn.Identity()

        self.to_kv = nn.ModuleList(
            [
                nn.ModuleDict(
                    {
                        t: nn.Linear(slot_dim, slot_dim, bias=with_bias)
                        for t in ("k", "v")
                    },
                )
                for _ in range(self.num_layers)
            ],
        )

    def _to_attention_layout(self, projected: Tensor) -> Tensor:
        if __debug__:
            projected << ℝ[:, :, self.slot_dim]

        (batch_size, n_slots, _) = projected.shape

        # Linear projection is slot-major `[B, S, H_kv * D_h]`; SDPA consumes
        # head-major K/V `[B, H_kv, S, D_h]`.
        return (
            projected
            .reshape(batch_size, n_slots, self.num_kv_heads, self.head_dim)
            .transpose(1, 2)
            .contiguous()
        )

    def _project_layer_kv(self, *, layer_idx: int, layer_slots: Tensor) -> tuple[Tensor, Tensor]:
        if __debug__:
            layer_slots << ℝ[:, :, self.slot_dim]

        # Normalize slot vectors at the decoder boundary; upstream producers
        # can differ, but attention K/V should arrive on a comparable scale.
        layer_slots = self.slot_norm(layer_slots)

        return (
            self._to_attention_layout(self.to_kv[layer_idx]["k"](layer_slots)),
            self._to_attention_layout(self.to_kv[layer_idx]["v"](layer_slots)),
        )

    def forward(self, slots_by_layer: list[Tensor]) -> list[tuple[Tensor, Tensor]]:
        if __debug__:
            Require(len(slots_by_layer) == self.num_layers) | ValueError

        return [
            self._project_layer_kv(layer_idx=layer_idx, layer_slots=layer_slots)
            for (layer_idx, layer_slots) in enumerate(slots_by_layer)
        ]


# =============================================================================
# Latent-side orchestration
# =============================================================================
# The orchestration layer is the decoder-facing API: given the configured
# conditioning sources, run producer composition once and hand the token tower
# layer-aligned K/V tensors.

class LatentSide(nn.Module):
    """
    Decoder-facing wrapper around branch composition and K/V adaptation.

    Input: `sources`, keyed by branch source names.
    Output: list length `L`; item `ell` is `(k, v)` for decoder layer `ell`,
    with both tensors shaped `[B, H_kv, S_total, D_h]`.
    """

    def __init__(
            self,
            *,
            latent_branch: CompositeLatentBranch,
            kv_adapter: LatentKVAdapter,
    ) -> None:
        super().__init__()

        Require(latent_branch.num_layers == kv_adapter.num_layers) | ValueError

        self.latent_branch = latent_branch
        self.adapter = kv_adapter

    def forward(self, sources: Mapping[str, Tensor]) -> list[tuple[Tensor, Tensor]]:
        return self.adapter(self.latent_branch(sources))


# =============================================================================
# Config construction
# =============================================================================
# Latent-side config uses tagged singleton mappings, e.g.
# `slotizer: {sequence: {...}}`. The tag chooses the concrete module; the nested
# payload is passed directly to that module with `**payload`.

def _slotizer_from_config(cfg: Mapping[str, Any]) -> Slotizer:
    (kind, params) = unlist1(cfg.items())

    match kind:
        case "linear":
            return LinearSlotizer(**params)
        case "sequence":
            return SequenceSlotizer(**params)
        case _:
            raise ValueError(f"{kind=}")


def _layer_slots_from_config(cfg: Mapping[str, Any]) -> LayerSlotsProducer:
    (kind, params) = unlist1(cfg.items())

    match kind:
        case "broadcast":
            return BroadcastLayerSlots(**params)
        case "transformer":
            return TransformerLayerSlots(**params)
        case _:
            raise ValueError(f"{kind=}")


def latent_side_from_config(cfg: Mapping[str, Any]) -> LatentSide:
    """Build the decoder latent side from its explicit tagged config block."""

    return LatentSide(
        latent_branch=CompositeLatentBranch(
            {
                name: LatentBranch(
                    source_name=branch_cfg["source_name"],
                    slotizer=_slotizer_from_config(branch_cfg["slotizer"]),
                    layer_slots_producer=_layer_slots_from_config(branch_cfg["layer_slots"]),
                )
                for (name, branch_cfg) in cfg["branches"].items()

                # Hydra merges mapping-valued config key-by-key. Override groups
                # delete inherited branches by setting their entries to null;
                # drop those explicit deletion markers at the construction boundary.
                if branch_cfg
            },
        ),
        kv_adapter=LatentKVAdapter(**cfg["adapter"]),
    )
