"""Start the shared SDK child owner for E01's private endpoint."""

from magnet_provider.owner_session_supervisor import main
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.identity import RUNNER_REF, RUNNER_SOCKET_PATH


if __name__ == "__main__":
    raise SystemExit(main(
        role=RUNNER_REF, socket_path=RUNNER_SOCKET_PATH,
        scratch_path="/tmp/e01-runner-scratch",
        status_path="/run/magnet/e01-runner-status",
    ))
