"""Apply Magnet's scientific tools inside the SDK's managed interpreter."""

from dataclasses import dataclass
from pathlib import Path

from nmr_diagnostics import DiagnosticError, Sensitive, Sensitivity

from provider_core.adapters.chat_completions.tools import function_tool
from provider_core.contribution_errors import ScientificRejection
from provider_core.conversation import ToolFinished, ToolRejected
from provider_core.interpreter import Document, ModelReportedInterpretationProblem, ModelWindowExpired
from provider_core.hosting import StartDeadlineExpired
from provider_core.result_verbosity import ResultVerbosity

from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS, is_failure_message


@dataclass(frozen=True)
class Interpreted:
    value: object
    verbosity: ResultVerbosity
    provenance: dict


def tools(*, schema, description, problem_description, strict):
    definitions = [
        function_tool(
            name="submit_interpretation",
            description=description,
            parameters={
                "type": "object",
                "properties": {
                    "value": schema,
                    "verbosity": {"type": "string", "enum": [
                        level.value
                        for level in ResultVerbosity
                    ]},
                },
                "required": ["value", "verbosity"],
                "additionalProperties": False,
            },
        ),
        function_tool(
            name="report_interpretation_problem",
            description=problem_description,
            parameters={
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_FAILURE_MESSAGE_CHARS,
                        "description": "Describe the interpretation problem in nonblank text.",
                    },
                },
                "required": ["message"],
                "additionalProperties": False,
            },
        ),
    ]

    definitions[0]["function"]["strict"] = strict
    definitions[1]["function"]["strict"] = True

    return definitions


async def interpret(
    interpreter,
    calls,
    source,
    *,
    require_execution,
    endpoints,
    prompt,
    tools,
    construct_input,
    validate_method,
):
    """Accept one source-supported candidate; native validation remains correctable."""

    async def dispatch(name: str, arguments: Document, *, not_after: float) -> ToolFinished:
        require_execution()

        if name == "report_interpretation_problem":
            if not ((type(arguments) is dict) and (set(arguments) == {"message"})):
                raise ToolRejected("The problem-report tool requires exactly one message field.")

            message = arguments["message"]

            if not (is_failure_message(message) and message.strip()):
                raise ToolRejected(t"Report an interpretation problem using nonblank text of at most {MAX_FAILURE_MESSAGE_CHARS} characters, without NUL or invalid Unicode.")

            model_report = Sensitive(message, Sensitivity.EXTERNAL)
            report = DiagnosticError(t"Interpreter reported: {model_report}")

            raise ModelReportedInterpretationProblem(
                model_summary="The model could not establish a complete source-supported interpretation.",
            ) from report

        try:
            if (name != "submit_interpretation") or (set(arguments) != {"value", "verbosity"}):
                raise ValueError("Submit one interpretation value and its requested verbosity.")

            verbosity = ResultVerbosity(arguments["verbosity"])
            value = construct_input(arguments["value"])
        except (TypeError, ValueError) as error:
            raise ToolRejected(
                "The submitted interpretation does not meet the tool's input requirements. "
                "Correct its field types and values using the supplied source and tool schema."
            ) from error

        if validate_method is not None:
            try:
                await calls.invoke(
                    method=validate_method,
                    scientific_input=value,
                    require_execution=require_execution,
                    start_not_after=not_after,
                )
            except ScientificRejection as error:
                raise ToolRejected(
                    "The loaded scientific model rejected this interpretation. Correct the "
                    "scientific values using the supplied source and the selected tool's constraints."
                ) from error
            except StartDeadlineExpired:
                if calls.last_call_start_deadline_expired:
                    raise ModelWindowExpired() from None

                raise

        return ToolFinished((value, verbosity))

    require_execution()

    result = await interpreter.run(
        messages=[
            {"role": "system", "content": (Path(__file__).with_name("prompts") / "interpreter.md").read_text()},
            {"role": "user", "content": prompt.read_text()},
            {"role": "user", "content": source},
        ],
        tools=tools,
        dispatch=dispatch,
    )

    (value, verbosity) = result.value
    selected = endpoints[result.model_visit - 1]

    return Interpreted(
        value,
        verbosity,
        {
            "configuration_id": selected["configuration_id"],
            "model": selected["model"],
            "attempted_configuration_ids": [
                item["configuration_id"]
                for item in endpoints[: result.model_visit]
            ],
        },
    )
