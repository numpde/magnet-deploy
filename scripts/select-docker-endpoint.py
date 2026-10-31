#!/usr/bin/env python3
"""Resolve one selected Docker context to a local Unix socket for Make."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from urllib.parse import urlsplit


def is_local_socket_endpoint(endpoint: str) -> bool:
    try:
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "unix"
            or parsed.netloc
            or parsed.query
            or parsed.fragment
            or not parsed.path.startswith("/")
            or any(ord(character) < 32 for character in endpoint)
        ):
            return False
        return True
    except ValueError:
        return False


def docker_contexts(path: str) -> dict[str, str]:
    environment = os.environ.copy()
    environment["PATH"] = path
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        environment.pop(name, None)
    try:
        result = subprocess.run(
            ["docker", "context", "ls", "--format", "{{.Name}}\t{{.DockerEndpoint}}"],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )
    except OSError:
        fail("Cannot list Docker contexts: the Docker CLI could not be started from PATH.")
    if result.returncode != 0:
        fail(
            "Cannot list Docker contexts: the Docker CLI exited with "
            f"status {result.returncode}; check its local configuration and retry."
        )

    contexts: dict[str, str] = {}
    for line in result.stdout.splitlines():
        name, separator, endpoint = line.partition("\t")
        if (
            not separator
            or not name
            or not endpoint
            or len(name) > 128
            or len(endpoint) > 4096
            or any(ord(char) < 32 for char in name)
        ):
            fail("Cannot select a Docker context: Docker returned a malformed context list.")
        if name in contexts:
            fail("Cannot select a Docker context: Docker listed the same context more than once.")
        contexts[name] = endpoint
    return contexts


def choose_local_context(
    contexts: dict[str, str],
    environment_context_was_set: bool,
) -> tuple[str, str]:
    choices = [
        (name, endpoint)
        for name, endpoint in contexts.items()
        if is_local_socket_endpoint(endpoint)
    ]
    if not choices:
        fail("Cannot select a Docker context: Docker lists no contexts with local Unix-socket endpoints.")

    try:
        terminal_read = open("/dev/tty", "r")
        terminal_write = open("/dev/tty", "w")
    except OSError:
        names = ", ".join(name for name, _ in choices[:12])
        if len(choices) > 12:
            names += f", and {len(choices) - 12} more"
        environment_note = "The environment value is not accepted. " if environment_context_was_set else ""
        fail(
            "Cannot select a Docker context for this Docker-backed Make command: "
            "no interactive terminal is available. "
            f"{environment_note}Pass DOCKER_CONTEXT=<name> on the Make command line; "
            f"listed local Unix-socket contexts: {names}."
        )

    with terminal_read, terminal_write:
        terminal_write.write(
            "Choose a listed Docker context with a local Unix-socket endpoint; "
            "none is selected automatically:\n"
        )
        for index, (name, _) in enumerate(choices, start=1):
            terminal_write.write(f"  {index}) {name}\n")
        terminal_write.write(f"Docker context [1-{len(choices)}]: ")
        terminal_write.flush()
        answer = terminal_read.readline().strip()
    if not re.fullmatch(r"[1-9][0-9]*", answer) or int(answer) > len(choices):
        fail("Cannot select a Docker context: choose one number from the displayed local-context menu.")
    return choices[int(answer) - 1]


def fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def main() -> None:
    if len(sys.argv) != 7:
        fail("Cannot select a Docker context: Make did not provide the captured context inputs.")
    origin, selected, inherited, inherited_origin, make_level, path = sys.argv[1:]

    # Recursive Make receives the exact endpoint as an explicit command-line
    # handoff. MAKELEVEL alone can be supplied by an unrelated caller and is
    # not evidence that the endpoint was selected by the parent operation.
    if (
        make_level.isdigit()
        and int(make_level) > 0
        and inherited_origin == "command line"
        and inherited
    ):
        if not is_local_socket_endpoint(inherited):
            fail("Cannot reuse the selected Docker endpoint: it is not a local Unix-socket endpoint.")
        print(inherited)
        return

    contexts = docker_contexts(path)
    if origin == "command line":
        if not selected or len(selected) > 128 or any(ord(char) < 32 for char in selected):
            fail("Cannot select a Docker context: pass one context name without control characters.")
        if selected not in contexts:
            available_names = sorted(contexts)
            available = ", ".join(available_names[:12]) or "none"
            if len(available_names) > 12:
                available += f", and {len(available_names) - 12} more"
            fail(
                f"Cannot select Docker context {selected!r}: Docker does not list that context. "
                f"Listed contexts: {available}."
            )
        endpoint = contexts[selected]
        if not is_local_socket_endpoint(endpoint):
            fail(
                f"Cannot use Docker context {selected!r}: its configured endpoint is not a local "
                "Unix socket. This operation needs local host paths and interfaces."
            )
    else:
        _, endpoint = choose_local_context(contexts, origin == "environment")
    print(endpoint)


if __name__ == "__main__":
    main()
