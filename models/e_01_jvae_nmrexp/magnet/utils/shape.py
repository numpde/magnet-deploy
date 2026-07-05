import torch


class ShapeMismatchError(AssertionError):
    pass


class Shape:
    def __init__(self, dims):
        self.dims = dims  # don't cast to tuple — allow elements to be `slice(None)`

    def __rlshift__(self, tensor):
        """Check tensor shape, with debug-only NaN validation.

        Shape checks are metadata-only. The NaN check is guarded by
        `__debug__` so optimized runs (`python -O`) keep this helper free of
        data-dependent tensor work; CUDA debug checks use async device assert
        rather than forcing host synchronization.
        """

        if len(tensor.shape) != len(self.dims):
            raise ShapeMismatchError(f"Shape mismatch: got {tensor.shape}, expected {self.dims}")
        for idx, (actual, expected) in enumerate(zip(tensor.shape, self.dims)):
            if expected is not None and expected != actual:
                raise ShapeMismatchError(f"Shape mismatch at dim {idx}: got {actual}, expected {expected}")

        if __debug__ and (tensor.is_floating_point() or tensor.is_complex()):
            has_nan = torch.isnan(tensor).any()
            if tensor.is_cuda:
                torch._assert_async(~has_nan)
            elif has_nan:
                raise RuntimeError("Tensor contains NaN values")

        return tensor


class RSpace:
    def __getitem__(self, dims):
        # Allow : to be written as slice(None) (Python interprets : as slice(None))
        if isinstance(dims, int):
            dims = (dims,)

        dims = tuple(None if isinstance(d, slice) else d for d in dims)

        return Shape(dims)


ℝ = R = RSpace()
