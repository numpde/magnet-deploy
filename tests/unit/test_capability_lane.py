from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path
import unittest
from unittest.mock import Mock

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.capability_lane import CapabilityLaneSpec
from magnet_provider.startup_documents import CapabilityProcessConfig


def _definition(*hooks: Mock) -> CapabilityDefinition:
    return CapabilityDefinition(
        identity=CapabilityIdentity(
            "fixture", "fixture_analysis", "fixture_runner", "fixture.runner.v1"
        ),
        result_schema_id="fixture.result.v1",
        maximum_result_bytes=1024,
        failure_policy_path=Path("/reviewed/failure-policy.toml"),
        parse_failure_policy=hooks[0],
        construct_runtime=hooks[1],
        prepare_runtime=hooks[2],
        validate_startup=hooks[3],
        terminal_state_slot="terminal-intent.fixture.v1.json",
    )


def _config() -> CapabilityProcessConfig:
    return CapabilityProcessConfig(
        generation_id="fixture-generation",
        not_before=datetime(2026, 7, 17, tzinfo=UTC),
        not_after=None,
        runner_startup_timeout_seconds=45.0,
        runner_request_timeout_seconds=300.0,
        interpreter_request_timeout_seconds=30.0,
        interpreter_turn_timeout_seconds=90.0,
        interpretation_timeout_seconds=240.0,
        analysis_unavailable_initial_retry_interval_seconds=5.0,
        analysis_unavailable_maximum_retry_interval_seconds=60.0,
    )


class CapabilityLaneSpecTests(unittest.TestCase):
    def test_retains_inputs_without_invoking_definition_hooks(self) -> None:
        hooks = tuple(Mock() for _ in range(4))
        definition = _definition(*hooks)
        config = _config()

        spec = CapabilityLaneSpec(definition, config)

        self.assertIs(spec.definition, definition)
        self.assertIs(spec.config, config)
        for hook in hooks:
            hook.assert_not_called()

    def test_is_frozen(self) -> None:
        hooks = tuple(Mock() for _ in range(4))
        spec = CapabilityLaneSpec(_definition(*hooks), _config())

        with self.assertRaises(FrozenInstanceError):
            spec.config = _config()  # type: ignore[misc]

    def test_rejects_non_exact_inputs(self) -> None:
        hooks = tuple(Mock() for _ in range(4))
        definition = _definition(*hooks)
        for candidate_definition, config in (
            (object(), _config()),
            (definition, object()),
        ):
            with self.assertRaises(TypeError):
                CapabilityLaneSpec(  # type: ignore[arg-type]
                    candidate_definition, config
                )


if __name__ == "__main__":
    unittest.main()
