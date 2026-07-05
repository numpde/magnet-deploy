from __future__ import annotations

import json
import pickle
import typing
from pathlib import Path

from omegaconf import DictConfig, ListConfig, OmegaConf

from magnet import PATHS
from magnet.twig2 import get_logger
from magnet.utils.files import mkdir, relpath
from magnet.utils.misc import Require, hashed

T = typing.TypeVar("T")
log = get_logger("magnet")


def _to_plain_mapping(obj: typing.Mapping[str, typing.Any] | DictConfig) -> dict[str, typing.Any]:
    if isinstance(obj, DictConfig):
        obj = OmegaConf.to_container(obj, resolve=True)

    Require(isinstance(obj, dict)) | TypeError(f"Expected dict-like kwargs, got {type(obj)!r}")
    return dict(obj)


def _to_sidecar_payload(obj: typing.Any) -> typing.Any:
    if isinstance(obj, (DictConfig, ListConfig)):
        obj = OmegaConf.to_container(obj, resolve=True)

    # Keep the sidecar simple and inspectable.
    return json.loads(json.dumps(obj, default=str, sort_keys=True))


def _write_sidecar(*, path: Path, payload: dict[str, typing.Any]) -> None:
    sidecar_cfg = OmegaConf.create(_to_sidecar_payload(payload))
    OmegaConf.save(config=sidecar_cfg, f=path, resolve=True)


def load_or_build_pickled_dataset(
        factory: typing.Callable[..., T],
        *,
        factory_kwargs: typing.Mapping[str, typing.Any] | DictConfig,
        cache_ns: str,
        cache_root: str | Path | None = None,
        cache_key_exclude: tuple[str, ...] | list[str] = (),
        build_overrides: typing.Mapping[str, typing.Any] | None = None,
        reattach_attrs: typing.Mapping[str, typing.Any] | None = None,
        pickle_name: str = "ds.pkl",
        sidecar_name: str = "ds.yaml",
) -> T:
    """
    Load or build a pickled dataset-like object under a stable on-disk cache.

    This is intentionally explicit:
    - `cache_key_exclude` controls hashing only
    - `build_overrides` controls what is passed to the factory
    - `reattach_attrs` restores runtime-only state after load/build

    Example
    -------
    dataset = load_or_build_pickled_dataset(
        NmrexpWithGrimaceIterableDataset,
        factory_kwargs=cfg.dataset,
        cache_ns="c_06_nmrexpr",
        cache_key_exclude=("progress",),
        build_overrides={"progress": None},
        reattach_attrs={"progress": progress},
    )
    """
    Require(cache_ns) | ValueError("cache_ns must be a non-empty string")

    kwargs_plain = _to_plain_mapping(factory_kwargs)
    build_overrides = dict(build_overrides or {})
    reattach_attrs = dict(reattach_attrs or {})
    excluded = {str(k) for k in cache_key_exclude}

    key_payload = {
        "factory": f"{factory.__module__}.{factory.__qualname__}",
        "kwargs": {k: v for (k, v) in kwargs_plain.items() if k not in excluded},
    }

    cache_hash = hashed(key_payload)[:16]
    cache_root = Path(cache_root) if cache_root is not None else (PATHS.DATASETS / "cache")
    cache_dir = mkdir(cache_root / cache_ns / cache_hash)
    pickle_path = cache_dir / pickle_name
    sidecar_path = cache_dir / sidecar_name

    if pickle_path.exists():
        log.debug(f"Loading cached dataset from {relpath(pickle_path)}")

        with pickle_path.open("rb") as f:
            dataset = pickle.load(f)
    else:
        build_kwargs = dict(kwargs_plain)
        build_kwargs.update(build_overrides)

        dataset = factory(**build_kwargs)

        log.debug(f"Caching dataset to {relpath(pickle_path)}")

        with pickle_path.open("wb") as f:
            pickle.dump(dataset, f, protocol=pickle.HIGHEST_PROTOCOL)

    if not sidecar_path.exists():
        _write_sidecar(
            path=sidecar_path,
            payload={
                "factory": key_payload["factory"],
                "factory_kwargs": key_payload["kwargs"],
            },
        )

    for (attr, value) in reattach_attrs.items():
        setattr(dataset, attr, value)

    return dataset
