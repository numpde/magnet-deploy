import inspect

import torch
from torch.autograd import profiler as torch_profiler
from torch.cuda.amp import GradScaler


def debug_aten_item(_orig_item=torch.Tensor.item, max_depth=5):
    def profiled_item(self, *a, **kw):
        stack = inspect.stack()[1:max_depth + 1]  # skip this frame itself
        parts = []

        for frame in stack:
            fname = frame.function
            lineno = frame.lineno
            file = frame.filename
            # Only keep the filename, not full path (or change if you want full)
            short_file = file.split("/")[-1]
            parts.append(f"{short_file}:{lineno}:{fname}")

        label = " > ".join(parts)

        with torch_profiler.record_function(f"debug::aten::item::{label}"):
            return _orig_item(self, *a, **kw)

    torch.Tensor.item = profiled_item


# note: untested
def debug_aten_to(_orig_to=torch.Tensor.to, max_depth=5):
    def profiled_to(self, *a, **kw):
        stack = inspect.stack()[1:max_depth + 1]
        label = " > ".join([
            f"{frame.filename.split('/')[-1]}:{frame.lineno}:{frame.function}"
            for frame in stack
        ])

        with torch_profiler.record_function(f"debug::aten::to({self.dtype}, {self.device})::{label}"):
            return _orig_to(self, *a, **kw)

    torch.Tensor.to = profiled_to


def debug_hook_scaler(_orig_step=GradScaler.step):
    def wrapped_step(self, optimizer, *a, **kw):
        with torch.autograd.profiler.record_function("debug::grad_scaler_step"):
            return _orig_step(self, optimizer, *a, **kw)

    GradScaler.step = wrapped_step
