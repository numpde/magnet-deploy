"""Keep one Magnet Attempt's interpretation and science in SDK-owned scopes.

Bindings supply their input interpretation and public result calculation. This
session owns their common ordering and resources, without a second task runner,
retry campaign, worker protocol or terminal-delivery owner.
"""

from enum import auto
from hashlib import sha256
from time import monotonic

from provider_core.analysis import AnalysisFailure, AnalysisSuccess, ObservedWorkerCrash, PreparedAnalysis
from provider_core.adapters.nmr.v1.attempt_request import retained_start_key
from provider_core.attempt_record import ProtectedEvidence
from provider_core.contribution_errors import ErrorCode, ScientificRejection
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.failure_collection import FailureCollector
from provider_core.interpreter import InterpretationFailed, InterpretationInputRejected
from provider_core.process_wire import RemoteScienceError
from provider_core.payload import JsonDataclassCodec
from provider_core.type_requirements import require_type

from magnet_provider.generation_result import GenerationResultTooLarge


class FailureCode(ErrorCode):
    INTERPRETATION_FAILED = auto()
    INPUT_REJECTED = auto()
    RESULT_TOO_LARGE = auto()


class Session:
    """Consume one prepared input; keep partially opened SDK owners for retirement.

    The composition supplies one reporting snapshot and captured secrets before
    work begins. Interpretation, science and failure publication share them.
    """

    def __init__(
        self,
        *,
        new_calls,
        new_interpreter,
        interpret,
        calculate,
        reporting: ReportingSettings,
        diagnostic_secrets
    ):
        require_type(reporting, ReportingSettings)
        self.reporting = reporting
        self.diagnostic_secrets = tuple(diagnostic_secrets)
        self.new_calls = new_calls
        self.new_interpreter = new_interpreter
        self.interpret = interpret
        self.calculate = calculate
        self.calls = None
        self.interpreter = None
        self.acknowledged = None
        self.prepared = None
        self.interpretation = None

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if self.acknowledged is not None:
            raise RuntimeError("Cannot prepare Magnet input twice in the same Attempt session.")

        self.acknowledged = acknowledged
        self.calls = self.new_calls(reporting=self.reporting)
        self.interpreter = self.new_interpreter(reporting=self.reporting)

        self.evidence = ProtectedEvidence(
            "magnet.input_digest.v1",
            sha256(instructions.specification_bytes).hexdigest().encode(),
        )

        try:
            self.interpretation = await self.interpret(
                self.interpreter,
                self.calls,
                instructions.specification_text,
                require_execution=report_condition.require_execution,
            )
        except (InterpretationFailed, InterpretationInputRejected) as error:
            return AnalysisFailure(
                code=FailureCode.INTERPRETATION_FAILED,
                message="Magnet could not establish a complete, source-supported model input.",
                error=error,
                reporting=self.reporting,
                diagnostic_secrets=self.diagnostic_secrets,
            )
        except ScientificRejection as error:
            return AnalysisFailure(
                code=FailureCode.INPUT_REJECTED,
                message="The supplied text does not meet this Magnet offering's input requirements.",
                error=error,
                reporting=self.reporting,
                diagnostic_secrets=self.diagnostic_secrets,
            )
        except RemoteScienceError as error:
            self._raise_native_failure(error, phase="preparing")

        report_condition.require_execution()
        codec = JsonDataclassCodec.for_type(type(self.interpretation.value))
        candidate = codec.encode(self.interpretation.value) + b"\0" + self.interpretation.verbosity.value.encode()

        self.prepared = PreparedAnalysis(
            ProtectedEvidence("magnet.prepared_digest.v1", sha256(candidate).hexdigest().encode())
        )

        return self.prepared

    async def execute(self, prepared, *, report_condition):
        if (self.prepared is None) or (prepared is not self.prepared):
            raise RuntimeError("Cannot execute Magnet: this session requires its unused prepared input.")

        self.prepared = None

        attempt_key = retained_start_key(self.acknowledged.start.body)

        try:
            result = await self.calculate(
                self.calls,
                self.interpretation,
                attempt_key=attempt_key,
                require_execution=report_condition.require_execution,
            )
        except GenerationResultTooLarge as error:
            return AnalysisFailure(
                code=FailureCode.RESULT_TOO_LARGE,
                message="The Magnet result exceeds its report size allowance.",
                error=error,
                reporting=self.reporting,
                diagnostic_secrets=self.diagnostic_secrets,
            )
        except RemoteScienceError as error:
            self._raise_native_failure(error, phase="running")

        evidence = ProtectedEvidence("magnet.result_digest.v1", sha256(result.content).hexdigest().encode())

        return AnalysisSuccess(result=result, evidence=evidence)

    def _raise_native_failure(self, error, *, phase):
        # A transport exception alone cannot establish that the worker crashed.
        if (error is self.calls.last_failure) and (self.calls.host.session.original_exit is not None):
            raise ObservedWorkerCrash.from_session(
                self.acknowledged,
                phase=phase,
                owner=self,
                runner=self.calls.host.session,
                evidence=self.evidence,
                cause=error,
                reporting=self.reporting,
                diagnostic_secrets=self.diagnostic_secrets,
            ) from error

        raise error

    async def retire(self):
        self.prepared = None

        failures = FailureCollector(message="Magnet Attempt resources did not settle")

        with failures.capture():
            if self.interpreter is not None:
                await self.interpreter.retire()

        with failures.capture():
            if self.calls is not None:
                observation = await self.calls.close(deadline=monotonic() + self.calls.host.reader_retirement_seconds)

                for failure in observation.failures:
                    with failures.capture():
                        raise failure.cause

        with failures.capture():
            if (self.calls is not None) and (self.calls.unreported_failure is not None):
                raise self.calls.unreported_failure

        failures.raise_if_any()
