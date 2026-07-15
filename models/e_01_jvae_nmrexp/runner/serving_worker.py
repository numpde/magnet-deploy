"""Persistent CPU inference worker for one private E01 owner session."""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import secrets
import socket

from omegaconf import OmegaConf

from magnet.stairway.e_01_jvae_nmrexp.inference import (
    Client1HNmrInput,
    Client1HNmrPeak,
    DecodeConfig,
    GenerationOutput,
    MoleculeInference,
)
from magnet_provider.canonical_json import JsonValue
from magnet_provider.e01.runner_session import (
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    READY_SCHEMA_ID,
    RunnerSessionClosed,
    receive_document,
    send_document,
)
from runner.component_projection import verify_installed_component


_COMPONENT_ROOT = Path("/opt/e01")
_TARGET = "cpu-x86_64"
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?")
_MAX_REQUEST_ID = 2**63 - 1
_MAX_SEED = 2**63 - 1
_MAX_ELEMENTS = 32
_MAX_PEAKS = 256
_MAX_J_VALUES = 8
_MAX_CANDIDATES = 16
_MAX_GENERATED_TOKENS = 256


class ServingRequestError(ValueError):
    pass


def serve(connection: socket.socket) -> None:
    projection, component_fingerprint = verify_installed_component(
        _COMPONENT_ROOT,
        _TARGET,
    )
    inference = _load_inference(projection)
    atom_slots = int(inference.resources.cfg.model.atom_prototypes.slot_count)

    # Readiness follows both byte verification and model placement. A
    # configured fingerprint echo could prove neither and is deliberately absent.
    send_document(
        connection,
        {
            "boot_id": secrets.token_hex(16),
            "component_fingerprint": component_fingerprint,
            "schema_id": READY_SCHEMA_ID,
        },
    )

    while True:
        document = receive_document(connection)
        request_id, seed, nmr_input, decode = _request(document, atom_slots=atom_slots)
        output = inference.generate_from_nmr(
            nmr_input=nmr_input,
            decode=decode,
            seed=seed,
        )
        send_document(connection, _response(request_id, output))


def _load_inference(projection: dict[str, JsonValue]) -> MoleculeInference:
    artifacts = projection["model_artifacts"]
    if type(artifacts) is not dict:
        raise ServingRequestError("component model_artifacts must be an object")
    if any(type(value) is not str for value in artifacts.values()):
        raise ServingRequestError("component artifact paths must be strings")
    paths = {name: _COMPONENT_ROOT / value for name, value in artifacts.items()}

    run_config = paths["run_config"]
    cfg = OmegaConf.load(run_config)
    multiplicity_parent = paths["multiplicity_vocabulary"].parent
    if paths["solvent_vocabulary"].parent != multiplicity_parent:
        raise ServingRequestError("NMR vocabularies must share one directory")
    return MoleculeInference.from_checkpoint(
        ckpt_path=paths["checkpoint"],
        config_path=run_config,
        tokenizer_inventory_path=paths["tokenizer_inventory"],
        nmr_vocab_dir=multiplicity_parent,
        device="cpu",
    )


def _request(
    document: JsonValue,
    *,
    atom_slots: int,
) -> tuple[int, int, Client1HNmrInput, DecodeConfig]:
    request = _object(
        document,
        {"decode", "model_input", "request_id", "schema_id", "seed"},
        "request",
    )
    if request["schema_id"] != GENERATE_REQUEST_SCHEMA_ID:
        raise ServingRequestError("unsupported request schema")
    request_id = _bounded_int(request["request_id"], 0, _MAX_REQUEST_ID, "request_id")
    seed = _bounded_int(request["seed"], 0, _MAX_SEED, "seed")
    return (
        request_id,
        seed,
        _model_input(request["model_input"], atom_slots=atom_slots),
        _decode(request["decode"]),
    )


def _model_input(value: JsonValue, *, atom_slots: int) -> Client1HNmrInput:
    model_input = _object(value, {"atom_counts", "nmr"}, "model_input")
    atom_counts_value = model_input["atom_counts"]
    if type(atom_counts_value) is not dict or not 1 <= len(atom_counts_value) <= _MAX_ELEMENTS:
        raise ServingRequestError("atom_counts must contain 1 to 32 elements")
    atom_counts: dict[str, int] = {}
    for element, count in atom_counts_value.items():
        if type(element) is not str:
            raise ServingRequestError("atom_counts keys must be strings")
        atom_counts[element] = _bounded_int(count, 1, atom_slots, "atom count")
    # This is an execution-capacity fence derived from the loaded model, not a
    # scientific acceptance ceiling. Provider policy may be stricter.
    if sum(atom_counts.values()) > atom_slots:
        raise ServingRequestError("atom counts exceed loaded model capacity")

    nmr = _object(model_input["nmr"], {"mhz", "peaks", "solvent"}, "nmr")
    peaks_value = nmr["peaks"]
    if type(peaks_value) is not list or not 1 <= len(peaks_value) <= _MAX_PEAKS:
        raise ServingRequestError("peaks must contain 1 to 256 rows")
    peaks: list[Client1HNmrPeak] = []
    for value in peaks_value:
        peak = _object(
            value,
            {"integral", "j_vals", "multiplicity", "shift_hi", "shift_lo"},
            "peak",
        )
        j_values = peak["j_vals"]
        if type(j_values) is not list or len(j_values) > _MAX_J_VALUES:
            raise ServingRequestError("j_vals must contain at most 8 values")
        multiplicity = peak["multiplicity"]
        if multiplicity is not None and type(multiplicity) is not str:
            raise ServingRequestError("multiplicity must be text or null")
        peaks.append(
            Client1HNmrPeak(
                shift_lo=_decimal_float(peak["shift_lo"], "shift_lo"),
                shift_hi=_decimal_float(peak["shift_hi"], "shift_hi"),
                integral=_decimal_float(peak["integral"], "integral"),
                j_vals=[_decimal_float(item, "j value") for item in j_values],
                multiplicity=multiplicity,
            )
        )
    solvent = nmr["solvent"]
    if type(solvent) is not str:
        raise ServingRequestError("solvent must be text")
    return Client1HNmrInput(
        peaks=peaks,
        atom_counts=atom_counts,
        solvent=solvent,
        mhz=_decimal_float(nmr["mhz"], "mhz"),
    )


def _decode(value: JsonValue) -> DecodeConfig:
    decode = _object(
        value,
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
    max_new_tokens = _bounded_int(
        decode["max_new_tokens"], 1, _MAX_GENERATED_TOKENS, "max_new_tokens"
    )
    num_return_sequences = _bounded_int(
        decode["num_return_sequences"], 1, _MAX_CANDIDATES, "num_return_sequences"
    )
    top_k = decode["top_k"]
    if top_k is not None:
        top_k = _bounded_int(top_k, 0, 2**31 - 1, "top_k")
    return DecodeConfig(
        max_new_tokens=max_new_tokens,
        min_new_tokens=_bounded_int(
            decode["min_new_tokens"], 1, max_new_tokens, "min_new_tokens"
        ),
        num_return_sequences=num_return_sequences,
        num_beams=_bounded_int(decode["num_beams"], 1, _MAX_CANDIDATES, "num_beams"),
        do_sample=_bool(decode["do_sample"], "do_sample"),
        top_k=top_k,
        top_p=_decimal_float(decode["top_p"], "top_p"),
        temperature=_decimal_float(decode["temperature"], "temperature"),
        use_cache=_bool(decode["use_cache"], "use_cache"),
    )


def _response(request_id: int, output: GenerationOutput) -> JsonValue:
    if output.branch != "nmr" or not 1 <= len(output.candidates) <= _MAX_CANDIDATES:
        raise ServingRequestError("model returned an invalid candidate set")
    candidates: list[JsonValue] = []
    for candidate in output.candidates:
        if not 1 <= len(candidate.token_ids) <= _MAX_GENERATED_TOKENS:
            raise ServingRequestError("model returned an invalid token count")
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
        "request_id": request_id,
        "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
    }


def _object(value: JsonValue, members: set[str], name: str) -> dict[str, JsonValue]:
    if type(value) is not dict or set(value) != members:
        raise ServingRequestError(f"{name} has the wrong members")
    return value


def _bounded_int(value: JsonValue, lower: int, upper: int, name: str) -> int:
    if type(value) is not int or not lower <= value <= upper:
        raise ServingRequestError(f"{name} is out of bounds")
    return value


def _bool(value: JsonValue, name: str) -> bool:
    if type(value) is not bool:
        raise ServingRequestError(f"{name} must be boolean")
    return value


def _decimal_float(value: JsonValue, name: str) -> float:
    if type(value) is not str or _DECIMAL.fullmatch(value) is None or value == "-0":
        raise ServingRequestError(f"{name} must be a canonical decimal string")
    try:
        return float(Decimal(value))
    except (InvalidOperation, OverflowError):
        raise ServingRequestError(f"{name} cannot be represented") from None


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
