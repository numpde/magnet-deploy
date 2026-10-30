"""Run the released delivery service for disposable scientific runtime proofs.

The provider supplies its run-local credential and CA in each submitted handoff.
"""

import asyncio
from pathlib import Path
import signal
import sys
import tempfile
import tomllib

from provider_core.delivery_logging import DeliveryNotices
from provider_core.delivery_store import QueueLimits
from provider_core.shared_delivery_ipc import SharedDeliverySocket
from provider_core.shared_delivery_service import SharedDeliveryService

from magnet_provider.local_input import read_bounded_regular_file


async def serve(directory, notices):
    config = tomllib.loads(read_bounded_regular_file(
        Path("/fixture/provider.toml"), maximum_bytes=65536,
    ).decode())
    endpoint = SharedDeliverySocket(
        Path(config["delivery"]["socket_path"]), config["delivery"]["socket_group_id"],
    )
    (directory / "state").mkdir(mode=0o700)
    service = SharedDeliveryService(
        directory / "state", limits=QueueLimits(4, 8 * 1024 * 1024, 4, 8 * 1024 * 1024),
        socket=endpoint, proxy_socket=Path(config["server_a"]["proxy_socket"]),
        request_seconds=5, retry_initial_seconds=0.05, retry_max_seconds=0.2,
        on_notice=notices, diagnostic_status=notices.status,
    )
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, service.request_stop)
    try:
        await service.run()
    finally:
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(signum)


def main():
    notices = DeliveryNotices(sys.stderr, secrets=())
    try:
        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(serve(Path(temporary), notices))
        return 0
    except BaseException as failure:
        notices(failure, {"event": "fixture_delivery_failed"})
        return 130 if isinstance(failure, KeyboardInterrupt) else 1
    finally:
        notices.close()


if __name__ == "__main__":
    raise SystemExit(main())
