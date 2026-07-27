"""Prove unrelated binding shapes cross the same generic activation seam."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
import tomllib
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from magnet_provider.analysis_capability import (
    BoundAnalysisCapability,
    CapabilityIdentity,
    NamedCapabilityOwner,
)
from magnet_provider.capability_definition import (
    AnalysisContract,
    CapabilityDefinition,
    PreparedCapabilityBinding,
)
from magnet_provider.capability_lane import CapabilityLaneSpec, CapabilityRegistration
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    AnalysisSucceeded,
)
from magnet_provider.provider_policy import CapabilityLanePolicy, ProviderSharedPolicy
from magnet_provider.provider_process import _CapabilityRuntimeBinding
from magnet_provider.provider_product import (
    ProviderExecutionPlan,
    ProviderProduct,
    require_product_execution_plan,
)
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


_UNIX_IDENTITY = CapabilityIdentity(
    "unix_fixture", "unix_analysis", "unix_runner", "unix.runner.v1"
)
_SPOOL_IDENTITY = CapabilityIdentity(
    "spool_fixture", "spool_analysis", "spool_worker", "spool.worker.v1"
)
_UNIX_DEFINITION = CapabilityDefinition(
    _UNIX_IDENTITY,
    "fixture.unix.result.v1",
    1024,
    Path("/fixture/unix-policy.toml"),
    lambda _raw: _FAILURE_POLICY,
    "terminal-intent.unix-fixture.v1.json",
)
_SPOOL_DEFINITION = CapabilityDefinition(
    _SPOOL_IDENTITY,
    "fixture.spool.result.v1",
    1024,
    Path("/fixture/spool-policy.toml"),
    lambda _raw: _FAILURE_POLICY,
    "terminal-intent.spool-fixture.v1.json",
)
_SHARED_POLICY = ProviderSharedPolicy(
    server_a_origin="https://api.example.test",
    server_a_http_io_timeout_seconds=30,
    server_a_tls_ca_certificate_path=None,
    shutdown_drain_timeout_seconds=330,
)
_LANE_POLICY = CapabilityLanePolicy(
    generation_id="fixture-generation",
    not_before=datetime(2026, 7, 17, tzinfo=UTC),
    not_after=None,
    feed_page_size=50,
    feed_maximum_pages=2,
    operational_poll_interval_seconds=5,
    maximum_cancellation_observation_gap_seconds=45,
    analysis_unavailable_initial_retry_interval_seconds=5,
    analysis_unavailable_maximum_retry_interval_seconds=60,
)
_PRODUCT_ID = "heterogeneous_fixture"


def _decode_product(
    raw: bytes,
    *,
    product_id: str,
    registrations: tuple[CapabilityRegistration, ...],
) -> ProviderExecutionPlan:
    document = tomllib.loads(raw.decode("utf-8"))
    if product_id != _PRODUCT_ID:
        raise ValueError("fixture product identity drift")
    if _unix_input(document["unix_session"]) != _UNIX_CONFIG:
        raise ValueError("fixture Unix input drift")
    if _spool_input(document["spool"]) != _SPOOL_CONFIG:
        raise ValueError("fixture spool input drift")
    return ProviderExecutionPlan(
        product_id=product_id,
        config_schema_id="heterogeneous.fixture.v1",
        shared=_SHARED_POLICY,
        lanes=tuple(CapabilityLaneSpec(item, _LANE_POLICY) for item in registrations),
    )


def _unix_input(value: object) -> _UnixSessionInput:
    if type(value) is not dict:
        raise ValueError("unix session input must be a table")
    return _UnixSessionInput(
        socket_policy=value["socket_policy"],  # type: ignore[arg-type]
        startup_timeout_seconds=value["startup_timeout_seconds"],  # type: ignore[arg-type]
        request_timeout_seconds=value["request_timeout_seconds"],  # type: ignore[arg-type]
    )


def _spool_input(value: object) -> _SpoolInput:
    if type(value) is not dict:
        raise ValueError("spool input must be a table")
    return _SpoolInput(
        spool_root=Path(value["spool_root"]),  # type: ignore[arg-type]
        lease_seconds=value["lease_seconds"],  # type: ignore[arg-type]
        maximum_batch_items=value["maximum_batch_items"],  # type: ignore[arg-type]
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
    runner_ref = _UNIX_IDENTITY.runner_ref
    runner_contract_id = _UNIX_IDENTITY.runner_contract_id

    def __init__(self) -> None:
        self.config: _UnixSessionInput | None = None
        self.owner: SingleRunnerBootOwner[_Boot] | None = None
        self.boot = _Boot()
        self.processor = _Processor(
            _UNIX_IDENTITY.analysis_kind_ref,
            _UNIX_DEFINITION.result_schema_id,
            self._ready,
        )

    def prepare(self, config: _UnixSessionInput) -> None:
        self.config = config
        # The owner creates an executor, so it belongs after generic code has
        # published this runtime for cleanup, never in the empty constructor.
        self.owner = SingleRunnerBootOwner(
            resource_key=config.socket_policy,
            startup_timeout=config.startup_timeout_seconds,
            open_boot=lambda **_arguments: self.boot,
        )

    async def _ready(self) -> None:
        if self.owner is None:
            raise AssertionError("unix runtime was not prepared")
        await self.owner.ensure_ready()

    async def interrupt(self) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self.owner is not None:
            await self.owner.aclose()


class _SpoolRuntime:
    runner_ref = _SPOOL_IDENTITY.runner_ref
    runner_contract_id = _SPOOL_IDENTITY.runner_contract_id

    def __init__(self) -> None:
        self.config: _SpoolInput | None = None
        self.interrupted = False
        self.closed = False
        self.processor = _Processor(
            _SPOOL_IDENTITY.analysis_kind_ref,
            _SPOOL_DEFINITION.result_schema_id,
            self._ready,
        )

    def prepare(self, config: _SpoolInput) -> None:
        self.config = config

    async def _ready(self) -> None:
        if self.config is None:
            raise AssertionError("spool runtime was not prepared")

    async def interrupt(self) -> None:
        self.interrupted = True

    async def aclose(self) -> None:
        self.closed = True


def _prepare_unix_binding(
    config: _UnixSessionInput,
    contract: AnalysisContract,
) -> PreparedCapabilityBinding:
    return PreparedCapabilityBinding(
        identity=_UNIX_IDENTITY,
        analysis_contract=contract,
        construct_runtime=_UnixRuntime,
        prepare_runtime=partial(_prepare_unix_runtime, config),
    )


def _prepare_unix_runtime(
    config: _UnixSessionInput,
    runtime: object,
) -> None:
    if type(runtime) is not _UnixRuntime:
        raise TypeError("unix preparer requires its exact runtime")
    runtime.prepare(config)


def _prepare_spool_binding(
    config: _SpoolInput,
    contract: AnalysisContract,
) -> PreparedCapabilityBinding:
    return PreparedCapabilityBinding(
        identity=_SPOOL_IDENTITY,
        analysis_contract=contract,
        construct_runtime=_SpoolRuntime,
        prepare_runtime=partial(_prepare_spool_runtime, config),
    )


def _prepare_spool_runtime(config: _SpoolInput, runtime: object) -> None:
    if type(runtime) is not _SpoolRuntime:
        raise TypeError("spool preparer requires its exact runtime")
    runtime.prepare(config)


_DOCUMENT = tomllib.loads(_CONFIG.decode("utf-8"))
_UNIX_CONFIG = _unix_input(_DOCUMENT["unix_session"])
_SPOOL_CONFIG = _spool_input(_DOCUMENT["spool"])
_REGISTRATIONS = (
    CapabilityRegistration(
        _UNIX_DEFINITION,
        partial(_prepare_unix_binding, _UNIX_CONFIG),
    ),
    CapabilityRegistration(
        _SPOOL_DEFINITION,
        partial(_prepare_spool_binding, _SPOOL_CONFIG),
    ),
)
PRODUCT = ProviderProduct(
    product_id=_PRODUCT_ID,
    registrations=_REGISTRATIONS,
    decode_document=_decode_product,
)


def _contract(definition: CapabilityDefinition) -> AnalysisContract:
    return AnalysisContract(
        result_schema_id=definition.result_schema_id,
        maximum_result_bytes=definition.maximum_result_bytes,
        failure_policy=_FAILURE_POLICY,
    )


def _credential() -> ProviderSigningCredential:
    return ProviderSigningCredential(
        profile="run",
        provider_ref="provider:nmr-core",
        credential_ref="credential:run-nmr-core-ed25519",
        private_key=Ed25519PrivateKey.generate(),
    )


class HeterogeneousBindingCompositionTests(unittest.IsolatedAsyncioTestCase):
    def test_product_decoder_emits_static_product_order(self) -> None:
        plan = _decoded_plan()

        for lane, registration in zip(
            plan.lanes, PRODUCT.registrations, strict=True
        ):
            self.assertIs(lane.registration, registration)

    async def test_both_bindings_activate_run_interrupt_and_close(self) -> None:
        plan = _decoded_plan()
        with patch(
            "magnet_provider.provider_process._load_analysis_contract",
            side_effect=_contract,
        ):
            capabilities = await _bind_capabilities(plan)

        try:
            unix, spool = _assert_runtime_inputs(capabilities)
            await _exercise(capabilities)
        finally:
            cleanup_errors = await _close_capabilities(capabilities)
            if cleanup_errors:
                raise cleanup_errors[0]
        self.assertTrue(unix.boot.closed)
        self.assertIs(type(unix.owner), SingleRunnerBootOwner)
        self.assertTrue(spool.interrupted)
        self.assertTrue(spool.closed)

    async def test_unix_constructor_is_resource_empty(self) -> None:
        lane = _decoded_plan().lanes[0]
        prepared = lane.registration.prepare_binding(
            _contract(lane.registration.definition)
        )
        runtime = prepared.construct_runtime()
        self.assertIsNone(runtime.owner)
        try:
            prepared.prepare_runtime(runtime)
            self.assertIs(type(runtime.owner), SingleRunnerBootOwner)
        finally:
            await runtime.aclose()


def _decoded_plan() -> ProviderExecutionPlan:
    decoded = PRODUCT.decode_config(_CONFIG)
    return require_product_execution_plan(PRODUCT, decoded)


async def _bind_capabilities(
    plan: ProviderExecutionPlan,
) -> tuple[BoundAnalysisCapability, ...]:
    credential = _credential()
    retained: list[BoundAnalysisCapability] = []
    for lane in plan.lanes:
        binding = _CapabilityRuntimeBinding(lane, credential)
        try:
            retained.append(binding.bind())
        except BaseException:
            owners = tuple(item.runtime_owner for item in retained)
            if binding.runtime_owner is not None:
                owners += (binding.runtime_owner,)
            await _close_owners(owners)
            raise
    return tuple(retained)


async def _exercise(capabilities: tuple[BoundAnalysisCapability, ...]) -> None:
    for capability in capabilities:
        ready = await capability.processor.ensure_ready()
        if ready is not True:
            raise AssertionError("fixture capability did not become ready")
        result = await capability.processor.process(object(), progress=object())
        if result.result_schema_id != capability.authority.result_schema_id:
            raise AssertionError("fixture result schema drifted from its authority")
        if result.canonical_result != b"{}":
            raise AssertionError("fixture capability returned an unexpected result")
        await capability.runtime_owner.interrupt()


def _assert_runtime_inputs(
    capabilities: tuple[BoundAnalysisCapability, ...],
) -> tuple[_UnixRuntime, _SpoolRuntime]:
    unix, spool = tuple(item.runtime_owner.owner for item in capabilities)
    if type(unix) is not _UnixRuntime or type(spool) is not _SpoolRuntime:
        raise AssertionError("product lanes activated the wrong runtime types")
    expected_unix = _UnixSessionInput("private-session", 5, 11)
    expected_spool = _SpoolInput(Path("/var/spool/fixture"), 13, 17)
    if unix.config != expected_unix or spool.config != expected_spool:
        raise AssertionError("binding configuration drifted during activation")
    return unix, spool


async def _close_capabilities(
    capabilities: tuple[BoundAnalysisCapability, ...],
) -> tuple[BaseException, ...]:
    return await _close_owners(
        tuple(item.runtime_owner for item in capabilities)
    )


async def _close_owners(
    owners: tuple[NamedCapabilityOwner, ...],
) -> tuple[BaseException, ...]:
    results = await asyncio.gather(
        *(item.aclose() for item in owners),
        return_exceptions=True,
    )
    return tuple(item for item in results if isinstance(item, BaseException))


if __name__ == "__main__":
    unittest.main()
