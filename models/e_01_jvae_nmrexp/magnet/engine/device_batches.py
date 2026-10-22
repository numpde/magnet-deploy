"""
Device-transfer helpers for nested training batches.

Collators produce Python containers with tensor leaves. Trainer workers use
these helpers to put the batch on the worker device while preserving the batch
structure seen by `step_fn`.
"""

from __future__ import annotations

from collections.abc import Iterator
from copy import copy
from typing import Any

import torch

__all__ = [
    "CudaPrefetchBatchIterator",
    "DeviceBatchIterator",
    "iter_device_batches",
    "move_to_device",
    "record_cuda_stream",
]


def move_to_device(data: Any, *, device: torch.device, non_blocking: bool = False) -> Any:
    """Transfer a nested batch while preserving loader-owned containers.

    Custom tensor-like leaves must support shallow copying that isolates any
    attributes changed by .to(device, non_blocking=...). Tensor storage may
    remain shared when no device change is needed. Transfer errors propagate.
    """
    if isinstance(data, torch.Tensor):
        return data.to(device, non_blocking=non_blocking)

    if isinstance(data, dict):
        return { k: move_to_device(v, device=device, non_blocking=non_blocking) for (k, v) in data.items() }

    # namedtuple must be handled before the generic tuple path
    if isinstance(data, tuple) and hasattr(data, "_fields"):
        return type(data)(*(move_to_device(v, device=device, non_blocking=non_blocking) for v in data))

    if isinstance(data, list):
        return [move_to_device(v, device=device, non_blocking=non_blocking) for v in data]

    if isinstance(data, tuple):
        return tuple(move_to_device(v, device=device, non_blocking=non_blocking) for v in data)

    # Generic fallback: e.g. torch_geometric.data.Data / Batch
    if hasattr(data, "to"):
        # PyG's .to() mutates its stores. Its shallow copy isolates those stores
        # so a cached CPU graph cannot retain transferred CUDA tensors.
        return copy(data).to(device, non_blocking=non_blocking)

    return data


def record_cuda_stream(data: Any, stream: torch.cuda.Stream) -> None:
    """Recursively mark CUDA tensor-like batch leaves as live on `stream`."""
    if isinstance(data, torch.Tensor):
        if data.device.type == "cuda":
            data.record_stream(stream)
        return

    if isinstance(data, dict):
        for value in data.values():
            record_cuda_stream(value, stream)
        return

    if isinstance(data, list | tuple):
        for value in data:
            record_cuda_stream(value, stream)
        return

    if hasattr(data, "record_stream"):
        data.record_stream(stream)


class DeviceBatchIterator:
    """Yield batches moved synchronously to one worker device."""

    def __init__(
            self,
            batches: Iterator[Any],
            *,
            device: torch.device,
            non_blocking: bool,
    ) -> None:
        self.batches = iter(batches)
        self.device = device
        self.non_blocking = non_blocking

    def __iter__(self) -> "DeviceBatchIterator":
        return self

    def __next__(self) -> Any:
        return move_to_device(
            next(self.batches),
            device=self.device,
            non_blocking=self.non_blocking,
        )


class CudaPrefetchBatchIterator:
    """Yield CUDA batches while preloading the next H2D copy on a side stream."""

    def __init__(self, batches: Iterator[Any], *, device: torch.device) -> None:
        assert device.type == "cuda"
        self.batches = iter(batches)
        self.device = device
        self.stream = torch.cuda.Stream(device=device)
        self.cpu_batch: Any = None
        self.gpu_batch: Any = None
        self._preload()

    def _preload(self) -> None:
        try:
            self.cpu_batch = next(self.batches)
        except StopIteration:
            self.cpu_batch = None
            self.gpu_batch = None
            return

        with torch.cuda.stream(self.stream):
            self.gpu_batch = move_to_device(
                self.cpu_batch,
                device=self.device,
                non_blocking=True,
            )

    def __iter__(self) -> "CudaPrefetchBatchIterator":
        return self

    def __next__(self) -> Any:
        if self.gpu_batch is None:
            raise StopIteration

        current_stream = torch.cuda.current_stream(self.device)
        current_stream.wait_stream(self.stream)

        batch = self.gpu_batch
        record_cuda_stream(batch, current_stream)

        self.cpu_batch = None
        self.gpu_batch = None
        self._preload()

        return batch


def iter_device_batches(
        batches: Iterator[Any],
        *,
        device: torch.device,
        non_blocking: bool,
) -> Iterator[Any]:
    """Return an iterator whose batches are ready for `step_fn` on `device`."""
    if device.type == "cuda" and non_blocking:
        return CudaPrefetchBatchIterator(batches, device=device)

    return DeviceBatchIterator(
        batches,
        device=device,
        non_blocking=non_blocking,
    )
