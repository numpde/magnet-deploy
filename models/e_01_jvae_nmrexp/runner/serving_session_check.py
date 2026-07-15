"""Exercise one real CPU request through the E01 serving process boundary."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace

from magnet.stairway.e_01_jvae_nmrexp.tests.test_inference_explicit import CLIENT_JSON

from magnet_provider.e01.provider_input import ProviderFreeformInput
from magnet_provider.e01.runner_session import (
    GENERATE_REQUEST_SCHEMA_ID,
    RunnerSessionClosed,
    receive_document,
    send_document,
    validate_generate_request,
    validate_generate_response,
    validate_ready_document,
)
from runner.input_interpreter import (
    InputInterpretationError,
    interpret_freeform_json,
)
from runner.serving_worker import EXECUTION_FAILURE_STATUS, _serve_loaded


_ROOT = Path("/opt/e01")


def main() -> int:
    _check_bad_input_rejection()
    request_json = validate_generate_request(_build_generation_request())
    _check_execution_failure(request_json)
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
            validate_ready_document(receive_document(owner))
            send_document(owner, request_json)
            response_json = receive_document(owner)
            if (
                validate_generate_response(response_json, request=request_json)
                != "succeeded"
            ):
                raise AssertionError("valid model input did not produce a generation")
            rejected_request = validate_generate_request(
                request_json | {
                    "model_input": {},
                    "request_id": 2,
                }
            )
            send_document(owner, rejected_request)
            if (
                validate_generate_response(
                    receive_document(owner),
                    request=rejected_request,
                )
                != "model_input_rejected"
            ):
                raise AssertionError("invalid model input was not rejected")
            reused_request = validate_generate_request(
                request_json | {"request_id": 3}
            )
            send_document(owner, reused_request)
            if (
                validate_generate_response(
                    receive_document(owner),
                    request=reused_request,
                )
                != "succeeded"
            ):
                raise AssertionError("runner did not generate after input rejection")
            if supervisor.poll() is not None:
                raise AssertionError("serving worker did not remain reusable")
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


def _check_execution_failure(request_json: dict[str, object]) -> None:
    """Prove a model exception produces one final response and ends the boot."""

    owner, worker = socket.socketpair()
    return_codes: list[int] = []
    worker_errors: list[BaseException] = []

    def run_worker() -> None:
        try:
            with worker:
                return_codes.append(
                    _serve_loaded(worker, inference=_FailingInference())
                )
        except BaseException as error:
            worker_errors.append(error)

    thread = threading.Thread(target=run_worker, daemon=True)
    thread.start()
    try:
        with owner:
            owner.settimeout(5)
            validate_ready_document(receive_document(owner))
            send_document(owner, request_json)
            if (
                validate_generate_response(
                    receive_document(owner),
                    request=request_json,
                )
                != "execution_failed"
            ):
                raise AssertionError(
                    "model exception was not classified as execution failure"
                )
            try:
                receive_document(owner)
            except RunnerSessionClosed:
                pass
            else:
                raise AssertionError("failed runner emitted more than one final response")
    finally:
        owner.close()
        worker.close()
        thread.join(timeout=5)
    if thread.is_alive():
        raise AssertionError("failed runner did not exit")
    if worker_errors:
        raise AssertionError(
            "failed runner raised outside its error channel"
        ) from worker_errors[0]
    if return_codes != [EXECUTION_FAILURE_STATUS]:
        raise AssertionError("failed runner did not return its execution-failure status")


def _check_bad_input_rejection() -> None:
    try:
        interpret_freeform_json(ProviderFreeformInput(text="{}"))
    except InputInterpretationError:
        pass
    else:
        raise AssertionError("interpreter accepted bad input")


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


class _AcceptAllVocabulary:
    def id_for(self, _value: object) -> int:
        return 0


class _FailingInference:
    def __init__(self) -> None:
        vocabulary = _AcceptAllVocabulary()
        self.resources = SimpleNamespace(
            cfg=SimpleNamespace(
                model=SimpleNamespace(
                    atom_prototypes=SimpleNamespace(slot_count=2**31 - 1),
                )
            ),
            client_nmr_codec=SimpleNamespace(
                multiplicity_vocabulary=vocabulary,
                solvent_vocabulary=vocabulary,
            ),
        )

    def generate_from_nmr(self, **_arguments: object) -> None:
        raise RuntimeError("private inference diagnostic")


if __name__ == "__main__":
    raise SystemExit(main())
