"""
Peak-conditioned atom-candidate translation transformer.

This module sits after the NMR peak encoder. It does not consume raw NMR
collator fields; it consumes a contextual peak checkpoint:

    peak_h:    [B, P, H_peak]
    peak_mask: [B, P] bool, True for real peaks and False for padding

and translates that peak set into fixed candidate node states:

    atom_prototype_h: [B, S, H_hidden]
    node_h:           [B, S, node_dim]

`P` and `S` are semantic row axes, not attention-head axes. The translator
keeps peaks and candidate nodes row-major so masks, formula slots, node
centering, and node objectives all address the same rows. Attention helpers
convert to SDPA's head-major layout only inside the attention call.

Integration contract:

    raw NMR peak tensors -> NMR peak frontend / set transformer -> peak_h
    fixed atom capacity   -> AtomPrototypes                  -> atom_prototype_h
    (peak_h, atom_prototype_h) -> PeakToAtomTranslator       -> node_h

AtomPrototypes owns candidate initialization. PeakToAtomTranslator only
conditions those prototypes on peaks; later matching/loss code owns how
candidates are assigned to target atoms.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
from torch import Tensor, nn

from magnet.stairway.e_01_jvae_nmrexp.model.nodeset import DenseLayout, NodeSet
from magnet.stairway.e_01_jvae_nmrexp.model.transformer import ProjectedSDPA
from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ
from magnet.utils.torch import RMSNormFp32, SwiGLU


def _require_tensor_condition(condition: Tensor, error: Exception) -> None:
    """Enforce a scalar tensor condition without synchronizing CUDA tensors."""

    if condition.is_cuda:
        torch._assert_async(condition)
    else:
        Require(condition) | error


def _require_one_active_token_per_sample(mask: Tensor, *, name: str) -> None:
    """
    Enforce the non-empty attention contract without synchronizing CUDA tensors.

    On CUDA, the async assertion preserves fail-fast behavior without forcing a
    host sync. If it fails, the process should be restarted after the device
    assertion.
    """

    _require_tensor_condition(
        mask.any(dim=1).all(),
        AssertionError(f"{name} requires at least one active token per sample"),
    )


def rmsnorm_no_weight(x: Tensor, eps: float = 1e-6) -> Tensor:
    """Parameter-free RMS normalization; compute RMS stats in fp32."""

    x_fp32 = x.float()
    rms = x_fp32.square().mean(dim=-1, keepdim=True).add(eps).rsqrt()
    return (x_fp32 * rms).to(dtype=x.dtype)


@dataclass(frozen=True)
class AtomPrototypesConfig:
    """
    Formula-conditioned candidate initializer `[B, S, H]` before peak conditioning.

    `formula_order` is explicit because slot order is a modeling choice.
    `random` is the training default: the formula gives atom content, but not a
    graph traversal order. `atomic_number` is deterministic and mainly useful
    for tests or ablations.

    `atom_z_vocab_size` is the chemical atom-Z vocabulary size. Atomic numbers
    are used directly as ids `1..atom_z_vocab_size`; id 0 is internal padding.
    """

    slot_count: int
    hidden_dim: int
    atom_z_vocab_size: int
    atom_z_filter: list[int] | None
    formula_order: str

    def __post_init__(self) -> None:
        Require(is_positive_int(self.slot_count)) | ValueError(f"{self.slot_count=}")
        Require(is_positive_int(self.hidden_dim)) | ValueError(f"{self.hidden_dim=}")
        Require(type(self.atom_z_vocab_size) is int) | TypeError(f"{self.atom_z_vocab_size=}")
        Require(self.atom_z_vocab_size >= 1) | ValueError(f"{self.atom_z_vocab_size=}")
        Require(self.formula_order in {"random", "atomic_number"}) | ValueError(f"{self.formula_order=}")

        if self.atom_z_filter is not None:
            Require(bool(self.atom_z_filter)) | ValueError(f"{self.atom_z_filter=}")

            for atom_z in self.atom_z_filter:
                Require(type(atom_z) is int) | TypeError(f"{atom_z=}")
                Require(1 <= atom_z <= self.atom_z_vocab_size) | ValueError


class AtomPrototypes(nn.Module):
    """
    Build normalized fixed-capacity candidates `[B, S, H]` from atom formula rows.

    The caller supplies packed formula atoms with the same names as PyG:
    `atom_z` is `[N]`, and `batch` maps each atom row to a sample. This module
    inserts them into the fixed slot axis, and leaves unused capacity as
    explicit `atom_z == 0` rows.

    Row order is not inferred from graph construction. It is controlled by
    `formula_order` so stochastic symmetry breaking and deterministic ablations
    are both visible in config.
    """

    def __init__(self, config: AtomPrototypesConfig) -> None:
        super().__init__()

        self.config = config
        # `atom_z == 0` is unused formula capacity, not a chemical element.
        # The atom-Z row itself is fixed at zero by `padding_idx=0`.
        # Unused candidate slots remain trainable through `slot_embedding`
        # below: an empty row has no element identity, but it still has a
        # learnable slot prior before peak conditioning.
        self.atom_z_embedding = nn.Embedding(
            config.atom_z_vocab_size + 1,
            config.hidden_dim,
            padding_idx=0,
        )
        self.slot_embedding = nn.Embedding(config.slot_count, config.hidden_dim)
        self.prototype_norm = RMSNormFp32(config.hidden_dim, eps=1e-6)

        if config.atom_z_filter is None:
            self.atom_z_keep = None
        else:
            atom_z_keep = torch.zeros((config.atom_z_vocab_size + 1,), dtype=torch.bool)
            atom_z_keep[torch.tensor(config.atom_z_filter, dtype=torch.long)] = True
            self.register_buffer("atom_z_keep", atom_z_keep, persistent=False)

    def _formula_slot_atom_z(
            self,
            *,
            atom_z: Tensor,
            batch: Tensor,
            batch_size: int,
    ) -> Tensor:
        """Return fixed-width atom-Z slots `[B, S]`; zero marks unused capacity."""

        Require(is_positive_int(batch_size)) | ValueError(f"{batch_size=}")

        if __debug__:
            atom_z << ℝ[:,]
            batch << ℝ[atom_z.shape[0]]
            Require(atom_z.dtype == torch.long) | TypeError(f"{atom_z.dtype=}")
            Require(batch.dtype == torch.long) | TypeError(f"{batch.dtype=}")
            Require(atom_z.device == self.atom_z_embedding.weight.device) | ValueError
            Require(batch.device == atom_z.device) | ValueError
            _require_tensor_condition((1 <= atom_z).all(), ValueError("formula atom_z must be ≥ 1"))
            _require_tensor_condition(
                (atom_z <= self.config.atom_z_vocab_size).all(),
                ValueError(f"formula atom_z must be <= {self.config.atom_z_vocab_size}"),
            )
            _require_tensor_condition((0 <= batch).all(), ValueError("formula batch must be ≥ 0"))
            _require_tensor_condition((batch < batch_size).all(), ValueError("formula batch out of range"))

        if self.atom_z_keep is not None:
            keep = self.atom_z_keep[atom_z]
            atom_z = atom_z[keep]
            batch = batch[keep]

        match self.config.formula_order:
            case "random":
                # Dense packing expects rows grouped by sample id. This key
                # keeps `batch` primary, while `random_rank` only shuffles rows
                # within the same molecule.
                n = int(atom_z.numel())
                random_rank = torch.randperm(n, device=atom_z.device)
                order = torch.argsort(batch * (n + 1) + random_rank)
            case "atomic_number":
                # Deterministic ablation/test mode: group by molecule, then
                # place formula rows in ascending atomic number.
                order = torch.argsort(batch * self.atom_z_embedding.num_embeddings + atom_z)
            case _:
                raise AssertionError(self.config.formula_order)

        counts = torch.bincount(batch, minlength=batch_size)
        counts = counts[:batch_size]

        if __debug__:
            _require_tensor_condition(
                (counts <= self.config.slot_count).all(),
                AssertionError(f"formula atoms exceed {self.config.slot_count=}"),
            )

        atom_z = atom_z[order]
        batch = batch[order]

        # This is the narrow formula equivalent of dense node packing. Keep it
        # local: PyG's general `to_dense_batch` still has data-dependent helper
        # branches, while here rows are already sorted and the width is fixed.
        sample_start = counts.cumsum(dim=0) - counts
        slot_pos = torch.arange(atom_z.numel(), device=atom_z.device) - sample_start[batch]
        slot_atom_z = atom_z.new_zeros((batch_size, self.config.slot_count))
        slot_atom_z[batch, slot_pos] = atom_z

        return slot_atom_z

    def forward(
            self,
            *,
            atom_z: Tensor,
            batch: Tensor,
            batch_size: int,
    ) -> Tensor:
        slot_atom_z = self._formula_slot_atom_z(
            atom_z=atom_z,
            batch=batch,
            batch_size=batch_size,
        )

        slot_ids = torch.arange(
            self.config.slot_count,
            dtype=torch.long,
            device=slot_atom_z.device,
        )
        slot_ids = slot_ids.unsqueeze(0).expand(batch_size, -1)

        # Formula identity and slot identity are separate signals. For a real
        # atom row, `atom_z_embedding` says "which element"; for every row,
        # including unused capacity where atom_z == 0, `slot_embedding` says
        # "which fixed candidate position".
        return self.prototype_norm(
            self.atom_z_embedding(slot_atom_z)
            + self.slot_embedding(slot_ids)
        )


@dataclass(frozen=True)
class PeakToAtomTranslatorConfig:
    """
    Shape and attention contract for the peak-to-atom translator.

    `peak_dim` is the dimensionality of the checkpoint emitted by the modified
    NMR peak encoder. `hidden_dim` is the prototype/translator width. `node_dim`
    should match the target molecular-GNN width.

    `num_query_heads` is the Q-head count for both attention sites.
    `self_attn_num_kv_heads` applies only to slot self-attention: it is
    strictly between one and `num_query_heads`, so that path uses GQA rather
    than MQA or ordinary MHA. Peak cross-attention uses full K/V heads because
    it has an explicit padding mask.

    Candidate initialization is provided by AtomPrototypes. The
    matching/objective layer decides how unordered candidates align to target
    graph nodes.
    """

    peak_dim: int
    hidden_dim: int
    node_dim: int
    num_query_heads: int
    self_attn_num_kv_heads: int
    num_layers: int

    dropout: float
    do_slot_pre_projection_norm: bool
    do_rmsnorm_per_node: bool

    def __post_init__(self) -> None:
        """Validate the closed config contract once, before modules are built."""

        for name in (
                "peak_dim",
                "hidden_dim",
                "node_dim",
                "num_query_heads",
                "self_attn_num_kv_heads",
        ):
            value = getattr(self, name)
            Require(is_positive_int(value)) | ValueError(f"{name}={value!r}")

        Require(type(self.num_layers) is int and self.num_layers >= 0) | ValueError(f"{self.num_layers=}")
        Require(self.hidden_dim % self.num_query_heads == 0) | ValueError(
            f"{self.hidden_dim=} {self.num_query_heads=}",
        )

        # Slot self-attention is true GQA: more than one K/V head, fewer K/V
        # heads than Q heads, and an integer number of Q heads per K/V group.
        Require(self.num_query_heads % self.self_attn_num_kv_heads == 0) | ValueError(
            f"{self.num_query_heads=} {self.self_attn_num_kv_heads=}",
        )
        Require(self.self_attn_num_kv_heads > 1) | ValueError(f"{self.self_attn_num_kv_heads=}")
        Require(self.self_attn_num_kv_heads < self.num_query_heads) | ValueError(
            f"{self.self_attn_num_kv_heads=} {self.num_query_heads=}",
        )
        Require(type(self.dropout) in (int, float) and 0.0 <= self.dropout < 1.0) | ValueError(f"{self.dropout=}")
        Require(type(self.do_slot_pre_projection_norm) is bool) | TypeError(f"{self.do_slot_pre_projection_norm=}")
        Require(type(self.do_rmsnorm_per_node) is bool) | TypeError(f"{self.do_rmsnorm_per_node=}")


class _SlotTranslationBlock(nn.Module):
    """
    One pre-norm candidate-slot translation block.

    Candidate slots first communicate with each other, then query the peak
    checkpoint by cross-attention.
    """

    def __init__(
            self,
            *,
            hidden_dim: int,
            num_query_heads: int,
            self_attn_num_kv_heads: int,
            dropout: float,
    ) -> None:
        super().__init__()

        self.hidden_dim = hidden_dim
        self.self_norm = RMSNormFp32(hidden_dim, eps=1e-6)

        # Slot self-attention is unmasked. Use the configured GQA layout:
        # `num_query_heads` Q heads share `self_attn_num_kv_heads` K/V heads.
        self.self_attn = ProjectedSDPA(
            hidden_dim=hidden_dim,
            num_query_heads=num_query_heads,
            num_kv_heads=self_attn_num_kv_heads,
            dropout=dropout,
            with_bias=False,
        )

        self.cross_norm = RMSNormFp32(hidden_dim, eps=1e-6)

        # Peak cross-attention is masked because peak batches are padded. This
        # full-head layout is a backend choice: current SDPA disables
        # FlashAttention for explicit masks, but masked full-head attention can
        # still use fast CUDA kernels; masked GQA falls back to math SDPA.
        self.cross_attn = ProjectedSDPA(
            hidden_dim=hidden_dim,
            num_query_heads=num_query_heads,
            num_kv_heads=num_query_heads,
            dropout=dropout,
            with_bias=False,
        )

        self.ffn_norm = RMSNormFp32(hidden_dim, eps=1e-6)
        self.ffn = SwiGLU(hidden_dim, out_dim=hidden_dim, dropout=dropout)
        self.dropout = nn.Dropout(dropout)

    def forward(
            self,
            slot_tokens: Tensor,
            peak_tokens: Tensor,
            *,
            peak_mask: Tensor,
    ) -> Tensor:
        """Return updated candidate slots."""

        if __debug__:
            slot_tokens << ℝ[:, :, self.hidden_dim]

        x = self.self_norm(slot_tokens)

        self_update = self.self_attn(
            query=x,
            key=x,
            value=x,
        )

        slot_tokens = slot_tokens + self.dropout(self_update)

        x = self.cross_norm(slot_tokens)

        cross_update = self.cross_attn(
            query=x,
            key=peak_tokens,
            value=peak_tokens,
            key_mask=peak_mask,
        )

        slot_tokens = slot_tokens + self.dropout(cross_update)
        slot_tokens = slot_tokens + self.ffn(self.ffn_norm(slot_tokens))

        return slot_tokens


class PeakToAtomIdentityCheckpoints(nn.Module):
    """Hookable internal boundaries owned by `PeakToAtomTranslator`."""

    def __init__(self) -> None:
        super().__init__()

        self.node_init = nn.Identity()


class PeakToAtomTranslator(nn.Module):
    """
    Translate contextual NMR peak tokens into fixed candidate node states.

    The input is an intermediate NMR checkpoint, `peak_h`, before any node
    pooling. The translator conditions caller-supplied atom prototypes on that
    peak table and returns one candidate node vector per prototype row.

    Required inputs:
      peak_h:           contextual peak checkpoint `[B, P, peak_dim]`
      peak_mask:        active-peak mask `[B, P]`; True entries are cross-attention keys
      atom_prototype_h: fixed-capacity candidates `[B, S, hidden_dim]`

    Peak order is not geometry. Spectral geometry should already be represented
    inside `peak_h`; candidate identity comes from the supplied prototypes.

    The caller supplies candidate prototypes. All rows remain candidate outputs;
    the matching/objective layer owns candidate-to-target assignment.
    """

    def __init__(self, config: PeakToAtomTranslatorConfig) -> None:
        super().__init__()

        self.config = config

        self.peak_projection = (
            nn.Identity()
            if config.peak_dim == config.hidden_dim
            else nn.Linear(config.peak_dim, config.hidden_dim)
        )
        self.peak_norm = RMSNormFp32(config.hidden_dim, eps=1e-6)

        self.blocks = nn.ModuleList(
            [
                _SlotTranslationBlock(
                    hidden_dim=config.hidden_dim,
                    num_query_heads=config.num_query_heads,
                    self_attn_num_kv_heads=config.self_attn_num_kv_heads,
                    dropout=config.dropout,
                )
                for _ in range(config.num_layers)
            ],
        )

        self.slot_to_node_projection = nn.Linear(config.hidden_dim, config.node_dim)
        self.id = PeakToAtomIdentityCheckpoints()

    def _slots_to_node_h(self, slot_tokens: Tensor) -> Tensor:
        """Project slot states to node space with the configured node normalization."""

        if self.config.do_slot_pre_projection_norm:
            slot_tokens = rmsnorm_no_weight(slot_tokens)

        node_h = self.slot_to_node_projection(slot_tokens)

        if self.config.do_rmsnorm_per_node:
            node_h = rmsnorm_no_weight(node_h)

        return node_h

    def forward(
            self,
            *,
            peak_h: Tensor,
            peak_mask: Tensor,
            atom_prototype_h: Tensor,
    ) -> Tensor:
        """
        Return candidate node states from peak checkpoints.

        `peak_h` is expected to be the intermediate output of a modified NMR
        peak encoder, before PMA pooling or any global latent projection.
        `atom_prototype_h` is the fixed-capacity candidate table produced by
        AtomPrototypes, before spectral conditioning.
        """

        if __debug__:
            Require(isinstance(peak_h, Tensor)) | TypeError(f"peak_h {type(peak_h)=}")
            Require(peak_h.is_floating_point()) | TypeError(f"peak_h {peak_h.dtype=}")
            peak_h << ℝ[:, :, self.config.peak_dim]

        (batch_size, n_peaks, _) = peak_h.shape

        if __debug__:
            Require(n_peaks > 0) | ValueError(f"{n_peaks=}")

        compute_device = self.slot_to_node_projection.weight.device
        compute_dtype = self.slot_to_node_projection.weight.dtype

        if __debug__:
            Require(peak_h.device == compute_device) | ValueError(f"{peak_h.device=} ≠ {compute_device=}")
            atom_prototype_h << ℝ[batch_size, :, self.config.hidden_dim]
            Require(atom_prototype_h.is_floating_point()) | TypeError(f"atom_prototype_h {atom_prototype_h.dtype=}")
            Require(atom_prototype_h.device == compute_device) | ValueError(
                f"{atom_prototype_h.device=} ≠ {compute_device=}",
            )

        if __debug__:
            Require(isinstance(peak_mask, Tensor)) | TypeError(f"peak_mask {type(peak_mask)=}")
            peak_mask << ℝ[batch_size, n_peaks]
            Require(peak_mask.device == compute_device) | ValueError(f"{peak_mask.device=} ≠ {compute_device=}")
            Require(peak_mask.dtype == torch.bool) | TypeError(f"{peak_mask.dtype=}")
            _require_one_active_token_per_sample(peak_mask, name="PeakToAtomTranslator peak_mask")

        peak_tokens = self.peak_norm(self.peak_projection(peak_h.to(dtype=compute_dtype)))
        peak_tokens = peak_tokens.masked_fill(~peak_mask.unsqueeze(-1), 0.0)

        slot_tokens = atom_prototype_h.to(dtype=compute_dtype)
        self.id.node_init(NodeSet(h=self._slots_to_node_h(slot_tokens), layout=DenseLayout()))

        for block in self.blocks:
            slot_tokens = block(
                slot_tokens,
                peak_tokens,
                peak_mask=peak_mask,
            )

        return self._slots_to_node_h(slot_tokens)


def test() -> None:
    """Smoke-test the intermediate-checkpoint contract."""

    from magnet.mol.pyg_tools import ATOM_VOCAB_SIZES

    batch_size = 2
    n_peaks = 5

    config = PeakToAtomTranslatorConfig(
        peak_dim=24,
        hidden_dim=32,
        node_dim=16,
        num_query_heads=4,
        self_attn_num_kv_heads=2,
        num_layers=2,
        dropout=0.1,
        do_slot_pre_projection_norm=True,
        do_rmsnorm_per_node=True,
    )

    prototypes = AtomPrototypes(
        AtomPrototypesConfig(
            slot_count=16,
            hidden_dim=config.hidden_dim,
            atom_z_vocab_size=ATOM_VOCAB_SIZES["atomic_num"],
            atom_z_filter=None,
            formula_order="random",
        ),
    )
    model = PeakToAtomTranslator(config)
    model.train(True)

    peak_h = torch.rand(batch_size, n_peaks, config.peak_dim)

    peak_mask = torch.tensor(
        [
            [True, True, True, False, False],
            [True, True, False, False, False],
        ],
        dtype=torch.bool,
    )

    node_h = model(
        peak_h=peak_h,
        peak_mask=peak_mask,
        atom_prototype_h=prototypes(
            atom_z=torch.tensor([6, 1, 1, 6, 1], dtype=torch.long),
            batch=torch.tensor([0, 0, 0, 1, 1], dtype=torch.long),
            batch_size=batch_size,
        ),
    )

    assert tuple(node_h.shape) == (batch_size, prototypes.config.slot_count, config.node_dim)
    assert torch.isfinite(node_h).all()


if __name__ == "__main__":
    test()
