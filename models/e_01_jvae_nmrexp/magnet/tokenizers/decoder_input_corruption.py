"""
Train-time corruption for teacher-forced decoder context tokens.

The sparse supervision target is not changed here. This only perturbs the
prefix/context ids fed into the decoder, using the tokenizer's output contract
to keep structural control tokens fixed.
"""

from __future__ import annotations

import torch
from torch import Tensor

from magnet.tokenizers.output_token_contract import OutputTokenContract
from magnet.utils.misc import Require


def corrupt_decoder_inputs(
        *,
        input_ids: Tensor,
        attention_mask: Tensor,
        token_contract: OutputTokenContract,
        p_corrupt: float,
        p_mask: float,
        p_random: float,
        generator: torch.Generator | None = None,
) -> Tensor:
    """
    Return corrupted decoder inputs with shape `[B, T]`.

    Eligible positions are attended molecule-content tokens. Existing
    structural specials stay fixed because they define the rectangular decoder
    context. The mask token may still be inserted as an explicit corruption
    marker.
    """

    if __debug__:
        Require(input_ids.ndim == 2) | ValueError
        Require(attention_mask.shape == input_ids.shape) | ValueError
        Require(input_ids.device == attention_mask.device) | ValueError
        Require(input_ids.dtype in (torch.int32, torch.int64)) | TypeError

    p_corrupt = float(p_corrupt)
    p_mask = float(p_mask)
    p_random = float(p_random)

    Require(0.0 <= p_corrupt <= 1.0) | ValueError(f"{p_corrupt = }")
    Require(0.0 <= p_mask <= 1.0) | ValueError(f"{p_mask = }")
    Require(0.0 <= p_random <= 1.0) | ValueError(f"{p_random = }")
    Require(p_mask + p_random <= 1.0) | ValueError(f"{p_mask + p_random = }")

    if p_corrupt == 0.0 or (p_mask == 0.0 and p_random == 0.0):
        return input_ids

    # Keep this tiny lookup tensor on the same device/dtype as `input_ids` so
    # `torch.isin(...)` stays device-local under CUDA.
    fixed_ids = torch.tensor(
        (*token_contract.special.forbidden_token_ids, token_contract.special.eos_token_id),
        device=input_ids.device,
        dtype=input_ids.dtype,
    )
    eligible = attention_mask.bool() & ~torch.isin(input_ids, fixed_ids)
    to_corrupt = eligible & torch.rand(
        input_ids.shape,
        device=input_ids.device,
        generator=generator,
    ).lt(p_corrupt)

    if p_mask == 1.0 and p_random == 0.0:
        return torch.where(
            to_corrupt,
            torch.full_like(input_ids, token_contract.special.mask_token_id),
            input_ids,
        )

    if p_random == 0.0:
        branch = torch.rand(
            input_ids.shape,
            device=input_ids.device,
            generator=generator,
        )
        masked = to_corrupt & branch.lt(p_mask)

        return torch.where(
            masked,
            torch.full_like(input_ids, token_contract.special.mask_token_id),
            input_ids,
        )

    all_ids = torch.arange(token_contract.vocab_size, device=input_ids.device, dtype=input_ids.dtype)
    replacement_ids = all_ids[~torch.isin(all_ids, fixed_ids)]
    Require(replacement_ids.numel() > 0) | ValueError

    # Random corruption emits visible molecule-content ids only. Structural ids
    # are decoder grammar; `p_mask` is the separate explicit mask branch.
    random_idx = torch.randint(
        low=0,
        high=replacement_ids.numel(),
        size=input_ids.shape,
        device=input_ids.device,
        generator=generator,
    )
    random_ids = replacement_ids[random_idx]

    # Pure random corruption does not need a second branch sample.
    if p_mask == 0.0 and p_random == 1.0:
        return torch.where(to_corrupt, random_ids, input_ids)

    branch = torch.rand(
        input_ids.shape,
        device=input_ids.device,
        generator=generator,
    )
    masked = to_corrupt & branch.lt(p_mask)

    out = torch.where(
        masked,
        torch.full_like(input_ids, token_contract.special.mask_token_id),
        input_ids,
    )

    randomized = to_corrupt & branch.ge(p_mask) & branch.lt(p_mask + p_random)

    return torch.where(randomized, random_ids, out)
