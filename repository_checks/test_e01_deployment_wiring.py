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

    def test_runner_service_projection(self) -> None:
        service = E01_WIRING.runner_service_name
        paths = (
            "models/e_01_jvae_nmrexp/runner/serve.compose.yml",
            "models/e_01_jvae_nmrexp/runner/serve-check.compose.yml",
            "models/e_01_jvae_nmrexp/provider/provider-check.compose.yml",
        )
        for path in paths:
            self.assertEqual(_read(path).count(f"  {service}:\n"), 1)

    def test_every_runner_target_projects_the_service(self) -> None:
        service = E01_WIRING.runner_service_name
        targets = tuple(
            REVIEWED_ROOT.glob(
                "models/e_01_jvae_nmrexp/runner/targets/*/serve.compose.yml"
            )
        )
        self.assertTrue(targets)
        for target in targets:
            self.assertEqual(
                target.read_text(encoding="utf-8").count(f"  {service}:\n"), 1
            )

    def test_provider_depends_on_the_selected_runner_service(self) -> None:
        provider = _read("models/e_01_jvae_nmrexp/provider/provider.compose.yml")
        service = E01_WIRING.runner_service_name
        dependency = f"      {service}:\n        condition: service_started"
        self.assertEqual(provider.count(dependency), 1)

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
        service = E01_WIRING.runner_service_name
        self.assertIn(f"  {service}:\n    labels:\n      " + DEPLOYMENT_LABEL, contribution)
        self.assertIn(
            f"  {volume}:\n    labels:\n      " + DEPLOYMENT_LABEL,
            contribution,
        )
        ownership = f'"${{project}}_{volume}") expected={volume} ;;'
        self.assertEqual(deployment.count(ownership), 1)
        self.assertEqual(
            deployment.count(f"readonly e01_runner_service={service}"), 1
        )

    def test_generic_proof_and_teardown_do_not_name_e01_runner(self) -> None:
        service = E01_WIRING.runner_service_name
        for path in ("compose/provider-check.yml", "compose/provider-teardown.yml"):
            self.assertNotIn(service, _read(path))
            self.assertNotIn("  runner:\n", _read(path))


def _read(relative_path: str) -> str:
    return (REVIEWED_ROOT / relative_path).read_text(encoding="utf-8")
