"""Opt-in cgroup OOM witness using the installed supervisor and generation backends."""

import asyncio
import json
from pathlib import Path
import socket
import sys
import time

from magnet_provider import owner_session_supervisor
from magnet_provider.result_verbosity import ResultVerbosity

# Reuse the same stage contracts and synthetic inputs as the socket tests.
sys.path.insert(0, "/test-suites/unit")
from test_generation_recovery import _STAGES


ROOT = Path("/run/oom-proof")
SOCKET = str(ROOT / "runner.sock")


def oom_kills():
    counters = dict(line.split() for line in Path("/sys/fs/cgroup/memory.events").read_text().splitlines())
    return int(counters["oom_kill"])


def supervise(stage):
    assert Path("/sys/fs/cgroup/memory.max").read_text().strip() == str(64 * 1024 * 1024), "OOM proof requires a 64 MiB cgroup memory limit"
    assert Path("/sys/fs/cgroup/memory.swap.max").read_text().strip() == "0", "OOM proof requires zero additional swap"
    before = oom_kills()
    status = owner_session_supervisor.main(SOCKET, (
        "2", "2", "--", sys.executable, "-B", "-P", __file__, "worker", stage.name,
    ))
    killed = oom_kills() - before
    if killed:
        (ROOT / "oom.json").write_text(json.dumps({"oom_kills": killed, "worker_status": status}))
    return status


def worker(stage, session_fd):
    wire = stage.wire
    with socket.socket(fileno=session_fd) as connection:
        wire.send_document(connection, {"schema_id": wire.READY_SCHEMA_ID})
        request = wire.validate_generate_request(wire.receive_document(connection))
        execution = len(list(ROOT.glob("request-*.json"))) + 1
        with (ROOT / f"request-{execution}.json").open("x") as recorded:
            json.dump(request, recorded)
        if execution == 1:
            # Let the initial boot exceed Docker's restart-policy startup window.
            time.sleep(10)
            blocks = []
            for _ in range(32):
                block = bytearray(4 * 1024 * 1024)
                for offset in range(0, len(block), 4096):
                    block[offset] = 1
                blocks.append(block)
            raise AssertionError("OOM proof reached 128 MiB without a kernel kill")

        response = {
            "schema_id": wire.GENERATE_RESPONSE_SCHEMA_ID,
            "request_id": request["request_id"],
            "result_json": '{"candidates":[{"smiles":"C","log_probability":-1.25}]}',
        }
        wire.send_document(connection, response)
        assert connection.recv(1) == b"", "OOM proof received unexpected work after success"


def response_bytes():
    return b'{"candidates":[{"smiles":"C","log_probability":-1.25}]}'


async def client(stage):
    backend = stage.backend(socket_path=SOCKET, startup_timeout=30, request_timeout=25)
    try:
        await backend.ensure_ready()
        result = await backend.generate(result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX, client_input=stage.client_input, provider_attempt_key="oom-proof")
        assert type(result) is stage.succeeded, "Generation did not succeed after the OOM restart"
        receipt = json.loads((ROOT / "oom.json").read_text())
        assert receipt == {"oom_kills": 1, "worker_status": -9}, f"OOM proof lacks one kernel kill and worker SIGKILL: {receipt}"
        assert len(list(ROOT.glob("request-*.json"))) == 2, "OOM proof expected exactly two generation requests"
        first = json.loads((ROOT / "request-1.json").read_text())
        second = json.loads((ROOT / "request-2.json").read_text())
        assert first == second, "Generation request changed across the OOM restart"
        assert result.canonical_result == response_bytes(), "Recovered result bytes changed"
        print(f"{stage.name}: kernel OOM killed the first worker; identical generation replay succeeded", flush=True)
    finally:
        await backend.aclose()


if __name__ == "__main__":
    mode, name = sys.argv[1:3]
    stage = next(stage for stage in _STAGES if stage.name == name)
    if mode == "supervise":
        raise SystemExit(supervise(stage))
    elif mode == "worker":
        assert sys.argv[3] == "--session-fd"
        worker(stage, int(sys.argv[4]))
    elif mode == "client":
        asyncio.run(client(stage))
    else:
        raise AssertionError("Unknown OOM proof participant")
