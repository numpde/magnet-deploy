"""Compose the shared owner-session fence with the G01 runner endpoint."""

import magnet_provider.owner_session_supervisor as _supervisor
import magnet_runner_contracts.runner_g_01_nmr_forward.identity as _identity


if __name__ == "__main__":
    raise SystemExit(_supervisor.main(_identity.RUNNER_SOCKET_PATH))
