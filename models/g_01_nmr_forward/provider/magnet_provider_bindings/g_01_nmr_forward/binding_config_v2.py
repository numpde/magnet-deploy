"""Own G01 runner deadlines and explicit interpreter configuration authority.

The endpoint directory may be shared with another mounted implementation.
Selection does not mount it or substitute a directory when it is unavailable.
The shared endpoint loader admits documents; the OpenAI call policy owns its
request/turn deadlines. Runner startup retains E02's 45-second ceiling.
"""

from dataclasses import dataclass
import math
from pathlib import Path
import re
import tomllib

from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy


SCHEMA_ID = "magnet.provider.binding.g01.config.v2"
MAXIMUM_DOCUMENT_BYTES = 8 * 1024
_ENDPOINT_DIRECTORY = re.compile(
    r"/run/secrets/magnet-provider/implementations/[a-z][a-z0-9_]{0,63}/openai-chat-completions\.d\Z"
)


@dataclass(frozen=True, slots=True, kw_only=True)
class BindingConfig:
    """Retain finite positive deadlines in seconds; startup is at most 45."""

    startup_timeout_seconds: float
    request_timeout_seconds: float
    interpreter_call_policy: OpenAIChatCallPolicy
    interpretation_timeout_seconds: float
    endpoint_config_directory: Path

    def __post_init__(self) -> None:
        for name in ("startup_timeout_seconds", "request_timeout_seconds", "interpretation_timeout_seconds"):
            value = getattr(self, name)
            try:
                valid = type(value) in (int, float) and math.isfinite(value) and value > 0
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(
                    f"Cannot configure G01 binding: {name} must be a finite, "
                    "positive number of seconds."
                )
            object.__setattr__(self, name, float(value))
        if self.startup_timeout_seconds > 45:
            raise ValueError(
                "Cannot configure G01 runner: startup_timeout_seconds must be "
                "at most 45 seconds."
            )
        if type(self.interpreter_call_policy) is not OpenAIChatCallPolicy:
            raise TypeError("Cannot configure G01 interpretation: an OpenAIChatCallPolicy is required.")
        if not isinstance(self.endpoint_config_directory, Path) or _ENDPOINT_DIRECTORY.fullmatch(str(self.endpoint_config_directory)) is None:
            raise ValueError(
                "Cannot configure G01 interpretation: endpoint_config_directory must name "
                "/run/secrets/magnet-provider/implementations/<implementation>/openai-chat-completions.d."
            )


def parse_binding_config_v2(raw: bytes, /) -> BindingConfig:
    """Decode the complete operator document, rejecting drift before acquisition."""

    if type(raw) is not bytes:
        raise TypeError("Cannot read G01 binding configuration: UTF-8 TOML bytes are required.")
    if not raw or len(raw) > MAXIMUM_DOCUMENT_BYTES:
        raise ValueError("Cannot read G01 binding configuration: the document must contain 1 through 8192 bytes.")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        # TOML decoder exceptions retain the document; they are not diagnostics.
        raise ValueError("Cannot read G01 binding configuration: valid UTF-8 TOML is required.") from None
    if set(document) != {"schema_id", "runner", "interpreter"}:
        raise ValueError(
            "Cannot read G01 binding configuration: the document must contain exactly schema_id, [runner] and [interpreter]."
        )
    if document["schema_id"] != SCHEMA_ID:
        raise ValueError(
            "Cannot read G01 binding configuration: schema_id must identify "
            "magnet.provider.binding.g01.config.v2."
        )
    runner = document["runner"]
    if type(runner) is not dict or set(runner) != {
        "startup_timeout_seconds", "request_timeout_seconds",
    }:
        raise ValueError(
            "Cannot read G01 binding configuration: [runner] must contain exactly "
            "startup_timeout_seconds and request_timeout_seconds."
        )
    interpreter = document["interpreter"]
    if type(interpreter) is not dict or set(interpreter) != {
        "request_timeout_seconds", "turn_timeout_seconds",
        "interpretation_timeout_seconds", "endpoint_config_directory",
    }:
        raise ValueError(
            "Cannot read G01 binding configuration: [interpreter] must contain exactly "
            "request_timeout_seconds, turn_timeout_seconds, interpretation_timeout_seconds "
            "and endpoint_config_directory."
        )
    directory = interpreter["endpoint_config_directory"]
    if type(directory) is not str or _ENDPOINT_DIRECTORY.fullmatch(directory) is None:
        raise ValueError(
            "Cannot read G01 binding configuration: endpoint_config_directory must be "
            "/run/secrets/magnet-provider/implementations/<implementation>/openai-chat-completions.d."
        )
    return BindingConfig(
        startup_timeout_seconds=runner["startup_timeout_seconds"],
        request_timeout_seconds=runner["request_timeout_seconds"],
        interpreter_call_policy=OpenAIChatCallPolicy(
            request_timeout_seconds=interpreter["request_timeout_seconds"],
            turn_timeout_seconds=interpreter["turn_timeout_seconds"],
        ),
        interpretation_timeout_seconds=interpreter["interpretation_timeout_seconds"],
        endpoint_config_directory=Path(directory),
    )
