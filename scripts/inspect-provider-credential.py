"""Expose production-validated credential identity to the host installer."""

from pathlib import Path
import sys

from magnet_provider.startup_documents import (
    PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES,
    parse_provider_signing_credential,
)


def main() -> int:
    path = Path("/credential")
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("credential input is not a regular file")
        with path.open("rb") as stream:
            raw = stream.read(PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES + 1)
        if len(raw) > PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES:
            raise ValueError("credential input exceeds 16 KiB")
        credential = parse_provider_signing_credential(raw)
    except (OSError, ValueError) as error:
        print(f"Cannot inspect provider credential: {error}", file=sys.stderr)
        return 2
    print(
        f"{credential.identity.profile}\t{credential.identity.provider_ref}\t"
        f"{credential.identity.credential_ref}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
