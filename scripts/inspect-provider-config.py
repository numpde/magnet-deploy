"""Expose the deployment-owned signing identity to the host installer."""

from pathlib import Path
import sys

from magnet_provider.provider_process import PROVIDER_CONFIG_MAX_BYTES
from magnet_provider_products.default import PRODUCT


def main() -> int:
    path = Path("/provider.toml")
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("provider configuration is not a regular file")
        with path.open("rb") as stream:
            raw = stream.read(PROVIDER_CONFIG_MAX_BYTES + 1)
        if len(raw) > PROVIDER_CONFIG_MAX_BYTES:
            raise ValueError("provider configuration exceeds 64 KiB")
        identity = PRODUCT.configure(raw).signing_identity
    except (OSError, TypeError, ValueError) as error:
        print(f"Cannot inspect provider configuration: {error}", file=sys.stderr)
        return 2
    print(
        f"{identity.profile}\t{identity.provider_ref}\t"
        f"{identity.credential_ref}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
