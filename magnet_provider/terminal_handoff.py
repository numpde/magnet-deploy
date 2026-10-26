"""Transfer exact final requests to the shared outbox without publishing them."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

from provider_core.delivery_client import (
    DeliveryClient,
    DeliveryRejected,
    DeliveryUnavailable,
)
from provider_core.delivery_store import (
    DeliveryConflict,
    DeliveryFull,
    DeliveryOutcome,
    TerminalOperation,
)
from provider_core.diagnostics import failure_evidence

from magnet_provider.attempt_outcome import PreparedAttemptComplete, PreparedAttemptFail
from magnet_provider.diagnostic_text import diagnostic_text
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.run_outcome import (
    CompleteDeliveryUncertainty,
    FailDeliveryUncertainty,
    FatalRunError,
    TerminalDeliveryEvidenceReason,
    TerminalDeliveryUncertainty,
    TerminalHandoffAccepted,
)


class TerminalHandoff:
    """Serialize one binding's IPC and keep each outcome until durable acceptance."""

    def __init__(self, client: DeliveryClient) -> None:
        self.client = client
        self._submission = asyncio.Lock()
        self._waiting: set[str] = set()

    @property
    def admission_paused(self) -> bool:
        return bool(self._waiting)

    async def submit(
        self,
        command: PreparedAttemptComplete | PreparedAttemptFail,
        *,
        job_ref: str,
        provider_attempt_key: str,
        wait_before_retry: Callable[[], Awaitable[bool]],
    ) -> TerminalHandoffAccepted | TerminalDeliveryUncertainty:
        operation = (
            TerminalOperation.COMPLETE
            if type(command) is PreparedAttemptComplete else TerminalOperation.FAIL
        )
        endpoint = self.client.endpoint
        item = DeliveryOutcome(
            endpoint.api_origin, endpoint.provider_ref, job_ref,
            command.execution_attempt_ref, operation, command.canonical_body,
        )
        uncertainty = (
            CompleteDeliveryUncertainty
            if operation is TerminalOperation.COMPLETE else FailDeliveryUncertainty
        )(
            reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=command.execution_attempt_ref,
            terminal_command_sha256=item.body_sha256,
        )
        delay_announced = False
        while True:
            # can_retry belongs to the failure of this exact exchange. Another
            # lane must not replace the client's last_failure before we ask it.
            async with self._submission:
                try:
                    await self.client.submit(item)
                except asyncio.CancelledError as interruption:
                    self._waiting.add(command.execution_attempt_ref)
                    failure = self.client.last_failure
                    self._raise_interruption(
                        interruption,
                        interruption if failure is None else failure,
                        item,
                        uncertainty,
                    )
                except DeliveryFull as failure:
                    self._waiting.add(command.execution_attempt_ref)
                    pending_failure = failure
                except DeliveryUnavailable as failure:
                    self._waiting.add(command.execution_attempt_ref)
                    pending_failure = failure
                    if not self.client.can_retry(failure):
                        self._raise_failure(
                            failure, item, uncertainty, "terminal_handoff_unresolved",
                        )
                except (DeliveryRejected, DeliveryConflict) as failure:
                    self._raise_failure(
                        failure, item, uncertainty, "terminal_handoff_rejected",
                    )
                else:
                    self._waiting.discard(command.execution_attempt_ref)
                    return TerminalHandoffAccepted(
                        provider_attempt_key=provider_attempt_key,
                        execution_attempt_ref=command.execution_attempt_ref,
                        terminal_command_sha256=item.body_sha256,
                        operation=operation.value,
                    )
            # Release the serial IPC grant while waiting so other lanes can
            # finish their own handoff. Stop leaves acceptance unresolved.
            if not delay_announced:
                try:
                    self._emit_failure(
                        pending_failure, item, uncertainty,
                        _events.TerminalHandoffDelayed,
                    )
                except Exception:
                    raise FatalRunError(
                        "terminal_handoff_diagnostic_failed", evidence=uncertainty,
                    ) from pending_failure
                delay_announced = True
            try:
                retry = await wait_before_retry()
            except BaseException as interruption:
                self._raise_interruption(interruption, pending_failure, item, uncertainty)
            if not retry:
                try:
                    self._emit_failure(pending_failure, item, uncertainty)
                except Exception:
                    raise FatalRunError(
                        "terminal_handoff_diagnostic_failed", evidence=uncertainty,
                    ) from pending_failure
                return uncertainty

    async def retire(self) -> None:
        await self.client.retire()

    def _raise_interruption(self, interruption, failure, item, uncertainty) -> None:
        try:
            self._emit_failure(failure, item, uncertainty)
        except Exception:
            interruption.add_note("The unresolved terminal handoff diagnostic could not be emitted.")
            raise interruption from interruption.__cause__
        raise interruption from interruption.__cause__

    def _raise_failure(self, failure, item, uncertainty, reason) -> None:
        primary = FatalRunError(reason, evidence=uncertainty)
        try:
            self._emit_failure(failure, item, uncertainty)
        except Exception:
            # Reporting failed after the handoff refusal. Preserve the refusal
            # as cause and the observer failure as Python exception context.
            primary.add_note("The terminal handoff diagnostic could not be emitted.")
            raise primary from failure
        raise primary from failure

    def _emit_failure(self, failure, item, uncertainty, event_type=_events.TerminalHandoffFailed) -> None:
        # The shared owner projects native errno and transport/cleanup facts
        # without arbitrary exception text or private response content.
        ProviderEventLogging.load().emit(event_type(
                provider_attempt_key=uncertainty.provider_attempt_key,
                execution_attempt_ref=item.execution_attempt_ref,
                terminal_command_sha256=item.body_sha256,
                detail=diagnostic_text(
                    json.dumps(failure_evidence(failure, secrets=()), ensure_ascii=True),
                    maximum_chars=8192,
                ),
        ))
