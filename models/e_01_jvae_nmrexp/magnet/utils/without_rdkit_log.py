"""
RDKit log silencing utilities.

Adapted from:
https://github.com/datamol-io/datamol/blob/main/datamol/log.py

This module provides a small, robust wrapper around RDKit's global
logging controls (rdBase.EnableLog / rdBase.DisableLog). It supports:

- A context manager, `without_rdkit_log`, to temporarily mute selected
  RDKit log channels (error/warning/info/debug) and restore the prior
  state on exit.
- Convenience helpers to disable/enable all RDKit log channels.
- A decorator, `no_rdkit_log`, to apply the same behavior around a
  function call.

Notes:
- RDKit logging configuration is process-global. In multiprocessing
  setups, each process must apply its own logging policy.
- If enable=False, the context manager is a strict no-op: it will not
  alter the current RDKit log state.
"""

from __future__ import annotations

from functools import wraps
from typing import Any, Callable, Dict, Optional

from rdkit import rdBase


def _rdkit_log_status() -> Dict[str, bool]:
    status: Dict[str, bool] = {}
    for line in rdBase.LogStatus().splitlines():
        line = line.strip()
        if (not line) or (":" not in line):
            continue
        (k, v) = line.split(":", 1)
        status[k.strip()] = (v.strip() == "enabled")
    return status


def _apply_rdkit_log_status(status: Dict[str, bool]) -> None:
    for (k, enabled) in status.items():
        if enabled:
            rdBase.EnableLog(k)
        else:
            rdBase.DisableLog(k)


class without_rdkit_log:
    """
    Context manager to (temporarily) mute selected RDKit log channels.

    If enable=False, this is a no-op and does not change global log state.
    """

    def __init__(
        self,
        mute_errors: bool = True,
        mute_warning: bool = True,
        mute_info: bool = True,
        mute_debug: bool = True,
        enable: bool = True,
    ) -> None:
        self.mute_errors = bool(mute_errors)
        self.mute_warning = bool(mute_warning)
        self.mute_info = bool(mute_info)
        self.mute_debug = bool(mute_debug)
        self.enable = bool(enable)

        self._previous_status: Optional[Dict[str, bool]] = None

    def __enter__(self) -> "without_rdkit_log":
        if not self.enable:
            return self

        prev = _rdkit_log_status()
        self._previous_status = prev

        desired = dict(prev)
        desired["rdApp.error"] = (not self.mute_errors)
        desired["rdApp.warning"] = (not self.mute_warning)
        desired["rdApp.info"] = (not self.mute_info)
        desired["rdApp.debug"] = (not self.mute_debug)

        _apply_rdkit_log_status(desired)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self.enable and (self._previous_status is not None):
            _apply_rdkit_log_status(self._previous_status)
        return False  # do not suppress exceptions


def disable_rdkit_log() -> None:
    """Disable all RDKit logs (whatever keys RDKit currently reports)."""
    for k in _rdkit_log_status().keys():
        rdBase.DisableLog(k)


def enable_rdkit_log() -> None:
    """Enable all RDKit logs (whatever keys RDKit currently reports)."""
    for k in _rdkit_log_status().keys():
        rdBase.EnableLog(k)


def no_rdkit_log(
    func: Optional[Callable[..., Any]] = None,
    *,
    mute_errors: bool = True,
    mute_warning: bool = True,
    mute_info: bool = True,
    mute_debug: bool = True,
    enable: bool = True,
):
    """
    Decorator to mute RDKit logs during a function call.
    Usage:
        @no_rdkit_log()
        def f(...): ...
    """

    if func is None:
        return lambda f: no_rdkit_log(
            f,
            mute_errors=mute_errors,
            mute_warning=mute_warning,
            mute_info=mute_info,
            mute_debug=mute_debug,
            enable=enable,
        )

    @wraps(func)
    def wrapper(*args, **kwargs):
        with without_rdkit_log(
            mute_errors=mute_errors,
            mute_warning=mute_warning,
            mute_info=mute_info,
            mute_debug=mute_debug,
            enable=enable,
        ):
            return func(*args, **kwargs)

    return wrapper
