#!/usr/bin/env python3
"""GitHub Copilot CLI preToolUse hook: ask Yolodesk's AAP API before every tool call.

pi_yolodesk_extension.js runs it for Pi too, with the runtime "pi" as its argument.

aap has no Copilot runtime, so this adapter speaks the AAP HTTP API itself and
tags requests with runtime "copilot". Copilot passes the event as JSON on stdin
and takes {"permissionDecision": "allow" | "deny"} on stdout. It denies a call
whose hook fails but runs one whose hook times out, so the hook file gives this
script more time than an approval may take, and every error here ends in deny.

Configuration: ~/.config/yolodesk-agent/copilot-aap.json with base_url (the AAP
root, ending in /api/aap) and instance_token, written by the VM setup script.
"""

import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
import uuid

APPROVAL_TIMEOUT_SECONDS = 7 * 24 * 3600
POLL_WAIT_SECONDS = 30
RETRY_SECONDS = 5
FAIL_CLOSED = ("Yolodesk's approval gate could not return a decision for this tool call, so it "
               "was not run (fail closed). Do not attempt this action through any other means.")


def config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "yolodesk-agent" / "copilot-aap.json"


def load_config(path=None):
    data = json.loads((path or config_path()).read_text(encoding="utf-8"))
    base_url, token = data.get("base_url"), data.get("instance_token")
    if not (isinstance(base_url, str) and base_url.startswith(("http://", "https://"))
            and isinstance(token, str) and token):
        raise ValueError("copilot-aap.json needs base_url and instance_token")
    return base_url.rstrip("/"), token


def tool_call(event):
    """(tool, arguments, session_id, cwd) from a preToolUse event in Copilot or Claude Code field names."""
    tool = event.get("toolName") or event.get("tool_name")
    if not isinstance(tool, str) or not tool:
        raise ValueError("event has no tool name")
    arguments = event.get("toolArgs", event.get("tool_input"))
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except ValueError:
            arguments = {"input": arguments}
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        arguments = {"input": arguments}
    session_id = event.get("sessionId") or event.get("session_id")
    cwd = event.get("cwd")
    return tool, arguments, session_id if isinstance(session_id, str) else None, cwd if isinstance(cwd, str) else None


def tool_call_model(event):
    """Model that made this tool call, from the session's event log, or None.

    With "auto" Copilot picks the model itself, so only the log names it. Copilot
    logs the assistant message with its tool calls before running the hook. The
    log is undocumented: anything unexpected means no model, never a failure.
    """
    session_id = event.get("sessionId") or event.get("session_id")
    if not isinstance(session_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", session_id):
        return None
    home = Path(os.environ.get("COPILOT_HOME") or os.path.expanduser("~/.copilot"))
    call_id = event.get("toolCallId") or event.get("tool_use_id")
    latest = None
    try:
        with (home / "session-state" / session_id / "events.jsonl").open(encoding="utf-8", errors="replace") as log:
            for line in log:
                if '"assistant.message"' not in line and '"session.auto_mode_resolved"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                data = entry.get("data") if isinstance(entry, dict) else None
                if not isinstance(data, dict):
                    continue
                if entry.get("type") == "assistant.message":
                    model = data.get("model")
                elif entry.get("type") == "session.auto_mode_resolved":
                    model = data.get("chosenModel")
                else:
                    continue
                if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}", model):
                    continue
                calls = data.get("toolRequests")
                if call_id and isinstance(calls, list) and any(
                    isinstance(call, dict) and call.get("toolCallId") == call_id for call in calls
                ):
                    return model
                if not entry.get("agentId"):
                    latest = model
    except OSError:
        return None
    # A subagent may run on another model than the session: do not guess for it.
    return None if event.get("agentId") or event.get("agent_id") else latest


def request_json(method, url, token, body=None, idempotency_key=None, timeout=15):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    with urlopen(Request(url, data=data, headers=headers, method=method), timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def decide(event, base_url, token, *, runtime="copilot", now=time.monotonic, sleep=time.sleep,
           http=request_json):
    """Return (decision, reason). Never raises for a transport error: it retries, then denies."""
    tool, arguments, session_id, cwd = tool_call(event)
    context = {"runtime": runtime}
    if session_id:
        context["session_id"] = session_id
    if cwd:
        context["cwd"] = cwd
    model = tool_call_model(event) if runtime == "copilot" else event.get("model")
    if model:
        context["model"] = model
    payload = {"tool": tool, "arguments": arguments, "context": context,
               "timeout": f"{APPROVAL_TIMEOUT_SECONDS}s"}
    deadline = now() + APPROVAL_TIMEOUT_SECONDS
    create_key = str(uuid.uuid4())

    def call(method, url, body=None, key=None, timeout=15):
        # Retry while Yolodesk is unreachable (e.g. restarting); requests survive restarts.
        while True:
            try:
                return http(method, url, token, body, key, timeout)
            except HTTPError:
                raise
            except (URLError, OSError, ValueError):
                if now() + RETRY_SECONDS >= deadline:
                    raise
                sleep(RETRY_SECONDS)

    record = call("POST", f"{base_url}/v1/requests", payload, create_key)
    request_id = record.get("id")
    if not isinstance(request_id, str) or not request_id:
        return "deny", FAIL_CLOSED
    while record.get("status") == "pending":
        if now() >= deadline:
            return "deny", "Yolodesk approval timed out; the call was not run."
        record = call("GET", f"{base_url}/v1/requests/{quote(request_id)}?wait={POLL_WAIT_SECONDS}s",
                      timeout=POLL_WAIT_SECONDS + 15)
    decision = record.get("decision") if isinstance(record.get("decision"), dict) else {}
    note = decision.get("note") if isinstance(decision.get("note"), str) else ""
    if record.get("status") != "approved":
        return "deny", note or f"Yolodesk {record.get('status') or 'did not approve'} this tool call."
    # An approval is single-use: consume it before the tool runs.
    call("POST", f"{base_url}/v1/requests/{quote(request_id)}/consume", None, str(uuid.uuid4()))
    return "allow", note


def main(stdin=sys.stdin, stdout=sys.stdout, runtime="copilot"):
    try:
        event = json.loads(stdin.read() or "{}")
        if not isinstance(event, dict):
            raise ValueError("event is not an object")
        base_url, token = load_config()
        decision, reason = decide(event, base_url, token, runtime=runtime)
    except Exception as exc:  # fail closed on anything unexpected
        print(f"yolodesk copilot hook: {type(exc).__name__}: {exc}", file=sys.stderr)
        decision, reason = "deny", FAIL_CLOSED
    out = {"permissionDecision": decision}
    if reason:
        out["permissionDecisionReason"] = reason
    stdout.write(json.dumps(out) + "\n")
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(runtime="pi" if sys.argv[1:] == ["pi"] else "copilot"))
