#!/usr/bin/env python3
"""Report local AI usage and run review jobs for Yolodesk."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import errno
from functools import partial
import http.client
import json
import logging
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import signal
import socket
import socketserver
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid

import ai_usage
import local_sessions
import parent_transcript
import review_python
import yscript


INTERVAL = 15
SHARE_SECONDS = 600
PREVIEW_IDLE_SECONDS = 15
PREVIEW_SIZE = ("100", "160")
PING_INTERVAL = 30 * 60
CLEANUP_INTERVAL = 6 * 60 * 60
CLEANUP_INITIAL_DELAY = 5 * 60
# A file in a message from Yolodesk; same as in yolodesk_server/files.py.
FILE_LINK = re.compile(r"\[(image|file)\]\(([0-9a-f]{10})\)")
FILE_MAX_BYTES = 10 * 1024 * 1024
ATTACHMENTS_LISTED = 100
# Agent -> (CLI, cheap model on the agent's quota). agy targets are pinged
# only while their quota (found by model) has a window to start.
PING_TARGETS = {
    "claude-code": ("claude", "haiku"),
    "gemini": ("agy", "gemini-4-hydrogen-low"),
    "agy-claude": ("agy", "claude-sonnet-5-5-low"),
}
LAUNCHER = """import base64, json, os, sys
cwd, argv = json.loads(base64.urlsafe_b64decode(sys.argv[1]))
os.chdir(cwd)
os.execv(argv[0], argv)
"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def collect_usage():
    measured_at = time.time()
    data = ai_usage.usage_data(use_history=False)
    return {"usage_measured_at": measured_at, "providers": data["providers"],
            "openrouter_models": openrouter_models(), "runtime_models": runtime_models()}


def build_report(usage):
    """The current sessions with the latest usage, or None before the first measurement."""
    return {
        "measured_at": time.time(),
        "sessions": local_sessions.collect(),
        "local_models": local_models(),
        "runtimes": installed_runtimes(),
        **(usage or {"usage_measured_at": None, "providers": {}}),
    }


def agent_hostname():
    override = os.environ.get("YOLODESK_HOSTNAME", "").strip()
    if override:
        return override
    return socket.gethostname().strip() or "unknown"


def request_json(opener, url, credentials, payload, *, method="PUT", timeout=10):
    body = {"hostname": agent_hostname(), **payload} if isinstance(payload, dict) else payload
    request = Request(
        url, data=json.dumps(body, allow_nan=False, separators=(",", ":")).encode(), method=method,
        headers={**credentials, "Content-Type": "application/json"},
    )
    with opener.open(request, timeout=timeout) as response:
        return json.load(response)


def review_job(job):
    lease = {"lease": job["lease"]}
    try:
        if job["type"] != "review_python":
            raise ValueError("Unsupported job type")
        result = review_python.review(job["code"], agent=job["agent"], cwd=job["cwd"], raise_on_failure=True)
        return {**lease, "result": result}
    except Exception as exc:
        logging.exception("Review job failed")
        return {**lease, "failed": True, "error": (str(exc) or type(exc).__name__)[:500]}


def submit_result(opener, url, credentials, result):
    until = time.monotonic() + 15
    while True:
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        try:
            request_json(opener, url, credentials, result, timeout=min(5, remaining))
            return
        except HTTPError as exc:
            exc.close()
            logging.warning("Review result upload failed: HTTP %s", exc.code)
            if exc.code < 500 and exc.code != 429:
                return
        except (OSError, ValueError) as exc:
            logging.warning("Review result upload failed: %s", exc)
        time.sleep(min(2, max(0, until - time.monotonic())))


def work_reviews(base_url, credentials):
    opener = build_opener(NoRedirect())
    jobs_url = base_url + "/api/agent/v1/jobs"
    retry_delay = 2
    while True:
        try:
            response = request_json(
                opener, jobs_url + "/claim", credentials, {}, method="POST", timeout=35,
            )
            job = response["job"]
            if job is not None and not re.fullmatch(r"[0-9a-f]{32}", job["id"]):
                raise ValueError("Invalid review job ID")
            if job is not None and not isinstance(job["lease"], str):
                raise ValueError("Invalid review lease")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            logging.warning("Review job poll failed: %s", exc)
            time.sleep(retry_delay)
            retry_delay = min(30, retry_delay * 2)
            continue
        retry_delay = 2
        if job is not None:
            result = review_job(job)
            submit_result(opener, f"{jobs_url}/{job['id']}/result", credentials, result)


class FileError(ValueError):
    """A file of a message could not be added, so the message was not sent, or an attachment cannot be read."""


def fetch_file(base_url, credentials, file_id):
    """Name and content of a file added to a message."""
    request = Request(
        f"{base_url}/api/agent/v1/files/get", data=json.dumps({"id": file_id}).encode(), method="POST",
        headers={**credentials, "Content-Type": "application/json"},
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            name = unquote(response.headers.get("X-File-Name", ""))
            data = response.read(FILE_MAX_BYTES + 1)
    except HTTPError as exc:
        exc.close()
        reason = "it is not on the server, add it again" if exc.code == 404 else f"HTTP {exc.code}"
        raise FileError(f"Could not fetch file {file_id}: {reason}. The message was not sent.") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise FileError(f"Could not fetch file {file_id}. The message was not sent.") from exc
    if not re.fullmatch(r"[\w-][\w.-]{0,79}", name) or len(data) > FILE_MAX_BYTES:
        raise FileError(f"File {file_id} is not valid. The message was not sent.")
    return name, data


def save_attachment(identifier, name, data):
    """Path of the file in the session attachments. Never replaces another file, but reuses
    an identical one, so that a message sent again does not add it twice."""
    directory = local_sessions.attachments_directory(identifier)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = directory / f".{secrets.token_hex(8)}.tmp"
    try:
        temp.write_bytes(data)
        stem, suffix = os.path.splitext(name)
        for number in range(1, 1000):
            path = directory / (name if number == 1 else f"{stem}-{number}{suffix}")
            try:
                os.link(temp, path)
                return path
            except FileExistsError:
                if path.is_file() and not path.is_symlink() and path.stat().st_size == len(data) \
                        and path.read_bytes() == data:
                    return path
        raise OSError("Too many files with this name")
    finally:
        temp.unlink(missing_ok=True)


def add_message_files(base_url, credentials, text, identifier):
    """Save the files of a message in the session attachments and link it to them.

    Images are links too, not `![image](…)`: CLIs take a message that starts with ! as a shell command."""
    ids = set(file_id for _, file_id in FILE_LINK.findall(text))
    if not ids:
        return text
    if not identifier:
        raise FileError("This session has no ID yet, so it cannot take files. The message was not sent.")
    # Fetched first, so that a missing file leaves nothing behind.
    files = {file_id: fetch_file(base_url, credentials, file_id) for file_id in ids}
    try:
        paths = {file_id: save_attachment(identifier, *file) for file_id, file in files.items()}
    except OSError as exc:
        raise FileError("Could not save the files. The message was not sent.") from exc
    return FILE_LINK.sub(lambda match: f"[{match[1]}]({paths[match[2]]})", text)


def list_attachments(identifier):
    """The newest attachments of a session."""
    files = []
    try:
        with os.scandir(local_sessions.attachments_directory(identifier)) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and not entry.name.startswith(".") and entry.name.isprintable():
                    files.append({"name": entry.name, "size": info.st_size, "modified": int(info.st_mtime)})
    except OSError:  # usually there is no such directory
        pass
    return sorted(files, key=lambda item: (-item["modified"], item["name"]))[:ATTACHMENTS_LISTED]


def read_attachment(identifier, name):
    """Content of an attachment: only a regular file directly in the directory, never through a link."""
    if not isinstance(name, str) or not name or name.startswith(".") or "/" in name or "\0" in name:
        raise FileError("Invalid file name.")
    try:
        directory = os.open(local_sessions.attachments_directory(identifier),
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # O_NONBLOCK, as opening a named pipe would wait for its writer.
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with open(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FileError("This is not a regular file.")
            data = stream.read(FILE_MAX_BYTES + 1)
    except FileNotFoundError as exc:
        raise FileError("This file no longer exists.") from exc
    except OSError as exc:
        raise FileError(f"Could not read the file: {exc.strerror}.") from exc
    if not data:
        raise FileError("The file is empty.")
    if len(data) > FILE_MAX_BYTES:
        raise FileError(f"The file is larger than {FILE_MAX_BYTES // 1024 // 1024} MB.")
    return data


def send_attachment(opener, endpoint, credentials):
    """Wait for a request to open an attachment, and send the file."""
    job = request_json(opener, endpoint, credentials, {}, method="POST", timeout=30)["job"]
    if job is None:
        return
    if not re.fullmatch(r"[0-9a-f]{32}", job["id"]):
        raise ValueError("Invalid attachment job ID")
    result_url = f"{endpoint}/{job['id']}"
    try:
        data = read_attachment(job["session_id"], job["name"])
    except ValueError as exc:
        request_json(opener, result_url, credentials, {"error": str(exc)}, method="POST")
        return
    request = Request(result_url, data=data, method="POST",
                      headers={**credentials, "Content-Type": "application/octet-stream"})
    opener.open(request, timeout=60).close()


def work_attachments(base_url, credentials):
    opener = build_opener(NoRedirect())
    while True:
        try:
            send_attachment(opener, base_url + "/api/agent/v1/attachments", credentials)
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            logging.warning("Attachment request failed: %s", exc)
            time.sleep(5)


def relay_yscript(base_url, credentials, request):
    """Pass one request of the local `yscript` command on to Yolodesk."""
    op = request.get("op") if isinstance(request, dict) else None
    fields = {
        "review": ("code", "cwd", "path"), "appeal": ("id", "justification"), "status": ("id", "wait"), "get": ("id",),
    }.get(op)
    if fields is None:
        return {"error": "Unknown request"}
    try:
        return request_json(
            build_opener(NoRedirect()), f"{base_url}/api/agent/v1/scripts/{op}", credentials,
            {key: request.get(key) for key in fields}, method="POST", timeout=35,
        )
    except HTTPError as exc:
        with exc:
            try:
                message = json.load(exc).get("error")
            except (OSError, ValueError, AttributeError):
                message = None
        return {"error": message if isinstance(message, str) else f"Yolodesk answered HTTP {exc.code}"}
    except (OSError, ValueError) as exc:
        return {"error": f"Yolodesk is unreachable: {exc}"}


def yscript_server(base_url, credentials, path=None):
    """Unix socket, open to this user only, through which `yscript` reaches Yolodesk."""
    path = path or yscript.socket_path()

    class Handler(socketserver.StreamRequestHandler):
        timeout = 60

        def handle(self):
            try:
                line = self.rfile.readline(1024 * 1024)
                response = relay_yscript(base_url, credentials, json.loads(line))
                self.wfile.write(json.dumps(response).encode() + b"\n")
            except (OSError, ValueError) as exc:
                logging.warning("yscript request failed: %s", exc)

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    path.parent.mkdir(parents=True, exist_ok=True)
    # Another running agent keeps its socket; only one left behind is replaced.
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(5)
        try:
            probe.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        else:
            raise OSError(errno.EADDRINUSE, "Another agent is already listening", str(path))
    # Bound in a private directory first, so it is never reachable with wider permissions.
    private = Path(tempfile.mkdtemp(prefix=".yp", dir=path.parent))
    try:
        server = Server(str(private / "s"), Handler)
        os.chmod(private / "s", 0o600)
        os.replace(private / "s", path)
    finally:
        shutil.rmtree(private, ignore_errors=True)
    return server


def work_yscript(base_url, credentials):
    while True:
        try:
            with yscript_server(base_url, credentials) as server:
                server.serve_forever()
        except OSError as exc:
            logging.warning("yscript socket failed: %s", exc)
            time.sleep(30)


def active_tmux_target(pane):
    target = local_sessions.tmux_target(pane)
    if not any(p.address == pane for panes in local_sessions.tmux_panes().values() for p in panes):
        raise ValueError("The pane no longer has an active session")
    return target


def start_tmux_share(pane, expected_target=None):
    target = subprocess.check_output(
        ["tmux", "-L", "persistent", "display-message", "-p", "-t", active_tmux_target(pane),
         "#{socket_path},#{pid},0\t#{window_id}\t#{pid}:#{pane_id}"],
        text=True, timeout=5,
    ).strip()
    tmux_env, window, identity = target.split("\t")
    if not re.fullmatch(r"@[0-9]+", window) or expected_target not in (None, identity):
        raise ValueError("Invalid tmux window")
    base_path = "/" + secrets.token_urlsafe(24)
    env = {**os.environ, "TMUX": tmux_env}
    env.pop("TTYD_CREDENTIAL", None)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        ["uvx", "cf-share-tmux==0.1.1", window, "--port", str(port), "--cf-tunnel",
         "--base-path", base_path, "--json", "--foreground"],
        env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, start_new_session=True,
    )
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(process.stdout, selectors.EVENT_READ)
            if not ready.select(timeout=45):
                raise TimeoutError("Timed out starting the terminal")
        url = json.loads(process.stdout.readline())["url"]
        if not re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com" + re.escape(base_path) + r"/?", url):
            raise ValueError("Invalid terminal URL")
        return process, {"url": url}
    except (OSError, ValueError, KeyError, TypeError):
        stop_tmux_share(process)
        raise
    finally:
        process.stdout.close()


def preview_tmux(*args):
    return subprocess.check_output(
        ["tmux", "-L", "persistent", *args],
        encoding="utf-8", errors="replace", stderr=subprocess.PIPE, timeout=5,
    )


def launched_pane(pane):
    identity = preview_tmux("display-message", "-p", "-t", local_sessions.tmux_target(pane),
                            "#{session_name} #{pid}:#{pane_id}").strip()
    if identity != f"main {pane}":
        raise ValueError("Could not identify the launched tmux pane.")
    return {"pane": pane, "target": pane}



def _write_text_atomic(path, content, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _trust_codex_directory(target):
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    config_path = codex_home / "config.toml"
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = tomllib.loads(existing) if existing.strip() else {}
    projects = parsed.get("projects")
    if isinstance(projects, dict) and target in projects:
        return
    section = f'[projects.{json.dumps(target)}]\ntrust_level = "trusted"\n'
    if not existing:
        updated = section
    elif existing.endswith("\n\n"):
        updated = existing + section
    elif existing.endswith("\n"):
        updated = existing + "\n" + section
    else:
        updated = existing + "\n\n" + section
    tomllib.loads(updated)
    _write_text_atomic(config_path, updated)


def _trust_claude_directory(target):
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    config_path = Path(config_dir) / ".claude.json" if config_dir else Path.home() / ".claude.json"
    if config_path.exists():
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
    else:
        data = {}
    projects = data.get("projects")
    if projects is None:
        projects = {}
        data["projects"] = projects
    if not isinstance(projects, dict):
        return
    entry = projects.get(target)
    if entry is None:
        projects[target] = {"hasTrustDialogAccepted": True}
    elif isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is not True:
        entry["hasTrustDialogAccepted"] = True
    else:
        return
    _write_text_atomic(config_path, json.dumps(data, indent=2) + "\n")


def _trust_antigravity_directory(target):
    config_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    if config_path.exists():
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
    else:
        data = {}
    trusted = data.get("trustedWorkspaces")
    if trusted is None:
        data["trustedWorkspaces"] = [target]
    elif isinstance(trusted, list):
        if target in trusted:
            return
        trusted.append(target)
    else:
        return
    _write_text_atomic(config_path, json.dumps(data, indent=2) + "\n")


def _trust_copilot_directory(target):
    """Add target to trustedFolders in Copilot CLI's config.json; subfolders of a trusted folder count."""
    config_path = local_sessions.copilot_root() / "config.json"
    header = ""
    if config_path.exists():
        text = config_path.read_text(encoding="utf-8")
        # Copilot writes // comment lines above the JSON; keep them.
        header = re.match(r"(?:\s*//[^\n]*\n)*", text).group()
        data = json.loads(text[len(header):])
        if not isinstance(data, dict):
            return
    else:
        data = {}
    trusted = data.get("trustedFolders")
    if trusted is None:
        trusted = data["trustedFolders"] = []
    elif not isinstance(trusted, list):
        return
    for folder in trusted:
        if isinstance(folder, str) and (target == folder or target.startswith(folder.rstrip("/") + "/")):
            return
    trusted.append(target)
    _write_text_atomic(config_path, header + json.dumps(data, indent=2) + "\n")


def trust_session_directory(runtime, cwd):
    target = os.path.realpath(cwd)
    if runtime == "codex":
        _trust_codex_directory(target)
    elif runtime == "claude":
        _trust_claude_directory(target)
    elif runtime == "antigravity":
        _trust_antigravity_directory(target)
    elif runtime == "copilot":
        _trust_copilot_directory(target)


def validate_session_metadata(metadata):
    if metadata is None:
        return None, None
    if not isinstance(metadata, dict):
        raise ValueError("Invalid session metadata.")
    try:
        encoded = json.dumps(metadata, ensure_ascii=False, sort_keys=True, allow_nan=False)
        encoded.encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid session metadata.") from exc
    if len(encoded) > 4000 or "\0" in encoded:
        raise ValueError("Invalid session metadata.")
    if not metadata:
        return None, None
    return metadata, encoded


def launch_model(job):
    """Model chosen for a new session, or None."""
    model = job.get("model") if job.get("action") == "start" else None
    models = {"antigravity": ("gemini-4-hydrogen-medium", "claude-sonnet-5-5-medium"), "pi": (*LOCAL_SERVERS, "nope")}
    if job.get("runtime") == "pi" and is_openrouter_model(model):
        return model
    if model is not None and model not in models.get(job.get("runtime"), ()):
        raise ValueError("Unknown session model.")
    return model


def save_launch_model(identifier, model):
    """Record the chosen model in the session metadata; Yolodesk picks reviewers from it."""
    existing = local_sessions.read_session_metadata(identifier)
    if existing.get("model") == model:
        return
    metadata, _ = validate_session_metadata({**existing, "model": model})
    _write_text_atomic(
        local_sessions.session_metadata_path(identifier),
        json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
    )


WORKSPACE_README = """\
# Yolodesk sessions

Do not edit this file, all changes will be lost.

Each directory belongs to one agent session and is named after its ID.
`ysession.json` holds the session's metadata (project, title); the rest is its
git worktrees and working files. Unmerged work may exist only here, so check
`git status` and `git log` before deleting anything.

`attachments` in it holds the files shared with the user in Yolodesk. They are
deleted with the session.

`files` holds files sent in messages before sessions had attachments.
"""


WORKSPACE_AGENTS = """\
# Instructions for Yolodesk sessions

These instructions are for agent sessions started from Yolodesk. Your first prompt names your
session workspace and session metadata file. Do not edit this file, all changes will be lost.

## Running commands

Do not send complex Bash scripts, not even to look around at the start: commands with
unsupported shell constructs, such as long chains, loops or substitutions, are denied. Instead:

- prefer your other tools, such as those for reading and searching files;
- edit files with your file-editing tool (e.g. Edit or apply_patch), not with Python, sed or
  heredocs; use a script only for bulk or computed changes;
- run simple commands, each in a separate call;
- if you need logic, write it as a single `python3 -c '...'` command.

## Sharing files with the user

`attachments` in your session workspace is shared with the user: files they send you are
there. They may be on another device and cannot open your other files. To show them a file,
such as a screenshot or a report, save or copy it there and mention it in your reply as
`attachments/<name>`, which they can click in Yolodesk. They see images and text there and
can download other files, including HTML. Use only letters, digits, `.`, `_` and `-` in the
name, no subdirectories or links, and at most 10 MB.

## Working with repositories

Other sessions may be working on this project at the same time, so the git checkouts in the
project's directories are shared: read code there, but do not edit files, commit or switch
branches there. Before you first change a repository, create your own worktree of it in a
subdirectory of the session workspace, starting from its local main branch (use absolute paths,
not ~):

    git -C <checkout> worktree add -b <short-topic>-<first 8 characters of the session ID> <worktree directory> main

Start every git command in a repository with `git -C <absolute directory>`; others are denied.

Edit, test and commit only in that worktree. It has no ignored files, such as `.env` or
`node_modules`. Directories outside git can be edited in place. Never delete the session
metadata file.

Merge into the shared checkout or push only when the user asks. First rebase your branch onto
the local main branch, resolving conflicts and rerunning tests in the worktree. Then, if the
shared checkout is clean and on its main branch, run only `git merge --ff-only` there. If main
has moved in the meantime, rebase again.

Don't cherry-pick in the shared checkout: a conflict would block other sessions. To merge only
some commits, create a new branch from the local main branch in your worktree, cherry-pick them
there, rerun the tests, and merge that branch with `git merge --ff-only` as above.
"""


def reset_workspace_files():
    """Discard any edits, so that every new session gets the current text."""
    for name, text in (("README.md", WORKSPACE_README), ("AGENTS.md", WORKSPACE_AGENTS)):
        try:
            _write_text_atomic(local_sessions.WORKSPACE_ROOT / name, text, mode=0o444)
        except OSError as exc:
            logging.warning("Could not write the workspace %s: %s", name, exc)


def add_workspace(metadata, identifier):
    """Name the session's own directory in its metadata. It holds the attachments, and worktrees
    of the project's repositories, whose checkouts are shared."""
    return {**metadata, "workspace": str(local_sessions.WORKSPACE_ROOT / identifier)}


def add_attachments_directory(identifier):
    """AGENTS.md tells sessions about it, so they can write there at once."""
    try:
        local_sessions.attachments_directory(identifier).mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        logging.warning("Could not create the attachments of session %s: %s", identifier, exc)


def workspace_instructions(workspace):
    return (
        f"Session workspace: {workspace}\n"
        f"Before running any other command, read {local_sessions.WORKSPACE_ROOT / 'AGENTS.md'}."
    )


def format_initial_prompt(prompt, metadata, identifier):
    parsed, encoded = validate_session_metadata(metadata)
    if not parsed:
        return prompt
    parts = [encoded]
    if prompt:
        parts.append(prompt)
    parts.append(f"Session metadata file: {local_sessions.session_metadata_path(identifier)}")
    # After the metadata file: prompt_title() cuts session names there.
    if parsed.get("workspace"):
        parts.append(workspace_instructions(parsed["workspace"]))
    return "\n\n".join(parts)


def add_parent_transcript(prompt, metadata, identifier):
    """Save the transcript of the session that the new one continues and name the file in the
    prompt, so that the new session need not search other sessions."""
    parent = (metadata or {}).get("continued_from")
    if parent is None:
        return prompt
    path = local_sessions.session_metadata_path(identifier).with_name(local_sessions.PARENT_TRANSCRIPT)
    try:
        parent_transcript.save_parent_transcript(parent, path)
    except (OSError, parent_transcript.TranscriptError) as exc:
        logging.warning("Could not save the transcript of the continued session: %s", exc)
        return f"{prompt}\n\nThe transcript of the earlier session could not be saved: {exc}. Find it yourself by its ID."
    return f"{prompt}\n\nTranscript of the earlier session, latest messages at the end: {path}"


def start_codex_session(cwd):
    response = ai_usage.codex_app_request("thread/start", {"cwd": cwd, "ephemeral": False})
    thread = response.get("thread") if isinstance(response, dict) else None
    thread_id = thread.get("id") if isinstance(thread, dict) else None
    if not isinstance(thread_id, str) or not re.fullmatch(local_sessions.UUID, thread_id, re.I):
        raise ValueError("Codex did not return a valid session ID.")
    return thread_id.lower()


ACP_TIMEOUT_SECONDS = 30


def start_antigravity_session(executable, cwd):
    """ID of a new, empty conversation. agy picks the ID itself, and only its ACP server tells it
    without running a prompt; `agy --conversation` then opens the conversation."""
    return new_antigravity_session(executable, cwd)["sessionId"]


def new_antigravity_session(executable, cwd):
    """The answer of agy's ACP server to session/new: the ID of an empty conversation and the models."""
    proc = subprocess.Popen([executable, "acp"], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
    watchdog = threading.Timer(ACP_TIMEOUT_SECONDS, proc.kill)
    watchdog.start()
    try:
        for request_id, method, params in (
            (1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}}),
            (2, "session/new", {"cwd": cwd, "mcpServers": []}),
        ):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            response = acp_response(proc.stdout, request_id)
        session_id = response.get("sessionId")
        if not isinstance(session_id, str) or not re.fullmatch(local_sessions.UUID, session_id, re.I):
            raise ValueError("Antigravity did not return a valid session ID.")
        proc.stdin.close()
        proc.wait()  # it may still be saving the conversation
        return {**response, "sessionId": session_id.lower()}
    except OSError as exc:
        raise ValueError(f"Antigravity did not start a session: {exc}") from exc
    finally:
        watchdog.cancel()
        proc.kill()
        proc.wait()
        proc.stdout.close()
        try:
            proc.stdin.close()
        except OSError:
            pass


def acp_response(stream, request_id):
    for line in stream:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or message.get("id") != request_id or "method" in message:
            continue
        error = message.get("error")
        if error is not None:
            reason = error.get("message") if isinstance(error, dict) else error
            raise ValueError(f"Antigravity did not start a session: {reason}")
        result = message.get("result")
        return result if isinstance(result, dict) else {}
    raise ValueError("Antigravity did not start a session: its ACP server stopped or took too long.")


def delete_antigravity_session(executable, identifier):
    try:
        subprocess.run([executable, "conversations", "clean", "--yes", identifier],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logging.warning("Could not delete the Antigravity session %s: %s", identifier, exc)


ANTIGRAVITY_MODELS_SECONDS = 60 * 60
ANTIGRAVITY_MODELS_RETRY_SECONDS = 5 * 60
_antigravity_models = {"next": 0.0, "models": []}


def list_antigravity_models(executable):
    """IDs of the models that the account can use, as `agy --model` takes them."""
    with tempfile.TemporaryDirectory(prefix=local_sessions.PING_DIR_PREFIX) as cwd:
        response = new_antigravity_session(executable, cwd)
    delete_antigravity_session(executable, response["sessionId"])  # agy saves even an empty one
    models = response.get("models")
    available = models.get("availableModels") if isinstance(models, dict) else None
    identifiers = [model.get("modelId") if isinstance(model, dict) else None
                   for model in (available if isinstance(available, list) else [])]
    if not identifiers or not all(isinstance(model, str) for model in identifiers):
        raise ValueError("its ACP server did not list any.")
    return identifiers


def runtime_models():
    """Models of the runtimes that list them. Without a list, for example when agy is signed
    out, Yolodesk guesses from the usage limits which models the plan offers."""
    executable = runtime_executable("antigravity")
    if not executable:
        return {}
    now = time.monotonic()
    if now >= _antigravity_models["next"]:
        try:
            models = list_antigravity_models(executable)
        except (OSError, ValueError) as exc:
            logging.warning("Could not list Antigravity models: %s", exc)
            models = []
        wait = ANTIGRAVITY_MODELS_SECONDS if models else ANTIGRAVITY_MODELS_RETRY_SECONDS
        _antigravity_models.update(models=models, next=now + wait)
    models = _antigravity_models["models"]
    return {"antigravity": models} if models else {}


COPILOT_AAP_HOOK = "yolodesk-aap.json"


def copilot_permission_args():
    """Yolodesk's AAP hook is copilot's approval gate, as approval_policy=never makes it Codex's.
    Without the hook installed, copilot keeps asking for each tool itself."""
    hook = local_sessions.copilot_root() / "hooks" / COPILOT_AAP_HOOK
    return ["--allow-all"] if hook.is_file() else []


PI_EXTENSION = Path(__file__).resolve().with_name("pi_yolodesk_extension.js")


# Local models with a llama-server each: label, address and the free memory (GB) to load it.
# pi_yolodesk_extension.js uses the same addresses.
LOCAL_SERVERS = {
    "maple": ("Maple", "http://127.0.0.1:8036", 6.5),
    "minicpm": ("MiniCPM5", "http://127.0.0.1:8037", 10.5),
}


def server_props(model):
    """The model server's properties, or None when it is down or still downloading or loading
    the model (HTTP 503). Asking does not wake a sleeping server."""
    try:
        with build_opener(ProxyHandler({})).open(LOCAL_SERVERS[model][1] + "/props", timeout=2) as response:
            data = json.load(response)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError) as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        return None


# The self-test model is part of the extension; the VM's "nope" boot step only turns it on.
NOPE_MARKER = Path("/run/yolodesk-nope")


def local_models():
    """Local models a session can use now; Yolodesk offers their agent presets."""
    if not shutil.which("pi") or not PI_EXTENSION.is_file():
        return []
    ready = {model: server_props(model) is not None for model in LOCAL_SERVERS}
    ready["nope"] = NOPE_MARKER.exists()
    return [model for model in ready if ready[model]]


def available_ram_gb():
    match = re.search(r"^MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M)
    return int(match[1]) / 2**20


def check_local_server(model):
    label, _, ram_gb = LOCAL_SERVERS[model]
    props = server_props(model)
    if props is None:
        raise ValueError(f"{label} is not ready: its server is down, or still downloading or loading the model.")
    # An idle server gives its memory back and loads the model again for the next prompt.
    if props.get("is_sleeping") and available_ram_gb() < ram_gb:
        raise ValueError(f"{label} needs {ram_gb:g} GB of free memory, but only "
                         f"{available_ram_gb():.1f} GB is available. Close other programs or give the VM more RAM.")


# A session's OpenRouter model: Pi's provider, then OpenRouter's own ID of the model.
OPENROUTER_MODEL_PATTERN = r"openrouter/~?[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:-]*"
OPENROUTER_REFRESH_SECONDS = 24 * 60 * 60
OPENROUTER_LIST_SECONDS = 60 * 60
_openrouter = {"stamp": None, "refreshed": 0.0, "listed": 0.0, "models": []}


def is_openrouter_model(model):
    return (isinstance(model, str) and len(model) <= 120
            and re.fullmatch(OPENROUTER_MODEL_PATTERN, model) is not None)


def list_openrouter_models():
    """IDs of the models Pi offers on OpenRouter; none without a key."""
    proc = subprocess.run(["pi", "--offline", "--no-extensions", "--list-models", "openrouter"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    rows = (line.split() for line in proc.stdout.splitlines())
    return [row[1] for row in rows
            if len(row) > 1 and row[0] == "openrouter" and is_openrouter_model(f"openrouter/{row[1]}")]


def openrouter_models():
    """The models for the preset form in Yolodesk. Sessions run Pi offline, so its list is
    updated here: once a day and whenever Pi's stored keys change."""
    try:
        stamp = (local_sessions.pi_root() / "auth.json").stat().st_mtime_ns
    except OSError:
        stamp = None
    if (ai_usage.OPENROUTER_OFF_MARKER.exists() or not shutil.which("pi")
            or stamp is None and not os.environ.get("OPENROUTER_API_KEY")):
        _openrouter.update(stamp=None, refreshed=0.0, listed=0.0, models=[])
        return []
    now = time.time()
    changed = stamp != _openrouter["stamp"]
    try:
        if changed or now - _openrouter["refreshed"] >= OPENROUTER_REFRESH_SECONDS:
            _openrouter.update(stamp=stamp, refreshed=now, listed=0.0)
            subprocess.run(["pi", "update", "--models"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=90, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logging.warning("Could not update Pi's model list: %s", exc)
    try:
        if now - _openrouter["listed"] >= OPENROUTER_LIST_SECONDS:
            _openrouter.update(models=list_openrouter_models(), listed=now)
    except (OSError, subprocess.SubprocessError) as exc:
        logging.warning("Could not list OpenRouter models: %s", exc)
    return _openrouter["models"]


def check_openrouter(model):
    """Pi takes --model as a pattern and would start a similar model instead of a missing one."""
    models = list_openrouter_models()
    if not models:
        raise ValueError("OpenRouter is not ready: Pi has no key for it. Add one in Accounts.")
    if model.removeprefix("openrouter/") not in models:
        raise ValueError(f"OpenRouter does not offer {model.removeprefix('openrouter/')} to this key. "
                         "Change the preset in Accounts.")


def pi_args(model=None, *, resume=False):
    """Pi never asks before running a tool: the extension is its only approval gate. Other
    extensions, MCP servers and the project's own Pi settings stay off."""
    if not PI_EXTENSION.is_file():
        raise ValueError("Yolodesk's Pi extension is missing on the agent.")
    if model == "nope":
        if not NOPE_MARKER.exists():
            raise ValueError("The self-test model is not installed on the agent.")
        selected = ["--model", "yolodesk-nope/nope"]
    elif not is_openrouter_model(model):
        model = model if model in LOCAL_SERVERS else "maple"
        check_local_server(model)
        selected = ["--model", "yolodesk-minicpm/minicpm" if model == "minicpm" else "yolodesk/maple"]
    elif ai_usage.OPENROUTER_OFF_MARKER.exists():
        raise ValueError("OpenRouter is turned off. Choose it in the VM settings and restart the VM.")
    elif resume:
        selected = []  # Pi returns to the session's last model.
    else:
        check_openrouter(model)
        selected = ["--model", model]
    return ["--no-extensions", "--extension", str(PI_EXTENSION), "--no-mcp", "--no-approve", "--offline",
            "--tools", "read,bash,edit,write", *selected]


def pi_prompt_args(prompt):
    # Pi reads an argument starting with @ as a file, even after --.
    return ["--", f" {prompt}" if prompt.startswith("@") else prompt]


RUNTIME_COMMANDS = {"codex": "codex", "claude": "claude", "antigravity": "agy", "copilot": "copilot",
                    "pi": "pi"}


def runtime_executable(runtime):
    executable = shutil.which(RUNTIME_COMMANDS[runtime])
    bundled = os.path.join(os.path.expanduser("~"), ".codex/packages/app-server-daemon/current/bin/codex")
    if runtime == "codex" and not executable and os.access(bundled, os.X_OK):
        executable = bundled
    return executable


def installed_runtimes():
    """Runtimes a session can be started with here; Yolodesk hides the agent presets of the others."""
    return [runtime for runtime in RUNTIME_COMMANDS if runtime_executable(runtime)]


def launch_session(job, add_files=lambda text, identifier: text):
    action, runtime, job_id = (job.get(key) for key in ("action", "runtime", "id"))
    if runtime not in RUNTIME_COMMANDS or not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise ValueError("Invalid session launch.")
    executable = runtime_executable(runtime)
    if not executable:
        raise ValueError(f"{RUNTIME_COMMANDS[runtime]} is unavailable on the agent.")
    sessions = local_sessions.collect()
    metadata_id = None
    metadata = None
    if action == "resume":
        identifier = job.get("session_id")
        if not isinstance(identifier, str) or not re.fullmatch(local_sessions.UUID, identifier):
            raise ValueError("Invalid session ID.")
        session = next((row for row in sessions if row["runtime"] == runtime
                        and row.get("session_id") == identifier), None)
        if session is None:
            raise ValueError("This session is no longer in the recent list.")
        if session.get("tmux_pane"):
            return launched_pane(session["tmux_pane"])
        if local_sessions.is_running(runtime, identifier):
            raise ValueError("This session is already running outside the Yolodesk tmux session.")
        # Always resume from ~ (like start); project directories are only metadata.
        cwd = os.path.abspath(os.path.expanduser("~"))
        if runtime == "pi":
            # Pi finds a session by its ID only from the directory it was started in.
            cwd = os.path.abspath(os.path.expanduser(session["cwd"]))
            if not os.path.isdir(cwd):
                raise ValueError("The directory of this session no longer exists.")
        try:
            trust_session_directory(runtime, cwd)
        except (OSError, ValueError) as exc:
            logging.warning("Could not pre-trust %s for %s: %s", cwd, runtime, exc)
        args = {
            "codex": ["resume", "--no-daemon", identifier],
            "claude": ["--resume", identifier],
            "antigravity": ["--conversation", identifier],
            "copilot": [*copilot_permission_args(), f"--resume={identifier}"],
            "pi": [*pi_args(local_sessions.read_session_metadata(identifier).get("model"), resume=True),
                   "--session", identifier] if runtime == "pi" else [],
        }[runtime]
        # A message typed into a closed session's view is its first prompt after reopening.
        prompt = job.get("prompt")
        if prompt not in (None, ""):
            if not isinstance(prompt, str) or len(prompt) > 8000 or "\0" in prompt:
                raise ValueError("Invalid initial prompt.")
            prompt = add_files(prompt, identifier)
            args.extend({
                "codex": ["--", prompt],
                "claude": ["--", prompt],
                "antigravity": [f"--prompt-interactive={prompt}"],
                "copilot": [f"--interactive={prompt}"],
                "pi": pi_prompt_args(prompt),
            }[runtime])
    elif action == "start":
        prompt = job.get("prompt")
        model = launch_model(job)
        if not isinstance(prompt, str) or len(prompt) > 8000 or "\0" in prompt:
            raise ValueError("Invalid initial prompt.")
        metadata, _ = validate_session_metadata(job.get("metadata"))
        if metadata and model is not None:
            metadata, _ = validate_session_metadata({**metadata, "model": model})
        cwd = os.path.abspath(os.path.expanduser("~"))
        new_id = None
        # Always name copilot and pi sessions: the ID on the command line maps the pane before
        # copilot has opened any file of the session, and pi needs a UUID.
        if runtime in ("copilot", "pi") or runtime == "claude" and metadata:
            new_id = str(uuid.uuid4())
        elif runtime == "codex" and metadata:
            new_id = start_codex_session(cwd)
        elif runtime == "antigravity" and metadata:
            new_id = start_antigravity_session(executable, cwd)
        prompt = add_files(prompt, new_id)
        if metadata:
            metadata = add_workspace(metadata, new_id)
            metadata_id = new_id
            add_attachments_directory(new_id)
            reset_workspace_files()
        prompt = format_initial_prompt(prompt, metadata, new_id)
        prompt = add_parent_transcript(prompt, metadata, new_id)
        try:
            trust_session_directory(runtime, cwd)
        except (OSError, ValueError) as exc:
            logging.warning("Could not pre-trust %s for %s: %s", cwd, runtime, exc)
        if runtime == "codex":
            args = ["resume", "--no-daemon", new_id] if new_id else ["--no-daemon"]
        elif runtime == "copilot":
            args = copilot_permission_args()
        elif runtime == "pi":
            args = pi_args(model)
        else:
            args = []
        if new_id and runtime != "codex":
            args.extend(["--conversation" if runtime == "antigravity" else "--session-id", new_id])
        if model is not None and runtime != "pi":
            args.extend(["--model", model])
        if prompt:
            if runtime == "antigravity":
                args.append(f"--prompt-interactive={prompt}")
            elif runtime == "copilot":
                args.append(f"--interactive={prompt}")
            elif runtime == "pi":
                args.extend(pi_prompt_args(prompt))
            else:
                args.extend(["--", prompt])
    else:
        raise ValueError("Invalid session launch action.")
    # Pass only fixed arguments and an encoded payload through the tmux parser.
    payload = base64.urlsafe_b64encode(json.dumps([cwd, [executable, *args]]).encode()).decode()
    command = (sys.executable, "-c", LAUNCHER, payload)
    options = ("-d", "-P", "-F", "#{pid}:#{pane_id}",
               "-n", f"{runtime}-{job_id[:8]}")
    if metadata_id:
        _write_text_atomic(
            local_sessions.session_metadata_path(metadata_id),
            json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        )
    try:
        if subprocess.run(["tmux", "-L", "persistent", "has-session", "-t", "=main"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0:
            pane = preview_tmux("new-window", "-t", "main:", *options, *command).strip()
        else:
            pane = preview_tmux("new-session", "-s", "main", *options, *command).strip()
        if not re.fullmatch(local_sessions.PANE_ADDRESS, pane):
            raise ValueError("tmux did not report the new pane.")
    except BaseException:
        if metadata_id:
            local_sessions.remove_attachments(metadata_id)
            try:
                local_sessions.remove_session_metadata(metadata_id)
            except OSError:
                pass
        raise
    result = {"pane": pane, "target": pane}
    if metadata_id:
        # The hub needs these for the first requests, sent before the next session report.
        result["session"] = {"session_id": metadata_id, "metadata": metadata}
    return result


def close_session(job):
    runtime, identifier, address = (job.get(key) for key in ("runtime", "session_id", "pane"))
    if (runtime not in local_sessions.SESSION_RUNTIMES or not isinstance(identifier, str)
            or not re.fullmatch(local_sessions.UUID, identifier) or not isinstance(address, str)
            or not re.fullmatch(local_sessions.PANE_ADDRESS, address)):
        raise ValueError("Invalid session close request.")
    identity = preview_tmux("display-message", "-p", "-t", local_sessions.tmux_target(address),
                            "#{pid}:#{pane_id} #{pane_dead} #{pane_in_mode} #{pane_tty}").strip()
    match = re.fullmatch(r"[0-9]+:(%[0-9]+) 0 0 /dev/(\S+)", identity)
    pane = local_sessions.find_session_pane(runtime, identifier, address)
    if not match or not identity.startswith(f"{address} ") or pane is None:
        raise ValueError("This session is no longer accepting input in the selected pane.")
    groups = subprocess.check_output(["ps", "-p", str(pane.pid), "-o", "pgid=,tpgid=,tty="],
                                     text=True, timeout=5).split()
    if len(groups) != 3 or groups[0] != groups[1] or int(groups[0]) <= 0 or groups[2] != match[2]:
        raise ValueError("Bring the session to the foreground before closing it.")
    # SIGTERM works regardless of a typed draft or open dialog, and every supported CLI
    # keeps its conversation resumable after it. Ctrl-D only exits from an empty prompt
    # and needs a second press in Claude Code and Antigravity.
    try:
        os.killpg(int(groups[0]), signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        time.sleep(0.25)
        if local_sessions.find_session_pane(runtime, identifier, address) is None:
            return {"closed": True}
    raise ValueError("The session did not exit after SIGTERM.")


def report_launched_session(endpoint, credentials, job, result):
    opener = build_opener(NoRedirect())
    try:
        until = time.monotonic() + 15
        while time.monotonic() < until:
            if launched_pane(result["pane"]) != result:
                return
            row = local_sessions.session_at_pane(job["runtime"], result["pane"])
            if row and launched_pane(result["pane"]) == result:
                metadata, _ = validate_session_metadata(job.get("metadata"))
                model = launch_model(job)
                identifier = row.get("session_id")
                if job.get("action") == "start" and (metadata or model) and identifier:
                    if model is not None:
                        save_launch_model(identifier, model)
                    meta = local_sessions.read_session_metadata(identifier)
                    row = {**row, "metadata": meta, "name": local_sessions.metadata_title(meta) or row.get("name", "")}
                request_json(opener, endpoint, credentials, {"id": job["id"], "session": row},
                             method="POST")
                return
            time.sleep(1)
    except (OSError, ValueError, subprocess.SubprocessError, sqlite3.Error):
        logging.debug("Could not publish metadata for the new session", exc_info=True)


def delete_recent_session(job):
    runtime, identifier = job.get("runtime"), job.get("session_id")
    if (runtime not in local_sessions.SESSION_RUNTIMES or not isinstance(identifier, str)
            or not re.fullmatch(local_sessions.UUID, identifier)):
        raise ValueError("Invalid session deletion request.")
    if local_sessions.is_running(runtime, identifier):
        raise ValueError("Close the running session before deleting it.")
    existing = local_sessions.read_session_metadata(identifier)
    if existing.get("hidden") is True:
        return {"removed": True}
    metadata, _ = validate_session_metadata({**existing, "hidden": True})
    _write_text_atomic(
        local_sessions.session_metadata_path(identifier),
        json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
    )
    local_sessions.remove_attachments(identifier)
    return {"removed": True}


def delete_recent_sessions(job):
    sessions = job.get("sessions")
    if not isinstance(sessions, list):
        raise ValueError("Invalid session deletion request.")
    removed = []
    for item in sessions:
        try:
            delete_recent_session(item if isinstance(item, dict) else {})
        except (ValueError, OSError):
            logging.warning("Could not delete session %s", item, exc_info=True)
            continue
        removed.append({"runtime": item["runtime"], "session_id": item["session_id"]})
    return {"removed": removed}


def work_session_launches(base_url, credentials):
    opener = build_opener(NoRedirect())
    endpoint = base_url + "/api/agent/v1/sessions/launch"
    while True:
        try:
            job = request_json(opener, endpoint, credentials, {}, method="POST", timeout=30)["job"]
            if job is None:
                continue
            try:
                if job["action"] == "delete_recent":
                    result = delete_recent_session(job)
                elif job["action"] == "delete_recent_many":
                    result = delete_recent_sessions(job)
                elif job["action"] == "close":
                    result = close_session(job)
                else:
                    result = launch_session(job, partial(add_message_files, base_url, credentials))
            except ValueError as exc:
                result = {"error": str(exc)}
            except (OSError, RuntimeError, subprocess.SubprocessError, sqlite3.Error):
                result = {"error": {
                    "delete_recent": "Could not delete the saved session.",
                    "delete_recent_many": "Could not delete the saved sessions.",
                    "close": "Could not close the session.",
                }.get(job["action"], "Could not start the CLI in tmux.")}
                logging.exception("Session action failed")
            request_json(opener, endpoint, credentials, {"id": job["id"], **result}, method="POST")
            if job["action"] == "start" and "target" in result:
                threading.Thread(target=report_launched_session,
                                 args=(endpoint, credentials, job,
                                       {key: result[key] for key in ("pane", "target")}),
                                 daemon=True).start()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            time.sleep(5)



_unmatched_ping_models = set()


def _agy_needs_ping(usage, model):
    """Whether the agy quota `model` draws on has an unstarted window to start."""
    if usage.error:
        return False
    groups = ai_usage.groups_for_model(usage.groups, model)
    if groups:
        _unmatched_ping_models.discard(model)
    elif model not in _unmatched_ping_models:
        _unmatched_ping_models.add(model)
        logging.warning("Ping skipped: no agy quota covers %s (agy lists: %s)", model,
                        ", ".join(m for group in usage.groups for m in group.models) or "no models")
    windows = [w for group in groups for w in group.windows
               if w.duration in (ai_usage.FIVE_HOURS, ai_usage.ONE_WEEK)]
    if any(w.used is not None and w.used >= 99 for w in windows):
        return False
    return any(not w.disabled and w.used == 0 for w in windows)


def ping_agent(runtime, model):
    binary = review_python._find_bin(runtime)
    if not binary:
        logging.warning("Ping skipped: %s CLI not found", runtime)
        return False
    if runtime == "claude":
        cmd = [
            binary, "--print", "--safe-mode", "--tools", "", "--strict-mcp-config",
            "--disable-slash-commands", "--no-session-persistence",
            "--model", model, "--effort", "low", "Reply with ok.",
        ]
    else:
        cmd = [
            binary, "--sandbox", "--disable-slash-commands",
            "--settings", '{"agentMode":"","toolPermission":"strict","allowNonWorkspaceAccess":false}',
            "--model", model, "--output-format", "json", "--print", "Reply with ok.",
        ]
    with tempfile.TemporaryDirectory(prefix="yolodesk-ping-") as run_dir:
        proc = subprocess.run(
            cmd, cwd=run_dir, stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=45,
        )
    if runtime == "agy":
        try:
            conv_id = json.loads(proc.stdout).get("conversation_id")
        except (ValueError, AttributeError):
            conv_id = None
        if isinstance(conv_id, str) and re.fullmatch(local_sessions.UUID, conv_id, re.I):
            delete_antigravity_session(binary, conv_id)
    if proc.returncode != 0:
        logging.warning("Ping %s (%s) failed: %s", runtime, model, (proc.stderr or proc.stdout).strip()[:200])
        return False
    return True


def run_usage_ping():
    agy_usage = ai_usage.fetch_agy()
    for name, (runtime, model) in PING_TARGETS.items():
        if runtime == "agy" and not _agy_needs_ping(agy_usage, model):
            continue
        try:
            if ping_agent(runtime, model):
                logging.info("Pinged %s (%s)", name, model)
        except (OSError, subprocess.SubprocessError) as exc:
            logging.warning("Ping %s failed: %s", name, exc)


def cleanup_hidden_sessions():
    hidden = sorted(local_sessions.hidden_session_ids())
    if not hidden:
        return
    found = local_sessions.find_session_runtimes(hidden)
    agy_bin = review_python._find_bin("agy")
    codex_bin = review_python._find_bin("codex") or ai_usage.bundled_codex()
    removed = 0
    for sid in hidden:
        if any(local_sessions.is_running(rt, sid) for rt in local_sessions.SESSION_RUNTIMES):
            continue
        try:
            if sid in found["antigravity"]:
                if not agy_bin:
                    raise RuntimeError("agy CLI not found")
                subprocess.run(
                    [agy_bin, "conversations", "clean", "--yes", sid],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=True,
                )
            if sid in found["codex"]:
                if not codex_bin:
                    raise RuntimeError("codex CLI not found")
                subprocess.run(
                    [codex_bin, "delete", "--force", sid],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=True,
                )
            for jsonl_path in found["pi"].get(sid, ()):
                jsonl_path.unlink(missing_ok=True)
            for jsonl_path in found["claude"].get(sid, ()):
                jsonl_path.unlink(missing_ok=True)
                sidecar = jsonl_path.with_suffix("")
                if sidecar.is_dir() and not sidecar.is_symlink():
                    shutil.rmtree(sidecar)
            # Copilot CLI has no delete command; a session is its own directory.
            copilot_dir = found["copilot"].get(sid)
            if copilot_dir is not None and copilot_dir.is_dir() and not copilot_dir.is_symlink():
                shutil.rmtree(copilot_dir)
            local_sessions.remove_session_metadata(sid)
            removed += 1
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logging.warning("Could not clean up hidden session %s: %s", sid, exc)
    if removed:
        logging.info("Cleaned up %d hidden session(s)", removed)


def run_every(interval, fn, *, initial_delay=None):
    time.sleep(interval if initial_delay is None else initial_delay)
    while True:
        try:
            fn()
        except Exception:
            logging.exception("Maintenance task %s failed", fn.__name__)
        time.sleep(interval)


@dataclass
class PreviewWindow:
    mode: str
    width: str
    height: str
    was_manual: bool
    deadline: float


class PreviewWindowSizes:
    def __init__(self):
        self.windows = {}
        self.lock = threading.Lock()
        self.stopping = threading.Event()

    def renew(self, server, window, width, height, effective_mode):
        key = (server, window)
        with self.lock:
            if self.stopping.is_set():
                raise ValueError("Terminal previews are shutting down")
            lease = self.windows.get(key)
            first_frame = lease is None
            if first_frame:
                mode = preview_tmux("show-options", "-wqv", "-t", window, "window-size").strip()
                lease = PreviewWindow(mode, width, height, effective_mode == "manual", 0.0)
                self.windows[key] = lease
            lease.deadline = time.monotonic() + PREVIEW_IDLE_SECONDS
            if first_frame or (width, height) != PREVIEW_SIZE or effective_mode != "manual":
                preview_tmux("resize-window", "-t", window, "-x", PREVIEW_SIZE[0], "-y", PREVIEW_SIZE[1])
                return True
        return False

    def restore_expired(self, *, all_windows=False):
        with self.lock:
            for (server, window), lease in list(self.windows.items()):
                if not all_windows and time.monotonic() < lease.deadline:
                    continue
                try:
                    windows = preview_tmux("list-windows", "-a", "-F", "#{pid} #{window_id}")
                    if f"{server} {window}" in windows.splitlines():
                        options = ("set-option", "-w", "-t", window, "window-size", lease.mode)
                        if not lease.mode:
                            options = ("set-option", "-wu", "-t", window, "window-size")
                        if lease.was_manual:
                            preview_tmux("resize-window", "-t", window, "-x", lease.width, "-y",
                                         lease.height, ";", *options)
                        else:
                            preview_tmux(*options)
                except subprocess.CalledProcessError as exc:
                    if "no server running" not in exc.stderr and "No such file or directory" not in exc.stderr:
                        logging.warning("Could not restore tmux size for %s: %s", window, exc.stderr.strip())
                        continue
                except (OSError, subprocess.TimeoutExpired):
                    logging.warning("Could not restore tmux size for %s", window)
                    continue
                del self.windows[(server, window)]

    def watch(self):
        while not self.stopping.wait(1):
            self.restore_expired()

    def close(self):
        self.stopping.set()
        self.restore_expired(all_windows=True)


def send_tmux_text(target, text):
    commands = []
    for index, line in enumerate(text.split("\n")):
        if index:
            commands.append(["send-keys", "-t", target, "M-Enter"])
        if line:
            # Hex bytes keep literal text out of tmux's command parser.
            commands.append(["send-keys", "-H", "-t", target, *(f"{byte:02x}" for byte in line.encode("utf-8"))])
    batch = []
    size = 0
    for command in commands:
        command_size = sum(len(arg) + 1 for arg in command)
        # Stay below tmux's command message limit even for many short lines.
        if batch and size + command_size + 2 > 14_000:
            preview_tmux(*batch)
            batch = []
            size = 0
        if batch:
            batch.append(";")
            size += 2
        batch.extend(command)
        size += command_size
    if batch:
        preview_tmux(*batch)
        # An immediate Enter can be grouped into a paste by Codex.
        time.sleep(0.5)
    preview_tmux("send-keys", "-t", target, "Enter")


def capture_tmux_pane(pane, sizes, *, text=None, key=None, expected_target=None,
                      add_files=lambda text, identifier: text):
    target = active_tmux_target(pane)
    identity = preview_tmux(
        "display-message", "-p", "-t", target,
        "#{pid} #{window_id} #{pane_id} #{pane_dead} #{window_width} #{window_height} #{window-size} #{pane_in_mode}",
    )
    match = re.fullmatch(r"(\d+) (@\d+) (%\d+) 0 (\d+) (\d+) (largest|smallest|manual|latest) (\d+)",
                         identity.strip())
    if not match:
        raise ValueError("The tmux pane is no longer active")
    server, window, target, width, height, mode, pane_in_mode = match.groups()
    target_id = f"{server}:{target}"
    if (expected_target is not None or text is not None or key is not None) and expected_target != target_id:
        raise ValueError("The tmux pane is no longer accepting input")
    if key is not None and (key not in ("Escape", "Up", "Down", "Left", "Right", "BSpace", "TabOnly")
                            or text is not None):
        raise ValueError("Unsupported terminal key")
    identifier = local_sessions.session_id_at_pane(pane)
    if text is not None:
        if pane_in_mode != "0":
            raise ValueError("The tmux pane is no longer accepting input")
        if not isinstance(text, str) or len(text) > 1024 or re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029]", text):
            raise ValueError("Invalid terminal input")
        text = add_files(text, identifier)
    if sizes.renew(server, window, width, height, mode):
        # Let interactive applications react to the resize before taking a snapshot.
        time.sleep(0.15)
    if key is not None:
        # One Shift+Backspace in the preview erases a chunk rather than a single character.
        repeat = ["-N", "16"] if key == "BSpace" else []
        # TabOnly is the preview's plain Tab button; Enter is sent as empty text.
        preview_tmux("send-keys", "-t", target, *repeat, "Tab" if key == "TabOnly" else key)
    elif text is not None:
        send_tmux_text(target, text)
    if text is not None or key is not None:
        time.sleep(0.15)
    output = preview_tmux(
        "display-message", "-p", "-t", target, "#{pane_width} #{pane_height} #{pane_dead}", ";",
        "capture-pane", "-p", "-e", "-N", "-t", target,
    )
    dimensions, _, screen = output.partition("\n")
    cols, rows, dead = map(int, dimensions.split())
    if dead or not (1 <= cols <= 1000 and 1 <= rows <= 1000 and cols * rows <= 100000):
        raise ValueError("Invalid tmux pane dimensions")
    frame = {"cols": cols, "rows": rows, "screen": screen, "target": target_id}
    if identifier:
        frame["attachments"] = {"session_id": identifier, "files": list_attachments(identifier)}
    return frame


def work_tmux_previews(base_url, credentials, sizes):
    opener = build_opener(NoRedirect())
    endpoint = base_url + "/api/agent/v1/tmux/preview"
    while True:
        try:
            job = request_json(opener, endpoint, credentials, {}, method="POST", timeout=30)["job"]
            if job is None:
                continue
            job_id = job["id"]
            if not re.fullmatch(r"[0-9a-f]{32}", job_id):
                raise ValueError("Invalid terminal preview job ID")
            try:
                result = {"id": job_id, **capture_tmux_pane(
                    job["pane"], sizes, text=job.get("text"), key=job.get("key"),
                    expected_target=job.get("target"),
                    add_files=partial(add_message_files, base_url, credentials),
                )}
                if len(json.dumps(result)) > 256 * 1024:
                    raise ValueError("Terminal preview exceeds the payload limit")
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else ""
                logging.warning("Tmux preview failed for pane %s: %s%s", job.get("pane"),
                                f"{type(exc).__name__}: {exc}", f" ({detail})" if detail else "")
                result = {"id": job_id, "failed": True}
                if isinstance(exc, FileError):
                    result["not_sent"] = str(exc)
            request_json(opener, endpoint, credentials, result, method="POST")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            time.sleep(5)


def stop_tmux_share(process):
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def work_tmux_shares(base_url, credentials):
    opener = build_opener(NoRedirect())
    endpoint = base_url + "/api/agent/v1/tmux"
    while True:
        try:
            job = request_json(opener, endpoint, credentials, {}, method="POST", timeout=30)["job"]
            if job is None:
                continue
            job_id = job["id"]
            if not re.fullmatch(r"[0-9a-f]{32}", job_id):
                raise ValueError("Invalid terminal job ID")
            process = None
            try:
                try:
                    process, result = start_tmux_share(job["pane"], job.get("target"))
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                    logging.warning("Could not start tmux share")
                    result = {"failed": True}
                request_json(opener, endpoint, credentials, {"id": job_id, **result}, method="POST")
                if process is not None:
                    until = time.monotonic() + SHARE_SECONDS
                    while process.poll() is None and time.monotonic() < until:
                        time.sleep(2)
                        status = request_json(opener, endpoint, credentials,
                                              {"id": job_id, "check": True}, method="POST")
                        if not status["keep"]:
                            break
                    stop_tmux_share(process)
                    request_json(opener, endpoint, credentials, {"id": job_id, "closed": True}, method="POST")
            finally:
                if process is not None:
                    stop_tmux_share(process)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            time.sleep(10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Collect and send one snapshot")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    base_url = os.environ.get("YOLODESK_URL", "").rstrip("/")
    url = urlsplit(base_url)
    if (
        not url.hostname or url.username is not None or url.query or url.fragment
        or not (url.scheme == "https" or (
            url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost", "10.0.2.2"}
        ))
    ):
        parser.error("Set YOLODESK_URL to an HTTPS URL (HTTP is allowed for loopback)")
    # Keep upload credentials out of the provider CLI environments.
    user = os.environ.pop("YOLODESK_USER", "")
    password = os.environ.pop("YOLODESK_PASSWORD", "")
    if user and password and ":" not in user:
        basic = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        credentials = {"Authorization": f"Basic {basic}"}
    elif not user and not password and url.scheme == "http":
        credentials = {}
    else:
        parser.error("Set both YOLODESK_USER and YOLODESK_PASSWORD for Basic Auth")
    endpoint = base_url + "/api/agent/v1/report"
    opener = build_opener(NoRedirect())

    if args.once:
        try:
            request_json(opener, endpoint, credentials, build_report(collect_usage()))
        except (OSError, ValueError, KeyError) as exc:
            logging.error("Agent report failed: %s", exc)
            return 1
        return 0

    threading.Thread(
        target=work_reviews, args=(base_url, credentials), name="review-jobs", daemon=True,
    ).start()
    threading.Thread(
        target=work_yscript, args=(base_url, credentials), name="yscript", daemon=True,
    ).start()
    threading.Thread(
        target=work_tmux_shares, args=(base_url, credentials), name="tmux-shares", daemon=True,
    ).start()
    preview_sizes = PreviewWindowSizes()

    def stop_agent(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop_agent)
    threading.Thread(
        target=preview_sizes.watch, name="tmux-preview-expiry", daemon=True,
    ).start()
    threading.Thread(
        target=work_tmux_previews, args=(base_url, credentials, preview_sizes),
        name="tmux-previews", daemon=True,
    ).start()
    threading.Thread(
        target=work_attachments, args=(base_url, credentials), name="attachments", daemon=True,
    ).start()
    threading.Thread(
        target=work_session_launches, args=(base_url, credentials), name="session-launches", daemon=True,
    ).start()
    threading.Thread(
        target=run_every, args=(PING_INTERVAL, run_usage_ping),
        name="usage-pings", daemon=True,
    ).start()
    threading.Thread(
        target=run_every, args=(CLEANUP_INTERVAL, cleanup_hidden_sessions),
        kwargs={"initial_delay": CLEANUP_INITIAL_DELAY},
        name="hidden-cleanup", daemon=True,
    ).start()
    usage = None
    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            # Provider CLIs can take a minute; sessions are reported meanwhile.
            pending = worker.submit(collect_usage)
            tick = time.monotonic()
            while True:
                if pending.done():
                    try:
                        usage = pending.result()
                    except (OSError, ValueError, KeyError) as exc:
                        logging.warning("Usage collection failed: %s", exc)
                    pending = worker.submit(collect_usage)
                try:
                    request_json(opener, endpoint, credentials, build_report(usage))
                except (OSError, ValueError, KeyError) as exc:
                    logging.warning("Agent report failed: %s", exc)
                tick += INTERVAL
                time.sleep(max(0, tick - time.monotonic()))
        finally:
            preview_sizes.close()


if __name__ == "__main__":
    sys.exit(main())
