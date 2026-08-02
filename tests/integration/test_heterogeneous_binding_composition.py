"""Prove unrelated binding shapes cross the same generic activation seam."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
import tomllib
from typing import cast
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
    RunnerContractRequirement,
)
from magnet_provider.analysis_lane import RunningAnalysisLane
from magnet_provider.analysis_lane_service import AnalysisLaneService
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeOwner,
    PreparedRuntimeActivation,
)
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    AnalysisSucceeded,
)
from magnet_provider.provider_policy import AnalysisLanePolicy, ProviderSharedPolicy
from magnet_provider.provider_product import (
    ConfiguredProvider,
    DecodedProviderPolicy,
    ProviderProduct,
    provider_contract_inventory,
)
from magnet_provider.run_generation import CreatedAtWindow
from magnet_provider.single_runner_boot_owner import SingleRunnerBootOwner
from magnet_provider.startup_documents import ProviderSigningCredential


_CONFIG = b"""
[spool]
spool_root = "/var/spool/fixture"
lease_seconds = 13
maximum_batch_items = 17

[unix_session]
socket_policy = "private-session"
startup_timeout_seconds = 5
request_timeout_seconds = 11
"""
_FAILURE_POLICY = AnalysisFailurePolicy(
    rules=(AnalysisFailureRule("fixture_failure", None),)
)


@dataclass(frozen=True, slots=True)
class _UnixSessionInput:
    socket_policy: str
    startup_timeout_seconds: float
    request_timeout_seconds: float


@dataclass(frozen=True, slots=True)
class _SpoolInput:
    spool_root: Path
    lease_seconds: float
    maximum_batch_items: int


_UNIX_IDENTITY = AnalysisImplementationIdentity(
    "unix_fixture", "unix_analysis"
)
_SPOOL_IDENTITY = AnalysisImplementationIdentity(
    "spool_fixture", "spool_analysis"
)
_SHARED_POLICY = ProviderSharedPolicy(
    server_a_origin="https://api.example.test",
    server_a_http_io_timeout_seconds=30,
    server_a_tls_ca_certificate_path=None,
    shutdown_drain_timeout_seconds=330,
    hello_display_name="Fixture provider",
    hello_description="Fixture service",
    hello_publication_interval_seconds=60,
)
_LANE_POLICY = AnalysisLanePolicy(
    generation_id="fixture-generation",
    generation_scope=CreatedAtWindow(datetime(2026, 7, 17, tzinfo=UTC)),
    feed_page_size=50,
    feed_maximum_pages=2,
    operational_poll_interval_seconds=5,
    maximum_cancellation_observation_gap_seconds=45,
    analysis_unavailable_initial_retry_interval_seconds=5,
    analysis_unavailable_maximum_retry_interval_seconds=60,
)
_UNIX_POLICY = replace(_LANE_POLICY, generation_id="unix-generation")
_SPOOL_POLICY = replace(_LANE_POLICY, generation_id="spool-generation")
_PRODUCT_ID = "heterogeneous_fixture"


def _decode_policy(
    raw: bytes,
    *,
    expected_product_id: str,
    expected_implementation_refs: tuple[str, ...],
) -> DecodedProviderPolicy:
    document = tomllib.loads(raw.decode("utf-8"))
    if expected_product_id != _PRODUCT_ID:
        raise ValueError("fixture product identity drift")
    if expected_implementation_refs != ("unix_fixture", "spool_fixture"):
        raise ValueError("fixture implementation identity drift")
    if _unix_input(document["unix_session"]) != _UNIX_CONFIG:
        raise ValueError("fixture Unix input drift")
    if _spool_input(document["spool"]) != _SPOOL_CONFIG:
        raise ValueError("fixture spool input drift")
    return DecodedProviderPolicy(
        config_schema_id="heterogeneous.fixture.v1",
        shared=_SHARED_POLICY,
        implementation_policies=(
            ("spool_fixture", _SPOOL_POLICY),
            ("unix_fixture", _UNIX_POLICY),
        ),
    )


def _unix_input(value: object) -> _UnixSessionInput:
    if type(value) is not dict:
        raise ValueError("unix session input must be a table")
    return _UnixSessionInput(
        socket_policy=value["socket_policy"],
        startup_timeout_seconds=value["startup_timeout_seconds"],
        request_timeout_seconds=value["request_timeout_seconds"],
    )


def _spool_input(value: object) -> _SpoolInput:
    if type(value) is not dict:
        raise ValueError("spool input must be a table")
    return _SpoolInput(
        spool_root=Path(value["spool_root"]),
        lease_seconds=value["lease_seconds"],
        maximum_batch_items=value["maximum_batch_items"],
    )


class _Processor:
    def __init__(
        self,
        analysis_kind_ref: str,
        result_schema_id: str,
        ensure_ready: Callable[[], Awaitable[None]],
    ) -> None:
        self.analysis_kind_ref = analysis_kind_ref
        self._result_schema_id = result_schema_id
        self._ensure_ready = ensure_ready

    async def ensure_ready(self) -> bool:
        await self._ensure_ready()
        return True

    async def process(
        self, _request: object, /, *, progress: object
    ) -> AnalysisSucceeded:
        return AnalysisSucceeded(self._result_schema_id, b"{}")


class _Boot:
    def __init__(self) -> None:
        self.closed = False

    @property
    def is_reusable(self) -> bool:
        return not self.closed

    def observe_reusability(self) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


class _UnixRuntime:
    def __init__(self) -> None:
        self.config: _UnixSessionInput | None = None
        self.owner: SingleRunnerBootOwner[_Boot] | None = None
        self.boot = _Boot()

    def activate(self, config: _UnixSessionInput) -> _Processor:
        self.config = config
        # The owner creates an executor, so it belongs after generic code has
        # published this runtime for cleanup, never in the empty constructor.
        self.owner = SingleRunnerBootOwner(
            resource_key=config.socket_policy,
            startup_timeout=config.startup_timeout_seconds,
            open_boot=lambda **_arguments: self.boot,
        )
        return _Processor(
            _UNIX_IDENTITY.analysis_kind_ref,
            _UNIX_IMPLEMENTATION.result_schema_id,
            self._ready,
        )

    async def _ready(self) -> None:
        if self.owner is None:
            raise AssertionError("unix runtime was not activated")
        await self.owner.ensure_ready()

    async def interrupt(self) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self.owner is not None:
            await self.owner.aclose()


class _SpoolRuntime:
    def __init__(self) -> None:
        self.config: _SpoolInput | None = None
        self.interrupted = False
        self.closed = False

    def activate(self, config: _SpoolInput) -> _Processor:
        self.config = config
        return _Processor(
            _SPOOL_IDENTITY.analysis_kind_ref,
            _SPOOL_IMPLEMENTATION.result_schema_id,
            self._ready,
        )

    async def _ready(self) -> None:
        if self.config is None:
            raise AssertionError("spool runtime was not activated")

    async def interrupt(self) -> None:
        self.interrupted = True

    async def aclose(self) -> None:
        self.closed = True


def _prepare_unix_binding(
    config: _UnixSessionInput,
) -> PreparedRuntimeActivation:
    return PreparedRuntimeActivation(
        construct_owner=_UnixRuntime,
        activate_owner=partial(_activate_unix_runtime, config),
    )


def _activate_unix_runtime(
    config: _UnixSessionInput,
    runtime: AnalysisRuntimeOwner,
) -> _Processor:
    return cast(_UnixRuntime, runtime).activate(config)


def _prepare_spool_binding(
    config: _SpoolInput,
) -> PreparedRuntimeActivation:
    return PreparedRuntimeActivation(
        construct_owner=_SpoolRuntime,
        activate_owner=partial(_activate_spool_runtime, config),
    )


def _activate_spool_runtime(
    config: _SpoolInput, runtime: AnalysisRuntimeOwner
) -> _Processor:
    return cast(_SpoolRuntime, runtime).activate(config)


_DOCUMENT = tomllib.loads(_CONFIG.decode("utf-8"))
_UNIX_CONFIG = _unix_input(_DOCUMENT["unix_session"])
_SPOOL_CONFIG = _spool_input(_DOCUMENT["spool"])
_UNIX_IMPLEMENTATION = AnalysisImplementation(
    identity=_UNIX_IDENTITY,
    runner_requirement=RunnerContractRequirement(
        "unix_runner", "unix.runner.v1"
    ),
    result_schema_id="fixture.unix.result.v1",
    maximum_result_bytes=1024,
    failure_policy_path=Path("/fixture/unix-policy.toml"),
    parse_failure_policy=lambda _raw: _FAILURE_POLICY,
    terminal_state_slot="terminal-intent.unix-fixture.v1.json",
    hello_description_path=Path("/fixture/unix-hello.md"),
    prepare=partial(_prepare_unix_binding, _UNIX_CONFIG),
)
_SPOOL_IMPLEMENTATION = AnalysisImplementation(
    identity=_SPOOL_IDENTITY,
    runner_requirement=None,
    result_schema_id="fixture.spool.result.v1",
    maximum_result_bytes=1024,
    failure_policy_path=Path("/fixture/spool-policy.toml"),
    parse_failure_policy=lambda _raw: _FAILURE_POLICY,
    terminal_state_slot="terminal-intent.spool-fixture.v1.json",
    hello_description_path=Path("/fixture/spool-hello.md"),
    prepare=partial(_prepare_spool_binding, _SPOOL_CONFIG),
)
PRODUCT = ProviderProduct(
    product_id=_PRODUCT_ID,
    implementations=(_UNIX_IMPLEMENTATION, _SPOOL_IMPLEMENTATION),
    decode_policy=_decode_policy,
)


def _credential() -> ProviderSigningCredential:
    return ProviderSigningCredential(
        profile="run",
        provider_ref="provider:nmr-core",
        credential_ref="credential:run-nmr-core-ed25519",
        private_key=Ed25519PrivateKey.generate(),
    )


class HeterogeneousBindingCompositionTests(unittest.IsolatedAsyncioTestCase):
    def test_product_configure_restores_static_product_order(self) -> None:
        configured = _configured_provider()

        for lane, implementation in zip(
            configured.lanes, PRODUCT.implementations, strict=True
        ):
            self.assertIs(lane.implementation, implementation)
        self.assertEqual(
            tuple(lane.policy.generation_id for lane in configured.lanes),
            ("unix-generation", "spool-generation"),
        )
        self.assertEqual(
            provider_contract_inventory(PRODUCT),
            b'{"implementations":[{"implementation_ref":"unix_fixture",'
            b'"runner_contract_id":"unix.runner.v1",'
            b'"runner_ref":"unix_runner"},'
            b'{"implementation_ref":"spool_fixture"}],'
            b'"product_id":"heterogeneous_fixture"}',
        )
        self.assertIsNone(_SPOOL_IMPLEMENTATION.runner_requirement)

    async def test_both_bindings_activate_run_interrupt_and_close(self) -> None:
        configured = _configured_provider()
        with patch(
            "magnet_provider.analysis_lane_service._load_failure_policy",
            return_value=_FAILURE_POLICY,
        ):
            lanes, services = await _activate_lanes(configured)

        for lane, configured_lane in zip(lanes, configured.lanes, strict=True):
            self.assertIs(lane.configured, configured_lane)
            self.assertIs(lane.configured.policy, configured_lane.policy)

        try:
            unix, spool = _assert_runtime_inputs(lanes)
            await _exercise(lanes, services)
        finally:
            cleanup_errors = await _close_services(services)
            if cleanup_errors:
                raise cleanup_errors[0]
        self.assertTrue(unix.boot.closed)
        self.assertIs(type(unix.owner), SingleRunnerBootOwner)
        self.assertTrue(spool.interrupted)
        self.assertTrue(spool.closed)

    async def test_unix_constructor_is_resource_empty(self) -> None:
        lane = _configured_provider().lanes[0]
        prepared = lane.implementation.prepare()
        runtime = prepared.construct_owner()
        self.assertIsNone(runtime.owner)
        self.assertFalse(hasattr(runtime, "processor"))
        try:
            await runtime.aclose()
            runtime = prepared.construct_owner()
            prepared.activate_owner(runtime)
            self.assertIs(type(runtime.owner), SingleRunnerBootOwner)
        finally:
            await runtime.aclose()


def _configured_provider() -> ConfiguredProvider:
    return PRODUCT.configure(_CONFIG)


async def _activate_lanes(
    configured: ConfiguredProvider,
) -> tuple[tuple[RunningAnalysisLane, ...], tuple[AnalysisLaneService, ...]]:
    credential = _credential()
    retained: list[RunningAnalysisLane] = []
    services: list[AnalysisLaneService] = []
    for configured_lane in configured.lanes:
        service = AnalysisLaneService(configured_lane, Mock())
        services.append(service)
        try:
            retained.append(service.activate(credential))
        except BaseException:
            await _close_services(tuple(services))
            raise
    return tuple(retained), tuple(services)


async def _exercise(
    lanes: tuple[RunningAnalysisLane, ...],
    services: tuple[AnalysisLaneService, ...],
) -> None:
    for lane, service in zip(lanes, services, strict=True):
        ready = await lane.processor.ensure_ready()
        if ready is not True:
            raise AssertionError("fixture implementation did not become ready")
        result = await lane.processor.process(object(), progress=object())
        if result.result_schema_id != lane.authority.result_schema_id:
            raise AssertionError("fixture result schema drifted from its authority")
        if result.canonical_result != b"{}":
            raise AssertionError("fixture implementation returned an unexpected result")
        await service.interrupt()


def _assert_runtime_inputs(
    lanes: tuple[RunningAnalysisLane, ...],
) -> tuple[_UnixRuntime, _SpoolRuntime]:
    unix, spool = tuple(item.runtime_owner for item in lanes)
    if type(unix) is not _UnixRuntime or type(spool) is not _SpoolRuntime:
        raise AssertionError("product lanes activated the wrong runtime types")
    expected_unix = _UnixSessionInput("private-session", 5, 11)
    expected_spool = _SpoolInput(Path("/var/spool/fixture"), 13, 17)
    if unix.config != expected_unix or spool.config != expected_spool:
        raise AssertionError("binding configuration drifted during activation")
    for lane, implementation in zip(lanes, PRODUCT.implementations, strict=True):
        if lane.configured.implementation is not implementation:
            raise AssertionError("running lane replaced its product implementation")
    return unix, spool


async def _close_services(
    services: tuple[AnalysisLaneService, ...],
) -> tuple[BaseException, ...]:
    results = await asyncio.gather(
        *(item.aclose() for item in services),
        return_exceptions=True,
    )
    return tuple(item for item in results if isinstance(item, BaseException))


if __name__ == "__main__":
    unittest.main()
