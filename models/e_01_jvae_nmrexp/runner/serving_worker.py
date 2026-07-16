"""Persistent inference worker for one private E01 owner session."""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import secrets
import socket
from typing import cast

from omegaconf import OmegaConf
import torch

from magnet import PATHS
from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    Client1HNmrPeak,
)
from magnet.stairway.e_01_jvae_nmrexp.inference import (
    DecodeConfig,
    GeneratedCandidate,
    GenerationOutput,
    MoleculeInference,
)
from magnet.tokenizers.output_token_contract import OutputTokenContract
from magnet.utils.files import resolve_path
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.e01.runner_session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REJECTED_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    MAX_FRAME_BYTES,
    READY_SCHEMA_ID,
    RunnerSessionClosed,
    receive_document,
    send_document,
    validate_generate_request,
    validate_generate_response,
)


EXECUTION_FAILURE_STATUS = 70
EXECUTION_DEVICES = ("cpu", "cuda:0")

_COMPONENT_ROOT = Path("/opt/e01")
_RUN_ROOT = _COMPONENT_ROOT / (
    "magnet/stairway/e_01_jvae_nmrexp/runs/proart/"
    "e01_probeG2_10a_surv_sig10_nmr5_from04a-20260705-164240"
)
_CHECKPOINT_PATH = _RUN_ROOT / (
    "checkpoints/last-epoch=0001-val_loss_avg=0.337886.pt"
)
_RUN_CONFIG_PATH = _RUN_ROOT / "config.yaml"
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?")
_MAX_ELEMENTS = 32
_MAX_PEAKS = 256
_MAX_J_VALUES = 8


class _ModelInputError(ValueError):
    """The canonical model input is invalid for this E01 runner."""


class ServingExecutionError(RuntimeError):
    """The model call failed or returned an unusable generation."""


class GenerationRejected(ValueError):
    """The loaded component cannot safely execute this generation request."""


def serve(connection: socket.socket, *, device: str) -> int:
    inference = _load_inference(device=device)
    _require_loaded_device(inference, expected=torch.device(device))
    return _serve_loaded(connection, inference=inference)


def _serve_loaded(
    connection: socket.socket,
    *,
    inference: MoleculeInference,
) -> int:
    """Serve one owner after the model-load readiness prerequisite succeeds."""

    atom_slots = int(inference.resources.cfg.model.atom_prototypes.slot_count)
    maximum_token_id, maximum_visible_token_bytes = _loaded_response_token_bounds(
        inference
    )

    # The entrypoint verifies the copied Magnet source and six model artifacts;
    # reaching readiness additionally proves that the model loaded.
    send_document(
        connection,
        {
            "boot_id": secrets.token_hex(16),
            "schema_id": READY_SCHEMA_ID,
        },
    )

    while True:
        request_json = receive_document(connection)
        request_json, request_id, seed, decode_config = _parse_generate_command(
            request_json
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
                raise GenerationRejected
        except GenerationRejected:
            send_document(
                connection,
                {
                    "request_id": request_id,
                    "schema_id": GENERATE_REJECTED_SCHEMA_ID,
                },
            )
            continue
        try:
            response_json = _execute_generation(
                request_json=request_json,
                seed=seed,
                nmr_input=nmr_input,
                decode_config=decode_config,
                inference=inference,
                maximum_visible_token_bytes=maximum_visible_token_bytes,
            )
        except ServingExecutionError:
            # This is the entire public execution-failure projection. The
            # process exits after sending it: an arbitrary model/runtime fault
            # cannot certify that this loaded boot remains safe to reuse.
            send_document(
                connection,
                {
                    "request_id": request_id,
                    "schema_id": GENERATE_FAILED_SCHEMA_ID,
                },
            )
            return EXECUTION_FAILURE_STATUS
        # Validate the same E01 terminal contract as the peer before any
        # programmer-created malformed response can cross the process boundary.
        # This sits outside the classified model-failure catch deliberately.
        validate_generate_response(response_json, request=request_json)
        send_document(connection, response_json)


def _load_inference(*, device: str) -> MoleculeInference:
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
        top_p=float(Decimal(cast(str, decode_json["top_p"]))),
        temperature=float(Decimal(cast(str, decode_json["temperature"]))),
        use_cache=cast(bool, decode_json["use_cache"]),
    )
    return request_json, request_id, seed, decode_config


def _accepted_model_input(
    model_input_value: JsonValue,
    *,
    atom_slots: int,
    inference: MoleculeInference,
) -> Client1HNmrInput:
    """Classify only expected facade and loaded-vocabulary rejections."""

    try:
        nmr_input = _parse_model_input(model_input_value, atom_slots=atom_slots)
    except (TypeError, ValueError):
        raise GenerationRejected from None
    try:
        _require_loaded_labels(nmr_input, inference=inference)
    except KeyError:
        raise GenerationRejected from None
    return nmr_input


def _require_loaded_labels(
    nmr_input: Client1HNmrInput,
    *,
    inference: MoleculeInference,
) -> None:
    """Reject labels absent from the loaded model vocabulary before execution."""

    codec = inference.resources.client_nmr_codec
    codec.solvent_vocabulary.id_for(nmr_input.solvent)
    for peak in nmr_input.peaks:
        codec.multiplicity_vocabulary.id_for(peak.multiplicity)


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
    except Exception:
        # Model/library exceptions may contain private scientific values. The
        # correlated wire response carries only the closed failure schema.
        raise ServingExecutionError from None
    return _generation_response(
        request_json=request_json,
        decode_config=decode_config,
        generation=generation,
        tokenizer=inference.resources.tokenizer,
        token_contract=inference.resources.token_contract,
        maximum_visible_token_bytes=maximum_visible_token_bytes,
    )


def _parse_model_input(model_input_value: JsonValue, *, atom_slots: int) -> Client1HNmrInput:
    """Construct the facade input from the exact runner JSON."""

    model_input_json = _require_exact_object(
        model_input_value, {"atom_counts", "nmr"}, "model_input"
    )
    atom_counts_json = model_input_json["atom_counts"]
    if type(atom_counts_json) is not dict or not 1 <= len(atom_counts_json) <= _MAX_ELEMENTS:
        raise _ModelInputError("atom_counts must contain 1 to 32 elements")
    atom_counts: dict[str, int] = {}
    for element, count in atom_counts_json.items():
        if type(element) is not str:
            raise _ModelInputError("atom_counts keys must be strings")
        atom_counts[element] = _require_bounded_int(count, 1, atom_slots, "atom count")
    # This is an execution-capacity fence derived from the loaded model, not a
    # scientific acceptance ceiling. Provider policy may be stricter.
    if sum(atom_counts.values()) > atom_slots:
        raise _ModelInputError("atom counts exceed loaded model capacity")

    nmr_json = _require_exact_object(
        model_input_json["nmr"], {"mhz", "peaks", "solvent"}, "nmr"
    )
    peak_values = nmr_json["peaks"]
    if type(peak_values) is not list or not 1 <= len(peak_values) <= _MAX_PEAKS:
        raise _ModelInputError("peaks must contain 1 to 256 rows")
    peaks: list[Client1HNmrPeak] = []
    for peak_value in peak_values:
        peak_json = _require_exact_object(
            peak_value,
            {"integral", "j_vals", "multiplicity", "shift_hi", "shift_lo"},
            "peak",
        )
        j_values = peak_json["j_vals"]
        if type(j_values) is not list or len(j_values) > _MAX_J_VALUES:
            raise _ModelInputError("j_vals must contain at most 8 values")
        multiplicity = peak_json["multiplicity"]
        if multiplicity is not None and type(multiplicity) is not str:
            raise _ModelInputError("multiplicity must be text or null")
        peaks.append(
            Client1HNmrPeak(
                shift_lo=_parse_decimal_float(peak_json["shift_lo"], "shift_lo"),
                shift_hi=_parse_decimal_float(peak_json["shift_hi"], "shift_hi"),
                integral=_parse_decimal_float(peak_json["integral"], "integral"),
                j_vals=[_parse_decimal_float(item, "j value") for item in j_values],
                multiplicity=multiplicity,
            )
        )
    solvent = nmr_json["solvent"]
    if type(solvent) is not str:
        raise _ModelInputError("solvent must be text")
    return Client1HNmrInput(
        peaks=peaks,
        atom_counts=atom_counts,
        solvent=solvent,
        mhz=_parse_decimal_float(nmr_json["mhz"], "mhz"),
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
        raise ServingExecutionError("model returned an invalid generation")
    if (
        type(generation.branch) is not str
        or type(generation.decode) is not DecodeConfig
        or type(generation.candidates) is not list
    ):
        raise ServingExecutionError("model returned an invalid generation")
    if (
        generation.branch != "nmr"
        or generation.decode != decode_config
        or len(generation.candidates) != decode_config.num_return_sequences
    ):
        raise ServingExecutionError("model returned an invalid candidate set")
    candidates: list[JsonValue] = []
    for candidate in generation.candidates:
        if type(candidate) is not GeneratedCandidate:
            raise ServingExecutionError("model returned an invalid candidate")
        if (
            type(candidate.token_ids) is not list
            or not 1 <= len(candidate.token_ids) <= decode_config.max_new_tokens
            or any(
                type(token_id) is not int
                or not 0 <= token_id < token_contract.vocab_size
                for token_id in candidate.token_ids
            )
        ):
            raise ServingExecutionError("model returned an invalid token count")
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
            raise ServingExecutionError("model returned invalid visible tokens")
        try:
            token_ids = torch.tensor(
                candidate.token_ids,
                dtype=torch.long,
                device="cpu",
            )
            expected_tokens = token_contract.visible_token_texts(tokenizer, token_ids)
        except Exception:
            raise ServingExecutionError from None
        if (
            candidate.tokens != expected_tokens
            or candidate.text != "".join(expected_tokens)
        ):
            raise ServingExecutionError("model returned contradictory token evidence")
        candidates.append(
            {
                "text": candidate.text,
                "token_ids": candidate.token_ids,
                "tokens": candidate.tokens,
            }
        )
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
    visible_content_bytes = (
        2 * maximum_visible_token_bytes * maximum_tokens * candidate_count
    )
    if visible_content_bytes > MAX_FRAME_BYTES:
        # `text` and `tokens` each carry the visible token content. This cheap
        # lower bound avoids allocating a synthetic witness already known not
        # to fit when reviewing a future, wider tokenizer inventory.
        return MAX_FRAME_BYTES + 1
    # ASCII occupies one canonical byte per character. It represents any
    # loaded token having the same encoded width, including escaped tokens.
    widest_token = "x" * maximum_visible_token_bytes
    maximum_candidate: dict[str, JsonValue] = {
        "text": widest_token * maximum_tokens,
        "token_ids": [maximum_token_id] * maximum_tokens,
        "tokens": [widest_token] * maximum_tokens,
    }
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


def _require_exact_object(
    value: JsonValue, expected_fields: set[str], field_name: str
) -> dict[str, JsonValue]:
    if type(value) is not dict or set(value) != expected_fields:
        raise _ModelInputError(f"{field_name} has the wrong fields")
    return value


def _require_bounded_int(
    value: JsonValue, lower: int, upper: int, field_name: str
) -> int:
    if type(value) is not int or not lower <= value <= upper:
        raise _ModelInputError(f"{field_name} is out of bounds")
    return value


def _parse_decimal_float(value: JsonValue, field_name: str) -> float:
    if type(value) is not str or _DECIMAL.fullmatch(value) is None or value == "-0":
        raise _ModelInputError(
            f"{field_name} must be a canonical decimal string"
        )
    try:
        return float(Decimal(value))
    except (InvalidOperation, OverflowError):
        raise _ModelInputError(f"{field_name} cannot be represented") from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session-fd", type=int, required=True)
    parser.add_argument("--device", choices=EXECUTION_DEVICES, required=True)
    arguments = parser.parse_args()
    try:
        with socket.socket(fileno=arguments.session_fd) as connection:
            return serve(connection, device=arguments.device)
    except RunnerSessionClosed:
        return 72


if __name__ == "__main__":
    raise SystemExit(main())
