"""Stateful Docker stand-in for runner-proof ownership checks."""

import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
state_path = Path(os.environ["FAKE_RUNNER_PROOF_STATE"])
state = json.loads(state_path.read_text()) if state_path.exists() else {"containers": {}}


def save():
    state_path.write_text(json.dumps(state))


def output(value):
    print(value)
    sys.exit(0)


if args[:2] == ["volume", "ls"]:
    if args[2:] != ["--format", "{{.Name}}"]:
        sys.exit(91)
    if state.get("volume"):
        print(state["volume"]["Name"])
    sys.exit(0)
if args[:2] == ["volume", "create"]:
    labels = {}
    options = {}
    for index, value in enumerate(args):
        if value == "--label":
            key, val = args[index + 1].split("=", 1)
            labels[key] = val
        if value == "--opt":
            key, val = args[index + 1].split("=", 1)
            options[key] = val
    name = args[-1]
    state["volume"] = {"Name": name, "Driver": "local", "Options": options,
                       "Labels": labels, "CreatedAt": "fixture-created"}
    save()
    if os.environ.get("FAKE_RUNNER_PROOF_HOLD_VOLUME"):
        Path(os.environ["FAKE_RUNNER_PROOF_HOLD_VOLUME"]).write_text(str(os.getpid()))
        time.sleep(30)
    if os.environ.get("FAKE_RUNNER_PROOF_LOST_VOLUME") == "1":
        sys.exit(1)
    output(name)
if args[:2] == ["volume", "inspect"]:
    if args[-1] != state["volume"]["Name"]:
        sys.exit(91)
    output(json.dumps(state["volume"], separators=(",", ":")))
if args[:2] == ["volume", "rm"]:
    if args[-1] != state["volume"]["Name"] or state["containers"]:
        sys.exit(91)
    state.pop("volume", None)
    save()
    sys.exit(0)
if args[:1] == ["ps"]:
    if args[1:3] != ["-aq", "--no-trunc"] or "--filter" not in args:
        sys.exit(91)
    if "volume=" + state.get("volume", {}).get("Name", "") in args:
        print("\n".join(key for key, value in state["containers"].items()
                        if any(mount["Name"] == state["volume"]["Name"] for mount in value["mounts"])))
    elif "label=com.docker.compose.project=" + state.get("project", "") in args:
        print("\n".join(key for key, value in state["containers"].items()
                        if value["labels"]["com.docker.compose.project"] == state["project"]))
    else:
        sys.exit(91)
    sys.exit(0)
if args[:1] == ["inspect"] and "{{json .Config.Labels}}" in " ".join(args):
    container = state["containers"][args[-1]]
    output("\t".join([args[-1], container["image"], json.dumps(container["labels"], separators=(",", ":")),
                      json.dumps(container["mounts"], separators=(",", ":")), "none", "no"]))
if args[:1] == ["rm"]:
    state["containers"].pop(args[-1])
    save()
    sys.exit(0)
if args[:1] == ["stop"]:
    sys.exit(0)
if args[:1] == ["wait"]:
    if args[-1] == "b" * 64 and os.environ.get("FAKE_RUNNER_PROOF_FAILED_PROBE") == "1":
        output("17")
    output("0")
if args[:1] == ["logs"]:
    output("INFO event=child_started operation=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa pid=17\n"
           "INFO event=child_retired operation=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa returncode=0 reason=exited")
if args[:1] == ["compose"]:
    if "-p" not in args:
        sys.exit(90)
    project = args[args.index("-p") + 1]
    if "config" in args and "json" in args:
        if "--project-directory" not in args or "-f" not in args:
            sys.exit(91)
        state["project"] = project
        save()
        volume = {"name": project + "_runner-session", "driver": "local",
                  "driver_opts": {"type": "tmpfs", "device": "tmpfs", "o": "size=1m,uid=65532"}}
        mount = {"type": "volume", "source": "runner-session"}
        services = {"runner": {"network_mode": "none", "restart": "no", "volumes": [mount]},
                    "provider-check": {"network_mode": "none", "volumes": [mount]}}
        output(json.dumps({"volumes": {"runner-session": volume}, "services": services}))
    if "run" in args and "-d" in args:
        if project != state.get("project") or not all(value in args for value in ("--no-deps", "--no-TTY", "--pull", "never")):
            sys.exit(91)
        service = args[-1]
        if service not in ("runner", "provider-check"):
            sys.exit(91)
        container_id = ("a" if service == "runner" else "b") * 64
        operation = next(value.split("=", 1)[1] for value in args if value.startswith("io.magnet.runner-proof="))
        labels = {"com.docker.compose.project": project, "com.docker.compose.service": service,
                  "com.docker.compose.project.working_dir": args[args.index("--project-directory") + 1],
                  "com.docker.compose.oneoff": "True", "io.magnet.runner-proof": operation}
        image = ("sha256:" + "0" * 63 + "1") if service == "runner" else "sha256:" + "b" * 64
        state["containers"][container_id] = {"image": image, "labels": labels,
            "mounts": [{"Type": "volume", "Name": state["volume"]["Name"], "RW": True}]}
        save()
        if service == "provider-check" and os.environ.get("FAKE_RUNNER_PROOF_LOST_PROBE") == "1":
            sys.exit(1)
        output(container_id)
sys.exit(90)
