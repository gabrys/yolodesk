from concurrent.futures import ThreadPoolExecutor
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from datetime import datetime, timezone
import urllib.error
import urllib.request
from unittest.mock import patch

import html
from yolodesk_server import aap, web
from yolodesk_server.aap import AAP_ERROR_TYPES, aap_view
from yolodesk_server.approvals import ApprovalHub, REVIEW_JOB_TIMEOUT, SUBAGENT_REASON
from yolodesk_server.common import AGENT_PRESETS
from yolodesk_server.mobile import _mobile_text, mobile_notifications
from yolodesk_server.page import JS_FILES, ui_host_label
from yolodesk_server.projects import ProjectStore
from yolodesk_server.reviewers import (
    REVIEW_UNAVAILABLE_PENALTY,
    SIMPLE_SCRIPT_HINT,
    choose_review_agent,
    groups_for_model,
    model_family,
    model_offered,
    quota_groups,
    review_penalties,
)
from yolodesk_server.rules import BUNDLED_RULES_PATH, Rule, RuleStore, rule_decision_reason
from yolodesk_server.shell import (
    UnsupportedShell,
    _command_matches_prefix,
    _match_token_wildcard,
    command_tokens_and_prefixes,
    exact_command_pattern,
    extract_python_c_script,
    parse_shell_command,
)
from yolodesk_server.tools import (
    SESSION_METADATA_FILE_REASON,
    WEBRUN_REF_REASON,
    WEBRUN_SEARCH_REASON,
    extract_web_domains,
)
from yolodesk_server.usage import UsageCache
from yolodesk_server.web import make_handler

def split_command(command: str) -> list[str]:
    return [part.text for part in parse_shell_command(command)]

# What every agent report says about its host.
INSTALLED = {"runtimes": ["codex", "claude", "antigravity", "copilot", "pi"], "local_models": []}


class PageTest(unittest.TestCase):
    def test_page_lists_every_script_file(self):
        scripts = Path(__file__).resolve().parent.parent / "ui" / "js"
        self.assertEqual(sorted(JS_FILES), sorted(path.name for path in scripts.iterdir()))


class YolodeskTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.aap_token = "test-aap-bearer-token"
        self.aap_token_env = mock.patch.dict("os.environ", {"YOLODESK_AAP_BEARER_TOKEN": self.aap_token})
        self.aap_token_env.start()
        self.rules_path = Path(self.tmp.name) / "rules.json"
        self.hub = ApprovalHub(RuleStore(self.rules_path))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub))
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()
        self.aap_token_env.stop()

    def _req(
        self, method: str, path: str, body: dict | None = None, headers: dict | None = None, raw: bool = False
    ):
        """Call the server. AAP endpoints answer with the spec's ApprovalRequest
        view; unless raw=True, swap in yolodesk's internal record so tests can
        inspect parsing, rules and review state."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request_headers = {"Content-Type": "application/json"}
        if path == "/api/aap" or path.startswith("/api/aap/"):
            request_headers["Authorization"] = f"Bearer {self.aap_token}"
        request_headers.update(headers or {})
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=request_headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            status, payload = resp.status, json.loads(resp.read().decode("utf-8"))
        if not raw and path.startswith("/api/aap/v1/requests") and isinstance(payload, dict) and "id" in payload:
            payload = self.hub.get_request(payload["id"])
        return status, payload

    def test_public_aap_routes_require_configured_bearer_token(self) -> None:
        body = {"tool": "Bash", "arguments": {"command": "echo hello"}}
        url = f"{self.base_url}/api/aap/v1/requests"
        for authorization in (None, "Bearer invalid-token"):
            headers = {"Content-Type": "application/json", "Idempotency-Key": "public-auth"}
            if authorization is not None:
                headers["Authorization"] = authorization
            request = urllib.request.Request(
                url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST",
            )
            with self.subTest(authorization=authorization), self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5.0)
            self.assertEqual(ctx.exception.code, 401)
            self.assertEqual(json.load(ctx.exception), {"error": "unauthorized"})

        with mock.patch.dict("os.environ", {"YOLODESK_AAP_BEARER_TOKEN": ""}):
            request = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.aap_token}",
                    "Idempotency-Key": "unconfigured-auth",
                },
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5.0)
            self.assertEqual(ctx.exception.code, 503)

        status, _ = self._req(
            "POST", "/api/aap/v1/requests", body, {"Idempotency-Key": "public-valid"},
        )
        self.assertEqual(status, 201)

    def test_aap_responses_match_approval_request_schema(self) -> None:
        allowed = {
            "id", "tool", "server", "arguments", "timeout", "agent_reasoning", "context",
            "status", "created_at", "deadline_at", "decision", "consumption",
        }
        _, pending = self._req(
            "POST", "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "make deploy"}, "timeout": "60s",
             "context": {"runtime": "codex"}},
            {"Idempotency-Key": "schema-1"}, raw=True,
        )
        self.assertLessEqual(set(pending), allowed)
        self.assertEqual(pending["tool"], "Bash")  # exactly as submitted, not canonicalised
        self.assertEqual(pending["status"], "pending")
        self.assertNotIn("decision", pending)
        self.assertNotIn("consumption", pending)
        created = datetime.fromisoformat(pending["created_at"].replace("Z", "+00:00"))
        deadline = datetime.fromisoformat(pending["deadline_at"].replace("Z", "+00:00"))
        self.assertEqual((deadline - created).total_seconds(), 60)

        self._req("POST", f"/api/ui/requests/{pending['id']}/decision", {"decision": "approved"})
        _, approved = self._req("GET", f"/api/aap/v1/requests/{pending['id']}?wait=30s", raw=True)
        self.assertLessEqual(set(approved), allowed)
        decision = approved["decision"]
        self.assertLessEqual(set(decision), {"status", "decided_at", "note", "expires_at"})
        self.assertEqual(decision["status"], "approved")
        self.assertTrue(decision["expires_at"].endswith("Z"))
        self.assertGreater(decision["expires_at"], decision["decided_at"])
        self.assertNotIn("consumption", approved)

        _, consumed = self._req(
            "POST", f"/api/aap/v1/requests/{pending['id']}/consume", {}, {"Idempotency-Key": "c"}, raw=True
        )
        self.assertEqual(set(consumed["consumption"]), {"consumed_at"})
        # A request with a decision cannot be cancelled.
        self.assertEqual(
            self._aap_error_code("DELETE", f"/api/aap/v1/requests/{pending['id']}"), (409, "already_terminal")
        )

        _, other = self._req(
            "POST", "/api/aap/v1/requests", {"tool": "Bash", "arguments": {"command": "make x"}},
            {"Idempotency-Key": "schema-2"},
        )
        _, cancelled = self._req("DELETE", f"/api/aap/v1/requests/{other['id']}", raw=True)
        self.assertEqual((cancelled["status"], cancelled["decision"]["status"]), ("cancelled", "cancelled"))
        self.assertNotIn("expires_at", cancelled["decision"])
        _, again = self._req("DELETE", f"/api/aap/v1/requests/{other['id']}", raw=True)
        self.assertEqual(again["status"], "cancelled")

    def test_consume_after_approval_expiry(self) -> None:
        _, created = self._req(
            "POST", "/api/aap/v1/requests", {"tool": "Bash", "arguments": {"command": "make y"}},
            {"Idempotency-Key": "exp-1"},
        )
        self._req("POST", f"/api/ui/requests/{created['id']}/decision", {"decision": "approved"})
        with mock.patch.object(aap, "AAP_APPROVAL_VALIDITY_SECONDS", 0.0):
            self.assertEqual(
                self._aap_error_code(
                    "POST", f"/api/aap/v1/requests/{created['id']}/consume", {}, {"Idempotency-Key": "c"}
                ),
                (409, "approval_expired"),
            )

    def _wait_review_done(self, req_id: str, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            _, rec = self._req("GET", f"/api/aap/v1/requests/{req_id}")
            if (rec.get("review") or {}).get("status") == "done" or time.monotonic() > deadline:
                return rec
            time.sleep(0.02)

    def test_aap_idempotency_and_lifecycle(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("POST", "/api/aap/v1/requests", {"tool": "Bash", "arguments": {"command": "ls"}})
        self.assertEqual(ctx.exception.code, 400)

        payload = {"tool": "Bash", "arguments": {"command": "git status"}}
        status, created = self._req(
            "POST", "/api/aap/v1/requests", payload, {"Idempotency-Key": "k1"}
        )
        self.assertEqual(status, 201)
        self.assertEqual(created["status"], "pending")
        self.assertEqual(created["command_tokens"], ["git", "status"])
        self.assertEqual(created["command_prefixes"], ["git *", "git status *"])

        status2, replayed = self._req(
            "POST", "/api/aap/v1/requests", payload, {"Idempotency-Key": "k1"}
        )
        self.assertEqual(status2, 200)
        self.assertEqual(replayed["id"], created["id"])

        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            self._req(
                "POST",
                "/api/aap/v1/requests",
                {"tool": "Bash", "arguments": {"command": "rm -rf /"}},
                {"Idempotency-Key": "k1"},
            )
        self.assertEqual(ctx2.exception.code, 409)

        # Approve once and consume
        status3, decided = self._req(
            "POST",
            f"/api/ui/requests/{created['id']}/decision",
            {"decision": "approved"},
        )
        self.assertEqual(status3, 200)
        self.assertEqual(decided["status"], "approved")

        consume_path = f"/api/aap/v1/requests/{created['id']}/consume"
        self.assertEqual(self._aap_error_code("POST", consume_path, {}), (400, "missing_idempotency_key"))
        status4, consumed = self._req("POST", consume_path, {}, {"Idempotency-Key": "c1"})
        self.assertEqual(status4, 200)
        self.assertIsNotNone(consumed["consumption"]["consumed_at"])
        # Same key replays; a new key is another execution attempt.
        status5, replay = self._req("POST", consume_path, {}, {"Idempotency-Key": "c1"})
        self.assertEqual((status5, replay["consumption"]), (200, consumed["consumption"]))
        self.assertEqual(
            self._aap_error_code("POST", consume_path, {}, {"Idempotency-Key": "c2"}),
            (409, "already_consumed"),
        )

    def test_aap_errors_use_error_response(self) -> None:
        self.assertEqual(
            self._aap_error_code("GET", "/api/aap/v1/requests/nope"), (404, "request_not_found")
        )
        self.assertEqual(
            self._aap_error_code("DELETE", "/api/aap/v1/requests/nope"), (404, "request_not_found")
        )
        self.assertEqual(self._aap_error_code("GET", "/api/aap/v1/unknown"), (404, "not_found"))
        self.assertEqual(
            self._aap_error_code(
                "POST", "/api/aap/v1/requests", {"arguments": {}}, {"Idempotency-Key": "e1"}
            ),
            (400, "missing_tool"),
        )
        _, created = self._req(
            "POST", "/api/aap/v1/requests", {"tool": "Bash", "arguments": {"command": "ls"}},
            {"Idempotency-Key": "e2"},
        )
        self.assertEqual(
            self._aap_error_code(
                "POST", f"/api/aap/v1/requests/{created['id']}/consume", {}, {"Idempotency-Key": "e3"}
            ),
            (409, "not_approved"),
        )
        # UI endpoints keep their plain error shape.
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("GET", "/nope-ui")
        self.assertEqual(json.loads(ctx.exception.read().decode("utf-8")), {"error": "not_found"})

    def _aap_error_code(self, method: str, path: str, body: dict | None = None, headers: dict | None = None):
        """Return (http_status, error code) after checking the AAP ErrorResponse shape."""
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(method, path, body, headers)
        err = json.loads(ctx.exception.read().decode("utf-8"))["error"]
        self.assertEqual(set(err) - {"param"}, {"type", "code", "message", "request_id"})
        self.assertEqual(err["type"], AAP_ERROR_TYPES[ctx.exception.code])
        self.assertEqual(err["request_id"], ctx.exception.headers["X-Request-ID"])
        return ctx.exception.code, err["code"]

    def test_aap_outcome_report(self) -> None:
        _, created = self._req(
            "POST", "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "git status"}},
            {"Idempotency-Key": "outcome-1"},
        )
        outcome_path = f"/api/aap/v1/requests/{created['id']}/outcome"

        self.assertEqual(
            self._aap_error_code("POST", "/api/aap/v1/requests/nope/outcome", {"status": "succeeded"}),
            (404, "request_not_found"),
        )
        # Pending and approved-but-unconsumed requests cannot take an outcome.
        self.assertEqual(
            self._aap_error_code("POST", outcome_path, {"status": "succeeded"}), (409, "not_consumed")
        )
        self._req("POST", f"/api/ui/requests/{created['id']}/decision", {"decision": "approved"})
        self.assertEqual(
            self._aap_error_code("POST", outcome_path, {"status": "succeeded"}), (409, "not_consumed")
        )
        self._req(
            "POST", f"/api/aap/v1/requests/{created['id']}/consume", {}, {"Idempotency-Key": "c1"}
        )

        for bad, code in (
            ({"status": "ok"}, "invalid_status"),
            ({}, "invalid_status"),
            ({"status": "failed", "note": ""}, "invalid_note"),
            ({"status": "failed", "note": "x" * 1001}, "invalid_note"),
            ({"status": "failed", "extra": 1}, "unknown_field"),
        ):
            self.assertEqual(self._aap_error_code("POST", outcome_path, bad), (400, code))

        status, reported = self._req("POST", outcome_path, {"status": "failed", "note": "exit 1"})
        self.assertEqual(status, 200)
        self.assertEqual(reported["status"], "approved")
        outcome = reported["consumption"]["outcome"]
        self.assertEqual((outcome["status"], outcome["note"]), ("failed", "exit 1"))
        self.assertTrue(outcome["reported_at"].endswith("Z"))

        # Identical repeat is idempotent; a different report conflicts.
        status, again = self._req("POST", outcome_path, {"status": "failed", "note": "exit 1"})
        self.assertEqual((status, again["consumption"]["outcome"]), (200, outcome))
        self.assertEqual(
            self._aap_error_code("POST", outcome_path, {"status": "succeeded"}), (409, "outcome_conflict")
        )
        _, fetched = self._req("GET", f"/api/aap/v1/requests/{created['id']}")
        self.assertEqual(fetched["consumption"]["outcome"], outcome)

    def test_allow_always_prefix_and_tool_rules(self) -> None:
        _, r1 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "git status -s"}},
            {"Idempotency-Key": "p1"},
        )
        _, r2 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "git status --branch"}},
            {"Idempotency-Key": "p2"},
        )
        # Allow always with prefix "git status *" should approve both r1 and pending r2
        self._req(
            "POST",
            f"/api/ui/requests/{r1['id']}/decision",
            {"decision": "approved", "allow_always": "prefix", "prefix": "git status *"},
        )
        _, r2_after = self._req("GET", f"/api/aap/v1/requests/{r2['id']}")
        self.assertEqual(r2_after["status"], "approved")

        # Subsequent matching call auto-approves immediately
        _, r3 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "git status"}},
            {"Idempotency-Key": "p3"},
        )
        self.assertEqual(r3["status"], "approved")

        # Non-matching command still waits in queue
        _, r4 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "git push origin main"}},
            {"Idempotency-Key": "p4"},
        )
        self.assertEqual(r4["status"], "pending")

        # Delete the rule and verify git status is pending again
        rules = self.hub.rules.list_rules()
        self.assertEqual(len(rules), 1)
        self._req("DELETE", f"/api/ui/rules/{rules[0]['id']}")
        _, r5 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "git status"}},
            {"Idempotency-Key": "p5"},
        )
        self.assertEqual(r5["status"], "pending")

    def test_tmux_share_lifecycle(self) -> None:
        now = time.time()
        self._req("PUT", "/api/agent/v1/report", {
            "measured_at": now, "usage_measured_at": now, **INSTALLED, "providers": {"codex": {
                "name": "Codex", "error": None, "agents": {}, "groups": [],
            }}, "sessions": [
                {"runtime": "codex", "cwd": "", "name": pane, "status": "",
                 "updated_at": now, "tmux_pane": pane} for pane in ("1:%1", "2:%1")
            ],
        })
        ui = "/api/ui/sessions/share"
        agent = "/api/agent/v1/tmux"
        with self.assertRaises(urllib.error.HTTPError) as missing:
            self._req("POST", ui, {"pane": "9:9"})
        self.assertEqual(missing.exception.code, 400)
        status, request = self._req("POST", ui, {"pane": "1:%1"})
        self.assertEqual(status, 202)
        job_id = request["id"]
        self.assertEqual(self._req("POST", agent, {})[1], {"job": {"id": job_id, "pane": "1:%1"}})
        with self.assertRaises(urllib.error.HTTPError) as invalid_url:
            self._req("POST", agent, {"id": job_id, "url": "https://terminal.trycloudflare.com"})
        self.assertEqual(invalid_url.exception.code, 400)
        result = {"url": "https://terminal.trycloudflare.com/" + "a" * 32}
        self.assertEqual(self._req("POST", agent, {"id": job_id, **result})[0], 200)
        self.assertEqual(self._req("GET", f"{ui}/{job_id}")[1], result)
        _, replacement = self._req("POST", ui, {"pane": "2:%1"})
        self.assertNotEqual(replacement["id"], job_id)
        self.assertEqual(self._req("POST", agent, {"id": job_id, "check": True})[1], {"keep": False})

    def test_close_request_requires_the_reported_active_session_and_pane(self) -> None:
        now = time.time()
        session_id = "7d40f948-6d68-4df6-a044-7fcd4c75c9dc"
        report = {
            "measured_at": now, "usage_measured_at": now, **INSTALLED, "providers": {"codex": {
                "name": "Codex", "error": None, "agents": {}, "groups": [],
            }}, "sessions": [{
                "runtime": "codex", "cwd": "/project", "name": "Session", "status": "",
                "updated_at": now, "session_id": session_id, "tmux_pane": "1:%1",
            }],
        }
        self._req("PUT", "/api/agent/v1/report", report)
        ui = "/api/ui/sessions/launch"
        agent = "/api/agent/v1/sessions/launch"
        job_id = "c" * 32
        close = {"id": job_id, "action": "close", "runtime": "codex",
                   "session_id": session_id, "pane": "1:%1"}
        remove = {"id": "d" * 32, "action": "delete_recent", "runtime": "codex",
                  "session_id": session_id}
        with self.assertRaises(urllib.error.HTTPError) as active:
            self._req("POST", ui, remove)
        self.assertEqual(active.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as wrong_pane:
            self._req("POST", ui, {**close, "pane": "1:%2"})
        self.assertEqual(wrong_pane.exception.code, 404)
        self.assertEqual(self._req("POST", ui, close), (202, {"id": job_id}))
        self.assertEqual(self._req("POST", agent, {})[1], {"job": close})
        self.assertEqual(self._req("POST", agent, {"id": job_id, "closed": True})[0], 200)
        self.assertEqual(self._req("GET", f"{ui}/{job_id}")[1], {"state": "finished", "closed": True})
        closed = self._req("GET", "/api/ui/sessions")[1]["sessions"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["session_id"], session_id)
        self.assertNotIn("tmux_pane", closed[0])
        self.assertEqual(self._req("POST", ui, remove), (202, {"id": remove["id"]}))
        self.assertEqual(self._req("POST", agent, {})[1], {"job": remove})
        self.assertEqual(self._req("POST", agent, {"id": remove["id"], "removed": True})[0], 200)
        self.assertEqual(self._req("GET", "/api/ui/sessions")[1]["sessions"], [])
        self._req("PUT", "/api/agent/v1/report", {
            **report, "measured_at": time.time() + 1, "usage_measured_at": time.time() + 1, **INSTALLED,
            "sessions": [{**report["sessions"][0], "tmux_pane": "2:%0"}],
        })
        self.assertEqual(self._req("GET", "/api/ui/sessions")[1]["sessions"][0]["tmux_pane"], "2:%0")

    def test_delete_recent_many_removes_closed_sessions_in_one_job(self) -> None:
        now = time.time()
        ids = [f"7d40f948-6d68-4df6-a044-7fcd4c75c9d{i}" for i in range(4)]
        row = {"runtime": "codex", "cwd": "/project", "name": "Session", "status": "", "updated_at": now}
        report = {
            "measured_at": now, "usage_measured_at": now, **INSTALLED, "providers": {"codex": {
                "name": "Codex", "error": None, "agents": {}, "groups": [],
            }}, "sessions": [{**row, "session_id": ids[0]}, {**row, "session_id": ids[1]},
                             {**row, "session_id": ids[2], "tmux_pane": "1:%1"}],
        }
        self._req("PUT", "/api/agent/v1/report", report)
        ui = "/api/ui/sessions/launch"
        agent = "/api/agent/v1/sessions/launch"
        targets = [{"runtime": "codex", "session_id": i} for i in ids]
        with self.assertRaises(urllib.error.HTTPError) as gone:
            self._req("POST", ui, {"id": "e" * 32, "action": "delete_recent_many", "sessions": targets[2:]})
        self.assertEqual(gone.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as invalid:
            self._req("POST", ui, {"id": "e" * 32, "action": "delete_recent_many", "sessions": []})
        self.assertEqual(invalid.exception.code, 400)
        job_id = "f" * 32
        # The running session and the unknown one are skipped; both closed ones go in one job.
        self.assertEqual(self._req("POST", ui, {"id": job_id, "action": "delete_recent_many", "sessions": targets}),
                         (202, {"id": job_id}))
        job = self._req("POST", agent, {})[1]["job"]
        self.assertEqual(job, {"id": job_id, "action": "delete_recent_many", "sessions": targets[:2]})
        self.assertEqual(self._req("POST", agent, {"id": job_id, "removed": targets[:1]})[0], 200)
        self.assertEqual(self._req("GET", f"{ui}/{job_id}")[1],
                         {"state": "finished", "removed": True, "failed": targets[1:2]})
        listed = {s["session_id"] for s in self._req("GET", "/api/ui/sessions")[1]["sessions"]}
        self.assertEqual(listed, {ids[1], ids[2]})

    def test_launch_session_uses_reported_choices_and_claims_each_request_once(self) -> None:
        now = time.time()
        session_id = "7d40f948-6d68-4df6-a044-7fcd4c75c9dc"
        self._req("PUT", "/api/agent/v1/report", {
            "measured_at": now, "usage_measured_at": now, **INSTALLED, "providers": {"codex": {
                "name": "Codex", "error": None, "agents": {}, "groups": [],
            }}, "sessions": [{
                "runtime": "claude", "cwd": "/project", "name": "Session", "status": "",
                "updated_at": now, "session_id": session_id,
            }],
        })
        ui = "/api/ui/sessions/launch"
        agent = "/api/agent/v1/sessions/launch"
        start = {"id": "a" * 32, "action": "start", "runtime": "codex", "directory": "~",
                 "prompt": "First line\nSecond line;"}
        self.assertEqual(self._req("POST", ui, start), (202, {"id": start["id"]}))
        self.assertEqual(self._req("POST", ui, start)[0], 202)
        with self.assertRaises(urllib.error.HTTPError) as conflict:
            self._req("POST", ui, {**start, "prompt": "Different"})
        self.assertEqual(conflict.exception.code, 409)
        self.assertEqual(self._req("POST", agent, {})[1], {"job": start})

        resume = {"id": "b" * 32, "action": "resume", "runtime": "claude", "session_id": session_id}
        self.assertEqual(self._req("POST", ui, resume)[0], 202)
        self.assertEqual(self._req("POST", ui, {**resume, "id": "c" * 32}), (202, {"id": resume["id"]}))
        self.assertEqual(self._req("POST", agent, {})[1], {"job": resume})
        self.assertEqual(self._req("GET", f"{ui}/{start['id']}")[1], {"state": "claimed"})
        self.assertEqual(self._req("POST", agent, {
            "id": start["id"], "pane": "2:%0", "target": "123:%2",
        })[0], 200)
        self.assertEqual(self._req("GET", f"{ui}/{start['id']}")[1], {"state": "finished", "pane": "2:%0"})
        sessions_url = "/api/ui/sessions"
        started = next(row for row in self._req("GET", sessions_url)[1]["sessions"]
                       if row.get("tmux_pane") == "2:%0")
        self.assertEqual(started["name"], "First line Second line;")
        self.assertNotIn("session_id", started)
        started_id = "828b0f93-05a5-45b3-a2ea-86beaf10e1bb"
        self.assertEqual(self._req("POST", agent, {"id": start["id"], "session": {
            **started, "session_id": started_id, "name": "Actual title",
        }})[0], 200)
        identified = next(row for row in self._req("GET", sessions_url)[1]["sessions"]
                          if row.get("tmux_pane") == "2:%0")
        self.assertEqual((identified["session_id"], identified["name"]), (started_id, "Actual title"))
        with self.assertRaises(urllib.error.HTTPError) as changed_target:
            self._req("POST", "/api/ui/sessions/input", {
                "pane": "2:%0", "target": "123:%3", "text": "hello",
            })
        self.assertEqual(changed_target.exception.code, 400)
        share_status, share = self._req("POST", "/api/ui/sessions/share", {"pane": "2:%0"})
        self.assertEqual(share_status, 202)
        self.assertEqual(self._req("POST", "/api/agent/v1/tmux", {})[1], {
            "job": {"id": share["id"], "pane": "2:%0", "target": "123:%2"},
        })
        self.assertEqual(self._req("POST", agent, {"id": resume["id"], "error": "Already running"})[0], 200)
        self.assertEqual(self._req("GET", f"{ui}/{resume['id']}")[1],
                         {"state": "finished", "error": "Already running"})
        # Reopening from a closed session's view carries the typed message; an empty one is dropped.
        prompted = {**resume, "id": "d" * 32, "prompt": "Carry on;\nthen stop"}
        self.assertEqual(self._req("POST", ui, prompted)[0], 202)
        self.assertEqual(self._req("POST", agent, {})[1], {"job": prompted})
        self.assertEqual(self._req("POST", agent, {"id": prompted["id"], "error": "Already running"})[0], 200)
        unprompted = {**resume, "id": "e" * 32}
        self.assertEqual(self._req("POST", ui, {**unprompted, "prompt": ""})[0], 202)
        self.assertEqual(self._req("POST", agent, {})[1], {"job": unprompted})
        self.assertEqual(self._req("POST", agent, {"id": unprompted["id"], "error": "Already running"})[0], 200)
        for bad in ("x" * 8001, "a\0b", 5):
            with self.subTest(prompt=bad), self.assertRaises(urllib.error.HTTPError) as invalid_prompt:
                self._req("POST", ui, {**resume, "id": "f" * 32, "prompt": bad})
            self.assertEqual(invalid_prompt.exception.code, 400)

        for index, model in enumerate(
            ("gemini-4-hydrogen-medium", "claude-sonnet-5-5-medium"), start=6,
        ):
            with self.subTest(model=model):
                agy_start = {**start, "id": str(index) * 32, "runtime": "antigravity", "model": model}
                self.assertEqual(self._req("POST", ui, agy_start)[0], 202)
                self.assertEqual(self._req("POST", agent, {})[1], {"job": agy_start})
        for model in ("unknown", "gpt-oss-120b-medium"):
            with self.subTest(model=model), self.assertRaises(urllib.error.HTTPError) as invalid_model:
                self._req("POST", ui, {**start, "runtime": "antigravity", "model": model})
            self.assertEqual(invalid_model.exception.code, 400)

        meta = {"hidden": True, "source": "cron"}
        meta_start = {**start, "id": "3" * 32, "metadata": meta}
        self.assertEqual(self._req("POST", ui, meta_start), (202, {"id": meta_start["id"]}))
        self.assertEqual(self._req("POST", agent, {})[1], {"job": meta_start})
        self.assertEqual(self._req("POST", agent, {
            "id": meta_start["id"], "pane": "3:%0", "target": "123:%3",
        })[0], 200)
        meta_row = next(row for row in self._req("GET", sessions_url)[1]["sessions"]
                        if row.get("tmux_pane") == "3:%0")
        self.assertEqual(meta_row["name"], "First line Second line;")
        self.assertEqual(meta_row["metadata"], meta)

        self._req("PUT", "/api/agent/v1/report", {
            "measured_at": time.time(), "usage_measured_at": time.time(), **INSTALLED, "providers": {"codex": {
                "name": "Codex", "error": None, "agents": {}, "groups": [],
            }}, "sessions": [{
                "runtime": "claude", "cwd": "/project", "name": "Reported", "status": "",
                "updated_at": time.time(), "session_id": session_id,
                "metadata": {"source": "api", "hidden": False},
            }],
        })
        reported_row = next(row for row in self._req("GET", sessions_url)[1]["sessions"]
                            if row.get("session_id") == session_id)
        self.assertEqual(reported_row["metadata"], {"source": "api", "hidden": False})

        empty_meta_start = {**start, "id": "4" * 32, "metadata": {}}
        self.assertEqual(self._req("POST", ui, empty_meta_start)[0], 202)
        self.assertEqual(self._req("POST", agent, {})[1], {
            "job": {key: value for key, value in empty_meta_start.items() if key != "metadata"},
        })

        for bad_meta in (["a"], "text", 123, {"k": "a" * 4000}):
            with self.subTest(bad_meta=bad_meta), self.assertRaises(urllib.error.HTTPError) as invalid_meta:
                self._req("POST", ui, {**start, "id": "5" * 32, "metadata": bad_meta})
            self.assertEqual(invalid_meta.exception.code, 400)

    def test_launched_session_placeholder_keeps_reported_activity(self) -> None:
        def report(measured_at, sessions):
            self._req("PUT", "/api/agent/v1/report", {
                "measured_at": measured_at, "usage_measured_at": measured_at, **INSTALLED, "providers": {"codex": {
                    "name": "Codex", "error": None, "agents": {}, "groups": [],
                }}, "sessions": sessions,
            })

        def launched_row():
            return next(row for row in self._req("GET", "/api/ui/sessions")[1]["sessions"]
                        if row.get("tmux_pane") == "123:%2")

        report(time.time() - 5, [])
        ui, agent = "/api/ui/sessions/launch", "/api/agent/v1/sessions/launch"
        start = {"id": "a" * 32, "action": "start", "runtime": "claude", "directory": "/tmp",
                 "prompt": "Fix the bug"}
        self.assertEqual(self._req("POST", ui, start)[0], 202)
        self._req("POST", agent, {})
        collected_at = time.time() - 1
        self.assertEqual(self._req("POST", agent, {
            "id": start["id"], "pane": "123:%2", "target": "123:%2",
        })[0], 200)
        self.assertNotIn("activity", launched_row())

        # A collection that started before the launch already sees the busy pane.
        report(collected_at, [{
            "runtime": "claude", "cwd": "/tmp", "name": "Fix the bug", "status": "",
            "updated_at": collected_at, "tmux_pane": "123:%2", "activity": "working",
        }])
        row = launched_row()
        self.assertEqual((row["launch_id"], row["activity"]), (start["id"], "working"))

    def test_launched_session_is_known_before_the_next_report(self) -> None:
        now = time.time()
        self._req("PUT", "/api/agent/v1/report", {
            "measured_at": now, "usage_measured_at": now, **INSTALLED, "providers": {"codex": {
                "name": "Codex", "error": None, "agents": {}, "groups": [],
            }}, "sessions": [],
        })
        self.hub.usage = self.server.RequestHandlerClass.usage
        ui, agent = "/api/ui/sessions/launch", "/api/agent/v1/sessions/launch"

        def request(identifier: str) -> dict:
            return self.hub.create_request({
                "tool": "Bash", "arguments": {"command": f"zed -C /home/u/yolo/{identifier}/app status"},
                "context": {"runtime": "claude-code", "session_id": identifier},
            }, f"launched-{time.monotonic_ns()}")[0]

        def session(identifier: str) -> dict:
            return {"session_id": identifier,
                    "metadata": {"project": "demo", "workspace": f"/home/u/yolo/{identifier}"}}

        # With the launch result, or later when only the running CLI knows its ID.
        for index, late in enumerate((False, True), start=1):
            with self.subTest(late=late):
                identifier = f"{index}" * 8 + "-0000-0000-0000-000000000000"
                start = {"id": f"{index}" * 32, "action": "start", "runtime": "claude",
                         "prompt": "hi", "metadata": {"project": "demo"}}
                self.assertEqual(self._req("POST", ui, start)[0], 202)
                self._req("POST", agent, {})
                result = {"id": start["id"], "pane": f"{index}:%1", "target": f"{index}:%1"}
                if late:
                    self.assertEqual(self._req("POST", agent, result)[0], 200)
                    # The first request waits for the session only so long, the next not at all.
                    with mock.patch("yolodesk_server.approvals.SESSION_WAIT_SECONDS", 0.2):
                        self.assertNotIn("directories", request(identifier))
                    began = time.monotonic()
                    self.assertNotIn("directories", request(identifier))
                    self.assertLess(time.monotonic() - began, 2)
                    result = {"id": start["id"], "session": {
                        **session(identifier), "runtime": "claude", "tmux_pane": result["pane"], "name": "S"}}
                else:
                    result["session"] = session(identifier)
                self.assertEqual(self._req("POST", agent, result)[0], 200)
                record = request(identifier)
                self.assertEqual(record["project"], "demo")
                self.assertEqual(record["command_tokens"], ["zed", "-C", "<workdir>/*", "status"])

    def test_first_request_waits_for_its_session(self) -> None:
        identifier = "4" * 8 + "-0000-0000-0000-000000000000"
        self.hub.usage = UsageCache(None)
        self.hub.usage.ingest_report({
            "measured_at": time.time(), "usage_measured_at": None, **INSTALLED, "providers": {}, "sessions": []})
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(self.hub.create_request, {
                "tool": "Bash", "arguments": {"command": "zed a"},
                "context": {"runtime": "claude-code", "session_id": identifier},
            }, "waits")
            time.sleep(0.3)
            self.assertFalse(pending.done())
            self.hub.add_launched_session(
                "claude", {"session_id": identifier, "metadata": {"project": "demo"}})
            self.assertEqual(pending.result(timeout=5)[0]["project"], "demo")

    def test_launch_session_always_starts_in_home_and_suggests_subdirs(self) -> None:
        now = time.time()
        self._req("PUT", "/api/agent/v1/report", {
            "measured_at": now, "usage_measured_at": now, **INSTALLED, "providers": {"codex": {
                "name": "Codex", "error": None, "agents": {}, "groups": [],
            }}, "sessions": [],
        })
        ui_launch = "/api/ui/sessions/launch"
        agent_launch = "/api/agent/v1/sessions/launch"

        # Any or omitted directory on start always launches in ~ without directory validation.
        no_dir_start = {"id": "d" * 32, "action": "start", "runtime": "codex", "prompt": "hi"}
        self.assertEqual(self._req("POST", ui_launch, no_dir_start), (202, {"id": no_dir_start["id"]}))
        self.assertEqual(self._req("POST", agent_launch, {})[1], {
            "job": {**no_dir_start, "directory": "~"},
        })

        other_dir_start = {"id": "e" * 32, "action": "start", "runtime": "claude",
                           "directory": "/etc", "prompt": ""}
        self.assertEqual(self._req("POST", ui_launch, other_dir_start), (202, {"id": other_dir_start["id"]}))
        self.assertEqual(self._req("POST", agent_launch, {})[1], {
            "job": {**other_dir_start, "directory": "~"},
        })

    def test_tmux_preview_returns_the_agent_snapshot_for_the_selected_pane(self) -> None:
        now = time.time()
        self._req("PUT", "/api/agent/v1/report", {
            "measured_at": now, "usage_measured_at": now, **INSTALLED, "providers": {"codex": {
                "name": "Codex", "error": None, "agents": {}, "groups": [],
            }}, "sessions": [
                {"runtime": "codex", "cwd": "", "name": "Session", "status": "",
                 "updated_at": now, "tmux_pane": "1:%1"},
            ],
        })
        ui = "/api/ui/sessions/preview"
        agent = "/api/agent/v1/tmux/preview"
        with self.assertRaises(urllib.error.HTTPError) as missing:
            self._req("GET", f"{ui}?pane=9%3A9")
        self.assertEqual(missing.exception.code, 404)
        frame = {"cols": 80, "rows": 24, "screen": "\x1b[31mZażółć 界\x1b[0m\n"}
        with ThreadPoolExecutor() as pool:
            preview = pool.submit(self._req, "GET", f"{ui}?pane=1%3A%251")
            _, reply = self._req("POST", agent, {})
            job = reply["job"]
            self.assertEqual(job["pane"], "1:%1")
            with self.assertRaises(urllib.error.HTTPError) as malformed:
                self._req("POST", agent, {**frame, "id": job["id"], "cols": True})
            self.assertEqual(malformed.exception.code, 400)
            self.assertEqual(self._req("POST", agent, {"id": job["id"], **frame})[0], 200)
            self.assertEqual(preview.result(timeout=5), (200, frame))

        input_path = "/api/ui/sessions/input"
        target = "123:%4"
        text = "Zażółć ;\n\nsecond line"
        with self.assertRaises(urllib.error.HTTPError) as control:
            self._req("POST", input_path, {"pane": "1:%1", "target": target, "text": "one\ttwo"})
        self.assertEqual(control.exception.code, 400)
        with ThreadPoolExecutor() as pool:
            sending = pool.submit(self._req, "POST", input_path, {
                "pane": "1:%1", "target": target, "text": text,
            })
            _, reply = self._req("POST", agent, {})
            job = reply["job"]
            self.assertEqual(job, {"id": job["id"], "pane": "1:%1", "target": target, "text": text})
            with self.assertRaises(urllib.error.HTTPError) as pending:
                self._req("POST", input_path, {"pane": "1:%1", "target": target, "text": text})
            self.assertEqual(pending.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as wrong_target:
                self._req("POST", agent, {"id": job["id"], **frame, "target": "123:%9"})
            self.assertEqual(wrong_target.exception.code, 400)
            updated = {**frame, "screen": text + "\n", "target": target}
            self.assertEqual(self._req("POST", agent, {"id": job["id"], **updated})[0], 200)
            self.assertEqual(sending.result(timeout=5), (200, updated))
            self.assertEqual(self._req("GET", f"{ui}?pane=1%3A%251"), (200, updated))

        escape = {"pane": "1:%1", "target": target, "key": "Escape"}
        with self.assertRaises(urllib.error.HTTPError) as mixed:
            self._req("POST", input_path, {**escape, "text": ""})
        self.assertEqual(mixed.exception.code, 400)
        with ThreadPoolExecutor() as pool:
            for key in ("Escape", "Up", "Down", "Left", "Right"):
                action = {**escape, "key": key}
                sending = pool.submit(self._req, "POST", input_path, action)
                _, reply = self._req("POST", agent, {})
                job = reply["job"]
                self.assertEqual(job, {"id": job["id"], **action})
                self.assertEqual(self._req("POST", agent, {"id": job["id"], **updated})[0], 200)
                self.assertEqual(sending.result(timeout=5), (200, updated))

    def test_usage_ingest_and_expiry(self) -> None:
        now = 1_800_000_000.0
        measured_at = now
        path = Path(self.tmp.name) / "agent-usage.json"
        cache = UsageCache(path, clock=lambda: now)
        handler = make_handler(self.hub, usage=cache)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def get():
            with urllib.request.urlopen(base + "/api/ui/usage", timeout=5) as response:
                return json.load(response)

        def put(timestamp, provider, sessions=()):
            body = {"measured_at": timestamp, "usage_measured_at": timestamp, **INSTALLED, "providers": {"codex": provider}, "sessions": list(sessions)}
            request = urllib.request.Request(
                base + "/api/agent/v1/report", method="PUT", data=json.dumps(body).encode(),
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status

        good = {
            "name": "Codex", "error": None,
            "groups": [{"name": "Codex", "models": ["*"], "score": 12.0,
                        "windows": [{"label": "5h", "used_percent": 42}]}],
        }
        self.assertIsNone(get()["data"])
        session = {
            "runtime": "codex", "cwd": "/test", "name": "Local session",
            "status": "", "updated_at": now, "tmux_pane": "2:%1",
        }
        self.assertEqual(put(now, good, [session]), 200)
        self.assertEqual(get()["data"]["providers"]["codex"]["groups"][0]["score"], 12.0)
        with urllib.request.urlopen(base + "/api/ui/sessions", timeout=5) as response:
            self.assertEqual(json.load(response), {"reported_at": now, "sessions": [{**session, "metadata": {}}]})

        now += 30
        failed = {**good, "error": "timeout", "groups": []}
        self.assertEqual(put(now, failed), 200)
        self.assertEqual(put(measured_at, {**good, "name": "Delayed"}), 200)

        now = measured_at + 720
        provider = get()["data"]["providers"]["codex"]
        self.assertEqual(provider["name"], "Codex")
        self.assertIsNone(provider["error"])
        self.assertEqual(provider["groups"][0]["windows"][0]["used_percent"], 42)
        reopened = UsageCache(path, clock=lambda: now)
        self.assertEqual(reopened.snapshot(), get())
        self.assertEqual(reopened.sessions_snapshot(), {"reported_at": measured_at + 30, "sessions": []})

        now += 1
        expired = get()["data"]
        self.assertNotIn("agents", expired)
        self.assertEqual(expired["providers"]["codex"]["groups"], [])
        self.assertEqual(expired["providers"]["codex"]["error"], "No recent measurements")
        self.assertEqual(put(now, good), 200)
        self.assertIsNone(get()["data"]["providers"]["codex"]["error"])

    def test_sessions_are_reported_apart_from_usage(self) -> None:
        now = 1_800_000_000.0
        cache = UsageCache(None, clock=lambda: now)

        def report(usage_at, providers) -> None:
            cache.ingest_report({"measured_at": now, "usage_measured_at": usage_at, **INSTALLED,
                                 "sessions": [], "providers": providers})

        report(None, {})
        self.assertEqual(cache.sessions_snapshot()["reported_at"], now)
        self.assertIsNone(cache.snapshot()["data"])

        measured_at = now
        good = {"codex": {"name": "Codex", "error": None, "groups": [{"name": "Codex", "windows": []}]}}
        # The same measurement is repeated while the next one is slow.
        for _ in range(3):
            now += 300
            report(measured_at + 1, good)
            self.assertEqual(cache.sessions_snapshot()["reported_at"], now)
        # Repeating it does not make the usage look recent.
        self.assertEqual(cache.snapshot()["data"]["providers"]["codex"]["error"], "No recent measurements")

        report_time = now
        for usage_at, providers in ((now + 3600, good), ("x", good), (True, good), (now, {})):
            now += 1
            with self.assertRaises(ValueError):
                report(usage_at, providers)
        self.assertEqual(cache.sessions_snapshot()["reported_at"], report_time)

    def test_usage_groups_carry_models_and_scores(self) -> None:
        cache = UsageCache(None)

        def ingest(**group: object) -> None:
            cache.ingest_report({"measured_at": time.time(), "usage_measured_at": time.time(), **INSTALLED, "sessions": [], "providers": {"agy": {
                "name": "Antigravity", "error": None, "agents": {},
                "groups": [{"name": "Gemini Models", "windows": [], **group}],
            }}})

        ingest(models=["gemini-4-neon"], score=-12.5)
        group = cache.snapshot()["data"]["providers"]["agy"]["groups"][0]
        self.assertEqual((group["models"], group["score"]), (["gemini-4-neon"], -12.5))
        ingest()  # both are optional
        for bad in ({"models": "gemini"}, {"models": [1]}, {"score": "x"}, {"score": 1e12}):
            with self.assertRaises(ValueError):
                ingest(**bad)

    def test_active_hosts_are_those_that_reported_recently(self) -> None:
        now = 1_800_000_000.0
        cache = UsageCache(None, clock=lambda: now)
        providers = {"agy": {"name": "Antigravity", "error": None, "agents": {}, "groups": []}}
        for hostname, ago in (("fresh", 10), ("stale", 600)):
            cache.ingest_report({"hostname": hostname, "measured_at": now - ago, "usage_measured_at": now - ago, **INSTALLED,
                                 "sessions": [], "providers": providers})
        self.assertEqual(cache.known_hosts(), ["fresh", "stale"])
        self.assertEqual(cache.active_hosts(), ["fresh"])
        # An agent's first reports come before its first usage measurement.
        cache.ingest_report({"hostname": "new", "measured_at": now, "usage_measured_at": None, **INSTALLED,
                             "sessions": [], "providers": {}})
        self.assertEqual(cache.active_hosts(), ["fresh", "new"])
        self.assertEqual(cache.measured_hosts(), ["fresh"])

    def test_status_endpoint(self) -> None:
        status, body = self._req("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "OK"})

    def test_apk_download(self) -> None:
        apk_path = Path(self.tmp.name) / "yolodesk.apk"
        apk_path.write_bytes(b"apk contents")
        with mock.patch.object(web, "APK_PATH", apk_path):
            with urllib.request.urlopen(f"{self.base_url}/download/yolodesk.apk") as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(), "application/vnd.android.package-archive")
                self.assertEqual(response.headers.get("Content-Disposition"), 'attachment; filename="yolodesk.apk"')
                self.assertEqual(response.read(), b"apk contents")

    def test_apk_download_not_found_when_no_apk_is_bundled(self) -> None:
        missing_apk = Path(self.tmp.name) / "missing.apk"
        with mock.patch.object(web, "APK_PATH", missing_apk):
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(f"{self.base_url}/download/yolodesk.apk")
        self.assertEqual(error.exception.code, 404)

    def test_mobile_notification_lists_requests_awaiting_a_decision(self) -> None:
        self.assertEqual(self._req("GET", "/api/mobile/notification"), (200, []))
        cc = {"runtime": "claude-code"}
        long_cmd = "echo " + "x" * 100
        now = 1_800_000_000.0
        at = lambda ago: datetime.fromtimestamp(now - ago, timezone.utc).isoformat().replace("+00:00", "Z")
        state = {
            "pending": [
                {"id": "a", "status": "pending", "tool": "Bash", "arguments": {"command": "git push\ngit log"},
                 "context": cc},
                {"id": "b", "status": "pending", "tool": "Edit", "arguments": {"file_path": "/x/y.py"}},
                {"id": "c", "status": "expired", "tool": "Bash", "arguments": {"command": "ls"}},
                {"id": "d", "status": "pending", "tool": "Bash", "arguments": {"command": long_cmd}, "context": cc},
                {"id": "e", "status": "pending", "tool": "Bash", "arguments": {"command": "python3 -c ..."},
                 "context": cc, "python_script": "a\nb\nc\nd",
                 "review": {"status": "done", "explanation": "Lists files. It changes nothing."}},
            ],
            "history": [
                {"id": "f", "status": "approved", "tool": "Bash", "arguments": {"command": "ls"}, "context": cc,
                 "decision": {"decided_at": at(60), "labels": ["lazy"]}},
                {"id": "g", "status": "denied", "tool": "Bash", "arguments": {"command": "rm x"}, "context": cc,
                 "decision": {"decided_at": at(60), "labels": ["ai-review", "lazy"]}},
                {"id": "h", "status": "approved", "tool": "Bash", "arguments": {"command": "ls"},
                 "decision": {"decided_at": at(60), "labels": ["click"]}},
                {"id": "i", "status": "approved", "tool": "Bash", "arguments": {"command": "ls"},
                 "decision": {"decided_at": at(2 * 3600), "labels": ["lazy"]}},
                {"id": "j", "status": "approved", "tool": "Bash", "arguments": {"command": "ls"},
                 "decision": {"decided_at": at(60), "labels": ["rule"]}},
            ],
        }
        self.assertEqual(mobile_notifications(state, now=now), [
            {"id": "a", "title": "run: waiting", "text": "git push…"},
            {"id": "b", "title": "edit: waiting", "text": "/x/y.py"},
            {"id": "d", "title": "run: waiting", "text": long_cmd[:79] + "…"},
            {"id": "e", "title": "Python: waiting", "text": "Lists files"},
            {"id": "f", "title": "run: auto-approved", "text": "ls"},
            {"id": "g", "title": "run: auto-denied", "text": "rm x"},
        ])
        self.assertEqual(
            _mobile_text({"tool": "read", "arguments": {"TargetFile": "/a/b.py"}}),
            "/a/b.py",
        )
        self.assertEqual(
            _mobile_text({"tool": "grep", "arguments": {"SearchPath": "/src", "Query": "foo"}}),
            "/src [foo]",
        )

    def test_extract_python_c_script_forms(self) -> None:
        ex = extract_python_c_script
        self.assertEqual(ex("python3 -c 'print(1)'"), "print(1)")
        self.assertEqual(ex("python3 -I -c 'print(1)'"), "print(1)")
        self.assertEqual(ex("python3 -Ic 'print(1)'"), "print(1)")
        self.assertEqual(ex("/usr/bin/python3.12 -Ic 'print(1)'"), "print(1)")
        for cmd in ("python3 -c", "python3 -I 'print(1)'", "python3 -I -I -c 'x'", "python3 -cI 'x'",
                    "python3 -u -c 'x'", "python3 script.py", "node -c 'x'"):
            self.assertIsNone(ex(cmd), cmd)

    def test_tab_urls_serve_the_ui(self) -> None:
        # The sessions preview is a toggle without a URL of its own.
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{self.base_url}/sessions/grid", timeout=5.0)
        self.assertEqual(ctx.exception.code, 404)
        expected_host = html.escape(ui_host_label())
        for path in ("/", "/rules", "/history", "/ai-usage", "/sessions", "/projects", "/setup"):
            with urllib.request.urlopen(f"{self.base_url}{path}", timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                page_html = resp.read().decode("utf-8")
                self.assertIn(f"<title>{expected_host}</title>", page_html)
                self.assertIn(f'<span class="host-name">{expected_host}</span></h1>', page_html)
                self.assertNotIn("__YOLODESK_HOST__", page_html)
                self.assertIn(
                    '<button class="tab active" data-tab="sessions">Sessions</button>\n'
                    '      <button class="tab" data-tab="projects">Projects</button>\n'
                    '      <button class="tab" data-tab="live">Rules</button>\n'
                    '      <button class="tab" data-tab="history">Log</button>',
                    page_html,
                )
                self.assertIn('id="setup-onboarding"', page_html)
                self.assertIn("|| l.state === 'success' || setupGithubComplete) {", page_html)
                self.assertIn('<div id="vm-settings"></div>', page_html)
                self.assertIn('''${IN_APP ? '' : '<p class="app-download"><a href="/download/yolodesk.apk">''', page_html)
                self.assertIn("<h2>Create your first project</h2>", page_html)
                # The repositories are on the Projects tab, below the projects.
                projects_view = page_html.split("function renderProjectsView(app)")[1].split("\n}\n")[0]
                vm_view = page_html.split("function renderVmView(app)")[1].split("\n}\n")[0]
                self.assertIn('id="vm-repos-card"', projects_view)
                self.assertNotIn('id="vm-repos-card"', vm_view)
                self.assertIn("function renderSetupView(app)", page_html)
                self.assertIn("function maybeStartVmOnboarding()", page_html)
                self.assertIn("vmStatus.onboarding_state", page_html)
                self.assertIn("!vmStatus.system_disk_exists", page_html)
                self.assertIn("vmOnboardingState === 'active'", page_html)
                self.assertIn("vmSetupRenderSignature === content", page_html)
                self.assertIn(
                    "const canChooseFirstUseOptions = vmOnboardingState === 'active' && !s.system_disk_exists;",
                    page_html,
                )
                self.assertIn(
                    "(action === 'start' && !vmStatus?.system_disk_exists)",
                    page_html,
                )
                self.assertIn("fetch('/api/ui/vm/onboarding'", page_html)
                self.assertNotIn("yolodesk-first-use", page_html)
                self.assertIn("Saved for VM", page_html)
                # Accounts lists nothing while the VM is off, and no agent that is not installed.
                self.assertIn("const items = !vmRunning ? [] : [", page_html)
                self.assertIn("].filter(({ info }) => info?.installed !== false);", page_html)
                self.assertIn("if (activeTab === 'vm') {\n    updateVmView();\n    updateVmAuthCard();", page_html)
                self.assertIn("Build &amp; start VM", page_html)
                # The VM is built and started first; GitHub is authorized once it is ready.
                self.assertIn("if (vmReady && !ghReady) {", page_html)
                self.assertNotIn("if (!ghReady) {", page_html)
                self.assertIn(", then you connect GitHub", page_html)
                self.assertNotIn("host_gh", page_html)
                self.assertNotIn("baseReady && ghReady", page_html)
                self.assertIn("setup-log-panel", page_html)
                self.assertIn("Waiting for log output…", page_html)
                self.assertIn("logOutput.scrollTop = logOutput.scrollHeight", page_html)
                self.assertIn("const setupGithubComplete = activeTab === 'setup'", page_html)
                self.assertIn("vmAuthMessage && (!ghReady || vmAuthMessageError)", page_html)
                self.assertIn('type="range" min="1" max="${ramMaxGb}" step="1"', page_html)
                self.assertIn("Math.min(32, Math.floor(hostRamGb))", page_html)
                self.assertIn("vmSetupRamGb > hostRamGb / 2", page_html)
                self.assertIn(">50% host RAM", page_html)
                self.assertIn("const VM_SETUP_DEFAULT_RAM_GB = 8;", page_html)
                self.assertIn("Math.floor(hostRamGb * 0.4)", page_html)
                self.assertIn("let vmSetupAgents = new Set(VM_SETUP_AGENTS.filter(agent => !agent.pi).map(agent => agent.id));", page_html)
                for agent in ("copilot", "codex", "antigravity", "claude", "maple", "minicpm", "nope", "openrouter"):
                    self.assertIn(f"{{ id: '{agent}'", page_html)
                self.assertIn("Authorize GitHub in it", page_html)
                self.assertIn("setup: '/setup'", page_html)
                self.assertNotIn("Connect AAP agents", page_html)
                self.assertIn('id="auto-decide-toggle"', page_html)
                self.assertIn("return !IN_APP;", page_html)
                self.assertIn("setRuleSort(", page_html)
                self.assertIn("Hits 3d", page_html)
                self.assertIn("fmtRuleAdded(", page_html)
                self.assertIn("window.YolodeskPrefs", page_html)
                self.assertIn("Copy path", page_html)
                self.assertIn("ruleDisplayLabel(", page_html)
                self.assertIn("setHistoryFilter(", page_html)
                self.assertIn("Non-rule", page_html)
                self.assertIn("Closed Sessions", page_html)
                self.assertIn("closeSelectedSession()", page_html)
                self.assertIn('id="sessions-grid-open"', page_html)
                self.assertIn('id="session-grid"', page_html)
                # The preview is a toggle that shows in the page in place of the cards, not an overlay,
                # and switching it changes neither the URL nor the browser history.
                self.assertNotIn("setSessionGridPath", page_html)
                self.assertNotIn("sessions/grid", page_html)
                self.assertIn('onclick="toggleSessionsGrid()"', page_html)
                self.assertIn('aria-pressed="false"', page_html)
                self.assertNotIn('id="session-grid-close"', page_html)
                self.assertLess(page_html.index('id="session-grid"'), page_html.index('id="session-tables"'))
                self.assertIn("renderSessions(sessionGridOpen)", page_html)
                self.assertIn("renderSessionsNav(overlayOpen);", page_html)
                self.assertIn("SESSION_GRID_PREF_KEY", page_html)
                self.assertIn("selectGridSession(", page_html)
                self.assertIn("returnToGrid", page_html)
                # Returning to Sessions from another tab reopens the session left open there.
                self.assertIn("if (activeTab === 'sessions' && tab !== 'sessions') rememberOpenSession();", page_html)
                self.assertIn("if (returning) reopenRememberedSession();", page_html)
                # Clicking Sessions while its list or grid is showing drops the project filter.
                self.assertIn("activeTab === 'sessions' && !selectedSession) {\n      sessionProjectFilter = '';", page_html)
                # Unsent terminal input survives leaving the session's view.
                self.assertIn("  saveSessionDraft(selectedSession);\n  stopSessionPreview(selectedSession);", page_html)
                self.assertIn("const draft = takeSessionDraft(selectedSession);", page_html)
                # So does an unsent New session prompt, which Fork in… / Continue in… leaves out.
                self.assertIn('oninput="handleNewSessionPromptInput(this)"', page_html)
                self.assertIn("fillNewSessionPrompt(pendingContinueFrom ? continueDraft : newSessionDraft);", page_html)
                self.assertIn("  continueDraft = '';\n  fillNewSessionPrompt('');", page_html)
                # Starting/reopening sessions show as greyed terminal tiles in the grid, not as cards.
                self.assertIn("const activeSection = gridOpen ? '' :", page_html)
                self.assertIn("session-grid-tile--pending", page_html)
                self.assertIn("pending:${session.id}", page_html)
                # Reopen immediately opens a pending terminal preview and attaches once the pane arrives.
                self.assertIn("openSessionPane(pending, true, { returnToGrid: sessionGridOpen })", page_html)
                self.assertIn("function activatePendingSessionSelection(", page_html)
                self.assertIn("Reopening session…", page_html)
                # A session that ends outside the UI stays open as Closed; typing reopens it.
                self.assertIn("Session closed · type to reopen", page_html)
                self.assertIn("function markSessionClosed(", page_html)
                self.assertIn("reopenClosedSession(text)", page_html)
                self.assertIn('class="session-reopen-key" onclick="reopenClosedSession(\'\')"', page_html)
                self.assertIn(".session-activity--closed .session-status-icon", page_html)
                self.assertIn("forkItem.textContent = closed ? 'Continue in…' : 'Fork in…';", page_html)
                self.assertIn("ttydBtn.hidden = closed;", page_html)
                # ttyd and Fork are in the session bar's menu; wide screens move Select there too.
                self.assertLess(
                    page_html.index('id="session-terminal-overflow"'),
                    page_html.index('id="session-ttyd"'),
                )
                self.assertIn('id="session-copy-mode-item"', page_html)
                self.assertIn(
                    'onclick="closeSessionOverflow(); openSessionTtyd(event)">Start ttyd <span aria-hidden="true">↗</span></button>',
                    page_html,
                )
                # Copy mode: Done replaces the bar's actions; Select all / Copy / Done replace the prompt.
                self.assertIn('id="session-copy-done-top"', page_html)
                self.assertIn('onclick="copySessionCopy(this)"', page_html)
                self.assertIn("terminal.classList.toggle('copy-mode', Boolean(selectedSession.copyMode));", page_html)
        with mock.patch("socket.gethostname", return_value="workstation-01"):
            with urllib.request.urlopen(f"{self.base_url}/", timeout=5.0) as resp:
                page_html = resp.read().decode("utf-8")
                self.assertIn("<title>workstation-01</title>", page_html)

                self.assertIn('<span class="host-name">workstation-01</span></h1>', page_html)
        with mock.patch("socket.gethostname", return_value=""):
            with urllib.request.urlopen(f"{self.base_url}/", timeout=5.0) as resp:
                page_html = resp.read().decode("utf-8")
                self.assertIn("<title>yolodesk</title>", page_html)
                self.assertIn('<span class="host-name">yolodesk</span></h1>', page_html)
        for path in ("/nope", "/test"):
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(f"{self.base_url}{path}", timeout=5.0)

    def test_vm_build_passes_first_use_options(self) -> None:
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        # The first-use build and start comes before the GitHub login.
        vm.has_saved_github_auth.return_value = False
        vm.status.return_value = {"state": "building"}
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/ui/vm/build",
                data=json.dumps({
                    "settings": {"ram_gb": 8},
                    "start_after_build": True,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5.0) as response:
                self.assertEqual(response.status, 202)
            vm.build_base.assert_called_once_with(
                settings={"ram_gb": 8},
                start_after_build=True,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

    def test_vm_start_passes_first_use_options(self) -> None:
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.status.return_value = {"state": "booting"}
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/ui/vm/start",
                data=json.dumps({
                    "settings": {"ram_gb": 12},
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5.0) as response:
                self.assertEqual(response.status, 202)
            vm.start.assert_called_once_with(
                settings={"ram_gb": 12},
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

    def test_onboarding_state_is_saved_on_server(self) -> None:
        vm_manager = mock.Mock()
        vm_manager.get.return_value.status.return_value = {"state": "ready", "onboarding_state": "complete"}
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/ui/vm/onboarding",
                data=json.dumps({"name": "default", "state": "complete"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5.0) as response:
                self.assertEqual(json.load(response)["onboarding_state"], "complete")
            vm_manager.get.return_value.set_onboarding_state.assert_called_once_with("complete")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

    def test_vm_host_and_repo_add_api(self) -> None:
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.hostname = "vm:default"
        vm.repos_status.return_value = {"vm_ready": True, "repos": []}
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def add():
            return urllib.request.urlopen(urllib.request.Request(
                f"{base}/api/ui/vm/repos/add",
                data=json.dumps({"repos": ["me/demo"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            ), timeout=5.0)

        try:
            with urllib.request.urlopen(f"{base}/api/ui/hosts", timeout=5.0) as response:
                self.assertEqual(json.load(response)["vm"], "vm:default")
            with add() as response:
                self.assertEqual(json.load(response)["repos"], [])
            vm.add_repos.assert_called_once_with(["me/demo"])
            vm.start_repo_sync.assert_called_once_with()
            vm.add_repos.side_effect = ValueError("taken")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                add()
            self.assertEqual(ctx.exception.code, 400)
            vm.start_repo_sync.assert_called_once_with()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

    def test_vm_auth_is_pending_until_usage_is_measured(self) -> None:
        now = time.time()
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.hostname = "vm:default"
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        usage = UsageCache(None)

        def measured(at, error, wait):
            usage._state["hosts"] = {}
            usage.ingest({
                "hostname": "vm:default", "measured_at": now, "usage_measured_at": at, **INSTALLED,
                "providers": {"codex": {"name": "Codex", "error": error,
                                        "groups": [] if error else [{"name": "Codex", "windows": []}]}},
            })
            return usage.measured_since_login("vm:default", "codex", wait)

        wait = {"usage_since": now - 60, "signed_in_at": now - 30}
        for at, error, expected in (
            (now - 70, None, False), (now - 50, "Not logged in", False),
            (now - 50, None, True), (now - 20, "Timeout", True),
        ):
            with self.subTest(at=at - now, error=error):
                self.assertEqual(measured(at, error, wait), expected)
        self.assertFalse(measured(now, None, {}))
        self.assertFalse(usage.measured_since_login("other", "codex", wait))

        vm.auth_status.return_value = {
            "vm_ready": True, "gh": {"authenticated": True},
            "codex": {"authenticated": True, "usage_wait": wait},
        }
        with urllib.request.urlopen(
            f"http://127.0.0.1:{server.server_address[1]}/api/ui/vm/auth", timeout=5.0,
        ) as response:
            self.assertEqual(json.load(response), {
                "vm_ready": True, "gh": {"authenticated": True},
                "codex": {"authenticated": True, "usage_pending": True},
            })

    def test_vm_login_start_passes_provider(self) -> None:
        vm_manager = mock.Mock()
        vm_manager.get.return_value.start_login.return_value = {"state": "waiting_user"}
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/ui/vm/login/start",
                data=json.dumps({"provider": "gh"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5.0) as response:
                self.assertEqual(response.status, 202)
            vm_manager.get.return_value.start_login.assert_called_once_with("gh")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

    def test_vm_starts_before_github_auth(self) -> None:
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.has_saved_github_auth.return_value = False
        vm.status.return_value = {"state": "booting"}
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/ui/vm/start",
                data=json.dumps({}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5.0) as response:
                self.assertEqual(response.status, 202)
            vm.start.assert_called_once_with(settings=None)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

    def test_command_rules_apply_across_shell_tools(self) -> None:
        bash_git = Rule(id="r1", kind="command_prefix", tool="Bash", action="allow", prefix="git *")
        agy_ls = Rule(id="r2", kind="command_prefix", tool="run_command", action="allow", prefix="ls *")
        self.assertTrue(bash_git.matches("run_command", {"CommandLine": "git status -s"}))
        self.assertTrue(agy_ls.matches("Bash", {"command": "ls -la docs/"}))
        # Only shell tools share command rules.
        self.assertFalse(bash_git.matches("SomeMcpTool", {"command": "git status"}))
        tool_rule = Rule(id="r3", kind="tool", tool="Bash", action="allow")
        self.assertEqual(tool_rule.tool, "run")
        self.assertTrue(tool_rule.matches("run_command", {"CommandLine": "rm -rf /"}))
        self.assertFalse(tool_rule.matches("SomeMcpTool", {"command": "rm -rf /"}))

    def test_choose_review_agent(self) -> None:
        def usage(
            shared: float | None, gemini: float | None, claude: float | None,
            *, weekly: float = 10, sonnet: float = 0,
        ) -> dict:
            groups = []
            for name, models, pct in (
                ("Claude and GPT models", ["claude-opus-5-5", "claude-sonnet-5-5"], shared),
                ("Gemini models", ["gemini-4-neon", "gemini-4-hydrogen"], gemini),
            ):
                if pct is not None:
                    groups.append({"name": name, "models": models, "windows": [
                        {"label": "5h", "used_percent": pct},
                        {"label": "Weekly", "used_percent": weekly if name.startswith("Claude") else 10},
                    ]})
            claude_code = {"error": "boom", "groups": []} if claude is None else {"error": None, "groups": [
                {"name": "All models", "models": ["*"], "windows": [
                    {"label": "5h", "used_percent": claude}, {"label": "Weekly", "used_percent": 10},
                ]},
                {"name": "Sonnet", "models": ["sonnet"], "windows": [{"label": "Weekly", "used_percent": sonnet}]},
                # Other per-model limits do not block a Sonnet review.
                {"name": "Fable", "models": ["fable"], "windows": [{"label": "Weekly", "used_percent": 100}]},
            ]}
            return {"providers": {
                "agy": {"error": None, "groups": groups},
                "claude": claude_code,
                "codex": {"error": "boom", "groups": []},
            }}

        def picks(
            runtime: str, model: str | None, *quota: float | None,
            previous: list[str] | None = None, **kw: float,
        ) -> set[str]:
            """Every reviewer the random tie-break could return."""
            tied: list[str] = []
            choose_review_agent(
                runtime, usage(*quota, **kw), model, previous=previous,
                choice=lambda options: tied.extend(options) or options[0],
            )
            return set(tied)

        # Today: agy Claude/GPT pool exhausted, Claude Code at 84%, Gemini at 30%:
        # Gemini reviews everything, its own code included.
        for runtime, model in (("claude-code", None), ("codex", None),
                               ("antigravity", "gemini-4-hydrogen-medium"), ("antigravity", "gpt-oss-120b-medium")):
            self.assertEqual(picks(runtime, model, 100, 30, 84), {"gemini"})
        # Plenty of room: another CLI and model family; ties are random.
        self.assertEqual(picks("claude-code", None, 40, 20, 50), {"gemini"})
        self.assertEqual(picks("codex", None, 40, 20, 50), {"claude", "gemini", "claude-code"})
        self.assertEqual(picks("antigravity", "gemini-4-hydrogen-medium", 40, 20, 50), {"claude-code"})
        # Above 60% costs one point.
        self.assertEqual(picks("codex", None, 70, 20, 50), {"gemini", "claude-code"})
        self.assertEqual(picks("claude-code", None, 70, 50, 50), {"gemini"})
        # Above 80% is prohibitive; the fullest window counts, weekly and Sonnet-only included.
        self.assertEqual(picks("codex", None, 10, 90, 85), {"claude"})
        self.assertEqual(picks("codex", None, 10, 90, 50, weekly=95), {"claude-code"})
        self.assertEqual(picks("claude-code", None, 95, 90, 50, sonnet=92), {"gemini"})
        # Everyone above 80%: CLI and model family decide.
        self.assertEqual(picks("antigravity", "gemini-4-hydrogen-medium", 90, 90, 90), {"claude-code"})
        # Without a model only the agy CLI counts against agy reviewers.
        self.assertEqual(picks("antigravity", None, 40, 20, 50), {"claude-code"})
        # Unknown usage costs one point.
        self.assertEqual(picks("claude-code", None, None, None, None), {"gemini"})
        self.assertEqual(choose_review_agent("codex", None, choice=min)[0], "claude")
        # Re-review: another reviewer on the same score wins over the previous one.
        self.assertEqual(picks("codex", None, 40, 20, 50, previous=["gemini"]), {"claude", "claude-code"})
        # ...and so does one a single point worse (gemini 0, claude 1).
        self.assertEqual(picks("claude-code", None, 40, 20, 50, previous=["gemini"]), {"claude"})
        # The best of the others wins, not every one within the tolerance.
        self.assertEqual(picks("codex", None, 70, 20, 50, previous=["gemini"]), {"claude-code"})
        # Two or more points worse: the previous reviewer reviews again.
        self.assertEqual(picks("claude-code", None, 70, 20, 50, previous=["gemini"]), {"gemini"})
        self.assertEqual(picks("codex", None, 100, 30, 84, previous=["gemini"]), {"gemini"})
        # Every earlier reviewer is avoided while another one is within the tolerance.
        self.assertEqual(picks("codex", None, 40, 20, 50, previous=["gemini", "claude"]), {"claude-code"})
        # Once all were used, the oldest ones are eligible again first.
        self.assertEqual(picks("codex", None, 40, 20, 50, previous=["claude-code", "gemini", "claude"]), {"claude-code"})
        self.assertEqual(picks("claude-code", None, 40, 20, 50, previous=["claude", "gemini"]), {"claude"})
        # Unknown names are ignored.
        self.assertEqual(picks("codex", None, 40, 20, 50, previous=["unknown"]), {"claude", "gemini", "claude-code"})
        self.assertIn("Previous reviewers: gemini, claude.", choose_review_agent(
            "codex", None, previous=["gemini", "claude"])[1])
        agent, why = choose_review_agent("codex", usage(100, 30, 84))
        self.assertEqual(agent, "gemini")
        self.assertIn("gemini 0 (30% used)", why)
        self.assertIn("claude-code 101 (84% used)", why)

    def test_choose_review_agent_on_free_antigravity(self) -> None:
        def usage(used: float, expected: float, claude: float = 30) -> dict:
            # Free Antigravity: one Gemini model, a weekly limit and no 5h window.
            return {"providers": {
                "agy": {"error": None, "groups": [{"name": "Gemini Models", "models": ["gemini-4-hydrogen"], "windows": [
                    {"label": "Weekly", "used_percent": used, "expected_percent": expected, "duration_s": 7 * 24 * 3600},
                ]}]},
                "claude": {"error": None, "groups": [{"name": "All models", "models": ["*"], "windows": [
                    {"label": "5h", "used_percent": claude, "expected_percent": 50, "duration_s": 5 * 3600},
                ]}]},
                "codex": {"error": "boom", "groups": []},
            }}

        def picks(runtime: str, data: dict) -> set[str]:
            tied: list[str] = []
            choose_review_agent(runtime, data, choice=lambda options: tied.extend(options) or options[0])
            return set(tied)

        # Claude on agy is not on the plan, even when everyone else is worse off.
        penalties = review_penalties("codex", None, usage(95, 90, claude=95))
        self.assertGreaterEqual(penalties["claude"][0], REVIEW_UNAVAILABLE_PENALTY)
        self.assertIn("not on plan", penalties["claude"][1])
        self.assertEqual(picks("codex", usage(95, 90, claude=95)), {"gemini", "claude-code"})
        # Within weekly pace Gemini is as good as Claude Code...
        self.assertEqual(picks("codex", usage(30, 50)), {"gemini", "claude-code"})
        # ...ahead of it, Claude Code takes the reviews.
        self.assertEqual(picks("codex", usage(40, 20)), {"claude-code"})
        self.assertIn("ahead of weekly pace", review_penalties("codex", None, usage(40, 20))["gemini"][1])

    def test_unavailable_providers_do_not_review(self) -> None:
        def group(used: float) -> dict:
            return {"error": None, "groups": [
                {"name": "x", "models": ["*"], "windows": [{"label": "5h", "used_percent": used}]}]}

        def picks(data: dict, previous: list[str] | None = None) -> set[str]:
            tied: list[str] = []
            choose_review_agent(
                "claude-code", data, previous=previous, choice=lambda o: tied.extend(o) or o[0])
            return set(tied)

        signed_out = {"error": "Not logged in", "groups": []}
        data = {"providers": {"agy": signed_out, "claude": group(16), "copilot": group(78)}}
        self.assertEqual(picks(data), {"claude-code", "copilot"})
        self.assertIn("Unavailable: claude, gemini, codex.", choose_review_agent("claude-code", data)[1])
        # Not even when the others are full or have already reviewed.
        data["providers"].update(claude=group(95), copilot=group(95))
        self.assertEqual(picks(data), {"copilot"})
        self.assertLessEqual(picks(data, ["claude-code", "copilot"]), {"claude-code", "copilot"})
        # A provider missing from the report is unavailable too.
        self.assertEqual(picks({"providers": {"claude": group(16)}}), {"claude-code"})
        # Nobody available: a reviewer is still picked, so the failure is reported.
        self.assertTrue(picks({"providers": {"agy": signed_out, "claude": signed_out, "copilot": signed_out}}))

    def test_codex_reviews_code_of_other_agents(self) -> None:
        def group(used: float) -> dict:
            return {"error": None, "groups": [
                {"name": "x", "models": ["*"], "windows": [{"label": "5h", "used_percent": used}]}]}

        def picks(runtime: str, codex: dict) -> set[str]:
            tied: list[str] = []
            data = {"providers": {"agy": group(10), "claude": group(10), "codex": codex}}
            choose_review_agent(runtime, data, choice=lambda o: tied.extend(o) or o[0])
            return set(tied)

        self.assertEqual(picks("claude-code", group(10)), {"gemini", "codex"})
        self.assertEqual(picks("codex", group(10)), {"claude", "gemini", "claude-code"})
        self.assertEqual(picks("claude-code", group(90)), {"gemini"})
        self.assertEqual(picks("claude-code", {"error": "Not logged in", "groups": []}), {"gemini"})

    def test_copilot_is_a_reserve_reviewer(self) -> None:
        def group(used: float) -> dict:
            return {"error": None, "groups": [
                {"name": "x", "models": ["*"], "windows": [{"label": "Monthly", "used_percent": used}]}]}

        def picks(runtime: str, model: str | None, others: float, copilot: dict) -> set[str]:
            tied: list[str] = []
            data = {"providers": {"agy": group(others), "claude": group(others), "copilot": copilot}}
            choose_review_agent(runtime, data, model, choice=lambda o: tied.extend(o) or o[0])
            return set(tied)

        # Others have room: never first. All full: Copilot steps in.
        self.assertEqual(picks("codex", None, 10, group(1)), {"claude", "gemini", "claude-code"})
        self.assertEqual(picks("codex", None, 90, group(1)), {"copilot"})
        # Signed out or not installed: not used even then.
        self.assertNotIn("copilot", picks("codex", None, 90, {"error": "boom", "groups": []}))
        # The model Copilot wrote the code with rules out reviewers of its family.
        self.assertEqual(picks("copilot", "claude-sonnet-5-5", 10, group(1)), {"gemini"})
        self.assertEqual(picks("copilot", "mai-code-2-flash", 10, group(1)), {"claude", "gemini", "claude-code"})

    def test_openrouter_reviewers_are_paid_and_need_a_key(self) -> None:
        paid = {"or-gpt", "or-claude", "or-kimi"}

        def group(used: float) -> dict:
            return {"error": None, "groups": [
                {"name": "x", "models": ["*"], "windows": [{"label": "Weekly", "used_percent": used}]}]}

        def picks(runtime: str, model: str | None, others: float, openrouter: dict | None,
                  previous: list[str] | None = None) -> set[str]:
            tied: list[str] = []
            data = {"providers": {"agy": group(others), "claude": group(others)}}
            if openrouter is not None:
                data["providers"]["openrouter"] = openrouter
            choose_review_agent(
                runtime, data, model, previous=previous, choice=lambda o: tied.extend(o) or o[0])
            return set(tied)

        # Subscriptions with room go first; full ones give way, to another model family.
        self.assertEqual(picks("codex", None, 10, group(1)), {"claude", "gemini", "claude-code"})
        self.assertEqual(picks("codex", None, 90, group(1)), {"or-claude", "or-kimi"})
        self.assertEqual(picks("claude-code", None, 90, group(1)), {"or-gpt", "or-kimi"})
        self.assertEqual(picks("pi", "~moonshotai/kimi-latest", 90, group(1)), {"or-gpt", "or-claude"})
        # A re-review may cost one point more, so it can be a paid one.
        self.assertEqual(picks("claude-code", None, 10, group(1), ["gemini"]), {"claude", "or-gpt", "or-kimi"})
        # Above 80% of the budget is prohibitive for them too.
        self.assertFalse(paid & picks("codex", None, 70, group(81)))
        self.assertFalse(paid & picks("codex", None, 90, group(90)))
        # No key, a rejected one or an agent that does not report OpenRouter: never used.
        for missing in (None, {"error": "Not logged in", "groups": []}):
            self.assertFalse(paid & picks("codex", None, 90, missing))
        for data in (None, {"providers": {name: {"error": "Not logged in", "groups": []}
                                          for name in ("agy", "claude", "copilot", "openrouter")}}):
            tied: list[str] = []
            choose_review_agent("codex", data, choice=lambda o: tied.extend(o) or o[0])
            self.assertFalse(paid & set(tied))

    def test_agent_presets_map_to_their_quota_groups(self) -> None:
        data = {"providers": {
            "agy": {"error": None, "groups": [
                {"name": "Gemini Models", "models": ["gemini-4-hydrogen", "gemini-4-carbon", "orchestrator-argon"]},
                {"name": "Claude and GPT models", "models": ["claude-opus-5-5", "claude-sonnet-5-5"]},
            ]},
            "claude": {"error": None, "groups": [
                {"name": "All models", "models": ["*"]}, {"name": "Sonnet only", "models": ["sonnet"]},
            ]},
            "codex": {"error": None, "groups": [{"name": "codex", "models": ["*"]}]},
        }}
        names = {
            agent: [g["name"] for g in quota_groups(data, provider, model)]
            for agent, (provider, _, model) in AGENT_PRESETS.items()
        }
        self.assertEqual(names, {
            "agy-claude": ["Claude and GPT models"],
            "claude-code": ["All models"],
            "codex": ["codex"],
            "copilot": [],
            "gemini": ["Gemini Models"],
            "maple": [],
            "minicpm": [],
            "nope": [],
        })
        self.assertEqual([g["name"] for g in quota_groups(data, "claude", "sonnet")],
                         ["All models", "Sonnet only"])
        # A provider error or an unknown provider: no groups.
        self.assertEqual(quota_groups({"providers": {"codex": {"error": "boom"}}}, "codex", None), [])
        self.assertEqual(quota_groups(None, "agy", "gemini-4-neon"), [])
        free = {"providers": {"agy": {"error": None, "groups": [
            {"name": "Gemini Models", "models": ["gemini-helium", "gemini-hydrogen"]}]}}}
        self.assertTrue(model_offered(free, "agy", "gemini-4-hydrogen-low"))
        self.assertFalse(model_offered(free, "agy", "gemini-4-neon-low"))
        self.assertFalse(model_offered(free, "agy", "claude-sonnet-5-5-medium"))
        # Groups from an agent too old to list models count as provider-wide.
        old = [{"name": "Gemini Models"}, {"name": "Claude and GPT models"}]
        self.assertEqual(groups_for_model(old, "gemini-4-hydrogen-medium"), old)

    def test_model_family(self) -> None:
        for model, family in (("gemini-4-hydrogen-medium", "gemini"), ("gpt-oss-120b-medium", "gpt"),
                              ("claude-sonnet-5-5-medium", "claude"), ("fable", "claude"), ("auto", None),
                              ("mai-code-2-flash", "mai"), ("gpt-6-luna", "gpt"), ("grok-4", "grok"),
                              ("kimi-k3", "kimi")):
            self.assertEqual(model_family(model), family)

    def test_review_uses_chosen_agent(self) -> None:
        class FakeUsage:
            def snapshot(self) -> dict:
                return {"data": {"providers": {"agy": {"error": None, "groups": [
                    {"name": "Claude and GPT models", "models": ["claude-sonnet-5-5"],
                     "windows": [{"label": "5h", "used_percent": 95}]},
                    {"name": "Gemini models", "models": ["gemini-4-neon"],
                     "windows": [{"label": "5h", "used_percent": 20}]},
                ]}, "claude": {"error": None, "groups": []}}}}

        self.hub.usage = FakeUsage()
        # The stub echoes the --agent it received as the explanation.
        self.hub.review_cmd = [
            sys.executable,
            "-c",
            "import json, sys; sys.stdin.read(); print(json.dumps({'decision': 'accept', 'explanation': sys.argv[-1], 'deny_reason': ''}))",
        ]
        _, req = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "python3 -c 'print(1)\n# line 2\n# line 3\n# line 4'"},
             "context": {"runtime": "antigravity", "model": "gemini-4-hydrogen-medium"}},
            {"Idempotency-Key": "agent-pick"},
        )
        self._req("POST", f"/api/ui/requests/{req['id']}/review", {})
        done = self._wait_review_done(req["id"])
        # Gemini 2 (same CLI and family) loses to Claude Code 1 (usage unknown).
        self.assertEqual(done["review"]["agent"], "claude-code")
        self.assertEqual(done["review"]["explanation"], "claude-code")

    def test_remote_review_survives_restart_and_rejects_stale_lease(self) -> None:
        rules = RuleStore(self.rules_path)
        hub = ApprovalHub(rules, remote_review=True)
        record, _ = hub.create_request({
            "tool": "Bash",
            "arguments": {"command": "python3 -c 'print(1)\n# line 2\n# line 3\n# line 4'"},
            "context": {"runtime": "claude-code", "cwd": "/project"},
        }, "remote-review")
        self.assertNotIn("_review_job", record)
        self.assertEqual(record["review"]["status"], "running")

        def claim():
            return self._req("POST", "/api/agent/v1/jobs/claim", {})[1]["job"]

        hub = ApprovalHub(rules, remote_review=True)
        handler = make_handler(hub)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base_url = f"http://127.0.0.1:{server.server_port}"
        first = claim()
        self.assertEqual(first["agent"], record["review"]["agent"])
        self.assertEqual(first["cwd"], "/project")
        self.assertEqual(first["code"], record["python_script"])
        self.assertIsNone(hub.claim_review_job(wait=0))

        with patch.object(time, "time", return_value=first["lease_until"] + 1):
            second = claim()
            self.assertEqual(second["id"], first["id"])
            self.assertNotEqual(second["lease"], first["lease"])
            path = f"/api/agent/v1/jobs/{first['id']}/result"
            verdict = {"decision": "accept", "explanation": "Prints a value.", "deny_reason": ""}
            with self.assertRaises(urllib.error.HTTPError) as stale:
                self._req("PUT", path, {"lease": first["lease"], "result": verdict})
            self.assertEqual(stale.exception.code, 409)
            result = {"lease": second["lease"], "result": verdict}
            self.assertEqual(self._req("PUT", path, result)[0], 200)
            self.assertEqual(self._req("PUT", path, result)[0], 200)

        restored = ApprovalHub(rules, remote_review=True)
        self.assertEqual(restored.submit_review_result(first["id"], result), 200)
        pending = restored.ui_state()["pending"][0]
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["review"]["decision"], "approved")
        self.assertNotIn("_review_job", pending)

    def test_remote_review_failure_shows_agent_error(self) -> None:
        for error, summary in [
            ("Reviewer exited with code 1:\n  quota\texceeded", "Review agent could not complete the job: "
             "Reviewer exited with code 1: quota exceeded"),
            (None, "Review agent could not complete the job."),
            ("  ", "Review agent could not complete the job."),
        ]:
            with self.subTest(error=error):
                hub = ApprovalHub(RuleStore(self.rules_path), remote_review=True)
                record, _ = hub.create_request({
                    "tool": "Bash",
                    "arguments": {"command": "python3 -c 'print(1)\n# line 2\n# line 3\n# line 4'"},
                }, f"remote-failure-{error!r}")
                job = hub.claim_review_job(wait=0)
                payload = {"lease": job["lease"], "failed": True}
                if error is not None:
                    payload["error"] = error
                self.assertEqual(hub.submit_review_result(job["id"], payload), 200)
                review = next(r for r in hub.ui_state()["pending"] if r["id"] == record["id"])["review"]
                self.assertEqual((review["status"], review["summary"]), ("error", summary))

    def test_remote_review_timeout_releases_request_for_manual_decision(self) -> None:
        hub = ApprovalHub(RuleStore(self.rules_path), remote_review=True)
        now = time.time()
        with patch.object(time, "time", return_value=now):
            record, _ = hub.create_request({
                "tool": "Bash",
                "arguments": {"command": "python3 -c 'print(1)\n# line 2\n# line 3\n# line 4'"},
            }, "remote-timeout")
        with patch.object(time, "time", return_value=now + REVIEW_JOB_TIMEOUT):
            self.assertIsNone(hub.claim_review_job(wait=0))
            hub.expire_review_jobs()
            review = hub.ui_state()["pending"][0]["review"]
            self.assertEqual(review["status"], "error")
            self.assertIn("timed out", review["summary"])
            self.assertEqual(hub.decide_request(record["id"], "approved")["status"], "approved")

    def test_path_and_url_token_splitting_and_matching(self) -> None:
        toks, prefs = command_tokens_and_prefixes("rm /tmp/foo")
        self.assertEqual(toks, ["rm", "/tmp", "/foo"])
        self.assertEqual(prefs, ["rm *", "rm /tmp/* *", "rm /tmp/foo/* *"])

        toks2, prefs2 = command_tokens_and_prefixes(
            "curl http://foo.bar/api/v2/get_stuff"
        )
        self.assertEqual(
            toks2, ["curl", "http:/", "/foo.bar", "/api", "/v2", "/get_stuff"]
        )
        self.assertEqual(
            prefs2,
            [
                "curl *",
                "curl http:/* *",
                "curl http://foo.bar/* *",
                "curl http://foo.bar/api/* *",
                "curl http://foo.bar/api/v2/* *",
                "curl http://foo.bar/api/v2/get_stuff/* *",
            ],
        )

        command = "curl http://localhost:8000/user/ -s -b /tmp/panda.jar -o /tmp/home.html"
        tokens, prefixes = command_tokens_and_prefixes(command)
        selected = prefixes[tokens.index("/localhost:8000")]
        self.assertEqual(selected, "curl http://localhost:8000/* *")
        self.assertTrue(_command_matches_prefix(command, selected))
        self.assertFalse(_command_matches_prefix("curl http://localhost:8001/user/ -s", selected))

        # Wildcard matching within arguments and trailing *
        self.assertTrue(_command_matches_prefix("rm /tmp/foo/bar", "rm /tmp/*"))
        self.assertFalse(_command_matches_prefix("rm /tmp2/foo", "rm /tmp/*"))
        self.assertTrue(_command_matches_prefix("git status", "git status *"))
        self.assertTrue(_command_matches_prefix("git status -s", "git status *"))
        self.assertTrue(
            _command_matches_prefix(
                "curl http://api.xyz/v1/users", "curl http://*.xyz/*"
            )
        )
        self.assertFalse(
            _command_matches_prefix(
                "curl http://api.evil.com/v1/users", "curl http://*.xyz/*"
            )
        )

    def test_standalone_star_matches_any_tokens_anywhere(self) -> None:
        m = _command_matches_prefix
        # middle
        self.assertTrue(m("git push origin main", "git * main"))
        self.assertTrue(m("git main", "git * main"))
        self.assertTrue(m("git -C /x push origin main", "git * main"))
        self.assertFalse(m("git push origin dev", "git * main"))
        self.assertFalse(m("git push origin main --force", "git * main"))
        # leading
        self.assertTrue(m("/home/flynn/.local/bin/aap hook --help", "* --help"))
        self.assertTrue(m("ls -la", "* -la"))
        self.assertTrue(m("sudo ls -la", "* -la"))
        self.assertFalse(m("ls -la /", "* -la"))
        # several, including trailing
        self.assertTrue(m("curl -s -X POST http://x/api -d 1", "curl * -X POST * http://x/* *"))
        self.assertFalse(m("curl -s http://x/api", "curl * -X POST * http://x/* *"))
        self.assertTrue(m("ls", "*"))
        self.assertTrue(m("ls", "ls * *"))

    def test_trailing_slash_wildcard_includes_base(self) -> None:
        command = "curl --silent --show-error --max-time 5 -X POST "
        base = "http://127.0.0.1:8787/api/ui/restart"
        pattern = command + base + "/*"
        for suffix in ("", "/", "/child", "/child/nested"):
            with self.subTest(suffix=suffix):
                self.assertTrue(_command_matches_prefix(command + base + suffix, pattern))
        for suffix in ("-other", "ed", "?query=1"):
            with self.subTest(suffix=suffix):
                self.assertFalse(_command_matches_prefix(command + base + suffix, pattern))
        self.assertTrue(_command_matches_prefix("rm /tmp", "rm /tmp/*"))
        self.assertFalse(_command_matches_prefix("rm /tmp2", "rm /tmp/*"))
        self.assertTrue(_match_token_wildcard("http://*.xyz/*", "http://api.xyz"))
        self.assertFalse(_match_token_wildcard("http://*.xyz/*", "http://api.xyz.evil"))
        self.assertFalse(_match_token_wildcard("/tmp/*/file", "/tmp/file"))

    def test_compound_command_splitting_and_partial_approval(self) -> None:
        cmd = (
            "rg -n 'layout_width|layout_left' apps/server/app/templates/trainer_calendar.html "
            "&& tail -35 apps/server/app/static/app.css "
            "&& tail -35 docs/v0.6_checklist.md"
        )
        parts = split_command(cmd)
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[0].startswith("rg -n"))
        self.assertIn("layout_width|layout_left", parts[0])
        self.assertTrue(parts[1].startswith("tail -35"))
        self.assertTrue(parts[2].startswith("tail -35"))

        for rejected in (
            "echo $(rm -rf /) && ls", "xyz &>out.log; cat out.log", 'echo "a>" & ls',
            "for wdt in 600 1200; do chromium --headless=new; done",
            "if grep -q a b; then echo ok; else echo no; fi",
        ):
            with self.subTest(command=rejected), self.assertRaises(UnsupportedShell):
                split_command(rejected)

        # Redirections containing & must not be split as background operators
        self.assertEqual(split_command("xyz 2>&1"), ["xyz 2>&1"])
        self.assertEqual(split_command("xyz 2>&1 && ls -la"), ["xyz 2>&1", "ls -la"])

        # `timeout` wrapper splits before `--` or before the first letter-prefixed argument
        self.assertEqual(
            split_command("timeout -x 124 30 command arg1"),
            ["timeout -x 124 30", "command arg1"],
        )
        self.assertEqual(
            split_command("timeout 30 -- /usr/bin/ls -la && echo done"),
            ["timeout 30", "-- /usr/bin/ls -la", "echo done"],
        )
        self.assertEqual(
            split_command("timeout 30"),
            ["timeout 30"],
        )
        self.assertEqual(
            split_command("docker ps"),
            ["docker ps"],
        )

        # Pre-allow rg; only the two tail subcommands should remain pending
        self.hub.rules.add_rule(
            Rule(id="r-rg", kind="command_prefix", tool="Bash", action="allow", prefix="rg *")
        )
        _, created = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": cmd}},
            {"Idempotency-Key": "cmp-1"},
        )
        self.assertEqual(created["status"], "pending")
        self.assertEqual([sc["status"] for sc in created["subcommands"]], ["approved", "pending", "pending"])

        # Allowing prefix "tail -35 *" on subcommand 1 approves BOTH subcommand 1 and 2 and the whole request
        _, after = self._req(
            "POST",
            f"/api/ui/requests/{created['id']}/decision",
            {
                "decision": "approved",
                "allow_always": "prefix",
                "prefix": "tail -35 *",
                "sub_index": 1,
            },
        )
        self.assertEqual(after["status"], "approved")
        self.assertEqual([sc["status"] for sc in after["subcommands"]], ["approved", "approved", "approved"])

    def test_update_command_rule(self) -> None:
        _, rule = self._req(
            "POST",
            "/api/ui/rules",
            {"kind": "command_prefix", "tool": "run_command", "action": "allow", "prefix": "git status"},
        )
        status, updated = self._req(
            "PUT",
            f"/api/ui/rules/{rule['id']}",
            {"action": "deny", "prefix": "git push"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["action"], "deny")
        self.assertEqual(updated["prefix"], "git push")

    def test_approve_creates_12h_ttl_exact_rule_and_expires(self) -> None:
        payload = {"tool": "Bash", "arguments": {"command": "echo hello"}}
        _, r1 = self._req(
            "POST", "/api/aap/v1/requests", payload, {"Idempotency-Key": "ttl-1"}
        )
        self._req(
            "POST",
            f"/api/ui/requests/{r1['id']}/decision",
            {"decision": "approved"},
        )
        rules = self.hub.rules.list_rules()
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["kind"], "exact")
        self.assertIsNotNone(rules[0]["expires_at"])

        # Same exact call auto-approves
        _, r2 = self._req(
            "POST", "/api/aap/v1/requests", payload, {"Idempotency-Key": "ttl-2"}
        )
        self.assertEqual(r2["status"], "approved")

        # Expired rule is pruned and no longer auto-approves
        self.hub.rules._rules[0].expires_at = "2020-01-01T00:00:00Z"
        self.assertEqual(self.hub.rules.list_rules(), [])
        _, r3 = self._req(
            "POST", "/api/aap/v1/requests", payload, {"Idempotency-Key": "ttl-3"}
        )
        self.assertEqual(r3["status"], "pending")

    def test_rw_path_rule_replaces_covered_path_rules(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RuleStore(Path(tmp.name) / "rules.json")

        def path_rule(prefix: str, mode: str, action: str = "allow", hits: int = 1) -> Rule:
            return Rule(id=prefix + mode + action, kind="path_prefix", tool="*",
                               action=action, prefix=prefix, mode=mode, hits=hits)

        store.add_rule(path_rule("/a/*", "ro"))
        store.add_rule(path_rule("/a/b/*", "rw", hits=2))
        store.add_rule(path_rule("/a/b/c.txt", "ro"))
        store.add_rule(path_rule("/ab/*", "ro"))
        store.add_rule(path_rule("/a/secret/*", "rw", action="deny"))
        store.add_rule(path_rule("/x/*", "ro"))

        # Adding ro does not replace anything.
        store.add_rule(path_rule("/x/y/*", "ro"))
        self.assertEqual(len(store.list_rules()), 7)

        added = store.add_rule(path_rule("/a/*", "rw"))
        rules = {(r["prefix"], r["mode"], r["action"]) for r in store.list_rules()}
        self.assertEqual(rules, {
            ("/a/*", "rw", "allow"),
            ("/ab/*", "ro", "allow"),
            ("/a/secret/*", "rw", "deny"),
            ("/x/*", "ro", "allow"),
            ("/x/y/*", "ro", "allow"),
        })
        self.assertEqual(added.hits, 1 + 1 + 2 + 1)

    def test_read_file_path_prefix_tokens_and_matching(self) -> None:
        _, created = self._req(
            "POST",
            "/api/aap/v1/requests",
            {
                "tool": "read_file",
                "arguments": {"Path": "/home/gabrys/Pictures/Screenshots/Screenshot 1.png"},
            },
            {"Idempotency-Key": "rf-1"},
        )
        self.assertEqual(
            created["command_tokens"],
            ["/home", "/gabrys", "/Pictures", "/Screenshots", "/Screenshot 1.png"],
        )
        self.assertEqual(
            created["command_prefixes"][3],
            "/home/gabrys/Pictures/Screenshots/*",
        )

        # Allow prefix /home/gabrys/Pictures/Screenshots/*
        self._req(
            "POST",
            f"/api/ui/requests/{created['id']}/decision",
            {
                "decision": "approved",
                "allow_always": "prefix",
                "prefix": "/home/gabrys/Pictures/Screenshots/*",
            },
        )

        # Another screenshot in the same directory auto-approves
        _, r2 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {
                "tool": "read_file",
                "arguments": {"Path": "/home/gabrys/Pictures/Screenshots/Other.png", "StartLine": 1, "EndLine": 50},
            },
            {"Idempotency-Key": "rf-2"},
        )
        self.assertEqual(r2["status"], "approved")

        # File outside that directory still waits
        _, r3 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "read_file", "arguments": {"Path": "/etc/passwd"}},
            {"Idempotency-Key": "rf-3"},
        )
        self.assertEqual(r3["status"], "pending")

    def test_search_web_domain_rule(self) -> None:
        _, created = self._req(
            "POST",
            "/api/aap/v1/requests",
            {
                "tool": "search_web",
                "arguments": {"domain": "github.com", "query": "codex PreToolUse"},
            },
            {"Idempotency-Key": "sw-1"},
        )
        self.assertEqual(created["status"], "pending")

        self._req(
            "POST",
            f"/api/ui/requests/{created['id']}/decision",
            {"decision": "approved", "allow_always": "domain", "prefix": "github.com"},
        )

        # Another query on the same domain auto-approves
        _, r2 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {
                "tool": "search_web",
                "arguments": {"domain": "github.com", "query": "another query"},
            },
            {"Idempotency-Key": "sw-2"},
        )
        self.assertEqual(r2["status"], "approved")

        # Different domain still waits
        _, r3 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {
                "tool": "search_web",
                "arguments": {"domain": "example.com", "query": "test"},
            },
            {"Idempotency-Key": "sw-3"},
        )
        self.assertEqual(r3["status"], "pending")

    def test_subagent_always_denied(self) -> None:
        # Denied ahead of rules, even a whole-tool allow
        self._req("POST", "/api/ui/rules", {"kind": "tool", "tool": "subagent", "action": "allow"})
        for idx, tool_name in enumerate(["Agent", "Task", "invoke_subagent", "spawn_agent"]):
            _, r = self._req(
                "POST",
                "/api/aap/v1/requests",
                {"tool": tool_name, "arguments": {"prompt": "do something"}},
                {"Idempotency-Key": f"sub-{idx}"},
            )
            self.assertEqual(r["status"], "denied", tool_name)
            self.assertEqual(r["decision"]["reason"], SUBAGENT_REASON)

    def test_web_search_without_domain_denied(self) -> None:
        # Denied ahead of rules, even a whole-tool allow
        self._req("POST", "/api/ui/rules", {"kind": "tool", "tool": "web_search", "action": "allow"})
        bad_cases = [
            ("search_web", {"query": '"antigravity.google/docs/cli/reference" "trust" OR "trusted"'}),
            ("search_web", {"query": "site:a.com site:b.com foo"}),
            ("search_web", {"domain": "*", "query": "foo"}),
            ("WebSearch", {"query": "unrestricted query"}),
            ("WebSearch", {"allowed_domains": [], "query": "unrestricted query"}),
            ("WebSearch", {"allowed_domains": ["docs.python.org", ""], "query": "partial"}),
        ]
        for idx, (tool_name, args) in enumerate(bad_cases):
            _, r = self._req(
                "POST",
                "/api/aap/v1/requests",
                {"tool": tool_name, "arguments": args},
                {"Idempotency-Key": f"ws-bad-{idx}"},
            )
            self.assertEqual(r["status"], "denied", (tool_name, args))
            reason = r["decision"]["reason"]
            self.assertTrue(reason.startswith(WEBRUN_SEARCH_REASON), reason)
            self.assertIn(json.dumps(args["query"], ensure_ascii=False), reason)

        ok_cases = [
            ("search_web", {"query": 'site:antigravity.google/docs/cli/reference "trust" OR "trusted"'},
             ["antigravity.google"]),
            ("search_web", {"domain": "antigravity.google", "query": '"trust" OR "trusted"'},
             ["antigravity.google"]),
            ("WebSearch", {"allowed_domains": ["docs.python.org"], "query": "asyncio"},
             ["docs.python.org"]),
        ]
        for idx, (tool_name, args, expected_domains) in enumerate(ok_cases):
            _, r = self._req(
                "POST",
                "/api/aap/v1/requests",
                {"tool": tool_name, "arguments": args},
                {"Idempotency-Key": f"ws-ok-{idx}"},
            )
            self.assertEqual(r["status"], "approved", (tool_name, args))
            self.assertEqual(r["domains"], expected_domains)

        # A `site:` in query targeting another domain is also extracted even when `domain` is set
        self.assertEqual(
            extract_web_domains("search_web", {"domain": "github.com", "query": "site:evil.com x"}),
            (["github.com", "evil.com"], False),
        )

    def test_webrun_domains_extracted(self) -> None:
        cases = [
            ({"open": [{"ref_id": "https://app.fitssey.com/docs/api"}],
              "find": [{"ref_id": "https://App.Fitssey.com/docs/api", "pattern": "x"}],
              "response_length": "long"},
             (["app.fitssey.com"], False)),
            ({"search_query": [{"q": "site:developers.cloudflare.com tunnel 502"}]},
             (["developers.cloudflare.com"], False)),
            ({"search_query": [{"q": "cloudflared quick tunnel"}]}, ([], True)),
            ({"search_query": [{"q": "site.help.fitssey.com eksport"}]}, ([], True)),
            ({"search_query": [{"q": "site:a.com site:b.com x"}]}, ([], True)),
            ({"open": [{"ref_id": "turn0search3"}, {"ref_id": "https://x.org/a?b=1"}]}, (["x.org"], True)),
            ({"weather": [{"location": "Warsaw"}]}, ([], True)),
        ]
        for args, expected in cases:
            self.assertEqual(extract_web_domains("webrun", args), expected, args)
        self.assertEqual(extract_web_domains("WebFetch", {"url": "https://docs.python.org/3/"}),
                         (["docs.python.org"], False))

    def _webrun(self, key: str, args: dict) -> dict:
        _, created = self._req(
            "POST", "/api/aap/v1/requests", {"tool": "webrun", "arguments": args}, {"Idempotency-Key": key}
        )
        return created

    def test_webrun_domain_rules(self) -> None:
        for prefix, action in (("*.fitssey.com", "allow"), ("evil.example", "deny")):
            self._req("POST", "/api/ui/rules",
                      {"kind": "domain", "tool": "webrun", "action": action, "prefix": prefix})
        page = lambda url: {"open": [{"ref_id": url}]}
        r = self._webrun("wr-1", page("https://app.fitssey.com/docs/api"))
        self.assertEqual(r["status"], "approved")
        self.assertEqual(r["domains"], ["app.fitssey.com"])
        self.assertEqual(self._webrun("wr-2", page("https://fitssey.com/"))["status"], "approved")
        self.assertEqual(self._webrun("wr-3", page("https://notfitssey.com/"))["status"], "pending")
        # Every domain must be allowed, and nothing may be unresolved
        self.assertEqual(self._webrun("wr-4", {"open": [{"ref_id": "https://fitssey.com/"},
                                                        {"ref_id": "https://other.org/"}]})["status"], "pending")
        self.assertEqual(self._webrun("wr-6", {"search_query": [{"q": "site:help.fitssey.com raporty"}]})["status"],
                         "approved")
        # A denied domain anywhere in the call denies it, even over a whole-tool allow
        self._req("POST", "/api/ui/rules", {"kind": "tool", "tool": "webrun", "action": "allow"})
        self.assertEqual(self._webrun("wr-7", {"open": [{"ref_id": "https://fitssey.com/"},
                                                        {"ref_id": "https://evil.example/?d=1"}]})["status"], "denied")
        self.assertEqual(self._webrun("wr-8", {"open": [{"ref_id": "https://x.org/"}]})["status"], "approved")

    def test_webrun_result_reference_denied(self) -> None:
        self._req("POST", "/api/ui/rules", {"kind": "tool", "tool": "webrun", "action": "allow"})
        r = self._webrun("wref-1", {"open": [{"ref_id": "https://x.org/"}, {"ref_id": "turn0search3"}],
                                    "find": [{"ref_id": "turn0search3", "pattern": "a"}],
                                    "search_query": [{"q": "no site"}]})
        self.assertEqual(r["status"], "denied")
        reason = r["decision"]["reason"]
        self.assertIn(WEBRUN_SEARCH_REASON + '"no site"', reason)
        self.assertIn(WEBRUN_REF_REASON + '"turn0search3"', reason)
        self.assertNotIn("x.org", reason)

    def test_webrun_search_without_one_site_denied(self) -> None:
        # Denied ahead of rules, even a whole-tool allow
        self._req("POST", "/api/ui/rules", {"kind": "tool", "tool": "webrun", "action": "allow"})
        r = self._webrun("ws-1", {"search_query": [{"q": "site:a.com ok"}, {"q": "site.b.com x"},
                                                   {"q": "site:a.com site:b.com y"}]})
        self.assertEqual(r["status"], "denied")
        reason = r["decision"]["reason"]
        self.assertTrue(reason.startswith(WEBRUN_SEARCH_REASON), reason)
        self.assertIn('"site.b.com x"', reason)
        self.assertIn('"site:a.com site:b.com y"', reason)
        self.assertNotIn('"site:a.com ok"', reason)
        ok = self._webrun("ws-2", {"search_query": [{"q": "site:a.com ok"}], "image_query": [{"q": "site:b.com x"}]})
        self.assertEqual(ok["status"], "approved")
        self.assertEqual(ok["domains"], ["a.com", "b.com"])

    def test_webrun_allow_domain_button(self) -> None:
        r = self._webrun("wrb-1", {"open": [{"ref_id": "https://developers.cloudflare.com/x"}]})
        self.assertEqual(r["status"], "pending")
        self._req("POST", f"/api/ui/requests/{r['id']}/decision",
                  {"decision": "approved", "allow_always": "domain"})
        self.assertEqual(self._webrun("wrb-2", {"find": [{"ref_id": "https://developers.cloudflare.com/y",
                                                           "pattern": "z"}]})["status"], "approved")

    def test_rule_hit_counter(self) -> None:
        _, rule = self._req(
            "POST",
            "/api/ui/rules",
            {"kind": "command_prefix", "tool": "Bash", "action": "allow", "prefix": "git status"},
        )
        self.assertEqual(rule["hits"], 0)

        for idx in range(2):
            _, req = self._req(
                "POST",
                "/api/aap/v1/requests",
                {"tool": "Bash", "arguments": {"command": "git status"}},
                {"Idempotency-Key": f"hits-{idx}"},
            )
            self.assertEqual(req["status"], "approved")

        _, ui_state = self._req("GET", "/api/ui/state")
        matched_rule = next(r for r in ui_state["rules"] if r["id"] == rule["id"])
        self.assertEqual(matched_rule["hits"], 2)

        # Rule created from a user click starts with hits == 1
        _, pending_req = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "ls -la"}},
            {"Idempotency-Key": "hits-click-1"},
        )
        _, decided = self._req(
            "POST",
            f"/api/ui/requests/{pending_req['id']}/decision",
            {"decision": "approved", "allow_always": "prefix", "prefix": "ls *"},
        )
        _, ui_state2 = self._req("GET", "/api/ui/state")
        clicked_rule = next(r for r in ui_state2["rules"] if r["id"] == decided["decision"]["rule_id"])
        self.assertEqual(clicked_rule["hits"], 1)

    def test_python_c_review_flow(self) -> None:
        self.hub.review_cmd = [
            sys.executable,
            "-c",
            "import json, sys; s = sys.stdin.read(); print(json.dumps({'decision': 'accept', 'explanation': 'Prints a value.', 'deny_reason': ''} if 'LGTM' in s else {'decision': 'reject', 'explanation': 'Assigns a password.', 'deny_reason': \"Remove the password; read it from the environment instead.\"}))",
        ]
        _, py_req = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "python3 -c 'print(1 + 1) # LGTM\n# line 2\n# line 3\n# line 4'"}},
            {"Idempotency-Key": "py-rev-1"},
        )
        self.assertEqual(py_req["python_script"], "print(1 + 1) # LGTM\n# line 2\n# line 3\n# line 4")

        status, rev = self._req("POST", f"/api/ui/requests/{py_req['id']}/review", {})
        self.assertEqual(status, 200)
        self.assertEqual(rev["review"]["status"], "running")

        # Review only records the verdict; the request stays pending.
        done = self._wait_review_done(py_req["id"])
        self.assertEqual(done["status"], "pending")
        self.assertEqual(done["review"]["decision"], "approved")
        self.assertEqual(done["review"]["deny_reason"], "")
        self.assertTrue(done["review"]["explanation"])

        # The single Accept action approves once without creating a rule.
        _, accepted = self._req(
            "POST",
            f"/api/ui/requests/{py_req['id']}/decision",
            {"decision": "approved"},
        )
        self.assertEqual(accepted["status"], "approved")
        self.assertNotIn("rule_id", accepted["decision"])

        # Rejected verdict is shown, not applied.
        _, bad_py = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "python3 -c 'PASSWORD=123\n# line 2\n# line 3\n# line 4'"}},
            {"Idempotency-Key": "py-rev-bad"},
        )
        self._req("POST", f"/api/ui/requests/{bad_py['id']}/review", {})
        done_bad = self._wait_review_done(bad_py["id"])
        self.assertEqual(done_bad["status"], "pending")
        self.assertEqual(done_bad["review"]["decision"], "denied")
        self.assertEqual(done_bad["review"]["explanation"], "Assigns a password.")
        self.assertEqual(done_bad["review"]["deny_reason"], "Remove the password; read it from the environment instead. " + SIMPLE_SCRIPT_HINT)

        # Plain Approve on a python script creates no rule.
        _, once = self._req(
            "POST", f"/api/ui/requests/{bad_py['id']}/decision", {"decision": "approved"}
        )
        self.assertEqual(once["status"], "approved")
        self.assertNotIn("rule_id", once["decision"])

        _, non_py = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "ls -la"}},
            {"Idempotency-Key": "py-rev-2"},
        )
        self.assertIsNone(non_py["python_script"])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("POST", f"/api/ui/requests/{non_py['id']}/review", {})
        self.assertEqual(ctx.exception.code, 400)

    def test_decision_labels(self) -> None:
        def create(cmd: str, key: str) -> dict:
            return self._req("POST", "/api/aap/v1/requests",
                             {"tool": "Bash", "arguments": {"command": cmd}}, {"Idempotency-Key": key})[1]

        def decide(req: dict, **body) -> dict:
            return self._req("POST", f"/api/ui/requests/{req['id']}/decision", body)[1]

        # Click Accept creates a 12h exact rule; the same call later is a prior accept.
        first = decide(create("uname -a", "l1"), decision="approved", allow_always="exact")
        self.assertEqual(first["decision"]["labels"], ["click", "new-12h"])
        self.assertEqual(create("uname -a", "l2")["decision"]["labels"], ["prior"])
        # Prefix token creates a permanent rule; matches later are labelled "rule".
        perm = decide(create("git status -s", "l3"), decision="approved", allow_always="prefix", prefix="git status *")
        self.assertEqual(perm["decision"]["labels"], ["click", "new-rule"])
        self.assertEqual(create("git status", "l4")["decision"]["labels"], ["rule"])
        # Automatic decision without operator reaction.
        lazy = decide(create("uptime", "l5"), decision="approved", allow_always="exact", lazy=True)
        self.assertEqual(lazy["decision"]["labels"], ["lazy", "new-12h"])
        # Manual deny creates no rule.
        denied = decide(create("whoami", "l6"), decision="denied", reason="no")
        self.assertEqual(denied["decision"]["labels"], ["click"])

    def test_history_is_logged_to_jsonl_and_reloaded(self) -> None:
        _, a = self._req("POST", "/api/aap/v1/requests",
                         {"tool": "Bash", "arguments": {"command": "echo one"}}, {"Idempotency-Key": "h-1"})
        _, b = self._req("POST", "/api/aap/v1/requests",
                         {"tool": "Bash", "arguments": {"command": "echo two"}}, {"Idempotency-Key": "h-2"})
        self._req("POST", f"/api/ui/requests/{a['id']}/decision", {"decision": "approved"})
        self._req("POST", f"/api/ui/requests/{b['id']}/decision", {"decision": "denied", "reason": "nope"})

        log = self.rules_path.with_name("history.jsonl")
        lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(r["id"], r["status"]) for r in lines], [(a["id"], "approved"), (b["id"], "denied")])
        self.assertTrue(all(r["logged_at"] and r["decision"]["decided_at"] for r in lines))

        reloaded = ApprovalHub(RuleStore(self.rules_path))
        history = reloaded.ui_state()["history"]
        self.assertEqual([r["id"] for r in history], [b["id"], a["id"]])
        self.assertEqual(history[0]["decision"]["reason"], "nope")
        self.assertEqual(reloaded.ui_state()["pending"], [])

        # History retains and exposes more than 50/100 entries (up to 500)
        for i in range(118):
            rec, _ = reloaded.create_request({"tool": "read", "arguments": {"path": f"/tmp/f{i}"}}, f"bulk-{i}")
            reloaded.decide_request(rec["id"], "denied", reason="bulk")
        self.assertEqual(len(reloaded.ui_state()["history"]), 120)

    def test_expired_and_cancelled_stay_in_queue_until_decided_and_persist(self) -> None:
        _, exp_req = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "echo old"}, "timeout": 0.05},
            {"Idempotency-Key": "stay-exp"},
        )
        _, can_req = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Bash", "arguments": {"command": "echo cancelled"}},
            {"Idempotency-Key": "stay-can"},
        )
        time.sleep(0.08)
        self._req("DELETE", f"/api/aap/v1/requests/{can_req['id']}")

        _, ui_state = self._req("GET", "/api/ui/state")
        ids_in_queue = {r["id"]: r["status"] for r in ui_state["pending"]}
        self.assertEqual(ids_in_queue.get(exp_req["id"]), "expired")
        self.assertEqual(ids_in_queue.get(can_req["id"]), "cancelled")

        # Persisted in queue.json across ApprovalHub reload
        reloaded = ApprovalHub(RuleStore(self.rules_path))
        reloaded_ids = {r["id"] for r in reloaded.ui_state()["pending"]}
        self.assertIn(exp_req["id"], reloaded_ids)
        self.assertIn(can_req["id"], reloaded_ids)

        # Deciding removes from Queue
        self._req("POST", f"/api/ui/requests/{exp_req['id']}/decision", {"decision": "denied"})
        self._req("POST", f"/api/ui/requests/{can_req['id']}/decision", {"decision": "denied"})
        _, ui_after = self._req("GET", "/api/ui/state")
        self.assertEqual(ui_after["pending"], [])

    def test_path_ro_and_rw_levels(self) -> None:
        _, req_r = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "read_file", "arguments": {"Path": "/tmp/proj/a.py"}},
            {"Idempotency-Key": "ro-1"},
        )
        self.assertEqual(req_r["path_mode"], "ro")

        _, dec = self._req(
            "POST",
            f"/api/ui/requests/{req_r['id']}/decision",
            {"decision": "approved", "allow_always": "prefix", "prefix": "/tmp/proj/*"},
        )
        rule_id = dec["decision"]["rule_id"]

        # Read across runtimes auto-approves under ro
        _, req_r2 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Read", "arguments": {"file_path": "/tmp/proj/b.py"}},
            {"Idempotency-Key": "ro-2"},
        )
        self.assertEqual(req_r2["status"], "approved")

        # Write stays pending under ro
        _, req_w = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "Edit", "arguments": {"file_path": "/tmp/proj/b.py"}},
            {"Idempotency-Key": "rw-1"},
        )
        self.assertEqual(req_w["status"], "pending")
        self.assertEqual(req_w["path_mode"], "rw")

        # Upgrading rule to rw allows both write and read
        status, updated = self._req("PUT", f"/api/ui/rules/{rule_id}", {"mode": "rw"})
        self.assertEqual(status, 200)
        self.assertEqual(updated["mode"], "rw")

        _, req_w2 = self._req(
            "POST",
            "/api/aap/v1/requests",
            {"tool": "edit_file", "arguments": {"Path": "/tmp/proj/c.py"}},
            {"Idempotency-Key": "rw-2"},
        )
        self.assertEqual(req_w2["status"], "approved")

    def test_deny_rule_from_token_carries_reason(self) -> None:
        def create(cmd: str, key: str) -> dict:
            _, rec = self._req("POST", "/api/aap/v1/requests",
                               {"tool": "Bash", "arguments": {"command": cmd}}, {"Idempotency-Key": key})
            return rec

        first = create("git push --force origin main", "d1")
        other = create("git push --force origin dev", "d2")
        compound = create("ls && git push --force", "d3")
        unrelated = create("git push origin main", "d4")
        reason = "Use --force-with-lease instead."

        _, dec = self._req("POST", f"/api/ui/requests/{first['id']}/decision", {
            "decision": "denied", "reason": reason, "allow_always": "prefix", "prefix": "git push --force *",
        })
        self.assertEqual(dec["status"], "denied")
        self.assertEqual(dec["decision"]["reason"], reason)
        self.assertEqual(dec["decision"]["labels"], ["click", "new-rule"])
        rules = self.hub.rules.list_rules()
        self.assertEqual([(r["kind"], r["action"], r["prefix"], r["reason"]) for r in rules],
                         [("command_prefix", "deny", "git push --force *", reason)])
        self.assertEqual(dec["decision"]["rule_id"], rules[0]["id"])

        # Pending requests the new rule governs are denied with its reason.
        for rec in (other, compound):
            _, now = self._req("GET", f"/api/aap/v1/requests/{rec['id']}")
            self.assertEqual(now["status"], "denied")
            self.assertEqual(now["decision"]["reason"], reason)
        _, still = self._req("GET", f"/api/aap/v1/requests/{unrelated['id']}")
        self.assertEqual(still["status"], "pending")

        # New matching requests are denied with the reason too.
        later = create("git push --force", "d5")
        self.assertEqual(later["status"], "denied")
        self.assertEqual(later["decision"]["reason"], reason)

        # Editing the rule's reason changes what later matches report.
        status, updated = self._req("PUT", f"/api/ui/rules/{rules[0]['id']}", {"reason": " Never force push. "})
        self.assertEqual(status, 200)
        self.assertEqual(updated["reason"], "Never force push.")
        self.assertEqual(create("git push --force x", "d6")["decision"]["reason"], "Never force push.")

    def test_plain_deny_creates_no_rule_and_allow_rules_keep_generic_reason(self) -> None:
        _, rec = self._req("POST", "/api/aap/v1/requests",
                           {"tool": "Bash", "arguments": {"command": "rm -rf x"}}, {"Idempotency-Key": "p1"})
        self._req("POST", f"/api/ui/requests/{rec['id']}/decision", {"decision": "denied", "reason": "no"})
        self.assertEqual(self.hub.rules.list_rules(), [])
        rule = Rule(id="a", kind="command_prefix", tool="Bash", action="allow", prefix="ls *", reason="x")
        self.assertEqual(rule_decision_reason(rule), "Matched rule (command_prefix)")

    def test_more_specific_rule_wins_and_deny_wins_ties(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RuleStore(Path(tmp.name) / "rules.json")
        store.add_rule(Rule(id="deny-git", kind="command_prefix", tool="Bash", action="deny",
                                   prefix="git *", reason="Ask first."))
        store.add_rule(Rule(id="allow-status", kind="command_prefix", tool="Bash", action="allow",
                                   prefix="git status *"))
        store.add_rule(Rule(id="allow-bash", kind="tool", tool="Bash", action="allow"))

        def winner(cmd: str) -> str | None:
            rule = store.match("Bash", {"command": cmd}, record_hit=False)
            return rule.id if rule else None

        self.assertEqual(winner("git status --short"), "allow-status")
        self.assertEqual(winner("git log"), "deny-git")
        self.assertEqual(winner("ls"), "allow-bash")
        # A later allow that is no more specific still loses.
        store.add_rule(Rule(id="allow-git-any", kind="command_prefix", tool="Bash", action="allow",
                                   prefix="git * *"))
        self.assertEqual(winner("git log -1"), "deny-git")
        # Equal specificity: deny wins.
        store.add_rule(Rule(id="allow-a", kind="path_prefix", tool="*", action="allow", prefix="/a/*", mode="ro"))
        store.add_rule(Rule(id="deny-a", kind="path_prefix", tool="*", action="deny", prefix="/a/*", mode="rw"))
        store.add_rule(Rule(id="allow-a2", kind="path_prefix", tool="*", action="allow", prefix="/a/*", mode="ro"))
        self.assertEqual(store.match("Read", {"file_path": "/a/x"}, record_hit=False).id, "deny-a")

    def test_builtin_curl_and_wget_rules_require_url_before_options(self) -> None:
        store = RuleStore(Path(self.tmp.name) / "rules.json")
        for command, rule_id in (
            ("curl -fsSL https://example.com/file", "builtin-curl-url-first"),
            ("wget --quiet https://example.com/file", "builtin-wget-url-first"),
            ("/usr/bin/curl -s https://example.com/file", "builtin-curl-url-first"),
            ("/usr/bin/wget -q https://example.com/file", "builtin-wget-url-first"),
            ("-- curl -s https://example.com/file", "builtin-curl-url-first"),
        ):
            with self.subTest(command=command):
                rule = store.match("Bash", {"command": command}, record_hit=False)
                self.assertIsNotNone(rule)
                self.assertEqual(rule.id, rule_id)
                self.assertEqual(rule.action, "deny")
                self.assertIn("URL first", rule.reason)

        for command in (
            "curl https://example.com/file --silent",
            "wget https://example.com/file --quiet",
            "/usr/bin/curl https://example.com/file --silent",
            "echo curl -s https://example.com/file",
        ):
            with self.subTest(command=command):
                self.assertIsNone(store.match("Bash", {"command": command}, record_hit=False))

        # A saved allow cannot override these hard-coded denials.
        store.add_rule(Rule(
            id="allow-curl", kind="command_prefix", tool="Bash",
            action="allow", prefix="curl *",
        ))
        self.assertEqual(
            store.match("Bash", {"command": "curl -s https://example.com"}, record_hit=False).action,
            "deny",
        )

    def test_rule_with_opposite_action_is_replaced(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RuleStore(Path(tmp.name) / "rules.json")
        store.add_rule(Rule(id="a", kind="command_prefix", tool="Bash", action="allow", prefix="git push *"))
        store.add_rule(Rule(id="d", kind="command_prefix", tool="Bash", action="deny", prefix="git push *",
                                   reason="No pushing."))
        self.assertEqual([(r["id"], r["action"], r["reason"]) for r in store.list_rules()],
                         [("d", "deny", "No pushing.")])
        # Re-adding the same deny rule updates its reason.
        store.add_rule(Rule(id="d2", kind="command_prefix", tool="Bash", action="deny", prefix="git push *",
                                   reason="Ask first."))
        self.assertEqual([(r["id"], r["reason"]) for r in store.list_rules()], [("d", "Ask first.")])

    def test_canonical_tool_unification_and_cross_agent_rules(self) -> None:
        # User-question tools unify to "ask"
        _, ask_req = self._req("POST", "/api/aap/v1/requests",
                               {"tool": "AskUserQuestion", "arguments": {"question": "Proceed?"}},
                               {"Idempotency-Key": "u-ask-1"})
        self.assertEqual(ask_req["tool"], "ask")
        self.assertEqual(ask_req["raw_tool"], "AskUserQuestion")
        self._req("POST", f"/api/ui/requests/{ask_req['id']}/decision",
                  {"decision": "approved", "allow_always": "tool"})
        for alias in ("ask_question", "request_user_input_async", "request_user_input"):
            _, r = self._req("POST", "/api/aap/v1/requests",
                             {"tool": alias, "arguments": {"q": "ok?"}},
                             {"Idempotency-Key": f"u-ask-{alias}"})
            self.assertEqual(r["status"], "approved", alias)
            self.assertEqual(r["tool"], "ask")

        # Domain rules apply across WebFetch / read_url_content / webrun / search_web / WebSearch
        _, wf = self._req("POST", "/api/aap/v1/requests",
                          {"tool": "WebFetch", "arguments": {"url": "https://docs.python.org/3/"}},
                          {"Idempotency-Key": "u-web-1"})
        self.assertEqual(wf["tool"], "web_fetch")
        self._req("POST", f"/api/ui/requests/{wf['id']}/decision",
                  {"decision": "approved", "allow_always": "domain", "prefix": "docs.python.org"})
        for tool_name, args in (
            ("read_url_content", {"Url": "https://docs.python.org/3/library/"}),
            ("webrun", {"open": [{"ref_id": "https://docs.python.org/3/howto/"}]}),
            ("WebSearch", {"query": "site:docs.python.org asyncio"}),
            ("search_web", {"domain": "docs.python.org", "query": "asyncio"}),
        ):
            _, r = self._req("POST", "/api/aap/v1/requests",
                             {"tool": tool_name, "arguments": args},
                             {"Idempotency-Key": f"u-web-{tool_name}"})
            self.assertEqual(r["status"], "approved", tool_name)

        # 12h exact shell approval matches across Bash (command) and run_command (CommandLine)
        _, b = self._req("POST", "/api/aap/v1/requests",
                         {"tool": "Bash", "arguments": {"command": "echo cross-shell"}},
                         {"Idempotency-Key": "u-run-1"})
        self._req("POST", f"/api/ui/requests/{b['id']}/decision", {"decision": "approved"})
        _, rc = self._req("POST", "/api/aap/v1/requests",
                          {"tool": "run_command", "arguments": {"CommandLine": "echo cross-shell"}},
                          {"Idempotency-Key": "u-run-2"})
        self.assertEqual(rc["status"], "approved")

        # view_image has canonical tool "read" and ro path rules
        _, vi = self._req("POST", "/api/aap/v1/requests",
                          {"tool": "view_image", "arguments": {"path": "/tmp/shots/a.png"}},
                          {"Idempotency-Key": "u-vi-1"})
        self.assertEqual(vi["tool"], "read")
        self.assertEqual(vi["path_mode"], "ro")

    def _monitor(self, key: str, arguments: dict) -> dict:
        _, r = self._req("POST", "/api/aap/v1/requests",
                         {"tool": "Monitor", "arguments": {"description": "logs", "timeout_ms": 300000, **arguments}},
                         {"Idempotency-Key": f"u-mon-{key}"})
        return r

    def _allow_bash(self, key: str, command: str, **decision: str) -> None:
        _, r = self._req("POST", "/api/aap/v1/requests",
                         {"tool": "Bash", "arguments": {"command": command}},
                         {"Idempotency-Key": f"u-mon-bash-{key}"})
        self._req("POST", f"/api/ui/requests/{r['id']}/decision", {"decision": "approved", **decision})

    def test_monitor_command_uses_run_rules(self) -> None:
        r = self._monitor("ask", {"command": "tail -f /tmp/mon/a.log"})
        self.assertEqual((r["status"], r["tool"], r["raw_tool"]), ("pending", "run", "Monitor"))

        self._allow_bash("tail", "tail -f /tmp/mon/a.log", allow_always="prefix", prefix="tail *")
        self.assertEqual(self._monitor("tail", {"command": "tail -f /tmp/mon/b.log"})["status"], "approved")

        # Every part of a pipeline needs its own rule.
        piped = self._monitor("pipe", {"command": "tail -f /tmp/mon/b.log | grep --line-buffered ERROR"})
        self.assertEqual(piped["status"], "pending")
        self.assertEqual([s["status"] for s in piped["subcommands"]], ["approved", "pending"])

        # Exact 12h approvals are shared with Bash.
        self._allow_bash("exact", "journalctl -f")
        self.assertEqual(self._monitor("exact", {"command": "journalctl -f"})["status"], "approved")

    def test_monitor_command_gets_run_denials(self) -> None:
        curl = self._monitor("curl", {"command": "curl -s https://example.com/"})
        self.assertEqual(curl["status"], "denied")
        self.assertIn("URL first", curl["decision"]["reason"])
        loop = self._monitor("loop", {"command": "while true; do date; sleep 30; done"})
        self.assertEqual(loop["status"], "denied")
        self.assertIn("unsupported shell constructs", loop["decision"]["reason"])

    def test_assignments_are_separate_parts(self) -> None:
        for command, expected in (
            ("FOO=bar python3 x.py", ["FOO=bar", "python3 x.py"]),
            ("A=1 B=\"x y\" make | cat", ["A=1", "B=\"x y\"", "make", "cat"]),
            ("env -i FOO=bar cmd", ["env -i", "FOO=bar", "cmd"]),
            ("A=1 timeout 5 env B=2 cmd z", ["A=1", "timeout 5", "env", "B=2", "cmd z"]),
            ("FOO=bar bash -c \"X=1 a && b\"", ["FOO=bar", "bash -c", "X=1", "a", "b"]),
        ):
            with self.subTest(command=command):
                self.assertEqual([p.text for p in parse_shell_command(command)], expected)
        long_script = "print(1)\n" * 5
        for command in (
            "FOO=bar", "A=1 B=2", "FOO=bar; ls", "timeout 5 A=b", "\"A\"=b", "xargs A=b",
            f"FOO=1 python3 -c \"{long_script}\"",
            f"FOO=1 bash -c \"python3 -c \x27{long_script}\x27\"",
        ):
            with self.subTest(command=command), self.assertRaises(UnsupportedShell):
                parse_shell_command(command)
        self.assertEqual(command_tokens_and_prefixes("FOO=bar"), (["FOO=", "bar"], ["FOO=*", "FOO=bar"]))

    def test_assignment_rules(self) -> None:
        self._allow_bash("envcmd", "zed run", allow_always="prefix", prefix="zed *")
        r = self._monitor("env1", {"command": "ZVAR=one zed run"})
        self.assertEqual([(s["command"], s["status"]) for s in r["subcommands"]],
                         [("ZVAR=one", "pending"), ("zed run", "approved")])
        _, done = self._req("POST", f"/api/ui/requests/{r['id']}/decision",
                            {"decision": "approved", "sub_index": 0})
        self.assertEqual(done["status"], "approved")
        # Accepted for 12h before any command, but only with this value.
        self.assertEqual(self._monitor("env2", {"command": "ZVAR=one zed other"})["status"], "approved")
        self.assertEqual(self._monitor("env3", {"command": "ZVAR=two zed run"})["status"], "pending")
        r = self._monitor("env4", {"command": "ZVAR=three zed run"})
        self._req("POST", f"/api/ui/requests/{r['id']}/decision",
                  {"decision": "approved", "sub_index": 0, "allow_always": "prefix", "prefix": "ZVAR=*"})
        self.assertEqual(self._monitor("env5", {"command": "env ZVAR=four zed run"})["subcommands"][1]["status"], "approved")
        curl = self._monitor("env6", {"command": "ZVAR=one curl -s https://example.com/"})
        self.assertEqual(curl["status"], "denied")
        self.assertIn("URL first", curl["decision"]["reason"])

    def test_ask_rules_queue_calls(self) -> None:
        def add(prefix: str, action: str, **extra: str) -> str:
            _, rule = self._req("POST", "/api/ui/rules", {
                "kind": "command_prefix", "tool": "Bash", "prefix": prefix, "action": action, **extra})
            return rule["id"]

        add("qfind *", "allow")
        ask_id = add("qfind * -delete *", "allow")
        _, updated = self._req("PUT", f"/api/ui/rules/{ask_id}", {"action": "ask-deny"})
        self.assertEqual(updated["action"], "ask-deny")

        self.assertEqual(self._monitor("ask1", {"command": "qfind . -name x"})["status"], "approved")
        r = self._monitor("ask2", {"command": "qfind . -delete"})
        self.assertEqual((r["status"], r["ask_rule_id"], r["decision"]), ("pending", ask_id, None))
        piped = self._monitor("ask3", {"command": "qfind . -name x | qfind /tmp -delete"})
        self.assertEqual(piped["status"], "pending")
        self.assertEqual([(s["status"], s["ask_rule_id"]) for s in piped["subcommands"]],
                         [("approved", None), ("pending", ask_id)])

        # Allowing the broad prefix again does not release other queued calls.
        self._allow_bash("ask-broad", "qfind /srv -delete", allow_always="prefix", prefix="qfind *")
        _, still = self._req("GET", f"/api/aap/v1/requests/{r['id']}?wait=0s")
        self.assertEqual(still["status"], "pending")

        # Accepting the exact call for 12h beats the ask rule.
        self._req("POST", f"/api/ui/requests/{r['id']}/decision", {"decision": "approved"})
        self.assertEqual(self._monitor("ask4", {"command": "qfind . -delete"})["status"], "approved")
        self.assertEqual(self._monitor("ask5", {"command": "qfind /etc -delete"})["status"], "pending")

        # An ask-allow rule queues calls too; at equal specificity, ask wins over it.
        _, updated = self._req("PUT", f"/api/ui/rules/{ask_id}", {"action": "ask-allow"})
        self.assertEqual(updated["action"], "ask-allow")
        r = self._monitor("ask6", {"command": "qfind /usr -delete"})
        self.assertEqual((r["status"], r["ask_rule_id"]), ("pending", ask_id))
        strict_id = add("qfind * -delete", "ask-deny")
        r = self._monitor("ask7", {"command": "qfind /opt -delete"})
        self.assertEqual((r["status"], r["ask_rule_id"]), ("pending", strict_id))

    def test_bundled_rules(self) -> None:
        path = Path(self.tmp.name) / "with-bundled.json"
        before = BUNDLED_RULES_PATH.read_bytes()
        store = RuleStore(path, BUNDLED_RULES_PATH)

        def action(command: str) -> str | None:
            rule = store.match("Bash", {"command": command}, cwds=["/tmp"])
            return rule and rule.action

        for command, expected in (
            ("ls", "allow"), ("pwd", "allow"), ("CI=1", "allow"), ("grep -rn x /tmp", "allow"),
            ("find . -name x", "allow"), ("find . -delete", "ask-deny"), ("find . -name x -execdir rm x", "ask-deny"),
            ("find . -okdir rm x", "ask-deny"), ("find . -fprintf out x", "ask-deny"), ("find . -fls out", "ask-deny"),
            ("rg x", "allow"), ("rg --pre=./x y", "ask-deny"), ("rg --pre ./x y", "ask-deny"), ("rg --hostname-bin ./x y", "ask-deny"),
            ("git status", "deny"), ("git log -1", "deny"), ("git push", "deny"), ("git commit -C HEAD", "deny"),
            ("git --no-pager -C /r log", "deny"), ("git -c a=b -C /r log", "deny"), ("git -C/r log", "deny"),
            ("git -C /r status", "allow"), ("git -C /r log -1", "allow"), ("git -C r status", "deny"),
            ("git -C /r commit -m x", "ask-deny"), ("git -C /r push origin status", "ask-deny"),
            ("git -C /r -c core.fsmonitor=x status", "ask-deny"), ("git", "deny"),
            ("/usr/bin/git status", "deny"), ("/usr/bin/git -C /r status", "deny"),
            ("git --version", "allow"), ("git version", "allow"), ("git help log", "allow"), ("git --help", "allow"),
            ("git clone https://example.com/r /r", "ask-allow"), ("git init /r", "ask-allow"), ("git ls-remote origin", "ask-allow"),
            ("git config --global user.name x", "ask-deny"), ("git config --system -l", "ask-deny"),
            ("git config user.name x", "deny"),
            ("git -C /r diff HEAD", "allow"), ("git -C /r diff --output=x", "ask-deny"),
            ("git -C /r log -p --output x", "ask-deny"), ("git -C /r show --output=x HEAD", "ask-deny"),
            ("git -C /r push", "ask-deny"), ("python3 x.py", None),
            ("cat x", "allow"), ("head -5 x", "allow"), ("tail -n 5 x", "allow"), ("sleep 5", "allow"),
            ("sed -n 1,5p x", "allow"), ("sed -i s/a/b/ x", "allow"), ("awk '{print $1}' x", "allow"),
            *((c, "allow") for c in (
                "cat", "cat -n /home/flynn/git/r/x", "cat x /tmp/y z", "head", "head -20", "head -n 20", "head -n 20 x", "tail -n +5 x y",
                "cut -d , -f 1", "cut -d , -f 1 x", "nl", "mkdir x", "mkdir -p /tmp/a /tmp/b", "rm x", "rm -f /tmp/x", "rmdir x",
                "env -C /home/flynn/git/r",
                "cat a b c d", "head -c 100 x", "head -q -n5 x", "tail -n 5 a b c", "cut -d: -f 1 x", "cut -d , -f1", "nl -b a x",
                "tac x", "sort", "sort -rn x", "uniq -c", "uniq -c x", "diff -u x /home/flynn/git/r/x", "cmp x y", "comm -12 x y",
                "file x", "od -c x", "zcat x.gz", "jq .", "jq . x", "touch x", "cp /home/flynn/git/r/x y", "rm x y",
                "mkdir -p a b c")),
            *((c, None) for c in (
                "cat /etc/shadow", "cat x /etc/shadow", "cat ../etc/shadow", "cat /home/flynn/.ssh/id_rsa", "head -n 5 /etc/shadow",
                "head -n 5 /etc/shadow x", "tail -5 /etc/shadow", "cut -c1- /etc/shadow", "nl /etc/shadow",
                "mkdir /home/flynn/git/r/x", "rm /home/flynn/git/r/x", "rm -rf x", "rm -rf /tmp", "rmdir /home/flynn/git/r",
                "env -C /etc", "env -C /tmp -C /etc",
                "head -c 9 /etc/shadow", "cut -d: -f 1 /etc/shadow", "nl -b a /etc/shadow", "tac /etc/shadow",
                "sort /etc/shadow", "sort -o/etc/x x", "sort -o /etc/x x", "sort --compress-program=./x x",
                "uniq x /etc/x", "uniq x y", "diff x /etc/shadow", "diff --to-file=/etc/shadow x y", "cmp x /etc/shadow",
                "file -f/etc/shadow x", "od -c /etc/shadow", "jq . /etc/shadow", "jq .a x", "jq -f x y",
                "touch /home/flynn/git/r/x", "cp /etc/shadow x", "cp x /home/flynn/git/r/x", "cp -t/etc x y", "cp -r x y",
                "mv x y", "rm x /etc/x")),
            ("cut -d: -f1 x", "allow"), ("nl -ba x", "allow"), ("date", "allow"), ("date -u +%F", "allow"),
            ("mkdir -p x/y", "allow"), ("git -C /r ls-tree -r HEAD", "allow"),
            ("python3 -m unittest discover -s tests", "allow"), ("python3 -m http.server", None),
            ("python3 -W ignore -m unittest tests.test_x", "allow"), ("python3 -W ignore x.py", None),
            ("git -C /r merge-base main HEAD", "allow"), ("git -C /r describe --tags", "allow"),
            ("git -C /r branch --show-current", "allow"), ("git -C /r branch -D x", "ask-deny"),
            ("git -C /r remote -v", "allow"), ("git -C /r remote add x y", "ask-deny"),
            ("git -C /r stash list", "allow"), ("git -C /r stash drop", "ask-deny"),
            ("git -C /r worktree list", "allow"),
            ("git -C /r worktree add -b x /home/flynn/yolo/p/id/git/r main", "allow"),
            ("git -C /r worktree add -B x /y main", "ask-deny"), ("git -C /r worktree add -f /y x", "ask-deny"),
            ("git -C /r worktree add --force /y x", "ask-deny"), ("git -C /r worktree remove /y", "ask-deny"),
            ("gh pr view 1", "allow"), ("gh pr list", "allow"), ("gh pr diff 1", "allow"), ("gh pr checks 1", "allow"),
            ("gh pr merge 1", None), ("gh run view 1 --log", "allow"), ("gh run list", "allow"), ("gh run rerun 1", None),
            ("gh issue view 1", "allow"), ("gh issue list", "allow"), ("gh api -X DELETE x", None),
            ("docker ps -a", "allow"), ("docker images", "allow"), ("docker logs x", "allow"),
            ("docker compose up -d", "allow"),
            ("cd /x", "allow"), ("ps aux", "allow"), ("pgrep -fa x", "allow"), ("pkill -f x", "allow"), ("kill 123", "allow"), ("free -h", "allow"), ("nproc", "allow"), ("lspci", None),
            ("sha256sum x", "allow"),
            # The wrapped command is a separate part, so `timeout *` does not approve it.
            ("timeout 5", "allow"), ("timeout 5 rm x", None),
            ("env", "allow"), ("env rm x", None), ("env -i", None), ("env FOO=1", None),
            ("node --version", "allow"), ("gh pr --help", "allow"), ("node --version x", None),
        ):
            with self.subTest(command=command):
                self.assertEqual(action(command), expected)

        for tool, arguments, expected in (
            ("rg", {"pattern": "x", "path": "/etc"}, "bundled-tool-grep"),
            ("Read", {"file_path": "/home/flynn/git/repo/x"}, "bundled-path-git"),
            ("Edit", {"file_path": "/home/flynn/git/repo/x"}, None),
            ("Write", {"file_path": "/home/flynn/git/repo/x"}, None),
            ("Read", {"file_path": "/home/flynn/yolo/AGENTS.md"}, "bundled-path-yolo-agents"),
            ("Edit", {"file_path": "/home/flynn/yolo/AGENTS.md"}, None),
            ("Read", {"file_path": "/home/flynn/yolo/files/2026-01-01/x.png"}, "bundled-path-yolo-files"),
            ("Write", {"file_path": "/home/flynn/yolo/files/x"}, None),
            ("Read", {"file_path": "/home/flynn/yolo/other-session/x"}, None),
            ("Write", {"file_path": "/home/flynn/github/x"}, None),
            ("Read", {"file_path": "/home/flynn/.ssh/id_rsa"}, None),
            ("Write", {"file_path": "/tmp/x"}, "bundled-path-tmp"),
            ("TaskOutput", {"task_id": "x"}, "bundled-tool-manage-task"),
            ("ToolSearch", {"query": "x"}, "bundled-tool-toolsearch"),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                rule = store.match(tool, arguments)
                self.assertEqual(rule and rule.id, expected)

        directories = {"<workdir>": ["/w"], "<gitdir>": ["/g"]}
        for tool in ("Read", "Edit", "Write"):
            for file_path, expected in (("/w/repo/x", "bundled-path-workdir"), ("/w2/x", None), ("/w/../x", None)):
                with self.subTest(tool=tool, file_path=file_path):
                    rule = store.match(tool, {"file_path": file_path}, directories=directories)
                    self.assertEqual(rule and rule.id, expected)
        for command, expected in (
            ("git -C /w/r grep x", "allow"), ("git -C /g grep x", "allow"), ("git -C /other grep x", "allow"),
            ("git -C /g merge --ff-only x", "allow"), ("git -C /g merge x", "ask-deny"),
            ("git -C /other merge --ff-only x", "ask-deny"),
            ("git -C /w/r commit -m x", "allow"), ("git -C /g commit -m x", "ask-deny"),
            ("git -C /w/r rebase main", "allow"), ("git -C /g rebase main", "ask-deny"),
            ("git -C /w/r rebase -x id main", "ask-deny"), ("git -C /w/r rebase --exec=id main", "ask-deny"),
            *((f"git -C /w/r {c} x", "allow") for c in (
                "add", "rm", "mv", "restore", "reset", "cherry-pick", "revert",
                "status", "log", "diff", "show", "blame", "grep", "ls-files", "describe")),
            ("git -C /g add x", "ask-deny"), ("git -C /w/r stash", "ask-allow"),
            ("git -C /w/r push", "ask-deny"), ("git -C /w/r branch -D x", "ask-deny"), ("git -C /w/r config a.b c", "ask-deny"),
            ("git -C /w/r stash drop", "ask-deny"), ("git -C /w/r stash clear", "ask-deny"),
            ("git -C /w/r -C /g reset --hard", "ask-deny"), ("git -C /w/r -c alias.x=!id x", "ask-deny"),
            ("git -C /w/r --git-dir=/g/.git log", "ask-deny"),
            ("git -C /w/r switch --force x", "ask-deny"), ("git -C /w/r checkout -f x", "ask-deny"), ("git -C /w/r clean -fd", "ask-deny"),
            ("git -C /w/r worktree remove /w/r", "allow"), ("git -C /w/r worktree remove /y", "ask-allow"),
            ("git -C /w/r worktree remove /w/../g", "ask-allow"), ("git -C /g worktree remove /w/r", "allow"),
            ("git -C /g worktree remove /y", "ask-deny"), ("git -C /g worktree remove --force /w/r", "ask-deny"),
            ("git -C /other worktree remove /w/r", "ask-deny"),
            ("git -C /w/r worktree remove --force /w/r", "ask-deny"), ("git -C /w/r worktree remove /w/r --force", "ask-deny"),
            # Changes to what all worktrees share.
            *((f"git -C /w/r {c}", "ask-deny") for c in (
                "tag v1", "tag -d v1", "remote add x y", "remote set-url origin x", "update-ref -d refs/heads/x",
                "switch -C main", "switch --force-create main", "checkout -B main", "worktree prune", "gc",
                "reflog expire --all", "reflog delete x", "branch -a -D x", "branch x", "config a.b c")),
            ("git -C /w/r ls-remote origin", "ask-allow"),
            ("cp /g/a /w/r/a", "allow"), ("cp -r /g/a /g/b /w/r", "allow"), ("cp /w/a /g/a", None),
            ("cp /g/a /w/../g/b", None), ("cp -t /g /w/a", "ask-deny"), ("cp -rt /g /w/a", "ask-deny"),
            ("cp -t/g /w/a", "ask-deny"), ("cp --target-directory=/g /w/a", "ask-deny"), ("cp /w/b -t /g /w/a", "ask-deny"),
            *((f"git -C /w/r {c}", "allow") for c in (
                "switch x", "switch -c x", "checkout x", "checkout -b x", "checkout HEAD -- a")),
            *((f"git -C /w/r {c} {f} x", "ask-deny") for c in ("switch", "checkout") for f in (
                "-f", "--force", "--ignore-other-worktrees")),
            ("git -C /w/r switch x --discard-changes", "ask-deny"),
            ("git -C /g switch x", "ask-deny"), ("git -C /g checkout x", "ask-deny"),
            # Reading is fine in every repository.
            *((f"git -C {d} {c}", "allow") for d in ("/w/r", "/g", "/other") for c in (
                "branch -a", "branch -r", "branch -v", "branch -vv", "branch --list x", "tag -l", "tag --list v1", "remote -v",
                "config --get a.b", "config --get-all a.b", "config --list", "cat-file -p HEAD", "show-ref",
                "rev-list HEAD", "reflog", "reflog show main", "stash show -p")),
            *((f"git -C {d} {c} --output=x", "ask-deny") for d in ("/w/r", "/g") for c in (
                "rev-list HEAD", "reflog show", "stash show")),
            *((f"git -C /w/r {c}", "allow") for c in ("branch", "tag", "remote")),
            ("git -C /g reflog expire --all", "ask-deny"), ("git -C /g tag -d v1", "ask-deny"),
            ("git -C /g ls-remote origin", "ask-allow"), ("git -C /other ls-remote origin", "ask-deny"),
            *((f"git -C /w/r {c} {f} x", "allow") for c in ("add", "rm", "mv") for f in ("-f", "--force")),
            ("git -C /g rm --force x", "ask-deny"),
            ("git -C /w/r merge --ff-only x", "allow"), ("git -C /w/r merge x", "ask-allow"),
            ("git -C /w/r -c core.editor=true rebase --continue", "allow"),
            ("git -C /w/r -c core.editor=id rebase --continue", "ask-deny"),
            ("git -C /w/r -c core.editor=true commit", "ask-deny"),
            ("git -C /g -c core.editor=true rebase --continue", "ask-deny"),
            ("git -C /w/r -c core.editor=true rebase -x id main", "ask-deny"),
            ("git -C /w/r -c core.editor=true rebase main --exec=id", "ask-deny"),
            ("git -C /w/r worktree remove --force /y", "ask-deny"), ("git -C /g fetch --force", "ask-deny"),
            ("git -C /w/r grep -f x", "allow"), ("git push --force", "deny"),
            ("git -C /w/r branch --show-current", "allow"), ("git -C /w/r stash list", "allow"),
            ("git -C /g fetch origin", "ask-allow"), ("git -C /other fetch", "ask-deny"),
            ("git -C /w/r log --output=x", "ask-deny"), ("git -C /w/r worktree add -B x /y", "ask-deny"),
            ("rm /w/r/x", "allow"), ("rm -rf /w/r", "allow"), ("rm -r -f /w/r", "allow"), ("rmdir /w/r", "allow"),
            ("rm -rf /w/a /w/b", "allow"), ("rm -rf /w/a /g", None), ("mv /w/a /w/b", "allow"), ("mv /g/a /w/b", None),
            ("rm -rf /w/../g", None), ("rm /w/a /g/b", None), ("rm -rf /g", None), ("rmdir /g", None),
            ("git -C /w/../g reset --hard", "ask-deny"), ("git -C /w/../g switch x", "ask-deny"),
            ("env -C /w/r", "allow"), ("env -C /w/r rm x", None), ("env -C /other", None),
            ("git -C /w/r grep -Oid x", "ask-deny"), ("git -C /g grep --open-files-in-pager=id x", "ask-deny"),
        ):
            with self.subTest(command=command):
                rule = store.match("Bash", {"command": command}, directories=directories)
                self.assertEqual(rule and rule.action, expected)

        # Numbers are not taken for paths, also where relative paths may not be read.
        for command, expected in (
            ("head -n 5 /tmp/x", "allow"), ("tail -n +5 /tmp/x", "allow"), ("tail -n +5", "allow"),
            ("head -n 5M /tmp/x", None), ("head -n 5 x", None),
        ):
            with self.subTest(command=command):
                rule = store.match("Bash", {"command": command}, cwds=["/home/flynn"])
                self.assertEqual(rule and rule.action, expected)

        rules = store.list_rules()
        self.assertTrue(rules and all(r["bundled"] for r in rules))
        self.assertEqual(len({r["id"] for r in rules}), len(rules))
        # Hits are kept in rule-hits.json and survive a restart.
        self.assertFalse(path.exists())
        store.match("Bash", {"command": "ls"}, record_hit=False)
        reloaded = RuleStore(path, BUNDLED_RULES_PATH)
        hits = {r["id"]: (r["hits"], r["hits_3d"]) for r in reloaded.list_rules()}
        self.assertEqual((hits["bundled-ls"], hits["bundled-rg-pre"], hits["bundled-df"]), ((1, 1), (2, 2), (0, 0)))

        # They cannot be changed or deleted, but an allow or deny copy beats an ask.
        self.assertFalse(store.delete_rule("bundled-find-delete"))
        self.assertIsNone(store.update_rule("bundled-find-delete", action="allow"))
        copy = store.add_rule(Rule(id="copy", kind="command_prefix", tool="Bash",
                                            action="allow", prefix="find * -delete *"))
        self.assertEqual(action("find . -delete"), "allow")
        store.update_rule(copy.id, action="deny")
        self.assertEqual(action("find . -delete"), "deny")
        self.assertEqual([r["id"] for r in json.loads(path.read_text())], ["copy"])
        store.delete_rule(copy.id)
        self.assertEqual(action("find . -delete"), "ask-deny")
        self.assertEqual(BUNDLED_RULES_PATH.read_bytes(), before)

    def test_action_priority_on_equal_specificity(self) -> None:
        store = RuleStore(Path(self.tmp.name) / "priority.json")
        store.add_rule(Rule(id="dom-allow", kind="domain", tool="*", action="allow", prefix="a.example"))
        store.add_rule(Rule(id="dom-ask", kind="domain", tool="*", action="ask-deny", prefix="b.example"))
        both = {"query": "q", "allowed_domains": ["a.example", "b.example"]}
        self.assertEqual(store.match("WebSearch", both, record_hit=False).id, "dom-ask")

        for action in ("deny", "ask-deny", "allow"):
            store.add_rule(Rule(id=f"path-{action}", kind="path_prefix", tool="*", action=action,
                                         prefix={"deny": "/t/a*", "ask-deny": "/t/*a", "allow": "/t*/a"}[action], mode="rw"))
        self.assertEqual(store.match("Read", {"file_path": "/t/a"}, record_hit=False).id, "path-deny")
        store.delete_rule("path-deny")
        self.assertEqual(store.match("Read", {"file_path": "/t/a"}, record_hit=False).id, "path-allow")

    def test_monitor_websocket_is_not_run(self) -> None:
        self._allow_bash("all", "echo any", allow_always="tool")
        self.assertEqual(self._monitor("cmd", {"command": "echo other"})["status"], "approved")
        ws = {"ws": {"url": "wss://events.example.com/stream"}}
        for key, args in (("ws", ws), ("both", {**ws, "command": "echo other"})):
            r = self._monitor(key, args)
            self.assertEqual((r["status"], r["tool"]), ("pending", "Monitor"), key)

    def test_hits_3d_tracks_recent_and_prunes_older_hits(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        now = int(time.time())
        old_ts = now - 4 * 86400
        recent_ts = now - 3600
        store = RuleStore(Path(tmp.name) / "rules.json")
        store.add_rule(Rule(
            id="r1",
            kind="tool",
            tool="ask",
            action="allow",
            hits=10,
            recent_hits=[old_ts, old_ts + 10, recent_ts],
        ))
        listed = store.list_rules()
        self.assertEqual(listed[0]["hits"], 10)
        self.assertEqual(listed[0]["hits_3d"], 1)
        self.assertIsNotNone(store.match("ask_question", {}))
        listed_after = store.list_rules()
        self.assertEqual(listed_after[0]["hits"], 11)
        self.assertEqual(listed_after[0]["hits_3d"], 2)
        # Counters live in their own file; matching does not touch rules.json.
        saved = json.loads(store.path.read_text())
        self.assertFalse({"hits", "hits_3d", "recent_hits"} & set(saved[0]))
        before = store.path.stat().st_mtime_ns
        store.match("ask_question", {})
        store.record_hit("r1")
        self.assertEqual(store.path.stat().st_mtime_ns, before)
        self.assertEqual(RuleStore(store.path).list_rules()[0]["hits"], 13)
        store.delete_rule("r1")
        self.assertEqual(json.loads(store.path.with_name("rule-hits.json").read_text()), {})

    def test_session_report_accepts_waiting_for_approval_activity(self) -> None:
        usage = UsageCache(None)
        usage.ingest_report({
            "measured_at": time.time(), "usage_measured_at": time.time(), **INSTALLED,
            "providers": {"antigravity": {"name": "Antigravity", "groups": [], "error": None, "agents": {}}},
            "sessions": [{
                "runtime": "antigravity",
                "cwd": "~/git/lastlook",
                "name": "Status Icons",
                "status": "Idle",
                "updated_at": time.time(),
                "tmux_pane": "1:%0",
                "session_id": "00000000-0000-0000-0000-000000000001",
                "activity": "waiting_for_approval",
            }],
        })
        self.assertEqual(usage.sessions_snapshot()["sessions"][0]["activity"], "waiting_for_approval")

    def test_review_picker_reads_model_from_session_report(self) -> None:
        identifier = "00000000-0000-0000-0000-000000000001"
        usage = UsageCache(None)

        def report(model: str) -> None:
            usage.ingest_report({
                "measured_at": time.time(), "usage_measured_at": time.time(), **INSTALLED,
                "providers": {"agy": {"name": "Antigravity", "error": None, "agents": {}, "groups": [
                    {"name": "Claude and GPT models", "windows": [{"label": "5h", "used_percent": 10}]},
                    {"name": "Gemini models", "windows": [{"label": "5h", "used_percent": 10}]},
                ]}},
                "sessions": [{"runtime": "antigravity", "cwd": "~", "name": "S", "status": "Idle",
                              "updated_at": time.time(), "session_id": identifier,
                              "metadata": {"model": model}}],
            })

        report("gemini-4-hydrogen-medium")
        self.hub.usage = usage
        # AAP sends no model; the session report supplies it. Gemini gets
        # same CLI + family (2), agy GPT/Claude same CLI (1), Claude Code usage unknown (1).
        context = {"runtime": "antigravity", "session_id": identifier.upper()}
        agent, why = self.hub._pick_review_agent(context)
        self.assertIn("(gemini-4-hydrogen-medium)", why)
        self.assertIn("gemini 2 (same CLI, same model family", why)
        self.assertNotEqual(agent, "gemini")
        # An explicit context model wins; an unknown session has no model.
        self.assertIn("(gpt-oss-120b-medium)", self.hub._pick_review_agent({**context, "model": "gpt-oss-120b-medium"})[1])
        self.assertIn("(model unknown)", self.hub._pick_review_agent({**context, "session_id": "x"})[1])
        report("bad model; rm")
        self.assertIn("(model unknown)", self.hub._pick_review_agent(context)[1])

    def test_request_records_session_project_in_history_log(self) -> None:
        identifier = "00000000-0000-0000-0000-000000000002"
        usage = UsageCache(None)
        usage.ingest_report({
            "measured_at": time.time(), "usage_measured_at": time.time(), **INSTALLED,
            "providers": {"antigravity": {"name": "Antigravity", "groups": [], "error": None, "agents": {}}},
            "sessions": [{"runtime": "claude", "cwd": "~", "name": "S", "status": "Idle",
                          "updated_at": time.time(), "session_id": identifier,
                          "metadata": {"project": " yolodesk ", "agent_preset": "claude-code"}}],
        })
        self.hub.usage = usage
        context = {"runtime": "claude-code", "session_id": identifier.upper()}
        record, _ = self.hub.create_request(
            {"tool": "Bash", "arguments": {"command": "echo p"}, "context": context}, "proj-1")
        self.assertEqual((record["project"], record["agent_preset"]), ("yolodesk", "claude-code"))
        self.assertNotIn("project", aap_view(record))
        self.assertNotIn("agent_preset", aap_view(record))
        self.hub.decide_request(record["id"], "approved")
        log = self.rules_path.with_name("history.jsonl")
        logged = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((logged["id"], logged["project"], logged["agent_preset"]), (record["id"], "yolodesk", "claude-code"))
        # An unknown session records no project or agent preset.
        other, _ = self.hub.create_request(
            {"tool": "Bash", "arguments": {"command": "echo q"}, "context": {**context, "session_id": "x"}}, "proj-2")
        self.assertNotIn("project", other)
        self.assertNotIn("agent_preset", other)
        # Neither does an unknown agent preset name.
        self.assertEqual(self.hub._request_session({"runtime": "codex"}), ("", ""))

    def _scoped_request(self, command: str, session: str, project: str = "") -> dict:
        """A request from `session`, which reports `project`."""
        with mock.patch.object(self.hub, "_request_session", return_value=(project, "")):
            return self.hub.create_request(
                {"tool": "Bash", "arguments": {"command": command}, "context": {"session_id": session}},
                f"scoped-{time.monotonic_ns()}")[0]

    def test_rules_limited_to_project_or_session(self) -> None:
        first = self._scoped_request("zed a", "S1", "Alpha")
        same_project = self._scoped_request("zed b", "s2", "alpha")
        other_project = self._scoped_request("zed c", "s3", "beta")
        self.hub.decide_request(first["id"], "approved", allow_always="prefix", prefix="zed *", scope="project")
        # Only pending requests of the same project are decided along with it.
        self.assertEqual(self.hub.get_request(same_project["id"])["status"], "approved")
        self.assertEqual(self.hub.get_request(other_project["id"])["status"], "pending")
        self.assertEqual(self._scoped_request("zed d", "s4", "ALPHA")["status"], "approved")
        self.assertEqual(self._scoped_request("zed d", "s4")["status"], "pending")

        exact = self._scoped_request("yak a", "S1", "alpha")
        self.hub.decide_request(exact["id"], "approved", allow_always="exact", scope="session")
        self.assertEqual(self._scoped_request("yak a", "s1", "alpha")["status"], "approved")
        self.assertEqual(self._scoped_request("yak a", "s2", "alpha")["status"], "pending")

        # Renaming a project keeps its rules; deleting a session drops its rules.
        reloaded = RuleStore(self.rules_path)
        reloaded.rename_project("alpha", "Gamma")
        reloaded.delete_session_rules({"S1"})
        self.assertEqual([(r["project"], r["session"]) for r in reloaded.list_rules()], [("Gamma", "")])

    def test_directory_tokens_in_rules(self) -> None:
        self.hub.projects.add_project("Alpha", ["me/app", "me/lib"], 1)
        ids = {name: f"{i}" * 8 + "-0000-0000-0000-000000000000" for i, name in enumerate("abc", 1)}
        workspaces = {ids["a"]: f"/home/u/yolo/{ids['a']}", ids["b"]: f"/home/u/yolo/{ids['b']}",
                      ids["c"]: "/home/u"}  # not the workspace of this session

        def request(session: str, tool: str = "Bash", **arguments: str) -> dict:
            metadata = {"project": "alpha", "workspace": workspaces[ids[session]]}
            with mock.patch.object(self.hub, "_session_metadata", return_value=metadata):
                return self.hub.create_request(
                    {"tool": tool, "arguments": arguments, "context": {"session_id": ids[session]}},
                    f"dirs-{time.monotonic_ns()}")[0]

        a, b = workspaces[ids["a"]], workspaces[ids["b"]]
        first = request("a", command=f"zed -C {a}/app/x --out={a}/log commit")
        self.assertEqual(first["command_tokens"],
                         ["zed", "-C", "<workdir>/*", "--out=<workdir>/*", "commit"])
        self.assertEqual(first["command_prefixes"][2:], [
            "zed -C <workdir>/* *", "zed -C <workdir>/* --out=<workdir>/* *",
            "zed -C <workdir>/* --out=<workdir>/* commit *"])
        self.assertEqual(first["rule_text"], "zed -C <workdir>/* --out=<workdir>/* commit")
        waiting = request("b", command=f"zed -C {b}/app commit")
        self.hub.decide_request(first["id"], "approved", allow_always="prefix", prefix="zed -C <workdir>/* *")
        # The rule covers each session in its own directory only.
        self.assertEqual(self.hub.get_request(waiting["id"])["status"], "approved")
        for session, command, status in (
            ("a", f"zed -C {a} status", "approved"),
            ("a", f"zed -C {b} status", "pending"),
            ("a", f"zed -C {a}2 status", "pending"),
            ("a", "zed -C '<workdir>' status", "pending"),
            ("c", "zed -C /home/u status", "pending"),
            ("c", f"zed -C /home/u/yolo/{ids['c']} status", "pending"),
        ):
            with self.subTest(session=session, command=command):
                self.assertEqual(request(session, command=command)["status"], status)

        # Only arguments that are a single path below the directory are generalized.
        for command, tokens in (
            (f"{a}/run.sh x", ["<workdir>", "/run.sh", "x"]),
            (f"zed {a}", ["zed", "<workdir>"]),
            (f"zed {a}/../x", ["zed", "<workdir>", "/..", "/x"]),
            (f"zed {a}/x:/data", ["zed", "<workdir>", "/x:", "/data"]),
        ):
            with self.subTest(command=command):
                self.assertEqual(command_tokens_and_prefixes(command, {"<workdir>": [a]})[0], tokens)

        # <gitdir> is any repository of the project; file tools use the tokens too.
        edit = request("a", "Edit", file_path="/home/u/git/me/app/src/x.py")
        self.assertEqual(edit["command_tokens"], ["<gitdir>", "/src", "/x.py"])
        self.assertEqual(edit["command_prefixes"][0], "<gitdir>/*")
        self.hub.decide_request(edit["id"], "approved", allow_always="prefix", prefix="<gitdir>/*")
        for path, status in (("lib/y", "approved"), ("app-2/y", "pending")):
            with self.subTest(path=path):
                self.assertEqual(request("b", "Edit", file_path=f"/home/u/git/me/{path}")["status"], status)

    def test_allowed_path_tokens_in_command_rules(self) -> None:
        store = RuleStore(Path(self.tmp.name) / "allowed-paths.json")
        for i, (kind, tool, action, prefix, extra) in enumerate((
            ("path_prefix", "*", "allow", "/ro/*", {"mode": "ro"}),
            ("path_prefix", "*", "allow", "<workdir>/*", {"mode": "rw"}),
            ("path_prefix", "*", "deny", "/ro/secret/*", {"mode": "rw"}),
            ("path_prefix", "*", "ask-allow", "/ro/ask/*", {"mode": "ro"}),
            ("path_prefix", "*", "allow", "/alpha/*", {"mode": "ro", "project": "alpha"}),
            ("path_prefix", "*", "allow", "<read-allowed-path>", {"mode": "rw"}),
            ("command_prefix", "run", "allow", "zed <read-allowed-path>", {}),
            ("command_prefix", "run", "allow", "zed --out=<write-allowed-path> <read-allowed-path>", {}),
            ("command_prefix", "run", "allow", "yak * <write-allowed-path>", {}),
            ("command_prefix", "run", "allow", "gnu <read-allowed-path>/x", {}),
            ("command_prefix", "run", "allow", "cow *", {}),
            ("command_prefix", "run", "deny", "cow <write-allowed-path>", {}),
            ("command_prefix", "run", "allow", "cow /w/keep", {}),
            ("command_prefix", "run", "allow", "mix <workdir>/* <read-allowed-path>", {}),
        )):
            store.add_rule(Rule(id=str(i), kind=kind, tool=tool, action=action, prefix=prefix, **extra))
        for command, expected in (
            ("zed /ro/x", "allow"), ("zed /ro", "allow"), ("zed /w/x", "allow"), ("zed /etc/x", None),
            ("zed /ro/secret/x", None), ("zed /ro/ask/x", None), ("zed /ro/../etc/x", None),
            ("zed x", None), ("zed /ro/x /etc/x", None), ("zed \"<read-allowed-path>\"", None),
            ("zed --out=/w/x /ro/x", "allow"), ("zed --out=/ro/x /ro/x", None), ("zed --log=/w/x /ro/x", None),
            ("yak -f /w/x", "allow"), ("yak /w/x", "allow"), ("yak /ro/x", None),
            ("gnu /ro/x", None),
            # A token counts as one character, so the longer literal path wins.
            ("cow /ro/x", "allow"), ("cow /w/x", "deny"), ("cow /w/keep", "allow"),
            ("mix /w/a /ro/x", "allow"), ("mix /ro/a /ro/x", None),
            ("zed /alpha/x", None),
        ):
            with self.subTest(command=command):
                rule = store.match("Bash", {"command": command}, directories={"<workdir>": ["/w"]})
                self.assertEqual(rule and rule.action, expected)
        self.assertIsNotNone(store.match("Bash", {"command": "zed /alpha/x"}, project="Alpha"))
        self.assertIsNone(store.match("Write", {"file_path": "/ro/x"}))

        for command, cwds, expected in (
            ("zed x", ["/ro"], True), ("zed ./x", ["/ro"], True), ("zed .", ["/ro"], True), ("zed x", ["/etc"], False),
            ("zed x", ["/ro", "/etc"], False), ("zed x", ["/ro", "/w"], True), ("zed x", None, False),
            ("zed ../etc/x", ["/ro"], False), ("zed ./secret/x", ["/ro"], False), ("zed //ro//secret/x", None, False),
            ("zed -x", ["/ro"], False), ("zed --out=x x", ["/w"], True), ("zed --out=x x", ["/ro"], False),
        ):
            with self.subTest(command=command, cwds=cwds):
                rule = store.match("Bash", {"command": command}, directories={"<workdir>": ["/w"]}, cwds=cwds)
                self.assertEqual(rule is not None, expected)

        # Requests take the directory from their context and `cd`, but not from `env -C`.
        self.hub.rules.add_rule(Rule(id="rw", kind="path_prefix", tool="*", prefix="/w/*", mode="rw"))
        for i, prefix in enumerate(("cd *", "env *", "yak <write-allowed-path>")):
            self.hub.rules.add_rule(Rule(id=f"c{i}", kind="command_prefix", tool="run", prefix=prefix))
        for i, (command, cwd, status) in enumerate((
            ("yak x", "/w", "approved"), ("yak x", "/home/u", "pending"), ("cd /w && yak x", "/home/u", "approved"),
            ("cd /home/u && yak x", "/w", "pending"), ("env -C /home/u yak x", "/w", "pending"),
            ("env -C /home/u yak /w/x", "/w", "approved"),
            ("env -C /home/u bash -c \"cd . && yak x\"", "/w", "pending"),
        )):
            with self.subTest(command=command, cwd=cwd):
                record, _ = self.hub.create_request(
                    {"tool": "Bash", "arguments": {"command": command}, "context": {"cwd": cwd}}, f"cwds-{i}")
                self.assertEqual(record["status"], status)
        record, _ = self.hub.create_request(
            {"tool": "Bash", "arguments": {"command": "gnu x"}, "context": {"cwd": "/w"}}, "cwds-typed")
        self.assertTrue(self.hub.rule_matches_request(record["id"], "gnu <write-allowed-path>"))

        # A rule typed for a request is checked against the same path rules.
        request = self._scoped_request("zed /ro/x", "s1", "alpha")
        text = "zed <read-allowed-path>"
        self.assertFalse(self.hub.rule_matches_request(request["id"], text))
        self.hub.rules.add_rule(Rule(id="ro", kind="path_prefix", tool="*", prefix="/ro/*", mode="ro", project="alpha"))
        self.assertTrue(self.hub.rule_matches_request(request["id"], text))
        self.assertFalse(self.hub.rule_matches_request(request["id"], "zed <write-allowed-path>"))
        self.hub.decide_request(request["id"], "approved", allow_always="prefix", prefix=text)
        self.assertEqual(self._scoped_request("zed /ro/y", "s2", "alpha")["status"], "approved")
        self.assertEqual(self._scoped_request("zed /ro/y", "s2", "beta")["status"], "pending")

    def test_numbers_are_offered_as_num_token(self) -> None:
        for command, tokens, text in (
            ("head -n 20 x", ["head", "-n", "<num>", "x"], "head -n <num> x"),
            ("zed 1 -5 5M a1 7", ["zed", "<num>", "-5", "5M", "a1", "<num>"], "zed <num> -5 5M a1 <num>"),
            ("42 x", ["42", "x"], "42 x"),
        ):
            with self.subTest(command=command):
                self.assertEqual(command_tokens_and_prefixes(command)[0], tokens)
                self.assertEqual(exact_command_pattern(command), text)
        request = self._scoped_request("zed 12 x", "s1")
        self.assertEqual(request["command_prefixes"], ["zed *", "zed <num> *", "zed <num> x *"])
        self.hub.decide_request(request["id"], "approved", allow_always="prefix", prefix=request["command_prefixes"][1])
        self.assertEqual(self._scoped_request("zed 13 y", "s1")["status"], "approved")
        self.assertEqual(self._scoped_request("zed a y", "s1")["status"], "pending")

    def test_num_token_in_rules(self) -> None:
        for pattern, text, expected in (
            ("zed <num>", "zed 5", True), ("zed <num>", "zed +5", False), ("zed <num>", "zed -5", False),
            ("zed +<num>", "zed +5", True), ("zed -<num>", "zed -5", True),
            ("zed <num>", "zed 5M", False), ("zed <num>", "zed 1.5", False), ("zed <num>", "zed -", False),
            ("zed <num>", "zed", False), ("zed <num>", "zed 5 6", False), ("zed <num>", "zed x", False),
            ("zed -n<num>", "zed -n20", True), ("zed -n<num>", "zed -nx", False),
            ("zed <num>,<num>p", "zed 1,20p", True), ("zed <num>,<num>p", "zed 1,20e", False),
            ("zed /r<num>/*", "zed /r7/x", True), ("zed /r<num>/*", "zed /rx/x", False),
        ):
            with self.subTest(pattern=pattern, text=text):
                rule = Rule(id="x", kind="command_prefix", tool="run", prefix=pattern)
                self.assertEqual(rule.matches("Bash", {"command": text}), expected)
        store = RuleStore(Path(self.tmp.name) / "num.json")
        for action, prefix in (("allow", "zed <num>"), ("deny", "zed 13"), ("ask-deny", "zed **")):
            store.add_rule(Rule(id=action, kind="command_prefix", tool="run", action=action, prefix=prefix))
        for text, expected in (("zed 12", "allow"), ("zed 13", "deny"), ("zed x", "ask-deny")):
            self.assertEqual(store.match("Bash", {"command": text}).id, expected)

    def test_rule_scope_must_be_known_and_typed_rule_must_match(self) -> None:
        request = self._scoped_request("zed a", "")
        for body in ({"scope": "project"}, {"scope": "session"}, {"scope": "bad"}, {"prefix": "other *"}):
            with self.subTest(body=body), self.assertRaises(urllib.error.HTTPError) as ctx:
                self._req("POST", f"/api/ui/requests/{request['id']}/decision",
                          {"decision": "approved", "allow_always": "prefix", "prefix": "zed *", **body})
            self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(self.hub.get_request(request["id"])["status"], "pending")
        self.assertEqual(self.hub.rules.list_rules(), [])
        self.assertEqual(request["rule_text"], "zed a")
        for text, expected in (("zed a", True), ("z* *", True), ("zed", False), (" ", False), ("zed 'a", False)):
            with self.subTest(text=text):
                _, result = self._req("POST", f"/api/ui/requests/{request['id']}/rule-check", {"prefix": text})
                self.assertEqual(result, {"matches": expected})

    def test_narrower_scope_wins_between_equal_rules(self) -> None:
        store = RuleStore(self.rules_path)
        rule = {"kind": "command_prefix", "tool": "Bash", "prefix": "zed *"}
        store.add_rule(Rule(id="all", action="deny", **rule))
        store.add_rule(Rule(id="project", action="allow", project="alpha", **rule))
        store.add_rule(Rule(id="session", action="ask-deny", session="s1", **rule))
        self.assertEqual(len(store.list_rules()), 3)
        for project, session, expected in (("", "", "all"), ("alpha", "s2", "project"), ("alpha", "s1", "session")):
            with self.subTest(expected=expected):
                found = store.match("Bash", {"command": "zed a"}, record_hit=False, project=project, session=session)
                self.assertEqual(found.id, expected)
        store.update_rule("project", project="", session="")
        self.assertEqual(store.match("Bash", {"command": "zed a"}, project="alpha").id, "all")

    def test_unused_session_rules_expire(self) -> None:
        old = "2020-01-01T00:00:00Z"
        rule = {"kind": "tool", "tool": "Bash", "created_at": old}
        self.assertTrue(Rule(id="a", session="s1", **rule).is_expired())
        self.assertFalse(Rule(id="b", session="s1", recent_hits=[int(time.time())], **rule).is_expired())
        self.assertFalse(Rule(id="c", project="alpha", **rule).is_expired())

    def test_launcher_agent_presets_come_from_agent_presets_table(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/sessions", timeout=5.0) as resp:
            page_html = resp.read().decode("utf-8")
        self.assertNotIn("__YOLODESK_AGENT_PRESETS__", page_html)
        presets = json.loads(re.search(r"const AGENT_PRESETS = (.*);", page_html).group(1))
        self.assertEqual(list(presets), [*AGENT_PRESETS, "or-kimi"])
        self.assertEqual(presets["gemini"], {"provider": "agy", "runtime": "antigravity",
                                            "model": "gemini-4-hydrogen-medium"})
        self.assertIn("runtime: preset.runtime, model: preset.model || undefined", page_html)
        # The agent preset goes into the session's metadata file, and session pills show it.
        self.assertIn("    agent_preset: presetName,\n  };", page_html)
        self.assertIn("const agent = sessionAgentLabel(session);", page_html)
        self.assertIn(".pill.agy-claude {", page_html)
        self.assertIn(".pill.gemini {", page_html)
        self.assertEqual(presets["maple"], {"provider": "local", "runtime": "pi", "model": "maple"})
        self.assertEqual(presets["nope"], {"provider": "local", "runtime": "pi", "model": "nope"})
        self.assertIn(".pill.maple, .pill.minicpm, .pill.nope,", page_html)
        # Usage frames and disables agents, refreshed with every usage fetch.
        self.assertIn("renderHeaderUsage();\n  renderNewSessionAgentPresets();", page_html)
        self.assertIn("label.hidden = !available;", page_html)
        self.assertIn("return Boolean(provider && !provider.error);", page_html)
        self.assertIn("if (!agentPresetAvailable(presetName))", page_html)
        self.assertIn("input.disabled = !available || Boolean(state?.exhausted && someFree);", page_html)
        self.assertIn("label.agent-preset-exhausted span { text-decoration: line-through;", page_html)

    def test_header_usage_frames_agent_presets_by_pace(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/ai-usage", timeout=5.0) as resp:
            page_html = resp.read().decode("utf-8")
        # Group scores frame header meters: blue/green headroom, amber/red ahead of pace.
        self.assertIn("const score = typeof g.score === 'number' ? g.score : null;", page_html)
        # Meters are named after the agent preset drawing on the group.
        self.assertIn("const presets = agentPresetsOfGroup(key, p, g);", page_html)
        self.assertIn("!presetNames.some(agentPresetAvailable)", page_html)
        self.assertNotIn("HEADER_USAGE_SHORT", page_html)
        self.assertIn("if (score < -15) return 'pace-roomy';", page_html)
        self.assertIn("return score <= 20 ? 'pace-ahead' : 'pace-far-ahead';", page_html)
        self.assertIn("tip.join('\\n'), g.name, score)", page_html)
        self.assertIn(".hu-meter.pace-far-ahead, .hu-meter.pace-far-ahead:hover { border-color: #f85149; }", page_html)
        # Tight meters drop the window label, then shorten the name, never the percentage.
        self.assertIn(".hu-name { max-width: 100%; overflow: hidden; text-overflow: ellipsis; }", page_html)
        self.assertIn(".hu-used { flex: none; }", page_html)

    def test_projects_crud_and_persistence(self) -> None:
        status, listed = self._req("GET", "/api/ui/projects")
        self.assertEqual(status, 200)
        self.assertEqual(listed, {"projects": []})
        status, ui_state = self._req("GET", "/api/ui/state")
        self.assertEqual(status, 200)
        self.assertEqual(ui_state["projects"], [])

        # Validation errors.
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("POST", "/api/ui/projects", {"name": "   ", "repos": []})
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("POST", "/api/ui/projects", {"name": "Demo", "repos": "me/demo", "color": 1})
        self.assertEqual(ctx.exception.code, 400)
        for bad in ("~/git/demo", "/tmp", "demo", "../demo", "me/..", 1):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._req("POST", "/api/ui/projects", {"name": "Demo", "repos": [bad], "color": 1})
            self.assertEqual(ctx.exception.code, 400)
        # New projects need a color.
        for missing in ({"name": "Demo"}, {"name": "Demo", "color": None}, {"name": "Demo", "color": ""}):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._req("POST", "/api/ui/projects", missing)
            self.assertEqual(ctx.exception.code, 400)

        # Create project with normalization, deduplication, and alphabetical sorting.
        status, created = self._req("POST", "/api/ui/projects", {
            "name": "  Lastlook  ",
            "repos": ["You/work", " me/lastlook ", "Me/Lastlook"],
            "color": 3,
        })
        self.assertEqual(status, 201)
        self.assertEqual(created["name"], "Lastlook")
        self.assertEqual(created["repos"], ["me/lastlook", "You/work"])
        self.assertEqual(created["color"], 3)
        project_id = created["id"]

        # Visible in both /api/ui/projects and /api/ui/state, and persisted to disk.
        self.assertEqual(self._req("GET", "/api/ui/projects")[1]["projects"], [created])
        self.assertEqual(self._req("GET", "/api/ui/state")[1]["projects"], [created])
        reloaded = ProjectStore(self.rules_path.with_name("projects.json"))
        self.assertEqual(reloaded.list_projects(), [created])

        # Edit project.
        status, updated = self._req("PUT", f"/api/ui/projects/{project_id}", {
            "name": "Yolodesk",
            "repos": ["yolo/desk-apk", "yolo/desk", "yolo/desk-agent"],
        })
        self.assertEqual(status, 200)
        self.assertEqual(updated["id"], project_id)
        self.assertEqual(updated["name"], "Yolodesk")
        self.assertEqual(
            updated["repos"],
            ["yolo/desk", "yolo/desk-agent", "yolo/desk-apk"],
        )
        self.assertEqual(updated["color"], 3)

        # Color: a palette index, kept when omitted, never cleared, validated.
        status, colored = self._req("PUT", f"/api/ui/projects/{project_id}", {"color": 7})
        self.assertEqual(status, 200)
        self.assertEqual(colored["color"], 7)
        self.assertEqual(colored["name"], "Yolodesk")
        status, renamed = self._req("PUT", f"/api/ui/projects/{project_id}", {"name": "Yolodesk 2"})
        self.assertEqual(renamed["color"], 7)
        reloaded = ProjectStore(self.rules_path.with_name("projects.json"))
        self.assertEqual(reloaded.list_projects()[0]["color"], 7)
        # Saved projects without a color get a random one among the least used, and keep it.
        colorless_path = self.rules_path.with_name("colorless-projects.json")
        colorless_path.write_text(json.dumps(
            [{"id": "a", "name": "A"}, {"id": "b", "name": "B", "color": 99}]
            + [{"id": str(color), "name": str(color), "color": color} for color in range(8)]), encoding="utf-8")
        drawn = [p["color"] for p in ProjectStore(colorless_path).list_projects()]
        self.assertEqual((set(drawn[:2]), drawn[2:]), ({8, 9}, list(range(8))))
        self.assertEqual([p["color"] for p in ProjectStore(colorless_path).list_projects()], drawn)
        for bad in (10, -1, "3", True, 2.5, None, ""):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._req("PUT", f"/api/ui/projects/{project_id}", {"color": bad})
            self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(self._req("GET", "/api/ui/projects")[1]["projects"][0]["color"], 7)
        self._req("PUT", f"/api/ui/projects/{project_id}", {"name": "Yolodesk"})
        status, created_colored = self._req("POST", "/api/ui/projects", {"name": "Colored", "color": 2})
        self.assertEqual(created_colored["color"], 2)
        self._req("DELETE", f"/api/ui/projects/{created_colored['id']}")

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("PUT", "/api/ui/projects/missing", {"name": "X"})
        self.assertEqual(ctx.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("PUT", f"/api/ui/projects/{project_id}", {"name": ""})
        self.assertEqual(ctx.exception.code, 400)

        # Delete project.
        status, deleted = self._req("DELETE", f"/api/ui/projects/{project_id}")
        self.assertEqual(status, 200)
        self.assertEqual(deleted, {"deleted": project_id})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("DELETE", f"/api/ui/projects/{project_id}")
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(self._req("GET", "/api/ui/projects")[1]["projects"], [])

        # UI includes project management, repository suggestions, and required project pills in New session.
        with urllib.request.urlopen(f"{self.base_url}/projects", timeout=5.0) as resp:
            page_html = resp.read().decode("utf-8")
            self.assertIn("openProjectForm(", page_html)
            self.assertIn("sortRepos(", page_html)
            self.assertIn(".project-card-dirs { grid-template-columns: repeat(2, minmax(0, 1fr)); }", page_html)
            self.assertIn("renderProjectFormMarkup(", page_html)
            self.assertNotIn('onclick="backToSetupRepos()"', page_html)
            self.assertNotIn("Finish without a project", page_html)
            self.assertIn("const DEFAULT_AGENT_PRESET = 'copilot';", page_html)
            self.assertIn("ghost project-edit-btn", page_html)
            self.assertNotIn("project-card-open", page_html)
            self.assertIn("project-card-editing", page_html)
            self.assertIn("ghost project-delete-btn", page_html)
            self.assertIn("window.confirm('Delete project?\\n\\n'", page_html)
            self.assertIn("showProjectRepoSuggestions(", page_html)
            self.assertIn("deleteProject(", page_html)
            # New session has no project picker: the project comes from the sticky filter bar.
            self.assertNotIn('id="new-session-projects"', page_html)
            self.assertIn('<input type="hidden" id="new-session-project-id" name="project_id" value="">', page_html)
            self.assertIn(
                ".session-launch-agents label + label { border-left: 1px solid var(--border); }",
                page_html,
            )
            # Terminal-key padding applies only to the terminal input, not New session's prompt.
            self.assertIn(
                ".session-input .session-prompt:placeholder-shown:enabled { padding-right: 260px; }",
                page_html,
            )
            self.assertIn(
                ".session-prompt::placeholder { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }",
                page_html,
            )
            self.assertNotIn('id="new-session-project-name"', page_html)
            self.assertNotIn('id="new-session-directory"', page_html)
            self.assertNotIn("suggestPromptPrefix(", page_html)
            self.assertIn("project: project.name,", page_html)
            self.assertIn("sessionProjectName(", page_html)
            self.assertIn("renderProjectPill(", page_html)
            self.assertIn("requestProjectName(", page_html)
            self.assertIn("projectColorClass(", page_html)
            self.assertIn("renderProjectColorPicker(project)", page_html)
            self.assertIn("body: JSON.stringify({ name, repos: projectFormRepos, color, hostname }),", page_html)
            self.assertIn("Pick a project color.", page_html)
            self.assertIn("projectFormDefaultColor = randomUnusedProjectColor();", page_html)
            self.assertIn("new Set(leastUsedProjectColors())", page_html)
            self.assertIn("not-in-random-draw", page_html)
            self.assertIn(".project-color-option.not-in-random-draw .project-color-swatch", page_html)
            self.assertIn("@media (max-width: 640px) { .vm-git-current-email { display: none; } }", page_html)
            self.assertIn('id="vm-git-current-email" class="vm-git-current-email"', page_html)
            self.assertNotIn("2166136261", page_html)
            self.assertIn(".project-color-0", page_html)
            self.assertIn(".pill.project-pill", page_html)
            # The project filter sits in the sticky section nav shared with Rules, above New session.
            self.assertIn('<div id="sessions-nav"></div><div id="session-launch">', page_html)
            self.assertIn("renderRulesNav([], filter, 'Session project filter')", page_html)
            self.assertIn("#sessions-nav { position: sticky;", page_html)
            # The bar spans the window in both views; the empty grid keeps to the content column.
            self.assertNotIn("body:has(#session-grid:not([hidden])) #sessions-nav", page_html)
            self.assertIn(
                '#session-grid:has(> .session-grid-body[data-count="0"]) { width: auto; margin-inline: 0; }',
                page_html,
            )
            # Terminal windows without a drawn terminal keep to the content column too.
            self.assertIn("--content-width: 738px;", page_html)
            self.assertIn(
                ".session-grid-tile:has(> .session-grid-tile-body > .session-grid-preview:empty) {",
                page_html,
            )
            # Three, five or more tiles get a fixed column count: auto-fit would count columns by their
            # maximum (terminal) width and stack wide terminals in a single column.
            grid_css = page_html[page_html.index("  .session-grid-body {"):page_html.index("  .session-terminal-content {")]
            self.assertNotIn("repeat(auto-fit", grid_css)
            wide, narrow = grid_css.split("@media (max-width: 1100px) {")
            self.assertIn("grid-template-columns: repeat(3, var(--grid-col));", wide.split("}")[0])
            self.assertIn(".session-grid-body { grid-template-columns: repeat(2, var(--grid-col)); }", narrow)
            # Three tiles follow the same widths: side by side above 1100px.
            self.assertNotIn("data-count=\"3\"", grid_css)
            self.assertNotIn("var(--preview-grid-width, 900px)", page_html)
            self.assertNotIn('id="session-project-filter"', page_html)
            self.assertIn('class="ghost icon-btn session-grid-open"', page_html)
            self.assertIn('${ICON_GRID}</button>', page_html)
            self.assertIn("renderSessionSection('Closed Sessions', recent, false, emptyRecent, renderSessionDeleteControls(recent))", page_html)
            # The filter narrows New session to the filtered project.
            self.assertIn("input.value = project ? project.id : '';", page_html)
            # Without a saved project picked in the filter the New session form is hidden.
            self.assertIn("form.hidden = !project;", page_html)
            self.assertNotIn('id="new-session-project-note"', page_html)
            self.assertIn("setSessionProjectFilter(", page_html)
            self.assertIn("matchesSessionProjectFilter(", page_html)
            self.assertIn("No active sessions.", page_html)
            # The list and the preview share one empty message; the sticky filter bar is the way out.
            self.assertEqual(page_html.count("No active sessions for this project."), 1)
            self.assertNotIn("Clear filters</button>", page_html)
            self.assertIn(": renderNoActiveSessions();", page_html)
            self.assertIn("const emptyActive = renderNoActiveSessions();", page_html)
            self.assertNotIn("No active tmux sessions", page_html)
            self.assertNotIn("data-cwd=", page_html)
            self.assertNotIn("req.context.cwd", page_html)
            self.assertIn(
                "return Object.hasOwn(SESSION_ACTIVITY_LABELS, session.activity) ? session.activity : 'ready';",
                page_html,
            )
            self.assertIn(
                "const statusKind = interactive ? sessionActivityState(s) : '';",
                page_html,
            )
            self.assertNotIn(
                "closing && !closing.confirmed ? 'pending' : ''",
                page_html,
            )
            self.assertIn("const hr = s.host_ram;", page_html)
            self.assertIn("gauge('host RAM', hr.pct,", page_html)
            self.assertIn("gauges.push(...hostGauges);", page_html)

    def test_builtin_session_metadata_file_rule(self) -> None:
        sid = "11111111-1111-4111-8111-111111111111"
        good_paths = [
            f"/home/flynn/yolo/{sid}/ysession.json",
            f"~/yolo/{sid}/ysession.json",
            f"/Users/alice/yolo/{sid}/ysession.json",
        ]
        for idx, path in enumerate(good_paths):
            for tool in ("write_file", "edit_file", "read_file"):
                with self.subTest(tool=tool, path=path):
                    status, body = self._req(
                        "POST", "/api/aap/v1/requests",
                        {"tool": tool, "arguments": {"Path": path, "Content": "{}"}},
                        {"Idempotency-Key": f"meta-ok-{idx}-{tool}"},
                    )
                    self.assertEqual(status, 201)
                    self.assertEqual(body["status"], "approved")
                    self.assertEqual(body["decision"]["reason"], SESSION_METADATA_FILE_REASON)
        # Non-materialized: no rule was added to rules.json.
        self.assertEqual(self.hub.rules.list_rules(), [])

        bad_cases = [
            ("write_file", f"/home/flynn/yolo/../{sid}/ysession.json"),
            ("write_file", "/home/flynn/yolo/not-a-uuid/ysession.json"),
            ("write_file", f"/home/flynn/yolo/{sid}/ysession.py"),
            ("write_file", f"/home/flynn/git/repo/yolo/{sid}/ysession.json"),
            ("run_command", f"/home/flynn/yolo/{sid}/ysession.json"),
        ]
        for idx, (tool, path) in enumerate(bad_cases):
            with self.subTest(bad_tool=tool, bad_path=path):
                args = {"CommandLine": f"cat {path}"} if tool == "run_command" else {"Path": path, "Content": "{}"}
                status, body = self._req(
                    "POST", "/api/aap/v1/requests",
                    {"tool": tool, "arguments": args},
                    {"Idempotency-Key": f"meta-bad-{idx}"},
                )
                self.assertEqual(status, 201)
                self.assertEqual(body["status"], "pending")

        # Explicit deny rule still overrides the built-in allow.
        self.hub.rules.add_rule(Rule(
            id="deny-meta", kind="path_prefix", tool="write", action="deny",
            prefix="/home/flynn/yolo/*", mode="rw",
            reason="Blocked explicitly",
        ))
        status, body = self._req(
            "POST", "/api/aap/v1/requests",
            {"tool": "write_file", "arguments": {"Path": good_paths[0], "Content": "{}"}},
            {"Idempotency-Key": "meta-denied"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["status"], "denied")
        self.assertEqual(body["decision"]["reason"], "Blocked explicitly")


if __name__ == "__main__":
    unittest.main()
