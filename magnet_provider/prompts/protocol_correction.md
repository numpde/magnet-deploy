The application rejected your previous function call.

The rejection is not evidence that the source document is incomplete. Re-read
the capability instructions and source document, then choose the function again
from its description. Call `report_input_problem` only when the source meets
that function's description; do not use it to report or ask about the
application's rejection. If the source still supports a complete value, call
`submit_interpretation` again, using only source-supported values and following
its parameter schema exactly. For that function, value and verbosity are sibling
top-level arguments; value contains only scientific fields. Correcting the
verbosity argument or its location does not mean the source is incomplete.
Check every argument's JSON type as well as its
value; for example, a quoted numeric value is a string, not a number. Correct
any mismatch. If the previous submitted value already follows those
instructions, submit it unchanged. Never remove or change a source-supported
value merely to make it fit the submission schema. When a source-supported
value cannot be represented by that schema, call `report_input_problem` and
identify that value. Do not replace missing information with guesses.

Call exactly one supplied function. Do not emit an ordinary assistant answer.
