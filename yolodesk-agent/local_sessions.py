"""Collect metadata for recent local sessions without uploading transcripts."""

from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from urllib.parse import unquote, urlsplit


RECENT_LIMIT = 30
REVIEW_DIR_PREFIX = "yolodesk-review-"
PING_DIR_PREFIX = "yolodesk-ping-"
INTERNAL_DIR_PREFIXES = (REVIEW_DIR_PREFIX, PING_DIR_PREFIX)
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
RUNTIMES = {"codex": "codex", "claude": "claude", "claude-code": "claude", "agy": "antigravity",
            "copilot": "copilot", "pi": "pi"}
SESSION_RUNTIMES = ("codex", "claude", "antigravity", "copilot", "pi")


def is_review_path(path):
    return isinstance(path, str) and bool(path) and any(
        part.startswith(INTERNAL_DIR_PREFIXES) for part in Path(path).parts
    )


# A pane address is "<tmux server pid>:%<pane id>". Pane IDs never change while the server
# runs, unlike window indexes, which tmux renumbers and reuses.
PANE_ADDRESS = r"[0-9]{1,10}:%[0-9]{1,10}"


@dataclass(frozen=True)
class Pane:
    address: str
    pid: int


def tmux_target(address):
    if not isinstance(address, str) or not re.fullmatch(PANE_ADDRESS, address):
        raise ValueError("Invalid tmux pane")
    return address.split(":", 1)[1]


def run_listing(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, errors="replace",
                              check=True, timeout=3).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def executable_name(pid):
    """The process's program file name. Copilot's native binary renames its main thread,
    so ps shows its comm as "MainThread" rather than "copilot"."""
    try:
        return Path(os.readlink(f"/proc/{pid}/exe")).name
    except (OSError, ValueError):
        return ""


def tmux_panes():
    fields = "#{pid}:#{pane_id}\t#{pane_tty}\t#{pane_dead}"
    panes = {}
    for line in run_listing(["tmux", "-L", "persistent", "list-panes", "-s", "-t", "=main", "-F", fields]):
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        address, tty, dead = parts
        if dead == "0" and tty.startswith("/dev/"):
            panes[tty.removeprefix("/dev/")] = address
    if not panes:
        return {}
    processes = {}
    for line in run_listing(["ps", "-e", "-o", "pid=,tty=,comm="]):
        fields = line.split(None, 2)
        if len(fields) != 3:
            continue
        pid, tty, command = fields
        if tty not in panes:
            continue
        runtime = RUNTIMES.get(command) or RUNTIMES.get(executable_name(pid))
        if runtime:
            processes.setdefault(runtime, []).append(Pane(panes[tty], int(pid)))
    return processes


def open_paths(pid):
    try:
        descriptors = list((Path("/proc") / str(pid) / "fd").iterdir())
    except OSError:
        return
    for fd in descriptors:
        try:
            yield Path(os.readlink(fd))
        except OSError:
            continue


def live_session(directory, pane):
    """Record a CLI process wrote about its session as <pid>.json; {} when stale or missing."""
    try:
        data = json.loads((directory / f"{pane.pid}.json").read_text())
        if data.get("pid") != pane.pid:
            return {}
        if data.get("procStart") is not None:
            stat = (Path("/proc") / str(pane.pid) / "stat").read_text()
            if str(data["procStart"]) != stat.rsplit(") ", 1)[1].split()[19]:
                return {}
        return data
    except (OSError, ValueError, AttributeError, IndexError):
        return {}


def claude_live_id(root, pane):
    return live_session(root / "sessions", pane).get("sessionId")


def pi_live(pane):
    """What pi_yolodesk_extension.js wrote: sessionId and cwd."""
    return live_session(state_dir() / "pi-live", pane)


def pi_live_id(root, pane):
    return pi_live(pane).get("sessionId")


def antigravity_live_id(root, pane):
    directory = root / "antigravity-cli" / "presence"
    ids = {path.stem for path in open_paths(pane.pid)
           if path.parent == directory and path.suffix == ".lock" and re.fullmatch(UUID, path.stem)}
    if len(ids) == 1:
        return ids.pop()
    return None


def codex_live_id(root, pane):
    ids = {path.stem for path in open_paths(pane.pid)
           if path.parent == root / "thread-writer-locks" and path.suffix == ".lock"
           and re.fullmatch(UUID, path.stem)}
    if len(ids) == 1:
        return ids.pop()

    return None


def copilot_cmdline_id(pid):
    """Session ID Yolodesk put on a copilot command line (--session-id or --resume)."""
    try:
        argv = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    for index, raw in enumerate(argv):
        arg = raw.decode("utf-8", "replace")
        if arg == "--":
            break
        for flag in ("--session-id", "--resume", "-r"):
            if arg == flag and index + 1 < len(argv):
                value = argv[index + 1].decode("utf-8", "replace")
            elif arg.startswith(flag + "="):
                value = arg[len(flag) + 1:]
            else:
                continue
            if re.fullmatch(UUID, value, re.I):
                return value.lower()
    return None


def copilot_live_id(root, pane):
    """A running copilot keeps files of its session directory open; fall back to its arguments."""
    directory = root / "session-state"
    ids = set()
    for path in open_paths(pane.pid):
        try:
            relative = path.relative_to(directory)
        except ValueError:
            continue
        if relative.parts and re.fullmatch(UUID, relative.parts[0], re.I):
            ids.add(relative.parts[0].lower())
    if len(ids) == 1:
        return ids.pop()
    return copilot_cmdline_id(pane.pid) if not ids else None


LIVE_IDS = {"codex": codex_live_id, "claude": claude_live_id, "antigravity": antigravity_live_id,
            "copilot": copilot_live_id, "pi": pi_live_id}


def pane_addresses(panes, identify):
    addresses = {}
    # Prefer the oldest pane when a session is visible in more than one.
    for pane in sorted(panes, key=lambda p: int(p.address.rpartition("%")[2])):
        identifier = identify(pane)
        if isinstance(identifier, str) and re.fullmatch(UUID, identifier, re.I):
            addresses.setdefault(identifier.lower(), pane.address)
    return addresses


def shorten_home(path):
    path = path or ""
    home = str(Path.home())
    if path == home:
        return "~"
    prefix = home.rstrip("/") + "/"
    if path.startswith(prefix):
        return "~/" + path[len(prefix):]
    return path


def state_dir():
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "yolodesk-agent"


# Each session has its own directory here, named after its ID, with its metadata and worktrees.
WORKSPACE_ROOT = Path.home() / "yolo"
METADATA_FILE = "ysession.json"
ATTACHMENTS = "attachments"
# Copy of the transcript of the session that this one continues; see parent_transcript.py.
PARENT_TRANSCRIPT = "parent-session.md"
# Stands for the ID in the first prompt of an Antigravity session, which has no ID yet.
SESSION_ID_PLACEHOLDER = "<Conversation ID>"


def session_metadata_path(identifier):
    if not isinstance(identifier, str) or not re.fullmatch(UUID, identifier, re.I):
        raise ValueError("Invalid session ID.")
    return WORKSPACE_ROOT / identifier.lower() / METADATA_FILE


def remove_session_metadata(identifier):
    """Remove the metadata file, and the session's directory unless it holds anything else."""
    path = session_metadata_path(identifier)
    path.unlink(missing_ok=True)
    path.with_name(PARENT_TRANSCRIPT).unlink(missing_ok=True)
    for directory in (path.parent / ATTACHMENTS, path.parent):
        try:
            directory.rmdir()
        except OSError:
            pass


def attachments_directory(identifier):
    """Files that the session shares with the user."""
    return session_metadata_path(identifier).parent / ATTACHMENTS


def remove_attachments(identifier):
    shutil.rmtree(attachments_directory(identifier), ignore_errors=True)


def read_session_metadata(identifier):
    try:
        path = session_metadata_path(identifier)
    except ValueError:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    # Antigravity saves the file itself and may copy the placeholder literally.
    if isinstance(data.get("workspace"), str):
        data["workspace"] = data["workspace"].replace(SESSION_ID_PLACEHOLDER, identifier.lower())
    try:
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)
        encoded.encode("utf-8")
    except (TypeError, ValueError):
        return {}
    return data if len(encoded) <= 4000 else {}


def metadata_title(metadata):
    if isinstance(metadata, dict):
        title = metadata.get("title")
        if isinstance(title, str):
            cleaned = " ".join(title.split())[:240]
            if cleaned:
                return cleaned
    return ""


def session(runtime, cwd, name, updated_at, status="", tmux_pane=None, *,
            identifier=None, directories=None, metadata=None):
    meta = {}
    if isinstance(identifier, str) and re.fullmatch(UUID, identifier, re.I):
        meta.update(read_session_metadata(identifier))
    if isinstance(metadata, dict):
        meta.update(metadata)
    row = {
        "runtime": runtime,
        "cwd": (cwd or "")[:4096],
        "name": metadata_title(meta) or (name or "")[:240],
        "status": status[:80],
        "updated_at": updated_at,
        "metadata": meta,
    }
    if tmux_pane is not None:
        row["tmux_pane"] = tmux_pane
    if isinstance(identifier, str) and re.fullmatch(UUID, identifier, re.I):
        row["session_id"] = identifier.lower()
    if directories:
        row["directories"] = directories[:16]
    return row


def is_hidden_metadata(metadata):
    return isinstance(metadata, dict) and metadata.get("hidden") is True


def hidden_session_ids():
    identifiers = (path.parent.name for path in WORKSPACE_ROOT.glob(f"*/{METADATA_FILE}"))
    return {identifier for identifier in identifiers if is_hidden_metadata(read_session_metadata(identifier))}


def session_order(id_column, activity_column, title, addresses, *, extra_limit=0):
    placeholders = ", ".join("?" for _ in addresses)
    active = f"{id_column} IN ({placeholders})"
    return (
        f"AND ({active} OR lower(trim(coalesce({title}, ''), char(9,10,11,12,13,32))) "
        f"NOT IN ('', 'untitled')) ORDER BY {active} DESC, {activity_column} DESC LIMIT ?",
        (*addresses, *addresses, len(addresses) + RECENT_LIMIT + extra_limit),
    )


def reverse_rollout_lines(stream, position):
    remainder = b""
    while position:
        size = min(position, 256 * 1024)
        position -= size
        stream.seek(position)
        lines = (stream.read(size) + remainder).split(b"\n")
        remainder = lines[0]
        yield from reversed(lines[1:])
    if remainder:
        yield remainder


CODEX_ACTIVITY_CACHE = OrderedDict()


def codex_rollout_event(line):
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None, None
    payload = record.get("payload") if isinstance(record, dict) else None
    if not isinstance(payload, dict):
        return None, None
    event = payload.get("type")
    if record.get("type") == "event_msg":
        if event in ("task_started", "turn_started"):
            return "working", None
        if event in ("task_complete", "turn_complete", "turn_aborted"):
            return "ready", None
    elif record.get("type") == "response_item":
        call_id = payload.get("call_id")
        call_id = call_id if isinstance(call_id, str) and call_id else None
        if event == "function_call" and payload.get("name") == "request_user_input":
            return "waiting_for_input", call_id
        if event == "function_call_output" and call_id:
            return "answered", call_id
    return None, None


def initial_codex_activity(stream, size):
    lines = reverse_rollout_lines(stream, size)
    # The first fragment is empty after a newline, or a record still being written.
    offset = size - len(next(lines, b""))
    answered_calls = set()
    for line in lines:
        event, call_id = codex_rollout_event(line)
        if event == "answered":
            answered_calls.add(call_id)
        elif event == "waiting_for_input" and call_id in answered_calls:
            return offset, "working", None
        elif event:
            return offset, event, call_id
    return offset, None, None


def codex_activity(rollout):
    if not rollout:
        return None
    path = Path(rollout)
    if not path.is_absolute() or path.suffix != ".jsonl":
        return None
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            identity = stat.st_dev, stat.st_ino
            snapshot = stat.st_size, stat.st_mtime_ns
            cached = CODEX_ACTIVITY_CACHE.pop(path, None)
            if cached and cached[0] == identity and (
                snapshot == cached[1] or stat.st_size > cached[1][0]
            ):
                _, previous_snapshot, offset, activity, waiting_call = cached
                if snapshot != previous_snapshot:
                    stream.seek(offset)
                    while offset < stat.st_size:
                        line = stream.readline(stat.st_size - offset)
                        if not line.endswith(b"\n"):
                            break
                        offset += len(line)
                        event, call_id = codex_rollout_event(line)
                        if event == "answered":
                            if call_id == waiting_call:
                                activity, waiting_call = "working", None
                        elif event:
                            activity, waiting_call = event, call_id
            else:
                offset, activity, waiting_call = initial_codex_activity(stream, stat.st_size)
            CODEX_ACTIVITY_CACHE[path] = identity, snapshot, offset, activity, waiting_call
            if len(CODEX_ACTIVITY_CACHE) > 128:
                CODEX_ACTIVITY_CACHE.popitem(last=False)
            return activity
    except OSError:
        return None


def pane_waiting_for_approval(pane):
    try:
        target = tmux_target(pane)
    except ValueError:
        return False
    lines = [
        line.strip()
        for line in run_listing(["tmux", "-L", "persistent", "capture-pane", "-p", "-t", target])
        if line.strip()
    ][-20:]
    if not lines:
        return False
    if not any(
        re.search(r"↑/↓\s+Navigate|esc\s+to\s+cancel|press\s+enter\s+to\s+confirm|tab\s+to\s+amend", line, re.I)
        for line in lines[-4:]
    ):
        return False
    has_choice = any(re.match(r"^[>›❯]?\s*1\.\s*(?:Yes|Allow)\b", line) for line in lines)
    has_prompt = any(
        re.search(
            r"Requesting permission for:|Run this command\?|Would you like to (?:run|make|allow|apply)|"
            r"Do you want to (?:proceed|run|make|create|edit|write|allow|approve)|"
            r"No,\s*cancel|always allow|don['’]t ask again",
            line, re.I,
        )
        for line in lines
    )
    return has_choice and has_prompt


def codex(root, panes=()):
    addresses = pane_addresses(panes, lambda pane: codex_live_id(root, pane))
    databases = sorted(root.glob("state_*.sqlite"),
                       key=lambda path: path.stat().st_mtime, reverse=True)
    if not databases:
        return []
    with closing(sqlite3.connect(databases[0].as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
        name = "coalesce(nullif(name, ''), title)" if "name" in columns else "title"
        activity = ("coalesce(nullif(updated_at_ms, 0) / 1000.0, updated_at)"
                    if "updated_at_ms" in columns else "updated_at")
        parent = ("AND attached_thread_parent_id IS NULL"
                  if "attached_thread_parent_id" in columns else "")
        hidden = hidden_session_ids()
        recent_title = f"CASE WHEN coalesce(archived, 0) = 0 THEN {name} END"
        order, params = session_order("id", "activity", recent_title, addresses, extra_limit=len(hidden))
        rollout_path = "rollout_path" if "rollout_path" in columns else "NULL"
        rows = db.execute(
            f"SELECT id, cwd, {name}, {activity} AS activity, archived, {rollout_path} FROM threads "
            f"WHERE source NOT LIKE '%subagent%' {parent} "
            f"AND coalesce(cwd, '') NOT LIKE '%/{REVIEW_DIR_PREFIX}%' "
            f"AND coalesce(cwd, '') NOT LIKE '%/{PING_DIR_PREFIX}%' {order}", params,
        )
        sessions = []
        recent_count = 0
        for identifier, cwd, title, updated, archived, rollout in rows:
            if is_review_path(cwd):
                continue
            key = identifier.lower() if isinstance(identifier, str) else identifier
            pane = addresses.get(key)
            if pane is None:
                if key in hidden or recent_count >= RECENT_LIMIT:
                    continue
                recent_count += 1
            row = session("codex", shorten_home(cwd), title or "", updated,
                          "Archived" if archived else "",
                          pane, identifier=identifier)
            if pane:
                activity = codex_activity(rollout)
                if activity == "working" and pane_waiting_for_approval(pane):
                    activity = "waiting_for_approval"
                if activity:
                    row["activity"] = activity
            sessions.append(row)
        return sessions


def prompt_title(text):
    """Name an untitled session after its first prompt, minus the metadata yolodesk puts around it."""
    first, _, rest = text.strip().partition("\n")
    try:
        if isinstance(json.loads(first), dict):
            text = re.split(r"(?:^|\n\n)Session metadata file: ", rest.strip())[0]
    except (ValueError, RecursionError):
        pass
    # Files added in Yolodesk; see add_message_files() in yolodesk_agent.py.
    text = re.sub(r"\[(image|file)\]\(/[^()\n]*/yolo/(?:files/[0-9-]{10}|[0-9a-f-]{36}/attachments)/[\w.-]+\)", r"[\1]", text)
    return " ".join(text.split())[:100]


@lru_cache(maxsize=128)
def claude_session(path, modified_ns, size):
    cwd = custom_title = title = first_prompt = ""
    usage_command = user_prompt = False
    activity = None
    question = None
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict) or record.get("isSidechain"):
                continue
            command = record.get("commandRun")
            if isinstance(command, dict) and command.get("command") in ("usage", "/usage"):
                usage_command = True
            if record.get("usageReport"):
                usage_command = True
            # A compaction summary looks like a prompt, but does not start a turn.
            if record.get("type") == "user" and not (record.get("isMeta") or record.get("isCompactSummary")):
                message = record.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str):
                    prompt = bool(content.strip()) and not content.startswith(
                        ("<command-name>", "<local-command-")
                    ) and content.strip() != "/usage"
                    if prompt:
                        user_prompt = True
                        activity, question = "working", None
                        first_prompt = first_prompt or prompt_title(content)
                elif isinstance(content, list):
                    user_prompt |= bool(content)
                    if any(isinstance(block, dict) and (
                        block.get("type") == "text" or (
                            question and block.get("type") == "tool_result" and block.get("tool_use_id") == question
                        )
                    ) for block in content):
                        activity, question = "working", None
            if record.get("type") == "assistant" and isinstance(message := record.get("message"), dict):
                content = message.get("content")
                stop_reason = message.get("stop_reason")
                if stop_reason in ("end_turn", "stop_sequence", "max_tokens"):
                    activity, question = "ready", None
                else:
                    if stop_reason == "tool_use" and activity not in ("waiting_for_input", "waiting_for_approval"):
                        activity = "working"
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                name = block.get("name")
                                if name == "AskUserQuestion":
                                    question = block.get("id")
                                    activity = "waiting_for_input"
                                elif name == "ExitPlanMode":
                                    question = block.get("id")
                                    activity = "waiting_for_approval"
            if isinstance(record.get("cwd"), str):
                cwd = record["cwd"]
            if isinstance(record.get("customTitle"), str):
                custom_title = record["customTitle"]
            for field in ("aiTitle", "summary"):
                if isinstance(record.get(field), str):
                    title = record[field]
    if is_review_path(cwd):
        return None
    if usage_command and not (user_prompt or custom_title or title):
        return None
    if cwd or custom_title or title:
        row = session("claude", shorten_home(cwd), custom_title or title or first_prompt,
                      modified_ns / 1e9, identifier=path.stem)
        if activity:
            row["activity"] = activity
        return row
    return None


def claude_activity(live, transcript_activity, pane):
    """Status of a running session, from the record Claude Code keeps about its process.

    The record is undocumented, so a missing or unknown status falls back to the transcript,
    which also cannot tell that a turn was interrupted or left a command running."""
    status, waiting_for = live.get("status"), live.get("waitingFor")
    if status == "idle":
        return "ready"
    if status == "shell":  # The turn ended, but a background command or monitor still runs.
        return "working"
    if status == "waiting" and waiting_for == "permission prompt":
        return "waiting_for_approval"
    if status == "waiting" and waiting_for == "input needed":
        # The transcript knows when the input is the approval of a plan.
        return "waiting_for_approval" if transcript_activity == "waiting_for_approval" else "waiting_for_input"
    activity = transcript_activity
    if status == "busy" and activity in (None, "ready"):
        activity = "working"
    if activity == "working" and pane_waiting_for_approval(pane):
        return "waiting_for_approval"
    return activity


def claude(root, panes=()):
    addresses = pane_addresses(panes, lambda pane: claude_live_id(root, pane))
    live = {}
    for pane in panes:
        record = live_session(root / "sessions", pane)
        live[str(record.get("sessionId")).lower(), pane.address] = record
    hidden = hidden_session_ids()
    files = []
    for path in (root / "projects").glob("*/*.jsonl"):
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        files.append((stat.st_mtime_ns, path, stat.st_size))
    rows = []
    recent_count = 0
    for modified_ns, path, size in sorted(files, reverse=True):
        key = path.stem.lower()
        address = addresses.get(key)
        if address is None and (recent_count >= RECENT_LIMIT or key in hidden):
            continue
        try:
            row = claude_session(path, modified_ns, size)
        except OSError:
            continue
        if row:
            if "session_id" in row:
                meta = read_session_metadata(row["session_id"])
                row = {**row, "metadata": meta, "name": metadata_title(meta) or row["name"]}
            if address is None:
                if is_hidden_metadata(row["metadata"]) or row["name"].strip().lower() in ("", "untitled"):
                    continue
                recent_count += 1
            if address:
                active_row = {**row, "tmux_pane": address}
                activity = claude_activity(live.get((key, address), {}), row.get("activity"), address)
                if activity:
                    active_row["activity"] = activity
                rows.append(active_row)
            else:
                rows.append({key: value for key, value in row.items() if key != "activity"})
    return rows


def antigravity_database(root):
    for directory in (root / "antigravity-cli", root / "antigravity"):
        path = directory / "conversation_summaries.db"
        if path.is_file():
            return path
    return None


def antigravity_transcript_activity(app_dir, identifier):
    if app_dir is None or not isinstance(identifier, str) or not re.fullmatch(UUID, identifier, re.I):
        return None
    path = app_dir / "brain" / identifier / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if not size:
                return None
            lines = reverse_rollout_lines(stream, size)
            # The first fragment is empty after a newline, or a record still being written.
            next(lines, b"")
            for line in lines:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(record, dict):
                    continue
                kind = record.get("type")
                status = record.get("status")
                if status in ("CANCELED", "CANCELLED"):
                    return "ready"
                if kind == "PLANNER_RESPONSE":
                    tool_calls = record.get("tool_calls")
                    if isinstance(tool_calls, list) and tool_calls:
                        if any(isinstance(call, dict) and call.get("name") == "ask_question"
                               for call in tool_calls):
                            return "waiting_for_input"
                        return "working"
                    if status in ("DONE", "ERROR"):
                        return "ready"
                    return "working"
                if kind in ("USER_INPUT", "GENERIC", "SYSTEM_MESSAGE"):
                    return "working"
                return None
    except OSError:
        return None
    return None


def antigravity(root, panes=()):
    addresses = pane_addresses(panes, lambda pane: antigravity_live_id(root, pane))
    path = antigravity_database(root)
    if path is None:
        return []
    uri = path.as_uri() + "?mode=ro"
    # SQLite may need to create WAL bookkeeping files when opening a clean
    # database. A clean read-only snapshot can also be opened without them.
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        try:
            return antigravity_rows(db, addresses, app_dir=path.parent)
        except sqlite3.OperationalError:
            wal = path.with_name(path.name + "-wal")
            if wal.exists() and wal.stat().st_size:
                raise
            with closing(sqlite3.connect(uri + "&immutable=1", uri=True, timeout=2)) as snapshot:
                return antigravity_rows(snapshot, addresses, app_dir=path.parent)


def antigravity_rows(db, addresses, app_dir=None):
    hidden = hidden_session_ids()
    order, params = session_order("conversation_id", "last_modified_time", "title", addresses,
                                  extra_limit=len(hidden))
    rows = db.execute(
        "SELECT conversation_id, workspace_uris, title, last_modified_time, status, killed "
        "FROM conversation_summaries WHERE parent_conversation_id = '' "
        f"AND coalesce(workspace_uris, '') NOT LIKE '%/{REVIEW_DIR_PREFIX}%' "
        f"AND coalesce(workspace_uris, '') NOT LIKE '%/{PING_DIR_PREFIX}%' {order}", params,
    )
    sessions = []
    recent_count = 0
    for identifier, workspaces, title, modified, status, killed in rows:
        try:
            updated = datetime.fromisoformat(modified.strip().replace("Z", "+00:00")).timestamp()
            uris = json.loads(workspaces)
            dirs = []
            for uri in uris if isinstance(uris, list) else []:
                if isinstance(uri, str) and urlsplit(uri).scheme == "file" and not urlsplit(uri).netloc:
                    dirs.append(shorten_home(unquote(urlsplit(uri).path)))
        except (TypeError, ValueError, OverflowError):
            continue
        if any(is_review_path(directory) for directory in dirs):
            continue
        key = identifier.lower() if isinstance(identifier, str) else identifier
        pane = addresses.get(key)
        if pane is None:
            if key in hidden or recent_count >= RECENT_LIMIT:
                continue
            recent_count += 1
        label = "Stopped" if killed else status.removeprefix("CASCADE_RUN_STATUS_").replace("_", " ").title()
        row = session("antigravity", ", ".join(dirs), title or "", updated, label,
                      pane, identifier=identifier, directories=dirs)
        if pane:
            activity = (
                antigravity_transcript_activity(app_dir, identifier)
                or {"Idle": "ready", "Running": "working", "Busy": "working",
                    "Canceling": "working"}.get(label)
            )
            if activity != "waiting_for_input" and pane_waiting_for_approval(pane):
                activity = "waiting_for_approval"
            if activity:
                row["activity"] = activity
        sessions.append(row)
    return sessions


def copilot_root():
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")


def copilot_workspace(directory):
    """Top-level scalar fields of a session's workspace.yaml (no YAML library on the agent)."""
    fields = {}
    try:
        text = (directory / "workspace.yaml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fields
    for line in text.splitlines()[:200]:
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*):[ \t]*(.*?)[ \t]*", line)
        if not match or not match[2] or match[2][0] in "|>&*[{":
            continue
        value = match[2]
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        fields[match[1]] = value
    return fields


def copilot_event_text(data):
    for key in ("content", "transformedContent", "text", "prompt", "message"):
        value = data.get(key) if isinstance(data, dict) else None
        if isinstance(value, str) and value.strip():
            return value
    return ""


@lru_cache(maxsize=128)
def copilot_session(directory, modified_ns, size):
    """Title, cwd and activity of one session. The event log is undocumented, so every
    field read from it is optional and a session without it still lists by its directory."""
    workspace = copilot_workspace(directory)
    cwd = workspace.get("cwd") or workspace.get("git_root") or ""
    title = workspace.get("name") or workspace.get("summary") or ""
    first_prompt = ""
    activity = None
    try:
        with (directory / "events.jsonl").open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                kind = str(event.get("type") or "")
                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                context = data.get("context") if isinstance(data.get("context"), dict) else {}
                for source in (data, context):
                    if not cwd and isinstance(source.get("cwd"), str):
                        cwd = source["cwd"]
                if kind in ("session.rename", "session.title_changed", "session.name_changed"):
                    title = copilot_event_text(data) or str(data.get("name") or data.get("title") or title)
                elif kind == "user.message":
                    text = copilot_event_text(data)
                    if text:
                        first_prompt = first_prompt or prompt_title(text)
                        activity = "working"
                elif kind in ("assistant.turn_end", "session.idle"):
                    activity = "ready"
                elif kind in ("assistant.turn_start", "tool.execution_start"):
                    activity = "working"
    except OSError:
        pass
    if is_review_path(cwd):
        return None
    if not (title or first_prompt) and size > 4096:
        # A conversation whose log this reader cannot name still belongs in Recent.
        first_prompt = "Copilot session"
    row = session("copilot", shorten_home(cwd), title or first_prompt, modified_ns / 1e9,
                  identifier=directory.name)
    if activity:
        row["activity"] = activity
    return row


def copilot_session_dirs(root):
    try:
        entries = list((root / "session-state").iterdir())
    except OSError:
        return []
    dirs = []
    for path in entries:
        if not re.fullmatch(UUID, path.name, re.I):
            continue
        try:
            stat = (path / "events.jsonl").stat()
        except OSError:
            try:
                stat = path.stat()
                stat_size = 0
            except OSError:
                continue
        else:
            stat_size = stat.st_size
        dirs.append((stat.st_mtime_ns, path, stat_size))
    return dirs


def copilot(root, panes=()):
    addresses = pane_addresses(panes, lambda pane: copilot_live_id(root, pane))
    hidden = hidden_session_ids()
    rows = []
    recent_count = 0
    for modified_ns, path, size in sorted(copilot_session_dirs(root), reverse=True):
        key = path.name.lower()
        address = addresses.get(key)
        if address is None and (recent_count >= RECENT_LIMIT or key in hidden):
            continue
        row = copilot_session(path, modified_ns, size)
        if not row:
            continue
        meta = read_session_metadata(key)
        row = {**row, "metadata": meta, "name": metadata_title(meta) or row["name"]}
        if address is None:
            if is_hidden_metadata(meta) or row["name"].strip().lower() in ("", "untitled"):
                continue
            recent_count += 1
            rows.append({k: v for k, v in row.items() if k != "activity"})
        else:
            active_row = {**row, "tmux_pane": address}
            if active_row.get("activity") != "ready" and pane_waiting_for_approval(address):
                active_row["activity"] = "waiting_for_approval"
            rows.append(active_row)
    return rows


def pi_root():
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")


def pi_session_files(root):
    """(session ID, path) of each <timestamp>_<session ID>.jsonl."""
    for path in (root / "sessions").glob("*/*.jsonl"):
        identifier = path.stem.rpartition("_")[2].lower()
        if re.fullmatch(UUID, identifier):
            yield identifier, path


@lru_cache(maxsize=128)
def pi_session(path, modified_ns, size):
    cwd = title = first_prompt = ""
    activity = None
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(entry, dict):
                continue
            kind = entry.get("type")
            if kind == "session" and isinstance(entry.get("cwd"), str):
                cwd = entry["cwd"]
            elif kind == "session_info":
                title = entry["name"] if isinstance(entry.get("name"), str) else ""
            message = entry.get("message")
            if kind != "message" or not isinstance(message, dict):
                continue
            role = message.get("role")
            if role == "user":
                content = message.get("content")
                if isinstance(content, list):
                    content = " ".join(part["text"] for part in content
                                       if isinstance(part, dict) and isinstance(part.get("text"), str))
                if isinstance(content, str):
                    first_prompt = first_prompt or prompt_title(content)
            if role in ("user", "toolResult"):
                activity = "working"
            elif role == "assistant":
                activity = "working" if message.get("stopReason") == "toolUse" else "ready"
    if is_review_path(cwd):
        return None
    row = session("pi", shorten_home(cwd), title or first_prompt, modified_ns / 1e9,
                  identifier=path.stem.rpartition("_")[2])
    if activity:
        row["activity"] = activity
    return row


def pi(root, panes=()):
    addresses = pane_addresses(panes, lambda pane: pi_live_id(root, pane))
    hidden = hidden_session_ids()
    files = []
    for key, path in pi_session_files(root):
        try:
            stat = path.stat()
        except OSError:
            continue
        files.append((stat.st_mtime_ns, path, stat.st_size, key))
    rows = []
    recent_count = 0
    for modified_ns, path, size, key in sorted(files, reverse=True):
        address = addresses.get(key)
        if address is None and (recent_count >= RECENT_LIMIT or key in hidden):
            continue
        try:
            row = pi_session(path, modified_ns, size)
        except OSError:
            continue
        if not row:
            continue
        meta = read_session_metadata(key)
        row = {**row, "metadata": meta, "name": metadata_title(meta) or row["name"]}
        if address is not None:
            rows.append({**row, "tmux_pane": address})
            del addresses[key]
        elif row["name"].strip().lower() not in ("", "untitled"):
            recent_count += 1
            rows.append({k: v for k, v in row.items() if k != "activity"})
    # Pi writes the session file only with the model's first reply.
    for pane in panes:
        live = pi_live(pane)
        key = str(live.get("sessionId")).lower()
        if addresses.get(key) == pane.address:
            rows.append(session("pi", shorten_home(live.get("cwd")), "", time.time(), tmux_pane=pane.address,
                                identifier=key))
    return rows


def session_sources():
    home = Path.home()
    return (
        (codex, Path(os.environ.get("CODEX_HOME") or home / ".codex")),
        (claude, Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")),
        (antigravity, home / ".gemini"),
        (copilot, copilot_root()),
        (pi, pi_root()),
    )


def is_running(runtime, identifier):
    reader, root = next((reader, root) for reader, root in session_sources() if reader.__name__ == runtime)
    root = root.expanduser().resolve()
    for line in run_listing(["ps", "-u", str(os.getuid()), "-o", "pid=,comm="]):
        fields = line.split(None, 1)
        if len(fields) != 2 or RUNTIMES.get(fields[1]) != reader.__name__:
            continue
        pane = Pane("", int(fields[0]))
        if runtime in ("claude", "copilot", "pi"):
            live_id = {"claude": claude_live_id, "copilot": copilot_live_id, "pi": pi_live_id}[runtime](root, pane)
            if isinstance(live_id, str) and live_id.lower() == identifier:
                return True
        else:
            directory = root / ("thread-writer-locks" if runtime == "codex" else "antigravity-cli/presence")
            if any(path.parent == directory and path.stem.lower() == identifier and path.suffix == ".lock"
                   for path in open_paths(pane.pid)):
                return True
    return False


def find_session_pane(runtime, identifier, address):
    reader, root = next((reader, root) for reader, root in session_sources() if reader.__name__ == runtime)
    identify = LIVE_IDS[reader.__name__]
    root = root.expanduser().resolve()
    for pane in tmux_panes().get(runtime, ()):
        if pane.address == address:
            live_id = identify(root, pane)
            if isinstance(live_id, str) and live_id.lower() == identifier:
                return pane
    return None


def session_id_at_pane(address):
    """ID of the session now running in the pane, or None."""
    panes = tmux_panes()
    for reader, root in session_sources():
        for pane in panes.get(reader.__name__, ()):
            if pane.address == address:
                live_id = LIVE_IDS[reader.__name__](root.expanduser().resolve(), pane)
                if isinstance(live_id, str) and re.fullmatch(UUID, live_id, re.I):
                    return live_id.lower()
    return None


def session_at_pane(runtime, address):
    reader, root = next((reader, root) for reader, root in session_sources() if reader.__name__ == runtime)
    panes = [pane for pane in tmux_panes().get(runtime, ()) if pane.address == address]
    if panes:
        return next((row for row in reader(root.expanduser().resolve(), panes)
                     if row.get("tmux_pane") == address and row.get("session_id")), None)
    return None


def find_session_runtimes(session_ids):
    """Locate which runtimes currently store any of the given lowercase UUIDs."""
    wanted = {sid.lower() for sid in session_ids if isinstance(sid, str) and re.fullmatch(UUID, sid, re.I)}
    found = {"antigravity": set(), "codex": set(), "claude": {}, "copilot": {}, "pi": {}}
    if not wanted:
        return found
    placeholders = ",".join("?" for _ in wanted)
    params = tuple(wanted)
    for reader, raw_root in session_sources():
        runtime = reader.__name__
        root = raw_root.expanduser().resolve()
        try:
            if runtime == "codex":
                databases = sorted(root.glob("state_*.sqlite"),
                                   key=lambda path: path.stat().st_mtime, reverse=True)
                if not databases:
                    continue
                with closing(sqlite3.connect(databases[0].as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                    rows = db.execute(
                        f"SELECT lower(id) FROM threads WHERE lower(id) IN ({placeholders})", params,
                    ).fetchall()
                    found["codex"].update(row[0] for row in rows if row and isinstance(row[0], str))
            elif runtime == "antigravity":
                path = antigravity_database(root)
                if path is None:
                    continue
                uri = path.as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                    try:
                        rows = db.execute(
                            f"SELECT lower(conversation_id) FROM conversation_summaries "
                            f"WHERE lower(conversation_id) IN ({placeholders})", params,
                        ).fetchall()
                    except sqlite3.OperationalError:
                        wal = path.with_name(path.name + "-wal")
                        if wal.exists() and wal.stat().st_size:
                            raise
                        with closing(sqlite3.connect(uri + "&immutable=1", uri=True, timeout=2)) as snapshot:
                            rows = snapshot.execute(
                                f"SELECT lower(conversation_id) FROM conversation_summaries "
                                f"WHERE lower(conversation_id) IN ({placeholders})", params,
                            ).fetchall()
                    found["antigravity"].update(row[0] for row in rows if row and isinstance(row[0], str))
            elif runtime == "claude":
                projects = root / "projects"
                if not projects.is_dir():
                    continue
                for path in projects.glob("*/*.jsonl"):
                    key = path.stem.lower()
                    if key in wanted:
                        found["claude"].setdefault(key, []).append(path)
            elif runtime == "copilot":
                for _, path, _ in copilot_session_dirs(root):
                    if path.name.lower() in wanted:
                        found["copilot"][path.name.lower()] = path
            elif runtime == "pi":
                for key, path in pi_session_files(root):
                    if key in wanted:
                        found["pi"].setdefault(key, []).append(path)
        except (OSError, sqlite3.Error, ValueError):
            logging.exception("Could not inspect %s sessions for cleanup", runtime)
    return found


def collect():
    rows = []
    panes = tmux_panes()
    for reader, root in session_sources():
        try:
            rows.extend(reader(root.expanduser().resolve(), panes.get(reader.__name__, ())))
        except (OSError, sqlite3.Error, ValueError):
            logging.exception("Could not read %s sessions", reader.__name__)
    active = [row for row in rows if "tmux_pane" in row]
    recent = sorted(
        (row for row in rows if "tmux_pane" not in row),
        key=lambda row: row["updated_at"], reverse=True,
    )
    return active + recent[:RECENT_LIMIT]
