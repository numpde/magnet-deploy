from base64 import b64encode
from copy import deepcopy
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import tomllib
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from provider_core.deployment_binding import BindingDefinitionRejected, parse_deployment_bindings
from provider_core.deployment_route import NamedRouteVolume, RouteProjectionRejected, render_api_route
import tomli_w

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.deployment_inputs import ProviderInputFreezeRefused, capture_policy_and_definition, delivery_compose, freeze_provider_inputs, runtime_policy_bytes
from provider_core.credential import parse_provider_credential
from magnet_provider_products.default import PRODUCT
import magnet_provider.deployment_inputs as deployment_inputs
from unittest.mock import patch


_IMAGE = 'sha256:' + 'a' * 64
_PROJECT = 'magnet-deploy-provider-fixture'
_VALIDATION_PROJECT = _PROJECT + '-validation'


def _route(binding):
    return render_api_route(binding, image=_IMAGE, interpreter='/usr/local/bin/python',
                            namespace=_PROJECT, uid=65532, gid=65532,
                            storage=NamedRouteVolume(), input_sources={}, service_name='api')


def _credential(provider_ref="provider:selected"):
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    return canonical_json_bytes({
        "schema_id": "nmr.provider.private_signing_credential.v1",
        "algorithm": "ed25519", "profile": "run", "principal_ref": provider_ref,
        "credential_ref": "credential:selected-ed25519",
        "public_key_spki_der_b64": b64encode(key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).decode(),
        "private_key_pkcs8_pem": key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(),
    }) + b"\n"


def _definition():
    selected = {
        "name": "selected", "socket_path": "/usr/local/bin/api.sock",
        "api": {
            "origin": "https://api.example.test", "profile": "run", "topology": "dev-local",
            "provider_ref": "provider:selected", "credential_file": "/input/delivery-bindings.toml",
            "ca_file": "/usr/local/lib/python3.12/site-packages/magnet_provider/deployment_inputs.py",
            "exchange_seconds": 17, "retirement_seconds": 3,
        },
        "route": {"mode": "mapped", "interface": "lo", "log_level": "INFO", "addresses": ["api.example.test=192.0.2.10"]},
    }
    unselected = deepcopy(selected)
    unselected["name"] = "unselected"
    unselected["api"].update(provider_ref="provider:unselected", credential_file="/unselected/missing-credential", ca_file="/unselected/missing-ca")
    return {
        "project": "fixture-delivery", "uid": 65532, "gid": 65531,
        "request_seconds": 1, "retry_initial_seconds": 0.01, "retry_max_seconds": 0.1,
        "limits": {"provider_items": 1, "provider_bytes": 4096, "total_items": 2, "total_bytes": 8192},
        "bindings": [selected, unselected],
    }


def _encode(document):
    return tomli_w.dumps(document).encode()


def _grant(root, original, content):
    path = root / Path(original).relative_to("/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o600)
    return path


class DeploymentInputsTests(unittest.TestCase):
    def test_validation_project_must_be_distinct_and_admitted_before_writing(self):
        for validation_project, exception in (
            (_PROJECT, ProviderInputFreezeRefused),
            ('Invalid Project', RouteProjectionRejected),
        ):
            with self.subTest(validation_project=validation_project):
                with self.assertRaises(exception):
                    freeze_provider_inputs(
                        PRODUCT, self.policy, self.definition, 'selected', self.output, self.runtime_bundle,
                        input_root=self.grants, provider_image=_IMAGE, project=_PROJECT, deployment='fixture',
                        validation_project=validation_project,
                    )
                self.assert_no_outputs()

    def test_invalid_route_image_refusal_is_rendered_without_private_paths(self):
        error = io.StringIO()
        with redirect_stderr(error):
            status = deployment_inputs.main(PRODUCT, [
                'freeze', str(self.policy), str(self.definition), 'selected',
                str(self.output), str(self.runtime_bundle), 'not-an-image-id', _PROJECT, 'fixture', _VALIDATION_PROJECT,
            ])
        self.assertEqual(status, 2)
        self.assertIn('immutable full image ID', error.getvalue())
        self.assertNotIn(str(self.root), error.getvalue())
        self.assert_no_outputs()

    def test_paths_include_only_the_selected_external_resolver(self):
        selected, unselected = self.document["bindings"]
        selected["route"] = {
            "mode": "external", "interface": "lo", "log_level": "INFO",
            "resolver_file": "/selected/resolv.conf",
        }
        unselected["route"] = {
            "mode": "external", "interface": "lo", "log_level": "INFO",
            "resolver_file": "/unselected/resolv.conf",
        }
        self.definition.write_bytes(_encode(self.document))
        output = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        self.addCleanup(output.close)
        with patch.object(deployment_inputs.sys, "stdout", output):
            status = deployment_inputs.main(PRODUCT, ["paths", str(self.definition), "selected"])
        self.assertEqual(status, 0)
        self.assertEqual(output.buffer.getvalue().split(b"\0")[:-1], sorted({
            selected["api"]["credential_file"].encode(), selected["api"]["ca_file"].encode(),
            b"/selected/resolv.conf",
        }))

    def test_freeze_captures_only_the_selected_external_resolver(self):
        selected, unselected = self.document["bindings"]
        selected["route"] = {
            "mode": "external", "interface": "lo", "log_level": "INFO",
            "resolver_file": "/selected/resolv.conf",
        }
        unselected["route"] = {
            "mode": "external", "interface": "lo", "log_level": "INFO",
            "resolver_file": "/unselected/missing-resolv.conf",
        }
        self.definition.write_bytes(_encode(self.document))
        original = b"nameserver 192.0.2.53\noptions timeout:1\n"
        source = _grant(self.grants, selected["route"]["resolver_file"], original)

        self.freeze()

        frozen = self.output / "config/api-resolv.conf"
        self.assertEqual(frozen.read_bytes(), original)
        source.write_bytes(b"nameserver 192.0.2.54\n")
        self.assertEqual(frozen.read_bytes(), original)

    def test_missing_or_nonregular_selected_resolver_refuses_before_output(self):
        selected, unselected = self.document["bindings"]
        selected["route"] = {
            "mode": "external", "interface": "lo", "log_level": "INFO",
            "resolver_file": "/selected/resolv.conf",
        }
        unselected["route"] = {
            "mode": "external", "interface": "lo", "log_level": "INFO",
            "resolver_file": "/unselected/missing-resolv.conf",
        }
        self.definition.write_bytes(_encode(self.document))
        source = self.grants / "selected/resolv.conf"
        source.parent.mkdir(parents=True)
        for kind in ("missing", "directory", "symlink"):
            with self.subTest(kind=kind):
                if kind == "directory":
                    source.mkdir()
                elif kind == "symlink":
                    source.symlink_to(self.grants / "unselected/missing-resolv.conf")
                with self.assertRaisesRegex(ProviderInputFreezeRefused, "selected API resolver"):
                    self.freeze()
                self.assert_no_outputs()
                if kind == "directory":
                    source.rmdir()
                elif kind == "symlink":
                    source.unlink()
        self.assertFalse((self.grants / "unselected/missing-resolv.conf").exists())

    def test_shared_credential_failure_reaches_the_freezer_cli_without_private_cause(self):
        marker = "private-key-input-marker"
        document = json.loads(self.credential)
        document["private_key_pkcs8_pem"] = marker
        selected = self.document["bindings"][0]["api"]["credential_file"]
        (self.grants / Path(selected).relative_to("/")).write_bytes(canonical_json_bytes(document) + b"\n")

        def freeze_with_grants(*args, **kwargs):
            return freeze_provider_inputs(*args, **(kwargs | {"input_root": self.grants}))

        error = io.StringIO()
        with patch.object(deployment_inputs, "freeze_provider_inputs", side_effect=freeze_with_grants), redirect_stderr(error):
            status = deployment_inputs.main(PRODUCT, [
                "freeze", str(self.policy), str(self.definition), "selected",
                str(self.output), str(self.runtime_bundle), _IMAGE, _PROJECT, "fixture", _VALIDATION_PROJECT,
            ])
        self.assertEqual(status, 2)
        self.assertIn("signing credential", error.getvalue())
        self.assertIn("PEM", error.getvalue())
        self.assertNotIn(marker, error.getvalue())
        self.assert_no_outputs()

    def test_capture_admits_source_metadata_before_normalizing_the_snapshot(self):
        output = self.root / "captured"
        output.mkdir()
        self.definition.chmod(0o666)
        with self.assertRaisesRegex(ProviderInputFreezeRefused, "group/other writes"):
            capture_policy_and_definition(self.policy, self.definition, output)
        self.assertEqual(list(output.iterdir()), [])
        self.definition.chmod(0o600)
        original = self.definition.read_bytes()
        capture_policy_and_definition(self.policy, self.definition, output)
        self.definition.write_bytes(b"changed original")
        self.assertEqual((output / "delivery-bindings.toml").read_bytes(), original)
        self.assertEqual((output / "provider-policy.toml").read_bytes(), self.policy.read_bytes())
        self.assertEqual((output / "delivery-bindings.toml").stat().st_mode & 0o777, 0o600)

    def test_host_loopback_mapping_uses_gateway_and_preserves_origin_and_trust(self):
        selected = self.document["bindings"][0]
        selected["route"]["addresses"] = ["api.example.test=127.0.0.1"]
        self.definition.write_bytes(_encode(self.document))
        self.freeze()
        overlay = json.loads((self.output / "config/delivery.compose.json").read_bytes())
        self.assertEqual(overlay["services"]["provider"]["extra_hosts"], {"api.example.test": "host-gateway"})
        policy = tomllib.loads((self.output / "config/provider.toml").read_text())
        self.assertEqual(policy["server_a"]["origin"], "https://api.example.test")
        self.assertEqual((self.output / "secrets/provider.signing.private.json").read_bytes(), self.credential)
        self.assertEqual((self.output / "config/server-a-ca.crt").read_bytes(), self.ca)
        selected["route"].update(mode="local", network_id="a" * 64,
                                 addresses=["api.example.test=172.18.0.5"])
        binding = parse_deployment_bindings(_encode(self.document)).selected("selected")
        local = delivery_compose(binding, self.runtime_bundle, _route(binding), 'fixture')
        self.assertEqual(local["services"]["provider"]["extra_hosts"], {"api.example.test": "172.18.0.5"})
        self.assertEqual(local["networks"]["provider-api"], {"external": True, "name": "a" * 64})

    def test_unreachable_addresses_refuse_before_reading_grants_or_writing(self):
        selected = self.document["bindings"][0]
        credential = self.grants / Path(selected["api"]["credential_file"]).relative_to("/")
        credential.unlink()
        for origin, address, mode, message in (
            ("https://0.0.0.0", "0.0.0.0=0.0.0.0", "mapped", "unspecified address"),
            ("https://api.example.test", "api.example.test=0.0.0.0", "mapped", "unspecified address"),
            ("https://127.0.0.1", "127.0.0.1=127.0.0.1", "local", "loopback belongs to this proxy"),
        ):
            with self.subTest(origin=origin):
                selected["api"]["origin"] = origin
                selected["route"]["addresses"] = [address]
                selected["route"]["mode"] = mode
                if mode == "local":
                    selected["route"]["network_id"] = "a" * 64
                self.definition.write_bytes(_encode(self.document))
                with self.assertRaisesRegex(BindingDefinitionRejected, message):
                    self.freeze()
                self.assert_no_outputs()

    def test_external_route_uses_frozen_resolver_for_proxy(self):
        selected = self.document["bindings"][0]
        selected["route"] = {
            "mode": "external", "interface": "lo", "log_level": "INFO",
            "resolver_file": "/selected/publisher-resolv.conf",
        }
        self.definition.write_bytes(_encode(self.document))
        output = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        self.addCleanup(output.close)
        with patch.object(deployment_inputs.sys, "stdout", output):
            status = deployment_inputs.main(PRODUCT, ["paths", str(self.definition), "selected"])
        self.assertEqual(status, 0)
        self.assertEqual(output.buffer.getvalue().split(b"\0")[:-1], sorted({
            selected["api"]["credential_file"].encode(), selected["api"]["ca_file"].encode(),
            selected["route"]["resolver_file"].encode(),
        }))
        _grant(self.grants, selected["route"]["resolver_file"], b"nameserver 192.0.2.53\n")
        self.freeze()
        overlay = json.loads((self.output / "config/delivery.compose.json").read_bytes())
        provider = overlay["services"]["provider"]
        for field in ("extra_hosts", "networks", "network_mode", "ports"):
            self.assertNotIn(field, provider)
        self.assertNotIn("networks", overlay)
        self.assertEqual(len(provider["volumes"]), 3)
        proxy = next(service for service in overlay['services'].values()
                     if service.get('labels', {}).get('org.nmr-provider-tools.route-role') == 'proxy')
        self.assertIn({'type': 'bind', 'source': str(self.runtime_bundle / 'config/api-resolv.conf'),
                       'target': '/etc/resolv.conf', 'read_only': True,
                       'bind': {'create_host_path': False}}, proxy['volumes'])
        policy = tomllib.loads((self.output / "config/provider.toml").read_text())
        self.assertEqual(policy["server_a"]["origin"], "https://api.example.test")
        self.assertEqual((self.output / "secrets/provider.signing.private.json").read_bytes(), self.credential)
        self.assertEqual((self.output / "config/server-a-ca.crt").read_bytes(), self.ca)

    def test_refuses_nonprivate_credential_and_overlong_projected_socket_before_writing(self):
        selected = self.document["bindings"][0]
        credential = self.grants / Path(selected["api"]["credential_file"]).relative_to("/")
        credential.chmod(0o644)
        with self.assertRaisesRegex(ProviderInputFreezeRefused, "0400 or 0600"):
            self.freeze()
        self.assert_no_outputs()
        credential.chmod(0o600)
        selected["socket_path"] = "/x/" + "a" * 100
        self.definition.write_bytes(_encode(self.document))
        with self.assertRaisesRegex(ProviderInputFreezeRefused, "shorter socket filename"):
            self.freeze()
        self.assert_no_outputs()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.grants, self.output = self.root / "grants", self.root / "output"
        (self.output / "config").mkdir(parents=True)
        (self.output / "secrets").mkdir()
        self.definition, self.policy = self.root / "bindings.toml", self.root / "provider-policy.toml"
        self.document = _definition()
        self.definition.write_bytes(_encode(self.document))
        policy = tomllib.loads(Path("/reviewed-root/config/provider.toml.example").read_text())
        policy["delivery"] = {"exchange_seconds": 41, "retirement_seconds": 7}
        self.policy.write_bytes(_encode(policy))
        self.credential, self.ca = _credential(), b"synthetic CA snapshot\n"
        selected = self.document["bindings"][0]
        _grant(self.grants, selected["api"]["credential_file"], self.credential)
        _grant(self.grants, selected["api"]["ca_file"], self.ca)
        self.runtime_bundle = Path("/private/frozen-generation")

    def freeze(self):
        freeze_provider_inputs(PRODUCT, self.policy, self.definition, "selected", self.output, self.runtime_bundle,
                               input_root=self.grants, provider_image=_IMAGE, project=_PROJECT, deployment='fixture',
                               validation_project=_VALIDATION_PROJECT)

    def assert_no_outputs(self):
        self.assertEqual(list((self.output / "config").iterdir()), [])
        self.assertEqual(list((self.output / "secrets").iterdir()), [])

    def test_freezes_selected_mirrored_grants_and_preserves_exact_snapshot(self):
        self.freeze()
        config_path = self.output / "config/provider.toml"
        frozen = config_path.read_bytes()
        configured = PRODUCT.configure(frozen)
        shared = configured.shared
        self.assertEqual(configured.signing_identity.provider_ref, "provider:selected")
        self.assertEqual(configured.signing_identity.credential_ref, "credential:selected-ed25519")
        self.assertEqual(shared.server_a_origin, "https://api.example.test")
        self.assertEqual(shared.server_a_http_io_timeout_seconds, 17)
        self.assertEqual(shared.server_a_retirement_seconds, 3)
        self.assertEqual(shared.server_a_topology, "dev-local")
        self.assertEqual((shared.delivery.exchange_seconds, shared.delivery.retirement_seconds), (41, 7))
        self.assertEqual(shared.delivery.endpoint.socket_group_id, 65531)
        self.assertEqual(shared.delivery.endpoint.socket_path, Path("/run/shared-delivery/api.sock"))
        self.assertEqual((self.output / "secrets/provider.signing.private.json").read_bytes(), self.credential)
        self.assertEqual((self.output / "config/server-a-ca.crt").read_bytes(), self.ca)
        binding = parse_deployment_bindings(self.definition.read_bytes()).selected("selected")
        self.assertEqual(json.loads((self.output / "config/delivery.compose.json").read_bytes()),
                         delivery_compose(binding, self.runtime_bundle, _route(binding), 'fixture'))
        selected = self.document["bindings"][0]
        _grant(self.grants, selected["api"]["credential_file"], b"replaced")
        _grant(self.grants, selected["api"]["ca_file"], b"replaced")
        self.definition.write_bytes(b"replaced definition\n")
        self.assertEqual(config_path.read_bytes(), frozen)
        self.assertEqual((self.output / "secrets/provider.signing.private.json").read_bytes(), self.credential)
        self.assertEqual((self.output / "config/server-a-ca.crt").read_bytes(), self.ca)

    def test_displaced_operator_authority_is_rejected(self):
        source = tomllib.loads(self.policy.read_text())
        binding = parse_deployment_bindings(self.definition.read_bytes()).selected("selected")
        identity = parse_provider_credential(self.credential)
        for field in ("server_a", "signing_identity", "schema_id"):
            with self.subTest(field=field), self.assertRaises(ProviderInputFreezeRefused):
                runtime_policy_bytes(_encode(source | {field: "unowned"}), binding, identity, _route(binding).client_socket)
        for field, value in (("socket_path", "/other/api.sock"), ("socket_group_id", 1234)):
            policy = deepcopy(source)
            policy["delivery"][field] = value
            with self.subTest(field=field), self.assertRaises(ProviderInputFreezeRefused):
                runtime_policy_bytes(_encode(policy), binding, identity, _route(binding).client_socket)

    def test_mismatch_and_missing_ca_refuse_before_writing(self):
        selected = self.document["bindings"][0]
        credential = _grant(self.grants, selected["api"]["credential_file"], _credential("provider:other"))
        with self.assertRaisesRegex(ProviderInputFreezeRefused, "profile and provider"):
            self.freeze()
        self.assert_no_outputs()
        credential.write_bytes(self.credential)
        (self.grants / Path(selected["api"]["ca_file"]).relative_to("/")).unlink()
        with self.assertRaisesRegex(ProviderInputFreezeRefused, "CA certificate"):
            self.freeze()
        self.assert_no_outputs()

    def test_overlay_grants_external_ipc_and_selected_route(self):
        binding = parse_deployment_bindings(self.definition.read_bytes()).selected("selected")
        overlay = delivery_compose(binding, self.runtime_bundle, _route(binding), 'fixture')
        provider = overlay["services"]["provider"]
        self.assertEqual(provider["group_add"], ["65531"])
        self.assertEqual(overlay["volumes"]["shared-delivery"], {"external": True, "name": binding.ipc_volume})
        self.assertIn({"type": "volume", "source": "shared-delivery", "target": "/run/shared-delivery", "read_only": True}, provider["volumes"])
        self.assertIn({"type": "bind", "source": "/private/frozen-generation/config/server-a-ca.crt", "target": "/run/config/magnet-provider/server-a-ca.crt", "read_only": True}, provider["volumes"])
        self.assertEqual(provider["extra_hosts"], {"api.example.test": "192.0.2.10"})
        self.assertNotIn("networks", overlay)
        self.document["bindings"][0]["route"].update(mode="local", network_id="a" * 64)
        local = parse_deployment_bindings(_encode(self.document)).selected("selected")
        self.assertEqual(delivery_compose(local, self.runtime_bundle, _route(local), 'fixture')["networks"]["provider-api"], {"external": True, "name": "a" * 64})
