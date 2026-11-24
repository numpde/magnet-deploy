"""Prove unrelated binding shapes cross the same generic activation seam."""

from __future__ import annotations

from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, INPUT_SCHEMA
from provider_core.analysis import AnalysisSession, AnalysisSuccess, PreparedAnalysis
from provider_core.attempt_record import (
    AcknowledgedAttempt, ProtectedEvidence, RecoveryScope, StartPending,
    acknowledge_start,
)
from provider_core.adapters.nmr.v1.attempt_request import start_body
from provider_core.validation.upstream.nmr.v1.attempt_response import AttemptAdmission

from provider_core.delivery_client import DeliveryEndpoint

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
import tomllib
from typing import cast
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from magnet_provider.analysis_contract import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    RunAuthority,
)
from magnet_provider.canonical_json import canonical_json_bytes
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
from provider_core.validation.upstream.nmr.v1.job_input import VerifiedJobInput
from magnet_provider.provider_policy import (
    AnalysisLanePolicy,
    ProviderSharedPolicy,
    ProviderDeliveryPolicy,
)
from magnet_provider.provider_product import (
    ConfiguredProvider,
    DecodedProviderPolicy,
    ProviderProduct,
    provider_contract_inventory,
)
from magnet_provider.run_generation import CreatedAtWindow
from magnet_provider.single_runner_boot_owner import SingleRunnerBootOwner
from magnet_provider.signing_identity import ProviderSigningIdentity
from provider_core.validation.upstream.nmr.v1.credential import ProviderCredential
from magnet_provider_bindings.embedded_fixture.binding import (
    EMBEDDED_FIXTURE_IMPLEMENTATION,
)
from magnet_provider_bindings.embedded_fixture.runtime_owner import (
    EmbeddedFixtureRuntime,
)


_CONFIG = b"""
[unix_session]
socket_policy = "private-session"
startup_timeout_seconds = 5
request_timeout_seconds = 11
"""
_EMBEDDED_BINDING_CONFIG = Path(
    "/reviewed-root/models/embedded_fixture/provider/"
    "embedded_fixture.toml.example"
).read_bytes()
_FAILURE_POLICY = AnalysisFailurePolicy(
    rules=(AnalysisFailureRule("fixture_failure", None),)
)


@dataclass(frozen=True, slots=True)
class _UnixSessionInput:
    socket_policy: str
    startup_timeout_seconds: float
    request_timeout_seconds: float


_UNIX_IDENTITY = AnalysisImplementationIdentity(
    "unix_fixture", "unix_analysis"
)
_SHARED_POLICY = ProviderSharedPolicy(
    server_a_origin="https://api.example.test",
    server_a_proxy_socket="/run/provider-api/proxy.sock",
    server_a_http_io_timeout_seconds=30,
    server_a_retirement_seconds=3,
    server_a_topology="dev-local",
    server_a_tls_ca_certificate_path=None,
    shutdown_drain_timeout_seconds=330,
    hello_display_name="Fixture provider",
    hello_description="Fixture service",
    hello_publication_interval_seconds=60,
    delivery=ProviderDeliveryPolicy(DeliveryEndpoint("https://api.example.test", "provider:fixture", Path("/run/provider-delivery/api.sock"), 65531), 30, 5),
)
_LANE_POLICY = AnalysisLanePolicy(
    generation_id="fixture-generation",
    generation_scope=CreatedAtWindow(datetime(2026, 7, 17, tzinfo=UTC)),
    feed_page_size=50,
    feed_maximum_pages=2,
    operational_poll_interval_seconds=5,
    maximum_cancellation_observation_gap_seconds=90,
    analysis_unavailable_initial_retry_interval_seconds=5,
    analysis_unavailable_maximum_retry_interval_seconds=60,
)
_UNIX_POLICY = replace(_LANE_POLICY, generation_id="unix-generation")
_EMBEDDED_POLICY = replace(_LANE_POLICY, generation_id="embedded-generation")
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
    if expected_implementation_refs != ("unix_fixture", "embedded_fixture"):
        raise ValueError("fixture implementation identity drift")
    if _unix_input(document["unix_session"]) != _UNIX_CONFIG:
        raise ValueError("fixture Unix input drift")
    return DecodedProviderPolicy(
        config_schema_id="heterogeneous.fixture.v1",
        signing_identity=ProviderSigningIdentity(
            "run",
            "provider:nmr-core",
            "credential:run-nmr-core-ed25519",
        ),
        shared=_SHARED_POLICY,
        implementation_policies=(
            ("embedded_fixture", _EMBEDDED_POLICY),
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


class _Processor:
    def __init__(
        self,
        analysis_kind_ref: str,
        ensure_ready: Callable[[], Awaitable[None]],
        owner: SingleRunnerBootOwner[_Boot],
    ) -> None:
        self.analysis_kind_ref = analysis_kind_ref
        self._ensure_ready = ensure_ready
        self._owner = owner

    async def ensure_ready(self) -> bool:
        await self._ensure_ready()
        return True

    def create_session(
        self, *, authority: RunAuthority,
        report_availability: Callable[[bool], Awaitable[bool]],
        wait_before_retry: Callable[[], Awaitable[bool]],
    ) -> AnalysisSession:
        return _UnixSession(self._owner, authority)


class _UnixSession:
    def __init__(self, owner, authority):
        self._owner, self._authority = owner, authority
        self._acknowledged = self._instructions = self._prepared = None
        self._retired = False

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if self._retired or self._acknowledged is not None:
            raise AssertionError("fixture session cannot prepare twice or after retirement")
        if acknowledged.start.input != instructions.identity:
            raise AssertionError("fixture preparation changed the admitted input")
        self._acknowledged, self._instructions = acknowledged, instructions
        self._evidence = ProtectedEvidence(
            "fixture.unix.prepared.v1",
            canonical_json_bytes({
                "input_fingerprint": instructions.identity.input_fingerprint,
                "generation_id": self._authority.generation.generation_id,
            }),
        )
        self._prepared = PreparedAnalysis(self._evidence)
        return self._prepared

    async def execute(self, prepared, *, report_condition):
        if self._retired or prepared is not self._prepared or self._prepared is None:
            raise AssertionError("fixture execution requires its original unused handle")
        self._prepared = None
        content = await self._owner.use(lambda boot: boot.analyze(
            self._acknowledged, self._instructions, self._authority,
        ))
        return AnalysisSuccess(self._authority.result_schema_id, content, self._evidence)

    async def retire(self):
        self._retired = True
        self._prepared = None


class _Boot:
    def __init__(self) -> None:
        self.closed = False
        self.calls = []

    async def analyze(self, acknowledged, instructions, authority):
        if self.closed:
            raise AssertionError("fixture scientific worker is closed")
        self.calls.append((acknowledged, instructions, authority))
        return b"{}"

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
        async def open_boot(**_arguments):
            return self.boot

        self.owner = SingleRunnerBootOwner(
            resource_key=config.socket_policy,
            startup_timeout=config.startup_timeout_seconds,
            open_boot=open_boot,
        )
        return _Processor(
            _UNIX_IDENTITY.analysis_kind_ref,
            self._ready,
            self.owner,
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


_DOCUMENT = tomllib.loads(_CONFIG.decode("utf-8"))
_UNIX_CONFIG = _unix_input(_DOCUMENT["unix_session"])
_UNIX_IMPLEMENTATION = AnalysisImplementation(
    identity=_UNIX_IDENTITY,
    runner_requirement=RunnerContractRequirement(
        "unix_runner", "unix.runner.v1"
    ),
    result_schema_id="fixture.unix.result.v1",
    maximum_result_bytes=1024,
    failure_policy_path=Path("/fixture/unix-policy.toml"),
    parse_failure_policy=lambda _raw: _FAILURE_POLICY,
    hello_description_path=Path("/fixture/unix-hello.md"),
    prepare=partial(_prepare_unix_binding, _UNIX_CONFIG),
)
PRODUCT = ProviderProduct(
    product_id=_PRODUCT_ID,
    implementations=(_UNIX_IMPLEMENTATION, EMBEDDED_FIXTURE_IMPLEMENTATION),
    decode_policy=_decode_policy,
)


def _credential() -> ProviderCredential:
    return ProviderCredential(
        profile="run",
        provider_ref="provider:nmr-core",
        credential_ref="credential:run-nmr-core-ed25519",
        private_key=Ed25519PrivateKey.generate(),
    )


class HeterogeneousBindingCompositionTests(unittest.IsolatedAsyncioTestCase):
    def test_product_configure_restores_static_product_order(self) -> None:
        configured = _configured_provider()

        self.assertEqual(configured.product_id, PRODUCT.product_id)
        for lane, implementation in zip(
            configured.lanes, PRODUCT.implementations, strict=True
        ):
            self.assertIs(lane.implementation, implementation)
        self.assertEqual(
            tuple(lane.policy.generation_id for lane in configured.lanes),
            ("unix-generation", "embedded-generation"),
        )
        self.assertEqual(
            provider_contract_inventory(PRODUCT),
            b'{"implementations":[{"implementation_ref":"unix_fixture",'
            b'"runner_contract_id":"unix.runner.v1",'
            b'"runner_ref":"unix_runner"},'
            b'{"implementation_ref":"embedded_fixture"}],'
            b'"product_id":"heterogeneous_fixture"}',
        )
        self.assertIsNone(EMBEDDED_FIXTURE_IMPLEMENTATION.runner_requirement)

    async def test_both_bindings_activate_run_interrupt_and_close(self) -> None:
        configured = _configured_provider()
        interrupt = EmbeddedFixtureRuntime.interrupt
        close = EmbeddedFixtureRuntime.aclose
        with patch.object(
            EmbeddedFixtureRuntime,
            "interrupt",
            autospec=True,
            side_effect=interrupt,
        ) as interrupt_spy, patch.object(
            EmbeddedFixtureRuntime,
            "aclose",
            autospec=True,
            side_effect=close,
        ) as close_spy, patch(
            "magnet_provider.analysis_lane_service._load_failure_policy",
            return_value=_FAILURE_POLICY,
        ), patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=_EMBEDDED_BINDING_CONFIG,
        ):
            lanes, services = await _activate_lanes(configured)
            for lane, configured_lane in zip(
                lanes, configured.lanes, strict=True
            ):
                self.assertIs(lane.configured, configured_lane)
                self.assertIs(lane.configured.policy, configured_lane.policy)

            try:
                unix, embedded = _assert_runtime_inputs(lanes)
                await _exercise(lanes, services)
            finally:
                cleanup_errors = await _close_services(services)
                if cleanup_errors:
                    raise cleanup_errors[0]
        self.assertEqual(interrupt_spy.await_count, 1)
        self.assertEqual(close_spy.await_count, 1)
        self.assertTrue(unix.boot.closed)
        self.assertIs(type(unix.owner), SingleRunnerBootOwner)
        self.assertIs(type(embedded), EmbeddedFixtureRuntime)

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
        service = AnalysisLaneService(configured_lane)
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
    expected_results = (
        b"{}",
        b'{"job_ref":"job:heterogeneous-fixture",'
        b'"result_text":"embedded fixture result",'
        b'"schema_id":"magnet.embedded_fixture.result.v1"}',
    )
    for lane, service, expected in zip(
        lanes, services, expected_results, strict=True
    ):
        ready = await lane.processor.ensure_ready()
        if ready is not True:
            raise AssertionError("fixture implementation did not become ready")
        instructions = _analysis_input()
        acknowledged = _acknowledged(lane, instructions)

        async def report_condition(_condition):
            raise AssertionError("fixture sessions must not report conditions")

        async def unexpected_recovery(*_arguments):
            raise AssertionError("fixture sessions must not need recovery")

        session = lane.processor.create_session(
            authority=lane.authority,
            report_availability=unexpected_recovery,
            wait_before_retry=unexpected_recovery,
        )
        try:
            prepared = await session.prepare(
                acknowledged, instructions, report_condition=report_condition,
            )
            if type(prepared) is not PreparedAnalysis:
                raise AssertionError("fixture preparation did not return the SDK handle")
            result = await session.execute(prepared, report_condition=report_condition)
            if type(result) is not AnalysisSuccess:
                raise AssertionError("fixture execution did not return SDK success")
            if result.result_schema_id != lane.authority.result_schema_id:
                raise AssertionError("fixture result schema drifted from its authority")
            if result.content != expected:
                raise AssertionError("fixture implementation returned an unexpected result")
            if type(lane.runtime_owner) is _UnixRuntime:
                calls = lane.runtime_owner.boot.calls
                if len(calls) != 1 or any(actual is not original for actual, original in zip(
                    calls[0], (acknowledged, instructions, lane.authority), strict=True,
                )):
                    raise AssertionError("Unix scientific work lost its original Attempt, input or authority")
        finally:
            if await session.retire() is not None:
                raise AssertionError("fixture session retirement did not confirm cleanup")
        if type(lane.runtime_owner) is _UnixRuntime and lane.runtime_owner.boot.closed:
            raise AssertionError("Attempt retirement closed the lane's reusable worker")
        await service.interrupt()


def _assert_runtime_inputs(
    lanes: tuple[RunningAnalysisLane, ...],
) -> tuple[_UnixRuntime, EmbeddedFixtureRuntime]:
    unix, embedded = tuple(item.runtime_owner for item in lanes)
    if type(unix) is not _UnixRuntime or type(embedded) is not EmbeddedFixtureRuntime:
        raise AssertionError("product lanes activated the wrong runtime types")
    expected_unix = _UnixSessionInput("private-session", 5, 11)
    if unix.config != expected_unix:
        raise AssertionError("binding configuration drifted during activation")
    for lane, implementation in zip(lanes, PRODUCT.implementations, strict=True):
        if lane.configured.implementation is not implementation:
            raise AssertionError("running lane replaced its product implementation")
    return unix, embedded


def _analysis_input() -> VerifiedJobInput:
    exact = b"heterogeneous runnerless composition"
    return VerifiedJobInput(
        identity=FeedInputFacts(
            job_ref="job:heterogeneous-fixture",
            input_schema_id=INPUT_SCHEMA,
            input_fingerprint="sha256:" + sha256(exact).hexdigest(),
            input_byte_length=len(exact),
        ),
        specification_bytes=exact,
    )


def _acknowledged(lane, instructions) -> AcknowledgedAttempt:
    generation = lane.authority.generation
    pending = StartPending(
        RecoveryScope(
            _SHARED_POLICY.server_a_origin, generation.provider_ref,
            lane.identity.implementation_ref, generation.generation_id,
        ),
        lane.identity.analysis_kind_ref, instructions.identity,
        start_body(instructions.job_ref, "heterogeneous-fixture-attempt"),
    )
    return acknowledge_start(pending, AttemptAdmission(
        execution_attempt_ref="execution_attempt:sha256:" + sha256(
            lane.identity.implementation_ref.encode("utf-8")
        ).hexdigest(),
        job_ref=instructions.job_ref,
        analysis_kind_ref=lane.identity.analysis_kind_ref,
        provider_ref=generation.provider_ref,
        state="in_progress", started_at=datetime(2026, 7, 17, tzinfo=UTC),
        replayed=False,
    ))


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
