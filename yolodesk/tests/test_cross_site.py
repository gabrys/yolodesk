"""Pages on other sites cannot change anything through the Web UI's API."""

from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest import mock

from yolodesk_server.approvals import ApprovalHub
from yolodesk_server.rules import RuleStore
from yolodesk_server.web import make_handler

RULE = json.dumps({"kind": "command_prefix", "tool": "run", "action": "allow", "prefix": "*"}).encode()
JSON = {"Content-Type": "application/json"}


class CrossSiteTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hub = ApprovalHub(RuleStore(tmp / "rules.json"))
        self.vm_manager = mock.Mock()
        self.terminal = self.vm_manager.get.return_value.ssh_pty_command
        self.terminal.return_value = ["echo", "shell"]
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=self.vm_manager))
        self.address = server.server_address
        self.host = f"127.0.0.1:{self.address[1]}"
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.before = self.rules()

    def rules(self) -> list:
        return self.hub.ui_state()["rules"]

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> int:
        connection = HTTPConnection(*self.address, timeout=5)
        self.addCleanup(connection.close)
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        response.read()
        return response.status

    def test_own_pages_and_other_clients_are_accepted(self) -> None:
        for name, headers in {
            "not a browser": {},
            "direct": {"Origin": f"http://{self.host}", "Sec-Fetch-Site": "same-origin"},
            "direct, no Sec-Fetch-Site": {"Origin": f"http://{self.host}"},
            # Also the Android app, whose WebView opens the address of the proxy.
            "TLS proxy": {"Origin": "https://yolodesk.example.com", "Host": "yolodesk.example.com",
                          "Sec-Fetch-Site": "same-origin"},
            "TLS proxy, no Sec-Fetch-Site": {"Origin": "https://yolodesk.example.com", "Host": "Yolodesk.example.com"},
            "TLS proxy on another port": {"Origin": "https://example.com:8443", "Host": "example.com:8443"},
            "proxy that changes Host": {"Origin": "https://yolodesk.example.com", "Sec-Fetch-Site": "same-origin"},
        }.items():
            with self.subTest(name):
                count = len(self.rules())
                self.assertLess(self.request("POST", "/api/ui/rules", RULE, {**JSON, **headers}), 300)
                self.assertEqual(len(self.rules()), count + 1)
                # The Web UI sends DELETE without a body or a type.
                added = next(rule for rule in self.rules() if rule not in self.before)
                self.assertEqual(self.request("DELETE", f"/api/ui/rules/{added['id']}", headers=headers), 200)

    def test_other_origins_are_refused(self) -> None:
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": ""},
            {"Origin": f"http://{self.host}.evil.example"},
            {"Origin": "http://127.0.0.1:1"},
            {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
            {"Origin": "https://other.example.com", "Host": "yolodesk.example.com", "Sec-Fetch-Site": "same-site"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            for method, path, body in (
                ("POST", "/api/ui/rules", RULE), ("PUT", "/api/ui/rules/x", RULE), ("DELETE", "/api/ui/rules/x", None),
                ("POST", "/api/ui/reset-all", b"{}"), ("POST", "/api/ui/vm/stop", None), ("POST", "/api/ui/files", b"x"),
            ):
                with self.subTest(headers=headers, method=method, path=path):
                    self.assertEqual(self.request(method, path, body, {**JSON, **headers}), 403)
        self.assertEqual(self.rules(), self.before)
        self.assertEqual(self.request("GET", "/api/ui/state", headers={"Origin": "https://evil.example"}), 200)

    def test_a_body_must_be_json(self) -> None:
        for content_type in ("text/plain", "text/plain; application/json", "application/x-www-form-urlencoded",
                             "multipart/form-data; boundary=x", "application/octet-stream", None):
            with self.subTest(content_type):
                headers = {"Content-Type": content_type} if content_type else {}
                self.assertEqual(self.request("POST", "/api/ui/rules", RULE, headers), 400)
        chunked = {"Content-Type": "text/plain", "Transfer-Encoding": "chunked"}
        self.assertEqual(self.request("POST", "/api/ui/rules", b"0\r\n\r\n", chunked), 400)
        self.assertEqual(self.rules(), self.before)
        self.assertEqual(self.request("POST", "/api/ui/rules", RULE, {"Content-Type": "application/json; charset=utf-8"}), 201)

    def test_only_uploads_take_a_file(self) -> None:
        for content_type, status in (("application/octet-stream", 201), ("application/json", 400), ("text/plain", 400)):
            with self.subTest(content_type):
                self.assertEqual(
                    self.request("POST", "/api/ui/files?name=a", b"x", {"Content-Type": content_type}), status)

    def open_terminal(self, headers: dict) -> bytes:
        lines = {"Host": self.host, "Connection": "Upgrade", "Upgrade": "websocket",
                 "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", **headers}
        with socket.create_connection(self.address, timeout=5) as client:
            client.sendall("\r\n".join([
                "GET /api/ui/vm/terminal HTTP/1.1", *(f"{name}: {value}" for name, value in lines.items()), "", "",
            ]).encode())
            answer = b""
            while part := client.recv(65536):
                answer += part
            return answer

    def test_terminal_opens_only_from_own_pages(self) -> None:
        for headers in (
            {},
            {"Origin": f"http://{self.host}"},
            {"Origin": "https://yolodesk.example.com", "Host": "yolodesk.example.com"},
            {"Origin": "https://yolodesk.example.com", "Sec-Fetch-Site": "same-origin"},
        ):
            with self.subTest(headers=headers):
                answer = self.open_terminal(headers)
                self.assertTrue(answer.startswith(b"HTTP/1.1 101 "), answer)
                self.assertIn(b"shell", answer)
        self.terminal.reset_mock()
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
            {"Origin": "https://evil.example", "Upgrade": "WebSocket"},
        ):
            with self.subTest(headers=headers):
                self.assertTrue(self.open_terminal(headers).startswith(b"HTTP/1.1 403 "))
        self.terminal.assert_not_called()

    def test_a_request_hidden_in_a_refused_body_is_not_served(self) -> None:
        hidden = (f"POST /api/ui/rules HTTP/1.1\r\nHost: {self.host}\r\nContent-Type: application/json\r\n"
                  f"Content-Length: {len(RULE)}\r\n\r\n").encode() + RULE
        for path in ("/api/ui/rules", "/api/ui/nope", "/nope", "/api/aap/v1/requests"):
            with self.subTest(path), socket.create_connection(self.address, timeout=5) as client:
                client.sendall(
                    f"POST {path} HTTP/1.1\r\nHost: {self.host}\r\nOrigin: https://evil.example\r\n"
                    f"Content-Type: text/plain\r\nContent-Length: {len(hidden)}\r\n\r\n".encode() + hidden)
                answer = b""
                while part := client.recv(65536):
                    answer += part
                self.assertEqual(answer.count(b"HTTP/1.1 "), 1)
                self.assertEqual(self.rules(), self.before)


if __name__ == "__main__":
    unittest.main()
