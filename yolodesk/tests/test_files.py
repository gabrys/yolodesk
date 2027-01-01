"""Files in messages: Web UI upload -> server -> agent, which links the message to its copy."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

from yolodesk_server.approvals import ApprovalHub
from yolodesk_server.files import FILE_MAX_BYTES
from yolodesk_server.rules import RuleStore
from yolodesk_server.usage import UsageCache
from yolodesk_server.web import make_handler

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "yolodesk-agent"), *sys.path]):
    import local_sessions
    import yolodesk_agent

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
PANE = "1:%1"
TODAY = date.today().isoformat()

# What every agent report says about its host.
INSTALLED = {"runtimes": ["codex", "claude", "antigravity", "copilot", "pi"], "local_models": []}


class FileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.usage = UsageCache()
        handler = make_handler(ApprovalHub(RuleStore(self.tmp / "rules.json")), usage=self.usage)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.enterContext(patch.object(local_sessions, "WORKSPACE_ROOT", self.tmp / "yolo"))

    def post(self, path, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def upload(self, data=PNG, extension="png"):
        path = "/api/ui/files?" + urllib.parse.urlencode({"extension": extension})
        status, result = self.post(path, data, "application/octet-stream")
        self.assertEqual(status, 201)
        return result["id"]

    def add_files(self, text):
        return yolodesk_agent.add_message_files(self.url, {}, text)

    def report(self, **fields):
        now = time.time()
        self.usage.ingest_report({
            "hostname": "vm", "measured_at": now, "usage_measured_at": None, **INSTALLED, "providers": {}, **fields,
            "sessions": [{"runtime": "codex", "cwd": "~", "name": "Work", "status": "", "updated_at": now,
                          "tmux_pane": PANE}],
        })

    def test_agent_links_the_message_to_its_copy(self):
        image_id = self.upload()
        path = self.tmp / "yolo" / "files" / TODAY / f"{image_id}.png"
        text = self.add_files(f"See [image]({image_id}) and [image]({image_id}), not [docs](0a1b2c3d4e)")
        self.assertEqual(text, f"See [image]({path}) and [image]({path}), not [docs](0a1b2c3d4e)")
        self.assertEqual(path.read_bytes(), PNG)
        # The server has deleted its file, and the copy is enough from now on.
        self.assertFalse((self.tmp / "message-files" / TODAY / f"{image_id}.png").exists())
        self.assertEqual(self.add_files(f"[image]({image_id})"), f"[image]({path})")
        self.assertEqual(local_sessions.prompt_title(f"Fix [image]({path}) now"), "Fix [image] now")

    def test_files_keep_only_a_safe_extension(self):
        for extension, suffix in (("PDF", ".pdf"), ("", ""), ("a/../b", ""), ("a)b", ""), ("x" * 11, ""), ("csv\r\n", "")):
            with self.subTest(extension):
                file_id = self.upload(b"text", extension)
                path = self.tmp / "yolo" / "files" / TODAY / f"{file_id}{suffix}"
                text = self.add_files(f"[file]({file_id})")
                self.assertEqual((text, path.read_bytes()), (f"[file]({path})", b"text"))
                self.assertEqual(self.add_files(f"[file]({file_id})"), text)
                self.assertEqual(local_sessions.prompt_title(f"Read {text}"), "Read [file]")

    def test_upload_checks_the_request(self):
        for body, content_type in ((PNG, "text/plain"), (b"", "application/octet-stream")):
            with self.subTest(body=body, content_type=content_type):
                self.assertEqual(self.post("/api/ui/files", body, content_type)[0], 400)
        # Refused by its length alone, without reading it.
        request = urllib.request.Request(self.url + "/api/ui/files", data=PNG, headers={
            "Content-Type": "application/octet-stream", "Content-Length": str(FILE_MAX_BYTES + 1)})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        with caught.exception as error:
            self.assertEqual(error.code, 413)
        self.assertEqual(list(self.tmp.glob("message-files/*")), [])

    def test_files_of_earlier_days_still_work(self):
        self.report(files=True)
        image_id = self.upload()
        text = f"[image]({image_id})"
        stored = self.tmp / "message-files"
        (stored / TODAY).rename(stored / "2020-01-01")
        copies = self.tmp / "yolo" / "files"
        self.assertEqual(self.add_files(text), f"[image]({copies / TODAY / image_id}.png)")
        (copies / TODAY).rename(copies / "2020-01-01")
        self.assertEqual(self.add_files(text), f"[image]({copies / '2020-01-01' / image_id}.png)")

    def test_unknown_files_are_refused(self):
        with self.assertRaisesRegex(yolodesk_agent.FileError, "add it again"):
            self.add_files("[image](0123456789)")

    def test_the_server_keeps_a_file_that_the_agent_could_not_save(self):
        image_id = self.upload()
        self.tmp.joinpath("yolo").touch()  # in place of the directory
        with self.assertRaisesRegex(yolodesk_agent.FileError, "Could not save"):
            self.add_files(f"[image]({image_id})")
        self.assertTrue((self.tmp / "message-files" / TODAY / f"{image_id}.png").exists())

    def test_agents_without_file_support_get_no_files(self):
        self.report()
        self.assertFalse(self.usage.snapshot()["files"])
        text = f"[image]({self.upload()})"
        launch = {"id": "a" * 32, "action": "start", "runtime": "codex", "prompt": text}
        message = {"pane": PANE, "target": PANE, "text": text}
        for path, body in (("launch", launch), ("input", message)):
            status, result = self.post(f"/api/ui/sessions/{path}", body)
            self.assertEqual((status, result["error"]), (409, "Update the Yolodesk Agent on vm to send files."))
        self.report(files=True)
        self.assertTrue(self.usage.snapshot()["files"])
        self.assertEqual(self.post("/api/ui/sessions/launch", launch)[0], 202)

    def test_a_failed_fetch_tells_that_the_message_was_not_sent(self):
        self.report(files=True)
        message = {"pane": PANE, "target": PANE, "text": f"[image]({self.upload()})"}
        with ThreadPoolExecutor() as pool:
            sending = pool.submit(self.post, "/api/ui/sessions/input", message)
            job = self.post("/api/agent/v1/tmux/preview", {"hostname": "vm"})[1]["job"]
            self.assertEqual(job["text"], message["text"])
            self.post("/api/agent/v1/tmux/preview",
                      {"hostname": "vm", "id": job["id"], "failed": True, "not_sent": "No image."})
            self.assertEqual(sending.result(timeout=10), (503, {"error": "No image."}))

    def test_terminal_input_gets_the_path_and_nothing_is_typed_without_it(self):
        def tmux(*args):
            return "1 @1 %1 0 100 40 manual 0\n" if "#{window_id}" in args[4] else "100 40 0\n"

        def send(text, add_files):
            with (patch.object(yolodesk_agent.PreviewWindowSizes, "renew", return_value=False),
                  patch.object(yolodesk_agent, "active_tmux_target", return_value="%1"),
                  patch.object(yolodesk_agent, "preview_tmux", side_effect=tmux),
                  patch.object(yolodesk_agent.time, "sleep"),
                  patch.object(yolodesk_agent, "send_tmux_text") as typed):
                try:
                    yolodesk_agent.capture_tmux_pane(PANE, yolodesk_agent.PreviewWindowSizes(), text=text,
                                                     expected_target=PANE, add_files=add_files)
                except yolodesk_agent.FileError:
                    pass
            return [call.args[1] for call in typed.call_args_list]

        image_id = self.upload()
        path = self.tmp / "yolo" / "files" / TODAY / f"{image_id}.png"
        # The limit is for what the user typed, not for the paths.
        text = "x" * 1000 + f"[image]({image_id})"
        self.assertEqual(send(text, self.add_files), ["x" * 1000 + f"[image]({path})"])
        self.assertEqual(send("[image](0123456789)", self.add_files), [])

    def test_first_prompts_get_the_path(self):
        session_id = "11111111-1111-4111-8111-111111111111"
        text = "x" * 7980 + f"[image]({self.upload()})"
        expected = self.add_files(text)
        jobs = ({"action": "start", "metadata": {}}, {"action": "resume", "session_id": session_id})
        for job in jobs:
            with (self.subTest(job["action"]),
                  patch.object(yolodesk_agent, "runtime_executable", return_value="/bin/claude"),
                  patch.object(yolodesk_agent, "trust_session_directory"),
                  patch.object(yolodesk_agent.subprocess, "run"),
                  patch.object(local_sessions, "is_running", return_value=False),
                  patch.object(local_sessions, "collect",
                               return_value=[{"runtime": "claude", "session_id": session_id, "cwd": "~"}]),
                  patch.object(yolodesk_agent, "preview_tmux", return_value="1:%2\n") as tmux):
                yolodesk_agent.launch_session(
                    {"id": "a" * 32, "runtime": "claude", "prompt": text, **job}, self.add_files)
                payload = yolodesk_agent.base64.urlsafe_b64decode(tmux.call_args.args[-1])
                self.assertEqual(json.loads(payload)[1][-1], expected)


if __name__ == "__main__":
    unittest.main()
