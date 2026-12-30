#!/usr/bin/python3 -I
"""Submit a temporary Python script for approval in Yolodesk, then run it by ID.

    ypaste put /tmp/script.py              submit it and wait for the decision
    ypaste wait ID                         wait longer for a pending decision
    python3 -I <(ypaste get ID) [ARG]...   run an accepted script

The ID is the SHA-256 of the script, so an accepted ID always means the same
code. Requests go through the local Yolodesk Agent, which holds the server
address and credentials.
"""

import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import sys
import time

MAX_SCRIPT_BYTES = 100_000  # SCRIPT_MAX_BYTES in yolodesk/yolodesk.py
TEMP_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")
# Agent CLIs cut off long commands (Claude Code after 2 minutes by default).
WAIT_SECONDS = 90
POLL_SECONDS = 20


class YpasteError(Exception):
    pass


def socket_path():
    """Same path as in yolodesk_agent.py; not from the environment, which the caller controls."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/yolodesk-agent/ypaste.sock"


def ask_agent(request):
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(POLL_SECONDS + 20)
            conn.connect(str(socket_path()))
            conn.sendall(json.dumps(request).encode() + b"\n")
            with conn.makefile("rb") as stream:
                response = json.loads(stream.readline())
    except (OSError, ValueError) as exc:
        raise YpasteError(f"cannot reach the Yolodesk Agent: {exc}") from exc
    if not isinstance(response, dict):
        raise YpasteError("invalid response from the Yolodesk Agent")
    if response.get("error"):
        raise YpasteError(str(response["error"]))
    return response


def read_script(name):
    path = os.path.realpath(name)
    if not any(path.startswith(os.path.realpath(root) + "/") for root in TEMP_ROOTS):
        raise YpasteError(f"only scripts in {', '.join(TEMP_ROOTS)} can be submitted")
    if not path.endswith(".py"):
        raise YpasteError("only .py files can be submitted; rewrite other scripts in Python")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise YpasteError("not a regular file")
            data = stream.read(MAX_SCRIPT_BYTES + 1)
    except OSError as exc:
        raise YpasteError(f"cannot read the script: {exc.strerror}") from exc
    if len(data) > MAX_SCRIPT_BYTES:
        raise YpasteError(f"the script is larger than {MAX_SCRIPT_BYTES} bytes")
    try:
        return path, data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise YpasteError("the script is not UTF-8 text") from exc


def current_directory():
    """The directory as the shell names it, so it compares equal to the one hooks report."""
    logical = os.environ.get("PWD", "")
    try:
        if os.path.isabs(logical) and os.path.samefile(logical, "."):
            return logical
    except OSError:
        pass
    return os.getcwd()


def wait_for_decision(script_id, cwd, status):
    until = time.monotonic() + WAIT_SECONDS
    while status.get("status") == "pending":
        left = until - time.monotonic()
        if left <= 0:
            break
        status = ask_agent({"op": "status", "id": script_id, "cwd": cwd, "wait": min(POLL_SECONDS, left)})
    state = status.get("status")
    if state == "accepted":
        print(f"ACCEPTED. Run it with: python3 -I <(ypaste get {script_id})")
        print("Arguments may follow the closing parenthesis, but each such call is reviewed again.")
        return 0
    if state == "pending":
        print(f"PENDING. Run this to keep waiting for the decision: ypaste wait {script_id}")
        return 0
    if state == "rejected":
        print(f"REJECTED: {status.get('reason') or 'no reason given'}")
        return 1
    print("UNKNOWN: not submitted from this directory, or expired. Submit it with ypaste put.")
    return 1


def valid_id(script_id):
    if not re.fullmatch(r"[0-9a-f]{64}", script_id):
        raise YpasteError("invalid script ID")
    return script_id


def fetch(script_id):
    code = ask_agent({"op": "get", "id": valid_id(script_id)}).get("code")
    if not isinstance(code, str):
        raise YpasteError("invalid response from the Yolodesk Agent")
    data = code.encode("utf-8")
    if hashlib.sha256(data).hexdigest() != script_id:
        raise YpasteError("the received script does not match its ID")
    return data


def main(argv):
    if len(argv) != 2 or argv[0] not in {"put", "wait", "get"}:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    command, value = argv
    try:
        if command == "get":
            data = fetch(value)
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
            return 0
        cwd = current_directory()
        if command == "wait":
            script_id = valid_id(value)
            return wait_for_decision(script_id, cwd, {"status": "pending"})
        path, code = read_script(value)
        status = ask_agent({"op": "put", "code": code, "cwd": cwd, "path": path})
        script_id = hashlib.sha256(code.encode("utf-8")).hexdigest()
        if status.get("id") != script_id:
            raise YpasteError("the server returned another script's ID")
        return wait_for_decision(script_id, cwd, status)
    except YpasteError as exc:
        if command == "get":
            # Python would run empty input and report success, so fail in its place.
            print(f"raise SystemExit({f'ypaste: {exc}'!a})")
        print(f"ypaste: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
