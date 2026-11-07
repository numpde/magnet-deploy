"""Reject unrelated failures before allowing a delayed SDK child-retirement hold."""

import asyncio
from types import SimpleNamespace
import unittest

from provider_core.chat_errors import ChatFailed
from provider_core.conversation import ConversationRetirementFailed
from provider_core.interpreter import Interpreter
from provider_core.transport_errors import ExchangeFailed
from magnet_provider.interpreter import _owned_model_timeout


async def _raise(error):
    raise error


class OriginalModelTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def _evidence(self):
        exchange = ExchangeFailed("Original supervised model request timed out.",
                                  primary=TimeoutError("Original deadline."))
        request = ChatFailed("exchange_failed", "Original HTTPS request failed.", cause=exchange)
        failure = ConversationRetirementFailed(((1, request),))
        owner = object.__new__(Interpreter)
        owner.last_failure = failure
        owner._visits = [SimpleNamespace(number=1, outcome=None, failure=None,
                                         http_failures=[request])]
        task = asyncio.create_task(_raise(failure))
        await asyncio.gather(task, return_exceptions=True)
        return owner, task, failure, request, exchange

    async def test_original_timed_out_request_is_eligible_for_observation(self):
        owner, task, failure, request, exchange = await self._evidence()
        self.assertEqual((1, exchange), _owned_model_timeout(owner, task, failure))

    async def test_non_timeout_transport_and_independent_failures_are_not_recovery(self):
        for field, value in (
            ("primary", ConnectionResetError("Unrelated transport error.")),
            ("caller_interruption", asyncio.CancelledError()),
            ("interruption", OSError("Independent child cleanup failed.")),
        ):
            with self.subTest(field=field):
                owner, task, failure, request, exchange = await self._evidence()
                setattr(exchange, field, value)
                self.assertIsNone(_owned_model_timeout(owner, task, failure))

    async def test_foreign_owner_and_unrelated_task_cannot_observe_cleanup(self):
        owner, task, failure, request, exchange = await self._evidence()
        owner.last_failure = ConversationRetirementFailed(())
        self.assertIsNone(_owned_model_timeout(owner, task, failure))
        owner.last_failure = failure
        other = ConversationRetirementFailed(())
        self.assertIsNone(_owned_model_timeout(owner, task, other))
        foreign_task = asyncio.create_task(_raise(other))
        await asyncio.gather(foreign_task, return_exceptions=True)
        self.assertIsNone(_owned_model_timeout(owner, foreign_task, failure))

    async def test_model_failure_must_identify_the_same_original_request(self):
        owner, task, failure, request, exchange = await self._evidence()
        owner._visits[0].http_failures = [
            ChatFailed("http_status", "A different service refusal.", cause=exchange),
        ]
        self.assertIsNone(_owned_model_timeout(owner, task, failure))
