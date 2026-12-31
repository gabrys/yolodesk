"""The HTTP handler: the Web UI page and its files, live events, and the API modules."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
import queue
from typing import Any, Callable

from yolodesk_server.api import ApiError, ApiHandler, route
from yolodesk_server.api_approvals import ApprovalsApi
from yolodesk_server.api_sessions import SessionJobs, SessionsApi
from yolodesk_server.api_usage import UsageApi
from yolodesk_server.api_vm import VmApi
from yolodesk_server.approvals import ApprovalHub
from yolodesk_server.common import SESSION_ID_PATTERN, SESSION_RUNTIMES
from yolodesk_server.files import FileStore
from yolodesk_server.mobile import mobile_notifications
from yolodesk_server.page import render_ui_html
from yolodesk_server.usage import UsageCache

APP_DIR = Path(__file__).resolve().parent.parent
APK_PATH = APP_DIR / "downloads" / "yolodesk.apk"
XTERM_DIR = APP_DIR / "vendor" / "xterm-5.5.0"
XTERM_ASSETS = {
    "xterm.js": ("lib/xterm.js", "text/javascript"),
    "xterm.css": ("css/xterm.css", "text/css"),
    "addon-web-links-0.11.0.js": ("lib/addon-web-links-0.11.0.js", "text/javascript"),
    "addon-unicode-graphemes-0.4.0.js": ("lib/addon-unicode-graphemes-0.4.0.js", "text/javascript"),
}


class WebUi(ApiHandler):
    @route("GET", "/(?:rules|history|ai-usage|sessions|projects|vm|setup)?")
    @route("GET", rf"/sessions/(?:{'|'.join(SESSION_RUNTIMES)})/{SESSION_ID_PATTERN}")
    def _get_page(self) -> None:
        self._send_body(render_ui_html(self.hub.agent_presets()).encode("utf-8"), "text/html; charset=utf-8")

    @route("GET", r"/assets/xterm-5\.5\.0/([^/]+)")
    def _get_xterm_asset(self, name: str) -> None:
        filename, content_type = XTERM_ASSETS.get(name, (None, ""))
        try:
            body = (XTERM_DIR / filename).read_bytes() if filename else None
        except OSError:
            body = None
        if body is None:
            self.send_error(HTTPStatus.NOT_FOUND)
        else:
            self._send_body(body, content_type, {"Cache-Control": "private, max-age=86400"})

    @route("GET", r"/download/yolodesk\.apk")
    def _get_apk(self) -> None:
        try:
            body = APK_PATH.read_bytes()
        except FileNotFoundError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        except OSError:
            self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self._send_body(body, "application/vnd.android.package-archive", {
            "Content-Disposition": 'attachment; filename="yolodesk.apk"', "Cache-Control": "no-store",
        })

    @route("GET", "/api/status")
    def _get_status(self) -> None:
        self._send_json(HTTPStatus.OK, {"status": "OK"})

    @route("POST", "/api/ui/reset-all")
    def _reset_all(self) -> None:
        self._read_json()
        self._require_json_content()  # which a form on another site cannot send
        if self.request_reset is None:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "This server cannot be reset.")
        if self.vm_manager is not None and self.vm_manager.get().status()["state"] == "building":
            raise ApiError(HTTPStatus.CONFLICT, "The base image is being built. Try again when it is done.")
        type(self).resetting = True
        self.close_connection = True
        self._send_json(HTTPStatus.ACCEPTED, {"ok": True})
        self.request_reset()

    @route("GET", "/api/ui/state")
    def _get_state(self) -> None:
        self._send_json(HTTPStatus.OK, self.hub.ui_state())

    @route("GET", "/api/mobile/notification")
    def _get_mobile_notification(self) -> None:
        self._send_json(HTTPStatus.OK, mobile_notifications(self.hub.ui_state()))

    @route("GET", "/api/ui/events")
    def _get_events(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = self.hub.subscribe()
        try:
            self.wfile.write(b"data: connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15.0)
                    self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except OSError:
            pass
        finally:
            self.hub.unsubscribe(q)


def make_handler(
    hub: ApprovalHub,
    usage: UsageCache | None = None,
    vm_manager: Any = None,
    request_reset: Callable[[], None] | None = None,
) -> type[BaseHTTPRequestHandler]:
    class Handler(WebUi, ApprovalsApi, SessionsApi, UsageApi, VmApi):
        pass

    Handler.hub = hub
    Handler.usage = usage or UsageCache()
    Handler.vm_manager = vm_manager
    Handler.request_reset = staticmethod(request_reset) if request_reset else None
    Handler.jobs = SessionJobs()
    Handler.files = FileStore(hub.rules.path.with_name("message-files"))
    return Handler
