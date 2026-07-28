"""Own the provider-side identity of the E01 analysis implementation."""

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider_bindings.e_01_jvae_nmrexp.runner_contract import (
    RUNNER_CONTRACT_ID,
    RUNNER_REF,
)


IMPLEMENTATION_REF = "e01"
ANALYSIS_KIND_REF = "mol_from_1h_peaks"

IDENTITY = CapabilityIdentity(
    key=IMPLEMENTATION_REF,
    analysis_kind_ref=ANALYSIS_KIND_REF,
    runner_ref=RUNNER_REF,
    runner_contract_id=RUNNER_CONTRACT_ID,
)
