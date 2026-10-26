"""Author in-process endpoint ports with real product tools and no external I/O."""
import json

from magnet_provider.interpreter import InterpreterEndpoint
from magnet_provider.openai_chat_interpreter import _interpreter_tools


class _AuthoredContext:
    def __init__(self, configuration_id, model, tool_owner):
        self.identity = json.dumps({"configuration_id": configuration_id, "model": model}).encode()
        self.tools = _interpreter_tools(
            submit_interpretation_description=tool_owner.SUBMIT_INTERPRETATION_DESCRIPTION,
            submit_interpretation_value_schema=tool_owner.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
            report_input_problem_description=tool_owner.REPORT_INPUT_PROBLEM_DESCRIPTION,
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


def authored_endpoint(configuration_id, model, complete, *, tool_owner):
    return InterpreterEndpoint(
        configuration_id, model, complete,
        conversation=authored_context(configuration_id, model, tool_owner=tool_owner),
    )
