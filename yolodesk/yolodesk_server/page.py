"""The Web UI page, built from ../ui."""

from __future__ import annotations

import html
import json
from pathlib import Path
import socket

from yolodesk_server.approvals import agent_presets_view
from yolodesk_server.common import AGENT_PRESETS

# The files of ../ui/js, joined in this order into one script, so they share one scope.
# Top-level code may use only the constants and variables of the files before it.
JS_FILES = (
    "core.js",
    "header-usage.js",
    "format.js",
    "usage.js",
    "history.js",
    "decisions.js",
    "requests.js",
    "token-bar.js",
    "auto-decide.js",
    "queue.js",
    "rules.js",
    "sessions.js",
    "new-session.js",
    "session-launch.js",
    "session-list.js",
    "session-grid.js",
    "session-terminal.js",
    "attachments.js",
    "session-input.js",
    "session-live.js",
    "session-cards.js",
    "sessions-view.js",
    "queue-panel.js",
    "project-repos.js",
    "projects.js",
    "vm-setup.js",
    "vm-login.js",
    "openrouter.js",
    "vm-accounts.js",
    "vm-repos.js",
    "vm.js",
    "main.js",
)


def ui_host_label() -> str:
    return (socket.gethostname() or "").strip() or "yolodesk"


def ui_agent_presets_json(presets: dict[str, tuple[str, str, str | None]] = AGENT_PRESETS) -> str:
    """Agent presets for the page script, safe inside <script>."""
    return json.dumps(agent_presets_view(presets)).replace("</", "<\\/")


def render_ui_html(presets: dict[str, tuple[str, str, str | None]] = AGENT_PRESETS) -> str:
    host = html.escape(ui_host_label())
    return UI_HTML.replace("__YOLODESK_HOST__", host).replace(
        "__YOLODESK_AGENT_PRESETS__", ui_agent_presets_json(presets))


def _load_page() -> str:
    ui = Path(__file__).resolve().parent.parent / "ui"
    index, css = ((ui / name).read_text(encoding="utf-8") for name in ("index.html", "app.css"))
    js = "\n".join((ui / "js" / name).read_text(encoding="utf-8") for name in JS_FILES)
    return index.replace("__YOLODESK_CSS__\n", css).replace("__YOLODESK_JS__\n", js)


UI_HTML = _load_page()
