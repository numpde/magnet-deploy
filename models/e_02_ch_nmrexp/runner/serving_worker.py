"""Serve checkpoint-backed E02 inference on one inherited private session.

The worker loads the verified model component once, owns all request/response
bytes, and maps request rejection separately from execution failure. The
supervisor owns the child/session fence; Docker owns container replacement.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import socket
import time
from typing import Never, cast

from omegaconf import OmegaConf
import torch

from magnet.stairway.e_02_ch_nmrexp.client_input import (
    ClientNmrInput,
    ClientInputError,
)
from magnet.stairway.e_02_ch_nmrexp.inference import (
    ModelInputRejected,
    NmrInference,
)
from magnet.stairway.e_02_ch_nmrexp.generation.candidates import (
    DecodeConfig,
    GeneratedCandidate,
)
from magnet.stairway.e_02_ch_nmrexp.data.nmr_schema import NMR_J_SLOTS
from magnet.tokenizers.output_token_contract import OutputTokenContract
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.failure_message import (
    is_failure_message,
    truncate_failure_message,
)
from magnet_provider.runner_session import RunnerSessionClosed
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REJECTED_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    MAX_FRAME_BYTES,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    READY_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
    decode_model_input,
    generation_candidate_fields,
    receive_document,
    send_document,
    validate_generate_request,
    validate_model_input_request,
)


EXECUTION_FAILURE_STATUS = 70
EXECUTION_DEVICES = ("cpu", "cuda:0")

_COMPONENT_ROOT = Path("/opt/e02")
_CHECKPOINT_PATH = _COMPONENT_ROOT / "runner/release/checkpoint.pt"
_RUN_CONFIG_PATH = _COMPONENT_ROOT / "runner/release/config.yaml"
_MAX_PEAKS = 256
_LOGGER = logging.getLogger("magnet_runner.worker")
_LOGGER.addHandler(logging.NullHandler())
_LOG_FORMAT = "%(levelname)s %(name)s %(message)s"


class ServingExecutionError(RuntimeError):
    """The model call failed or returned an unusable generation."""


class GenerationRejected(ValueError):
    """The loaded component cannot safely admit or execute this request."""


class ModelInputRejectedByRunner(GenerationRejected):
    """The runner rejected model input with correction evidence."""

    def __init__(self, diagnostic: str) -> None:
        if not is_failure_message(diagnostic):
            raise ValueError(
                "model input rejection did not contain a publishable diagnostic"
            )
        super().__init__(diagnostic)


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
    inference: NmrInference,
    load_seconds: float,
) -> int:
    """Serve one owner after the model-load readiness prerequisite succeeds."""

    atom_slots = inference.codec.node_slots
    if type(atom_slots) is not int or atom_slots < 1:
        raise RuntimeError("loaded model has invalid atom-slot capacity")
    maximum_token_id, maximum_visible_token_bytes = _loaded_response_token_bounds(
        inference
    )

    # The entrypoint verifies the copied Magnet source and release artifacts;
    # reaching readiness additionally proves that the model loaded.
    send_document(
        connection,
        {"schema_id": READY_SCHEMA_ID},
    )
    _LOGGER.info(
        "event=model_ready device=%s load_seconds=%.3f "
        "atom_capacity=%d peak_capacity=%d "
        "couplings_per_peak_capacity=%d",
        inference.device,
        load_seconds,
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
                request_started_at=request_started_at,
            )
            continue
        request_json, request_id, seed, decode_config = _parse_generate_command(
            request_json
        )
        _LOGGER.info(
            "event=request_received request_id=%d candidates=%d beams=%d "
            "max_new_tokens=%d sampling=%s cache=%s",
            request_id,
            decode_config.num_return_sequences,
            decode_config.num_beams,
            decode_config.max_new_tokens,
            str(decode_config.do_sample).lower(),
            str(decode_config.use_cache).lower(),
        )
        try:
            nmr_input = _accepted_model_input(
                request_json["model_input"],
                inference=inference,
            )
            if (
                _generation_response_ceiling_bytes(
                    request_json,
                    maximum_token_id=maximum_token_id,
                    maximum_visible_token_bytes=maximum_visible_token_bytes,
                )
                > MAX_FRAME_BYTES
            ):
                # Establish loaded-component capacity before the model call;
                # the neutral rejection keeps this boot reusable.
                raise GenerationRejected(
                    "the response could exceed the runner frame limit"
                )
        except ModelInputRejectedByRunner as error:
            _send_model_input_rejection(
                connection,
                request_id=request_id,
                diagnostic=str(error),
            )
            _LOGGER.info(
                "event=model_input_rejected request_id=%d reason=%r "
                "duration_seconds=%.3f",
                request_id,
                str(error),
                time.monotonic() - request_started_at,
            )
            continue
        except GenerationRejected as error:
            send_document(
                connection,
                {
                    "diagnostic": str(error),
                    "request_id": request_id,
                    "schema_id": GENERATE_REJECTED_SCHEMA_ID,
                },
            )
            _LOGGER.info(
                "event=request_rejected request_id=%d reason=%r "
                "duration_seconds=%.3f",
                request_id,
                str(error),
                time.monotonic() - request_started_at,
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
            sum(len(spectrum.peaks) for spectrum in nmr_input.spectra),
            sum(entry.count for entry in nmr_input.atom_inventory),
        )
        try:
            response_json = _execute_generation(
                request_json=request_json,
                seed=seed,
                nmr_input=nmr_input,
                decode_config=decode_config,
                inference=inference,
                maximum_visible_token_bytes=maximum_visible_token_bytes,
            )
        except ServingExecutionError as error:
            return _finish_execution_failure(
                connection,
                request_id=request_id,
                request_started_at=request_started_at,
                error=error,
            )
        send_document(connection, response_json)
        _LOGGER.info(
            "event=request_succeeded request_id=%d candidates=%d "
            "duration_seconds=%.3f",
            request_id,
            decode_config.num_return_sequences,
            time.monotonic() - request_started_at,
        )


def _serve_model_input_validation(
    connection: socket.socket,
    *,
    request_json: JsonValue,
    inference: NmrInference,
    request_started_at: float,
) -> None:
    """Return the loaded model's input-admission decision without generation."""

    request = validate_model_input_request(request_json)
    request_id = cast(int, request["request_id"])
    try:
        _accepted_model_input(request["model_input"], inference=inference)
    except ModelInputRejectedByRunner as error:
        _send_model_input_rejection(
            connection,
            request_id=request_id,
            diagnostic=str(error),
        )
        _LOGGER.info(
            "event=model_input_rejected request_id=%d reason=%r "
            "duration_seconds=%.3f",
            request_id,
            str(error),
            time.monotonic() - request_started_at,
        )
        return
    send_document(
        connection,
        {
            "request_id": request_id,
            "schema_id": VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
        },
    )
    _LOGGER.info(
        "event=model_input_accepted request_id=%d duration_seconds=%.3f",
        request_id,
        time.monotonic() - request_started_at,
    )


def _send_model_input_rejection(
    connection: socket.socket,
    *,
    request_id: int,
    diagnostic: str,
) -> None:
    """Publish the diagnostic admitted when model input conversion failed."""

    send_document(
        connection,
        {
            "diagnostic": diagnostic,
            "request_id": request_id,
            "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
        },
    )


def _load_inference(*, device: str) -> NmrInference:
    """Load the image-identified checkpoint and config on the selected device.

    Fixed in-image paths prevent runtime configuration from selecting a model
    component different from the one covered by the image input identity.
    """

    return NmrInference.from_checkpoint(
        checkpoint_path=_CHECKPOINT_PATH,
        config=OmegaConf.load(_RUN_CONFIG_PATH),
        device=device,
    )


def _require_loaded_device(
    inference: NmrInference,
    *,
    expected: torch.device,
) -> None:
    """Refuse readiness unless the complete loaded model matches composition."""

    model = inference.model
    if (
        inference.device != expected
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
        num_return_sequences=cast(int, decode_json["num_return_sequences"]),
        num_beams=cast(int, decode_json["num_beams"]),
        do_sample=cast(bool, decode_json["do_sample"]),
        top_k=cast(int | None, decode_json["top_k"]),
        top_p=(
            None
            if decode_json["top_p"] is None
            else float(cast(str, decode_json["top_p"]))
        ),
        temperature=float(cast(str, decode_json["temperature"])),
        use_cache=cast(bool, decode_json["use_cache"]),
    )
    return request_json, request_id, seed, decode_config


def _accepted_model_input(
    model_input_value: JsonValue,
    *,
    inference: NmrInference,
) -> ClientNmrInput:
    """Decode and admit model input against runner capacity and the loaded codec."""

    try:
        nmr_input = decode_model_input(model_input_value)
    except ClientInputError as error:
        _raise_model_input_rejection(error)
    _require_peak_capacity(nmr_input)
    try:
        # The loaded codec owns atom, nucleus, measurement, and vocabulary
        # admission. Probe it independently for every request so
        # representability failure stays on the reusable rejection channel;
        # generation converts again inside the separately classified model call.
        inference.codec.to_model(nmr_input)
    except ModelInputRejected as error:
        _raise_model_input_rejection(error)
    return nmr_input


def _raise_model_input_rejection(error: Exception, /) -> Never:
    diagnostic = str(error)
    if not is_failure_message(diagnostic):
        raise ServingExecutionError(
            f"model input rejection raised {type(error).__name__}: {diagnostic}"
        ) from error
    raise ModelInputRejectedByRunner(diagnostic) from error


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
            "schema_id": GENERATE_FAILED_SCHEMA_ID,
        },
    )
    return EXECUTION_FAILURE_STATUS


def _require_peak_capacity(nmr_input: ClientNmrInput) -> None:
    """Fence the runner's operational peak allocation before model preparation."""

    if sum(len(spectrum.peaks) for spectrum in nmr_input.spectra) > _MAX_PEAKS:
        raise ModelInputRejectedByRunner(
            "Cannot prepare model input: the submitted spectra contain more than "
            f"{_MAX_PEAKS} peaks, which is the loaded runner capacity. No lossless "
            "projection of the complete peak list exists for this model."
        )


def _execute_generation(
    *,
    request_json: dict[str, JsonValue],
    seed: int,
    nmr_input: ClientNmrInput,
    decode_config: DecodeConfig,
    inference: NmrInference,
    maximum_visible_token_bytes: int,
) -> JsonValue:
    """Confine arbitrary model exceptions to the execution-failure channel."""

    try:
        generation = inference.generate(
            client_input=nmr_input,
            decode=decode_config,
            seed=seed,
        )
        # A success response means this request is mechanically quiescent,
        # including device work that Python may otherwise have queued. A CUDA
        # fault instead poisons the boot; process exit is then the resource fence.
        if inference.device.type == "cuda":
            torch.cuda.synchronize(inference.device)
    except Exception as error:
        raise ServingExecutionError(
            f"model execution raised {type(error).__name__}: {error}"
        ) from error
    return _generation_response(
        request_json=request_json,
        decode_config=decode_config,
        generation=generation,
        tokenizer=inference.tokenizer,
        token_contract=inference.token_contract,
        maximum_visible_token_bytes=maximum_visible_token_bytes,
    )


def _generation_response(
    *,
    request_json: dict[str, JsonValue],
    decode_config: DecodeConfig,
    generation: object,
    tokenizer: object,
    token_contract: OutputTokenContract,
    maximum_visible_token_bytes: int,
) -> JsonValue:
    """Return generated values with the exact validated execution command."""

    # Facade outputs are owned values, not a structural port. Guard their exact
    # carriers before attribute or equality access so a foreign return cannot
    # bypass the runner's classified execution-failure channel.
    if type(generation) is not tuple:
        raise ServingExecutionError(
            "the model returned an unsupported generation object"
        )
    if len(generation) != decode_config.num_return_sequences:
        raise ServingExecutionError(
            "the model returned a candidate count that differs from the request"
        )
    candidates: list[JsonValue] = []
    candidate_fields = generation_candidate_fields(request_json)
    for candidate in generation:
        if type(candidate) is not GeneratedCandidate:
            raise ServingExecutionError(
                "the model returned an unsupported candidate object"
            )
        if (
            type(candidate.token_ids) is not tuple
            or not 1 <= len(candidate.token_ids) <= decode_config.max_new_tokens
            or any(
                type(token_id) is not int
                or not 0 <= token_id < token_contract.vocab_size
                for token_id in candidate.token_ids
            )
        ):
            raise ServingExecutionError(
                "a generated candidate contains invalid token ids"
            )
        if (
            type(candidate.tokens) is not tuple
            or len(candidate.tokens) > len(candidate.token_ids)
            or any(
                not _is_bounded_visible_token(
                    token,
                    maximum_bytes=maximum_visible_token_bytes,
                )
                for token in candidate.tokens
            )
            or candidate.smiles != "".join(candidate.tokens)
        ):
            raise ServingExecutionError(
                "a generated candidate contains invalid visible-token evidence"
            )
        try:
            token_ids = torch.tensor(
                candidate.token_ids,
                dtype=torch.long,
                device="cpu",
            )
            expected_tokens = token_contract.visible_token_texts(tokenizer, token_ids)
        except Exception as error:
            raise ServingExecutionError(
                "generated token ids could not be projected through the "
                f"loaded tokenizer because {type(error).__name__} was raised: "
                f"{error}"
            ) from error
        if (
            candidate.tokens != tuple(expected_tokens)
            or candidate.smiles != "".join(expected_tokens)
        ):
            raise ServingExecutionError(
                "generated token ids contradict the returned visible-token evidence"
            )
        projected: dict[str, JsonValue] = {"smiles": candidate.smiles}
        if "token_ids" in candidate_fields:
            projected["token_ids"] = list(candidate.token_ids)
        if "tokens" in candidate_fields:
            projected["tokens"] = list(candidate.tokens)
        candidates.append(projected)
    return _generation_response_document(request_json, candidates=candidates)


def _generation_response_document(
    request_json: dict[str, JsonValue],
    *,
    candidates: list[JsonValue],
) -> dict[str, JsonValue]:
    """Build the one success envelope used by execution and capacity proof."""

    return {
        "candidates": candidates,
        # Preserve the exact decimal-bearing request facts. Serializing the
        # facade's floats here would silently change execution evidence.
        "decode": request_json["decode"],
        "model_input": request_json["model_input"],
        "request_id": request_json["request_id"],
        "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
        "seed": request_json["seed"],
    }


def _loaded_response_token_bounds(
    inference: NmrInference,
) -> tuple[int, int]:
    """Derive response-size facts from the exact loaded tokenizer contract."""

    tokenizer = inference.tokenizer
    token_contract = inference.token_contract
    vocabulary_size = token_contract.vocab_size
    if (
        type(vocabulary_size) is not int
        or vocabulary_size < 1
        or len(tokenizer) != vocabulary_size
    ):
        raise RuntimeError("loaded tokenizer and output token contract differ")

    stripped_ids = frozenset(token_contract.special.stripped_decode_token_ids)
    visible_widths: list[int] = []
    for token_id in range(vocabulary_size):
        token = tokenizer.convert_ids_to_tokens(token_id)
        if type(token) is not str:
            raise RuntimeError("loaded tokenizer returned a non-string token")
        if token_id not in stripped_ids:
            try:
                visible_widths.append(_json_string_content_bytes(token))
            except ValueError as error:
                raise RuntimeError(
                    "loaded tokenizer returned non-canonical token text: "
                    f"{error}"
                ) from error
    if not visible_widths:
        raise RuntimeError("loaded output token contract has no visible token")
    return vocabulary_size - 1, max(visible_widths)


def _generation_response_ceiling_bytes(
    request_json: dict[str, JsonValue],
    *,
    maximum_token_id: int,
    maximum_visible_token_bytes: int,
) -> int:
    """Measure a safe envelope ceiling from independently bounded fields."""

    decode_json = cast(dict[str, JsonValue], request_json["decode"])
    maximum_tokens = cast(int, decode_json["max_new_tokens"])
    candidate_count = cast(int, decode_json["num_return_sequences"])
    candidate_fields = generation_candidate_fields(request_json)
    text_content_bytes = (
        maximum_visible_token_bytes
        * maximum_tokens
        * candidate_count
    )
    visible_content_bytes = text_content_bytes
    if "tokens" in candidate_fields:
        visible_content_bytes += text_content_bytes
    if visible_content_bytes > MAX_FRAME_BYTES:
        # This cheap lower bound avoids allocating a synthetic witness already
        # known not to fit.
        return MAX_FRAME_BYTES + 1
    # ASCII occupies one canonical byte per character. It represents any
    # loaded token having the same encoded width, including escaped tokens.
    widest_token = "x" * maximum_visible_token_bytes
    maximum_candidate: dict[str, JsonValue] = {
        "smiles": widest_token * maximum_tokens,
    }
    if "token_ids" in candidate_fields:
        maximum_candidate["token_ids"] = [maximum_token_id] * maximum_tokens
    if "tokens" in candidate_fields:
        maximum_candidate["tokens"] = [widest_token] * maximum_tokens
    response = _generation_response_document(
        request_json,
        candidates=[maximum_candidate] * candidate_count,
    )
    return len(canonical_json_bytes(response))


def _is_bounded_visible_token(value: object, *, maximum_bytes: int) -> bool:
    if type(value) is not str:
        return False
    try:
        return _json_string_content_bytes(value) <= maximum_bytes
    except ValueError:
        return False


def _json_string_content_bytes(value: str) -> int:
    encoded = canonical_json_bytes(value)
    # Canonical strings have exactly one opening and one closing quote.
    return len(encoded) - 2


def main() -> int:
    """Project the private session's terminal fact as one process exit status.

    Owner-session closure returns 72, classified execution failure is returned
    by ``serve`` as 70, and model-startup failure or an unexpected fault
    returns 1.
    """

    _configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--session-fd", type=int, required=True)
    parser.add_argument("--device", choices=EXECUTION_DEVICES, required=True)
    arguments = parser.parse_args()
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
