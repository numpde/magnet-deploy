"""Freeze provider-owned API inputs and borrow the SDK's shared socket grants."""

from base64 import b64encode
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from provider_core.shared_grants import SharedGrants
import tomli_w

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.deployment_inputs import (
    ProviderInputFreezeRefused, capture_provider_inputs, finalize_provider_inputs,
    freeze_provider_inputs, read_provider_api, runtime_policy_bytes, signing_identity,
)
from magnet_provider_products.default import PRODUCT
import magnet_provider.deployment_inputs as deployment_inputs
from provider_core.api_config import MAX_CREDENTIAL_BYTES
from provider_core.validation.upstream.nmr.v1.credential import parse_provider_credential


def _credential(provider_ref="provider:selected"):
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    return canonical_json_bytes({
        "schema_id": "nmr.provider.private_signing_credential.v1",
        "algorithm": "ed25519", "profile": "run", "principal_ref": provider_ref,
        "credential_ref": "credential:selected-ed25519",
        "public_key_spki_der_b64": b64encode(key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).decode(),
        "private_key_pkcs8_pem": key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(),
    }) + b"\n"


def _grant(root, original, content):
    path = root / Path(original).relative_to("/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o600)
    return path


class DeploymentInputsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.grants, self.output = self.root / 'grants', self.root / 'output'
        (self.output / 'config').mkdir(parents=True)
        (self.output / 'secrets').mkdir()
        self.policy, self.api = (self.root / name for name in ('provider.toml', 'api.toml'))
        policy = Path('/reviewed-root/config/provider.toml.example').read_text()
        self.policy.write_text(policy.replace('replace-with-shared-delivery-project', 'fixture-delivery').replace('socket_group_id = 1', 'socket_group_id = 65531'))
        self.api_document = {'api': {
            'origin': 'https://api.example.test', 'profile': 'run', 'topology': 'dev-local',
            'provider_ref': 'provider:selected', 'credential_file': '/private/credentials/api.example.test/run/selected/credential.json',
            'ca_file': '/private/ca.pem', 'exchange_seconds': 17, 'retirement_seconds': 3,
        }}
        self.api.write_text(tomli_w.dumps(self.api_document))
        self.api.chmod(0o600)
        self.credential, self.ca = _credential(), b'synthetic CA snapshot\n'
        _grant(self.grants, '/private/credentials/api.example.test/run/selected/credential.json', self.credential)
        _grant(self.grants, '/private/ca.pem', self.ca)
        self.identity = self.root / 'signing-identity.json'
        self.credential_root = Path('/private/credentials')
        self.bundle = Path('/private/frozen-generation')

    def freeze(self):
        self.identity.write_text(json.dumps(signing_identity(self.grants / self.api_document['api']['credential_file'].lstrip('/'))))
        freeze_provider_inputs(
            PRODUCT, self.policy, self.api, self.output, self.bundle,
            input_root=self.grants, credential_root=self.credential_root, identity_path=self.identity,
        )

    def assert_no_outputs(self):
        self.assertEqual([], list((self.output / 'config').iterdir()))
        self.assertEqual([], list((self.output / 'secrets').iterdir()))

    def test_freeze_pins_public_identity_and_binds_original_key_without_copying_it(self):
        self.freeze()
        config = (self.output / 'config/provider.toml').read_bytes()
        configured = PRODUCT.configure(config)
        self.assertEqual('provider:selected', configured.signing_identity.provider_ref)
        self.assertEqual('credential:selected-ed25519', configured.signing_identity.credential_ref)
        self.assertEqual('https://api.example.test', configured.shared.server_a_origin)
        self.assertEqual('/run/nmr-api-proxy/proxy.sock', configured.shared.server_a_proxy_socket)
        self.assertEqual(Path('/run/nmr-api-outbox/http.sock'), configured.shared.delivery.endpoint.socket_path)
        self.assertEqual(65531, configured.shared.delivery.endpoint.socket_group_id)
        self.assertFalse((self.output / 'secrets/provider.signing.private.json').exists())
        self.assertEqual(self.ca, (self.output / 'config/server-a-ca.crt').read_bytes())
        main = json.loads((self.output / 'config/delivery.compose.json').read_bytes())
        validation = json.loads((self.output / 'config/validation-route.compose.json').read_bytes())
        grants = SharedGrants('fixture-delivery', 65531).compose()
        self.assertEqual(main, validation)
        self.assertEqual({'provider'}, set(main['services']))
        self.assertEqual(grants['volumes'], main['volumes'])
        self.assertEqual(grants['group_add'], main['services']['provider']['group_add'])
        self.assertIn({
            'type': 'bind', 'source': self.api_document['api']['credential_file'],
            'target': '/run/secrets/magnet-provider/provider.signing.private.json',
            'read_only': True, 'bind': {'create_host_path': False},
        }, main['services']['provider']['volumes'])
        for mount in grants['mounts']:
            self.assertIn(mount, main['services']['provider']['volumes'])
        self.assertNotIn('networks', main)
        _grant(self.grants, '/private/credentials/api.example.test/run/selected/credential.json', b'replaced')
        _grant(self.grants, '/private/ca.pem', b'replaced')
        self.assertEqual(config, (self.output / 'config/provider.toml').read_bytes())
        self.assertFalse((self.output / 'secrets/provider.signing.private.json').exists())
        self.assertEqual(self.ca, (self.output / 'config/server-a-ca.crt').read_bytes())

    def test_mismatch_and_missing_ca_refuse_before_any_output(self):
        credential = _grant(self.grants, '/private/credentials/api.example.test/run/selected/credential.json', _credential('provider:other'))
        with self.assertRaisesRegex(ProviderInputFreezeRefused, 'profile and provider'):
            self.freeze()
        self.assert_no_outputs()
        credential.write_bytes(self.credential)
        (self.grants / 'private/ca.pem').unlink()
        with self.assertRaisesRegex(ProviderInputFreezeRefused, 'CA certificate'):
            self.freeze()
        self.assert_no_outputs()

    def test_credential_from_another_store_namespace_is_refused(self):
        self.identity.write_text(json.dumps(signing_identity(self.grants / self.api_document['api']['credential_file'].lstrip('/'))))
        self.api_document['api']['origin'] = 'https://other-api.example.test'
        self.api.write_text(tomli_w.dumps(self.api_document))
        with self.assertRaisesRegex(ProviderInputFreezeRefused, 'credential_file must be'):
            freeze_provider_inputs(
                PRODUCT, self.policy, self.api, self.output, self.bundle,
                input_root=self.grants, credential_root=self.credential_root, identity_path=self.identity,
            )
        self.assert_no_outputs()

    def test_provider_api_paths_reject_unsafe_docker_mount_values(self):
        for path in ('relative', '//private/key', '/private/../key', '/private/key,other', '/private/key\nother'):
            with self.subTest(path=path):
                self.api_document['api']['credential_file'] = path
                self.api.write_text(tomli_w.dumps(self.api_document))
                with self.assertRaises(ProviderInputFreezeRefused):
                    read_provider_api(self.api)
                self.assert_no_outputs()

    def test_nonprivate_credential_and_symlink_refuse_before_output(self):
        credential = self.grants / 'private/credentials/api.example.test/run/selected/credential.json'
        credential.chmod(0o644)
        with self.assertRaises(ProviderInputFreezeRefused) as caught:
            self.freeze()
        self.assert_no_outputs()
        self.assertIn("0o644", str(caught.exception))
        self.assertIn("0o400", str(caught.exception))
        self.assertIn("0o600", str(caught.exception))
        credential.unlink()
        credential.symlink_to(self.api)
        with self.assertRaises(ProviderInputFreezeRefused):
            self.freeze()
        self.assert_no_outputs()

    def test_capture_checks_private_input_before_writing_snapshots(self):
        captured = self.root / 'captured'
        captured.mkdir()
        self.api.chmod(0o644)
        with self.assertRaises(ProviderInputFreezeRefused):
            capture_provider_inputs(self.policy, self.api, captured)
        self.assertEqual([], list(captured.iterdir()))
        self.api.chmod(0o600)
        capture_provider_inputs(self.policy, self.api, captured)
        for name in ('provider-policy.toml', 'provider-api.toml'):
            self.assertEqual(0o600, (captured / name).stat().st_mode & 0o777)

    def test_shared_grants_failure_is_rendered_without_private_paths(self):
        self.policy.write_text(self.policy.read_text().replace('project = "fixture-delivery"', 'project = "invalid project"'))
        error = io.StringIO()
        actual = freeze_provider_inputs
        def freeze_with_grants(*args, **kwargs):
            self.identity.write_text(json.dumps(signing_identity(self.grants / self.api_document['api']['credential_file'].lstrip('/'))))
            return actual(*args, **(kwargs | {'input_root': self.grants, 'credential_root': self.credential_root, 'identity_path': self.identity}))
        with patch.object(deployment_inputs, 'freeze_provider_inputs', side_effect=freeze_with_grants), redirect_stderr(error):
            status = deployment_inputs.main(PRODUCT, ['freeze', str(self.policy), str(self.api), str(self.output), str(self.bundle), str(self.credential_root), str(self.identity)])
        self.assertEqual(2, status)
        self.assertIn('provider socket grants', error.getvalue())
        self.assertNotIn(str(self.root), error.getvalue())
        self.assert_no_outputs()

    def test_invalid_credential_reaches_freezer_cli_without_private_contents(self):
        document = json.loads(self.credential)
        document['private_key_pkcs8_pem'] = 'PRIVATE_KEY_MARKER'
        _grant(self.grants, '/private/credentials/api.example.test/run/selected/credential.json', canonical_json_bytes(document) + b'\n')
        error = io.StringIO()
        actual = freeze_provider_inputs
        def freeze_with_grants(*args, **kwargs):
            self.identity.write_text(json.dumps(signing_identity(self.grants / self.api_document['api']['credential_file'].lstrip('/'))))
            return actual(*args, **(kwargs | {'input_root': self.grants, 'credential_root': self.credential_root, 'identity_path': self.identity}))
        with patch.object(deployment_inputs, 'freeze_provider_inputs', side_effect=freeze_with_grants), redirect_stderr(error):
            status = deployment_inputs.main(PRODUCT, ['freeze', str(self.policy), str(self.api), str(self.output), str(self.bundle), str(self.credential_root), str(self.identity)])
        self.assertEqual(2, status)
        self.assertIn('private_key_pkcs8_pem', error.getvalue())
        self.assertIn('decode', error.getvalue())
        self.assertNotIn('PRIVATE_KEY_MARKER', error.getvalue())
        self.assertNotIn(str(self.root), error.getvalue())
        self.assert_no_outputs()

    def test_private_identity_and_socket_fields_cannot_be_injected_into_policy(self):
        policy = tomllib.loads(self.policy.read_text())
        api = self.api_document['api']
        credential = parse_provider_credential(self.credential, maximum_bytes=MAX_CREDENTIAL_BYTES)
        grants = SharedGrants('fixture-delivery', 65531)
        for field in ('server_a', 'signing_identity', 'schema_id'):
            with self.subTest(field=field), self.assertRaises(ProviderInputFreezeRefused):
                runtime_policy_bytes(tomli_w.dumps(policy | {field: 'unowned'}).encode(), api, credential, grants)
        for field, value in (('socket_path', '/other/socket'), ('socket_group_id', 1234)):
            candidate = tomllib.loads(self.policy.read_text())
            candidate['delivery'][field] = value
            with self.subTest(field=field), self.assertRaises(ProviderInputFreezeRefused):
                runtime_policy_bytes(tomli_w.dumps(candidate).encode(), api, credential, grants)

    def test_finalize_changes_runtime_files_but_keeps_host_compose_snapshots_private(self):
        self.freeze()
        (self.output / 'config/implementations').mkdir()
        (self.output / 'config/implementations/e01.toml').write_text('[binding]\n')
        implementation_secret = self.output / 'secrets/implementations/e01/credential.json'
        implementation_secret.parent.mkdir(parents=True)
        implementation_secret.write_text('private fixture\n')
        finalize_provider_inputs(
            self.output / 'config', self.output / 'secrets',
            provider_uid=os.getuid(), provider_gid=os.getgid(),
        )

        runtime_files = (
            self.output / 'config/provider.toml',
            self.output / 'config/server-a-ca.crt',
            self.output / 'config/implementations/e01.toml',
            implementation_secret,
        )
        for path in runtime_files:
            status = path.stat()
            self.assertEqual((os.getuid(), os.getgid(), 0o400),
                             (status.st_uid, status.st_gid, status.st_mode & 0o777))
        for name in ('delivery.compose.json', 'validation-route.compose.json'):
            status = (self.output / 'config' / name).stat()
            self.assertEqual((os.getuid(), 0o600), (status.st_uid, status.st_mode & 0o777))

    def test_finalize_rejects_symlinked_runtime_secret(self):
        self.freeze()
        target = self.output / 'secrets/provider.signing.private.json'
        target.symlink_to(self.api)
        with self.assertRaisesRegex(ProviderInputFreezeRefused, 'symlink'):
            finalize_provider_inputs(
                self.output / 'config', self.output / 'secrets',
                provider_uid=os.getuid(), provider_gid=os.getgid(),
            )
