"""Expose the fixed process command implemented by the selected product."""

import sys

from magnet_provider.provider_process import main as run_provider
from magnet_provider.provider_product import provider_contract_inventory
from magnet_provider_products.default import PRODUCT


def main() -> int:
    """Run the product or print the identity checked into its image."""

    if sys.argv[1:] == ["contract-inventory"]:
        sys.stdout.buffer.write(provider_contract_inventory(PRODUCT) + b"\n")
        return 0
    return run_provider(PRODUCT, program_name="magnet-provider-product")
