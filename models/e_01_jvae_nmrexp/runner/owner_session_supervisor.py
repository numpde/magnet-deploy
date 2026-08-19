"""Compose the shared owner-session fence with the E01 runner endpoint."""

import magnet_provider.owner_session_supervisor as _supervisor
import magnet_runner_contracts.runner_e_01_jvae_nmrexp.identity as _identity


if __name__ == "__main__":
    raise SystemExit(_supervisor.main(_identity.RUNNER_SOCKET_PATH))
