"""Opt-in real cgroup OOM: retire one SDK child, replay one synthetic generation."""

import argparse
from importlib import import_module
import json
import os
from pathlib import Path
import socket
import sys



ROOT = Path("/run/oom-proof")
SOCKET = str(ROOT / "runner.sock")
SCRATCH = ROOT / "scratch"
_CONTRACTS = {"e01": "runner_e_01_jvae_nmrexp", "e02": "runner_e_02_ch_nmrexp"}


def oom_kills():
    counters = dict(line.split() for line in Path("/sys/fs/cgroup/memory.events").read_text().splitlines())
    return int(counters["oom_kill"])


def supervise(name):
    from magnet_provider import owner_session_supervisor

    assert Path("/sys/fs/cgroup/memory.max").read_text().strip() == str(64 * 1024 * 1024), "OOM proof requires a 64 MiB cgroup memory limit"
    assert Path("/sys/fs/cgroup/memory.swap.max").read_text().strip() == "0", "OOM proof requires zero additional swap"
    (ROOT / "oom-before.json").write_text(json.dumps(oom_kills()))
    identity = import_module(f"magnet_runner_contracts.{_CONTRACTS[name]}.identity")
    # The installed wrapper owns SDK arguments; this proof supplies its fixed child.
    sys.argv = [__file__, "--", sys.executable, "-B", "-P", __file__, "worker", name]
    return owner_session_supervisor.main(
        role=identity.RUNNER_REF, socket_path=SOCKET,
        scratch_path=str(SCRATCH), status_path=str(ROOT / "status"),
    )


def worker(name, session_fd, lease_fd, operation):
    from provider_core.runner import LOCK_NAME

    wire = import_module(f"magnet_runner_contracts.{_CONTRACTS[name]}.session")
    # Keep the SDK lease inherited and open for this child's entire lifetime.
    inherited, stable = os.fstat(lease_fd), (ROOT / LOCK_NAME).stat()
    assert (inherited.st_dev, inherited.st_ino) == (stable.st_dev, stable.st_ino), "OOM worker did not inherit the stable SDK lease"
    assert Path.cwd().name == operation, "OOM worker is outside its SDK operation scratch"
    (Path.cwd() / "owned-scratch").write_text("synthetic")
    with socket.socket(fileno=session_fd) as connection:
        wire.send_document(connection, {"schema_id": wire.READY_SCHEMA_ID, "device": "cpu"})
        request = wire.validate_generate_request(wire.receive_document(connection))
        execution = len(list(ROOT.glob("request-*.json"))) + 1
        assert execution <= 2, "OOM proof admitted more than one generation replay"
        if execution == 2:
            retired = json.loads((ROOT / "retired-first.json").read_text())
            assert retired["operation"] != operation and retired["scratch_released"], "Replacement generation preceded old child retirement"
            assert not (SCRATCH / retired["operation"]).exists(), "Old child scratch remains during replacement generation"
            delta = oom_kills() - json.loads((ROOT / "oom-before.json").read_text())
            assert delta == 1, "OOM proof did not observe exactly one kernel cgroup OOM kill"
            (ROOT / "oom.json").write_text(json.dumps({"oom_kills": delta}))
        with (ROOT / f"request-{execution}.json").open("x") as recorded:
            json.dump({"operation": operation, "request": request}, recorded)
        if execution == 1:
            blocks = []
            for _ in range(32):
                block = bytearray(4 * 1024 * 1024)
                for offset in range(0, len(block), 4096):
                    block[offset] = 1
                blocks.append(block)
            raise AssertionError("OOM proof reached 128 MiB without a kernel kill")
        wire.send_document(connection, {
            "schema_id": wire.GENERATE_RESPONSE_SCHEMA_ID,
            "request_id": request["request_id"],
            "result_json": response_bytes().decode(),
        })
        assert connection.recv(1) == b"", "OOM proof received unexpected work after success"


def response_bytes():
    return b'{"candidates":[{"smiles":"C","log_probability":-1.25}]}'


async def client(name):
    from unittest.mock import patch

    from magnet_provider.provider_event_logging import ProviderEventLogging
    from magnet_provider.provider_events import RunnerChildRetirementConfirmed
    from provider_core.result_verbosity import ResultVerbosity

    # Reuse existing synthetic inputs, without loading test/backend imports in
    # the memory-limited supervisor or allocating child.
    sys.path.insert(0, "/test-suites/unit")
    from test_generation_recovery import _STAGES

    stage = next(stage for stage in _STAGES if stage.name == name)
    backend = stage.backend(socket_path=SOCKET, startup_timeout=30, request_timeout=25)
    retirements = []
    emit = ProviderEventLogging.emit

    def observe_retirement(logging, event):
        if type(event) is RunnerChildRetirementConfirmed:
            retirements.append(event)
            if len(retirements) == 1:
                first = json.loads((ROOT / "request-1.json").read_text())
                assert event.operation == first["operation"], "OOM retirement belongs to another child"
                assert event.returncode == -9 and event.scratch_released, "OOM child death or scratch retirement was not confirmed by the SDK"
                (ROOT / "retired-first.json").write_text(json.dumps({
                    "operation": event.operation, "scratch_released": event.scratch_released,
                }))
        return emit(logging, event)

    # Observe the real admitted event; leave SDK/session ownership unchanged.
    with patch.object(ProviderEventLogging, "emit", observe_retirement):
        try:
            await backend.ensure_ready()
            result = await backend.generate(result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX, client_input=stage.client_input, provider_attempt_key="oom-proof")
            assert type(result) is stage.succeeded, "Generation did not succeed after replacing the OOM-killed child"
            assert json.loads((ROOT / "oom.json").read_text()) == {"oom_kills": 1}, "OOM proof lacks one kernel cgroup kill"
            assert len(retirements) == 1, "OOM proof expected one retired child before successful replacement"
            assert len(list(ROOT.glob("request-*.json"))) == 2, "OOM proof expected exactly two generation requests"
            first = json.loads((ROOT / "request-1.json").read_text())
            second = json.loads((ROOT / "request-2.json").read_text())
            assert first["operation"] != second["operation"], "OOM replay reused the retired child operation"
            assert first["request"] == second["request"], "Generation input, seed or decode changed across the OOM replay"
            assert result.canonical_result == response_bytes(), "Recovered result bytes changed"
        finally:
            await backend.aclose()
    assert len(retirements) == 2 and all(item.scratch_released for item in retirements), "OOM proof did not retire both native children"
    print(f"{name}: one cgroup OOM kill; old child retirement preceded one identical successful generation replay", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("supervise", "worker", "client"))
    parser.add_argument("stage", choices=tuple(_CONTRACTS))
    parser.add_argument("--session-fd", type=int)
    parser.add_argument("--lease-fd", type=int)
    parser.add_argument("--operation")
    args = parser.parse_args()
    if args.mode == "supervise":
        raise SystemExit(supervise(args.stage))
    elif args.mode == "worker":
        worker(args.stage, args.session_fd, args.lease_fd, args.operation)
    else:
        import asyncio

        asyncio.run(client(args.stage))
