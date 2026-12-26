import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

with patch.object(sys, "path", [str(ROOT), *sys.path]):
    import vm_manager


class CreateRepoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vm = vm_manager.ManagedVM(
            "default", data_dir=base / "data", runtime_dir=base / "run",
            guest_agent_dir=base / "agent", internal_port=0,
        )
        self.vm._state = "ready"
        self.vm._ssh_port = 2222
        self.commands = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_remote(self, stdout=b"me/demo\n", fail=None):
        def run(command, **kwargs):
            self.commands.append(command)
            if fail and fail in command:
                raise subprocess.CalledProcessError(1, command, b"", b"GraphQL: Name already exists on this account\n")
            return subprocess.CompletedProcess(command, 0, stdout, b"")
        return run

    def test_creates_private_repo_with_readme_and_adds_it_to_list(self):
        self.vm.save_repos(["me/other"])
        with patch.object(self.vm, "_remote", side_effect=self.fake_remote()):
            self.assertEqual(self.vm.create_repo(" me/demo "), "me/demo")
        self.assertIn("gh repo create me/demo --private --add-readme", self.commands[0])
        self.assertEqual(self.vm.get_repos(), ["me/other", "me/demo"])

    def test_rejects_invalid_names_without_calling_gh(self):
        with patch.object(self.vm, "_remote", side_effect=self.fake_remote()):
            for bad in ("", "demo", "me/", "a b", "a/b/c", "x;rm -rf ~", "me/..", "me/.", 42):
                with self.assertRaises(ValueError):
                    self.vm.create_repo(bad)
        self.assertEqual(self.commands, [])

    def test_reports_gh_error_and_leaves_list_unchanged(self):
        with patch.object(self.vm, "_remote", side_effect=self.fake_remote(fail="repo create")):
            with self.assertRaisesRegex(ValueError, "Name already exists"):
                self.vm.create_repo("me/demo")
        self.assertEqual(self.vm.get_repos(), [])

    def test_requires_ready_vm(self):
        self.vm._state = "stopped"
        with self.assertRaises(ValueError):
            self.vm.create_repo("me/demo")


class FirstUseSetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vm = vm_manager.ManagedVM(
            "default", data_dir=base / "data", runtime_dir=base / "run",
            guest_agent_dir=base / "agent", internal_port=0,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_ram_and_agent_selection_are_saved_and_applied(self):
        self.vm._save_first_use_options(8, ["copilot", "claude"])
        config = vm_manager.parse_vm_config(self.vm.get_config_toml())
        self.assertEqual(config["resources"]["ram_gb"], 8)
        self.assertEqual(
            [step["name"] for step in self.vm._selected_boot_steps(config["boot"]["steps"])],
            ["copilot", "claude-code"],
        )

    def test_default_agent_steps_remain_when_no_first_use_options_exist(self):
        config = vm_manager.parse_vm_config(self.vm.get_config_toml())
        self.assertEqual(
            self.vm._selected_boot_steps(config["boot"]["steps"]),
            config["boot"]["steps"],
        )

    def test_invalid_first_use_options_do_not_change_vm_config(self):
        original = self.vm.get_config_toml()
        for ram_gb, agents in (
            (0, ["copilot"]),
            (33, ["copilot"]),
            (True, ["copilot"]),
            (6, ["unknown"]),
            (6, ["copilot", "copilot"]),
        ):
            with self.subTest(ram_gb=ram_gb, agents=agents), self.assertRaises(ValueError):
                self.vm._save_first_use_options(ram_gb, agents)
            self.assertEqual(self.vm.get_config_toml(), original)
            self.assertFalse(self.vm.setup_options_path.exists())

    def test_onboarding_completion_is_persisted_in_vm_state(self):
        self.vm.images_dir.mkdir(parents=True, exist_ok=True)
        self.vm.base_image_path().touch()
        self.vm._state = "ready"

        self.vm.set_onboarding_state("complete")

        self.assertEqual(self.vm.status()["onboarding_state"], "complete")
        self.vm.base_image_path().unlink()
        self.assertEqual(self.vm.status()["onboarding_state"], "active")

    def test_onboarding_completion_requires_ready_vm(self):
        with self.assertRaisesRegex(ValueError, "VM must be ready"):
            self.vm.set_onboarding_state("complete")

    def test_first_use_build_enables_autostart_by_default(self):
        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        original_exists = vm_manager.Path.exists

        def exists(path):
            return True if path == Path("/dev/kvm") else original_exists(path)

        with (
            patch.object(vm_manager.Path, "exists", exists),
            patch.object(vm_manager, "build_base_image"),
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
        ):
            self.vm.build_base(ram_gb=8, install_agents=[])

        self.assertTrue(self.vm.get_autostart())

    def test_build_can_start_vm_when_image_is_ready(self):
        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        with (
            patch.object(vm_manager.Path, "exists", return_value=True),
            patch.object(vm_manager, "build_base_image"),
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
            patch.object(self.vm, "start") as start_vm,
        ):
            self.vm.build_base(start_after_build=True)

        start_vm.assert_called_once_with(after_build=True)
        self.assertEqual(self.vm.status()["onboarding_state"], "active")


class HostGitHubAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vm = vm_manager.ManagedVM(
            "default", data_dir=base / "data", runtime_dir=base / "run",
            guest_agent_dir=base / "agent", internal_port=0,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_saves_host_gh_login_to_private_per_vm_vault(self):
        with tempfile.TemporaryDirectory() as config_dir:
            hosts = Path(config_dir) / "hosts.yml"
            hosts.write_text("github.com:\n    user: octo\n    oauth_token: ghp_private\n")
            self.vm.save_host_github_credentials(Path(config_dir))

        self.assertTrue(self.vm.has_saved_github_auth())
        self.assertEqual(self.vm.auth_vault_path.stat().st_mode & 0o777, 0o600)
        vault = json.loads(self.vm.auth_vault_path.read_text())
        encoded = vault["files"][".config/gh/hosts.yml"]
        self.assertIn(b"ghp_private", base64.b64decode(encoded))
        status = self.vm.status()
        self.assertTrue(status["github_auth_saved"])
        self.assertNotIn("ghp_private", json.dumps(status))
        with patch.object(self.vm, "_remote") as remote:
            self.vm.restore_agent_credentials()
        restore_payload = json.loads(remote.call_args.kwargs["input_data"])
        self.assertEqual(restore_payload["files"][".config/gh/hosts.yml"], encoded)

    def test_rejects_host_login_without_a_github_token(self):
        with tempfile.TemporaryDirectory() as config_dir:
            (Path(config_dir) / "hosts.yml").write_text("github.com:\n    user: octo\n")
            with self.assertRaisesRegex(ValueError, "did not save authenticated"):
                self.vm.save_host_github_credentials(Path(config_dir))
        self.assertFalse(self.vm.auth_vault_path.exists())

    def test_host_login_must_be_started_before_the_vm_boots(self):
        self.vm._state = "ready"
        with self.assertRaisesRegex(ValueError, "before the VM boots"):
            self.vm.start_login("gh", host_gh=True)


class AuthStatusTests(unittest.TestCase):
    def test_gh_login_and_agy_email_are_parsed_from_auth_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vm = vm_manager.ManagedVM(
                "default", data_dir=base / "data", runtime_dir=base / "run",
                guest_agent_dir=base / "agent", internal_port=0,
            )
            vm._state = "ready"
            vm._ssh_port = 2222
            captured = {}

            def run(command, **kwargs):
                captured["probe"] = command
                return subprocess.CompletedProcess(command, 0, b"{}", b"")

            with patch.object(vm, "_remote", side_effect=run):
                vm.auth_status()
        probe = captured["probe"]
        code = probe[len("python3 -c "):]
        import shlex
        code = shlex.split(code)[0]
        gh_code = code[code.index("import re\n"):code.index("p_cl = ")]
        off = {"authenticated": False, "detail": "Not logged in"}
        for returncode, text, expected in (
            (0, "github.com\n  ✓ Logged in to github.com account flynn-x (keyring)",
             {"authenticated": True, "detail": "flynn-x", "login": "flynn-x"}),
            (0, "✓ Logged in to github.com as octo (oauth_token)",
             {"authenticated": True, "detail": "octo", "login": "octo"}),
            # gh 2.46 with a revoked token
            (0, "github.com\n  X Failed to log in to github.com account flynn-x (/home/flynn/.config/gh/hosts.yml)\n"
                "  - Active account: true\n  - The token in /home/flynn/.config/gh/hosts.yml is invalid.", off),
            (1, "You are not logged into any GitHub hosts. To log in, run: gh auth login", off),
            (0, "", off),
        ):
            ns = {"p": subprocess.CompletedProcess([], returncode), "gh_txt": text, "out": {}}
            exec(gh_code, ns)
            self.assertEqual(ns["out"]["gh"], expected)

        agy_code = code[code.index("agy_dir = "):code.index("p_cx = ")]
        with tempfile.TemporaryDirectory() as home:
            agy_dir = Path(home) / ".gemini" / "antigravity-cli"
            agy_dir.mkdir(parents=True)
            token = agy_dir / "antigravity-oauth-token"
            for content, detail in (
                (None, "Not logged in"),
                ('{"id_token_email": "me@example.com"}', "me@example.com"),
                ('{"token": {}}', "Credentials found"),
                ("not json", "Credentials found"),
            ):
                if content is not None:
                    token.write_text(content)
                ns = {"json": json, "Path": Path, "out": {}}
                with patch.object(Path, "home", return_value=Path(home)):
                    exec(agy_code, ns)
                self.assertEqual(ns["out"]["agy"], {"authenticated": content is not None, "detail": detail})


class HostRamUsageTests(unittest.TestCase):
    def _make_vm(self, base: Path) -> vm_manager.ManagedVM:
        return vm_manager.ManagedVM(
            "default", data_dir=base / "data", runtime_dir=base / "run",
            guest_agent_dir=base / "agent", internal_port=0,
        )

    def _patch_meminfo(self, text: str | Exception):
        orig_read_text = vm_manager.Path.read_text

        def fake_read_text(path_self: Path, *args, **kwargs) -> str:
            if path_self == Path("/proc/meminfo"):
                if isinstance(text, Exception):
                    raise text
                return text
            return orig_read_text(path_self, *args, **kwargs)

        return patch.object(vm_manager.Path, "read_text", autospec=True, side_effect=fake_read_text)

    def test_parses_meminfo_with_memavailable_and_exposes_in_status(self):
        meminfo = (
            "MemTotal:       33554432 kB\n"
            "MemFree:         2097152 kB\n"
            "MemAvailable:   25165824 kB\n"
            "HugePages_Total:       0\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            vm = self._make_vm(Path(tmp))
            with self._patch_meminfo(meminfo):
                ram = vm._host_ram_usage()
                self.assertIsNotNone(ram)
                self.assertAlmostEqual(ram["total_gb"], 32.0)
                self.assertAlmostEqual(ram["free_gb"], 24.0)
                self.assertAlmostEqual(ram["used_gb"], 8.0)
                self.assertAlmostEqual(ram["pct"], 25.0)
                st = vm.status()
                self.assertEqual(st["host_ram"], ram)

    def test_falls_back_to_memfree_when_memavailable_missing(self):
        meminfo = (
            "MemTotal:       16777216 kB\n"
            "MemFree:         4194304 kB\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            vm = self._make_vm(Path(tmp))
            with self._patch_meminfo(meminfo):
                ram = vm._host_ram_usage()
                self.assertIsNotNone(ram)
                self.assertAlmostEqual(ram["total_gb"], 16.0)
                self.assertAlmostEqual(ram["free_gb"], 4.0)
                self.assertAlmostEqual(ram["used_gb"], 12.0)
                self.assertAlmostEqual(ram["pct"], 75.0)

    def test_returns_none_on_oserror_or_missing_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            vm = self._make_vm(Path(tmp))
            with self._patch_meminfo(OSError("no /proc")):
                self.assertIsNone(vm._host_ram_usage())
            with self._patch_meminfo("MemFree: 1024 kB\n"):
                self.assertIsNone(vm._host_ram_usage())


STATE_MISMATCH = (
    "HTTP/1.1 400 Bad Request\r\nContent-Type: text/html\r\n\r\n"
    "<html><head><title>Authentication failed</title></head><body><main>"
    "<div class=\"logo\"><svg></svg></div><h1>Authentication failed</h1>\n"
    "<p>OAuth state mismatch</p></main></body></html>"
)
CALLBACK_URL = "http://127.0.0.1:1455/auth/callback?code=x&state=y"


class LoginSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vm = vm_manager.ManagedVM(
            "default", data_dir=base / "data", runtime_dir=base / "run",
            guest_agent_dir=base / "agent", internal_port=0,
        )
        self.vm._state = "ready"
        self.vm._ssh_port = 2222
        self.session = vm_manager.LoginSession(self.vm, "codex")
        self.session._state = "waiting_user"
        self.sent = []
        self.session.send_raw = self.sent.append

    def tearDown(self):
        self.tmp.cleanup()

    def submit_with(self, returncode, stdout, stderr=""):
        done = subprocess.CompletedProcess([], returncode, stdout, stderr)
        with patch.object(vm_manager.subprocess, "run", return_value=done):
            return self.session.submit(CALLBACK_URL)

    def test_callback_result_reads_status_and_cli_message(self):
        res = vm_manager._callback_result(0, STATE_MISMATCH, "")
        self.assertEqual((res["ok"], res["reachable"], res["status"]), (False, True, 400))
        self.assertEqual(res["message"], "Authentication failed: OAuth state mismatch")
        ok = vm_manager._callback_result(0, "HTTP/1.1 200 OK\r\n\r\n<p>Signed in</p>", "")
        self.assertTrue(ok["ok"])
        down = vm_manager._callback_result(7, "", "curl: (7) Failed to connect to 127.0.0.1 port 1455\n")
        self.assertEqual((down["ok"], down["reachable"]), (False, False))
        self.assertIn("Failed to connect", down["message"])

    def test_host_github_login_uses_isolated_config_and_device_flow(self):
        session = vm_manager.LoginSession(self.vm, "gh", host_gh=True)
        with patch.object(vm_manager.subprocess, "Popen") as popen, \
                patch.object(vm_manager.threading, "Thread"):
            session.start()
        cmd = popen.call_args.args[0]
        env = popen.call_args.kwargs["env"]
        self.assertEqual(cmd, [
            "gh", "auth", "login", "--hostname", "github.com",
            "--git-protocol", "https", "--web", "--insecure-storage",
        ])
        self.assertTrue(env["GH_CONFIG_DIR"].startswith(str(self.vm.secrets_dir)))
        self.assertEqual(env["BROWSER"], "echo")
        self.assertEqual(env["NO_BROWSER"], "1")
        session._cleanup_process()

    def test_guest_github_login_uses_file_credential_storage(self):
        command = self.vm.ssh_pty_command("gh", wide_login=True)

        self.assertIn("gh auth login -h github.com -p https -w --insecure-storage", command[-1])

    def test_host_github_login_skips_git_credential_helper_prompt(self):
        session = vm_manager.LoginSession(self.vm, "gh", host_gh=True)
        session.send_raw = self.sent.append

        session._handle_line("> Set up gh as your Git credential helper (recommended)")
        session._handle_line("Continue without it (you manage Git credentials yourself)")

        self.assertEqual(self.sent, ["\x1b[B\r"])

    def test_host_github_login_syncs_saved_credentials_to_running_vm(self):
        session = vm_manager.LoginSession(self.vm, "gh", host_gh=True)
        with tempfile.TemporaryDirectory(dir=self.vm.secrets_dir) as config_dir:
            Path(config_dir, "hosts.yml").write_text(
                "github.com:\n    user: octo\n    oauth_token: ghp_private\n"
            )
            session._host_gh_config_dir = Path(config_dir)
            with (
                patch.object(self.vm, "restore_agent_credentials") as restore,
                patch.object(self.vm, "setup_gh_git") as setup_git,
                patch.object(self.vm, "sync_copilot_login", return_value=None) as copilot,
                patch.object(self.vm, "fill_git_identity") as fill_identity,
            ):
                session._finish_login()

        restore.assert_called_once_with()
        setup_git.assert_called_once_with()
        copilot.assert_called_once_with()
        fill_identity.assert_called_once_with()
        self.assertIn("GitHub credentials saved for the VM.", session.status()["logs"])

    def test_rejected_callback_is_shown_as_error_and_not_pasted(self):
        res = self.submit_with(0, STATE_MISMATCH)
        self.assertFalse(res["ok"])
        self.assertEqual(self.sent, [])
        status = self.session.status()
        self.assertTrue(status["active"])
        self.assertIn("OAuth state mismatch", status["error"])
        self.assertIn("different login attempt", status["error"])

    def test_unreachable_callback_is_shown_as_error(self):
        res = self.submit_with(7, "", "curl: (7) Failed to connect\n")
        self.assertFalse(res["ok"])
        self.assertEqual(self.sent, [])
        self.assertIn("Callback not delivered", self.session.status()["error"])

    def test_accepted_callback_clears_previous_error(self):
        self.submit_with(0, STATE_MISMATCH)
        self.submit_with(0, "HTTP/1.1 200 OK\r\n\r\n<p>Signed in</p>")
        self.assertIsNone(self.session.status()["error"])

    def test_login_times_out_and_stops(self):
        self.session._started_at -= vm_manager.LOGIN_TIMEOUT_SECONDS + 1
        with patch.object(vm_manager.time, "sleep"), \
                patch.object(self.session, "_cleanup_process") as cleanup:
            self.session._auth_watch_loop()
        status = self.session.status()
        self.assertEqual((status["state"], status["active"]), ("failed", False))
        self.assertIn("timed out", status["error"])
        cleanup.assert_called_once()

    def watch(self, *statuses):
        """Run the watcher over these auth checks, then cancel; returns the final state."""
        checks = iter(statuses)

        def auth_status():
            return {"codex": next(checks)}

        def sleep(_seconds, rounds=iter(range(len(statuses) + 1))):
            if next(rounds) == len(statuses):
                self.session.cancel()

        with patch.object(vm_manager.time, "sleep", sleep), \
                patch.object(self.vm, "auth_status", side_effect=auth_status), \
                patch.object(self.session, "_finish_login"):
            self.session._auth_watch_loop()
        return self.session.status()["state"]

    def test_watcher_ends_a_first_login_once_credentials_appear(self):
        self.assertEqual(self.watch({"authenticated": False, "detail": "Check failed: x"},
                                    {"authenticated": False}, {"authenticated": True}), "success")

    def test_watcher_leaves_a_repeated_login_to_the_cli(self):
        self.assertEqual(self.watch({"authenticated": True}, {"authenticated": True}), "cancelled")

    def test_failed_repeated_login_is_not_reported_as_success(self):
        self.session._was_authenticated = True
        self.session._proc = subprocess.Popen(["false"])
        with patch.object(self.vm, "auth_status", return_value={"codex": {"authenticated": True}}):
            self.session._reader_loop()
        self.assertEqual(self.session.status()["state"], "failed")

    def fill_identity(self, stdout):
        calls = []

        def remote(command, *, input_data=None, timeout=120):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout if "gh api user" in command else b"", b"")

        with patch.object(self.vm, "_remote", side_effect=remote):
            self.vm.fill_git_identity()
        return self.vm.get_git_config(), calls

    def test_git_identity_defaults_to_github_name_and_noreply_address(self):
        noreply = "42+octo@users.noreply.github.com"
        config, _ = self.fill_identity(b'{"login": "octo", "id": 42, "name": null, "email": null}')
        self.assertEqual(config, {"name": "octo", "email": noreply})
        self.vm.git_config_path.write_text('{"name": "Mine", "email": ""}')
        config, _ = self.fill_identity(b'{"login": "octo", "id": 42, "name": "Octo Cat"}')
        self.assertEqual(config, {"name": "Mine", "email": noreply})
        # Complete: GitHub is not asked.
        self.assertEqual(self.fill_identity(b"{}"), (config, []))

    def test_git_identity_stays_unset_without_github(self):
        for stdout in (b"", b"not json", b'{"message": "Bad credentials"}'):
            config, _ = self.fill_identity(stdout)
            self.assertEqual(config, {"name": "", "email": ""})

    def test_failed_login_shows_cli_error_instead_of_exit_code(self):
        for line in [
            "Exchanging authorization code for tokens...",
            "Failed to log in to OpenAI: OpenAI OAuth token request failed (400): {",
            '  "error": "invalid_grant"',
            "}",
            "Connection to 127.0.0.1 closed.",
        ]:
            self.session._handle_line(line + "\r")
        proc = subprocess.Popen(["false"])
        self.session._proc = proc
        self.session._master_fd = None
        with patch.object(self.vm, "auth_status", return_value={"codex": {"authenticated": False}}):
            self.session._reader_loop()
        status = self.session.status()
        self.assertEqual(status["state"], "failed")
        self.assertEqual(
            status["error"],
            'Failed to log in to OpenAI: OpenAI OAuth token request failed (400): { "error": "invalid_grant" }',
        )


if __name__ == "__main__":
    unittest.main()
