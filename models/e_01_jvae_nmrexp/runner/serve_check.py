"""Exercise the provider-to-runner production composition with one real boot."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.controller import (
    AnalysisRequest,
    AnalysisSucceeded,
)
from magnet_provider.e01.processor import E01AnalysisProcessor
from magnet_provider.e01.provider_input import PROVIDER_INPUT_CONTRACT_REF
from magnet_provider.e01.runner_boot_owner import E01RunnerBootOwner
from magnet_provider.interpreter import (
    InterpreterEndpoint,
    InterpreterToolInvocation,
    InterpreterTurn,
)
from magnet_provider.job_input import (
    JOB_INPUT_SCHEMA_ID,
    VerifiedCanonicalJobInput,
)
from magnet_provider.runner_session import RunnerTerminalOutcome


_INPUT_PATH = Path(__file__).with_name("serve-check-input.json")
_SOCKET_PATH = "/run/magnet/runner.sock"
_SOURCE_TEXT = "E01 composition check input"


async def _check() -> None:
    semantic_value = json.loads(_INPUT_PATH.read_bytes())
    interpreted = Client1HNmrInput.from_json_dict(semantic_value)
    owner = E01RunnerBootOwner(
        socket_path=_SOCKET_PATH,
        startup_timeout=180,
        request_timeout=180,
    )
    try:
        # Time the provider-owned readiness boundary, after Compose has already
        # started this check container; Docker setup is not runner boot time.
        attach_started = monotonic()
        await owner.ensure_ready()
        attach_seconds = monotonic() - attach_started
        print(
            "E01 provider attach-to-ready (Docker startup excluded): "
            f"{attach_seconds:.3f} s",
            flush=True,
        )

        # A loaded-vocabulary rejection is terminal for this request but must
        # preserve the boot. The following full processor call proves reuse.
        rejected = Client1HNmrInput.from_json_dict(
            semantic_value
            | {
                "nmr": semantic_value["nmr"]
                | {"solvent": "not-in-loaded-vocabulary"}
            }
        )
        outcome, _ = await owner.generate(
            client_input=rejected,
            provider_attempt_key="serve-check-rejected",
        )
        if outcome is not RunnerTerminalOutcome.REQUEST_REJECTED:
            raise AssertionError("loaded-vocabulary rejection was not classified")

        async def interpreter_call(
            prompt: list[dict[str, object]],
        ) -> InterpreterTurn:
            if (
                [message.get("role") for message in prompt]
                != ["system", "user", "user"]
                or prompt[-1].get("content") != _SOURCE_TEXT
            ):
                raise AssertionError("processor passed unexpected interpreter facts")
            arguments = {"value": interpreted.as_json_dict()}
            assistant_message: dict[str, object] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "serve-check-call",
                        "type": "function",
                        "function": {
                            "name": "submit_interpretation",
                            "arguments": json.dumps(arguments),
                        },
                    }
                ],
            }
            return InterpreterTurn(
                assistant_message=assistant_message,
                invocation=InterpreterToolInvocation(
                    "submit_interpretation",
                    arguments,
                ),
                tool_call_ids=("serve-check-call",),
            )

        processor = E01AnalysisProcessor(
            interpreter_endpoints=(
                InterpreterEndpoint(
                    "serve-check",
                    "scripted",
                    interpreter_call,
                ),
            ),
            generator=owner,
        )
        result = await processor.process(_analysis_request())
        if type(result) is not AnalysisSucceeded:
            raise AssertionError("production composition did not return success")
    finally:
        # Closing the provider owner is the production shutdown signal. The
        # host check subsequently requires the supervisor's owner-loss status.
        await owner.aclose()


def _analysis_request() -> AnalysisRequest:
    canonical_input = canonical_json_bytes(
        {
            "schema_id": JOB_INPUT_SCHEMA_ID,
            "specification": {
                "contract_ref": PROVIDER_INPUT_CONTRACT_REF,
                "text": _SOURCE_TEXT,
            },
        }
    )
    return AnalysisRequest(
        provider_attempt_key="serve-check-succeeded",
        job_input=VerifiedCanonicalJobInput(
            job_ref="job:serve-check",
            input_fingerprint="sha256:" + sha256(canonical_input).hexdigest(),
            input_byte_length=len(canonical_input),
            canonical_input=canonical_input,
        ),
    )


def main() -> None:
    asyncio.run(_check())
    print("E01 provider-to-runner composition OK", flush=True)


if __name__ == "__main__":
    main()
