"""Prove the default product's runtime endpoint projections."""

from pathlib import Path
import tomllib
from typing import cast
import unittest

from magnet_provider_products.default import E01_WIRING, PRODUCT


REVIEWED_ROOT = Path("/reviewed-root")
PRODUCT_DEPLOYMENT = REVIEWED_ROOT / "products/default/provider-deployment.toml"
PRODUCT_TARGETS = REVIEWED_ROOT / "products/default/deployment.toml.example"
E01_DEPLOYMENT = REVIEWED_ROOT / "models/e_01_jvae_nmrexp/provider/deployment.toml"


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

    def test_deployment_documents_select_the_runtime_product(self) -> None:
        for document in (PRODUCT_DEPLOYMENT, PRODUCT_TARGETS):
            self.assertEqual(
                _toml_string(document, "product_id"), PRODUCT.product_id
            )

    def test_runner_service_matches_every_compose_contribution(self) -> None:
        service = _toml_string(E01_DEPLOYMENT, "runner_service")
        runner_directory = REVIEWED_ROOT / "models/e_01_jvae_nmrexp/runner"
        paths = (
            E01_DEPLOYMENT.parent / "provider.compose.yml",
            E01_DEPLOYMENT.parent / "provider-check.compose.yml",
            runner_directory / "serve.compose.yml",
            runner_directory / "serve-check.compose.yml",
            *sorted(runner_directory.glob("targets/*/serve.compose.yml")),
        )
        for path in paths:
            contribution = _read_path(path)
            self.assertEqual(contribution.splitlines().count(f"  {service}:"), 1)

    def test_runner_volume_matches_its_compose_contributions(self) -> None:
        volume = _toml_string(E01_DEPLOYMENT, "runner_volume")
        runner_directory = REVIEWED_ROOT / "models/e_01_jvae_nmrexp/runner"
        provider = _read_path(E01_DEPLOYMENT.parent / "provider.compose.yml")
        runner = _read_path(runner_directory / "serve.compose.yml")
        runner_check = _read_path(runner_directory / "serve-check.compose.yml")
        for contribution in (provider, runner):
            self.assertEqual(contribution.splitlines().count(f"  {volume}:"), 1)
        provider_mount = f"- {volume}:{E01_WIRING.provider_session_directory}"
        runner_mount = f"- {volume}:{E01_WIRING.runner_session_directory}"
        self.assertEqual(provider.count(provider_mount), 1)
        for contribution in (runner, runner_check):
            self.assertEqual(contribution.count(runner_mount), 1)

    def test_product_input_names_match_the_e01_contribution(self) -> None:
        contribution = (E01_DEPLOYMENT.parent / "provider.compose.yml").read_text(
            encoding="utf-8"
        )
        for name in ("binding_config_environment", "secret_input_environment"):
            reference = f"${{{_toml_string(E01_DEPLOYMENT, name)}:?"
            self.assertEqual(contribution.count(reference), 1)

    def test_runner_input_names_match_the_e01_contributions(self) -> None:
        runner = _read("models/e_01_jvae_nmrexp/runner/serve.compose.yml")
        cuda = _read(
            "models/e_01_jvae_nmrexp/runner/targets/cuda13-x86_64/serve.compose.yml"
        )
        image = _toml_string(E01_DEPLOYMENT, "runner_image_environment")
        gpu = _toml_string(E01_DEPLOYMENT, "gpu_device_environment")
        self.assertEqual(runner.count(f"${{{image}:?"), 1)
        self.assertEqual(cuda.count(f"${{{gpu}:?"), 1)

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
    return _read_path(REVIEWED_ROOT / relative_path)


def _read_path(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _toml_value(source: Path, *keys: str) -> object:
    with source.open("rb") as stream:
        selected: object = tomllib.load(stream)
    for key in keys:
        assert isinstance(selected, dict)
        selected = selected[key]
    return selected


def _toml_string(source: Path, *keys: str) -> str:
    value = _toml_value(source, *keys)
    assert type(value) is str
    return value


def _toml_strings(source: Path, *keys: str) -> list[str]:
    value = _toml_value(source, *keys)
    assert type(value) is list and all(type(item) is str for item in value)
    return cast(list[str], value)


def _declared_capabilities() -> list[tuple[str, str]]:
    manifests = _toml_strings(PRODUCT_DEPLOYMENT, "capability_manifests")
    return [
        (
            _toml_string(REVIEWED_ROOT / manifest, "capability_key"),
            _toml_string(REVIEWED_ROOT / manifest, "runner_ref"),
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
