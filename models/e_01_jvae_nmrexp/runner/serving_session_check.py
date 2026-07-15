"""Exercise one real CPU request through the E01 serving process boundary."""

from __future__ import annotations

import json
from pathlib import Path
import re
import socket
import subprocess
import sys

from magnet.stairway.e_01_jvae_nmrexp.tests.test_inference_explicit import CLIENT_JSON

from magnet_provider.e01.provider_input import ProviderFreeformInput
from magnet_provider.e01.runner_session import (
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    READY_SCHEMA_ID,
    receive_document,
    send_document,
)
from runner.input_interpreter import (
    InputInterpretationError,
    interpret_freeform_json,
)


_ROOT = Path("/opt/e01")
_BOOT_ID = re.compile(r"[0-9a-f]{32}")


def main() -> int:
    _check_bad_input_rejection()
    owner, worker = socket.socketpair()
    with owner, worker:
        supervisor = subprocess.Popen(
            [
                sys.executable,
                "-P",
                str(_ROOT / "runner/owner_session_supervisor.py"),
                str(worker.fileno()),
                "5",
                "5",
                "--",
                sys.executable,
                "-P",
                str(_ROOT / "runner/serving_worker.py"),
                "--session-fd",
                str(worker.fileno()),
            ],
            pass_fds=(worker.fileno(),),
        )
        worker.close()
        try:
            owner.settimeout(120)
            _check_ready(receive_document(owner))
            request_json = _build_generation_request()
            send_document(owner, request_json)
            _check_generation_response(
                receive_document(owner),
                request_json=request_json,
            )
            if supervisor.poll() is not None:
                raise AssertionError("serving worker exited instead of returning idle")
            owner.close()
            if supervisor.wait(timeout=15) != 72:
                raise AssertionError("owner-session loss did not stop the serving worker")
        finally:
            owner.close()
            if supervisor.poll() is None:
                supervisor.terminate()
                try:
                    supervisor.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    supervisor.kill()
                    supervisor.wait(timeout=5)
    return 0


def _check_bad_input_rejection() -> None:
    try:
        interpret_freeform_json(ProviderFreeformInput(text="{}"))
    except InputInterpretationError:
        pass
    else:
        raise AssertionError("interpreter accepted bad input")


def _check_ready(value: object) -> None:
    if type(value) is not dict or set(value) != {"boot_id", "schema_id"}:
        raise AssertionError("runner returned an invalid readiness shape")
    if value["schema_id"] != READY_SCHEMA_ID:
        raise AssertionError("runner returned the wrong readiness schema")
    boot_id = value["boot_id"]
    if type(boot_id) is not str or _BOOT_ID.fullmatch(boot_id) is None:
        raise AssertionError("runner returned an invalid boot id")


def _build_generation_request() -> dict[str, object]:
    # The temporary direct interpreter and the eventual LLM-backed interpreter
    # share the facade-owned Client1HNmrInput boundary.
    model_input = interpret_freeform_json(
        ProviderFreeformInput(text=json.dumps(CLIENT_JSON, indent=2))
    )
    return {
        "decode": {
            "do_sample": False,
            "max_new_tokens": 4,
            "min_new_tokens": 1,
            "num_beams": 1,
            "num_return_sequences": 1,
            "temperature": "1",
            "top_k": None,
            "top_p": "1",
            "use_cache": True,
        },
        # The copied compatibility fixture remains the one scientific example;
        # this projection changes only facade JSON floats into wire decimals.
        "model_input": _wire_decimals(model_input.as_json_dict()),
        "request_id": 1,
        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
        "seed": 0,
    }


def _wire_decimals(value: object) -> object:
    if type(value) is float:
        return format(value, ".15g")
    if type(value) is list:
        return [_wire_decimals(item) for item in value]
    if type(value) is dict:
        return {key: _wire_decimals(item) for key, item in value.items()}
    return value


def _check_generation_response(
    response_json: object,
    *,
    request_json: dict[str, object],
) -> None:
    if type(response_json) is not dict or set(response_json) != {
        "branch",
        "candidates",
        "decode",
        "model_input",
        "request_id",
        "schema_id",
        "seed",
    }:
        raise AssertionError("runner returned an invalid response shape")
    if response_json["schema_id"] != GENERATE_RESPONSE_SCHEMA_ID:
        raise AssertionError("runner returned the wrong response schema")
    if response_json["request_id"] != 1 or response_json["branch"] != "nmr":
        raise AssertionError("runner response lost request or branch identity")
    # Equivalent floats are insufficient: the response is evidence of the
    # exact decimal-bearing command accepted by the runner.
    for field_name in ("decode", "model_input", "seed"):
        if response_json[field_name] != request_json[field_name]:
            raise AssertionError(f"runner response lost executed {field_name}")
    candidates = response_json["candidates"]
    if type(candidates) is not list or len(candidates) != 1:
        raise AssertionError("runner returned the wrong candidate count")
    candidate = candidates[0]
    if type(candidate) is not dict or set(candidate) != {"text", "token_ids", "tokens"}:
        raise AssertionError("runner returned an invalid candidate shape")
    if not candidate["token_ids"] or len(candidate["token_ids"]) > 4:
        raise AssertionError("runner returned an invalid generated token count")


if __name__ == "__main__":
    raise SystemExit(main())
