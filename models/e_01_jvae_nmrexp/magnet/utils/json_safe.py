from __future__ import annotations

import dataclasses
import math
import os
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import numpy as np
import torch

UnknownPolicy = Literal["raise", "str"]
NonFiniteFloatPolicy = Literal["raise", "none"]
MappingKeyPolicy = Literal["raise", "str"]


def exc_snapshot(e: BaseException) -> dict[str, str]:
    return { "_type": e.__class__.__name__, "message": str(e) }


def json_safe(
        x: Any,
        *,
        path: str = "value",
        on_unknown: UnknownPolicy = "raise",
        non_finite_float: NonFiniteFloatPolicy = "raise",
        mapping_keys: MappingKeyPolicy = "raise",
        dataclass_omit_metadata: tuple[str, object] | None = None,
) -> Any:
    if on_unknown not in { "raise", "str" }:
        raise ValueError(f"Unsupported {on_unknown = }")

    if non_finite_float not in { "raise", "none" }:
        raise ValueError(f"Unsupported {non_finite_float = }")

    if mapping_keys not in { "raise", "str" }:
        raise ValueError(f"Unsupported {mapping_keys = }")

    return _json_safe_impl(
        x,
        path=path,
        on_unknown=on_unknown,
        non_finite_float=non_finite_float,
        mapping_keys=mapping_keys,
        dataclass_omit_metadata=dataclass_omit_metadata,
        _seen=set(),
    )


def _json_safe_impl(
        x: Any,
        *,
        path: str,
        on_unknown: UnknownPolicy,
        non_finite_float: NonFiniteFloatPolicy,
        mapping_keys: MappingKeyPolicy,
        dataclass_omit_metadata: tuple[str, object] | None,
        _seen: set[int],
) -> Any:
    if (x is None) or isinstance(x, (bool, int, str)):
        return x

    if isinstance(x, float):
        if math.isfinite(x):
            return x

        if non_finite_float == "none":
            return None

        raise TypeError(f"Non-finite float at {path}: {x!r}")

    if isinstance(x, Enum):
        return _json_safe_impl(
            x.value,
            path=path,
            on_unknown=on_unknown,
            non_finite_float=non_finite_float,
            mapping_keys=mapping_keys,
            dataclass_omit_metadata=dataclass_omit_metadata,
            _seen=_seen,
        )

    def _mark_and_check(obj: Any) -> bool:
        oid = id(obj)

        if oid in _seen:
            return True

        _seen.add(oid)
        return False

    if dataclasses.is_dataclass(x):
        if _mark_and_check(x):
            return { "_cycle": True }

        out: dict[str, Any] = { }

        for field_spec in dataclasses.fields(x):
            if (
                    (dataclass_omit_metadata is not None)
                    and (field_spec.metadata.get(dataclass_omit_metadata[0]) == dataclass_omit_metadata[1])
            ):
                continue

            out[str(field_spec.name)] = _json_safe_impl(
                getattr(x, field_spec.name),
                path=f"{path}.{field_spec.name}",
                on_unknown=on_unknown,
                non_finite_float=non_finite_float,
                mapping_keys=mapping_keys,
                dataclass_omit_metadata=dataclass_omit_metadata,
                _seen=_seen,
            )

        return out

    if isinstance(x, dict):
        if _mark_and_check(x):
            return { "_cycle": True }

        out: dict[str | int | float | bool | None, Any] = { }

        for (k, v) in x.items():
            k_json = _json_safe_key(
                k,
                path=f"{path}.<key>",
                mapping_keys=mapping_keys,
                non_finite_float=non_finite_float,
            )

            out[k_json] = _json_safe_impl(
                v,
                path=f"{path}[{k!r}]",
                on_unknown=on_unknown,
                non_finite_float=non_finite_float,
                mapping_keys=mapping_keys,
                dataclass_omit_metadata=dataclass_omit_metadata,
                _seen=_seen,
            )

        return out

    if isinstance(x, (list, tuple, set, frozenset)):
        if _mark_and_check(x):
            return { "_cycle": True }

        xs = sorted(x, key=repr) if isinstance(x, (set, frozenset)) else x

        return [
            _json_safe_impl(
                v,
                path=f"{path}[{i}]",
                on_unknown=on_unknown,
                non_finite_float=non_finite_float,
                mapping_keys=mapping_keys,
                dataclass_omit_metadata=dataclass_omit_metadata,
                _seen=_seen,
            )
            for (i, v) in enumerate(xs)
        ]

    if isinstance(x, getattr(torch, "Tensor", ())):
        try:
            return {
                "_type": "torch.Tensor",
                "shape": [int(v) for v in x.shape],
                "dtype": str(x.dtype),
                "device": str(x.device),
                "requires_grad": bool(getattr(x, "requires_grad", False)),
                "nbytes": int(x.element_size() * x.nelement()),
            }
        except Exception:
            return { "_type": "torch.Tensor", "repr": str(x) }

    if isinstance(x, getattr(np, "ndarray", ())):
        try:
            return {
                "_type": "numpy.ndarray",
                "shape": [int(v) for v in x.shape],
                "dtype": str(x.dtype),
                "nbytes": int(x.nbytes),
            }
        except Exception:
            return { "_type": "numpy.ndarray", "repr": str(x) }

    if isinstance(x, (Path, os.PathLike)):
        return str(x)

    if isinstance(x, datetime):
        if x.tzinfo is None:
            return x.replace(tzinfo=timezone.utc).isoformat()

        return x.astimezone(timezone.utc).isoformat()

    if isinstance(x, BaseException):
        return exc_snapshot(x)

    name = getattr(x, "name", None)
    if isinstance(name, str):
        return name

    if on_unknown == "str":
        return str(x)

    raise TypeError(f"Unsupported value at {path}: {type(x).__name__}: {x!r}")


def _json_safe_key(
        x: object,
        *,
        path: str,
        mapping_keys: MappingKeyPolicy,
        non_finite_float: NonFiniteFloatPolicy,
) -> str | int | float | bool | None:
    if mapping_keys == "str":
        return str(x)

    if (x is None) or isinstance(x, (str, int, bool)):
        return x

    if isinstance(x, float):
        if math.isfinite(x):
            return x

        if non_finite_float == "none":
            return "None"

        raise TypeError(f"Non-finite float at {path}: {x!r}")

    raise TypeError(f"Unsupported mapping key at {path}: {type(x).__name__}: {x!r}")
