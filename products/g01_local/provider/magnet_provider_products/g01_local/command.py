"""Run the local G01 product through the existing provider process boundary.

Copy the default product's process/inventory seam. The shared dispatcher owns
process and journal commands for this installed product. Its inventory must
agree with the captured image's selected declaration before admission.
"""

import sys

from magnet_provider.provider_process import main as run_provider
from magnet_provider.provider_product import provider_contract_inventory
from magnet_provider_products.g01_local import PRODUCT


def main() -> int:
    """Print this installed product's inventory or dispatch its process command."""

    if sys.argv[1:] == ["contract-inventory"]:
        sys.stdout.buffer.write(provider_contract_inventory(PRODUCT) + b"\n")
        return 0
    return run_provider(PRODUCT, program_name="magnet-provider-product")
