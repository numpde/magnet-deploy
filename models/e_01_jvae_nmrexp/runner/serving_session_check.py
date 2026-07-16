"""Exercise one real request through the E01 serving process boundary."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

from magnet.stairway.e_01_jvae_nmrexp.inference import (
    DecodeConfig,
    GeneratedCandidate,
    GenerationOutput,
)
from magnet.stairway.e_01_jvae_nmrexp.tests.test_inference_explicit import CLIENT_JSON
from magnet.tokenizers.output_token_contract import OutputTokenContract

from magnet_provider.canonical_json import JsonValue
from magnet_provider.e01.provider_input import ProviderFreeformInput
from magnet_provider.e01.runner_session import (
    GENERATE_REQUEST_SCHEMA_ID,
    MAX_FRAME_BYTES,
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
from runner.serving_worker import (
    EXECUTION_DEVICES,
    EXECUTION_FAILURE_STATUS,
    _loaded_response_token_bounds,
    _generation_response_ceiling_bytes,
    _serve_loaded,
)


_ROOT = Path("/opt/e01")


def main(*, device: str) -> int:
    _check_bad_input_rejection()
    request_json = validate_generate_request(_build_generation_request())
    _check_response_capacity(request_json)
    _check_execution_failure(request_json)
    with tempfile.TemporaryDirectory(prefix="e01-owner-session-", dir="/tmp") as directory:
        socket_path = str(Path(directory) / "runner.sock")
        supervisor = subprocess.Popen(
            [
                sys.executable,
                "-P",
                str(_ROOT / "runner/owner_session_supervisor.py"),
                "--socket-path",
                socket_path,
                "5",
                "5",
                "--",
                sys.executable,
                "-P",
                str(_ROOT / "runner/serving_worker.py"),
                "--device",
                device,
            ],
        )
        owner: socket.socket | None = None
        try:
            owner = _connect_owner_session(supervisor, socket_path)
            with owner:
                owner.settimeout(120)
                validate_ready_document(receive_document(owner))
                send_document(owner, request_json)
                response_json = receive_document(owner)
                if (
                    validate_generate_response(response_json, request=request_json)
                    != "succeeded"
                ):
                    raise AssertionError(
                        "valid model input did not produce a generation"
                    )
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
                    != "rejected"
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
                    raise AssertionError(
                        "runner did not generate after input rejection"
                    )
                if supervisor.poll() is not None:
                    raise AssertionError("serving worker did not remain reusable")
        finally:
            # Closing the owner end is the production lifecycle signal. Give the
            # supervisor time to apply its own TERM/KILL fence before the harness
            # force-stops a supervisor that has itself become stuck.
            if owner is not None:
                owner.close()
            try:
                supervisor_status = supervisor.wait(timeout=15)
            except subprocess.TimeoutExpired:
                supervisor.terminate()
                try:
                    supervisor_status = supervisor.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    supervisor.kill()
                    supervisor_status = supervisor.wait(timeout=5)
        if supervisor_status != 72:
            raise AssertionError("owner-session loss did not stop the serving worker")
        if os.path.lexists(socket_path):
            raise AssertionError("owner-session endpoint survived supervisor exit")
    return 0


def _connect_owner_session(
    supervisor: subprocess.Popen[bytes],
    socket_path: str,
) -> socket.socket:
    """Join the check's freshly spawned endpoint without defining retry policy."""

    deadline = time.monotonic() + 5
    while True:
        if supervisor.poll() is not None:
            raise AssertionError("owner-session supervisor exited before readiness")
        try:
            status = os.stat(socket_path, follow_symlinks=False)
        except FileNotFoundError:
            status = None
        if status is not None:
            if not stat.S_ISSOCK(status.st_mode):
                raise AssertionError("owner-session endpoint is not a socket")
            if status.st_uid != os.geteuid() or stat.S_IMODE(status.st_mode) != 0o600:
                raise AssertionError("owner-session endpoint is not owner-only")
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                connection.connect(socket_path)
                return connection
            except (FileNotFoundError, ConnectionRefusedError):
                connection.close()
            except BaseException:
                connection.close()
                raise
        if time.monotonic() >= deadline:
            raise AssertionError("owner-session endpoint did not become ready")
        time.sleep(0.01)


def _check_execution_failure(request_json: dict[str, object]) -> None:
    """Prove model faults and contradictory token evidence close identically."""

    for inference, failure_name in (
        (_FailingInference(), "model exception"),
        (_ContradictoryTokenEvidenceInference(), "contradictory token evidence"),
    ):
        owner, worker = socket.socketpair()
        return_codes: list[int] = []
        worker_errors: list[BaseException] = []

        def run_worker() -> None:
            try:
                with worker:
                    return_codes.append(_serve_loaded(worker, inference=inference))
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
                        f"{failure_name} was not classified as execution failure"
                    )
                try:
                    receive_document(owner)
                except RunnerSessionClosed:
                    pass
                else:
                    raise AssertionError(
                        "failed runner emitted more than one final response"
                    )
        finally:
            owner.close()
            worker.close()
            thread.join(timeout=5)
        if thread.is_alive():
            raise AssertionError(f"{failure_name} runner did not exit")
        if worker_errors:
            raise AssertionError(
                f"{failure_name} runner raised outside its error channel"
            ) from worker_errors[0]
        if return_codes != [EXECUTION_FAILURE_STATUS]:
            raise AssertionError(
                f"{failure_name} runner did not return its execution-failure status"
            )


def _check_response_capacity(request_json: dict[str, JsonValue]) -> None:
    """Prove aggregate frame capacity before inference and preserve the boot."""

    inference = _CapacityInference()
    maximum_token_id, maximum_visible_token_bytes = _loaded_response_token_bounds(
        inference
    )
    if (maximum_token_id, maximum_visible_token_bytes) != (8, 2):
        raise AssertionError("loaded output-token capacity bounds drifted")

    model_input = request_json["model_input"]
    if type(model_input) is not dict or type(model_input.get("nmr")) is not dict:
        raise AssertionError("capacity fixture has the wrong model-input shape")
    nmr = model_input["nmr"]
    base_request = validate_generate_request(
        request_json
        | {
            "model_input": model_input | {"nmr": nmr | {"solvent": "x"}},
            "request_id": 4,
        }
    )
    remaining = MAX_FRAME_BYTES - _generation_response_ceiling_bytes(
        base_request,
        maximum_token_id=maximum_token_id,
        maximum_visible_token_bytes=maximum_visible_token_bytes,
    )
    boundary_request = validate_generate_request(
        base_request
        | {
            "model_input": model_input
            | {"nmr": nmr | {"solvent": "x" * (remaining + 1)}},
        }
    )
    if (
        _generation_response_ceiling_bytes(
            boundary_request,
            maximum_token_id=maximum_token_id,
            maximum_visible_token_bytes=maximum_visible_token_bytes,
        )
        != MAX_FRAME_BYTES
    ):
        raise AssertionError("exact aggregate response boundary drifted")
    oversized_request = validate_generate_request(
        boundary_request
        | {
            "model_input": model_input
            | {"nmr": nmr | {"solvent": "x" * (remaining + 2)}},
            "request_id": 5,
        }
    )
    reused_request = validate_generate_request(request_json | {"request_id": 6})

    owner, worker = socket.socketpair()
    worker_errors: list[BaseException] = []

    def run_worker() -> None:
        try:
            with worker:
                _serve_loaded(worker, inference=inference)
        except RunnerSessionClosed:
            pass
        except BaseException as error:
            worker_errors.append(error)

    thread = threading.Thread(target=run_worker, daemon=True)
    thread.start()
    try:
        with owner:
            owner.settimeout(5)
            validate_ready_document(receive_document(owner))

            send_document(owner, boundary_request)
            if (
                validate_generate_response(
                    receive_document(owner), request=boundary_request
                )
                != "succeeded"
            ):
                raise AssertionError("exact response-capacity boundary was rejected")
            if inference.generation_calls != 1:
                raise AssertionError("boundary request did not execute exactly once")

            send_document(owner, oversized_request)
            if (
                validate_generate_response(
                    receive_document(owner), request=oversized_request
                )
                != "rejected"
            ):
                raise AssertionError("oversized aggregate response was not rejected")
            if inference.generation_calls != 1:
                raise AssertionError("oversized aggregate response reached inference")

            send_document(owner, reused_request)
            if (
                validate_generate_response(
                    receive_document(owner), request=reused_request
                )
                != "succeeded"
            ):
                raise AssertionError("capacity rejection made the boot unusable")
    finally:
        thread.join(timeout=5)
        if thread.is_alive():
            worker.close()
            thread.join(timeout=5)
    if thread.is_alive():
        raise AssertionError("capacity-check worker did not stop")
    if worker_errors:
        raise AssertionError("capacity-check worker failed") from worker_errors[0]


def _check_bad_input_rejection() -> None:
    rejected_inputs = (
        ("missing required fields", "{}"),
        ("SMILES", json.dumps(CLIENT_JSON | {"smiles": "C"})),
        (
            "lone-surrogate solvent",
            json.dumps(
                CLIENT_JSON
                | {
                    "nmr": CLIENT_JSON["nmr"] | {"solvent": "\ud800"},
                }
            ),
        ),
    )
    for case_name, text in rejected_inputs:
        try:
            interpret_freeform_json(ProviderFreeformInput(text=text))
        except InputInterpretationError:
            pass
        else:
            raise AssertionError(f"interpreter accepted {case_name}")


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


class _CapacityTokenizer:
    # IDs 1..6 are stripped by the fake token contract. Backslash proves the
    # bound measures JSON escape expansion rather than source characters.
    _TOKENS = ("?", "b", "e", "s", "p", "c", "m", "\\", "C")

    def __len__(self) -> int:
        return len(self._TOKENS)

    def convert_ids_to_tokens(self, token_id: int) -> str:
        return self._TOKENS[token_id]


def _fake_resources() -> SimpleNamespace:
    vocabulary = _AcceptAllVocabulary()
    return SimpleNamespace(
        cfg=SimpleNamespace(
            model=SimpleNamespace(
                atom_prototypes=SimpleNamespace(slot_count=2**31 - 1),
            )
        ),
        client_nmr_codec=SimpleNamespace(
            multiplicity_vocabulary=vocabulary,
            solvent_vocabulary=vocabulary,
        ),
        device=SimpleNamespace(type="cpu"),
        tokenizer=_CapacityTokenizer(),
        token_contract=OutputTokenContract.of(
            vocab_size=9,
            unk_token_id=0,
            bos_token_id=1,
            eos_token_id=2,
            sep_token_id=3,
            pad_token_id=4,
            cls_token_id=5,
            mask_token_id=6,
        ),
    )


class _CapacityInference:
    def __init__(self) -> None:
        self.resources = _fake_resources()
        self.generation_calls = 0

    def generate_from_nmr(
        self,
        *,
        decode: DecodeConfig,
        **_arguments: object,
    ) -> GenerationOutput:
        self.generation_calls += 1
        candidates = [
            GeneratedCandidate(token_ids=[8], tokens=["C"], text="C")
            for _ in range(decode.num_return_sequences)
        ]
        return GenerationOutput(branch="nmr", decode=decode, candidates=candidates)


class _FailingInference:
    def __init__(self) -> None:
        self.resources = _fake_resources()

    def generate_from_nmr(self, **_arguments: object) -> None:
        raise RuntimeError("private inference diagnostic")


class _ContradictoryTokenEvidenceInference:
    def __init__(self) -> None:
        self.resources = _fake_resources()

    def generate_from_nmr(
        self,
        *,
        decode: DecodeConfig,
        **_arguments: object,
    ) -> GenerationOutput:
        candidates = [
            GeneratedCandidate(token_ids=[8], tokens=["N"], text="N")
            for _ in range(decode.num_return_sequences)
        ]
        return GenerationOutput(branch="nmr", decode=decode, candidates=candidates)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", choices=EXECUTION_DEVICES, required=True)
    arguments = parser.parse_args()
    raise SystemExit(main(device=arguments.device))
