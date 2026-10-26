"""Derive frozen provider inputs from scientific policy and one shared binding."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from ipaddress import ip_address
from pathlib import Path
import sys
import tomllib
from urllib.parse import urlsplit

import tomli_w
from provider_core.deployment_binding import BindingDefinitionRejected, load_deployment_bindings
from provider_core.diagnostics import failure_evidence
from provider_core.startup_file import StartupFileRejected, read_startup_file

from magnet_provider.diagnostic_text import diagnostic_text
from magnet_provider.process_config_v1_6 import SCHEMA_ID
from magnet_provider.provider_product import ProviderProduct
from provider_core.credential import (
    MAX_CREDENTIAL_BYTES,
    CredentialRejected, ProviderCredential,
    parse_provider_credential,
)


_RUNTIME_CA_PATH = "/run/config/magnet-provider/server-a-ca.crt"
_DELIVERY_MOUNT = Path("/run/shared-delivery")


class ProviderInputFreezeRefused(RuntimeError):
    """The selected inputs do not authorize one complete frozen deployment."""


def _producer_endpoint(binding):
    # Socket location is local to each container; the shared volume and leaf
    # retain its identity without granting arbitrary producer mount locations.
    try:
        return replace(binding.endpoint, socket_path=_DELIVERY_MOUNT / binding.endpoint.socket_path.name)
    except ValueError as cause:
        raise ProviderInputFreezeRefused(
            "Cannot freeze shared delivery: the socket name cannot be used under "
            "/run/shared-delivery. Choose a shorter socket filename in the shared binding."
        ) from cause


def _selected_binding(definition: Path, name: str):
    binding = load_deployment_bindings(definition).selected(name)
    try:
        origin_address = ip_address(urlsplit(binding.endpoint.api_origin).hostname)
    except ValueError:
        origin_address = None
    if origin_address is not None and (origin_address.is_loopback or origin_address.is_unspecified):
        raise ProviderInputFreezeRefused(
            "Cannot freeze producer HTTP routing: a literal loopback or unspecified "
            "API origin cannot identify the API peer from this container. Select an "
            "HTTPS hostname with an explicit reachable mapping, or a reachable peer address."
        )
    for mapping in binding.route.get("addresses", ()):
        if ip_address(mapping.split("=", 1)[1]).is_unspecified:
            raise ProviderInputFreezeRefused(
                "Cannot freeze producer HTTP routing: an unspecified address cannot "
                "identify the API peer. Select a reachable peer address in the shared binding."
            )
    return binding


def runtime_policy_bytes(raw: bytes, binding, credential: ProviderCredential) -> bytes:
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as cause:
        raise ProviderInputFreezeRefused(
            "Cannot freeze provider inputs: provider policy must be valid UTF-8 TOML."
        ) from cause
    if set(document) != {"product_id", "shutdown", "hello", "implementations", "delivery"}:
        raise ProviderInputFreezeRefused(
            "Cannot freeze provider inputs: provider policy must contain product_id, "
            "shutdown, hello, implementations and delivery budgets only. API, signing "
            "identity, socket and group settings come from the selected shared binding."
        )
    delivery = document["delivery"]
    if type(delivery) is not dict or set(delivery) != {"exchange_seconds", "retirement_seconds"}:
        raise ProviderInputFreezeRefused(
            "Cannot freeze provider inputs: [delivery] must contain exchange_seconds "
            "and retirement_seconds only; the shared binding supplies its socket and group."
        )
    if (credential.profile, credential.provider_ref) != (binding.api["profile"], binding.endpoint.provider_ref):
        raise ProviderInputFreezeRefused(
            "Cannot freeze provider inputs: the selected signing credential does not "
            "match the shared binding's profile and provider. No deployment was produced."
        )
    document["schema_id"] = SCHEMA_ID
    document["signing_identity"] = {
        "profile": credential.profile,
        "provider_ref": credential.provider_ref,
        "credential_ref": credential.credential_ref,
    }
    document["server_a"] = {
        "origin": binding.endpoint.api_origin,
        "http_io_timeout_seconds": binding.api["exchange_seconds"],
        "retirement_seconds": binding.api["retirement_seconds"],
        "topology": binding.api["topology"],
    }
    if "ca_file" in binding.api:
        document["server_a"]["tls_ca_certificate_path"] = _RUNTIME_CA_PATH
    delivery["socket_path"] = str(_producer_endpoint(binding).socket_path)
    delivery["socket_group_id"] = binding.endpoint.socket_group_id
    return tomli_w.dumps(document).encode("utf-8")


def delivery_compose(binding, runtime_bundle: Path):
    provider = {
        "group_add": [str(binding.endpoint.socket_group_id)],
        "volumes": [{
            "type": "volume", "source": "shared-delivery",
            "target": str(_producer_endpoint(binding).socket_path.parent), "read_only": True,
        }],
    }
    addresses = {}
    for mapping in binding.route.get("addresses", ()):
        hostname, address = mapping.split("=", 1)
        # The publisher uses the host namespace; producer loopback is its own
        # container. Keep the API hostname for TLS and reach the host gateway.
        addresses[hostname] = "host-gateway" if ip_address(address).is_loopback else address
    if addresses:
        provider["extra_hosts"] = addresses
    composition = {
        "services": {"provider": provider},
        "volumes": {"shared-delivery": {"external": True, "name": binding.ipc_volume}},
    }
    if "ca_file" in binding.api:
        provider["volumes"].append({
            "type": "bind", "source": str(runtime_bundle / "config/server-a-ca.crt"),
            "target": _RUNTIME_CA_PATH, "read_only": True,
        })
    if binding.route["mode"] == "local":
        provider["networks"] = {"default": {}, "provider-api": {}}
        composition["networks"] = {
            "default": {},
            "provider-api": {"external": True, "name": binding.route["network_id"]},
        }
    return composition


def _read_input(path, maximum_bytes, label, *, secret=False):
    try:
        return read_startup_file(path, maximum_bytes=maximum_bytes, label=label, secret=secret)
    except StartupFileRejected as cause:
        raise ProviderInputFreezeRefused(f"Cannot freeze {label}: {cause}") from cause


def capture_policy_and_definition(policy, definition, output):
    files = {
        output / "provider-policy.toml": _read_input(policy, 65536, "provider policy"),
        output / "delivery-bindings.toml": _read_input(definition, 65536, "delivery definition"),
    }
    for path, content in files.items():
        with path.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)


def freeze_provider_inputs(product, policy_path, definition, name, output, runtime_bundle, *, input_root):
    binding = _selected_binding(definition, name)
    credential_bytes = _read_input(
        input_root / Path(binding.api["credential_file"]).relative_to("/"),
        MAX_CREDENTIAL_BYTES, "the selected API signing credential",
        secret=True,
    )
    credential = parse_provider_credential(credential_bytes)
    policy = runtime_policy_bytes(
        _read_input(policy_path, 64 * 1024, "provider policy"),
        binding, credential,
    )
    product.configure(policy)
    files = {
        output / "config/provider.toml": policy,
        output / "secrets/provider.signing.private.json": credential_bytes,
        output / "config/delivery.compose.json": json.dumps(delivery_compose(binding, runtime_bundle)).encode() + b"\n",
    }
    if "ca_file" in binding.api:
        files[output / "config/server-a-ca.crt"] = _read_input(
            input_root / Path(binding.api["ca_file"]).relative_to("/"), 64 * 1024, "the selected API CA certificate",
        )
    # The caller owns this unpublished staging directory and its later rename.
    # All admission/reads above finish before the first output is written.
    for path, content in files.items():
        with path.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)


def main(product: ProviderProduct, arguments: list[str]) -> int:
    try:
        match arguments:
            case ["capture", policy, definition, output]:
                capture_policy_and_definition(Path(policy), Path(definition), Path(output))
            case ["paths", definition, name]:
                binding = _selected_binding(Path(definition), name)
                paths = sorted({
                    Path(binding.api[field])
                    for field in ("credential_file", "ca_file") if field in binding.api
                })
                sys.stdout.buffer.write(b"".join(os.fsencode(path) + b"\0" for path in paths))
            case ["freeze", policy, definition, name, output, runtime_bundle]:
                freeze_provider_inputs(product, Path(policy), Path(definition), name, Path(output), Path(runtime_bundle), input_root=Path("/grants"))
            case _:
                print("Usage: provider-inputs capture POLICY DEFINITION OUTPUT | paths DEFINITION BINDING | freeze POLICY DEFINITION BINDING OUTPUT RUNTIME_BUNDLE", file=sys.stderr)
                return 2
    except Exception as error:
        print("Cannot freeze provider inputs; no replacement was started. Unpublished output may be partial.", file=sys.stderr)
        if type(error) in {ProviderInputFreezeRefused, BindingDefinitionRejected, CredentialRejected}:
            print(str(error), file=sys.stderr)
        print(diagnostic_text(
            json.dumps(failure_evidence(error, secrets=()), ensure_ascii=True), maximum_chars=8192,
        ), file=sys.stderr)
        return 2
    return 0
