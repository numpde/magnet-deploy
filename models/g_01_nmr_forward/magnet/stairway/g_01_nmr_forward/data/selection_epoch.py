"""Process-shared epoch selected by the training runtime.

Provenance: copied from E02's selection_epoch.py without behavioral changes.
Adaptation: the forward loader publishes its source-selection epoch through it.
"""

from __future__ import annotations

import multiprocessing as mp

from magnet.utils.misc import Require


class SelectionEpoch:
    """Share one explicitly set epoch with persistent DataLoader workers."""

    _UNSET = -1

    def __init__(self, *, mp_context: str) -> None:
        Require(type(mp_context) is str) | TypeError
        self._value = mp.get_context(mp_context).Value("q", self._UNSET)

    def set(self, epoch: int) -> None:
        Require(type(epoch) is int) | TypeError
        Require(epoch >= 0) | ValueError
        with self._value.get_lock():
            self._value.value = epoch

    def get(self) -> int:
        with self._value.get_lock():
            epoch = int(self._value.value)
        Require(epoch != self._UNSET) | RuntimeError(
            "NMR source-entry selection requires the runtime epoch before iteration.",
        )
        return epoch
