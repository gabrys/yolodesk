"""Tool names, and the paths and web domains their calls touch."""

from __future__ import annotations

import json
import os
import re
from typing import Any
import urllib.parse

from yolodesk_server.common import SESSION_ID_PATTERN
from yolodesk_server.shell import _match_token_wildcard

# Canonical tool names across runtimes (Claude Code, Codex, Antigravity, Copilot CLI).
# Copilot's edit, glob, grep and web_fetch already use the canonical names. Its
# write_bash types into a running shell, so it stays unmapped and asks every time.
TOOL_ALIASES: dict[str, str] = {
    # Shell execution
    "Bash": "run",
    "run_command": "run",
    "bash": "run",
    # Copilot CLI
    "view": "read",
    "create": "write",
    "ask_user": "ask",
    "task": "subagent",
    "read_bash": "manage_task",
    "stop_bash": "manage_task",
    "list_bash": "manage_task",
    # File read (ro)
    "Read": "read",
    "read_file": "read",
    "view_file": "read",
    "view_image": "read",
    # File search / list (ro)
    "Glob": "glob",
    "find_by_name": "glob",
    "Grep": "grep",
    "grep_search": "grep",
    "rg": "grep",
    # File edit / write (rw)
    "Edit": "edit",
    "MultiEdit": "edit",
    "edit_file": "edit",
    "replace_file_content": "edit",
    "multi_replace_file_content": "edit",
    "Write": "write",
    "write_file": "write",
    "write_to_file": "write",
    # User questions
    "AskUserQuestion": "ask",
    "ask_question": "ask",
    "request_user_input": "ask",
    "request_user_input_async": "ask",
    # Web
    "WebFetch": "web_fetch",
    "read_url_content": "web_fetch",
    "search_web": "web_search",
    "WebSearch": "web_search",
    # Background tasks & subagents
    "TaskStop": "manage_task",
    "TaskOutput": "manage_task",
    "Agent": "subagent",
    "Task": "subagent",
    "invoke_subagent": "subagent",
    "spawn_agent": "subagent",
}


def canonical_tool(tool: str) -> str:
    return TOOL_ALIASES.get(tool, tool)


def request_tool(tool: str, arguments: dict[str, Any]) -> str:
    """Canonical tool of a request. Claude Code's Monitor runs `command` in the
    same shell as Bash, so it counts as "run". It can open a WebSocket (`ws`)
    instead; that is no shell command and stays "Monitor", so that a rule
    allowing all of "run" does not let it reach any URL."""
    if tool == "Monitor" and "ws" not in arguments and isinstance(arguments.get("command"), str):
        return "run"
    return canonical_tool(tool)


READ_PATH_TOOLS = {"read", "glob", "grep", "list_dir"}
WRITE_PATH_TOOLS = {"edit", "write", "NotebookEdit", "apply_patch"}
SESSION_METADATA_TOOLS = {"read", "write", "edit"}
SESSION_METADATA_FILE_REASON = "Built-in rule: session metadata file"


def _path_tool_level(tool: str) -> str | None:
    tool = canonical_tool(tool)
    if tool in READ_PATH_TOOLS:
        return "ro"
    if tool in WRITE_PATH_TOOLS:
        return "rw"
    return None


PATH_ARG_KEYS = ("Path", "file_path", "path", "TargetFile", "DirectoryPath", "SearchPath")


def _extract_path_arg(arguments: dict[str, Any]) -> str | None:
    for key in PATH_ARG_KEYS:
        val = arguments.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def is_session_metadata_file_access(tool: str, arguments: dict[str, Any]) -> bool:
    """Built-in non-materialized allow rule for reading/writing session metadata
    JSON files in <state_home>/yolodesk-agent/sessions/<uuid>.json."""
    if canonical_tool(tool) not in SESSION_METADATA_TOOLS:
        return False
    path_val = _extract_path_arg(arguments)
    if not isinstance(path_val, str):
        return False
    raw = path_val.strip()
    if not raw or any(ch in raw for ch in ("\0", "\r", "\n")):
        return False
    home_rel = raw.startswith("~/")
    if home_rel:
        parts = [p for p in raw[2:].split("/") if p]
    elif raw.startswith("/"):
        parts = [p for p in raw.split("/") if p]
    else:
        return False
    if any(p in (".", "..") for p in parts) or len(parts) < 3:
        return False
    if parts[-3] != "yolodesk-agent" or parts[-2] != "sessions":
        return False
    filename = parts[-1]
    if not filename.endswith(".json"):
        return False
    if not re.fullmatch(SESSION_ID_PATTERN, filename[:-5].lower()):
        return False
    prefix = parts[:-3]
    if home_rel:
        return prefix == [".local", "state"]
    if (
        (len(prefix) == 4 and prefix[0] in {"home", "Users"} and prefix[2:] == [".local", "state"])
        or prefix == ["root", ".local", "state"]
    ):
        return True
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state.startswith("/"):
        xdg_parts = [p for p in xdg_state.split("/") if p]
        if xdg_parts and not any(p in (".", "..") for p in xdg_parts) and prefix == xdg_parts:
            return True
    return False


_DOMAIN_HOST = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_SITE_OPERATOR = re.compile(r"(?:^|\s)site:\s*(?:https?://)?([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)", re.IGNORECASE)
# Codex webrun operations that name a page by `ref_id` (a URL, or a reference
# like "turn0search3" to an earlier search result) and ones that send a query.
WEBRUN_PAGE_OPS = ("open", "find", "click", "screenshot")
WEBRUN_QUERY_OPS = ("search_query", "image_query")
WEBRUN_OPTION_KEYS = {"response_length"}
WEB_TOOLS = {"webrun", "web_search", "web_fetch"}


def _url_host(value: Any) -> str | None:
    if not isinstance(value, str) or not re.match(r"(?i)\s*https?://", value):
        return None
    try:
        host = urllib.parse.urlsplit(value.strip()).hostname
    except ValueError:
        return None
    return host.rstrip(".").lower() if host else None


def _domain_host(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    host = _url_host(s)
    if host is not None:
        return host
    s = s.rstrip(".").lower()
    return s if _DOMAIN_HOST.match(s) else None


def extract_web_domains(tool: str, arguments: dict[str, Any]) -> tuple[list[str], bool]:
    """Domains a web tool call reaches, and whether part of it reaches
    somewhere unknown (an unrestricted search, a result reference instead of
    a URL, an unrecognised operation). Allow domain rules only cover calls
    with no unknown part; deny domain rules fire on any listed domain."""
    tool = canonical_tool(tool)
    domains: list[str] = []
    unresolved = False

    def add(host: str | None) -> None:
        nonlocal unresolved
        if host:
            if host not in domains:
                domains.append(host)
        else:
            unresolved = True

    if tool == "web_search":
        q = arguments.get("query")
        sites = _SITE_OPERATOR.findall(q) if isinstance(q, str) else []
        dom = arguments.get("domain")
        allowed = arguments.get("allowed_domains")
        if isinstance(dom, str) and dom.strip():
            add(_domain_host(dom))
            for s in sites:
                add(s.rstrip(".").lower())
            if len(sites) > 1:
                unresolved = True
        elif isinstance(allowed, list) and allowed:
            for d in allowed:
                add(_domain_host(d))
            for s in sites:
                add(s.rstrip(".").lower())
            if len(sites) > 1:
                unresolved = True
        else:
            add(sites[0].rstrip(".").lower() if len(sites) == 1 else None)
    elif tool == "web_fetch":
        add(_url_host(arguments.get("url") or arguments.get("Url")))
    elif tool == "webrun":
        for key, items in arguments.items():
            if key in WEBRUN_OPTION_KEYS:
                continue
            if key not in WEBRUN_PAGE_OPS + WEBRUN_QUERY_OPS or not isinstance(items, list):
                unresolved = True
                continue
            for item in items:
                item = item if isinstance(item, dict) else {}
                if key in WEBRUN_PAGE_OPS:
                    add(_url_host(item.get("ref_id")))
                else:
                    q = item.get("q")
                    sites = _SITE_OPERATOR.findall(q) if isinstance(q, str) else []
                    # One site: keeps the search on that site; with several
                    # (or none) results may come from anywhere.
                    add(sites[0].rstrip(".").lower() if len(sites) == 1 else None)
    else:
        unresolved = True
    return domains, unresolved


WEBRUN_SEARCH_REASON = (
    "Every web search must name exactly one site with a `site:` operator "
    "(with a colon), e.g. `site:docs.python.org asyncio timeout`, so it can be "
    "checked against the allowed domains. To search several sites, send a "
    "separate query per site. Rejected queries: "
)


WEBRUN_REF_REASON = (
    "Open, find, click and screenshot need the page's full http(s) URL as "
    "`ref_id`, not a result reference like turn0search3, so its domain can be "
    "checked against the allowed domains. Take the URL from the search "
    "results. Rejected ref_ids: "
)


def web_domain_error(tool: str, arguments: dict[str, Any]) -> str:
    """Deny reason for a web search or webrun call whose domain cannot be
    known: a search without a domain / allowed_domains / single `site:`, or a
    webrun page op whose `ref_id` is not a URL (e.g. turn0search3).
    "" when every part names its domain."""
    tool = canonical_tool(tool)
    if tool == "web_search":
        domains, unresolved = extract_web_domains(tool, arguments)
        if domains and not unresolved:
            return ""
        return WEBRUN_SEARCH_REASON + json.dumps(arguments.get("query"), ensure_ascii=False)
    if tool != "webrun":
        return ""

    def items(keys: tuple[str, ...]) -> list[dict[str, Any]]:
        out = []
        for key in keys:
            val = arguments.get(key)
            out += [i if isinstance(i, dict) else {} for i in (val if isinstance(val, list) else [])]
        return out

    bad_q = [i.get("q") for i in items(WEBRUN_QUERY_OPS)
             if not isinstance(i.get("q"), str) or len(_SITE_OPERATOR.findall(i["q"])) != 1]
    bad_ref = [i.get("ref_id") for i in items(WEBRUN_PAGE_OPS) if _url_host(i.get("ref_id")) is None]
    fmt = lambda vals: ", ".join(dict.fromkeys(json.dumps(v, ensure_ascii=False) for v in vals))
    reasons = []
    if bad_q:
        reasons.append(WEBRUN_SEARCH_REASON + fmt(bad_q))
    if bad_ref:
        reasons.append(WEBRUN_REF_REASON + fmt(bad_ref))
    return "\n".join(reasons)


def _domain_matches(pattern: str, host: str) -> bool:
    """`example.com` matches only that host; `*.example.com` matches it and
    every subdomain; other `*` wildcards match any characters."""
    pattern = pattern.strip().lower()
    if pattern.startswith("*.") and "*" not in pattern[2:]:
        base = pattern[2:]
        return host == base or host.endswith("." + base)
    return _match_token_wildcard(pattern, host)


def _rule_path_level(rule: "Rule") -> str:
    if rule.mode in {"ro", "rw"}:
        return rule.mode
    return "rw" if _path_tool_level(rule.tool) == "rw" else "ro"


# Tools that run a shell command line (Claude Code/Codex, Antigravity).
SHELL_TOOLS = {"run", "Bash", "run_command"}
