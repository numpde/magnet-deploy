"""Hydra-configured composer for the e01 JVAE model pieces."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from torch import Tensor, nn
from transformers.modeling_outputs import CausalLMOutputWithCrossAttentions

from magnet.stairway.e_01_jvae_nmrexp.model.decoder.llama import MoleculeDecoderConfig, MoleculeLlamaForCausalLM
from magnet.stairway.e_01_jvae_nmrexp.model.encoder.gnn import MolecularGNN
from magnet.stairway.e_01_jvae_nmrexp.model.encoder.nmr import (
    NMRSetTransformerEncoder,
    NMRSetTransformerEncoderConfig,
)
from magnet.stairway.e_01_jvae_nmrexp.model.encoder.node_centering import NodeMeanCentering, NodeMeanCenteringConfig
from magnet.stairway.e_01_jvae_nmrexp.model.encoder.peak_to_atom import (
    AtomPrototypes,
    AtomPrototypesConfig,
    PeakToAtomTranslator,
    PeakToAtomTranslatorConfig,
)
from magnet.stairway.e_01_jvae_nmrexp.model.node_matching.slack_nodes import SlackNodeBank, SlackNodeBankConfig
from magnet.stairway.e_01_jvae_nmrexp.model.nodeset import DenseLayout, MaskedDenseLayout, NodeSet
from magnet.stairway.e_01_jvae_nmrexp.model.node_pooling.hierarchical import (
    DenseHierarchicalTransformerPool,
    DenseHierarchicalTransformerPoolConfig,
)
from magnet.stairway.e_01_jvae_nmrexp.model.node_pooling.nodes_sparse import sparse_to_dense_nodes
from magnet.stairway.e_01_jvae_nmrexp.model.node_posterior.gaussian import (
    DiagonalGaussianPosterior,
    DiagonalGaussianPosteriorConfig,
    GaussianPosterior,
)
from magnet.utils.misc import Require, is_positive_int


@dataclass(frozen=True, slots=True)
class EncodedBranch:
    """
    Objective-facing tensors for one encoded model branch.

    `nodes` carries both features and row layout. GNN nodes are dense padded
    graph rows with a support mask; NMR nodes are dense candidate slots where
    every row is model-owned content.
    """

    nodes: NodeSet
    pooled_h: Tensor
    posterior: GaussianPosterior


@dataclass(frozen=True, slots=True)
class DecodedBranch:
    """
    One encoded branch after teacher-forced GRIMACE decoding.

    `decoder_output` is the Hugging Face causal-LM return object. The decoder
    module itself is owned by `SkyTowerModel`.
    """

    encoding: EncodedBranch
    decoder_output: CausalLMOutputWithCrossAttentions


@dataclass(frozen=True, slots=True)
class Encoding:
    """Named encoded branches for one collated GNN/NMR batch."""

    gnn: EncodedBranch
    nmr: EncodedBranch


@dataclass(frozen=True, slots=True)
class ModelOutput:
    """Deterministic decoder outputs for the named GNN/NMR branches."""

    gnn: DecodedBranch
    nmr: DecodedBranch


class PosteriorIdentityCheckpoints(nn.Module):
    """Hookable posterior-field boundaries under a branch identity scope."""

    def __init__(self) -> None:
        super().__init__()

        self.mu = nn.Identity()
        self.logvar = nn.Identity()

    def forward(self, posterior: GaussianPosterior) -> GaussianPosterior:
        """Return a posterior whose fields are visible to `named_modules()` hooks."""

        return GaussianPosterior(
            mu=self.mu(posterior.mu),
            logvar=self.logvar(posterior.logvar),
        )


class BranchIdentityCheckpoints(nn.Module):
    """Hookable branch-local identity boundaries for objective/audit targets."""

    def __init__(self) -> None:
        super().__init__()

        self.nodes = nn.Identity()
        self.pooled_h = nn.Identity()
        self.posterior = PosteriorIdentityCheckpoints()


class SkyTowerModel(nn.Module):
    """
    Compose the existing e01 encoders, shared posterior path, and decoder.

    `cfg` is the Hydra `model:` section. The composer constructs the concrete
    modules from that one config so checkpoint ownership matches the experiment
    config, not a test-only injection graph.

    Losses, KL terms, node matching, and sampling policy stay outside this
    module. This class only routes tensors through the pieces it owns.
    """

    def __init__(self, cfg) -> None:
        super().__init__()

        # `node_slots` fixes the dense node-table width shared by GNN
        # densification, NMR candidate prototypes, slack nodes, and transport.
        # Do not coerce it: a string here is a broken model config, not a
        # recoverable user input.
        Require(is_positive_int(cfg.node_slots)) | ValueError(f"{cfg.node_slots=}")

        self.node_slots = cfg.node_slots
        self.gnn_encoder = MolecularGNN(**cfg.gnn_encoder)
        self.nmr_encoder = NMRSetTransformerEncoder(NMRSetTransformerEncoderConfig(**cfg.nmr_encoder))
        self.atom_prototypes = AtomPrototypes(AtomPrototypesConfig(**cfg.atom_prototypes))
        self.peak_to_atom = PeakToAtomTranslator(PeakToAtomTranslatorConfig(**cfg.peak_to_atom))
        self.gnn_node_centering = NodeMeanCentering(NodeMeanCenteringConfig(**cfg.gnn_node_centering))
        self.nmr_node_centering = NodeMeanCentering(NodeMeanCenteringConfig(**cfg.nmr_node_centering))
        self.id_gnn = BranchIdentityCheckpoints()
        self.id_nmr = BranchIdentityCheckpoints()
        self.node_pooler = DenseHierarchicalTransformerPool(DenseHierarchicalTransformerPoolConfig(**cfg.node_pooler))
        self.node_slack_bank = SlackNodeBank(SlackNodeBankConfig(**cfg.node_slack_bank))
        self.posterior = DiagonalGaussianPosterior(DiagonalGaussianPosteriorConfig(**cfg.posterior))

        self.decoder = MoleculeLlamaForCausalLM(
            config=MoleculeDecoderConfig(**cfg.decoder),
        )

        if __debug__:
            pool_cfg = self.node_pooler.config
            Require(self.node_slots == self.atom_prototypes.config.slot_count) | ValueError
            Require(self.atom_prototypes.config.hidden_dim == self.peak_to_atom.config.hidden_dim) | ValueError
            Require(self.node_slots == pool_cfg.input_slots) | ValueError
            Require(self.node_slots == self.node_slack_bank.config.matching_width) | ValueError
            Require(self.posterior.config.input_dim == pool_cfg.output_slots * pool_cfg.token_dim) | ValueError

    def _encode_gnn(self, graph_batch: Any) -> EncodedBranch:
        """Encode the PyG graph batch through the GNN branch."""

        sparse_nodes = self.gnn_encoder(graph_batch)

        # `atom_z_filter` may drop sparse rows after full-graph message passing.
        # Densify the selected row table with its returned graph ownership,
        # not the original PyG `graph_batch.batch`.
        # This is where the GNN branch joins the shared dense-node contract:
        # downstream modules address node rows as `[B, N, D]`, with `node_mask`
        # carrying which rectangular rows came from real sparse graph nodes.
        (node_h, node_mask) = sparse_to_dense_nodes(
            sparse_nodes.node_h,
            sparse_nodes.node_batch,
            num_graphs=graph_batch.num_graphs,
            max_num_nodes=self.node_slots,
        )

        node_h = self.gnn_node_centering(node_h, node_mask)
        nodes = self.id_gnn.nodes(NodeSet(h=node_h, layout=MaskedDenseLayout(support=node_mask)))

        pooled_h, pooled_mask = nodes.to_masked_dense()
        pooled_h = self.node_pooler(
            pooled_h,
            (pooled_mask if self.node_pooler.config.use_node_mask else None),
        ).flatten(start_dim=1)
        pooled_h = self.id_gnn.pooled_h(pooled_h)

        return EncodedBranch(
            nodes=nodes,
            pooled_h=pooled_h,
            posterior=self.id_gnn.posterior(self.posterior(pooled_h)),
        )

    def _encode_nmr(
            self,
            nmr: Mapping[str, Tensor],
            nmr_mask: Tensor,
            atom_formula: Mapping[str, Tensor],
    ) -> EncodedBranch:
        """
        Encode padded NMR peak rows into candidate nodes and posterior.

        `nmr_mask` is the collator's peak-presence mask. The NMR encoder and
        peak-to-atom translator both need it so rectangular padding rows cannot
        act as peaks.
        `atom_formula` is the source-independent formula contract: `atom_z`
        labels formula atoms, and `batch` maps those atoms to samples.
        """

        peak_h = self.nmr_encoder(nmr=nmr, mask=nmr_mask)
        atom_prototype_h = self.atom_prototypes(
            atom_z=atom_formula["atom_z"],
            batch=atom_formula["batch"],
            batch_size=peak_h.shape[0],
        )

        node_h = self.peak_to_atom(
            peak_h=peak_h,
            peak_mask=nmr_mask,
            atom_prototype_h=atom_prototype_h,
        )

        # Peak-to-atom already emits fixed-width candidate rows `[B, S, D]`.
        # There is no padding mask here: every slot is model-owned candidate
        # state, even when the formula leaves that capacity as an unused row.
        node_h = self.nmr_node_centering(node_h)
        nodes = self.id_nmr.nodes(NodeSet(h=node_h, layout=DenseLayout()))

        pooled_h = self.node_pooler(nodes.require_dense()).flatten(start_dim=1)
        pooled_h = self.id_nmr.pooled_h(pooled_h)

        return EncodedBranch(
            nodes=nodes,
            pooled_h=pooled_h,
            posterior=self.id_nmr.posterior(self.posterior(pooled_h)),
        )

    def encode(self, batch: Mapping[str, Any]) -> Encoding:
        """Return named encoded branches without decoder work."""

        return Encoding(
            gnn=self._encode_gnn(batch["pyg_data"]),
            nmr=self._encode_nmr(
                nmr=batch["nmr"],
                nmr_mask=batch["nmr_mask"],
                atom_formula=batch["atom_formula"],
            ),
        )

    def decoder_sources(
            self,
            encoding: EncodedBranch,
            *,
            posterior_readout: str = "mean",
    ) -> dict[str, Tensor]:
        """
        Return branch-agnostic tensors keyed by decoder latent-side source name.

        Encoders expose branch-local objects (`EncodedBranch`). The decoder
        config names only what it consumes: currently rectangular nodes
        (`node_h`) and, when configured, `latent_int`.
        Keeping this mapping on the model prevents objectives, probes, and
        audits from re-deriving decoder source ownership.
        """

        source_names = self.decoder.latent_source_names
        Require(posterior_readout in ("mean", "sample")) | ValueError(f"{posterior_readout=}")
        Require(source_names <= {"node_h", "latent_int"}) | ValueError(f"{source_names=}")

        sources = { }

        if "node_h" in source_names:
            sources["node_h"] = encoding.nodes.require_rectangular()

        if "latent_int" in source_names:
            # `latent_int` is the decoder-facing posterior vector. Branch
            # provenance already lives at `id_gnn.posterior.*` or
            # `id_nmr.posterior.*`; decoder latent-side configs stay
            # branch-neutral.
            sources["latent_int"] = (
                encoding.posterior.mu
                if posterior_readout == "mean"
                else encoding.posterior.rsample()
            )

        return {
            source_name: sources[source_name]
            for source_name in source_names
        }

    def _decode_branch(self, *, encoding: EncodedBranch, batch: Mapping[str, Any]) -> DecodedBranch:
        """Decode one branch through the model-owned latent-source contract."""

        return DecodedBranch(
            encoding=encoding,
            decoder_output=self.decoder(
                input_ids=batch["input_ids"],
                attention_mask=batch["attention_mask"],
                encoder_hidden_states=self.decoder_sources(encoding),
                use_cache=False,
                return_dict=True,
            ),
        )

    def forward(self, batch: Mapping[str, Any]) -> ModelOutput:
        """
        Encode both branches and teacher-force the shared decoder.

        `forward` is the deterministic smoke-test path. `decoder_sources(...)`
        uses posterior means only when the configured decoder consumes
        `latent_int`; node-only decoders use the branch node table directly.
        """
        encoded = self.encode(batch)

        return ModelOutput(
            gnn=self._decode_branch(encoding=encoded.gnn, batch=batch),
            nmr=self._decode_branch(encoding=encoded.nmr, batch=batch),
        )
