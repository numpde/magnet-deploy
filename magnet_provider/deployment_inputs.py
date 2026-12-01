"""Freeze provider-owned API inputs and shared socket grants for deployment."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import tomllib
from urllib.parse import urlsplit

import tomli_w
from provider_core.api_config import ApiConfigurationRejected, require_api_fields
from provider_core.api_config import MAX_CREDENTIAL_BYTES
from provider_core.validation.upstream.nmr.v1.credential import CredentialRejected, parse_provider_credential
from provider_core.diagnostics import failure_evidence
from provider_core.shared_grants import SharedGrants
from provider_core.startup_file import StartupFileRejected, read_startup_file

from magnet_provider.diagnostic_text import diagnostic_text
from magnet_provider.process_config_v1_7 import SCHEMA_ID
from magnet_provider.provider_product import ProviderProduct
from magnet_provider.signing_identity import ProviderSigningIdentity


_RUNTIME_CA_PATH = "/run/config/magnet-provider/server-a-ca.crt"


class ProviderInputFreezeRefused(RuntimeError):
    """The selected inputs do not authorize one complete frozen deployment."""


def _read_input(path, maximum_bytes, label, *, secret=False):
    try:
        return read_startup_file(path, maximum_bytes=maximum_bytes, secret=secret)
    except StartupFileRejected as cause:
        raise ProviderInputFreezeRefused(f"Cannot freeze {label}: {cause}") from cause


def read_provider_api(path):
    """Read provider-owned API settings and admit only paths suitable for Docker mounts."""
    try:
        document = tomllib.loads(_read_input(path, 65536, "provider API settings", secret=True).decode("utf-8"))
        if set(document) != {"api"}:
            raise ValueError
        api = document["api"]
        require_api_fields(api)
        for name in ("credential_file", "ca_file"):
            if name not in api:
                continue
            value = api[name]
            if (type(value) is not str or Path(value).anchor != "/" or value == "/"
                    or os.path.normpath(value) != value or any(char in value for char in "\0\r\n,")):
                raise ValueError
        return api
    except (UnicodeError, tomllib.TOMLDecodeError, ApiConfigurationRejected, TypeError, ValueError) as cause:
        raise ProviderInputFreezeRefused(
            "Cannot freeze provider API settings: provide the documented API fields and normalized absolute credential and CA paths."
        ) from cause


def credential_directory(api, root):
    """Select the API/profile/principal namespace in the operator's credential store."""
    hostname = urlsplit(api["origin"]).hostname
    provider = api["provider_ref"].removeprefix("provider:")
    if (not hostname or re.fullmatch(r"[a-z0-9][a-z0-9.-]*", hostname) is None
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", provider) is None
            or api["profile"] not in {"dev", "dev-local", "run"}):
        raise ProviderInputFreezeRefused(
            "Cannot select provider credentials: the API hostname, profile and provider must name single store directories."
        )
    directory = root / hostname / api["profile"] / provider
    if Path(api["credential_file"]) != directory / "credential.json":
        raise ProviderInputFreezeRefused(
            f"Cannot select provider credentials: credential_file must be {str(directory / 'credential.json')!r} for the configured API and provider."
        )
    return directory


def signing_identity(path):
    """Admit the key as the runtime UID; return only its public deployment identity."""
    raw = _read_input(path, MAX_CREDENTIAL_BYTES, "the selected API signing credential", secret=True)
    credential = parse_provider_credential(raw, maximum_bytes=MAX_CREDENTIAL_BYTES)
    return {"profile": credential.profile, "provider_ref": credential.provider_ref, "credential_ref": credential.credential_ref}


def runtime_policy_bytes(raw: bytes, api, credential: ProviderSigningIdentity, grants) -> bytes:
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as cause:
        raise ProviderInputFreezeRefused("Cannot freeze provider inputs: provider policy must be valid UTF-8 TOML.") from cause
    if set(document) != {"product_id", "shutdown", "hello", "implementations", "delivery"}:
        raise ProviderInputFreezeRefused(
            "Cannot freeze provider inputs: provider policy must contain product_id, shutdown, hello, implementations and delivery budgets only."
        )
    delivery = document["delivery"]
    if type(delivery) is not dict or set(delivery) != {
        "project", "socket_group_id", "exchange_seconds", "retirement_seconds",
    }:
        raise ProviderInputFreezeRefused("Cannot freeze provider inputs: [delivery] requires project, socket_group_id and delivery budgets.")
    if delivery["project"] != grants.project or delivery["socket_group_id"] != grants.gid:
        raise ProviderInputFreezeRefused("Cannot freeze provider inputs: shared socket grants changed during capture.")
    if (credential.profile, credential.provider_ref) != (api["profile"], api["provider_ref"]):
        raise ProviderInputFreezeRefused("Cannot freeze provider inputs: the signing credential does not match the configured API profile and provider.")
    document["schema_id"] = SCHEMA_ID
    document["signing_identity"] = {
        "profile": credential.profile, "provider_ref": credential.provider_ref, "credential_ref": credential.credential_ref,
    }
    document["server_a"] = {
        "origin": api["origin"], "proxy_socket": str(grants.proxy_socket),
        "http_io_timeout_seconds": api["exchange_seconds"], "retirement_seconds": api["retirement_seconds"],
        "topology": api["topology"],
    }
    if "ca_file" in api:
        document["server_a"]["tls_ca_certificate_path"] = _RUNTIME_CA_PATH
    delivery.pop("project")
    delivery["socket_path"] = str(grants.outbox_socket)
    delivery["socket_group_id"] = grants.gid
    return tomli_w.dumps(document).encode("utf-8")


def delivery_compose(grants, runtime_bundle: Path, credential_path: Path, *, has_ca: bool):
    projection = grants.compose()
    provider = {"group_add": projection["group_add"], "volumes": list(projection["mounts"])}
    provider["volumes"].append({
        "type": "bind", "source": str(credential_path),
        "target": "/run/secrets/magnet-provider/provider.signing.private.json",
        "read_only": True, "bind": {"create_host_path": False},
    })
    if has_ca:
        provider["volumes"].append({
            "type": "bind", "source": str(runtime_bundle / "config/server-a-ca.crt"),
            "target": _RUNTIME_CA_PATH, "read_only": True,
        })
    return {"services": {"provider": provider}, "volumes": projection["volumes"]}


def capture_provider_inputs(policy, api, output):
    files = {
        output / "provider-policy.toml": _read_input(policy, 65536, "provider policy"),
        output / "provider-api.toml": _read_input(api, 65536, "provider API settings", secret=True),
    }
    for path, content in files.items():
        with path.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)


def freeze_provider_inputs(product, policy_path, api_path, output, runtime_bundle, *, input_root, credential_root, identity_path):
    api = read_provider_api(api_path)
    directory = credential_directory(api, credential_root)
    try:
        policy_document = tomllib.loads(_read_input(policy_path, 65536, "provider policy").decode("utf-8"))
        delivery = policy_document["delivery"]
        project, group_id = delivery["project"], delivery["socket_group_id"]
        if (type(project) is not str or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,48}", project) is None
                or type(group_id) is not int or not 0 < group_id <= 4294967294):
            raise ValueError("provider socket grants require a project name and nonzero group ID")
        grants = SharedGrants(project, group_id)
    except ValueError as cause:
        raise ProviderInputFreezeRefused(f"Cannot freeze shared socket grants: {cause}") from cause
    except (KeyError, TypeError, tomllib.TOMLDecodeError, UnicodeError) as cause:
        raise ProviderInputFreezeRefused("Cannot freeze provider socket grants: provider [delivery] requires project and socket_group_id.") from cause
    # The runtime-UID helper admitted the key. The operator-owned freezer receives
    # only public identity, so it never copies or needs access to private key bytes.
    identity = json.loads(_read_input(identity_path, 4096, "the admitted signing identity"))
    credential = ProviderSigningIdentity(**identity)
    policy = runtime_policy_bytes(_read_input(policy_path, 65536, "provider policy"), api, credential, grants)
    product.configure(policy)
    composition = json.dumps(delivery_compose(grants, runtime_bundle, directory / "credential.json", has_ca="ca_file" in api)).encode() + b"\n"
    files = {
        output / "config/provider.toml": policy,
        output / "config/delivery.compose.json": composition,
        output / "config/validation-route.compose.json": composition,
    }
    if "ca_file" in api:
        files[output / "config/server-a-ca.crt"] = _read_input(
            input_root / Path(api["ca_file"]).relative_to("/"), 1048576, "the selected API CA certificate",
        )
    for path, content in files.items():
        with path.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)


def finalize_provider_inputs(config_output, secret_output, *, provider_uid=65532, provider_gid=65532):
    """Give runtime bind sources the UID and mode required inside the provider."""
    config_output, secret_output = Path(config_output), Path(secret_output)
    if (type(provider_uid) is not int or type(provider_gid) is not int
            or not 0 <= provider_uid < 2**32 or not 0 <= provider_gid < 2**32):
        raise ProviderInputFreezeRefused("Cannot finalize provider inputs: the runtime UID and GID must be valid non-negative integers.")
    if (config_output.is_symlink() or secret_output.is_symlink()
            or not config_output.is_dir() or not secret_output.is_dir()):
        raise ProviderInputFreezeRefused("Cannot finalize provider inputs: configuration and secret outputs must be regular directories.")

    runtime_files = [config_output / "provider.toml"]
    for path in (config_output / "server-a-ca.crt", config_output / "implementations"):
        if path.exists():
            if path.is_dir() and not path.is_symlink():
                for child in sorted(path.iterdir()):
                    if child.is_symlink() or not child.is_file() or child.suffix != ".toml":
                        raise ProviderInputFreezeRefused("Cannot finalize provider inputs: implementation configuration contains an unsupported entry.")
                    runtime_files.append(child)
            elif path.is_file() and not path.is_symlink():
                runtime_files.append(path)
            else:
                raise ProviderInputFreezeRefused("Cannot finalize provider inputs: a runtime configuration path is not a regular file or directory.")

    for directory, child_directories, filenames in os.walk(secret_output, topdown=True, followlinks=False):
        current = Path(directory)
        for name in child_directories:
            if (current / name).is_symlink():
                raise ProviderInputFreezeRefused("Cannot finalize provider inputs: the implementation secret tree contains a symlink.")
        for name in filenames:
            path = current / name
            if path.is_symlink():
                raise ProviderInputFreezeRefused("Cannot finalize provider inputs: the implementation secret tree contains a symlink.")
            if not path.is_file():
                raise ProviderInputFreezeRefused("Cannot finalize provider inputs: the implementation secret tree contains a non-regular file.")
            runtime_files.append(path)

    for path in runtime_files:
        if path.is_symlink() or not path.is_file():
            raise ProviderInputFreezeRefused("Cannot finalize provider inputs: a runtime input is not a regular file.")
        try:
            os.chmod(path, 0o400, follow_symlinks=False)
            os.chown(path, provider_uid, provider_gid, follow_symlinks=False)
            status = path.stat(follow_symlinks=False)
        except OSError as cause:
            raise ProviderInputFreezeRefused("Cannot finalize provider inputs: runtime file ownership or permissions could not be set.") from cause
        if (status.st_uid, status.st_gid, status.st_mode & 0o777) != (provider_uid, provider_gid, 0o400):
            raise ProviderInputFreezeRefused("Cannot finalize provider inputs: runtime file ownership or permissions did not match the provider identity.")


def main(product: ProviderProduct, arguments: list[str]) -> int:
    try:
        match arguments:
            case ["capture", policy, api, output]:
                capture_provider_inputs(Path(policy), Path(api), Path(output))
            case ["paths", api, root]:
                fields = read_provider_api(Path(api))
                paths = [str(credential_directory(fields, Path(root)) / "credential.json")]
                if "ca_file" in fields:
                    paths.append(fields["ca_file"])
                sys.stdout.buffer.write(b"".join(os.fsencode(path) + b"\0" for path in paths))
            case ["identity", path]:
                print(json.dumps(signing_identity(Path(path))))
            case ["freeze", policy, api, output, runtime_bundle, root, identity]:
                freeze_provider_inputs(
                    product, Path(policy), Path(api), Path(output), Path(runtime_bundle),
                    input_root=Path("/grants"), credential_root=Path(root), identity_path=Path(identity),
                )
            case ["finalize", config, secrets, uid, gid]:
                finalize_provider_inputs(Path(config), Path(secrets), provider_uid=int(uid), provider_gid=int(gid))
            case _:
                print("Usage: provider-inputs capture POLICY API OUTPUT | paths API CREDENTIAL_ROOT | identity CREDENTIAL | freeze POLICY API OUTPUT RUNTIME_BUNDLE CREDENTIAL_ROOT IDENTITY | finalize CONFIG SECRETS UID GID", file=sys.stderr)
                return 2
    except Exception as error:
        print("Cannot freeze provider inputs; no replacement was started. Unpublished output may be partial.", file=sys.stderr)
        if type(error) in {ProviderInputFreezeRefused, CredentialRejected}:
            print(str(error), file=sys.stderr)
        print(diagnostic_text(
            json.dumps(failure_evidence(error, secrets=()), ensure_ascii=True), maximum_chars=8192,
        ), file=sys.stderr)
        return 2
    return 0
