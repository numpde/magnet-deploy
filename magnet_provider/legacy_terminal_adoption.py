"""Refuse a shared-outbox cutover that would strand legacy terminal reports."""

from __future__ import annotations

import fcntl
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

from magnet_provider.diagnostic_text import diagnostic_text


class LegacyTerminalAdoptionRefused(RuntimeError):
    """The old store cannot establish that all terminal obligations are closed."""


def require_legacy_terminal_adoption(directory: Path, expected_binding: str) -> None:
    try:
        metadata = directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
            raise LegacyTerminalAdoptionRefused(
                "Cannot adopt the shared outbox: the legacy directory is not "
                "private and owned by the provider. Preserve the volume and "
                "inspect it with the previous provider revision."
            )
        entries = tuple(directory.iterdir())
        if not entries:
            return
        if {entry.name for entry in entries} != {"owner.lock", "terminal.sqlite3"}:
            raise LegacyTerminalAdoptionRefused(
                "Cannot adopt the shared outbox: the legacy directory has missing "
                "or additional state, possibly SQLite recovery files. Preserve the "
                "volume and recover it with the previous provider revision."
            )
        for path in entries:
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
                raise LegacyTerminalAdoptionRefused(
                    "Cannot adopt the shared outbox: legacy ownership, file type "
                    "or private permissions could not be confirmed. Preserve the "
                    "volume and inspect it with the previous provider revision."
                )
        with (directory / "owner.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            database = (directory / "terminal.sqlite3").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(database, uri=True)) as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                owner = connection.execute("SELECT binding FROM owner").fetchall()
                if version != 2 or owner != [(expected_binding,)]:
                    raise LegacyTerminalAdoptionRefused(
                        "Cannot adopt the shared outbox: the legacy version or "
                        "API/provider binding does not match this deployment. "
                        "Preserve the volume and inspect the previous revision."
                    )
                unresolved = connection.execute(
                    "SELECT count(*) FROM terminal WHERE "
                    "state IS NULL OR state NOT IN ('confirmed', 'archived') "
                    "OR sending IS NULL OR sending NOT IN (0, 1) "
                    "OR (state = 'confirmed' AND (sending IS NOT 0 OR receipt IS NULL OR length(receipt) = 0)) "
                    "OR (state = 'archived' AND NOT EXISTS (SELECT 1 FROM archive WHERE archive.key = terminal.key))"
                ).fetchone()[0]
                if unresolved:
                    raise LegacyTerminalAdoptionRefused(
                        f"Cannot adopt the shared outbox: the legacy store retains {unresolved} "
                        "unresolved terminal report(s). Preserve its volume and recover "
                        "those exact reports with the previous provider revision before retrying."
                    )
    except (OSError, sqlite3.Error) as cause:
        raise LegacyTerminalAdoptionRefused(
            "Cannot adopt the shared outbox: the legacy store could not be read "
            "under exclusive ownership. Preserve its volume and inspect it with "
            "the previous provider revision before retrying."
        ) from cause


def main() -> int:
    if len(sys.argv) != 3 or not Path(sys.argv[1]).is_absolute():
        print("Usage: legacy_terminal_adoption ABSOLUTE_DIRECTORY API_PROVIDER_BINDING", file=sys.stderr)
        return 2
    try:
        require_legacy_terminal_adoption(Path(sys.argv[1]), sys.argv[2])
    except LegacyTerminalAdoptionRefused as error:
        print(str(error), file=sys.stderr)
        if error.__cause__ is not None:
            from provider_core.diagnostics import failure_evidence
            print(diagnostic_text(
                json.dumps(failure_evidence(error.__cause__, secrets=()), ensure_ascii=True),
                maximum_chars=8192,
            ), file=sys.stderr)
        return 2
    print("The legacy terminal store has no unresolved reports; its volume is unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
