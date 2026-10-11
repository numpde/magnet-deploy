"""Solvent-conditioned atom-stick NMR predictor.

Provenance: uses E02's model/encoder/gnn.py and the per-atom H/C heads in
nmr-msc:code/work/20250410-nmr_predictor/models/multiatomtype_nmr_model_v4.py.
Adaptation: replaces v4's six H J slots with NMRExp's eight plus nine logits
for the count of reported values; retains H multiplicity, conditions H/C
separately on solvent, and drops v4's C integral output.
J value/count widths follow the prepared source contract, not a model knob.
Static nucleus membership comes from CPU batch layout, following E02's
collator-owned sparse indices; integer gathers preserve atom row order.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
from torch import Tensor, nn
from torch_geometric.nn import global_mean_pool

from magnet.stairway.g_01_nmr_forward.data.targets import J_SLOTS
from magnet.stairway.g_01_nmr_forward.model.encoder.gnn import MolecularGNN
from magnet.utils.misc import Require


@dataclass(frozen=True, slots=True)
class ForwardPrediction:
    """H shifts [Nh], J values [Nh, 8], count logits [Nh, 9], multiplicity [Nh, K], C shifts [Nc]."""

    h_shifts: Tensor
    h_j_values: Tensor
    h_j_count_logits: Tensor
    h_mult_logits: Tensor
    h_graph_ids: Tensor
    c_shifts: Tensor
    c_graph_ids: Tensor


class ForwardModel(nn.Module):
    def __init__(self, cfg) -> None:
        super().__init__()

        # Vocabulary sizes include ID zero; a zero mult size would shorten count logits.
        for name in ("solvent_vocab_size", "mult_vocab_size"):
            value = cfg[name]
            Require(type(value) is int) | TypeError(
                f"ForwardModel: cannot construct predictor; {name} must be a plain integer vocabulary size.",
            )
            Require(value >= 1) | ValueError(
                f"ForwardModel: cannot construct predictor; {name} must be at least 1 to include reserved ID zero.",
            )

        self.gnn = MolecularGNN(**cfg.gnn)
        d = self.gnn.hidden_dim
        self.solvent_embedding = nn.Embedding(cfg.solvent_vocab_size, d)
        self.h_head = nn.Sequential(
            nn.Linear(3 * d, d), nn.SiLU(),
            nn.Linear(d, 1 + J_SLOTS + J_SLOTS + 1 + cfg.mult_vocab_size - 1),
        )
        self.c_head = nn.Sequential(nn.Linear(3 * d, d), nn.SiLU(), nn.Linear(d, 1))

    def _predict_nucleus(
            self,
            *,
            node_h: Tensor,
            node_batch: Tensor,
            graph_h: Tensor,
            node_indices: Tensor,
            solvent_ids: Tensor,
            head: nn.Module,
    ) -> tuple[Tensor, Tensor]:
        graph_ids = node_batch.index_select(0, node_indices)
        features = torch.cat(
            (
                node_h.index_select(0, node_indices),
                graph_h[graph_ids],
                self.solvent_embedding(solvent_ids[graph_ids]),
            ),
            dim=-1,
        )
        return head(features), graph_ids

    def forward(self, batch: dict) -> ForwardPrediction:
        graph = batch["pyg_data"]
        encoded = self.gnn(graph)
        graph_h = global_mean_pool(encoded.node_h, encoded.node_batch, size=batch["size"])

        h_output, h_graph_ids = self._predict_nucleus(
            node_h=encoded.node_h,
            node_batch=encoded.node_batch,
            graph_h=graph_h,
            node_indices=batch["h_node_indices"],
            solvent_ids=batch["h_solvent_ids"],
            head=self.h_head,
        )
        c_output, c_graph_ids = self._predict_nucleus(
            node_h=encoded.node_h,
            node_batch=encoded.node_batch,
            graph_h=graph_h,
            node_indices=batch["c_node_indices"],
            solvent_ids=batch["c_solvent_ids"],
            head=self.c_head,
        )

        return ForwardPrediction(
            h_shifts=h_output[:, 0],
            h_j_values=nn.functional.softplus(h_output[:, 1:1 + J_SLOTS]),
            h_j_count_logits=h_output[:, 1 + J_SLOTS:2 + 2 * J_SLOTS],
            h_mult_logits=h_output[:, 2 + 2 * J_SLOTS:],
            h_graph_ids=h_graph_ids,
            c_shifts=c_output[:, 0],
            c_graph_ids=c_graph_ids,
        )
