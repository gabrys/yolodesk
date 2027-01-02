"""Session attachments: files in messages go from the Web UI to the agent, and it sends any attachment back."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
import json
import os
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

from yolodesk_server import files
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
SESSION = "11111111-1111-4111-8111-111111111111"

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
        self.attachments = self.tmp / "yolo" / SESSION / "attachments"

    def post(self, path, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def upload(self, data=PNG, name="x.png"):
        path = "/api/ui/files?" + urllib.parse.urlencode({"name": name})
        status, result = self.post(path, data, "application/octet-stream")
        self.assertEqual(status, 201)
        return result["id"]

    def add_files(self, text, identifier=SESSION):
        return yolodesk_agent.add_message_files(self.url, {}, text, identifier)

    def report(self):
        now = time.time()
        self.usage.ingest_report({
            "hostname": "vm", "measured_at": now, "usage_measured_at": None, **INSTALLED, "providers": {},
            "sessions": [{"runtime": "codex", "cwd": "~", "name": "Work", "status": "", "updated_at": now,
                          "tmux_pane": PANE}],
        })

    def test_agent_saves_the_file_in_the_attachments_and_links_it(self):
        image_id = self.upload()
        path = self.attachments / "x.png"
        text = f"See [image]({image_id}) and [image]({image_id}), not [docs](0a1b2c3d4e)"
        linked = f"See [image]({path}) and [image]({path}), not [docs](0a1b2c3d4e)"
        self.assertEqual(self.add_files(text), linked)
        self.assertEqual(path.read_bytes(), PNG)
        # A message sent again does not add the file again.
        self.assertEqual(self.add_files(text), linked)
        self.assertEqual(os.listdir(self.attachments), ["x.png"])
        self.assertEqual(local_sessions.prompt_title(f"Fix [image]({path}) now"), "Fix [image] now")
        # The list of files that the Web UI puts under the text does not name the session.
        listed = f"Attachments:\n- [image]({path})\n- [file]({path})"
        metadata = '{"project": "x"}\n\n'
        self.assertEqual(local_sessions.prompt_title(
            f"{metadata}Fix it\n\n{listed}\n\nSession metadata file: /x"), "Fix it")
        self.assertEqual(local_sessions.prompt_title(listed), "Attachments: - [image] - [file]")
        self.assertEqual(files.prompt_title(f"Fix it\n\nAttachments:\n- [image]({image_id})"), "Fix it")
        old = f"/home/me/yolo/files/2026-01-01/{image_id}.png"
        self.assertEqual(local_sessions.prompt_title(f"Fix [image]({old}) now"), "Fix [image] now")

    def test_other_files_are_never_replaced(self):
        for number, name in enumerate(("a.tar.gz", "a.tar-2.gz", "a.tar-3.gz")):
            text = self.add_files(f"[file]({self.upload(bytes([number + 1]), 'a.tar.gz')})")
            self.assertEqual(text, f"[file]({self.attachments / name})")
        self.assertEqual((self.attachments / "a.tar.gz").read_bytes(), b"\x01")

    def test_files_keep_a_safe_name(self):
        for name, expected in (("Zrzut ekranu (1).PNG", "Zrzut-ekranu-1-.PNG"), ("żółć.txt", "żółć.txt"), ("", "file"),
                               ("../../.ssh/config", "ssh-config"), ("--rf", "rf"), ("...", "file"),
                               ("a)b\r\n", "a-b"), ("x" * 300 + ".csv", "x" * 56 + ".csv"), ("y" * 300, "y" * 60)):
            with self.subTest(name):
                text = self.add_files(f"[file]({self.upload(name=name)})")
                self.assertEqual(text, f"[file]({self.attachments / expected})")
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

    def test_uploads_are_kept_for_a_week(self):
        image_id, stored = self.upload(), self.tmp / "message-files"
        for days, kept in ((7, True), (8, False)):
            folder, = stored.iterdir()
            folder.rename(stored / (date.today() - timedelta(days=days)).isoformat())
            self.upload()
            if kept:
                self.assertIn("x.png", self.add_files(f"[image]({image_id})"))
                (stored / TODAY / os.listdir(stored / TODAY)[0]).unlink()
                (stored / TODAY).rmdir()
            else:
                with self.assertRaisesRegex(yolodesk_agent.FileError, "add it again"):
                    self.add_files(f"[image]({image_id})")

    def test_a_message_with_a_missing_file_saves_nothing(self):
        with self.assertRaisesRegex(yolodesk_agent.FileError, "add it again"):
            self.add_files(f"[image]({self.upload()}) [image](0123456789)")
        self.assertFalse(self.attachments.exists())

    def test_a_session_without_an_id_takes_no_files(self):
        with self.assertRaisesRegex(yolodesk_agent.FileError, "no ID yet"):
            self.add_files(f"[image]({self.upload()})", None)
        self.assertEqual(self.add_files("text", None), "text")

    def test_the_server_keeps_a_file_that_the_agent_could_not_save(self):
        image_id = self.upload()
        self.tmp.joinpath("yolo").touch()  # in place of the directory
        with self.assertRaisesRegex(yolodesk_agent.FileError, "Could not save"):
            self.add_files(f"[image]({image_id})")
        self.tmp.joinpath("yolo").unlink()
        self.assertIn("x.png", self.add_files(f"[image]({image_id})"))

    def test_only_plain_files_are_listed_and_read(self):
        secret = self.tmp / "secret"
        secret.write_text("secret")
        self.assertEqual(yolodesk_agent.list_attachments(SESSION), [])
        self.attachments.mkdir(parents=True)
        (self.attachments / "old.txt").write_text("old")
        os.utime(self.attachments / "old.txt", (1000, 1000))
        (self.attachments / "new file.txt").write_text("new")
        (self.attachments / ".hidden").write_text("hidden")
        (self.attachments / "empty").touch()
        os.utime(self.attachments / "empty", (900, 900))
        (self.attachments / "link").symlink_to(secret)
        (self.attachments / "directory").mkdir()
        os.mkfifo(self.attachments / "pipe")
        listed = yolodesk_agent.list_attachments(SESSION)
        self.assertEqual([item["name"] for item in listed], ["new file.txt", "old.txt", "empty"])
        self.assertEqual(listed[1], {"name": "old.txt", "size": 3, "modified": 1000})
        self.assertEqual(yolodesk_agent.read_attachment(SESSION, "new file.txt"), b"new")
        for name in ("link", "directory", "pipe", ".hidden", "..", "../../../secret", str(secret), "empty", "gone", "", None):
            with self.subTest(name), self.assertRaises(yolodesk_agent.FileError):
                yolodesk_agent.read_attachment(SESSION, name)
        self.attachments.rename(self.tmp / "moved")
        self.attachments.symlink_to(self.tmp / "moved")
        with self.assertRaises(yolodesk_agent.FileError):
            yolodesk_agent.read_attachment(SESSION, "old.txt")

    def open_attachment(self, name, agent=True):
        query = urllib.parse.urlencode({"session_id": SESSION, "hostname": "vm", "name": name})
        if agent:
            thread = threading.Thread(target=yolodesk_agent.send_attachment, daemon=True, args=(
                yolodesk_agent.build_opener(), f"{self.url}/api/agent/v1/attachments", {}))
            thread.start()
            self.addCleanup(thread.join, 15)
        return urllib.request.urlopen(f"{self.url}/api/ui/sessions/attachment?{query}", timeout=15)

    def test_web_ui_opens_attachments_through_the_agent(self):
        self.report()
        self.attachments.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"YOLODESK_HOSTNAME": "vm"}))
        for name, data, content_type in (
            ("a.PNG", PNG, "image/png"), ("a.svg", b"<svg/>", "image/svg+xml"),
            ("ż ó.txt", "żółć".encode(), "text/plain; charset=utf-8"), ("Makefile", b"all:", "text/plain; charset=utf-8"),
            ("a.html", b"<p>", "application/octet-stream"), ("a.zip", b"PK\0\xff", "application/octet-stream"),
        ):
            with self.subTest(name):
                (self.attachments / name).write_bytes(data)
                with self.open_attachment(name) as response:
                    self.assertEqual((response.read(), response.headers["Content-Type"]), (data, content_type))
                    self.assertTrue(response.headers["Content-Security-Policy"].startswith("sandbox; default-src 'none'"))
                    self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(response.headers["Content-Disposition"],
                                     "attachment" if content_type.startswith("application") else None)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.open_attachment("gone.txt")
        with caught.exception as error:
            self.assertEqual((error.code, json.load(error)), (404, {"error": "This file no longer exists."}))

    def test_attachments_need_a_running_agent(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.open_attachment("a.txt", agent=False)
        with caught.exception as error:
            self.assertEqual(error.code, 503)

    def test_preview_lists_the_attachments(self):
        self.report()
        listed ={"session_id": SESSION, "files": [{"name": "a.txt", "size": 1, "modified": 2}]}
        for sent, expected in ((listed, {**listed, "hostname": "vm"}), ({"session_id": "x", "files": []}, None),
                               ({**listed, "files": [{"name": "a"}]}, None)):
            with self.subTest(sent), ThreadPoolExecutor() as pool:
                def preview():
                    with urllib.request.urlopen(f"{self.url}/api/ui/sessions/preview?pane=1:%251", timeout=15) as response:
                        return json.load(response)
                opened = pool.submit(preview)
                job = self.post("/api/agent/v1/tmux/preview", {"hostname": "vm"})[1]["job"]
                self.post("/api/agent/v1/tmux/preview", {"hostname": "vm", "id": job["id"], "cols": 9, "rows": 1,
                                                         "screen": "", "attachments": sent})
                self.assertEqual(opened.result(timeout=10).get("attachments"), expected)
            time.sleep(2.1)  # until the server forgets this frame

    def test_deleting_a_session_deletes_only_its_attachments(self):
        self.add_files(f"[image]({self.upload()})")
        worktree = self.attachments.with_name("worktree")
        worktree.mkdir()
        with patch.object(local_sessions, "is_running", return_value=False):
            yolodesk_agent.delete_recent_session({"runtime": "claude", "session_id": SESSION})
        self.assertFalse(self.attachments.exists())
        self.assertTrue(worktree.exists())

    def test_a_failed_fetch_tells_that_the_message_was_not_sent(self):
        self.report()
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
            return "1 @1 %1 0 100 40 manual 0 main\n" if "#{window_id}" in args[4] else "100 40 0\n"

        def send(text, add_files):
            with (patch.object(yolodesk_agent.PreviewWindowSizes, "renew", return_value=False),
                  patch.object(yolodesk_agent, "active_tmux_target", return_value="%1"),
                  patch.object(yolodesk_agent, "preview_tmux", side_effect=tmux),
                  patch.object(yolodesk_agent.time, "sleep"),
                  patch.object(local_sessions, "session_id_at_pane", return_value=SESSION),
                  patch.object(yolodesk_agent, "send_tmux_text") as typed):
                try:
                    yolodesk_agent.capture_tmux_pane(PANE, yolodesk_agent.PreviewWindowSizes(), text=text,
                                                     expected_target=PANE, add_files=add_files)
                except yolodesk_agent.FileError:
                    pass
            return [call.args[1] for call in typed.call_args_list]

        image_id = self.upload()
        path = self.attachments / "x.png"
        # The limit is for what the user typed, not for the paths.
        text = "x" * 1000 + f"[image]({image_id})"
        self.assertEqual(send(text, self.add_files), ["x" * 1000 + f"[image]({path})"])
        self.assertEqual(send("[image](0123456789)", self.add_files), [])

    def test_first_prompts_get_the_path(self):
        text = "x" * 7980 + f"[image]({self.upload()})"
        jobs = ({"action": "start", "metadata": {"project": "Demo"}}, {"action": "resume", "session_id": SESSION})
        for job in jobs:
            with (self.subTest(job["action"]),
                  patch.object(yolodesk_agent, "runtime_executable", return_value="/bin/claude"),
                  patch.object(yolodesk_agent, "trust_session_directory"),
                  patch.object(yolodesk_agent.subprocess, "run"),
                  patch.object(local_sessions, "is_running", return_value=False),
                  patch.object(local_sessions, "collect",
                               return_value=[{"runtime": "claude", "session_id": SESSION, "cwd": "~"}]),
                  patch.object(yolodesk_agent.uuid, "uuid4", return_value=SESSION),
                  patch.object(yolodesk_agent, "preview_tmux", return_value="1:%2\n") as tmux):
                yolodesk_agent.launch_session(
                    {"id": "a" * 32, "runtime": "claude", "prompt": text, **job}, self.add_files)
                payload = yolodesk_agent.base64.urlsafe_b64decode(tmux.call_args.args[-1])
                self.assertIn(f"[image]({self.attachments / 'x.png'})", json.loads(payload)[1][-1])
                self.assertEqual((self.attachments / "x.png").read_bytes(), PNG)


if __name__ == "__main__":
    unittest.main()
