import base64
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT.parent / "yolodesk-agent"

with patch.object(sys, "path", [str(AGENT), str(ROOT), *sys.path]):
    import copilot_aap_hook
    from yolodesk_server.common import SESSION_RUNTIMES
    from yolodesk_server.tools import canonical_tool
    import yolodesk_agent
    import local_sessions
    import vm_manager

SESSION_ID = "0cb916db-26aa-40f2-86b5-1ba81b225fd2"
# Copilot CLI writes these lines above the JSON in config.json.
CONFIG_HEADER = "// User settings belong in settings.json.\n// This file is managed automatically.\n"


def write_session(root, identifier=SESSION_ID, *, workspace=None, events=()):
    directory = root / "session-state" / identifier
    directory.mkdir(parents=True)
    if workspace is not None:
        (directory / "workspace.yaml").write_text(workspace, encoding="utf-8")
    with (directory / "events.jsonl").open("w", encoding="utf-8") as stream:
        for event in events:
            stream.write(json.dumps(event) + "\n")
    return directory


class CopilotSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name) / "copilot"
        self.state = Path(self.tmp.name) / "state"
        workspaces = patch.object(local_sessions, "WORKSPACE_ROOT", Path(self.tmp.name) / "yolo")
        workspaces.start()
        self.addCleanup(workspaces.stop)
        env = patch.dict(os.environ, {"COPILOT_HOME": str(self.root), "XDG_STATE_HOME": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        local_sessions.copilot_session.cache_clear()

    def tearDown(self):
        self.tmp.cleanup()

    def test_reader_takes_title_from_workspace_and_activity_from_events(self):
        write_session(self.root, workspace="id: x\ncwd: /srv/app\nsummary: 'Fix the login bug'\n", events=[
            {"type": "session.start", "data": {"context": {"cwd": "/ignored"}}},
            {"type": "user.message", "data": {"content": "please fix login"}},
            {"type": "assistant.turn_end", "data": {}},
        ])
        rows = local_sessions.copilot(self.root)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["runtime"], row["session_id"], row["cwd"], row["name"]),
                         ("copilot", SESSION_ID, "/srv/app", "Fix the login bug"))
        # Closed sessions report no activity.
        self.assertNotIn("activity", row)
        self.assertEqual(local_sessions.copilot_session(
            self.root / "session-state" / SESSION_ID, 1, 10)["activity"], "ready")

    def test_reader_falls_back_to_first_prompt_and_skips_empty_and_review_sessions(self):
        write_session(self.root, events=[
            {"type": "session.start", "data": {"context": {"cwd": "/srv/app"}}},
            {"type": "user.message", "data": {"content": "Add   a test\nfor parsing"}},
        ])
        write_session(self.root, "11111111-1111-4111-8111-111111111111")  # no messages
        write_session(self.root, "22222222-2222-4222-8222-222222222222",
                      workspace="cwd: /tmp/yolodesk-review-abc\nsummary: review\n")
        rows = local_sessions.copilot(self.root)
        self.assertEqual([(r["session_id"], r["name"], r["cwd"]) for r in rows],
                         [(SESSION_ID, "Add a test for parsing", "/srv/app")])

    def test_active_pane_is_found_from_open_session_files_or_command_line(self):
        directory = write_session(self.root, events=[{"type": "user.message", "data": {"content": "hi"}}])
        pane = local_sessions.Pane("1:%3", 4242)
        with patch.object(local_sessions, "open_paths", return_value=[directory / "events.jsonl"]):
            self.assertEqual(local_sessions.copilot_live_id(self.root, pane), SESSION_ID)
        cmdline = b"\0".join([b"copilot", b"--allow-all", f"--resume={SESSION_ID.upper()}".encode(), b""])
        with (
            patch.object(local_sessions, "open_paths", return_value=[]),
            patch.object(Path, "read_bytes", return_value=cmdline),
        ):
            self.assertEqual(local_sessions.copilot_live_id(self.root, pane), SESSION_ID)
        with (
            patch.object(local_sessions, "open_paths", return_value=[]),
            patch.object(local_sessions, "pane_waiting_for_approval", return_value=False),
            patch.object(local_sessions, "copilot_cmdline_id", return_value=SESSION_ID),
        ):
            rows = local_sessions.copilot(self.root, [pane])
        self.assertEqual((rows[0]["tmux_pane"], rows[0]["activity"]), ("1:%3", "working"))

    def test_find_session_runtimes_and_cleanup_remove_a_hidden_session_directory(self):
        directory = write_session(self.root, events=[{"type": "user.message", "data": {"content": "hi"}}])
        found = local_sessions.find_session_runtimes([SESSION_ID])
        self.assertEqual(found["copilot"], {SESSION_ID: directory})
        meta = local_sessions.session_metadata_path(SESSION_ID)
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({"hidden": True}))
        with patch.object(local_sessions, "is_running", return_value=False):
            yolodesk_agent.cleanup_hidden_sessions()
        self.assertFalse(directory.exists())
        self.assertFalse(meta.exists())

    def test_trust_adds_folder_once_and_respects_trusted_parents(self):
        config = self.root / "config.json"
        self.root.mkdir(parents=True)
        config.write_text(json.dumps({"loggedInUsers": [{"login": "me"}], "trustedFolders": ["/srv"]}))
        yolodesk_agent.trust_session_directory("copilot", "/srv/app")
        self.assertEqual(json.loads(config.read_text())["trustedFolders"], ["/srv"])
        yolodesk_agent.trust_session_directory("copilot", "/opt")
        data = json.loads(config.read_text())
        self.assertEqual(data["trustedFolders"], ["/srv", "/opt"])
        self.assertEqual(data["loggedInUsers"], [{"login": "me"}])

    def test_trust_reads_and_keeps_the_comment_header(self):
        config = self.root / "config.json"
        self.root.mkdir(parents=True)
        config.write_text(CONFIG_HEADER + json.dumps({"host": "https://github.com", "trustedFolders": ["/srv"]}))
        yolodesk_agent.trust_session_directory("copilot", "/opt")
        text = config.read_text()
        self.assertTrue(text.startswith(CONFIG_HEADER))
        self.assertEqual(json.loads(text[len(CONFIG_HEADER):]),
                         {"host": "https://github.com", "trustedFolders": ["/srv", "/opt"]})

    def launch(self, job, launched):
        def fake_tmux(*args):
            launched.append(args)
            return "123:%7\n"

        with (
            patch.object(yolodesk_agent.local_sessions, "collect", return_value=[
                {"runtime": "copilot", "session_id": SESSION_ID, "name": "x"},
            ]),
            patch.object(yolodesk_agent.local_sessions, "is_running", return_value=False),
            patch.object(yolodesk_agent.shutil, "which", return_value="/usr/bin/copilot"),
            patch.object(yolodesk_agent, "trust_session_directory"),
            patch.object(yolodesk_agent.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
            patch.object(yolodesk_agent, "preview_tmux", side_effect=fake_tmux),
            patch.object(yolodesk_agent.uuid, "uuid4",
                         return_value=uuid.UUID("11111111-1111-4111-8111-111111111111")),
        ):
            yolodesk_agent.launch_session(job)
        return json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())[1]

    def test_launch_start_and_resume_arguments(self):
        launched = []
        # Without Yolodesk's hook installed, copilot keeps asking for each tool itself.
        argv = self.launch({"id": "a" * 32, "action": "start", "runtime": "copilot", "prompt": "Fix it"}, launched)
        self.assertEqual(argv, ["/usr/bin/copilot", "--session-id", "11111111-1111-4111-8111-111111111111",
                                "--interactive=Fix it"])
        hooks = self.root / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "yolodesk-aap.json").write_text("{}")
        argv = self.launch({"id": "b" * 32, "action": "start", "runtime": "copilot", "prompt": "",
                            "metadata": {"project_name": "demo"}}, launched)
        meta_path = local_sessions.session_metadata_path("11111111-1111-4111-8111-111111111111")
        self.assertEqual(argv, ["/usr/bin/copilot", "--allow-all", "--session-id",
                                "11111111-1111-4111-8111-111111111111",
                                f'--interactive={{"project_name": "demo", "workspace": "{meta_path.parent}"}}\n\n'
                                f"Session metadata file: {meta_path}\n\n"
                                + yolodesk_agent.workspace_instructions(meta_path.parent)])
        argv = self.launch({"id": "c" * 32, "action": "resume", "runtime": "copilot",
                            "session_id": SESSION_ID}, launched)
        self.assertEqual(argv, ["/usr/bin/copilot", "--allow-all", f"--resume={SESSION_ID}"])
        # A closed session's view reopens it with the message typed into it.
        argv = self.launch({"id": "d" * 32, "action": "resume", "runtime": "copilot",
                            "session_id": SESSION_ID, "prompt": "Go on"}, launched)
        self.assertEqual(argv, ["/usr/bin/copilot", "--allow-all", f"--resume={SESSION_ID}",
                                "--interactive=Go on"])


class FakeYolodesk:
    """Records AAP calls and answers them from a script of records."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, token, body, key, timeout):
        self.calls.append((method, url, body, key))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class CopilotHookTests(unittest.TestCase):
    EVENT = {"sessionId": SESSION_ID, "cwd": "/srv/app", "toolName": "bash",
             "toolArgs": json.dumps({"command": "git status", "description": "check"})}

    def decide(self, responses, event=None):
        fake = FakeYolodesk(responses)
        clock = iter(range(0, 10**9, 1))
        result = copilot_aap_hook.decide(event or self.EVENT, "http://127.0.0.1:1/api/aap", "tok",
                                         now=lambda: next(clock), sleep=lambda s: None, http=fake)
        return result, fake.calls

    def test_approval_is_awaited_then_consumed(self):
        (decision, reason), calls = self.decide([
            {"id": "r1", "status": "pending"},
            {"id": "r1", "status": "pending"},
            {"id": "r1", "status": "approved", "decision": {"status": "approved", "note": "rule: git"}},
            {"id": "r1", "status": "approved"},
        ])
        self.assertEqual((decision, reason), ("allow", "rule: git"))
        method, url, body, key = calls[0]
        self.assertEqual((method, url), ("POST", "http://127.0.0.1:1/api/aap/v1/requests"))
        self.assertEqual(body["tool"], "bash")
        self.assertEqual(body["arguments"], {"command": "git status", "description": "check"})
        self.assertEqual(body["context"], {"runtime": "copilot", "session_id": SESSION_ID, "cwd": "/srv/app"})
        self.assertTrue(key)
        self.assertEqual(calls[1][1], "http://127.0.0.1:1/api/aap/v1/requests/r1?wait=30s")
        self.assertEqual(calls[-1][:2], ("POST", "http://127.0.0.1:1/api/aap/v1/requests/r1/consume"))
        self.assertNotEqual(calls[-1][3], key)

    def model_for(self, events, **extra):
        with TemporaryDirectory() as home:
            write_session(Path(home), events=events)
            with patch.dict(os.environ, {"COPILOT_HOME": home}):
                _, calls = self.decide([{"id": "r1", "status": "denied"}], event={**self.EVENT, **extra})
        return calls[0][2]["context"].get("model")

    def test_model_comes_from_the_message_that_made_the_call(self):
        def message(model, *calls, **top):
            return {"type": "assistant.message", **top,
                    "data": {"model": model, "toolRequests": [{"toolCallId": c} for c in calls]}}

        events = [
            {"type": "session.auto_mode_resolved", "data": {"chosenModel": "gpt-6-luna"}},
            message("mai-code-2-flash", "c1"),
            message("claude-haiku-5-5", "c2", agentId="sub"),
            message("gpt-6-luna", "c3"),
        ]
        self.assertEqual(self.model_for(events, toolCallId="c1"), "mai-code-2-flash")
        self.assertEqual(self.model_for(events, toolCallId="c2", agentId="sub"), "claude-haiku-5-5")
        # Call not logged: the session's latest model, but no guess for a subagent.
        self.assertEqual(self.model_for(events[:3], toolCallId="c9"), "mai-code-2-flash")
        self.assertEqual(self.model_for(events[:1]), "gpt-6-luna")
        self.assertIsNone(self.model_for(events, toolCallId="c9", agentId="sub"))

    def test_unreadable_log_only_omits_the_model(self):
        self.assertIsNone(self.model_for([[], {"type": "assistant.message", "data": None},
                                          {"type": "assistant.message", "data": {"model": "../x y"}}]))
        self.assertIsNone(self.model_for([], sessionId="../../etc"))

    def test_denial_and_unreachable_yolodesk(self):
        (decision, reason), calls = self.decide([
            {"id": "r1", "status": "denied", "decision": {"status": "denied", "note": "Rule: no push"}},
        ])
        self.assertEqual((decision, reason), ("deny", "Rule: no push"))
        self.assertEqual(len(calls), 1)
        # A restart in the middle is retried; the request survives it.
        (decision, _), calls = self.decide([
            OSError("connection refused"),
            {"id": "r1", "status": "approved"},
            {"id": "r1", "status": "approved"},
        ])
        self.assertEqual(decision, "allow")
        self.assertEqual(calls[0][3], calls[1][3])  # same idempotency key

    def test_claude_code_field_names_are_accepted(self):
        (decision, _), calls = self.decide([{"id": "r1", "status": "denied"}], event={
            "session_id": SESSION_ID, "tool_name": "view", "tool_input": {"path": "/etc/passwd"},
        })
        self.assertEqual(decision, "deny")
        self.assertEqual((calls[0][2]["tool"], calls[0][2]["arguments"]), ("view", {"path": "/etc/passwd"}))

    def test_main_fails_closed(self):
        out = io.StringIO()
        with patch.object(copilot_aap_hook, "config_path", return_value=Path("/nonexistent/copilot-aap.json")):
            copilot_aap_hook.main(io.StringIO(json.dumps(self.EVENT)), out)
        result = json.loads(out.getvalue())
        self.assertEqual(result["permissionDecision"], "deny")
        self.assertIn("fail closed", result["permissionDecisionReason"])


class CopilotYolodeskTests(unittest.TestCase):
    def test_copilot_tools_map_to_canonical_names(self):
        self.assertEqual({name: canonical_tool(name) for name in
                          ("bash", "view", "create", "edit", "glob", "grep", "rg", "task", "read_bash", "write_bash")},
                         {"bash": "run", "view": "read", "create": "write", "edit": "edit", "glob": "glob",
                          "grep": "grep", "rg": "grep", "task": "subagent", "read_bash": "manage_task",
                          "write_bash": "write_bash"})
        self.assertIn("copilot", SESSION_RUNTIMES)

    def test_vm_installs_hook_with_long_timeout_and_private_config(self):
        script = vm_manager._copilot_hook_install_py("http://127.0.0.1:8788/api/aap", "secret-token")
        with TemporaryDirectory() as home:
            subprocess.run([sys.executable, "-I", "-c", script], env={"HOME": home}, check=True)
            config = Path(home) / ".config" / "yolodesk-agent" / "copilot-aap.json"
            self.assertEqual(json.loads(config.read_text()),
                             {"base_url": "http://127.0.0.1:8788/api/aap", "instance_token": "secret-token"})
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            hook = json.loads((Path(home) / ".copilot" / "hooks" / "yolodesk-aap.json").read_text())
            entry = hook["hooks"]["preToolUse"][0]
            self.assertEqual(entry["timeoutSec"], vm_manager.COPILOT_HOOK_TIMEOUT_SECONDS)
            self.assertGreater(entry["timeoutSec"], copilot_aap_hook.APPROVAL_TIMEOUT_SECONDS)
            self.assertIn("/opt/yolodesk/agent/copilot_aap_hook.py", entry["bash"])

    def test_agent_defaults_merge_a_config_with_a_comment_header(self):
        script = vm_manager._agent_defaults_script()
        command = shlex.split(script[script.index("su - flynn -c "):])[4]
        code = shlex.split(command)[2]
        with TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            config = Path(home) / ".copilot" / "config.json"
            config.parent.mkdir()
            config.write_text(CONFIG_HEADER + json.dumps({"authTokens": {"x": "y"}, "trustedFolders": ["/srv"]}))
            for _ in range(2):  # it runs on every boot
                exec(code, {})
            text = config.read_text()
            self.assertTrue(text.startswith(CONFIG_HEADER))
            self.assertEqual(json.loads(text[len(CONFIG_HEADER):]),
                             {"authTokens": {"x": "y"}, "trustedFolders": ["/srv", home, "/tmp"]})
            settings = json.loads((config.parent / "settings.json").read_text())
            self.assertTrue(settings["storeTokenPlaintext"])

    def run_sync(self, *, gh_token, stored, login_rc=0):
        """Run the real sync command locally against fake gh and copilot; returns (error, received token)."""
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "bin"
            bin_dir.mkdir()
            (base / ".copilot").mkdir()
            (base / ".copilot" / "config.json").write_text(json.dumps({"token": stored}))
            (bin_dir / "gh").write_text(
                f"#!/bin/sh\necho {gh_token}\n" if gh_token else "#!/bin/sh\nexit 1\n")
            (bin_dir / "copilot").write_text(
                f'#!/bin/sh\n[ "$*" = "login --with-token" ] || exit 9\ncat > "$HOME/received"\n'
                f"echo 'bad token' >&2\nexit {login_rc}\n")
            for tool in bin_dir.iterdir():
                tool.chmod(0o755)
            vm = vm_manager.ManagedVM("default", data_dir=base / "data", runtime_dir=base / "run",
                                      guest_agent_dir=base / "agent", internal_port=0)
            vm._ssh_port = 2222

            def remote(command, *, input_data=None, timeout=120):
                self.assertIn("/opt/yolodesk/bin", command)
                return subprocess.run(["bash", "-c", command.replace("/opt/yolodesk/bin", str(bin_dir))],
                                      env={"HOME": tmp, "PATH": "/usr/bin:/bin"}, check=True, capture_output=True)

            with patch.object(vm, "_remote", side_effect=remote):
                error = vm.sync_copilot_login()
            received = base / "received"
            return error, received.read_text().strip() if received.exists() else None

    def test_sync_signs_copilot_in_with_the_gh_token(self):
        self.assertEqual(self.run_sync(gh_token="gho_new", stored="gho_old"), (None, "gho_new"))

    def test_sync_skips_a_current_token_and_a_signed_out_gh(self):
        self.assertEqual(self.run_sync(gh_token="gho_new", stored="gho_new"), (None, None))
        self.assertEqual(self.run_sync(gh_token="", stored="gho_old"), (None, None))

    def test_sync_reports_a_failed_login(self):
        self.assertEqual(self.run_sync(gh_token="gho_new", stored="", login_rc=1), ("bad token", "gho_new"))

    def test_gh_login_signs_copilot_in_once_before_the_backup(self):
        vm = Mock()
        vm.sync_copilot_login.return_value = None
        session = vm_manager.LoginSession(vm, "gh")
        session._finish_login()
        session._finish_login()
        self.assertEqual([c[0] for c in vm.method_calls],
                         ["setup_gh_git", "sync_copilot_login", "fill_git_identity", "backup_agent_credentials"])


if __name__ == "__main__":
    unittest.main()
