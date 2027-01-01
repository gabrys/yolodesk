"""Approval requests, submitted scripts and review jobs."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from hashlib import sha256
from http import HTTPStatus
import json
import os
from pathlib import Path
import queue
import re
import shlex
import sys
import threading
import time
from typing import Any
import uuid

from yolodesk_server.aap import TERMINAL_STATUSES, aap_approval_expires_at
from yolodesk_server.common import (
    AGENT_PRESETS,
    SESSION_ID_PATTERN,
    SESSION_MODEL_PATTERN,
    _iso_to_datetime,
    parse_timeout_seconds,
    utc_after_iso,
    utc_now_iso,
    validate_session_metadata,
)
from yolodesk_server.openrouter import OpenRouterStore
from yolodesk_server.projects import ProjectStore
from yolodesk_server.reviewers import choose_review_agent, normalize_review, review_history, run_python_review
from yolodesk_server.rules import Rule, RuleStore, merge_labels, rule_decision_reason, rule_label
from yolodesk_server.shell import (
    GITDIR_TOKEN,
    WORKDIR_TOKEN,
    Directories,
    ShellCommand,
    UnsupportedShell,
    YscriptWord,
    command_tokens_and_prefixes,
    exact_command_pattern,
    extract_reviewable_python_script,
    is_reviewable_python_script,
    parse_shell_command,
    argument_directories,
    part_directories,
    possible_directories,
    path_tokens_and_prefixes,
    runs_unpinned_code,
    shorten_directories,
    suggest_command_prefixes,
    temp_script_error,
)
from yolodesk_server.tools import (
    SESSION_METADATA_FILE_REASON,
    SHELL_TOOLS,
    WEB_TOOLS,
    _extract_path_arg,
    _path_tool_level,
    extract_web_domains,
    is_session_metadata_file_access,
    request_tool,
    web_domain_error,
)
from yolodesk_server.usage import UsageCache

# A Python script under AI review stays out of the queue (web UI and mobile
# notifications) until the verdict is in, but at most this long.
REVIEW_HIDE_SECONDS = 45.0
REVIEW_JOB_TIMEOUT = 300.0
# Longer than REVIEW_TIMEOUT_SECONDS in yolodesk-agent/review_python.py, plus upload time.
REVIEW_LEASE_SECONDS = 140.0
REVIEW_POLL_SECONDS = 25.0
# How long the first request of a session waits for the agent to name that session.
# Well below the HTTP timeouts of the approval hooks (15 s for copilot_aap_hook.py).
SESSION_WAIT_SECONDS = 5.0
# Scripts submitted with `yscript review` (yolodesk-agent/yscript.py). The server
# gives each accepted code a random ID of its own, so what was accepted is exactly what runs.
YSCRIPT_TOOL = "yscript"
SCRIPT_MAX_BYTES = 100_000  # the reviewer gets its prompt as one argument (Linux: 128 KiB)
SCRIPT_TTL_SECONDS = 12 * 3600
SCRIPT_MAX_PENDING = 20
YSCRIPT_UNKNOWN_REASON = (
    "This script is not accepted, or its acceptance has expired. Submit it with "
    "yscript review FILE.py and use the command it prints."
)
APPEAL_MAX_CHARS = 1000
# Added when the AI review denies a long `python3 -c` script; yscript.py prints the same for its own.
APPEAL_HINT = (
    "If the script is safe and you need it as it is, you can appeal, saying why: "
    "yscript appeal {review_id} 'REASON'"
)
SUBAGENT_REASON = (
    "Built-in rule: agents may not start subagents. Do the work yourself in "
    "this session."
)


# Stands in ask_rule_id for the check of the working directory. It is no saved rule, so the
# countdown denies these calls.
DIRECTORY_RULE_ID = "builtin-directory"
DIRECTORY_HINT = (
    "Use your home directory, your session workspace or another directory you may read: "
    "cd /absolute/path && COMMAND."
)
HOME_DIRECTORY = re.compile(r"/root|/(?:home|Users)/[^/]+")


class ApprovalHub:
    """In-memory AAP request queue with long-polling and SSE notifications."""

    def __init__(
        self, rules: RuleStore, history_limit: int = 500, *, remote_review: bool = False,
    ) -> None:
        self.rules = rules
        self.projects = ProjectStore(self.rules.path.with_name("projects.json"))
        self.openrouter = OpenRouterStore(self.rules.path.with_name("openrouter.json"))
        self.remote_review = remote_review
        # `--agent <name>` is appended per review by choose_review_agent().
        self.review_cmd: list[str] = [
            sys.executable,
            str(Path(__file__).resolve().parents[2] / "yolodesk-agent" / "review_python.py"),
        ]
        self.usage: UsageCache | None = None
        # (runtime, session ID) -> metadata of sessions just launched, which may ask for
        # approval before the next session report names them.
        self._launched_sessions: dict[tuple[str, str], dict[str, Any]] = {}
        self._unknown_sessions: deque[tuple[str, str]] = deque(maxlen=100)  # waited for in vain
        self._cond = threading.Condition()
        self._requests: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, tuple[str, str]] = {}  # key -> (payload_hash, req_id)
        self._consume_keys: dict[str, str] = {}  # req_id -> Idempotency-Key that consumed it
        # Decisions on `yscript review` scripts, kept for 12h or until a restart.
        self._script_ids: dict[bytes, str] = {}  # SHA-256 of the code -> ID, never reused for other code
        self._scripts: dict[str, dict[str, Any]] = {}  # accepted, by ID
        # Review ID -> a code sent for review, the request about it and the rejection, if any.
        self._reviews: dict[str, dict[str, Any]] = {}
        self._history: deque[str] = deque(maxlen=history_limit)
        self._subscribers: set[queue.Queue[str]] = set()
        self._queue_path = self.rules.path.with_name("queue.json")
        # Every decision is appended here (one JSON record per line), so the
        # History tab survives restarts and wait times can be analysed later.
        self._history_path = self.rules.path.with_name("history.jsonl")
        self._load_history()
        self._load_queue()

    def _load_history(self) -> None:
        """Restore the most recent decided records from history.jsonl."""
        if not self._history_path.exists():
            return
        latest: dict[str, dict[str, Any]] = {}
        try:
            with self._history_path.open(encoding="utf-8") as f:
                # A request can be logged more than once (e.g. expired, then
                # decided); the last line for an id wins.
                for line in deque(f, maxlen=(self._history.maxlen or 100) * 5):
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and item.get("id"):
                        latest.pop(item["id"], None)
                        latest[item["id"]] = item
        except OSError:
            return
        for item in latest.values():  # oldest first, so the newest ends up in front
            item.pop("logged_at", None)
            item["in_queue"] = False
            self._requests[item["id"]] = item
            self._history.appendleft(item["id"])

    def _add_history(self, req_id: str) -> None:
        """Move req_id to the front of the history and append it to the log."""
        if req_id in self._history:
            self._history.remove(req_id)
        self._history.appendleft(req_id)
        record = self._requests.get(req_id)
        if record is None:
            return
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({**self._public_view(record), "logged_at": utc_now_iso()}, ensure_ascii=False)
            with self._history_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _load_queue(self) -> None:
        if not self._queue_path.exists():
            return
        try:
            items = json.loads(self._queue_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if item.get("tool") == YSCRIPT_TOOL:
                continue  # everything about submitted scripts ends with a restart
            for target in [item, *(item.get("subcommands") or [])]:
                if target.get("python_script") is not None and not is_reviewable_python_script(target["python_script"]):
                    target["python_script"] = None
                    target.pop("review", None)
                    target.pop("_review_job", None)
                elif self.remote_review and (target.get("review") or {}).get("status") == "running":
                    if "_review_job" not in target:
                        self._finish_review(item, target, {"status": "error", "summary": "Review interrupted. Retry review."})
            item.setdefault("in_queue", True)
            item.setdefault("deadline_ts", time.monotonic() + parse_timeout_seconds(item.get("timeout")))
            self._requests[item["id"]] = item

    def _save_queue(self, *, required: bool = False) -> None:
        try:
            self._queue_path.parent.mkdir(parents=True, exist_ok=True)
            queued = [
                {key: value for key, value in r.items() if key != "deadline_ts"}
                for r in self._requests.values() if r.get("in_queue")
            ]
            tmp = self._queue_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(queued, indent=2), encoding="utf-8")
            tmp.replace(self._queue_path)
        except OSError:
            if required:
                raise

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._cond:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._cond:
            self._subscribers.discard(q)

    def _notify_ui(self, event: str = "update") -> None:
        dead: list[queue.Queue[str]] = []
        for q in self._subscribers:
            try:
                q.put_nowait(event)
            except queue.Full:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def create_request(
        self, payload: dict[str, Any], idempotency_key: str
    ) -> tuple[dict[str, Any], int]:
        received_at = time.time()
        canonical = json.dumps(payload, sort_keys=True)
        raw_tool = str(payload.get("tool") or "")
        arguments = payload.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        tool = request_tool(raw_tool, arguments)
        context = payload.get("context")
        if not isinstance(context, dict):
            context = {}
        timeout_sec = parse_timeout_seconds(payload.get("timeout"))
        self._wait_for_session(context)
        project, agent_preset = self._request_session(context)
        known_dirs = self._request_directories(context, project)
        scope = {"project": project, "session": self._session_id(context), "directories": known_dirs}

        with self._cond:
            if idempotency_key in self._idempotency:
                prev_payload, prev_id = self._idempotency[idempotency_key]
                if prev_payload != canonical:
                    raise ValueError("idempotency_conflict")
                return dict(self._requests[prev_id]), HTTPStatus.OK

            req_id = str(uuid.uuid4())
            now = utc_now_iso()
            # Only shell tools carry shell commands; other tools may use a
            # `command` key for something else (Codex apply_patch puts the
            # patch text there), which must not go through the shell parser.
            has_cmd = tool in SHELL_TOOLS and ("command" in arguments or "CommandLine" in arguments)
            cmd_str = str(arguments.get("command") or arguments.get("CommandLine") or "") if has_cmd else ""
            shell_parts: list[ShellCommand] = []
            shell_error = ""
            if has_cmd:
                try:
                    shell_parts = parse_shell_command(cmd_str)
                except UnsupportedShell as exc:
                    shell_error = str(exc)
            sub_cmds = [part.text for part in shell_parts]
            directories = part_directories(shell_parts, context.get("cwd"))
            argument_dirs = argument_directories(shell_parts, context.get("cwd"))
            # Clients that do not report a directory are not checked. `cd` itself may run
            # anywhere, so that agents can leave a directory.
            directory_reasons = [
                "" if not context.get("cwd") or part.words[0] == "cd" else self._directory_reason(possible, scope)
                for part, possible in zip(shell_parts, possible_directories(shell_parts, context.get("cwd")))
            ]
            # A web search with no resolved domain, or a webrun page given by
            # result reference instead of URL, reaches a domain the rules cannot
            # check; it is denied ahead of every rule. Subagents are never
            # allowed, whatever the rules say.
            pre_deny = (
                (SUBAGENT_REASON if tool == "subagent" else "")
                or shell_error
                or temp_script_error(shell_parts, directories)
                or self._yscript_error(shell_parts)
                or web_domain_error(tool, arguments)
            )
            subcommands: list[dict[str, Any]] = []
            ask_rule_id: str | None = None  # the "ask-deny" or "ask-allow" rule that queued this call
            ask_reason = ""  # set when its directory queued it
            if pre_deny:
                status = "denied"
                decision = {"status": status, "decided_at": now, "reason": pre_deny}
            elif len(sub_cmds) > 1:
                all_approved = True
                any_denied: Rule | None = None
                allow_labels: set[str] = set()
                for idx, sc in enumerate(sub_cmds):
                    sc_rule = self.rules.match(tool, {"command": sc}, **scope, cwds=argument_dirs[idx])
                    sc_ask_id = None
                    if sc_rule is not None and sc_rule.action not in {"allow", "deny"}:
                        sc_rule, sc_ask_id = None, sc_rule.id
                    sc_reason = self._directory_objection(sc_rule, sc_ask_id, directory_reasons[idx])
                    if sc_reason:
                        sc_rule, sc_ask_id = None, DIRECTORY_RULE_ID
                    sc_tokens, sc_prefixes = command_tokens_and_prefixes(sc, known_dirs)
                    if sc_rule is not None and sc_rule.action == "allow":
                        allow_labels.add(rule_label(sc_rule))
                        sc_status = "approved"
                    elif sc_rule is not None and sc_rule.action == "deny":
                        sc_status = "denied"
                        any_denied = any_denied or sc_rule
                        all_approved = False
                    else:
                        sc_status = "pending"
                        all_approved = False
                    subcommands.append(
                        {
                            "index": idx,
                            "command": sc,
                            "operator_after": shell_parts[idx].operator_after,
                            "status": sc_status,
                            "command_tokens": sc_tokens,
                            "command_prefixes": sc_prefixes,
                            "rule_text": exact_command_pattern(sc, known_dirs),
                            "python_script": extract_reviewable_python_script(sc),
                            "review": None,
                            "rule_id": sc_rule.id if sc_rule else None,
                            "ask_rule_id": sc_ask_id,
                            "ask_reason": sc_reason,
                            "labels": [rule_label(sc_rule)] if sc_rule else [],
                            "one_time": runs_unpinned_code(shell_parts[idx], directories[idx]),
                            "cwds": argument_dirs[idx],
                        }
                    )
                if any_denied is not None:
                    status = "denied"
                    decision = {
                        "status": "denied",
                        "decided_at": now,
                        "reason": rule_decision_reason(any_denied),
                        "rule_id": any_denied.id,
                        "labels": [rule_label(any_denied)],
                    }
                elif all_approved:
                    status = "approved"
                    decision = {
                        "status": "approved",
                        "decided_at": now,
                        "reason": "All subcommands matched allow rules",
                        "rule_ids": [sc["rule_id"] for sc in subcommands if sc.get("rule_id")],
                        "labels": merge_labels(allow_labels),
                    }
                else:
                    status = "pending"
                    decision = None
            else:
                matched = self.rules.match(
                    tool, arguments, **scope, cwds=argument_dirs[0] if argument_dirs else None)
                status = "pending"
                decision = None
                if matched is not None and matched.action not in {"allow", "deny"}:
                    matched, ask_rule_id = None, matched.id
                ask_reason = self._directory_objection(
                    matched, ask_rule_id, directory_reasons[0] if directory_reasons else "")
                if ask_reason:
                    ask_rule_id = DIRECTORY_RULE_ID
                elif matched is not None:
                    status = "approved" if matched.action == "allow" else "denied"
                    decision = {
                        "status": status,
                        "decided_at": now,
                        "reason": rule_decision_reason(matched),
                        "rule_id": matched.id,
                        "labels": [rule_label(matched)],
                    }
                elif ask_rule_id is None and is_session_metadata_file_access(tool, arguments):
                    status = "approved"
                    decision = {
                        "status": "approved",
                        "decided_at": now,
                        "reason": SESSION_METADATA_FILE_REASON,
                    }

            path_val = _extract_path_arg(arguments)
            path_mode: str | None = None
            if has_cmd:
                cmd_tokens, cmd_prefixes = command_tokens_and_prefixes(cmd_str, known_dirs)
            elif isinstance(path_val, str) and path_val.strip():
                cmd_tokens, cmd_prefixes = path_tokens_and_prefixes(path_val.strip(), known_dirs)
                path_mode = _path_tool_level(tool) or "ro"
            else:
                cmd_tokens, cmd_prefixes = [], []
            web_domains, web_unresolved = extract_web_domains(tool, arguments)
            record: dict[str, Any] = {
                "id": req_id,
                "tool": tool,
                "raw_tool": raw_tool,
                "server": payload.get("server") or "",
                "arguments": arguments,
                "agent_reasoning": payload.get("agent_reasoning") or "",
                "timeout": payload.get("timeout") or "604800s",
                "deadline_ts": time.monotonic() + timeout_sec,
                "context": context,
                "status": status,
                "created_at": now,
                "decision": decision,
                "ask_rule_id": ask_rule_id,
                "ask_reason": ask_reason,
                "consumption": None,
                "suggested_prefixes": suggest_command_prefixes(cmd_str) if cmd_str else [],
                "command_tokens": cmd_tokens,
                "command_prefixes": cmd_prefixes,
                # Suggested when the user types a rule instead of picking a prefix.
                "rule_text": (exact_command_pattern(cmd_str, known_dirs) if has_cmd
                              else shorten_directories((path_val or "").strip(), known_dirs)),
                "subcommands": subcommands,
                "python_script": extract_reviewable_python_script(cmd_str) if (has_cmd and not subcommands) else None,
                "path_mode": path_mode,
                "domains": web_domains,
                "domains_unresolved": web_unresolved and tool in WEB_TOOLS,
                "review": None,
                "in_queue": status == "pending",
            }
            if len(shell_parts) == 1:
                record["one_time"] = runs_unpinned_code(shell_parts[0], directories[0])
                record["cwds"] = argument_dirs[0]
            if known_dirs:
                record["directories"] = known_dirs
            if project:
                record["project"] = project
            if agent_preset:
                record["agent_preset"] = agent_preset
            python_targets = [
                target for target in [record, *subcommands]
                if target.get("python_script") is not None and target["status"] == "pending"
            ]
            if status == "pending" and python_targets:
                self._hide_during_review(record, received_at)
            self._requests[req_id] = record
            self._idempotency[idempotency_key] = (canonical, req_id)
            if status == "pending":
                if subcommands:
                    for sc in subcommands:
                        if sc["status"] == "pending" and sc.get("python_script") is not None:
                            self.review_request(req_id, sub_index=sc["index"])
                elif record["python_script"] is not None:
                    self.review_request(req_id)
            if status in TERMINAL_STATUSES:
                self._add_history(req_id)
            else:
                self._save_queue()
            self._cond.notify_all()
            self._notify_ui()
            return self._public_view(record), HTTPStatus.CREATED

    def _hide_during_review(self, record: dict[str, Any], received_at: float) -> None:
        record["ui_visible_after"] = received_at + REVIEW_HIDE_SECONDS
        reveal = threading.Timer(
            max(0.0, record["ui_visible_after"] - time.time()),
            lambda: self._reveal_request(record["id"]),
        )
        reveal.daemon = True
        reveal.start()

    def _script_id(self, code: bytes) -> str:
        """The ID that runs an accepted code, the same until a restart. Random and not a counter,
        so that an ID an agent remembers from before a restart does not name another script."""
        digest = sha256(code).digest()
        if digest not in self._script_ids:
            used = set(self._script_ids.values())
            while (script_id := uuid.uuid4().hex[:6]) in used:
                pass
            self._script_ids[digest] = script_id
        return self._script_ids[digest]

    def _new_review_id(self, code: str, path: str, context: dict[str, Any]) -> str:
        """Keep a code under a new review ID, by which its request can be asked about and
        appealed. Longer than the ID of an accepted script, so neither passes for the other."""
        now = time.time()
        self._reviews = {k: v for k, v in self._reviews.items() if v["until"] > now}
        while (review_id := uuid.uuid4().hex[:8]) in self._reviews:
            pass
        self._reviews[review_id] = {
            "code": code, "path": path, "context": dict(context), "until": now + SCRIPT_TTL_SECONDS,
            "request": None, "rejected": None,
        }
        return review_id

    def _accepted_script(self, script_id: str) -> dict[str, Any] | None:
        script = self._scripts.get(script_id)
        if script is not None and time.time() >= script["until"]:
            del self._scripts[script_id]
            return None
        return script

    def _yscript_error(self, parts: list[ShellCommand]) -> str:
        """Why a command may not run the submitted scripts it names, or ""."""
        ids = [word.script_id for part in parts for word in part.words if isinstance(word, YscriptWord)]
        return YSCRIPT_UNKNOWN_REASON if any(self._accepted_script(i) is None for i in ids) else ""

    def _pending_script(self, review_id: str) -> dict[str, Any] | None:
        record = self._requests.get((self._reviews.get(review_id) or {}).get("request"))
        if record is not None:
            self._check_expiry(record)
        return record if record is not None and record["status"] == "pending" else None

    def _script_status(self, review_id: str) -> dict[str, Any]:
        review = self._reviews.get(review_id)
        if review is None or review["until"] <= time.time():
            return {"id": review_id, "status": "unknown"}
        script_id = self._script_ids.get(sha256(review["code"].encode("utf-8")).digest(), "")
        if self._accepted_script(script_id) is not None:
            return {"id": review_id, "status": "accepted", "script_id": script_id}
        if self._pending_script(review_id) is not None:
            return {"id": review_id, "status": "pending"}
        if review["rejected"] is not None:
            return {"id": review_id, "status": "rejected", **review["rejected"]}
        return {"id": review_id, "status": "unknown"}

    def script_status(self, review_id: Any, wait: Any = 0) -> dict[str, Any]:
        """Decision on a submitted script, waiting up to `wait` seconds for it."""
        if not isinstance(review_id, str) or type(wait) not in (int, float):
            raise ValueError("Invalid script status request")
        until = time.monotonic() + max(0.0, min(wait, REVIEW_POLL_SECONDS))
        with self._cond:
            while True:
                status = self._script_status(review_id)
                left = until - time.monotonic()
                if status["status"] != "pending" or left <= 0:
                    return status
                self._cond.wait(left)

    def fetch_script(self, script_id: Any) -> str | None:
        """Code of an accepted script."""
        with self._cond:
            script = self._accepted_script(script_id) if isinstance(script_id, str) else None
            if script is None:
                return None
            script["runs"] += 1
            self._notify_ui()
            return script["code"]

    def revoke_script(self, script_id: str) -> bool:
        with self._cond:
            if self._scripts.pop(script_id, None) is None:
                return False
            self._notify_ui()
            return True

    def submit_script(self, code: Any, cwd: Any, path: Any, hostname: str | None = None) -> dict[str, Any]:
        """Queue a `yscript review` script for review and a decision. Never consults
        the rules: a rule cannot see the code."""
        if not isinstance(code, str) or not code.strip():
            raise ValueError("The script is empty")
        encoded = code.encode("utf-8")
        if len(encoded) > SCRIPT_MAX_BYTES or "\0" in code:
            raise ValueError(f"The script must be text of at most {SCRIPT_MAX_BYTES} bytes")
        if not isinstance(cwd, str) or not cwd.startswith("/") or len(cwd) > 4096:
            raise ValueError("Invalid working directory")
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise ValueError("Invalid path")
        cwd = os.path.normpath(cwd)
        with self._cond:
            # The same code again gets the newest decision on it.
            for review_id in reversed(self._reviews):
                if self._reviews[review_id]["code"] == code:
                    status = self._script_status(review_id)
                    if status["status"] != "unknown":
                        return status
            context = {"cwd": cwd}
            if hostname and hostname.startswith("vm:"):
                context["source_host"] = hostname
            self._check_script_limit()
            return self._queue_script(self._new_review_id(code, path, context))

    def appeal_script(self, review_id: Any, justification: Any) -> dict[str, Any]:
        """Queue a script that the AI review rejected for the operator to decide, with the
        agent's reason for needing it. Repeating the call returns the status."""
        if not isinstance(review_id, str):
            raise ValueError("Invalid review ID")
        if not isinstance(justification, str) or not justification.strip():
            raise ValueError("Say why the script is safe or needed")
        if len(justification) > APPEAL_MAX_CHARS or "\0" in justification:
            raise ValueError(f"The justification must be text of at most {APPEAL_MAX_CHARS} characters")
        with self._cond:
            status = self._script_status(review_id)
            if status["status"] == "unknown":
                raise ValueError("Unknown or expired review ID")
            if not status.get("can_appeal"):
                return status
            self._check_script_limit()
            return self._queue_script(
                review_id, {"justification": justification.strip(), "reason": status["reason"]})

    def _check_script_limit(self) -> None:
        if sum(r["tool"] == YSCRIPT_TOOL and r["status"] == "pending"
               for r in self._requests.values()) >= SCRIPT_MAX_PENDING:
            raise ValueError("Too many scripts are waiting for a decision")

    def _queue_script(self, review_id: str, appeal: dict[str, str] | None = None) -> dict[str, Any]:
        """An appeal goes straight to the operator, without an AI review."""
        review = self._reviews[review_id]
        words = ["appeal", review_id, appeal["justification"]] if appeal else ["review", review["path"]]
        record: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "tool": YSCRIPT_TOOL,
            "raw_tool": YSCRIPT_TOOL,
            "server": "",
            "arguments": {"command": shlex.join(["yscript", *words])},
            "agent_reasoning": "",
            "timeout": f"{SCRIPT_TTL_SECONDS}s",
            "deadline_ts": time.monotonic() + SCRIPT_TTL_SECONDS,
            "context": dict(review["context"]),
            "status": "pending",
            "created_at": utc_now_iso(),
            "decision": None,
            "ask_rule_id": None,
            "consumption": None,
            "suggested_prefixes": [],
            "command_tokens": [],
            "command_prefixes": [],
            "subcommands": [],
            "python_script": review["code"],
            "review_id": review_id,
            "path_mode": None,
            "domains": [],
            "domains_unresolved": False,
            "review": None,
            "in_queue": True,
        }
        if appeal:
            record["appeal"] = appeal
        self._requests[record["id"]] = record
        review.update(request=record["id"], until=time.time() + SCRIPT_TTL_SECONDS)
        if not appeal:
            self._hide_during_review(record, time.time())
            self.review_request(record["id"])
        self._save_queue()
        self._notify_ui()
        return {"id": review_id, "status": "pending"}

    def _script_decided(self, record: dict[str, Any]) -> None:
        """Remember the decision on a submitted script."""
        review = self._reviews.get(record.get("review_id"))
        if record["tool"] != YSCRIPT_TOOL or review is None:
            return
        if record["status"] == "approved":
            # Only now does the code get the ID that runs it.
            script_id = self._script_id(review["code"].encode("utf-8"))
            script = self._accepted_script(script_id) or {
                "id": script_id, "code": review["code"], "runs": 0,
                "name": review["path"], "created_at": utc_now_iso(),
            }
            until = time.time() + SCRIPT_TTL_SECONDS
            script.update(until=until, expires_at=utc_after_iso(SCRIPT_TTL_SECONDS))
            self._scripts[script_id] = script
            review.update(until=until, rejected=None)
        elif record["status"] == "denied":
            self._script_rejected(
                record["review_id"], record["decision"]["reason"],
                "auto" in record["decision"]["labels"])

    def _script_rejected(self, review_id: str, reason: str, can_appeal: bool) -> None:
        self._reviews[review_id].update(
            until=time.time() + SCRIPT_TTL_SECONDS, rejected={"reason": reason, "can_appeal": can_appeal})

    def _reveal_request(self, req_id: str) -> None:
        with self._cond:
            record = self._requests.get(req_id)
            if record is not None and record.get("in_queue"):
                self._notify_ui()

    def _check_expiry(self, record: dict[str, Any]) -> None:
        if record["status"] == "pending" and time.monotonic() >= record["deadline_ts"]:
            record["status"] = "expired"
            record["decision"] = {
                "status": "expired",
                "decided_at": utc_now_iso(),
                "reason": "Approval request timed out",
            }
            self._script_decided(record)
            self._add_history(record["id"])
            self._save_queue()
            self._cond.notify_all()
            self._notify_ui()

    @staticmethod
    def _public_view(record: dict[str, Any]) -> dict[str, Any]:
        view = {k: v for k, v in record.items() if k not in {"deadline_ts", "_review_job"}}
        if "subcommands" in view:
            view["subcommands"] = [
                {k: v for k, v in sub.items() if k != "_review_job"}
                for sub in view["subcommands"]
            ]
        return view

    def get_request(self, req_id: str, wait_sec: float = 0.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, min(wait_sec, 30.0))
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            self._check_expiry(record)
            while record["status"] == "pending" and time.monotonic() < deadline:
                remaining = min(deadline - time.monotonic(), max(0.1, record["deadline_ts"] - time.monotonic()))
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                self._check_expiry(record)
            return self._public_view(record)

    def _rule_for_decision(
        self,
        record: dict[str, Any],
        target_sub: dict[str, Any] | None,
        action: str,
        allow_always: str | None,
        prefix: str,
        reason: str = "",
        scope: str = "all",
    ) -> Rule | None:
        """The rule a UI decision creates: whole tool, domain, prefix, or
        (allow only) this exact call for 12h. `scope` limits it to the
        request's "project" or "session"."""
        tool = record["tool"]
        args = {"command": target_sub["command"]} if target_sub is not None else record["arguments"]
        limits = self._record_scope(record)
        if scope != "all" and not limits.get(scope):
            raise ValueError(f"This request has no known {scope}" if scope in limits else "Invalid rule scope")
        base = {
            **({} if scope == "all" else {scope: limits[scope]}),
            "id": str(uuid.uuid4()),
            "tool": tool,
            "action": action,
            "hits": 1,
            "recent_hits": [int(time.time())],
            "reason": reason,
        }
        if allow_always == "tool":
            return Rule(kind="tool", **base)
        if allow_always == "domain":
            chosen = prefix.strip() or next(iter(record.get("domains") or []), "")
            return Rule(kind="domain", prefix=chosen, **{**base, "tool": "*"}) if chosen else None
        if allow_always == "prefix":
            chosen = prefix.strip() or (
                record["suggested_prefixes"][0] if record["suggested_prefixes"] else ""
            )
            if not chosen:
                return None
            if "command" in args or "CommandLine" in args:
                return Rule(kind="command_prefix", prefix=chosen, **base)
            # A deny path rule blocks reads and writes alike.
            mode = "rw" if action == "deny" else (_path_tool_level(tool) or "ro")
            return Rule(kind="path_prefix", prefix=chosen, mode=mode, **{**base, "tool": "*"})
        if action != "allow":
            return None
        # Plain Approve remembers this exact call with a 12h TTL
        return Rule(kind="exact", arguments=args, expires_at=utc_after_iso(12 * 3600), **base)

    def _apply_new_rule(
        self, rule: Rule, record: dict[str, Any], target_sub: dict[str, Any] | None
    ) -> None:
        """Decide other pending requests (and steps) that the new rule now
        governs, i.e. where it is the rule RuleStore.match picks."""

        def governs(tool: str, arguments: dict[str, Any], target: dict[str, Any]) -> bool:
            # An allow rule for the command says nothing about the directory of other calls.
            if (target.get("ask_reason") and rule.action == "allow" and rule.kind != "exact"
                    and target is not (target_sub or record)):
                return False
            winner = self.rules.match(tool, arguments, record_hit=False, **self._record_scope(other),
                                      directories=other.get("directories"), cwds=target.get("cwds"))
            return winner is not None and winner.id == rule.id

        status = "approved" if rule.action == "allow" else "denied"
        for other in self._requests.values():
            if other["status"] != "pending":
                continue
            if other["tool"] == YSCRIPT_TOOL:
                continue  # only a decision on the script itself ends it
            if status == "denied" and other is record:
                continue  # decide_request denies it itself
            other_subs = other.get("subcommands") or []
            if other_subs:
                hit = False
                for sc in other_subs:
                    if sc["status"] == "pending" and governs(other["tool"], {"command": sc["command"]}, sc):
                        sc["status"] = status
                        sc["rule_id"] = rule.id
                        sc["labels"] = [rule_label(rule)]
                        hit = True
                        if sc is not target_sub:
                            self.rules.record_hit(rule.id)
                if status == "approved" and all(sc["status"] == "approved" for sc in other_subs):
                    labels = merge_labels(*(s.get("labels") for s in other_subs))
                elif status == "denied" and hit:
                    labels = [rule_label(rule)]
                else:
                    continue
            elif other is not record and governs(other["tool"], other["arguments"], other):
                labels = [rule_label(rule)]
                self.rules.record_hit(rule.id)
            else:
                continue
            other["status"] = status
            other["in_queue"] = False
            other["decision"] = {
                "status": status,
                "decided_at": utc_now_iso(),
                "reason": rule_decision_reason(rule),
                "rule_id": rule.id,
                "labels": labels,
            }
            self._add_history(other["id"])

    def rule_matches_request(self, req_id: str, prefix: str, sub_index: int | None = None) -> bool | None:
        """Whether a typed rule would cover the request; None without such a request."""
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            subs = record.get("subcommands") or []
            target = subs[sub_index] if isinstance(sub_index, int) and 0 <= sub_index < len(subs) else None
            return bool(prefix.strip()) and self._covers(
                self._rule_for_decision(record, target, "allow", "prefix", prefix), record, target)

    def _covers(self, rule: Rule | None, record: dict[str, Any], target_sub: dict[str, Any] | None) -> bool:
        args = {"command": target_sub["command"]} if target_sub is not None else record["arguments"]
        return rule is not None and self.rules.covers(
            rule, record["tool"], args, **self._record_scope(record), directories=record.get("directories"),
            cwds=(target_sub or record).get("cwds"))

    def decide_request(
        self,
        req_id: str,
        decision_status: str,
        reason: str = "",
        allow_always: str | None = None,
        prefix: str = "",
        sub_index: int | None = None,
        lazy: bool = False,
        scope: str = "all",
        auto: bool = False,
    ) -> dict[str, Any] | None:
        """Decide from the UI; `lazy` marks an automatic decision made because
        the operator did not react (labels the decision "lazy", not "click").
        `auto` marks a verdict of the AI review that the server applies itself;
        of all denials, the agent can appeal only such a one.
        A rule created by the decision applies to `scope`: "all", "project" or "session"."""
        if decision_status not in {"approved", "denied"}:
            raise ValueError("invalid_decision")
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            self._check_expiry(record)
            if record["status"] not in {"pending", "expired", "cancelled"} and not record.get("in_queue"):
                return self._public_view(record)

            subcommands: list[dict[str, Any]] = record.get("subcommands") or []
            target_sub: dict[str, Any] | None = None
            if subcommands and sub_index is not None:
                if 0 <= sub_index < len(subcommands):
                    target_sub = subcommands[sub_index]

            created_rule: dict[str, Any] | None = None
            one_time = (
                target_sub.get("python_script") is not None if target_sub is not None
                else record.get("python_script") is not None
                    or any(sc.get("python_script") is not None for sc in subcommands)
            )
            # Long Python scripts never create approval rules, and calls whose
            # code may change later only the prefix or tool rule asked for.
            # Denials create a rule only when one was asked for
            # (tool/domain/prefix); the deny reason becomes the rule's reason
            # for later matches.
            new_rule: Rule | None = None
            if allow_always not in {"tool", "domain", "prefix"}:
                one_time = one_time or bool((target_sub or record).get("one_time"))
            if record["tool"] == YSCRIPT_TOOL:
                pass  # the decision covers this script only
            elif decision_status == "approved" and not one_time:
                new_rule = self._rule_for_decision(record, target_sub, "allow", allow_always, prefix, scope=scope)
            elif decision_status == "denied" and allow_always in {"tool", "domain", "prefix"}:
                new_rule = self._rule_for_decision(
                    record, target_sub, "deny", allow_always, prefix, reason.strip(), scope)
            if new_rule is not None and allow_always == "prefix" and not self._covers(new_rule, record, target_sub):
                raise ValueError("The rule does not match this request")
            if new_rule is not None:
                created_rule = self.rules.add_rule(new_rule).to_dict()
                self._apply_new_rule(Rule.from_dict(created_rule), record, target_sub)

            target = target_sub if target_sub is not None else record
            if decision_status == "denied" and not reason.strip():
                reason = target.get("ask_reason") or self.rules.reason_of(target.get("ask_rule_id"))
            review = target.get("review")
            own_labels = merge_labels(
                ["ai-review"] if isinstance(review, dict) and review.get("status") == "done" and review.get("decision") else [],
                ["auto" if auto else "lazy" if lazy else "click"],
                [] if created_rule is None else ["new-12h" if created_rule.get("kind") == "exact" else "new-rule"],
            )
            if auto and decision_status == "denied" and record["tool"] != YSCRIPT_TOOL:
                review_id = self._new_review_id(target["python_script"], "python3 -c", record.get("context") or {})
                self._script_rejected(review_id, reason.strip(), True)
                reason = f"{reason.strip()} {APPEAL_HINT.format(review_id=review_id)}".strip()

            if target_sub is not None:
                target_sub["status"] = decision_status
                target_sub["labels"] = own_labels
                if created_rule is not None:
                    target_sub["rule_id"] = created_rule["id"]
                if decision_status == "denied":
                    record["status"] = "denied"
                    record["in_queue"] = False
                    record["decision"] = {
                        "status": "denied",
                        "decided_at": utc_now_iso(),
                        "reason": reason.strip() or f"Denied subcommand: {target_sub['command']}",
                        "labels": own_labels,
                    }
                    if created_rule is not None:
                        record["decision"]["rule_id"] = created_rule["id"]
                    self._add_history(req_id)
                elif all(sc["status"] == "approved" for sc in subcommands):
                    record["status"] = "approved"
                    record["in_queue"] = False
                    record["decision"] = {
                        "status": "approved",
                        "decided_at": utc_now_iso(),
                        "reason": reason.strip() or "All subcommands approved",
                        "labels": merge_labels(*(sc.get("labels") for sc in subcommands)),
                    }
                    if created_rule is not None:
                        record["decision"]["rule_id"] = created_rule["id"]
                    self._add_history(req_id)
                self._save_queue()
                self._cond.notify_all()
                self._notify_ui()
                return self._public_view(record)

            record["status"] = decision_status
            record["in_queue"] = False
            record["decision"] = {
                "status": decision_status,
                "decided_at": utc_now_iso(),
                "reason": reason.strip() or (
                    "Approved in UI" if decision_status == "approved" else "Denied in UI"
                ),
                "labels": own_labels,
            }
            if created_rule is not None:
                record["decision"]["rule_id"] = created_rule["id"]
            self._script_decided(record)
            self._add_history(req_id)
            self._save_queue()
            self._cond.notify_all()
            self._notify_ui()
            return self._public_view(record)

    def review_request(self, req_id: str, sub_index: int | None = None) -> dict[str, Any] | None:
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            target: dict[str, Any] = record
            if sub_index is not None:
                subs = record.get("subcommands") or []
                if not isinstance(sub_index, int) or sub_index < 0 or sub_index >= len(subs):
                    raise ValueError("Invalid sub_index")
                target = subs[sub_index]
            script = target.get("python_script")
            if not isinstance(script, str) or not script:
                raise ValueError("Not a reviewable Python script")
            if self.remote_review and (record["status"] != "pending" or target["status"] != "pending"):
                return self._public_view(record)
            existing = target.get("review")
            if isinstance(existing, dict) and existing.get("status") == "running":
                return self._public_view(record)
            context = record.get("context") or {}
            previous = review_history(existing)
            agent, agent_why = self._pick_review_agent(context, previous)
            target["review"] = {
                "status": "running",
                "started_at": utc_now_iso(),
                "summary": "Reviewing script...",
                "agent": agent,
                "agent_reason": agent_why,
                "previous_agents": previous,
            }
            if self.remote_review:
                target["_review_job"] = {
                    "id": uuid.uuid4().hex,
                    "expires_at": time.time() + REVIEW_JOB_TIMEOUT,
                    "lease": None,
                    "lease_until": 0,
                }
                try:
                    self._save_queue(required=True)
                except OSError:
                    target.pop("_review_job")
                    self._finish_review(record, target, {"status": "error", "summary": "Could not save review job."})
                self._cond.notify_all()
                self._notify_ui()
                return self._public_view(record)
            review_cmd = [*self.review_cmd, "--agent", agent]
            cwd = str(context.get("cwd") or "")
            if cwd:
                review_cmd += ["--cwd", cwd]
            self._notify_ui()

        def _finish() -> None:
            # Only record the verdict: a local review, unlike one by the Yolodesk Agent,
            # also reports its own failure as a rejection.
            verdict = run_python_review(review_cmd, script)
            with self._cond:
                self._finish_review(record, target, {"status": "done", **verdict})
                self._save_queue()
                self._notify_ui()

        threading.Thread(target=_finish, daemon=True).start()
        return self._public_view(record)

    @staticmethod
    def _finish_review(record: dict[str, Any], target: dict[str, Any], result: dict[str, Any]) -> None:
        prior = target["review"]
        target["review"] = {
            **result,
            "finished_at": utc_now_iso(),
            "agent": prior.get("agent"),
            "agent_reason": prior.get("agent_reason"),
            "previous_agents": prior.get("previous_agents") or [],
        }
        if not any(
            entry["status"] == "pending" and (entry.get("review") or {}).get("status") == "running"
            for entry in [record, *(record.get("subcommands") or [])]
        ):
            record["ui_visible_after"] = 0.0

    def _apply_review(self, record: dict[str, Any], target: dict[str, Any]) -> None:
        """Apply a rejection, or an acceptance with high confidence. The rest waits for the
        operator: other acceptances, failed reviews and appeals."""
        review = target["review"]
        if record.get("appeal") or review["status"] != "done":
            return
        if review["decision"] == "approved" and review.get("confidence") != "high":
            return
        self.decide_request(
            record["id"], review["decision"], review["deny_reason"] or "Auto-accepted after review",
            sub_index=None if target is record else target["index"], auto=True)

    def _review_jobs(self):
        for record in self._requests.values():
            for target in [record, *(record.get("subcommands") or [])]:
                if job := target.get("_review_job"):
                    yield record, target, job

    @staticmethod
    def _review_pending(record: dict[str, Any], target: dict[str, Any]) -> bool:
        return (
            record.get("in_queue") and record["status"] == "pending"
            and target["status"] == "pending" and target["review"]["status"] == "running"
            and time.monotonic() < record["deadline_ts"]
        )

    def expire_review_jobs(self) -> None:
        with self._cond:
            now = time.time()
            changed = False
            for record, target, job in self._review_jobs():
                if target["review"]["status"] == "running" and job["expires_at"] <= now:
                    self._finish_review(record, target, {
                        "status": "error", "summary": "Review timed out waiting for the agent.",
                    })
                    changed = True
            if changed:
                self._save_queue()
                self._cond.notify_all()
                self._notify_ui()

    @staticmethod
    def _review_matches_host(record: dict[str, Any], hostname: str | None) -> bool:
        if not hostname:
            return True
        source_host = (record.get("context") or {}).get("source_host")
        if source_host:
            return source_host == hostname
        return not hostname.startswith("vm:")

    def claim_review_job(
        self, wait: float = REVIEW_POLL_SECONDS, *, hostname: str | None = None,
    ) -> dict[str, Any] | None:
        until = time.monotonic() + wait
        with self._cond:
            while True:
                now = time.time()
                available = None
                wake_in = until - time.monotonic()
                for record, target, job in self._review_jobs():
                    if job["expires_at"] <= now or not self._review_pending(record, target):
                        continue
                    if not self._review_matches_host(record, hostname):
                        continue
                    if job["lease_until"] > now:
                        available = None
                        wake_in = min(wake_in, job["lease_until"] - now)
                        break
                    if available is None:
                        available = record, target, job
                if available is not None:
                    record, target, job = available
                    # After `cd`, a script does not run in the directory of the call.
                    cwds = target.get("cwds", [(record.get("context") or {}).get("cwd")])
                    leased = {
                        **job, "lease": uuid.uuid4().hex,
                        "lease_until": min(now + REVIEW_LEASE_SECONDS, job["expires_at"]),
                    }
                    target["_review_job"] = leased
                    try:
                        self._save_queue(required=True)
                    except OSError:
                        target["_review_job"] = job
                        raise
                    return {
                        "id": job["id"], "type": "review_python",
                        "lease": leased["lease"], "lease_until": leased["lease_until"],
                        "agent": target["review"]["agent"], "code": target["python_script"],
                        "cwd": str(cwds[0] or "") if cwds and len(cwds) == 1 else "",
                    }
                if wake_in <= 0:
                    return None
                self._cond.wait(wake_in)

    def submit_review_result(self, job_id: str, payload: dict[str, Any]) -> HTTPStatus:
        with self._cond:
            for record, target, job in self._review_jobs():
                if job["id"] != job_id:
                    continue
                if job["lease"] is None or payload.get("lease") != job["lease"]:
                    return HTTPStatus.CONFLICT
                if job.get("completed"):
                    return HTTPStatus.OK
                if not self._review_pending(record, target) or job["lease_until"] <= time.time():
                    return HTTPStatus.CONFLICT
                if payload.get("failed") is True:
                    summary = "Review agent could not complete the job."
                    error = payload.get("error")
                    if isinstance(error, str) and (error := " ".join(error.split())[:500]):
                        summary = f"Review agent could not complete the job: {error}"
                    result = {"status": "error", "summary": summary}
                else:
                    result = {"status": "done", **normalize_review(payload.get("result"))}
                prior = target["review"]
                visible_after = record.get("ui_visible_after", 0.0)
                self._finish_review(record, target, result)
                job["completed"] = True
                try:
                    self._save_queue(required=True)
                except OSError:
                    target["review"] = prior
                    record["ui_visible_after"] = visible_after
                    del job["completed"]
                    raise
                self._apply_review(record, target)
                self._cond.notify_all()
                self._notify_ui()
                return HTTPStatus.OK
        return HTTPStatus.NOT_FOUND

    def _pick_review_agent(self, context: dict[str, Any], previous: list[str] | None = None) -> tuple[str, str]:
        data = self.usage.snapshot().get("data") if self.usage is not None else None
        runtime = str(context.get("runtime") or "")
        model = context.get("model")
        if not isinstance(model, str) or not model:
            # AAP clients do not send the model; the session metadata records the one chosen at launch.
            model = self._session_model(runtime, context.get("session_id"))
        return choose_review_agent(runtime, data, model, previous=previous)

    def agent_presets(self) -> dict[str, tuple[str, str, str | None]]:
        """The built-in agent presets and the user's OpenRouter ones."""
        return {**AGENT_PRESETS, **{
            name: ("openrouter", "pi", f"openrouter/{model}")
            for name, model in self.openrouter.presets().items()
        }}

    def _session_metadata(self, runtime: str, session_id: Any) -> dict[str, Any]:
        """Metadata of the reported or launched session the request comes from, or {}."""
        return self._find_session(runtime, session_id) or {}

    def _find_session(self, runtime: str, session_id: Any) -> dict[str, Any] | None:
        """Metadata of a reported or launched session, None if it is not known."""
        if self.usage is None or not isinstance(session_id, str) or not session_id:
            return None
        runtime = {"agy": "antigravity", "claude-code": "claude"}.get(runtime, runtime)
        for session in self.usage.sessions_snapshot()["sessions"]:
            if session.get("runtime") == runtime and session.get("session_id") == session_id.lower():
                return session.get("metadata") or {}
        return self._launched_sessions.get((runtime, session_id.lower()))

    def _wait_for_session(self, context: dict[str, Any]) -> None:
        """Give the agent a moment to name a new session, once per session, so that its first
        requests get its project and directories. Call without holding the lock."""
        runtime, session_id = str(context.get("runtime") or ""), self._session_id(context)
        key = (runtime, session_id)
        if (self.usage is None or not re.fullmatch(SESSION_ID_PATTERN, session_id)
                or key in self._unknown_sessions):
            return
        deadline = time.monotonic() + SESSION_WAIT_SECONDS
        while self._find_session(runtime, session_id) is None:
            if not self.usage.active_hosts():
                return  # no agent is there to name it
            if time.monotonic() >= deadline:
                self._unknown_sessions.append(key)
                return
            time.sleep(0.1)

    def add_launched_session(self, runtime: str, session: Any) -> None:
        """Keep the metadata of a session its agent has just launched. Raises ValueError."""
        identifier = session.get("session_id") if isinstance(session, dict) else None
        if not isinstance(identifier, str) or not re.fullmatch(SESSION_ID_PATTERN, identifier):
            raise ValueError("Invalid launched session")
        self._launched_sessions[runtime, identifier.lower()] = validate_session_metadata(session.get("metadata"))
        while len(self._launched_sessions) > 100:
            del self._launched_sessions[next(iter(self._launched_sessions))]

    def _session_model(self, runtime: str, session_id: Any) -> str | None:
        model = self._session_metadata(runtime, session_id).get("model")
        return model if isinstance(model, str) and re.fullmatch(SESSION_MODEL_PATTERN, model) else None

    @staticmethod
    def _session_id(context: dict[str, Any]) -> str:
        session_id = context.get("session_id") or context.get("thread_id") or context.get("conversation_id")
        return session_id.strip().lower() if isinstance(session_id, str) and len(session_id) <= 200 else ""

    def _record_scope(self, record: dict[str, Any]) -> dict[str, str]:
        """The project and session that scoped rules compare a request with."""
        return {
            "project": record.get("project") or "",
            "session": self._session_id(record.get("context") or {}),
        }

    def _request_session(self, context: dict[str, Any]) -> tuple[str, str]:
        """Project and agent preset of the session a request comes from, kept on the record
        so the history log still names them after the session leaves the recent list."""
        session_id = context.get("session_id") or context.get("thread_id") or context.get("conversation_id")
        metadata = self._session_metadata(str(context.get("runtime") or ""), session_id)
        project = metadata.get("project")
        agent_preset = metadata.get("agent_preset") or metadata.get("preset")
        return (
            project.strip()[:200] if isinstance(project, str) else "",
            agent_preset if isinstance(agent_preset, str) and agent_preset in self.agent_presets() else "",
        )

    def _directory_objection(self, rule: Rule | None, ask_rule_id: str | None, reason: str) -> str:
        """`reason`, unless something stronger than the directory check decides: a deny rule,
        an accept of this exact call or an ask-deny rule with its own reason."""
        if rule is not None and (rule.action == "deny" or rule.kind == "exact"):
            return ""
        return "" if ask_rule_id and self.rules.action_of(ask_rule_id) == "ask-deny" else reason

    def _directory_reason(self, possible: set[str] | None, scope: dict[str, Any]) -> str:
        """Why a command needs consent for the directory it runs in, or "". Commands may
        run in a home directory itself and wherever a rule allows reading."""
        for path in sorted(possible or ()):
            if HOME_DIRECTORY.fullmatch(path):
                continue
            rule = self.rules.match("read", {"file_path": path}, record_hit=False, **scope)
            if rule is None or rule.action != "allow":
                return f"Commands may not run in {path}. {DIRECTORY_HINT}"
        return "" if possible else f"It is not clear in which directory this command runs. {DIRECTORY_HINT}"

    def _request_directories(self, context: dict[str, Any], project: str) -> Directories:
        """What `<workdir>` and `<gitdir>` stand for in rules: ~/yolo/<session ID>, and the
        clones of the project's repositories in ~/git. Agents can edit the metadata file, so
        the workspace it names counts only if it is the one of this session."""
        session_id = self._session_id(context)
        workspace = self._session_metadata(str(context.get("runtime") or ""), session_id).get("workspace")
        if not isinstance(workspace, str) or not re.fullmatch(SESSION_ID_PATTERN, session_id):
            return {}
        match = re.fullmatch(
            rf"(/root|/(?:home|Users)/(?!\.\.?/)[A-Za-z0-9._-]+)/yolo/{session_id}", workspace)
        if match is None:
            return {}
        repos = [repo for item in self.projects.list_projects()
                 if project and item["name"].strip().casefold() == project.casefold() for repo in item["repos"]]
        return {
            WORKDIR_TOKEN: [workspace],
            **({GITDIR_TOKEN: [f"{match[1]}/git/{repo}" for repo in repos]} if repos else {}),
        }

    def consume_request(
        self, req_id: str, idempotency_key: str
    ) -> tuple[dict[str, Any] | None, int, str | None]:
        """Consume an approval once (AAP consume).

        Returns (record, http_status, error_code). Repeating with the key that
        consumed it returns the request again; any other key gets already_consumed.
        """
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None, HTTPStatus.NOT_FOUND, "request_not_found"
            self._check_expiry(record)
            if record["status"] != "approved":
                return None, HTTPStatus.CONFLICT, "not_approved"
            if record["consumption"] is not None:
                if self._consume_keys.get(req_id) == idempotency_key:
                    return self._public_view(record), HTTPStatus.OK, None
                return None, HTTPStatus.CONFLICT, "already_consumed"
            expires_at = aap_approval_expires_at(record["decision"]["decided_at"])
            if datetime.now(timezone.utc) >= _iso_to_datetime(expires_at):
                return None, HTTPStatus.CONFLICT, "approval_expired"
            record["consumption"] = {"consumed_at": utc_now_iso()}
            self._consume_keys[req_id] = idempotency_key
            self._save_queue()
            self._notify_ui()
            return self._public_view(record), HTTPStatus.OK, None

    def report_outcome(
        self, req_id: str, payload: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, int, str | None]:
        """Record the agent-reported result of a consumed approval (AAP outcome).

        Returns (record, http_status, error_code). Never changes status or decision.
        """
        extra = set(payload) - {"status", "note"}
        if extra:
            return None, HTTPStatus.BAD_REQUEST, "unknown_field"
        status = payload.get("status")
        if status not in ("succeeded", "failed"):
            return None, HTTPStatus.BAD_REQUEST, "invalid_status"
        note = payload.get("note")
        if note is not None and (not isinstance(note, str) or not 1 <= len(note) <= 1000):
            return None, HTTPStatus.BAD_REQUEST, "invalid_note"
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None, HTTPStatus.NOT_FOUND, "request_not_found"
            consumption = record.get("consumption")
            if record["status"] != "approved" or consumption is None:
                return self._public_view(record), HTTPStatus.CONFLICT, "not_consumed"
            existing = consumption.get("outcome")
            if existing is not None:
                if existing.get("status") == status and existing.get("note") == note:
                    return self._public_view(record), HTTPStatus.OK, None
                return self._public_view(record), HTTPStatus.CONFLICT, "outcome_conflict"
            outcome: dict[str, Any] = {"status": status, "reported_at": utc_now_iso()}
            if note is not None:
                outcome["note"] = note
            consumption["outcome"] = outcome
            self._save_queue()
            self._notify_ui()
            return self._public_view(record), HTTPStatus.OK, None

    def cancel_request(self, req_id: str) -> dict[str, Any] | None:
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            if record["status"] == "pending":
                record["status"] = "cancelled"
                record["decision"] = {
                    "status": "cancelled",
                    "decided_at": utc_now_iso(),
                    "reason": "Cancelled by agent",
                }
                self._add_history(record["id"])
                self._save_queue()
                self._cond.notify_all()
                self._notify_ui()
            return self._public_view(record)

    def ui_state(self) -> dict[str, Any]:
        with self._cond:
            for r in list(self._requests.values()):
                self._check_expiry(r)
            pending = [
                self._public_view(r)
                for r in self._requests.values()
                if r.get("in_queue", r["status"] == "pending")
                and (
                    r["status"] != "pending"
                    or time.time() >= r.get("ui_visible_after", 0.0)
                )
            ]
            pending.sort(key=lambda r: r["created_at"])
            history = [
                self._public_view(self._requests[rid])
                for rid in self._history
                if rid in self._requests
            ]
            return {
                "pending": pending,
                "history": history[:500],
                "rules": self.rules.list_rules(),
                "scripts": [
                    {k: v for k, v in script.items() if k != "until"}
                    for script_id in list(self._scripts)
                    if (script := self._accepted_script(script_id)) is not None
                ],
                "projects": self.projects.list_projects(),
                "agent_presets": agent_presets_view(self.agent_presets()),
            }


def agent_presets_view(presets: dict[str, tuple[str, str, str | None]]) -> dict[str, dict[str, str | None]]:
    return {
        name: {"provider": provider, "runtime": runtime, "model": model}
        for name, (provider, runtime, model) in presets.items()
    }
