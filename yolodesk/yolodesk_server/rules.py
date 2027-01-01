"""Approval rules and their store."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import threading
import time
from typing import Any
import uuid

from yolodesk_server.common import utc_now_iso
from yolodesk_server.shell import (
    ALLOWED_PATH_TOKENS,
    DIRECTORY_TOKENS,
    Directories,
    NUM_TOKEN,
    PathAllowed,
    UnsupportedShell,
    _command_matches_prefix,
    _match_token_sequence,
    _match_token_wildcard,
    absolute_paths,
    command_has_yscript,
    expand_directories,
    extract_reviewable_python_script,
    parse_shell_command,
)
from yolodesk_server.tools import (
    SHELL_TOOLS,
    WEB_TOOLS,
    _domain_matches,
    _extract_path_arg,
    _path_tool_level,
    _rule_path_level,
    canonical_tool,
    extract_web_domains,
)

# Default rules shipped with Yolodesk; only an update changes this file.
BUNDLED_RULES_PATH = Path(__file__).resolve().parent.parent / "bundled_rules.json"

# Where a decision came from, stored as decision["labels"] (in this order):
#   rule      - an existing permanent rule matched
#   prior     - an earlier Accept (12h exact-call rule) matched
#   ai-review - a finished AI review of the script was available
#   click     - the operator clicked
#   auto      - the server applied the verdict of the AI review at once
#   lazy      - no operator reaction; applied automatically after 30s
#   new-12h   - this decision accepted this exact call for 12h (exact rule)
#   new-rule  - this decision created a permanent rule
DECISION_LABELS = ["rule", "prior", "ai-review", "click", "auto", "lazy", "new-12h", "new-rule"]


def rule_decision_reason(rule: "Rule") -> str:
    if rule.action == "deny" and rule.reason.strip():
        return rule.reason.strip()
    return f"Matched rule ({rule.kind})"


def rule_specificity(rule: "Rule") -> tuple[int, int]:
    """How narrowly a rule targets calls: exact calls over prefix rules over
    whole-tool rules, then by the literal (non-wildcard) length of the prefix,
    so `git status *` (10) is more specific than `git *` (3). In command rules a
    directory or allowed-path token counts as one character, so that `git -C <workdir>/* *` beats
    `git -C /* *` but not `git -C /* log *`. So does `<num>`, in all rules."""
    if rule.kind == "exact":
        return (2, 0)
    if rule.kind in {"command_prefix", "path_prefix", "domain"}:
        prefix = rule.prefix.replace(NUM_TOKEN, "0")
        if rule.kind == "command_prefix":
            for token in (*DIRECTORY_TOKENS, *ALLOWED_PATH_TOKENS):
                prefix = prefix.replace(token, "~")
        return (1, len(prefix.replace("*", "").strip()))
    return (0, 0 if rule.tool == "*" else 1)


def rule_label(rule: "Rule") -> str:
    return "prior" if rule.kind == "exact" else "rule"


def merge_labels(*groups: Any) -> list[str]:
    """Union of label lists, in DECISION_LABELS order."""
    found = {label for group in groups for label in (group or []) if label in DECISION_LABELS}
    return [label for label in DECISION_LABELS if label in found]


def _exact_match_key(tool: str, arguments: dict[str, Any] | None) -> Any:
    args = arguments or {}
    if canonical_tool(tool) == "run":
        cmd = args.get("command")
        if not isinstance(cmd, str):
            cmd = args.get("CommandLine")
        if isinstance(cmd, str):
            return ("run", cmd)
    return args


RECENT_HITS_SECONDS = 3 * 86400


def _prune_recent_hits(stamps: list[int] | None, now: float | None = None) -> list[int]:
    cutoff = (time.time() if now is None else now) - RECENT_HITS_SECONDS
    return [int(ts) for ts in (stamps or ()) if isinstance(ts, (int, float)) and ts >= cutoff]


@dataclass
class Rule:
    id: str
    kind: str  # "tool" | "command_prefix" | "path_prefix" | "domain" | "exact"
    tool: str
    # "allow" | "deny" | "ask-deny" | "ask-allow". Both ask actions queue the call; if nobody
    # responds, the UI denies it for "ask-deny" and treats it as if no rule matched for "ask-allow".
    action: str = "allow"
    prefix: str = ""
    mode: str = ""  # "ro" | "rw" for path_prefix rules
    arguments: dict[str, Any] | None = None
    created_at: str = field(default_factory=utc_now_iso)
    expires_at: str | None = None
    hits: int = 0
    recent_hits: list[int] = field(default_factory=list)
    # deny rules: told to the agent instead of "Matched rule (...)";
    # ask-deny and ask-allow rules: the reason when the call is denied without another one.
    reason: str = ""
    # Where the rule applies: one project (by name), one session (by ID), or
    # everywhere when both are empty.
    project: str = ""
    session: str = ""

    def __post_init__(self) -> None:
        if self.tool != "*":
            self.tool = canonical_tool(self.tool)
        self.recent_hits = _prune_recent_hits(self.recent_hits)
        self.project = self.project.strip()
        self.session = self.session.strip().lower()

    @property
    def scope(self) -> tuple[str, str]:
        return (self.project.casefold(), self.session)

    def in_scope(self, project: str, session: str) -> bool:
        return (
            (not self.project or self.project.casefold() == project.strip().casefold())
            and (not self.session or self.session == session.strip().lower())
        )

    def is_expired(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        try:
            if self.expires_at:
                return now >= datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
            # Sessions can end without notice, so their unused rules go away on their own.
            if self.session and not _prune_recent_hits(self.recent_hits, now.timestamp()):
                created = datetime.fromisoformat(self.created_at.replace("Z", "+00:00"))
                return now.timestamp() - created.timestamp() >= RECENT_HITS_SECONDS
        except ValueError:
            pass
        return False

    def matches(
        self, tool: str, arguments: dict[str, Any], directories: Directories | None = None,
        path_allowed: PathAllowed | None = None,
    ) -> bool:
        """`directories` are what `<workdir>` and `<gitdir>` stand for in this request.
        `path_allowed` decides what `<read-allowed-path>` and `<write-allowed-path>` match;
        without it they match nothing. Outside a RuleStore, use RuleStore.covers."""
        tool = canonical_tool(tool)
        command = arguments.get("command") or arguments.get("CommandLine")
        if (self.kind in {"command_prefix", "path_prefix"}
                and any(token in self.prefix for token in DIRECTORY_TOKENS)):
            return any(replace(self, prefix=prefix).matches(tool, arguments, path_allowed=path_allowed)
                       for prefix in expand_directories(self.prefix, directories))
        if (self.action == "allow" and isinstance(command, str)
                and extract_reviewable_python_script(command) is not None):
            return False
        # Like `*` in command rules, a whole-tool rule does not cover running submitted scripts.
        if (self.action == "allow" and self.kind == "tool" and canonical_tool(tool) == "run"
                and isinstance(command, str) and command_has_yscript(command)):
            return False
        if self.is_expired():
            return False
        if self.kind == "path_prefix":
            req_level = _path_tool_level(tool)
            if req_level is not None and (self.mode in {"ro", "rw"} or self.tool == "*" or _path_tool_level(self.tool) is not None):
                rule_level = _rule_path_level(self)
                if rule_level == "ro" and req_level != "ro":
                    return False
            elif self.tool != "*" and self.tool != tool:
                return False
            path_val = _extract_path_arg(arguments)
            return isinstance(path_val, str) and _match_token_wildcard(
                self.prefix, path_val, parents=self.action in {"deny", "ask-deny"})
        if self.tool != "*" and self.tool != tool and not (
            (self.kind == "command_prefix" and self.tool in SHELL_TOOLS and tool in SHELL_TOOLS)
            or (self.kind == "domain" and self.tool in WEB_TOOLS and tool in WEB_TOOLS)
        ):
            return False
        if self.kind == "tool":
            return True
        if self.kind == "command_prefix":
            command = arguments.get("command") or arguments.get("CommandLine")
            return isinstance(command, str) and _command_matches_prefix(
                command, self.prefix, parents=self.action in {"deny", "ask-deny"}, path_allowed=path_allowed)
        if self.kind == "domain":
            if self.prefix == "*":
                return True
            domains, unresolved = extract_web_domains(tool, arguments)
            hits = [d for d in domains if _domain_matches(self.prefix, d)]
            if self.action != "allow":
                return bool(hits)
            return bool(domains) and not unresolved and len(hits) == len(domains)
        if self.kind == "exact":
            return _exact_match_key(self.tool, self.arguments) == _exact_match_key(tool, arguments)
        return False

    def to_dict(self) -> dict[str, Any]:
        recent = _prune_recent_hits(self.recent_hits)
        return {
            "id": self.id,
            "kind": self.kind,
            "tool": self.tool,
            "action": self.action,
            "prefix": self.prefix,
            "mode": self.mode,
            "arguments": self.arguments,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "hits": self.hits,
            "hits_3d": len(recent),
            "recent_hits": recent,
            "reason": self.reason,
            "project": self.project,
            "session": self.session,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Rule":
        return cls(
            id=str(data.get("id") or uuid.uuid4()),
            kind=str(data.get("kind") or "tool"),
            tool=str(data.get("tool") or "*"),
            action=str(data.get("action") or "allow"),
            prefix=str(data.get("prefix") or ""),
            mode=str(data.get("mode") or ""),
            arguments=data.get("arguments"),
            created_at=str(data.get("created_at") or utc_now_iso()),
            expires_at=data.get("expires_at"),
            hits=int(data.get("hits") or 0),
            recent_hits=_prune_recent_hits(data.get("recent_hits")),
            reason=str(data.get("reason") or ""),
            project=str(data.get("project") or ""),
            session=str(data.get("session") or ""),
        )


# Which action wins between equally specific rules (highest first).
_ACTION_PRIORITY = {"deny": 3, "allow": 2, "ask-deny": 1, "ask-allow": 0}

BUILTIN_COMMAND_RULES = (
    Rule(
        id="builtin-curl-url-first",
        kind="command_prefix",
        tool="Bash",
        action="deny",
        prefix="curl -* *",
        reason="Put the URL first in the curl command so Yolodesk can filter by URL.",
    ),
    Rule(
        id="builtin-wget-url-first",
        kind="command_prefix",
        tool="Bash",
        action="deny",
        prefix="wget -* *",
        reason="Put the URL first in the wget command so Yolodesk can filter by URL.",
    ),
)


def _match_builtin_command_rule(tool: str, arguments: dict[str, Any]) -> Rule | None:
    """Match built-in rules on the program itself: unlike saved rules, they
    also cover `/usr/bin/curl ...` and the `-- curl ...` left after unpacking
    `timeout 5 -- curl ...`."""
    command = arguments.get("command") or arguments.get("CommandLine")
    if canonical_tool(tool) != "run" or not isinstance(command, str):
        return None
    try:
        parts = parse_shell_command(command)
    except UnsupportedShell:
        return None
    if len(parts) != 1:
        return None
    words = parts[0].words
    if words[:1] == ["--"]:
        words = words[1:]
    if not words:
        return None
    words = [Path(words[0]).name, *words[1:]]
    for rule in BUILTIN_COMMAND_RULES:
        if _match_token_sequence(shlex.split(rule.prefix), words):
            return rule
    return None


class RuleStore:
    """Thread-safe JSON-backed rule store, plus read-only bundled rules."""

    def __init__(self, path: Path, bundled_path: Path | None = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._rules: list[Rule] = []
        self._bundled: list[Rule] = []
        # Hit counters by rule id, kept apart so that matching never rewrites the rules.
        self._hits_path = path.with_name("rule-hits.json")
        if bundled_path is not None:
            self._bundled = [Rule.from_dict(item) for item in json.loads(bundled_path.read_text(encoding="utf-8"))]
            for rule in self._bundled:
                rule.created_at = ""
        self._load()
        self._load_hits()

    def _load(self) -> None:
        if not self.path.exists():
            self._rules = []
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._rules = [Rule.from_dict(item) for item in data if isinstance(item, dict)]
        except (OSError, json.JSONDecodeError):
            self._rules = []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        counters = {"hits", "hits_3d", "recent_hits"}
        rules = [{k: v for k, v in r.to_dict().items() if k not in counters} for r in self._rules]
        tmp.write_text(json.dumps(rules, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self._save_hits()

    def _load_hits(self) -> None:
        try:
            data = json.loads(self._hits_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for rule in (*self._rules, *self._bundled):
            saved = data.get(rule.id) if isinstance(data, dict) else None
            if isinstance(saved, dict):
                rule.hits = int(saved.get("hits") or 0)
                rule.recent_hits = _prune_recent_hits(saved.get("recent_hits"))

    def _save_hits(self) -> None:
        self._hits_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._hits_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            r.id: {"hits": r.hits, "recent_hits": r.recent_hits}
            for r in (*self._rules, *self._bundled) if r.hits
        }), encoding="utf-8")
        tmp.replace(self._hits_path)

    def _prune_expired_locked(self) -> None:
        now = datetime.now(timezone.utc)
        kept = [r for r in self._rules if not r.is_expired(now)]
        if len(kept) != len(self._rules):
            self._rules = kept
            self._save()

    def list_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_expired_locked()
            return [
                *(r.to_dict() for r in self._rules),
                *({**r.to_dict(), "bundled": True} for r in self._bundled),
            ]

    def reason_of(self, rule_id: str | None) -> str:
        with self._lock:
            return next((r.reason.strip() for r in (*self._rules, *self._bundled) if r.id == rule_id), "")

    def action_of(self, rule_id: str | None) -> str:
        with self._lock:
            return next((r.action for r in (*self._rules, *self._bundled) if r.id == rule_id), "")

    def match(
        self, tool: str, arguments: dict[str, Any], record_hit: bool = True,
        project: str = "", session: str = "", directories: Directories | None = None,
        cwds: list[str] | None = None,
    ) -> Rule | None:
        """`cwds` are the directories that relative paths in a command may start from.

        The most specific matching rule wins; on equal specificity a session
        rule beats a project rule, which beats one for everywhere, then deny
        beats allow, allow beats ask-deny, ask-deny beats ask-allow, then the newest rule wins. So [deny `git *`]
        + [allow `git status *`] allows `git status` but no other git command,
        and [allow `find *`] + [ask-deny `find * -delete *`] queues only deletions."""
        builtin = _match_builtin_command_rule(tool, arguments)
        if builtin is not None:
            return builtin
        with self._lock:
            self._prune_expired_locked()
            best = self._best_locked(tool, arguments, project, session, directories, cwds)
            if best is not None and record_hit:
                now_ts = int(time.time())
                best.hits += 1
                best.recent_hits = _prune_recent_hits([*best.recent_hits, now_ts], now=now_ts)
                self._save_hits()
            return best

    def _best_locked(
        self, tool: str, arguments: dict[str, Any], project: str, session: str,
        directories: Directories | None, cwds: list[str] | None = None,
    ) -> Rule | None:
        path_allowed = self._path_allowed_locked(project, session, directories, cwds)
        best: Rule | None = None
        best_key: tuple[tuple[int, int], int, int] | None = None
        for rule in (*self._rules, *self._bundled):
            if rule.in_scope(project, session) and rule.matches(tool, arguments, directories, path_allowed):
                scope_rank = 2 if rule.session else 1 if rule.project else 0
                key = (rule_specificity(rule), scope_rank, _ACTION_PRIORITY.get(rule.action, 0))
                if best_key is None or key > best_key:
                    best, best_key = rule, key
        return best

    def _path_allowed_locked(
        self, project: str, session: str, directories: Directories | None, cwds: list[str] | None,
    ) -> PathAllowed:
        """Whether the rules allow a file tool to use a path, for a request with this scope. Only
        command rules ask, and they never match a file tool, so this does not recurse."""
        def path_allowed(tool: str, path: str) -> bool:
            rules = [self._best_locked(tool, {"file_path": p}, project, session, directories)
                     for p in absolute_paths(path, cwds)]
            return bool(rules) and all(rule is not None and rule.action == "allow" for rule in rules)
        return path_allowed

    def covers(
        self, rule: Rule, tool: str, arguments: dict[str, Any],
        project: str = "", session: str = "", directories: Directories | None = None,
        cwds: list[str] | None = None,
    ) -> bool:
        """Whether `rule`, which need not be in the store, matches a request."""
        with self._lock:
            return rule.matches(tool, arguments, directories,
                                self._path_allowed_locked(project, session, directories, cwds))

    @staticmethod
    def _superseded_by(existing: Rule, rule: Rule) -> bool:
        """True if allow-rw path rule `rule` covers allow path rule `existing`
        (same path or a subpath, ro or rw)."""
        if not (rule.kind == existing.kind == "path_prefix"):
            return False
        if rule.action != "allow" or existing.action != "allow":
            return False
        if rule.scope not in (("", ""), existing.scope):
            return False
        if _rule_path_level(rule) != "rw":
            return False
        if rule.tool not in ("*", existing.tool):
            return False
        base = existing.prefix[:-2] if existing.prefix.endswith("/*") else existing.prefix
        return existing.prefix == rule.prefix or _match_token_wildcard(rule.prefix, base)

    def add_rule(self, rule: Rule) -> Rule:
        with self._lock:
            # A new rw path rule replaces ro/rw rules for the same path or subpaths.
            replaced = [r for r in self._rules if self._superseded_by(r, rule)]
            if replaced:
                rule.hits += sum(r.hits for r in replaced)
                rule.recent_hits = _prune_recent_hits(
                    [*rule.recent_hits, *(ts for r in replaced for ts in r.recent_hits)]
                )
                self._rules = [r for r in self._rules if r not in replaced]
                self._rules.insert(0, rule)
                self._save()
                return rule
            def same_target(r: Rule) -> bool:
                return (
                    r.kind == rule.kind
                    and r.scope == rule.scope
                    and (
                        r.tool == rule.tool
                        or (r.kind == "domain" and r.tool in WEB_TOOLS and rule.tool in WEB_TOOLS)
                        or (r.kind == "command_prefix" and r.tool in SHELL_TOOLS and rule.tool in SHELL_TOOLS)
                    )
                    and r.prefix == rule.prefix
                    and _rule_path_level(r) == _rule_path_level(rule)
                    and _exact_match_key(r.tool, r.arguments) == _exact_match_key(rule.tool, rule.arguments)
                )

            # The same rule with the opposite action is replaced.
            self._rules = [r for r in self._rules if not (same_target(r) and r.action != rule.action)]
            # Avoid duplicate identical rules
            for existing in self._rules:
                if same_target(existing):
                    if rule.hits > 0:
                        existing.hits += rule.hits
                    if rule.recent_hits:
                        existing.recent_hits = _prune_recent_hits([*existing.recent_hits, *rule.recent_hits])
                    if rule.reason.strip():
                        existing.reason = rule.reason.strip()
                    if rule.hits > 0 or rule.recent_hits or rule.reason.strip():
                        self._save()
                    return existing
            self._rules.insert(0, rule)
            self._save()
            return rule

    def record_hit(self, rule_id: str) -> None:
        with self._lock:
            for rule in self._rules:
                if rule.id == rule_id:
                    now_ts = int(time.time())
                    rule.hits += 1
                    rule.recent_hits = _prune_recent_hits([*rule.recent_hits, now_ts], now=now_ts)
                    self._save_hits()
                    return

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules if r.id != rule_id]
            if len(self._rules) != before:
                self._save()
                return True
            return False

    def rename_project(self, old: str, new: str) -> None:
        """Keep the rules of a renamed project with it."""
        with self._lock:
            renamed = [r for r in self._rules if r.project and r.project.casefold() == old.strip().casefold()]
            for rule in renamed:
                rule.project = new.strip()
            if renamed:
                self._save()

    def delete_session_rules(self, sessions: set[str]) -> None:
        sessions = {session.lower() for session in sessions}
        with self._lock:
            kept = [r for r in self._rules if not r.session or r.session not in sessions]
            if len(kept) != len(self._rules):
                self._rules = kept
                self._save()

    def update_rule(
        self,
        rule_id: str,
        action: str | None = None,
        prefix: str | None = None,
        arguments: dict[str, Any] | None = None,
        mode: str | None = None,
        reason: str | None = None,
        project: str | None = None,
        session: str | None = None,
    ) -> Rule | None:
        with self._lock:
            for rule in self._rules:
                if rule.id == rule_id:
                    if action in _ACTION_PRIORITY:
                        rule.action = action
                    if isinstance(reason, str):
                        rule.reason = reason.strip()
                    if prefix is not None and rule.kind in {"command_prefix", "path_prefix", "domain"}:
                        rule.prefix = prefix.strip()
                    if mode in {"ro", "rw"} and rule.kind == "path_prefix":
                        rule.mode = mode
                    if arguments is not None and rule.kind == "exact":
                        rule.arguments = arguments
                    if isinstance(project, str):
                        rule.project = project.strip()
                    if isinstance(session, str):
                        rule.session = session.strip().lower()
                    self._save()
                    return rule
            return None
