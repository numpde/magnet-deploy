"""Start the shared SDK child owner for E02's private endpoint."""

from magnet_provider.owner_session_supervisor import main
from magnet_runner_contracts.runner_e_02_ch_nmrexp.identity import RUNNER_REF, RUNNER_SOCKET_PATH


if __name__ == "__main__":
    raise SystemExit(main(
        role=RUNNER_REF, socket_path=RUNNER_SOCKET_PATH,
        scratch_path="/tmp/e02-runner-scratch",
        status_path="/run/magnet/e02-runner-status",
    ))
