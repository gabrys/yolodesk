#!/usr/bin/python3 -I
"""Submit a temporary Python script for approval in Yolodesk, then run it by ID.

    yscript review /tmp/script.py          submit it and wait for the decision
    yscript appeal ID "REASON"             ask the user to accept a rejected script
    python3 -I <(yscript get ID) [ARG]...  run an accepted script

A rejection shows the ID for an appeal (8 characters). An accepted script gets
another ID (6 characters), which always means the same code until Yolodesk
restarts. Requests go through the local Yolodesk Agent,
which holds the server address and credentials.
"""

import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import sys
import time

MAX_SCRIPT_BYTES = 100_000  # SCRIPT_MAX_BYTES in yolodesk_server/approvals.py
TEMP_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")
# Agent CLIs cut off long commands (Claude Code after 2 minutes by default).
WAIT_SECONDS = 90
POLL_SECONDS = 20


class YscriptError(Exception):
    pass


def socket_path():
    """Same path as in yolodesk_agent.py; not from the environment, which the caller controls."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/yolodesk-agent/yscript.sock"


def ask_agent(request):
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(POLL_SECONDS + 20)
            conn.connect(str(socket_path()))
            conn.sendall(json.dumps(request).encode() + b"\n")
            with conn.makefile("rb") as stream:
                response = json.loads(stream.readline())
    except (OSError, ValueError) as exc:
        raise YscriptError(f"cannot reach the Yolodesk Agent: {exc}") from exc
    if not isinstance(response, dict):
        raise YscriptError("invalid response from the Yolodesk Agent")
    if response.get("error"):
        raise YscriptError(str(response["error"]))
    return response


def read_script(name):
    path = os.path.realpath(name)
    if not any(path.startswith(os.path.realpath(root) + "/") for root in TEMP_ROOTS):
        raise YscriptError(f"only scripts in {', '.join(TEMP_ROOTS)} can be submitted")
    if not path.endswith(".py"):
        raise YscriptError("only .py files can be submitted; rewrite other scripts in Python")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise YscriptError("not a regular file")
            data = stream.read(MAX_SCRIPT_BYTES + 1)
    except OSError as exc:
        raise YscriptError(f"cannot read the script: {exc.strerror}") from exc
    if len(data) > MAX_SCRIPT_BYTES:
        raise YscriptError(f"the script is larger than {MAX_SCRIPT_BYTES} bytes")
    try:
        return path, data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise YscriptError("the script is not UTF-8 text") from exc


def wait_for_decision(status):
    review_id = valid_id(status.get("id"), 8)
    until = time.monotonic() + WAIT_SECONDS
    while status.get("status") == "pending":
        left = until - time.monotonic()
        if left <= 0:
            break
        status = ask_agent({"op": "status", "id": review_id, "wait": min(POLL_SECONDS, left)})
    state = status.get("status")
    if state == "accepted":
        print(f"ACCEPTED. Run it with: python3 -I <(yscript get {valid_id(status.get('script_id'))})")
        print("Arguments may follow the closing parenthesis, but each such call needs its own approval.")
        return 0
    if state == "pending":
        print("PENDING. Run the same command again to keep waiting for the decision.")
        return 0
    if state == "rejected":
        print(f"REJECTED: {status.get('reason') or 'no reason given'}")
        if status.get("can_appeal"):
            print("If the script is safe and you need it as it is, you can appeal, saying why: "
                  f"yscript appeal {review_id} 'REASON'")
        return 1
    print("UNKNOWN: not submitted, or expired. Submit it with yscript review.")
    return 1


def valid_id(value, length=6):
    """IDs of accepted scripts have 6 characters, those of reviews 8."""
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{length}}}", value):
        raise YscriptError("invalid ID")
    return value


def fetch(script_id):
    code = ask_agent({"op": "get", "id": valid_id(script_id)}).get("code")
    if not isinstance(code, str):
        raise YscriptError("invalid response from the Yolodesk Agent")
    return code.encode("utf-8")


def main(argv):
    if not argv or len(argv) != {"review": 2, "appeal": 3, "get": 2}.get(argv[0]):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    command, value = argv[:2]
    try:
        if command == "appeal":
            return wait_for_decision(ask_agent(
                {"op": "appeal", "id": valid_id(value, 8), "justification": argv[2]}))
        if command == "get":
            data = fetch(value)
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
            return 0
        path, code = read_script(value)
        status = ask_agent({"op": "review", "code": code, "cwd": os.getcwd(), "path": path})
        return wait_for_decision(status)
    except YscriptError as exc:
        if command == "get":
            # Python would run empty input and report success, so fail in its place.
            print(f"raise SystemExit({f'yscript: {exc}'!a})")
        print(f"yscript: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
