"""The Web UI page, built from ../ui."""

from __future__ import annotations

import html
import json
from pathlib import Path
import socket

from yolodesk_server.approvals import agent_presets_view
from yolodesk_server.common import AGENT_PRESETS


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
    index, css, js = ((ui / name).read_text(encoding="utf-8") for name in ("index.html", "app.css", "app.js"))
    return index.replace("__YOLODESK_CSS__\n", css).replace("__YOLODESK_JS__\n", js)


UI_HTML = _load_page()
