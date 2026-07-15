"""Persistent CPU inference worker for one private E01 owner session."""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import secrets
import socket

from omegaconf import OmegaConf

from magnet import PATHS
from magnet.stairway.e_01_jvae_nmrexp.inference import (
    Client1HNmrInput,
    Client1HNmrPeak,
    DecodeConfig,
    GenerationOutput,
    MoleculeInference,
)
from magnet.utils.files import resolve_path
from magnet_provider.canonical_json import JsonValue
from magnet_provider.e01.runner_session import (
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    READY_SCHEMA_ID,
    RunnerSessionClosed,
    receive_document,
    send_document,
)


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
_MAX_REQUEST_ID = 2**63 - 1
_MAX_SEED = 2**63 - 1
_MAX_ELEMENTS = 32
_MAX_PEAKS = 256
_MAX_J_VALUES = 8
_MAX_CANDIDATES = 16
_MAX_GENERATED_TOKENS = 256


class ServingRequestError(ValueError):
    """The canonical request cannot be executed by this loaded E01 runner."""


def serve(connection: socket.socket) -> None:
    inference = _load_inference()
    atom_slots = int(inference.resources.cfg.model.atom_prototypes.slot_count)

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
        response_json = _handle_generate_request(
            request_json,
            inference=inference,
            atom_slots=atom_slots,
        )
        send_document(connection, response_json)


def _load_inference() -> MoleculeInference:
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
        device="cpu",
    )


def _handle_generate_request(
    request_value: JsonValue,
    *,
    inference: MoleculeInference,
    atom_slots: int,
) -> JsonValue:
    """Validate and execute one request, preserving its execution facts."""

    request_json = _require_exact_object(
        request_value,
        {"decode", "model_input", "request_id", "schema_id", "seed"},
        "request",
    )
    if request_json["schema_id"] != GENERATE_REQUEST_SCHEMA_ID:
        raise ServingRequestError("unsupported request schema")
    request_id = _require_bounded_int(request_json["request_id"], 0, _MAX_REQUEST_ID, "request_id")
    seed = _require_bounded_int(request_json["seed"], 0, _MAX_SEED, "seed")
    # Facade validation messages include rejected values. Classify them here
    # without chaining so scientific input does not escape through diagnostics.
    try:
        nmr_input = _parse_model_input(request_json["model_input"], atom_slots=atom_slots)
    except ServingRequestError:
        raise
    except (KeyError, TypeError, ValueError):
        raise ServingRequestError("model_input values are invalid") from None
    try:
        decode_config = _parse_decode_settings(request_json["decode"])
    except ServingRequestError:
        raise
    except (KeyError, TypeError, ValueError):
        raise ServingRequestError("decode settings are invalid") from None
    generation = inference.generate_from_nmr(
        nmr_input=nmr_input,
        decode=decode_config,
        seed=seed,
    )
    return _generation_response(
        request_json=request_json,
        request_id=request_id,
        seed=seed,
        generation=generation,
    )


def _parse_model_input(model_input_value: JsonValue, *, atom_slots: int) -> Client1HNmrInput:
    """Construct the facade input from the exact runner JSON."""

    model_input_json = _require_exact_object(
        model_input_value, {"atom_counts", "nmr"}, "model_input"
    )
    atom_counts_json = model_input_json["atom_counts"]
    if type(atom_counts_json) is not dict or not 1 <= len(atom_counts_json) <= _MAX_ELEMENTS:
        raise ServingRequestError("atom_counts must contain 1 to 32 elements")
    atom_counts: dict[str, int] = {}
    for element, count in atom_counts_json.items():
        if type(element) is not str:
            raise ServingRequestError("atom_counts keys must be strings")
        atom_counts[element] = _require_bounded_int(count, 1, atom_slots, "atom count")
    # This is an execution-capacity fence derived from the loaded model, not a
    # scientific acceptance ceiling. Provider policy may be stricter.
    if sum(atom_counts.values()) > atom_slots:
        raise ServingRequestError("atom counts exceed loaded model capacity")

    nmr_json = _require_exact_object(
        model_input_json["nmr"], {"mhz", "peaks", "solvent"}, "nmr"
    )
    peak_values = nmr_json["peaks"]
    if type(peak_values) is not list or not 1 <= len(peak_values) <= _MAX_PEAKS:
        raise ServingRequestError("peaks must contain 1 to 256 rows")
    peaks: list[Client1HNmrPeak] = []
    for peak_value in peak_values:
        peak_json = _require_exact_object(
            peak_value,
            {"integral", "j_vals", "multiplicity", "shift_hi", "shift_lo"},
            "peak",
        )
        j_values = peak_json["j_vals"]
        if type(j_values) is not list or len(j_values) > _MAX_J_VALUES:
            raise ServingRequestError("j_vals must contain at most 8 values")
        multiplicity = peak_json["multiplicity"]
        if multiplicity is not None and type(multiplicity) is not str:
            raise ServingRequestError("multiplicity must be text or null")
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
        raise ServingRequestError("solvent must be text")
    return Client1HNmrInput(
        peaks=peaks,
        atom_counts=atom_counts,
        solvent=solvent,
        mhz=_parse_decimal_float(nmr_json["mhz"], "mhz"),
    )


def _parse_decode_settings(decode_settings_value: JsonValue) -> DecodeConfig:
    """Construct the facade configuration from the exact runner JSON."""

    decode_settings_json = _require_exact_object(
        decode_settings_value,
        {
            "do_sample",
            "max_new_tokens",
            "min_new_tokens",
            "num_beams",
            "num_return_sequences",
            "temperature",
            "top_k",
            "top_p",
            "use_cache",
        },
        "decode",
    )
    max_new_tokens = _require_bounded_int(
        decode_settings_json["max_new_tokens"], 1, _MAX_GENERATED_TOKENS, "max_new_tokens"
    )
    num_return_sequences = _require_bounded_int(
        decode_settings_json["num_return_sequences"], 1, _MAX_CANDIDATES, "num_return_sequences"
    )
    top_k = decode_settings_json["top_k"]
    if top_k is not None:
        top_k = _require_bounded_int(top_k, 0, 2**31 - 1, "top_k")
    return DecodeConfig(
        max_new_tokens=max_new_tokens,
        min_new_tokens=_require_bounded_int(
            decode_settings_json["min_new_tokens"], 1, max_new_tokens, "min_new_tokens"
        ),
        num_return_sequences=num_return_sequences,
        num_beams=_require_bounded_int(
            decode_settings_json["num_beams"], 1, _MAX_CANDIDATES, "num_beams"
        ),
        do_sample=_require_bool(decode_settings_json["do_sample"], "do_sample"),
        top_k=top_k,
        top_p=_parse_decimal_float(decode_settings_json["top_p"], "top_p"),
        temperature=_parse_decimal_float(decode_settings_json["temperature"], "temperature"),
        use_cache=_require_bool(decode_settings_json["use_cache"], "use_cache"),
    )


def _generation_response(
    *,
    request_json: dict[str, JsonValue],
    request_id: int,
    seed: int,
    generation: GenerationOutput,
) -> JsonValue:
    """Return generated values with the exact validated execution command."""

    if generation.branch != "nmr" or not 1 <= len(generation.candidates) <= _MAX_CANDIDATES:
        raise RuntimeError("model returned an invalid candidate set")
    candidates: list[JsonValue] = []
    for candidate in generation.candidates:
        if not 1 <= len(candidate.token_ids) <= _MAX_GENERATED_TOKENS:
            raise RuntimeError("model returned an invalid token count")
        candidates.append(
            {
                "text": candidate.text,
                "token_ids": candidate.token_ids,
                "tokens": candidate.tokens,
            }
        )
    return {
        "branch": "nmr",
        "candidates": candidates,
        # Preserve the exact decimal-bearing request facts. Serializing the
        # facade's floats here would silently change execution evidence.
        "decode": request_json["decode"],
        "model_input": request_json["model_input"],
        "request_id": request_id,
        "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
        "seed": seed,
    }


def _require_exact_object(
    value: JsonValue, expected_fields: set[str], field_name: str
) -> dict[str, JsonValue]:
    if type(value) is not dict or set(value) != expected_fields:
        raise ServingRequestError(f"{field_name} has the wrong fields")
    return value


def _require_bounded_int(
    value: JsonValue, lower: int, upper: int, field_name: str
) -> int:
    if type(value) is not int or not lower <= value <= upper:
        raise ServingRequestError(f"{field_name} is out of bounds")
    return value


def _require_bool(value: JsonValue, field_name: str) -> bool:
    if type(value) is not bool:
        raise ServingRequestError(f"{field_name} must be boolean")
    return value


def _parse_decimal_float(value: JsonValue, field_name: str) -> float:
    if type(value) is not str or _DECIMAL.fullmatch(value) is None or value == "-0":
        raise ServingRequestError(
            f"{field_name} must be a canonical decimal string"
        )
    try:
        return float(Decimal(value))
    except (InvalidOperation, OverflowError):
        raise ServingRequestError(f"{field_name} cannot be represented") from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session-fd", type=int, required=True)
    arguments = parser.parse_args()
    try:
        with socket.socket(fileno=arguments.session_fd) as connection:
            serve(connection)
    except RunnerSessionClosed:
        return 72
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
