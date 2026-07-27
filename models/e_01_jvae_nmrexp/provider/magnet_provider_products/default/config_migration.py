"""Render the default product's resource-free legacy migration bundle."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import math
import os
from pathlib import Path
import sys

from magnet_provider.local_input import (
    LocalInputSnapshotError,
    read_bounded_regular_file,
)
from magnet_provider.process_config_v1_2 import render_provider_policy_v1_2
from magnet_provider.provider_product import MAXIMUM_PROVIDER_CONFIG_BYTES
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    render_e01_binding_config_v1,
)
from magnet_provider_products.default import DEFAULT_CAPABILITY, DEFAULT_PRODUCT_ID
from magnet_provider_products.default.config_v1 import (
    DecodedDefaultConfigV1,
    decode_default_config_v1,
)


PROCESS_DOCUMENT_NAME = "provider.v1-2.toml"
E01_DOCUMENT_NAME = "e01.toml"


@dataclass(frozen=True, slots=True)
class DefaultConfigMigrationBundle:
    """Carry the two exact candidates derived from one validated v1 source."""

    source_id: str
    process_document: bytes
    e01_document: bytes


def render_default_config_migration(
    raw: bytes,
    /,
    *,
    maximum_shutdown_drain_seconds: float,
) -> DefaultConfigMigrationBundle:
    decoded = decode_default_config_v1(
        raw,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    return _render_decoded(raw, decoded)


def _render_decoded(
    raw: bytes, decoded: DecodedDefaultConfigV1
) -> DefaultConfigMigrationBundle:
    process = render_provider_policy_v1_2(
        product_id=DEFAULT_PRODUCT_ID,
        shared=decoded.shared,
        lanes=((DEFAULT_CAPABILITY.identity.key, decoded.lane),),
    )
    return DefaultConfigMigrationBundle(
        source_id=f"sha256:{sha256(raw).hexdigest()}",
        process_document=process,
        e01_document=render_e01_binding_config_v1(decoded.e01_binding),
    )


def main(argv: list[str] | None = None) -> int:
    """Write candidates only into a caller-owned private empty directory."""

    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 3:
        return _usage()
    maximum = _maximum_drain(arguments[2])
    if maximum is None:
        return _usage()
    bundle = _render_cli_input(Path(arguments[0]), maximum)
    if bundle is None:
        return 2
    try:
        _write_bundle(Path(arguments[1]), bundle)
    except OSError:
        print("migration output failed; discard the output directory", file=sys.stderr)
        return 2
    print(f"migration_source_id={bundle.source_id}")
    return 0


def _render_cli_input(
    path: Path, maximum_drain: float
) -> DefaultConfigMigrationBundle | None:
    try:
        raw = read_bounded_regular_file(
            path, maximum_bytes=MAXIMUM_PROVIDER_CONFIG_BYTES
        )
        decoded = decode_default_config_v1(
            raw,
            maximum_shutdown_drain_seconds=maximum_drain,
        )
    except (LocalInputSnapshotError, TypeError, ValueError):
        print("legacy provider configuration was rejected", file=sys.stderr)
        return None
    try:
        return _render_decoded(raw, decoded)
    except (TypeError, ValueError):
        print("provider configuration migration renderer failed", file=sys.stderr)
        return None


def _maximum_drain(value: str) -> float | None:
    try:
        maximum = float(value)
    except ValueError:
        return None
    return maximum if math.isfinite(maximum) and maximum > 0 else None


def _write_bundle(directory: Path, bundle: DefaultConfigMigrationBundle) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    descriptor = os.open(directory, flags)
    try:
        if os.listdir(descriptor):
            raise OSError("migration output directory is not empty")
        _write_outputs(descriptor, bundle)
    finally:
        os.close(descriptor)


def _write_outputs(
    directory_fd: int,
    bundle: DefaultConfigMigrationBundle,
) -> None:
    _write_one(directory_fd, E01_DOCUMENT_NAME, bundle.e01_document)
    _write_one(directory_fd, PROCESS_DOCUMENT_NAME, bundle.process_document)
    os.fsync(directory_fd)


def _write_one(directory_fd: int, name: str, value: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    descriptor = os.open(name, flags, 0o600, dir_fd=directory_fd)
    try:
        os.fchmod(descriptor, 0o600)
        output = os.fdopen(descriptor, "wb", closefd=True)
    except BaseException:
        # Ownership transfers only after fdopen returns. Even cancellation must
        # attempt raw-descriptor cleanup without replacing the primary failure.
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise
    with output:
        output.write(value)
        output.flush()
        os.fsync(output.fileno())


def _usage() -> int:
    print(
        "usage: config_migration SOURCE OUTPUT_DIRECTORY MAXIMUM_DRAIN_SECONDS",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
