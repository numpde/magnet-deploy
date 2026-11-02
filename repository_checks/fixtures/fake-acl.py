#!/usr/bin/python3
"""Model ACL command results for the fake-engine orchestration check only."""

import json
import os
from pathlib import Path
import sys


state_path = Path(os.environ["FAKE_ACL_STATE"])
state = json.loads(state_path.read_text()) if state_path.exists() else {}
arguments = sys.argv[1:]
if Path(sys.argv[0]).name == "getfacl":
    assert arguments[:5] == [
        "--physical", "--absolute-names", "--omit-header", "--numeric", "--"
    ], arguments
    assert len(arguments) == 6, arguments
    assert Path(arguments[5]).exists(), arguments[5]
    print(state[arguments[5]])
else:
    assert Path(sys.argv[0]).name == "setfacl"
    if status := int(os.environ.get("FAKE_ACL_SET_STATUS", "0")):
        raise SystemExit(status)
    if arguments[:1] == ["--physical"]:
        arguments.pop(0)
    action = arguments.pop(0)
    assert action in ("--remove-default", "--remove-all", "--modify", "-m"), action
    acl = arguments.pop(0).replace(",", "\n") if action in ("--modify", "-m") else None
    if arguments[:1] == ["--"]:
        arguments.pop(0)
    assert arguments, action
    for path in arguments:
        assert Path(path).exists(), path
        if acl is not None:
            state[path] = acl
        elif action == "--remove-all":
            state.pop(path, None)
    state_path.write_text(json.dumps(state))
