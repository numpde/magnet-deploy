"""Serve checkpoint-backed E01 inference on one inherited private session.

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
from typing import cast

from omegaconf import OmegaConf
import torch

from magnet import PATHS
from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    ClientInputError,
)
from magnet.stairway.e_01_jvae_nmrexp.data.nmr_schema import NMR_J_SLOTS
from magnet.stairway.e_01_jvae_nmrexp.inference import (
    DecodeConfig,
    GeneratedCandidate,
    GenerationOutput,
    MoleculeInference,
)
from magnet.tokenizers.output_token_contract import OutputTokenContract
from magnet.utils.files import resolve_path
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.failure_message import (
    MAX_FAILURE_MESSAGE_CHARS,
    is_failure_message,
)
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import (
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
from magnet_provider.runner_session import RunnerSessionClosed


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


class GenerationRejected(ValueError):
    """The loaded component cannot safely admit or execute this request."""


class ModelInputRejectedByRunner(GenerationRejected):
    """The runner rejected model input with correction evidence."""

    def __init__(self, diagnostic: str) -> None:
        super().__init__(_bounded_diagnostic(diagnostic))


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
        # Startup has no request payload, so the exception type is safe and
        # useful. Exception text can contain library paths and stays private.
        _LOGGER.error(
            "event=model_load_failed device=%s error_type=%s",
            device,
            type(error).__name__,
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
    maximum_token_id, maximum_visible_token_bytes = _loaded_response_token_bounds(
        inference
    )

    # The entrypoint verifies the copied Magnet source and six model artifacts;
    # reaching readiness additionally proves that the model loaded.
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
        _MAX_J_VALUES,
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
            continue
        except GenerationRejected as error:
            send_document(
                connection,
                {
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
                maximum_visible_token_bytes=maximum_visible_token_bytes,
            )
        except ServingExecutionError as error:
            # This is the entire public execution-failure projection. The
            # process exits after sending it: an arbitrary model/runtime fault
            # cannot certify that this loaded boot remains safe to reuse.
            _LOGGER.error(
                "event=request_execution_failed request_id=%d reason=%r "
                "duration_seconds=%.3f",
                request_id,
                str(error),
                time.monotonic() - request_started_at,
            )
            send_document(
                connection,
                {
                    "request_id": request_id,
                    "schema_id": GENERATE_FAILED_SCHEMA_ID,
                },
            )
            return EXECUTION_FAILURE_STATUS
        send_document(connection, response_json)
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
    """Decode input and admit it against runner limits and loaded vocabulary."""

    try:
        nmr_input = decode_model_input(model_input_value)
    except ClientInputError:
        raise ModelInputRejectedByRunner(
            "Cannot prepare model input: the interpreted value does not satisfy "
            "the runner input contract. Reconstruct every required field."
        ) from None
    _require_model_capacity(nmr_input, atom_slots=atom_slots)
    _require_loaded_labels(nmr_input, inference=inference)
    return nmr_input


def _require_loaded_labels(
    nmr_input: Client1HNmrInput,
    *,
    inference: MoleculeInference,
) -> None:
    """Reject labels absent from the loaded model vocabulary before execution."""

    codec = inference.resources.client_nmr_codec
    try:
        codec.solvent_vocabulary.id_for(nmr_input.solvent)
    except KeyError:
        raise ModelInputRejectedByRunner(
            "Cannot prepare model input: solvent "
            f"{nmr_input.solvent!r} is unsupported. Choose one of "
            f"{codec.solvent_vocabulary.id_to_value!r}."
        ) from None
    for peak_index, peak in enumerate(nmr_input.peaks):
        try:
            codec.multiplicity_vocabulary.id_for(peak.multiplicity)
        except KeyError:
            raise ModelInputRejectedByRunner(
                f"Cannot prepare model input: peak {peak_index} multiplicity "
                f"{peak.multiplicity!r} is unsupported. Choose one of "
                f"{codec.multiplicity_vocabulary.id_to_value!r}."
            ) from None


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
    if any(len(peak.j_vals) > NMR_J_SLOTS for peak in nmr_input.peaks):
        raise ModelInputRejectedByRunner(
            "Cannot prepare model input: a peak has more than "
            f"{NMR_J_SLOTS} J couplings. Split or correct that peak."
        )


def _bounded_diagnostic(value: str) -> str:
    if len(value) > MAX_FAILURE_MESSAGE_CHARS:
        value = value[: MAX_FAILURE_MESSAGE_CHARS - 1] + "…"
    if not is_failure_message(value):
        raise GenerationRejected("model input diagnostic is not publishable")
    return value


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
    maximum_visible_token_bytes: int,
) -> JsonValue:
    """Confine arbitrary model exceptions to the execution-failure channel."""

    try:
        generation = inference.generate_from_nmr(
            nmr_input=nmr_input,
            decode=decode_config,
            seed=seed,
        )
        # A success response means this request is mechanically quiescent,
        # including device work that Python may otherwise have queued. A CUDA
        # fault instead poisons the boot; process exit is then the resource fence.
        if inference.resources.device.type == "cuda":
            torch.cuda.synchronize(inference.resources.device)
    except Exception as error:
        # Model/library exceptions may contain private scientific values. The
        # exception class is safe operator evidence; its text and traceback
        # stay behind the closed failure projection.
        raise ServingExecutionError(
            f"model execution raised {type(error).__name__}"
        ) from None
    return _generation_response(
        request_json=request_json,
        decode_config=decode_config,
        generation=generation,
        tokenizer=inference.resources.tokenizer,
        token_contract=inference.resources.token_contract,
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
    if type(generation) is not GenerationOutput:
        raise ServingExecutionError(
            "the model returned an unsupported generation object"
        )
    if (
        type(generation.branch) is not str
        or type(generation.decode) is not DecodeConfig
        or type(generation.candidates) is not list
    ):
        raise ServingExecutionError(
            "the model returned an incomplete generation object"
        )
    if (
        generation.branch != "nmr"
        or generation.decode != decode_config
        or len(generation.candidates) != decode_config.num_return_sequences
    ):
        raise ServingExecutionError(
            "the model returned generation settings or candidate count "
            "that differ from the request"
        )
    candidates: list[JsonValue] = []
    candidate_fields = generation_candidate_fields(request_json)
    for candidate in generation.candidates:
        if type(candidate) is not GeneratedCandidate:
            raise ServingExecutionError(
                "the model returned an unsupported candidate object"
            )
        if (
            type(candidate.token_ids) is not list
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
            type(candidate.tokens) is not list
            or len(candidate.tokens) > len(candidate.token_ids)
            or any(
                not _is_bounded_visible_token(
                    token,
                    maximum_bytes=maximum_visible_token_bytes,
                )
                for token in candidate.tokens
            )
            or type(candidate.text) is not str
            or candidate.text != "".join(candidate.tokens)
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
                f"loaded tokenizer because {type(error).__name__} was raised"
            ) from None
        if (
            candidate.tokens != expected_tokens
            or candidate.text != "".join(expected_tokens)
        ):
            raise ServingExecutionError(
                "generated token ids contradict the returned visible-token evidence"
            )
        projected: dict[str, JsonValue] = {"text": candidate.text}
        if "token_ids" in candidate_fields:
            projected["token_ids"] = candidate.token_ids
        if "tokens" in candidate_fields:
            projected["tokens"] = candidate.tokens
        candidates.append(projected)
    return _generation_response_document(request_json, candidates=candidates)


def _generation_response_document(
    request_json: dict[str, JsonValue],
    *,
    candidates: list[JsonValue],
) -> dict[str, JsonValue]:
    """Build the one success envelope used by execution and capacity proof."""

    return {
        "branch": "nmr",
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
    inference: MoleculeInference,
) -> tuple[int, int]:
    """Derive response-size facts from the exact loaded tokenizer contract."""

    tokenizer = inference.resources.tokenizer
    token_contract = inference.resources.token_contract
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
            except ValueError:
                raise RuntimeError(
                    "loaded tokenizer returned non-canonical token text"
                ) from None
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
        "text": widest_token * maximum_tokens,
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
        # Request/model details never cross this final crash boundary. The
        # exception class still distinguishes protocol, socket, and code faults.
        _LOGGER.error(
            "event=worker_failed error_type=%s",
            type(error).__name__,
        )
        return 1


def _configure_logging() -> None:
    """Expose runner-owned INFO without promoting dependency chatter."""

    logging.basicConfig(level=logging.WARNING, format=_LOG_FORMAT, force=True)
    logging.getLogger("transformers").setLevel(logging.ERROR)
    logging.getLogger("magnet_runner").setLevel(logging.INFO)


if __name__ == "__main__":
    raise SystemExit(main())
