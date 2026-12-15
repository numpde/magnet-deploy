"""Qualify the installed E02 checkpoint through real SDK process operations.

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
from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider.scientific_generation import DecodeOptions
from magnet_provider_bindings.e_02_ch_nmrexp import scientific


async def check():
    configuration = tomllib.loads((Path(__file__).parents[1] / "provider/e02.toml.example").read_text())
    settings = ExecutionSettings(dict(backend="process", **configuration["execution"]))
    directory = Path("/run/magnet/implementations/e02")
    session = RunnerSession.from_config(dict(
        role="e_02_ch_nmrexp", socket=str(directory / "runner.sock"),
        lease_file=str(directory / ".owner-session.lock"),
        retirement_seconds=RETIREMENT_SECONDS, **configuration["runner"],
    ))
    async with settings.open_contribution(
        contribution_type=scientific.Inference, constructor=scientific.construct,
        startup={}, process_session=session,
    ) as (host, contribution):
        calls = AnalysisCalls(host=host, contribution=contribution, operation_policy=settings.operation_policy)
        try:
            value = ClientNmrInput.from_json_dict({
                "atom_inventory": [
                    {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 2},
                    {"atomic_number": 8, "isotope": 0, "formal_charge": 0, "count": 1},
                ],
                "nmr": {"13C": {"mhz": 100.0, "solvent": "CDCl3", "peaks": [
                    {"integral": 1.0, "j_vals": [], "multiplicity": "s", "shift_hi": 50.0, "shift_lo": 50.0},
                ]}},
            })
            await calls.invoke(method=scientific.Inference.validate, scientific_input=value)
            request = scientific.GenerationRequest(value, DecodeOptions(32, 1, 1, 1, False, None, None, 1.0, True), 23)
            result = await calls.invoke(method=scientific.Inference.generate, scientific_input=request)
            assert len(result.candidates) == 1
            assert all(math.isfinite(item.log_probability) and item.token_count > 0 for item in result.candidates)
        finally:
            observation = await calls.close(deadline=monotonic() + host.reader_retirement_seconds)
            if observation.failures:
                raise ExceptionGroup("E02 scientific check did not retire cleanly", [failure.cause for failure in observation.failures])
    print("E02 installed SDK initialization, inference and retirement passed", flush=True)


if __name__ == "__main__":
    asyncio.run(check())
