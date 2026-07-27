from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock

from magnet_provider.analysis_capability import (
    BoundAnalysisCapability,
    CapabilityIdentity,
    NamedCapabilityOwner,
)
from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.capability_lane import (
    CapabilityLaneContext,
    CapabilityLaneSpec,
    CapabilityRegistration,
    CapabilityStatusBoard,
)
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    RunAuthority,
)
from magnet_provider.provider_policy import CapabilityLanePolicy
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


def _definition(*hooks: Mock) -> CapabilityDefinition:
    return CapabilityDefinition(
        identity=CapabilityIdentity(
            "fixture", "fixture_analysis", "fixture_runner", "fixture.runner.v1"
        ),
        result_schema_id="fixture.result.v1",
        maximum_result_bytes=1024,
        failure_policy_path=Path("/reviewed/failure-policy.toml"),
        parse_failure_policy=hooks[0],
        terminal_state_slot="terminal-intent.fixture.v1.json",
    )


def _policy() -> CapabilityLanePolicy:
    return CapabilityLanePolicy(
        generation_id="fixture-generation",
        not_before=datetime(2026, 7, 17, tzinfo=UTC),
        not_after=None,
        feed_page_size=50,
        feed_maximum_pages=2,
        operational_poll_interval_seconds=5.0,
        maximum_cancellation_observation_gap_seconds=45.0,
        analysis_unavailable_initial_retry_interval_seconds=5.0,
        analysis_unavailable_maximum_retry_interval_seconds=60.0,
    )


def _registration(
    definition: CapabilityDefinition, preparer: Mock
) -> CapabilityRegistration:
    return CapabilityRegistration(definition, preparer)


def _authority(definition: CapabilityDefinition) -> RunAuthority:
    generation = RunGenerationIdentity(
        provider_ref="provider:fixture",
        analysis_kind_ref=definition.identity.analysis_kind_ref,
        generation_id="fixture-generation",
        scope=CreatedAtWindow(datetime(2026, 7, 17, tzinfo=UTC)),
    )
    policy = AnalysisFailurePolicy((AnalysisFailureRule("fixture_failure", None),))
    return RunAuthority(generation, "fixture.result.v1", 1024, policy)


def _runtime(definition: CapabilityDefinition) -> Mock:
    runtime = Mock()
    runtime.processor.analysis_kind_ref = definition.identity.analysis_kind_ref
    runtime.runner_ref = definition.identity.runner_ref
    runtime.runner_contract_id = definition.identity.runner_contract_id
    runtime.interrupt = AsyncMock()
    runtime.aclose = AsyncMock()
    return runtime


def _bound_capability(
    definition: CapabilityDefinition, runtime: Mock
) -> BoundAnalysisCapability:
    owner = NamedCapabilityOwner(definition.identity, "runtime", runtime)
    return BoundAnalysisCapability(_authority(definition), owner)


def _context_inputs() -> tuple[tuple[object, ...], Mock]:
    hooks = tuple(Mock() for _ in range(2))
    definition = _definition(*hooks)
    runtime = _runtime(definition)
    stop = asyncio.Event()
    board = Mock(spec=CapabilityStatusBoard)
    board.stop_event = stop
    inputs = (
        CapabilityLaneSpec(_registration(definition, hooks[1]), _policy()),
        _bound_capability(definition, runtime),
        Mock(),
        Mock(),
        board,
        AsyncMock(),
    )
    return inputs, runtime


class CapabilityLaneSpecTests(unittest.TestCase):
    def test_retains_inputs_without_invoking_definition_hooks(self) -> None:
        hooks = tuple(Mock() for _ in range(2))
        definition = _definition(*hooks)
        policy = _policy()

        registration = _registration(definition, hooks[1])
        spec = CapabilityLaneSpec(registration, policy)

        self.assertIs(spec.registration, registration)
        self.assertIs(spec.registration.definition, definition)
        self.assertIs(spec.policy, policy)
        self.assertIs(spec.registration.prepare_binding, hooks[1])
        for hook in hooks:
            hook.assert_not_called()

    def test_is_frozen(self) -> None:
        hooks = tuple(Mock() for _ in range(2))
        spec = CapabilityLaneSpec(
            _registration(_definition(*hooks), hooks[1]), _policy()
        )

        with self.assertRaises(FrozenInstanceError):
            spec.policy = _policy()  # type: ignore[misc]

    def test_rejects_non_exact_inputs(self) -> None:
        hooks = tuple(Mock() for _ in range(2))
        definition = _definition(*hooks)
        for registration, policy in (
            (object(), _policy()),
            (_registration(definition, hooks[1]), object()),
        ):
            with self.assertRaises(TypeError):
                CapabilityLaneSpec(  # type: ignore[arg-type]
                    registration, policy
                )

    def test_registration_rejects_invalid_inputs(self) -> None:
        definition = _definition(Mock(), Mock())
        for candidate, preparer in (
            (object(), Mock()),
            (definition, object()),
        ):
            with self.assertRaises(TypeError):
                CapabilityRegistration(candidate, preparer)  # type: ignore[arg-type]


class CapabilityLaneContextTests(unittest.TestCase):
    def test_retains_exact_borrowed_ports(self) -> None:
        inputs, _runtime_owner = _context_inputs()
        context = CapabilityLaneContext(*inputs)  # type: ignore[arg-type]
        retained = (
            context.spec,
            context.capability,
            context.provider_client,
            context.terminal_intents,
            context.status_board,
            context.pace,
        )

        for actual, expected in zip(retained, inputs, strict=True):
            self.assertIs(actual, expected)
        self.assertIs(context.stop_event, context.status_board.stop_event)

    def test_construction_does_not_invoke_borrowed_ports(self) -> None:
        inputs, runtime = _context_inputs()

        CapabilityLaneContext(*inputs)  # type: ignore[arg-type]

        for borrowed in inputs[2:]:
            borrowed.assert_not_called()  # type: ignore[attr-defined]
        runtime.interrupt.assert_not_awaited()
        runtime.aclose.assert_not_awaited()

    def test_is_frozen(self) -> None:
        inputs, _runtime_owner = _context_inputs()
        context = CapabilityLaneContext(*inputs)  # type: ignore[arg-type]

        with self.assertRaises(FrozenInstanceError):
            context.spec = inputs[0]  # type: ignore[misc]

    def test_rejects_non_exact_lane_facts(self) -> None:
        inputs, _runtime_owner = _context_inputs()
        for candidate_spec, candidate_capability in (
            (object(), inputs[1]),
            (inputs[0], object()),
        ):
            with self.assertRaises(TypeError):
                CapabilityLaneContext(  # type: ignore[arg-type]
                    candidate_spec, candidate_capability,
                    *inputs[2:],
                )

    def test_rejects_definition_and_runtime_identity_disagreement(self) -> None:
        inputs, _runtime_owner = _context_inputs()
        spec = inputs[0]
        assert isinstance(spec, CapabilityLaneSpec)
        definition = spec.registration.definition
        other_identity = replace(definition.identity, key="other")
        mismatched_spec = CapabilityLaneSpec(
            CapabilityRegistration(
                replace(definition, identity=other_identity),
                spec.registration.prepare_binding,
            ),
            _policy(),
        )

        with self.assertRaisesRegex(ValueError, "identity"):
            CapabilityLaneContext(
                mismatched_spec, *inputs[1:]  # type: ignore[arg-type]
            )


if __name__ == "__main__":
    unittest.main()
