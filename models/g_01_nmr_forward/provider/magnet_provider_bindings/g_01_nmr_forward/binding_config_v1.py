"""Own G01's operator-supplied runner deadlines, without interpreter policy.

Copy exact TOML admission from E02's sibling binding_config_v1.py and the
45-second ceiling from binding_policy.RunnerPolicy in
models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/.
Keep only deadlines consumed by the runner owner, not interpreter policy.
processor._open_runner_boot constructs Runner after receiving READY;
Runner delegates request-timeout validation to magnet_provider.runner_session's
RunnerSession.__init__. Validate here too so invalid operator configuration
fails before attachment rather than discarding an already-acquired socket.
"""

from dataclasses import dataclass
import math
import tomllib


SCHEMA_ID = "magnet.provider.binding.g01.config.v1"
MAXIMUM_DOCUMENT_BYTES = 8 * 1024


@dataclass(frozen=True, slots=True, kw_only=True)
class BindingConfig:
    """Retain finite positive deadlines in seconds; startup is at most 45."""

    startup_timeout_seconds: float
    request_timeout_seconds: float

    def __post_init__(self) -> None:
        for name in ("startup_timeout_seconds", "request_timeout_seconds"):
            value = getattr(self, name)
            try:
                valid = type(value) in (int, float) and math.isfinite(value) and value > 0
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(
                    f"Cannot configure G01 runner: {name} must be a finite, "
                    "positive number of seconds."
                )
            object.__setattr__(self, name, float(value))
        if self.startup_timeout_seconds > 45:
            raise ValueError(
                "Cannot configure G01 runner: startup_timeout_seconds must be "
                "at most 45 seconds."
            )


def parse_binding_config_v1(raw: bytes, /) -> BindingConfig:
    """Decode the complete operator document, rejecting drift before acquisition."""

    if type(raw) is not bytes:
        raise TypeError("Cannot read G01 binding configuration: UTF-8 TOML bytes are required.")
    if not raw or len(raw) > MAXIMUM_DOCUMENT_BYTES:
        raise ValueError("Cannot read G01 binding configuration: require 1 through 8192 bytes.")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        # TOML decoder exceptions retain the document; they are not diagnostics.
        raise ValueError("Cannot read G01 binding configuration: valid UTF-8 TOML is required.") from None
    if set(document) != {"schema_id", "runner"}:
        raise ValueError(
            "Cannot read G01 binding configuration: require only schema_id and [runner]."
        )
    if document["schema_id"] != SCHEMA_ID:
        raise ValueError(
            "Cannot read G01 binding configuration: schema_id must identify "
            "magnet.provider.binding.g01.config.v1."
        )
    runner = document["runner"]
    if type(runner) is not dict or set(runner) != {
        "startup_timeout_seconds", "request_timeout_seconds",
    }:
        raise ValueError(
            "Cannot read G01 binding configuration: [runner] must contain exactly "
            "startup_timeout_seconds and request_timeout_seconds."
        )
    return BindingConfig(
        startup_timeout_seconds=runner["startup_timeout_seconds"],
        request_timeout_seconds=runner["request_timeout_seconds"],
    )
