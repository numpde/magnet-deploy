"""Qualify the installed G01 checkpoint through real SDK process operations.

The isolated runner owns science; this caller owns no credentials or API work.
This proves initialization, typed dispatch and retirement, not model accuracy.
"""

import asyncio
import math
from pathlib import Path
from time import monotonic
import tomllib

from provider_core.analysis_calls import AnalysisCalls
from provider_core.execution_setup import ExecutionSettings
from provider_core.runner_session import RunnerSession
from magnet_provider.runner_lifecycle import RETIREMENT_SECONDS
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider_bindings.g_01_nmr_forward import scientific


async def check():
    configuration = tomllib.loads((Path(__file__).parents[1] / "provider/g01.toml.example").read_text())
    settings = ExecutionSettings(dict(backend="process", **configuration["execution"]))
    directory = Path("/run/magnet/implementations/g01")
    session = RunnerSession.from_config(dict(
        role="g_01_nmr_forward", socket=str(directory / "runner.sock"),
        lease_file=str(directory / ".owner-session.lock"),
        retirement_seconds=RETIREMENT_SECONDS, **configuration["runner"],
    ))
    async with settings.open_contribution(
        contribution_type=scientific.Inference, constructor=scientific.construct,
        startup={}, process_session=session,
    ) as (host, contribution):
        calls = AnalysisCalls(host=host, contribution=contribution, operation_policy=settings.operation_policy)
        try:
            value = ForwardInput(smiles="CCO", h_solvent="CDCl3", c_solvent="CDCl3")
            first = await calls.invoke(method=scientific.Inference.predict, scientific_input=value)
            repeated = await calls.invoke(method=scientific.Inference.predict, scientific_input=value)
            assert first.h_atom_indices and first.c_atom_indices
            assert first.projected_atom_mapped_cxsmiles == repeated.projected_atom_mapped_cxsmiles
            assert first.h_atom_indices == repeated.h_atom_indices
            assert first.c_atom_indices == repeated.c_atom_indices
            assert all(math.isfinite(x) for x in (*first.h_shifts_ppm, *first.c_shifts_ppm))
        finally:
            observation = await calls.close(deadline=monotonic() + host.reader_retirement_seconds)
            if observation.failures:
                raise ExceptionGroup("G01 scientific check did not retire cleanly", [failure.cause for failure in observation.failures])
    print("G01 installed SDK initialization, inference and retirement passed", flush=True)


if __name__ == "__main__":
    asyncio.run(check())
