"""Prove the default product's runtime endpoint projections."""

from pathlib import Path
import subprocess
import unittest

from magnet_provider_products.default import E01_WIRING, PRODUCT


REVIEWED_ROOT = Path("/reviewed-root")
PRODUCT_DEPLOYMENT = REVIEWED_ROOT / "products/default/provider-deployment.toml"
E01_DEPLOYMENT = REVIEWED_ROOT / "models/e_01_jvae_nmrexp/provider/deployment.toml"
TOML_TO_BASH = REVIEWED_ROOT / "scripts/toml-to-bash.py"


class E01DeploymentWiringTests(unittest.TestCase):
    def test_binding_document_projection(self) -> None:
        contribution = _read("models/e_01_jvae_nmrexp/provider/provider.compose.yml")
        expected = str(E01_WIRING.binding_config_container_path)
        self.assertEqual(contribution.count(expected), 1)

    def test_interpreter_secret_projection(self) -> None:
        provider = _read("models/e_01_jvae_nmrexp/provider/provider.compose.yml")
        expected = str(E01_WIRING.interpreter_config_container_path)
        self.assertEqual(provider.count(expected), 1)

    def test_runner_endpoint_projection(self) -> None:
        runner = _read("models/e_01_jvae_nmrexp/runner/serve.sh")
        checker = _read("models/e_01_jvae_nmrexp/runner/serve_check.py")
        expected = str(E01_WIRING.runner_socket_path)
        self.assertEqual(runner.count(f"--socket-path {expected}"), 1)
        self.assertEqual(checker.count(f'"{expected}"'), 1)

    def test_product_declaration_matches_runtime_capability_order(self) -> None:
        self.assertEqual(_declared_capabilities(), _runtime_capabilities())

    def test_product_declaration_matches_its_compose_contributions(self) -> None:
        service = _query_one(E01_DEPLOYMENT, "runner_service")
        volume = _query_one(E01_DEPLOYMENT, "runner_volume")
        provider_path = E01_DEPLOYMENT.parent / "provider.compose.yml"
        check_path = E01_DEPLOYMENT.parent / "provider-check.compose.yml"
        provider = provider_path.read_text(encoding="utf-8")
        check = check_path.read_text(encoding="utf-8")
        runner = _read("models/e_01_jvae_nmrexp/runner/serve.compose.yml")
        runner_check = _read("models/e_01_jvae_nmrexp/runner/serve-check.compose.yml")
        self.assertEqual(provider.splitlines().count(f"  {service}:"), 1)
        self.assertEqual(check.splitlines().count(f"  {service}:"), 1)
        self.assertEqual(provider.splitlines().count(f"  {volume}:"), 1)
        self.assertEqual(provider.count(f"- {volume}:/run/magnet/"), 1)
        for contribution in (runner, runner_check):
            self.assertEqual(contribution.splitlines().count(f"  {service}:"), 1)
            self.assertEqual(contribution.count(f"- {volume}:/run/magnet"), 1)

    def test_product_input_names_match_the_e01_contribution(self) -> None:
        contribution = (E01_DEPLOYMENT.parent / "provider.compose.yml").read_text(
            encoding="utf-8"
        )
        for name in ("binding_config_environment", "secret_input_environment"):
            reference = f"${{{_query_one(E01_DEPLOYMENT, name)}:?"
            self.assertEqual(contribution.count(reference), 1)

    def test_base_provider_has_no_e01_runner_endpoint(self) -> None:
        provider = _read("compose/provider.yml")
        interpreter = str(E01_WIRING.interpreter_config_container_path)
        self.assertNotIn(interpreter, provider)
        session_mount = f":{E01_WIRING.provider_session_directory}\n"
        self.assertNotIn(session_mount, provider)
        self.assertNotIn("runner-session", provider)
        self.assertNotIn("      runner:\n", provider)

    def test_generic_proof_and_teardown_do_not_name_e01_runner(self) -> None:
        for path in ("compose/provider-check.yml", "compose/provider-teardown.yml"):
            self.assertNotIn("runner-e01", _read(path))
            self.assertNotIn("  runner:\n", _read(path))


def _read(relative_path: str) -> str:
    return (REVIEWED_ROOT / relative_path).read_text(encoding="utf-8")


def _query(mode: str, source: Path, *keys: str) -> list[str]:
    completed = subprocess.run(
        ["python", "-B", "-P", str(TOML_TO_BASH), mode, str(source), *keys],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.splitlines()


def _query_one(source: Path, *keys: str) -> str:
    values = _query("string", source, *keys)
    if len(values) != 1:
        raise AssertionError("TOML adapter did not return one string")
    return values[0]


def _declared_capabilities() -> list[tuple[str, str]]:
    manifests = _query("strings", PRODUCT_DEPLOYMENT, "capability_manifests")
    return [
        (
            _query_one(REVIEWED_ROOT / manifest, "capability_key"),
            _query_one(REVIEWED_ROOT / manifest, "runner_ref"),
        )
        for manifest in manifests
    ]


def _runtime_capabilities() -> list[tuple[str, str]]:
    return [
        (
            registration.definition.identity.key,
            registration.definition.identity.runner_ref,
        )
        for registration in PRODUCT.registrations
    ]
