"""Freeze the existing public JSON reports through the SDK payload boundary."""

from dataclasses import dataclass
from decimal import Decimal
import json


MAX_REPORT_BYTES = 786432


@dataclass(frozen=True)
class JsonReportCodec:
    format: str
    value_type = dict

    def encode(self, value: dict) -> bytes:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()

    def decode(self, payload: bytes) -> dict:
        return json.loads(payload)


def decimal_text(value: float | int) -> str:
    """Keep published measurement text fixed, finite and free of negative zero."""
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Cannot publish a Magnet measurement that is NaN or infinite.")
    rendered = format(number, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered == "-0" else rendered


def e01_input_document(value):
    """Preserve the E01 facade's rounding and its public decimal-text encoding."""
    def encode(item):
        if isinstance(item, float):
            return decimal_text(item)
        if isinstance(item, list):
            return [encode(child) for child in item]
        if isinstance(item, dict):
            return {key: encode(child) for key, child in item.items()}
        return item

    return encode(value.as_json_dict())


def e02_input_document(value):
    """E02 represents every measurement as decimal text, including integer inputs."""
    payload = value.as_json_dict()
    for spectrum in payload["nmr"].values():
        if spectrum["mhz"] is not None:
            spectrum["mhz"] = decimal_text(spectrum["mhz"])
        for peak in spectrum["peaks"]:
            for name in ("integral", "shift_hi", "shift_lo"):
                if peak[name] is not None:
                    peak[name] = decimal_text(peak[name])
            peak["j_vals"] = [None if item is None else decimal_text(item) for item in peak["j_vals"]]
    return payload
