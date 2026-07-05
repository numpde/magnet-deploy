from __future__ import annotations

from dataclasses import dataclass

import torch


def _center(x: torch.Tensor) -> torch.Tensor:
    return x - x.mean(dim=0, keepdim=True)


def _safe_norm(x: torch.Tensor, dim: int | None = None, eps: float = 1e-12) -> torch.Tensor:
    return torch.sqrt((x * x).sum(dim=dim) + eps)


def _effective_rank(eigs: torch.Tensor, eps: float = 1e-12) -> torch.Tensor:
    lam = torch.clamp(eigs, min=eps)
    p = lam / lam.sum()
    entropy = -(p * (p + eps).log()).sum()
    return torch.exp(entropy)


def _participation_ratio(eigs: torch.Tensor, eps: float = 1e-12) -> torch.Tensor:
    s1 = eigs.sum()
    s2 = (eigs * eigs).sum() + eps
    return (s1 * s1) / s2


@dataclass(frozen=True)
class CKAAlignmentStats:
    loss: torch.Tensor
    cka: torch.Tensor
    cka_uncentered: torch.Tensor
    procrustes_resid: torch.Tensor
    procrustes_scale: torch.Tensor
    var_mean: torch.Tensor
    var_min: torch.Tensor
    effective_rank: torch.Tensor
    participation_ratio: torch.Tensor
    norm_student_mean: torch.Tensor
    norm_target_mean: torch.Tensor
    scale_ratio: torch.Tensor
    cka_den_x_frob: torch.Tensor
    cka_den_y_frob: torch.Tensor
    num_frob_yx_sq: torch.Tensor


def cka_sample_alignment(
        student: torch.Tensor,
        target: torch.Tensor,
        *,
        center: bool,
) -> CKAAlignmentStats:
    """
    Compute centered-kernel-alignment diagnostics for sample embeddings.

    Both inputs must be rank-2 `[B, D]` tensors and share the same batch size.
    Feature widths may differ.
    """
    assert student.ndim == 2, f"Expected rank-2 student tensor, got {tuple(student.shape)}"
    assert target.ndim == 2, f"Expected rank-2 target tensor, got {tuple(target.shape)}"
    assert student.shape[0] == target.shape[0], (
        f"Student/target batch mismatch: {tuple(student.shape)} vs {tuple(target.shape)}"
    )

    batch_size = int(student.shape[0])
    if batch_size <= 0:
        raise ValueError("Expected at least one sample for alignment.")

    if center and batch_size < 2:
        raise ValueError("Centered CKA requires at least two samples.")

    X = _center(student) if center else student
    Y = _center(target) if center else target

    num = torch.norm(Y.T @ X, p="fro") ** 2
    den = torch.norm(X.T @ X, p="fro") * torch.norm(Y.T @ Y, p="fro") + 1e-12
    cka = num / den
    loss = 1.0 - cka

    student_norm = _safe_norm(student, dim=1)
    target_norm = _safe_norm(target, dim=1)
    norm_student_mean = student_norm.mean()
    norm_target_mean = target_norm.mean()
    scale_ratio = norm_student_mean / norm_target_mean

    cka_den_x_frob = torch.linalg.norm(X.T @ X, ord="fro")
    cka_den_y_frob = torch.linalg.norm(Y.T @ Y, ord="fro")

    mapped = student @ torch.linalg.lstsq(student, target).solution
    procrustes_scale = (mapped * target).sum() / (target * target).sum().clamp_min(1e-12)
    procrustes_resid = torch.linalg.norm(mapped - procrustes_scale * target) / torch.linalg.norm(
        target,
    ).clamp_min(1e-12)

    num_uncentered = torch.norm(target.T @ student, p="fro") ** 2
    den_uncentered = (
        torch.norm(student.T @ student, p="fro") * torch.norm(target.T @ target, p="fro") + 1e-12
    )
    cka_uncentered = num_uncentered / den_uncentered

    var_per_dim = student.var(dim=0, unbiased=False)
    centered_student = _center(student)
    svals = torch.linalg.svdvals(centered_student)
    eigs = svals * svals

    return CKAAlignmentStats(
        loss=loss,
        cka=cka,
        cka_uncentered=cka_uncentered,
        procrustes_resid=procrustes_resid,
        procrustes_scale=procrustes_scale,
        var_mean=var_per_dim.mean(),
        var_min=var_per_dim.min(),
        effective_rank=_effective_rank(eigs),
        participation_ratio=_participation_ratio(eigs),
        norm_student_mean=norm_student_mean,
        norm_target_mean=norm_target_mean,
        scale_ratio=scale_ratio,
        cka_den_x_frob=cka_den_x_frob,
        cka_den_y_frob=cka_den_y_frob,
        num_frob_yx_sq=num,
    )
