"""Notifications for the Android app."""

from __future__ import annotations

from datetime import datetime
import json
import time
from typing import Any

from yolodesk_server.tools import _extract_path_arg, canonical_tool

MOBILE_TEXT_CHARS = 80
MOBILE_AUTO_KEEP_SECONDS = 3600.0  # how long auto-decided requests stay listed


def _one_line(text: str, limit: int = MOBILE_TEXT_CHARS) -> str:
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if line != text.strip() or len(line) > limit:
        line = line[: limit - 1].rstrip() + "…"
    return line


def _mobile_text(req: dict[str, Any]) -> str:
    """One short line: the AI review's summary for Python, else the command or path."""
    review = req.get("review") or {}
    if req.get("python_script") is not None:
        if review.get("explanation"):
            return _one_line(review["explanation"].split(". ")[0])
        return f"{len(req['python_script'].splitlines())}-line script"
    args = req.get("arguments") or {}
    text = args.get("command") or args.get("CommandLine")
    if not isinstance(text, str):
        path = _extract_path_arg(args)
        if isinstance(path, str):
            pat = args.get("pattern") or args.get("Query") or args.get("Pattern")
            text = f"{path} [{pat}]" if isinstance(pat, str) and pat else path
        else:
            text = json.dumps(args, ensure_ascii=False)
    return _one_line(text)


def mobile_notifications(state: dict[str, Any], now: float | None = None) -> list[dict[str, str]]:
    """Notifications for the Android app; it shows new ids, updates known ones
    and dismisses ids that are gone. Requests awaiting a decision are listed;
    a manual decision drops them, an automatic one (the UI's countdown) turns
    them into "auto-approved"/"auto-denied" for MOBILE_AUTO_KEEP_SECONDS."""
    now = time.time() if now is None else now
    out = []
    for req in state.get("pending", []):
        if req.get("status") == "pending":
            out.append({"id": req["id"], "title": f"{_mobile_who(req)}: waiting", "text": _mobile_text(req)})
    for req in state.get("history", []):
        d = req.get("decision") or {}
        labels = d.get("labels") or []
        if "lazy" not in labels or "click" in labels or not d.get("decided_at"):
            continue
        decided = datetime.fromisoformat(d["decided_at"].replace("Z", "+00:00")).timestamp()
        if now - decided <= MOBILE_AUTO_KEEP_SECONDS:
            out.append({"id": req["id"], "title": f"{_mobile_who(req)}: auto-{req['status']}",
                        "text": _mobile_text(req)})
    return out


def _mobile_who(req: dict[str, Any]) -> str:
    if req.get("python_script") is not None:
        return "Python"
    return canonical_tool(str(req.get("tool") or ""))
