"""Fail-closed state-dict compatibility for append-only model evolution."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from torch import Tensor, nn


def load_append_only_state_dict(
        module: nn.Module,
        state_dict: Mapping[str, object],
        *,
        appended_key_groups: Sequence[Collection[str]],
) -> frozenset[str]:
    """
    Load a state dict that may omit a trailing suffix of whole appended groups.

    Groups are ordered by model evolution. A target with groups ``(A, B)``
    accepts checkpoints missing neither group, only ``B``, or both ``A`` and
    ``B``. It rejects partial groups, holes, unrelated missing keys, every
    unexpected key, and tensor shape/dtype drift.

    Returns the exact set of newly initialized target keys.
    """

    target_state = module.state_dict()
    target_keys = frozenset(target_state)
    groups = tuple(frozenset(group) for group in appended_key_groups)

    covered: set[str] = set()
    for index, group in enumerate(groups):
        if not group:
            raise ValueError(f"appended state-dict group {index} is empty")
        overlap = covered.intersection(group)
        outside = group.difference(target_keys)
        if overlap or outside:
            raise ValueError(
                f"invalid appended state-dict group {index}: "
                f"overlap={sorted(overlap)} outside={sorted(outside)}",
            )
        covered.update(group)

    source_keys = frozenset(state_dict)
    missing = target_keys.difference(source_keys)
    unexpected = source_keys.difference(target_keys)

    allowed_missing_sets = {frozenset()}
    suffix: set[str] = set()
    for group in reversed(groups):
        suffix.update(group)
        allowed_missing_sets.add(frozenset(suffix))

    if missing not in allowed_missing_sets or unexpected:
        raise RuntimeError(
            "append-only state-dict mismatch: "
            f"missing={sorted(missing)} unexpected={sorted(unexpected)}",
        )

    for key in target_keys.intersection(source_keys):
        target_value = target_state[key]
        source_value = state_dict[key]
        if isinstance(target_value, Tensor):
            if not isinstance(source_value, Tensor):
                raise RuntimeError(
                    f"append-only state-dict value mismatch for {key!r}: "
                    f"expected Tensor, got {type(source_value).__name__}",
                )
            if source_value.shape != target_value.shape or source_value.dtype != target_value.dtype:
                raise RuntimeError(
                    f"append-only state-dict tensor mismatch for {key!r}: "
                    f"checkpoint shape/dtype={tuple(source_value.shape)}/{source_value.dtype}, "
                    f"model shape/dtype={tuple(target_value.shape)}/{target_value.dtype}",
                )

    incompatible = module.load_state_dict(state_dict, strict=False)
    loaded_missing = frozenset(incompatible.missing_keys)
    loaded_unexpected = frozenset(incompatible.unexpected_keys)
    if loaded_missing != missing or loaded_unexpected:
        raise RuntimeError(
            "append-only state-dict loader disagreement: "
            f"expected_missing={sorted(missing)} loaded_missing={sorted(loaded_missing)} "
            f"loaded_unexpected={sorted(loaded_unexpected)}",
        )

    return missing
