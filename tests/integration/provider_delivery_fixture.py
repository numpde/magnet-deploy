"""Run the released delivery service for disposable scientific runtime proofs.

Only run-local synthetic trust files enter this fixture. Their host ACL grants
are copied into private container-owned files before the SDK's normal admission.
"""

import asyncio
import os
from pathlib import Path
import signal
import sys
import tempfile
import tomllib

from provider_core.api import ProviderAPI
from provider_core.api_config import api_settings
from provider_core.credential import MAX_CREDENTIAL_BYTES
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.delivery_logging import DeliveryNotices
from provider_core.delivery_service import DeliveryBinding, DeliveryService
from provider_core.delivery_store import QueueLimits
from provider_core.startup_file import read_startup_file

from magnet_provider.local_input import read_bounded_regular_file


async def serve(directory, notices):
    config = tomllib.loads(read_bounded_regular_file(
        Path("/fixture/provider.toml"), maximum_bytes=65536,
    ).decode())
    for name, limit in (("provider.signing.private.json", MAX_CREDENTIAL_BYTES), ("server-a-ca.crt", 1048576)):
        content = read_bounded_regular_file(Path("/fixture") / name, maximum_bytes=limit)
        with (directory / name).open("xb") as stream:
            os.chmod(stream.name, 0o600)
            stream.write(content)
    settings, provider_ref = api_settings({
        "origin": config["server_a"]["origin"],
        "profile": config["signing_identity"]["profile"],
        "provider_ref": config["signing_identity"]["provider_ref"],
        "topology": "dev-local",
        "credential_file": str(directory / "provider.signing.private.json"),
        "ca_file": str(directory / "server-a-ca.crt"),
        "exchange_seconds": 3, "retirement_seconds": 1,
    }, read_startup_file)
    endpoint = DeliveryEndpoint(
        settings.identity.origin, provider_ref,
        Path(config["delivery"]["socket_path"]), config["delivery"]["socket_group_id"],
    )
    (directory / "state").mkdir(mode=0o700)
    service = DeliveryService(
        directory / "state", limits=QueueLimits(4, 8 * 1024 * 1024, 4, 8 * 1024 * 1024),
        bindings=(DeliveryBinding(endpoint, ProviderAPI(
            settings.identity, settings.http.new_transport(), expected_topology=settings.expected_topology,
        )),),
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
