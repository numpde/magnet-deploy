"""Compose Magnet science with the SDK's service and resource lifetimes.

The image selects its offerings; deployment settings supply explicit budgets.
SDK owners perform discovery, START, interpretation, process calls, settlement
and delivery. Magnet supplies scientific input and public result meaning.
"""

import argparse
import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from types import ModuleType

from provider_core.validation.errors import ValueRejected
from provider_core.analysis_calls import AnalysisCalls
from provider_core.diagnostics import failure_evidence_json, write_stderr
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.diagnostic_text import configure_logging
from provider_core.delivery_worker import require_delivery_retry_settings
from provider_core.execution import ConditionRecovery, ObservationRecovery, require_execution_settings
from provider_core.execution_setup import ExecutionSettings
from provider_core.failure_collection import FailureCollector
from provider_core.interpreter_settings import InterpreterSettings, read_interpreter_endpoints
from provider_core.job_service import HostFailurePolicy, JobOffering, JobService, JobServicePolicy, serve_provider
from provider_core.hello_publisher import fixed_hello_retry_policy
from provider_core.lifetime import ProviderLifetime
from provider_core.configuration import ConfigurationSnapshot
from provider_core.service_admission import ServiceAdmissionSettings
from provider_core.provider_clients import ProviderClients
from provider_core.policy_defaults import policy_default
from provider_core.runner_session import RunnerSession
from provider_core.shared_grants import SharedGrants
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering, require_hello_inputs

from magnet_provider.analysis_session import Session
from magnet_provider.provider_product import ProviderProduct
from magnet_provider.runner_lifecycle import RETIREMENT_SECONDS


@dataclass(frozen=True)
class OfferingSettings:
    """Capture one offering before acquiring any native process or API work."""

    application: object
    runner: dict
    execution: ExecutionSettings
    endpoints: tuple
    interpreter: InterpreterSettings
    announcement: AnalysisOffering
    maximum_terminal_bytes: int = policy_default("job_service", "maximum_terminal_bytes")

    @classmethod
    def capture(
        cls: type["OfferingSettings"],
        application: ModuleType,
        configuration: dict,
        *,
        grants: SharedGrants,
        maximum_terminal_bytes: int = policy_default("job_service", "maximum_terminal_bytes"),
    ) -> "OfferingSettings":
        if set(configuration) != {"runner", "execution", "interpreter"}:
            raise ValueError("Cannot configure a Magnet offering: provide runner, execution and interpreter settings; legacy lane policies are unsupported.")

        if "error_policy" in configuration["execution"]:
            raise ValueError("Cannot configure Magnet science: scientific replay policy is unsupported.")

        interpreter_configuration = configuration["interpreter"]
        transport = interpreter_configuration["transport"]

        if "proxy_socket" in transport:
            raise ValueRejected(t"Cannot configure Magnet interpreter transport: the shared deployment owns proxy_socket; remove the per-offering setting.")

        endpoints = read_interpreter_endpoints(interpreter_configuration["directory"])

        interpreter = InterpreterSettings.from_config(
            {
                "endpoints": endpoints,
                "policy": interpreter_configuration["policy"],
                "transport": dict(transport, proxy_socket=str(grants.proxy_socket)),
            }
        )

        directory = Path("/run/magnet/implementations") / application.IMPLEMENTATION_REF

        runner = dict(
            role=application.RUNNER_REF,
            socket=str(directory / "runner.sock"),
            lease_file=str(directory / ".owner-session.lock"),
            retirement_seconds=RETIREMENT_SECONDS,
            **configuration["runner"],
        )

        return cls(
            application,
            runner,
            ExecutionSettings(dict(backend="process", **configuration["execution"])),
            endpoints,
            interpreter,
            AnalysisOffering(application.ANALYSIS_KIND_REF, application.DESCRIPTION.read_text().strip()),
            maximum_terminal_bytes,
        )

    async def open(
        self,
        stack: AsyncExitStack,
        *,
        generation: str,
        reporting: ReportingSettings,
        load_reporting: Callable[[], ReportingSettings],
    ) -> JobOffering:
        session = RunnerSession.from_config(self.runner)

        try:
            host = self.execution.create_host(process_session=session, load_reporting=lambda: reporting)
        except BaseException:
            # Custody transfers only after the host constructor succeeds.
            session.close()

            raise

        await stack.enter_async_context(host)

        contribution = await self.execution.start_contribution(
            host=host,
            contribution_type=self.application.scientific.Inference,
            constructor=self.application.scientific.construct,
            startup={},
        )

        def new_session() -> Session:
            return Session(
                reporting=load_reporting(),
                diagnostic_secrets=self.interpreter.diagnostic_secrets,
                new_calls=partial(
                    AnalysisCalls,
                    host=host,
                    contribution=contribution,
                    operation_policy=self.execution.operation_policy,
                ),
                new_interpreter=self.interpreter.new_interpreter,
                interpret=partial(self.application.interpret, endpoints=self.endpoints),
                calculate=self.application.calculate,
            )

        return JobOffering(
            announcement=self.announcement,
            host=host,
            consumer_id=self.application.IMPLEMENTATION_REF,
            generation=generation,
            maximum_terminal_bytes=self.maximum_terminal_bytes,
            pre_start_delay_seconds=lambda: min(
                service.retry_seconds
                for service in self.interpreter.services
            ),
            new_session=new_session,
        )


@asynccontextmanager
async def open_offerings(
    settings: tuple[OfferingSettings, ...],
    *,
    generation: str,
    reporting: ReportingSettings,
    load_reporting: Callable[[], ReportingSettings],
) -> AsyncIterator[tuple[JobOffering, ...]]:
    async with AsyncExitStack() as stack:
        offerings = []

        for item in settings:
            offerings.append(
                await item.open(stack, generation=generation, reporting=reporting, load_reporting=load_reporting)
            )

        yield tuple(offerings)


def load_startup(product, path, *, configuration: ConfigurationSnapshot, reporting):
    deployment = product.configure_document(configuration.document)
    grants = SharedGrants(**deployment["shared"])
    clients = ProviderClients.from_config(deployment["api"], grants=grants)
    admission = ServiceAdmissionSettings.from_config(deployment["service"])

    captured = tuple(
        ConfigurationSnapshot.load(
            Path(path).parent / "implementations" / f"{item.IMPLEMENTATION_REF}.toml",
        )
        for item in product.implementations
    )

    settings = tuple(
        OfferingSettings.capture(
            item,
            document.document,
            grants=grants,
            maximum_terminal_bytes=admission.maximum_terminal_bytes,
        )
        for (item, document) in zip(product.implementations, captured, strict=True)
    )

    secrets = tuple(secret for item in settings for secret in item.interpreter.diagnostic_secrets)

    require_hello_inputs(**deployment["hello"], analysis_offerings=tuple(item.announcement for item in settings))
    factory = service_factory(deployment, clients, secrets, reporting=reporting)

    revisions = (configuration.revision_bytes, *(item.revision_bytes for item in captured))

    return (b"\0".join(revisions), clients, settings, factory, secrets)


def service_factory(deployment, clients, secrets, *, reporting):
    """Admit SDK policies before any host opens, then bind the same policy objects."""
    service = deployment["service"]
    admission = ServiceAdmissionSettings.from_config(service)
    policy = JobServicePolicy(**service["policy"])
    allowed_states = frozenset({"open"})

    require_execution_settings(
        allowed_job_states=allowed_states,
        poll_seconds=policy.observation_seconds,
        task_settle_seconds=policy.settle_seconds,
    )

    require_delivery_retry_settings(
        service["delivery_retry"]["initial_seconds"],
        service["delivery_retry"]["max_seconds"]
    )

    return partial(
        JobService,
        provider_ref=clients.provider_ref,
        host_failure_policy=HostFailurePolicy.WITHDRAW,
        limits=admission.limits,
        maximum_preparations=admission.maximum_preparations,
        display_name=deployment["hello"]["display_name"],
        description=deployment["hello"]["description"],
        policy=policy,
        new_api=clients.new_api,
        new_delivery=clients.new_delivery,
        allowed_job_states=allowed_states,
        delivery_retry_initial_seconds=service["delivery_retry"]["initial_seconds"],
        delivery_retry_max_seconds=service["delivery_retry"]["max_seconds"],
        observation_recovery=ObservationRecovery(
            **service["observation_recovery"],
            on_retry=JobService.retry_notice,
            on_recovered=JobService.recovery_notice
        ),
        condition_recovery=ConditionRecovery(
            **service["condition_recovery"],
            on_retry=JobService.retry_notice,
            on_recovered=JobService.recovery_notice
        ),
        new_hello_retry_policy=partial(
            fixed_hello_retry_policy,
            retry_seconds=service["observation_recovery"]["backoff_max_seconds"]
        ),
        on_hello_accepted=None,
        pre_start_delay_seconds=None,
        diagnostic_secrets=secrets,
        reporting=reporting,
    )


async def run(
    startup,
    *,
    reporting: ReportingSettings,
    load_reporting: Callable[[], ReportingSettings],
) -> None:
    (raw, _, settings, factory, secrets) = startup
    descriptions = b"\0".join(item.announcement.description.encode() for item in settings)
    generation = sha256(raw + b"\0" + descriptions).hexdigest()

    def new_service(offerings, *, stopping):
        return factory(offerings=offerings, stopping=stopping, execution_stopping=stopping)

    await serve_provider(
        lifetime=ProviderLifetime(Path("/run/magnet-provider-lifetime")),
        resources=open_offerings(settings, generation=generation, reporting=reporting, load_reporting=load_reporting),
        new_service=new_service,
        diagnostic_secrets=secrets,
        reporting=reporting,
    )


async def check_api(startup):
    """Make one signed discovery read without claiming or executing a Job."""
    (_, clients, settings, _, _) = startup
    api = clients.new_api()
    failures = FailureCollector(message="API readiness read or retirement failed")

    with failures.capture():
        await api.jobs(
            analysis_kind_ref=settings[0].announcement.analysis_kind_ref,
            has_provider_execution_attempt=False,
            limit=1,
            cursor=None,
            owner=api,
        )

    with failures.capture():
        await api.retire(owner=api)

    failures.raise_if_any()


def main(product: ProviderProduct, *, program_name: str) -> int:
    parser = argparse.ArgumentParser(prog=program_name, description=__doc__)

    parser.add_argument("command", choices=("run", "validate-startup", "check-api"))
    parser.add_argument("config", type=Path)
    arguments = parser.parse_args()

    reporting = ReportingSettings.emergency()
    load_reporting = partial(ReportingSettings.load, arguments.config)
    secrets = ()

    try:
        configuration = ConfigurationSnapshot.load(arguments.config)
        reporting = ReportingSettings.from_config(configuration.document)

        configure_logging(reporting.logging_level_name, namespaces=reporting.logging_namespaces)
        startup = load_startup(product, arguments.config, configuration=configuration, reporting=reporting)
        secrets = startup[-1]

        if arguments.command != "validate-startup":
            operation = (
                partial(run, reporting=reporting, load_reporting=load_reporting)
                if arguments.command == "run"
                else check_api
            )

            asyncio.run(operation(startup))
    except Exception as error:
        # The SDK owns disclosure of third-party failure text and private values.
        write_stderr(failure_evidence_json(error, secrets=secrets, maximum_bytes=8192, reporting=reporting))

        return 2

    return 0
