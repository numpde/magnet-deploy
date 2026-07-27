"""Prove the default product's runtime endpoint projections."""

from pathlib import Path
import subprocess
import unittest

from magnet_provider_products.default import E01_WIRING


REVIEWED_ROOT = Path("/reviewed-root")
PRODUCT_DEPLOYMENT = REVIEWED_ROOT / "products/default/provider-deployment.bash"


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

    def test_product_declaration_matches_its_compose_contributions(self) -> None:
        service, volume, provider_path, check_path = _deployment_topology()
        provider = _read(provider_path)
        check = _read(check_path)
        runner = _read("models/e_01_jvae_nmrexp/runner/serve.compose.yml")
        runner_check = _read("models/e_01_jvae_nmrexp/runner/serve-check.compose.yml")
        self.assertEqual(provider.splitlines().count(f"  {service}:"), 1)
        self.assertEqual(check.splitlines().count(f"  {service}:"), 1)
        self.assertEqual(provider.splitlines().count(f"  {volume}:"), 1)
        self.assertEqual(provider.count(f"- {volume}:/run/magnet/"), 1)
        for contribution in (runner, runner_check):
            self.assertEqual(contribution.splitlines().count(f"  {service}:"), 1)
            self.assertEqual(contribution.count(f"- {volume}:/run/magnet"), 1)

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


def _deployment_topology() -> tuple[str, str, str, str]:
    capture = (
        'declare_provider_capability() { printf "%s\\n" "$@"; }; '
        'declare_provider_capability_inputs() { :; }; source "$1"'
    )
    completed = subprocess.run(
        ["bash", "-c", capture, "bash", str(PRODUCT_DEPLOYMENT)],
        check=True,
        capture_output=True,
        text=True,
    )
    service, volume, provider, check = completed.stdout.splitlines()
    return service, volume, provider, check
