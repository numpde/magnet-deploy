"""Serve checkpoint-backed E01 inference on one inherited private session.

The worker loads the verified model component once, owns all request/response
bytes, and maps request rejection separately from execution failure. The
supervisor owns the child/session fence; Docker owns container replacement.
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import socket
import time
from typing import Never, cast

from omegaconf import OmegaConf
import torch

from magnet import PATHS
from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    ClientInputError,
)
from magnet.stairway.e_01_jvae_nmrexp.data.nmr_schema import NMR_J_SLOTS
from magnet.stairway.e_01_jvae_nmrexp.inference import (
    ModelInputRejected,
    MoleculeInference,
)
from magnet.utils.files import resolve_path
from provider_core.result_verbosity import ResultVerbosity
from magnet_provider.canonical_json import JsonValue
from magnet.generation import ModelOperationFailed, DecodeConfig
from magnet_provider.generation_result import GenerationResultTooLarge, generation_result_json
from magnet_provider.failure_message import truncate_failure_message
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import (
    GENERATE_FAILED_SCHEMA_ID,
    MODEL_OPERATION_FAILED_SCHEMA_ID,
    GENERATE_RESULT_TOO_LARGE_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    READY_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
    decode_model_input,
    receive_document,
    send_document,
    validate_generate_request,
    validate_model_input_request,
)
from magnet_provider.runner_session import RunnerSessionClosed, RunnerSessionError


EXECUTION_FAILURE_STATUS = 70
EXECUTION_DEVICES = ("cpu", "cuda:0")

_COMPONENT_ROOT = Path("/opt/e01")
_CHECKPOINT_PATH = _COMPONENT_ROOT / "runner/release/checkpoint.pt"
_RUN_CONFIG_PATH = _COMPONENT_ROOT / "runner/release/config.yaml"
_MAX_ELEMENTS = 32
_MAX_PEAKS = 256
_LOGGER = logging.getLogger("magnet_runner.worker")
_LOGGER.addHandler(logging.NullHandler())
_LOG_FORMAT = "%(levelname)s %(name)s %(message)s"


class ServingExecutionError(RuntimeError):
    """The model call failed or returned an unusable generation."""


class ServingModelOperationError(ServingExecutionError):
    """A CPU model invocation failed before it returned."""


class ModelInputRejectedByRunner(ValueError):
    """Carry a reusable rejection projected to the API diagnostic limit."""

    def __init__(self, diagnostic: str) -> None:
        super().__init__(truncate_failure_message(diagnostic))


def serve(connection: socket.socket, *, device: str) -> int:
    """Load one model boot, publish readiness, and serve until session closure.

    Startup failure occurs before any request is accepted. Once ready, request
    rejection keeps the boot reusable, while execution failure returns the
    dedicated status that exits the supervisor/container so Docker may publish
    a fresh boot.
    """

    started_at = time.monotonic()
    _LOGGER.info("event=model_loading device=%s", device)
    try:
        inference = _load_inference(device=device)
        _require_loaded_device(inference, expected=torch.device(device))
    except Exception as error:
        _LOGGER.error(
            "event=model_load_failed device=%s error_type=%s",
            device,
            type(error).__name__,
            exc_info=True,
        )
        return 1
    return _serve_loaded(
        connection,
        inference=inference,
        load_seconds=time.monotonic() - started_at,
    )


def _serve_loaded(
    connection: socket.socket,
    *,
    inference: MoleculeInference,
    load_seconds: float,
) -> int:
    """Serve one owner after the model-load readiness prerequisite succeeds."""

    atom_slots = inference.resources.cfg.model.atom_prototypes.slot_count
    if type(atom_slots) is not int or atom_slots < 1:
        raise RuntimeError("loaded model has invalid atom-slot capacity")
    send_document(
        connection,
        {"schema_id": READY_SCHEMA_ID},
    )
    _LOGGER.info(
        "event=model_ready device=%s load_seconds=%.3f "
        "element_capacity=%d atom_capacity=%d peak_capacity=%d "
        "couplings_per_peak_capacity=%d",
        inference.resources.device,
        load_seconds,
        _MAX_ELEMENTS,
        atom_slots,
        _MAX_PEAKS,
        NMR_J_SLOTS,
    )

    while True:
        request_json = receive_document(connection)
        request_started_at = time.monotonic()
        if (
            type(request_json) is dict
            and request_json.get("schema_id")
            == VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID
        ):
            _serve_model_input_validation(
                connection,
                request_json=request_json,
                inference=inference,
                atom_slots=atom_slots,
            )
            continue
        request_json, request_id, seed, decode_config = _parse_generate_command(
            request_json
        )
        _LOGGER.info(
            "event=request_received request_id=%d candidates=%d beams=%d "
            "min_new_tokens=%d max_new_tokens=%d sampling=%s cache=%s",
            request_id,
            decode_config.num_return_sequences,
            decode_config.num_beams,
            decode_config.min_new_tokens,
            decode_config.max_new_tokens,
            str(decode_config.do_sample).lower(),
            str(decode_config.use_cache).lower(),
        )
        try:
            nmr_input = _accepted_model_input(
                request_json["model_input"],
                atom_slots=atom_slots,
                inference=inference,
            )
        except ModelInputRejectedByRunner as error:
            _send_model_input_rejection(
                connection,
                request_id=request_id,
                diagnostic=str(error),
            )
            continue
        except ServingExecutionError as error:
            return _finish_execution_failure(
                connection,
                request_id=request_id,
                request_started_at=request_started_at,
                error=error,
            )
        _LOGGER.info(
            "event=generation_started request_id=%d peaks=%d atoms=%d",
            request_id,
            len(nmr_input.peaks),
            sum(nmr_input.atom_counts.values()),
        )
        try:
            response_json = _execute_generation(
                request_json=request_json,
                seed=seed,
                nmr_input=nmr_input,
                decode_config=decode_config,
                inference=inference,
            )
        except GenerationResultTooLarge:
            _send_result_too_large(connection, request_id=request_id, limit="public_result")
            continue
        except ServingExecutionError as error:
            return _finish_execution_failure(
                connection,
                request_id=request_id,
                request_started_at=request_started_at,
                error=error,
            )
        try:
            send_document(connection, response_json)
        except RunnerSessionError as error:
            if error.reason != "frame_too_large":
                raise
            _send_result_too_large(connection, request_id=request_id, limit="control_frame")
            continue
        _LOGGER.info(
            "event=request_succeeded request_id=%d candidates=%d "
            "duration_seconds=%.3f",
            request_id,
            decode_config.num_return_sequences,
            time.monotonic() - request_started_at,
        )


def _load_inference(*, device: str) -> MoleculeInference:
    """Load the image-identified checkpoint and config on the selected device.

    Fixed in-image paths prevent runtime configuration from selecting a model
    component different from the one covered by the image input identity.
    """

    cfg = OmegaConf.load(_RUN_CONFIG_PATH)
    return MoleculeInference.from_checkpoint(
        ckpt_path=_CHECKPOINT_PATH,
        config_path=_RUN_CONFIG_PATH,
        tokenizer_inventory_path=resolve_path(
            path=cfg["x-grimace-token-inventory-path"],
            base=PATHS.DATASETS,
        ),
        nmr_vocab_dir=resolve_path(
            cfg.nmr_vocab.path,
            base=PATHS.DATASETS,
        ).parent,
        device=device,
    )


def _require_loaded_device(
    inference: MoleculeInference,
    *,
    expected: torch.device,
) -> None:
    """Refuse readiness unless the complete loaded model matches composition."""

    model = inference.resources.model
    if (
        inference.resources.device != expected
        or any(value.device != expected for value in model.parameters())
        or any(value.device != expected for value in model.buffers())
    ):
        raise RuntimeError("loaded inference is outside the selected device")


def _parse_generate_command(
    request_value: JsonValue,
) -> tuple[dict[str, JsonValue], int, int, DecodeConfig]:
    """Validate request correlation and decode facts before classification."""

    request_json = validate_generate_request(request_value)
    request_id = cast(int, request_json["request_id"])
    seed = cast(int, request_json["seed"])
    decode_json = cast(dict[str, JsonValue], request_json["decode"])
    decode_config = DecodeConfig(
        max_new_tokens=cast(int, decode_json["max_new_tokens"]),
        min_new_tokens=cast(int, decode_json["min_new_tokens"]),
        num_return_sequences=cast(int, decode_json["num_return_sequences"]),
        num_beams=cast(int, decode_json["num_beams"]),
        do_sample=cast(bool, decode_json["do_sample"]),
        top_k=cast(int | None, decode_json["top_k"]),
        top_p=float(cast(str, decode_json["top_p"])),
        temperature=float(cast(str, decode_json["temperature"])),
        use_cache=cast(bool, decode_json["use_cache"]),
    )
    return request_json, request_id, seed, decode_config


def _accepted_model_input(
    model_input_value: JsonValue,
    *,
    atom_slots: int,
    inference: MoleculeInference,
) -> Client1HNmrInput:
    """Decode and admit model input against runner capacity and the loaded codec."""

    try:
        nmr_input = decode_model_input(model_input_value)
    except ClientInputError as error:
        _raise_model_input_rejection(error)
    _require_model_capacity(nmr_input, atom_slots=atom_slots)
    try:
        # The loaded codec owns vocabulary and representation admission. Probe
        # it independently for every request so representability failure stays
        # on the reusable rejection channel; generation converts again inside
        # the separately classified model call.
        inference.resources.client_nmr_codec.to_model(nmr_input)
    except ModelInputRejected as error:
        _raise_model_input_rejection(error)
    return nmr_input


def _raise_model_input_rejection(error: Exception, /) -> Never:
    """Map a domain input error to the reusable runner rejection channel.

    The routing exception carries all publishable evidence. Its source may
    retain the unbounded input removed by projection, so it is not chained.
    """

    raise ModelInputRejectedByRunner(str(error)) from None


def _finish_execution_failure(
    connection: socket.socket,
    *,
    request_id: int,
    request_started_at: float,
    error: ServingExecutionError,
) -> int:
    """Publish one API-bounded diagnostic and retire the loaded model boot."""

    diagnostic = truncate_failure_message(str(error))
    _LOGGER.error(
        "event=request_execution_failed request_id=%d duration_seconds=%.3f",
        request_id,
        time.monotonic() - request_started_at,
        exc_info=True,
    )
    send_document(
        connection,
        {
            "diagnostic": diagnostic,
            "request_id": request_id,
            "schema_id": (MODEL_OPERATION_FAILED_SCHEMA_ID
                          if type(error) is ServingModelOperationError
                          else GENERATE_FAILED_SCHEMA_ID),
        },
    )
    return EXECUTION_FAILURE_STATUS


def _require_model_capacity(
    nmr_input: Client1HNmrInput,
    *,
    atom_slots: int,
) -> None:
    """Fence loaded execution capacity without inventing scientific policy."""

    if len(nmr_input.atom_counts) > _MAX_ELEMENTS:
        raise ModelInputRejectedByRunner(
            f"Cannot prepare model input: {len(nmr_input.atom_counts)} element "
            f"kinds exceed the runner limit of {_MAX_ELEMENTS}."
        )
    if sum(nmr_input.atom_counts.values()) > atom_slots:
        raise ModelInputRejectedByRunner(
            "Cannot prepare model input: total atom count "
            f"{sum(nmr_input.atom_counts.values())} exceeds the loaded model "
            f"limit of {atom_slots}."
        )
    if len(nmr_input.peaks) > _MAX_PEAKS:
        raise ModelInputRejectedByRunner(
            f"Cannot prepare model input: {len(nmr_input.peaks)} peaks exceed "
            f"the runner limit of {_MAX_PEAKS}."
        )


def _send_model_input_rejection(
    connection: socket.socket,
    *,
    request_id: int,
    diagnostic: str,
) -> None:
    send_document(connection, {
        "diagnostic": diagnostic,
        "request_id": request_id,
        "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
    })


def _serve_model_input_validation(
    connection: socket.socket,
    *,
    request_json: JsonValue,
    inference: MoleculeInference,
    atom_slots: int,
) -> None:
    request = validate_model_input_request(request_json)
    request_id = cast(int, request["request_id"])
    try:
        _accepted_model_input(
            request["model_input"], atom_slots=atom_slots, inference=inference
        )
    except ModelInputRejectedByRunner as error:
        _send_model_input_rejection(
            connection, request_id=request_id, diagnostic=str(error)
        )
        return
    send_document(connection, {
        "request_id": request_id,
        "schema_id": VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
    })


def _execute_generation(
    *,
    request_json: dict[str, JsonValue],
    seed: int,
    nmr_input: Client1HNmrInput,
    decode_config: DecodeConfig,
    inference: MoleculeInference,
) -> JsonValue:
    """Confine arbitrary model exceptions to the execution-failure channel."""

    try:
        try:
            generation = inference.generate_from_nmr(
                nmr_input=nmr_input,
                decode=decode_config,
                seed=seed,
            )
        except ModelOperationFailed as error:
            if inference.resources.device.type == "cpu":
                raise ServingModelOperationError(str(error)) from error
            raise
        # A success response means this request is mechanically quiescent,
        # including device work that Python may otherwise have queued. A CUDA
        # fault instead poisons the boot; process exit is then the resource fence.
        if inference.resources.device.type == "cuda":
            torch.cuda.synchronize(inference.resources.device)
        result_json = generation_result_json(
            generation, context=request_json["result_context"],
            model_input=request_json["model_input"], decode=request_json["decode"],
            seed=seed, maximum_bytes=request_json["maximum_result_bytes"],
            verbosity=ResultVerbosity(request_json["verbosity"]),
        )
    except (GenerationResultTooLarge, ServingModelOperationError):
        raise
    except Exception as error:
        raise ServingExecutionError(
            f"model execution raised {type(error).__name__}: {error}"
        ) from error
    return {
        "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
        "request_id": request_json["request_id"],
        "result_json": result_json,
    }


def _send_result_too_large(
    connection: socket.socket, *, request_id: int, limit: str,
) -> None:
    send_document(connection, {
        "schema_id": GENERATE_RESULT_TOO_LARGE_SCHEMA_ID,
        "request_id": request_id,
    })
    _LOGGER.info(
        "event=request_result_too_large request_id=%d limit=%s",
        request_id, limit,
    )


def main() -> int:
    """Project the private session's terminal fact as one process exit status.

    Owner-session closure returns 72, classified execution failure is returned
    by ``serve`` as 70, and model-startup failure or an unexpected fault
    returns 1.
    """

    _configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--session-fd", type=int, required=True)
    parser.add_argument("--lease-fd", type=int, required=True)
    parser.add_argument("--operation", required=True)
    parser.add_argument("--device", choices=EXECUTION_DEVICES, required=True)
    arguments = parser.parse_args()
    # Retain the SDK lifetime lease through exit without passing it to later execs.
    os.set_inheritable(arguments.lease_fd, False)
    try:
        with socket.socket(fileno=arguments.session_fd) as connection:
            return serve(connection, device=arguments.device)
    except RunnerSessionClosed:
        return 72
    except Exception as error:
        _LOGGER.error(
            "event=worker_failed error_type=%s",
            type(error).__name__,
            exc_info=True,
        )
        return 1


def _configure_logging() -> None:
    """Expose runner-owned INFO without promoting dependency chatter."""

    logging.basicConfig(level=logging.WARNING, format=_LOG_FORMAT, force=True)
    logging.getLogger("transformers").setLevel(logging.ERROR)
    logging.getLogger("magnet_runner").setLevel(logging.INFO)


if __name__ == "__main__":
    raise SystemExit(main())
