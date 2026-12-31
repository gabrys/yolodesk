"""Identifiers, times and session metadata shared by the server modules."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any

DEFAULT_AGENT_HOSTNAME = "default"
HOSTNAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}"
SESSION_ID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# Agents identify panes as "<tmux server pid>:%<pane id>", which survives window renumbering.
TMUX_PANE_PATTERN = r"[0-9]{1,10}:%[0-9]{1,10}"
MODEL_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}"
# OpenRouter's own model ID, such as ~moonshotai/kimi-latest; in a session it follows "openrouter/".
OPENROUTER_MODEL_PATTERN = r"~?[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:-]*"
SESSION_MODEL_PATTERN = rf"{MODEL_PATTERN}|openrouter/{OPENROUTER_MODEL_PATTERN}"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def utc_after_iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def parse_timeout_seconds(value: Any, default: float = 604800.0) -> float:
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return default
    raw = value.strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if raw[-1] in units:
        try:
            return max(1.0, float(raw[:-1]) * units[raw[-1]])
        except ValueError:
            return default
    try:
        return max(1.0, float(raw))
    except ValueError:
        return default


def _iso_to_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _datetime_to_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# Agent presets of the New session launcher, an agent CLI with a model:
# name -> (usage provider, runtime, model). The model picks the preset's quota
# groups (groups_for_model); None leaves it to the CLI, which then draws on
# the provider-wide quota. Provider "local" has no quota: its model runs on the
# agent's host, which reports it in "local_models" while its server is up.
AGENT_PRESETS: dict[str, tuple[str, str, str | None]] = {
    "agy-claude": ("agy", "antigravity", "claude-sonnet-5-5-medium"),
    "claude-code": ("claude", "claude", None),
    "codex": ("codex", "codex", None),
    # GitHub Copilot CLI; its model is set in Copilot.
    "copilot": ("copilot", "copilot", None),
    "gemini": ("agy", "antigravity", "gemini-4-hydrogen-medium"),
    # Pi CLI with a small CPU-only model.
    "maple": ("local", "pi", "maple"),
    # Pi CLI with a smarter, slower CPU-only model.
    "minicpm": ("local", "pi", "minicpm"),
    # Self-test: a fake model in Pi that refuses every request.
    "nope": ("local", "pi", "nope"),
}
# Runtimes of reported sessions (local_sessions.SESSION_RUNTIMES in yolodesk-agent).
SESSION_RUNTIMES = ("codex", "claude", "antigravity", "copilot", "pi")


def normalize_agent_hostname(
    value: Any, *, default: str | None = DEFAULT_AGENT_HOSTNAME,
) -> str | None:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError("Invalid hostname")
    trimmed = value.strip()
    if not trimmed:
        return default
    if not re.fullmatch(HOSTNAME_PATTERN, trimmed):
        raise ValueError("Invalid hostname")
    return trimmed


def normalize_repo_name(raw: Any) -> str:
    """A GitHub repository as "owner/repo", which is also its path in ~/git."""
    if not isinstance(raw, str):
        raise ValueError("Repository must be a string in 'owner/repo' format.")
    name = raw.strip()
    if (not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", name)
            or any(part in (".", "..") for part in name.split("/"))):
        raise ValueError(f"Invalid repository name: {name!r} (expected 'owner/repo').")
    return name


def normalize_repo_names(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError("Repositories must be a list.")
    names: dict[str, str] = {}
    for item in raw:
        name = normalize_repo_name(item)
        names.setdefault(name.lower(), name)  # GitHub names are case-insensitive.
    return list(names.values())


def validate_session_metadata(metadata: Any) -> dict[str, Any]:
    if metadata is None:
        return {}
    if not isinstance(metadata, dict):
        raise ValueError("Invalid session metadata")
    try:
        encoded = json.dumps(metadata, ensure_ascii=False, sort_keys=True, allow_nan=False)
        encoded.encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid session metadata") from exc
    if len(encoded) > 4000 or "\0" in encoded:
        raise ValueError("Invalid session metadata")
    return metadata


def session_metadata_title(metadata: Any) -> str:
    if isinstance(metadata, dict):
        title = metadata.get("title")
        if isinstance(title, str):
            cleaned = " ".join(title.split())[:240]
            if cleaned:
                return cleaned
    return ""
