"""Prove the default product's runtime endpoint projections."""

from pathlib import Path
import unittest

from magnet_provider_products.default import E01_WIRING


REVIEWED_ROOT = Path("/reviewed-root")
DEPLOYMENT_LABEL = (
    'io.magnet.deployment: "${PROVIDER_DEPLOYMENT:?set '
    'PROVIDER_DEPLOYMENT through make}"'
)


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

    def test_runner_session_mount_projection(self) -> None:
        provider = _read("models/e_01_jvae_nmrexp/provider/provider.compose.yml")
        runner = _read("models/e_01_jvae_nmrexp/runner/serve.compose.yml")
        runner_check = _read(
            "models/e_01_jvae_nmrexp/runner/serve-check.compose.yml"
        )
        volume = E01_WIRING.session_volume_name
        provider_mount = f"{volume}:{E01_WIRING.provider_session_directory}"
        runner_mount = f"{volume}:{E01_WIRING.runner_session_directory}"
        self.assertEqual(provider.count(provider_mount), 1)
        self.assertEqual(runner.count(runner_mount), 1)
        self.assertEqual(runner_check.count(runner_mount), 1)

    def test_base_provider_has_no_e01_runner_endpoint(self) -> None:
        provider = _read("compose/provider.yml")
        interpreter = str(E01_WIRING.interpreter_config_container_path)
        self.assertNotIn(interpreter, provider)
        session_mount = f":{E01_WIRING.provider_session_directory}\n"
        self.assertNotIn(session_mount, provider)
        self.assertNotIn("runner-session", provider)
        self.assertNotIn("      runner:\n", provider)

    def test_deployment_labels_belong_to_the_e01_contribution(self) -> None:
        base = _read("compose/provider-deployment.yml")
        contribution = _read("models/e_01_jvae_nmrexp/provider/provider.compose.yml")
        deployment = _read("scripts/provider-deployment.sh")
        volume = E01_WIRING.session_volume_name
        self.assertNotIn("  runner:\n", base)
        self.assertNotIn(f"  {volume}:\n", base)
        self.assertEqual(contribution.count(DEPLOYMENT_LABEL), 2)
        self.assertIn("  runner:\n    labels:\n      " + DEPLOYMENT_LABEL, contribution)
        self.assertIn(
            f"  {volume}:\n    labels:\n      " + DEPLOYMENT_LABEL,
            contribution,
        )
        ownership = f'"${{project}}_{volume}") expected={volume} ;;'
        self.assertEqual(deployment.count(ownership), 1)


def _read(relative_path: str) -> str:
    return (REVIEWED_ROOT / relative_path).read_text(encoding="utf-8")
