"""Routing, access checks and JSON helpers shared by the HTTP API modules."""

from __future__ import annotations

import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
import json
import os
import re
from typing import Any, Callable
import urllib.parse
import uuid

from yolodesk_server.aap import AAP_ERROR_TYPES
from yolodesk_server.approvals import ApprovalHub
from yolodesk_server.usage import UsageCache


class ApiError(Exception):
    """Ends a request with this status and {"error": message}."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def route(method: str, pattern: str) -> Callable[[Any], Any]:
    """Serve the paths that match the whole pattern; its groups become arguments.

    The patterns of one method must not overlap.
    """
    def mark(function: Any) -> Any:
        function.api_routes = [*getattr(function, "api_routes", []), (method, re.compile(pattern))]
        return function
    return mark


class ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Set by make_handler.
    hub: ApprovalHub
    usage: UsageCache
    vm_manager: Any
    request_reset: Callable[[], None] | None = None
    # Set once a reset has begun: open connections must not save anything any more.
    resetting = False
    routes: list[tuple[str, re.Pattern[str], Any]] = []

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.routes = [
            (method, pattern, function)
            for base in cls.__mro__ for function in vars(base).values()
            for method, pattern in getattr(function, "api_routes", ())
        ]

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _dispatch(self) -> None:
        if self.resetting:
            self.close_connection = True
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Yolodesk is being reset."})
            return
        url = urllib.parse.urlparse(self.path)
        self.query = {name: values[0] for name, values in urllib.parse.parse_qs(url.query).items()}
        if not self._check_guest_access(url.path):
            return
        for method, pattern, function in self.routes:
            match = pattern.fullmatch(url.path) if method == self.command else None
            if match:
                break
        else:
            if url.path.startswith("/api/aap/"):
                self._aap_error(HTTPStatus.NOT_FOUND, "not_found", "No such AAP endpoint.")
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        try:
            if url.path.startswith("/api/ui/"):
                # CORS does not stop another site from reading and writing a WebSocket.
                if self.command != "GET" or "Upgrade" in self.headers:
                    self._check_same_site()
                if self.command != "GET":
                    self._check_body_type(url.path)
            function(self, *(part.strip("/") for part in match.groups()))
        except ApiError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except (ValueError, RecursionError) as exc:  # includes invalid JSON
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    do_GET = do_POST = do_PUT = do_DELETE = _dispatch

    def _check_guest_access(self, path: str) -> bool:
        is_aap_path = path == "/api/aap" or path.startswith("/api/aap/")
        if not getattr(self.server, "guest_only", False):
            if not is_aap_path:
                return True
            expected_token = os.environ.get("YOLODESK_AAP_BEARER_TOKEN", "")
            if not expected_token:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "AAP authentication is not configured"})
                return False
            auth_parts = self.headers.get("Authorization", "").split(None, 1)
            token = auth_parts[1].strip() if len(auth_parts) == 2 and auth_parts[0].lower() == "bearer" else ""
            if not token or not hmac.compare_digest(token.encode("utf-8"), expected_token.encode("utf-8")):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return False
            return True
        if not (is_aap_path or path.startswith("/api/agent/v1/")):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return False
        if is_aap_path and self.vm_manager is not None:
            if not self.vm_manager.valid_internal_token(self._guest_token()):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return False
        return True

    def _check_same_site(self) -> None:
        """Refuse a request that a page on another site makes in the browser of a Web UI user.

        Clients other than browsers send neither Sec-Fetch-Site nor Origin.
        """
        # The browser compares the origins itself, so a proxy that changes Host does not matter.
        # Browsers leave this header out on plain HTTP, except on localhost,
        # and some leave it out for WebSockets.
        site = self.headers.get("Sec-Fetch-Site")
        origin = self.headers.get("Origin")
        if site is not None:
            foreign = site not in ("same-origin", "none")
        elif origin is not None:
            # Without the scheme: behind a proxy that provides TLS, this server cannot tell it.
            host = urllib.parse.urlsplit(origin).netloc.lower()
            foreign = not host or host != self.headers.get("Host", "").lower()
        else:
            foreign = False
        if foreign:
            raise ApiError(HTTPStatus.FORBIDDEN, "Requests from other sites are not allowed.")

    def _check_body_type(self, path: str) -> None:
        # Another site can send neither of these types without asking first (CORS), which is never granted.
        if self.headers.get("Content-Length", "0").strip() != "0" or "Transfer-Encoding" in self.headers:
            self._require_content_type("application/octet-stream" if path == "/api/ui/files" else "application/json")

    def _guest_token(self) -> str:
        auth = self.headers.get("Authorization", "")
        return auth[7:].strip() if auth.startswith("Bearer ") else ""

    def _request_id(self) -> str:
        # One id per HTTP exchange; AAP error bodies repeat it as request_id.
        if not getattr(self, "_xrid", None):
            self._xrid = str(uuid.uuid4())
        return self._xrid

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-ID", self._request_id())
        if status >= 400:
            # The body may be unread, and must not be taken for the next request:
            # a page on another site could write one there, with any headers.
            self.send_header("Connection", "close")
        self._xrid = None
        # Live state: never let the browser serve a cached copy.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_body(self, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _aap_error(self, status: int, code: str, message: str, param: str | None = None) -> None:
        """Send an AAP ErrorResponse: {"error": {type, code, message, request_id[, param]}}."""
        error: dict[str, Any] = {
            "type": AAP_ERROR_TYPES.get(int(status), "internal"),
            "code": code,
            "message": message,
            "request_id": self._request_id(),
        }
        if param:
            error["param"] = param
        self._send_json(status, {"error": error})

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _read_agent_json(self, max_kib: int = 256) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= max_kib * 1024:
            raise ValueError(f"Expected an agent payload of at most {max_kib} KiB")
        self.connection.settimeout(10)
        return self._read_json()

    def _require_json_content(self) -> None:
        self._require_content_type("application/json")

    def _require_content_type(self, expected: str) -> None:
        if self.headers.get_content_type() != expected:
            raise ValueError(f"Expected {expected}")
