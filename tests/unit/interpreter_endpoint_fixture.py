"""Author in-process endpoint ports with real product tools and no external I/O."""
import json

from magnet_provider.openai_chat_interpreter import INTERPRETATION_LIMITS
from magnet_provider.openai_chat_interpreter import _interpreter_tools


class _AuthoredContext:
    def __init__(self, configuration_id, model, tool_owner):
        self.identity = json.dumps({"configuration_id": configuration_id, "model": model}).encode()
        self.tools = _interpreter_tools(
            submit_interpretation_description=tool_owner.SUBMIT_INTERPRETATION_DESCRIPTION,
            submit_interpretation_value_schema=tool_owner.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
            submit_interpretation_strict=tool_owner.SUBMIT_INTERPRETATION_STRICT,
            report_interpretation_problem_description=tool_owner.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
        )
        self.secrets = ()
        self.retirements = 0

    @property
    def retirement_confirmed(self):
        # These authored callbacks own no sockets or background I/O. Their task
        # has returned or joined cancellation before the SDK asks for retirement.
        return True

    async def retire(self):
        self.retirements += 1


def authored_context(configuration_id, model, *, tool_owner):
    return _AuthoredContext(configuration_id, model, tool_owner)


def authored_endpoints(configuration_id, model, complete, *, tool_owner):
    """Use the real shared scheduler with an in-process scripted model port."""
    from types import SimpleNamespace
    from provider_core.interpreter import Interpreter

    context = authored_context(configuration_id, model, tool_owner=tool_owner)

    async def send(messages, tools, *, not_after):
        return await complete(messages, tools)

    class Endpoints:
        retry_seconds = 0
        identities = ((configuration_id, model),)
        tools = context.tools
        secrets = ()

        def new_interpretation(self, *, timeout_seconds):
            endpoint = SimpleNamespace(identity=context.identity, complete=send,
                                       retire=context.retire, retirement_confirmed=True)
            return Interpreter((lambda **grant: endpoint,), interpretation_budget_seconds=timeout_seconds,
                               reject_combined_messages_and_tools_over_bytes=1024 * 1024,
                               **INTERPRETATION_LIMITS,
                               secrets=())

        def release_interpretation(self, owner, run_task):
            assert run_task.done() and owner.retirement_confirmed

    return Endpoints()
