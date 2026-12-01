"""Qualify the installed E01 checkpoint through real SDK process operations.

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
from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrPeak
from magnet_provider.scientific_generation import DecodeOptions
from magnet_provider_bindings.e_01_jvae_nmrexp import scientific


async def check():
    configuration = tomllib.loads((Path(__file__).parents[1] / "provider/e01.toml.example").read_text())
    settings = ExecutionSettings(dict(backend="process", **configuration["execution"]))
    directory = Path("/run/magnet/implementations/e01")
    session = RunnerSession.from_config(dict(
        role="e_01_jvae_nmrexp", socket=str(directory / "runner.sock"),
        lease_file=str(directory / ".owner-session.lock"),
        retirement_seconds=RETIREMENT_SECONDS, **configuration["runner"],
    ))
    async with settings.open_contribution(
        contribution_type=scientific.Inference, constructor=scientific.construct,
        startup={}, process_session=session,
    ) as (host, contribution):
        calls = AnalysisCalls(host=host, contribution=contribution, operation_policy=settings.operation_policy)
        try:
            value = scientific.NmrInput(
                peaks=(Client1HNmrPeak(1.2, 1.2, 3.0, (), "s"),),
                atom_counts={"C": 2, "H": 6, "O": 1}, solvent="CDCl3", mhz=400.0, smiles=None,
            )
            await calls.invoke(method=scientific.Inference.validate, scientific_input=value)
            request = scientific.GenerationRequest(value, DecodeOptions(32, 1, 1, 1, False, None, None, 1.0, True), 17)
            result = await calls.invoke(method=scientific.Inference.generate, scientific_input=request)
            assert len(result.candidates) == 1
            assert all(math.isfinite(item.log_probability) and item.token_count > 0 for item in result.candidates)
        finally:
            observation = await calls.close(deadline=monotonic() + host.reader_retirement_seconds)
            if observation.failures:
                raise ExceptionGroup("E01 scientific check did not retire cleanly", [failure.cause for failure in observation.failures])
    print("E01 installed SDK initialization, inference and retirement passed", flush=True)


if __name__ == "__main__":
    asyncio.run(check())
