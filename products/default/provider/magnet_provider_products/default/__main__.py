"""Run the default reviewed provider product."""

from magnet_provider.provider_process import main
from magnet_provider_products.default import PRODUCT


raise SystemExit(
    main(
        PRODUCT,
        program_name="python -m magnet_provider_products.default",
    )
)
