import base64
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

with patch.object(sys, "path", [str(ROOT), *sys.path]):
    import vm_manager
    from yolodesk_server import websocket


@unittest.skipUnless(shutil.which("tmux") or os.environ.get("CI"), "needs tmux")
class SessionTerminalTests(unittest.TestCase):
    """The guest command of a session terminal, against a tmux server of its own."""

    def setUp(self):
        self.socket = f"yolodesk-test-{os.getpid()}"
        self.addCleanup(subprocess.run, ["tmux", "-L", self.socket, "kill-server"], capture_output=True)
        address = ("-d", "-P", "-F", "#{pid}:#{pane_id}")
        self.other = self.tmux("-f", "/dev/null", "new-session", "-s", "main", *address, "cat")
        self.pane = self.tmux("new-window", "-t", "main:", *address, "cat")

    def tmux(self, *args):
        return subprocess.check_output(["tmux", "-L", self.socket, *args], text=True, timeout=5).strip()

    def wait(self, probe):
        deadline = time.monotonic() + 10
        while not probe():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.05)

    def sessions(self):
        return self.tmux("list-sessions", "-F", "#{session_name}").splitlines()

    def open(self, pane):
        command = vm_manager._session_terminal_command(pane).replace("-L persistent", f"-L {self.socket}")
        browser, server = socket.socketpair()
        self.addCleanup(browser.close)
        self.addCleanup(server.close)
        bridge = threading.Thread(target=websocket._bridge_websocket_pty, args=(server, ["bash", "-c", command]),
                                  kwargs={"cols": 90, "rows": 20}, daemon=True)
        # Leave TMUX out: tmux refuses to nest when the tests run inside it.
        with patch.dict(os.environ):
            os.environ.pop("TMUX", None)
            bridge.start()
            self.wait(lambda: not bridge.is_alive() or any(n.startswith("web-") for n in self.sessions()))
        return browser, bridge

    def test_terminal_shows_only_its_window_and_leaves_no_session_behind(self):
        pane_id = self.pane.split(":")[1]
        self.tmux("resize-window", "-t", pane_id, "-x", "100", "-y", "300")
        browser, bridge = self.open(self.pane)
        size = lambda: self.tmux("display-message", "-p", "-t", pane_id, "#{window_width}x#{window_height}")
        self.wait(lambda: size() == "90x20")
        web = next(name for name in self.sessions() if name.startswith("web-"))
        self.assertEqual(self.tmux("list-panes", "-s", "-t", web, "-F", "#{pane_id}"), pane_id)
        # The agent recognizes the window by this list.
        self.assertIn(web, self.tmux("display-message", "-p", "-t", pane_id,
                                     "#{window_linked_sessions_list}").split(","))
        # Other clients of main stay where they were.
        self.assertEqual(self.tmux("display-message", "-p", "-t", "=main:", "#{pane_id}"), self.other.split(":")[1])

        for message in ({"type": "resize", "cols": 70, "rows": 15}, {"type": "input", "data": "zażółć"}):
            websocket._ws_send_frame(browser, json.dumps(message).encode())
        self.wait(lambda: size() == "70x15")
        self.wait(lambda: "zażółć" in self.tmux("capture-pane", "-p", "-t", pane_id))

        browser.close()
        bridge.join(timeout=10)
        self.wait(lambda: self.sessions() == ["main"])
        self.assertIn(pane_id, self.tmux("list-panes", "-s", "-t", "main", "-F", "#{pane_id}").splitlines())

    def test_terminal_closes_with_its_pane(self):
        _, bridge = self.open(self.pane)
        pane_id = self.pane.split(":")[1]
        self.wait(lambda: "web-" in self.tmux("display-message", "-p", "-t", pane_id, "#{window_linked_sessions_list}"))
        self.tmux("kill-pane", "-t", pane_id)
        bridge.join(timeout=10)
        self.assertFalse(bridge.is_alive())
        self.assertEqual(self.sessions(), ["main"])

    def test_a_pane_of_another_server_is_refused(self):
        _, bridge = self.open("1:" + self.pane.split(":")[1])
        bridge.join(timeout=10)
        self.assertFalse(bridge.is_alive())
        self.assertEqual(self.sessions(), ["main"])


class TmuxSetupTests(unittest.TestCase):
    def test_setup_configures_the_flynn_user_bus_environment(self):
        setup_script = vm_manager._tmux_setup_script()
        self.assertIn('FLYNN_RUNTIME_DIR="/run/user/$(id -u flynn)"', setup_script)
        self.assertIn("loginctl enable-linger flynn", setup_script)
        self.assertIn('set-environment -g XDG_RUNTIME_DIR "$FLYNN_RUNTIME_DIR"', setup_script)
        self.assertIn(
            'set-environment -g DBUS_SESSION_BUS_ADDRESS "unix:path=$FLYNN_RUNTIME_DIR/bus"',
            setup_script,
        )

    def test_agy_uses_the_same_token_storage_in_tmux_and_the_agent_as_over_ssh(self):
        setup_script = vm_manager._tmux_setup_script()
        conf = setup_script[setup_script.index("cat > /etc/tmux.conf"):setup_script.index("chmod 0644 /etc/tmux.conf")]
        setting = "set-environment -g AGY_CLI_FORCE_FILE_TOKEN_STORAGE 1"
        self.assertIn(setting, conf)
        # A tmux server that is already running does not read the file again.
        self.assertIn(f"tmux -L persistent {setting}", setup_script)
        self.assertIn(
            "Environment=AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1\n",
            vm_manager._agent_setup_script("default", 8788, "token"),
        )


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
            for bad in ("", "demo", "me/", "a b", "a/b/c", "x;rm -rf ~", "me/..", "me/.", "../me", "./me", 42):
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

    def run_locally(self, home):
        """Run the VM's scripts here, in `home`, with a `gh` that makes empty clones."""
        def run(command, input_data=None, **kwargs):
            self.commands.append(command)
            command = command.replace("env PATH=/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin gh repo clone", "fake_clone")
            fake = 'fake_clone() { git init -q "$2" && git -C "$2" remote add origin "https://github.com/$1.git"; }; '
            return subprocess.run(["bash", "-c", fake + command], input=input_data, capture_output=True,
                                  check=True, env={**os.environ, "HOME": str(home)})
        return run

    def test_clones_go_to_a_directory_per_owner(self):
        home = Path(self.tmp.name) / "home"
        self.vm.save_repos(["me/demo", "you/demo"])
        with (patch.object(self.vm, "_remote", side_effect=self.run_locally(home)),
              patch.object(self.vm, "setup_gh_git")):
            self.vm.sync_repos()
            items = self.vm.repos_status()["repos"]
        self.assertEqual([(item["repo"], item["state"]) for item in items],
                         [("me/demo", "cloned"), ("you/demo", "cloned")])
        self.assertTrue((home / "git/me/demo/.git").is_dir())
        self.assertTrue((home / "git/you/demo/.git").is_dir())

    def test_add_repos_keeps_saved_ones(self):
        self.vm.save_repos(["me/a"])
        self.assertEqual(self.vm.add_repos(["me/b", "Me/A"]), ["me/a", "me/b"])

    def test_status_tells_clones_from_other_directories(self):
        self.vm.save_repos(["me/a", "me/b", "me/c", "me/d", "me/e"])
        origins = {"me/a": "https://github.com/Me/a.git", "me/b": "git@github.com:me/b.git",
                   "me/c": "https://github.com/you/c", "me/d": ""}
        home = Path(self.tmp.name) / "home"
        for repo, url in origins.items():
            subprocess.run(["git", "init", "-q", str(home / "git" / repo)], check=True)
            if url:
                subprocess.run(["git", "-C", str(home / "git" / repo), "remote", "add", "origin", url], check=True)
        with patch.object(self.vm, "_remote", side_effect=self.run_locally(home)):
            items = {item["repo"]: item for item in self.vm.repos_status()["repos"]}
        self.assertEqual({name: item["state"] for name, item in items.items()}, {
            "me/a": "cloned", "me/b": "cloned", "me/c": "failed", "me/d": "failed", "me/e": "pending"})
        self.assertEqual(items["me/c"]["error"], "~/git/me/c is a clone of you/c")
        self.assertTrue(items["me/a"]["cloned"])
        self.assertFalse(items["me/c"]["cloned"])

    def git(self, path, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Me", "-c", "user.email=me@example.com", "-C", str(path), *args],
            capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, path, subject):
        self.git(path, "commit", "-q", "--allow-empty", "-m", subject)
        return self.git(path, "rev-parse", "HEAD")

    def clone_of_a_remote(self):
        """Clones me/demo, from a bare repository standing in for GitHub; its default branch is trunk."""
        home = Path(self.tmp.name) / "home"
        remote = Path(self.tmp.name) / "github/me/demo.git"
        clone = home / "git/me/demo"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "trunk", str(remote)], check=True)
        seed = Path(self.tmp.name) / "seed"
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(seed)], check=True)
        self.commit(seed, "First")
        self.git(seed, "push", "-q", str(remote), "trunk")
        subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
        self.vm.save_repos(["me/demo"])
        self.enterContext(patch.object(self.vm, "_remote", side_effect=self.run_locally(home)))
        return remote, clone, seed

    def test_reviewed_commits_are_pushed_to_the_default_branch(self):
        remote, clone, _ = self.clone_of_a_remote()
        self.commit(clone, "Second")
        head = self.commit(clone, "Third | with \"quotes\"")
        (clone / "new.txt").write_text("x")
        expected = {"supported": True, "target": "trunk", "head": head, "ahead": 2, "behind": 0, "changed": 1}
        self.assertEqual(self.vm.repos_status()["repos"][0]["checkout"], expected)
        review = self.vm.review_repo("me/demo")
        self.assertEqual([c["subject"] for c in review.pop("commits")], ["Third | with \"quotes\"", "Second"])
        self.assertEqual(review, expected)
        # A commit made after the review stays behind.
        self.commit(clone, "Not reviewed")
        self.vm.push_repo("me/demo", head, "trunk")
        self.assertEqual(self.git(remote, "rev-parse", "trunk"), head)
        self.assertEqual(self.vm.repos_status()["repos"][0]["checkout"]["ahead"], 1)

    def test_push_never_overwrites_newer_commits(self):
        remote, clone, seed = self.clone_of_a_remote()
        head = self.commit(clone, "Mine")
        theirs = self.commit(seed, "Theirs")
        self.git(seed, "push", "-q", str(remote), "trunk")
        with self.assertRaisesRegex(ValueError, "rejected"):
            self.vm.push_repo("me/demo", head, "trunk")
        self.assertEqual(self.git(remote, "rev-parse", "trunk"), theirs)
        # Only the review fetches, so only it sees them.
        self.assertEqual(self.vm.repos_status()["repos"][0]["checkout"]["behind"], 0)
        review = self.vm.review_repo("me/demo")
        self.assertEqual((review["ahead"], review["behind"]), (1, 1))

    def test_pull_only_fast_forwards(self):
        remote, clone, seed = self.clone_of_a_remote()
        self.vm.pull_repo("me/demo")
        theirs = self.commit(seed, "Theirs")
        self.git(seed, "push", "-q", str(remote), "trunk")
        self.vm.pull_repo("me/demo")
        self.assertEqual(self.git(clone, "rev-parse", "trunk"), theirs)

        # Even where git is configured to rebase, local commits are left alone.
        self.git(clone, "config", "pull.rebase", "true")
        mine = self.commit(clone, "Mine")
        self.commit(seed, "Theirs again")
        self.git(seed, "push", "-q", str(remote), "trunk")
        with self.assertRaisesRegex(ValueError, "fast-forward"):
            self.vm.pull_repo("me/demo")
        self.assertEqual(self.git(clone, "rev-parse", "trunk"), mine)

    def test_fetch_shows_what_there_is_to_pull(self):
        remote, clone, seed = self.clone_of_a_remote()
        self.vm.save_repos(["me/demo", "me/missing"])
        theirs = self.commit(seed, "Theirs")
        self.git(seed, "push", "-q", str(remote), "trunk")
        before = self.git(clone, "rev-parse", "HEAD")
        self.assertEqual(self.vm.fetch_repos(), {})
        self.assertEqual(self.vm.repos_status()["repos"][0]["checkout"]["behind"], 1)
        self.assertEqual(self.git(clone, "rev-parse", "HEAD"), before)
        self.vm.pull_repo("me/demo")
        self.assertEqual(self.git(clone, "rev-parse", "HEAD"), theirs)

        remote.rename(remote.with_name("gone.git"))
        errors = self.vm.fetch_repos()
        self.assertEqual(list(errors), ["me/demo"])
        self.assertIn("does not appear to be a git repository", errors["me/demo"])
        self.vm._state = "stopped"
        with self.assertRaisesRegex(ValueError, "must be running"):
            self.vm.fetch_repos()

    def test_other_branches_are_not_supported(self):
        _, clone, _ = self.clone_of_a_remote()
        self.git(clone, "checkout", "-q", "-b", "feature")
        head = self.commit(clone, "On a branch")
        self.assertEqual(self.vm.repos_status()["repos"][0]["checkout"], {"target": "trunk", "supported": False})
        for call in (lambda: self.vm.review_repo("me/demo"), lambda: self.vm.pull_repo("me/demo"),
                     lambda: self.vm.push_repo("me/demo", head, "trunk")):
            with self.assertRaisesRegex(ValueError, "not on trunk"):
                call()

    def test_push_needs_the_reviewed_state(self):
        remote, clone, _ = self.clone_of_a_remote()
        first = self.git(remote, "rev-parse", "trunk")
        head = self.commit(clone, "Dropped later")
        self.git(clone, "reset", "-q", "--hard", first)
        for args, error in (
            (("me/demo", head, "trunk"), "no longer has these commits"),
            (("me/demo", first, "main"), "default branch has changed"),
            (("me/demo", "--force", "trunk"), "Invalid commit"),
            (("me/other", head, "trunk"), "Unknown repository"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.vm.push_repo(*args)
        self.assertEqual(self.git(remote, "rev-parse", "trunk"), first)
        self.git(clone, "remote", "set-url", "origin", "https://github.com/you/demo")
        with self.assertRaisesRegex(ValueError, "is not a clone of me/demo"):
            self.vm.review_repo("me/demo")

    def test_clone_error_is_reported_until_the_next_sync(self):
        self.vm.save_repos(["me/demo"])
        with patch.object(self.vm, "_remote", side_effect=self.fake_remote(b"{}", fail="gh repo clone")):
            self.vm.sync_repos()
            item = self.vm.repos_status()["repos"][0]
            self.assertEqual((item["state"], item["error"]),
                             ("failed", "GraphQL: Name already exists on this account"))
            with patch.object(self.vm, "sync_repos") as sync:
                release = threading.Event()
                sync.side_effect = lambda: release.wait(5)
                self.vm.start_repo_sync()
                self.assertEqual(self.vm.repos_status()["repos"][0]["state"], "cloning")
                release.set()


class GuestUnitTests(unittest.TestCase):
    def test_tmux_does_not_wait_for_cloud_init(self):
        # cloud-init ends after multi-user.target, which waits for the tmux service.
        ordering = [line for line in vm_manager._tmux_setup_script().splitlines() if line.startswith("After=")]
        self.assertEqual(ordering, ["After=home-flynn.mount"])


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

    def save(self, **changes):
        self.vm.save_settings({**self.vm.settings(), **changes})

    def boot_steps(self):
        return self.vm._boot_steps(self.vm.settings())

    def step_names(self):
        return [step["name"] for step in self.boot_steps() if not step["name"].startswith("remove ")]

    def test_settings_are_saved_and_applied(self):
        self.assertEqual(self.step_names(), ["codex", "copilot", "claude", "antigravity", "pi"])
        self.save(cpus=2, ram_gb=8, install_agents=["copilot", "claude"])
        settings = self.vm.status()["settings"]
        self.assertEqual((settings["cpus"], settings["ram_gb"], settings["data_disk_gb"]), (2, 8, 120))
        self.assertEqual(self.step_names(), ["copilot", "claude", "pi"])

    def test_agents_not_chosen_are_removed_before_the_others_are_installed(self):
        self.assertEqual([step["name"] for step in self.boot_steps() if step["order"] == 0], ["remove openrouter"])
        self.save(install_agents=["codex"])
        steps = [(step["order"], step["name"]) for step in self.boot_steps()]
        self.assertEqual(steps, [
            (0, "remove copilot"), (0, "remove claude"), (0, "remove antigravity"),
            (0, "remove openrouter"), (1, "codex"), (1, "pi"),
        ])

    def test_first_use_settings_only_before_the_first_start(self):
        settings = {**self.vm.settings(), "ram_gb": 12}
        self.vm._save_first_use_settings(settings)
        self.assertEqual(self.vm.settings(), settings)
        self.vm.system_disk.touch()
        with self.assertRaisesRegex(ValueError, "before starting the VM"):
            self.vm._save_first_use_settings(settings)

    def test_existing_disks_only_grow(self):
        self.save(system_disk_gb=100, data_disk_gb=50)
        self.vm.system_disk.touch()
        self.vm.data_disk.touch()
        for change in ({"system_disk_gb": 90}, {"data_disk_gb": 40}):
            with self.assertRaisesRegex(ValueError, "disks can only grow"):
                self.save(**change)
        self.save(system_disk_gb=110)

        def run(args, **_kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps({"virtual-size": 100 * 2**30}), "")

        calls = []
        self.vm.images_dir.mkdir(parents=True, exist_ok=True)
        self.vm.base_image_path().touch()
        with patch.object(vm_manager.subprocess, "run", side_effect=run):
            self.vm._ensure_disks(self.vm.settings())
        self.assertEqual([args[-2:] for args in calls if args[1] == "resize"], [[str(self.vm.system_disk), "110G"]])

    def test_first_use_start_saves_choices_for_prefetched_image(self):
        class NoopThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                pass

        self.vm.images_dir.mkdir(parents=True, exist_ok=True)
        self.vm.base_image_path().touch()
        original_exists = vm_manager.Path.exists

        def exists(path):
            return True if path == Path("/dev/kvm") else original_exists(path)

        with (
            patch.object(vm_manager.Path, "exists", exists),
            patch.object(vm_manager.threading, "Thread", NoopThread),
        ):
            self.vm.start(settings={**vm_manager.DEFAULT_SETTINGS, "ram_gb": 12})

        self.assertEqual(self.vm.settings()["ram_gb"], 12)
        self.assertTrue(self.vm.get_autostart())
        self.assertEqual(self.vm.status()["onboarding_state"], "active")

    def test_minicpm_and_nope_run_only_when_chosen_where_the_agent_looks(self):
        self.save(ram_gb=16, install_agents=["codex", "minicpm", "nope"])
        steps = {step["name"]: step["run"] for step in self.boot_steps() if step["order"]}
        self.assertEqual(list(steps), ["codex", "pi", "minicpm", "nope"])
        for step in vm_manager.BOOT_STEPS:
            subprocess.run(["bash", "-n"], input=vm_manager._boot_step_script(step), text=True, check=True)
            subprocess.run(["bash", "-n"], input=step["run"] + step.get("remove", ""), text=True, check=True)
        self.assertIn("--host 127.0.0.1 --port 8037", steps["minicpm"])
        agent = (ROOT.parent / "yolodesk-agent" / "yolodesk_agent.py").read_text(encoding="utf-8")
        self.assertIn('"minicpm": ("MiniCPM5", "http://127.0.0.1:8037"', agent)
        marker = steps["nope"].removeprefix("touch ")
        self.assertIn(f"NOPE_MARKER = Path(\"{marker}\")", agent)
        # The UI greys the models out below the same limits.
        ui = (ROOT / "ui" / "js" / "vm-setup.js").read_text(encoding="utf-8")
        for model, (label, ram_gb) in vm_manager.LOCAL_MODEL_MIN_RAM_GB.items():
            self.assertRegex(ui, rf"id: '{model}', label: '{label}', .*minRamGb: {ram_gb} }}")

    def test_openrouter_is_turned_off_where_the_agent_looks_unless_chosen(self):
        self.assertFalse(self.vm.status()["setup_openrouter"])
        off, = [step["run"] for step in self.boot_steps() if step["name"] == "remove openrouter"]
        marker = off.strip().removeprefix("touch ")
        usage = (ROOT.parent / "yolodesk-agent" / "ai_usage.py").read_text(encoding="utf-8")
        self.assertIn(f"OPENROUTER_OFF_MARKER = Path(\"{marker}\")", usage)
        self.save(install_agents=["codex", "openrouter"])
        self.assertEqual(self.step_names(), ["codex", "pi", "openrouter"])
        self.assertNotIn("remove openrouter", [step["name"] for step in self.boot_steps()])
        self.assertTrue(self.vm.status()["setup_openrouter"])

    def reopen(self):
        self.vm = vm_manager.ManagedVM(
            "default", data_dir=self.vm.vm_dir.parents[1], runtime_dir=self.vm.runtime_dir.parent,
            guest_agent_dir=self.vm.guest_agent_dir, internal_port=0,
        )
        return self.vm.settings()["install_agents"]

    def save_pi_auth(self, auth):
        encoded = base64.b64encode(json.dumps(auth).encode()).decode()
        self.vm.auth_vault_path.write_text(json.dumps({"files": {".pi/agent/auth.json": encoded}}))

    def test_openrouter_with_a_key_from_before_the_choice_is_chosen_once(self):
        default = vm_manager.DEFAULT_SETTINGS["install_agents"]
        self.save_pi_auth({"openai": {"key": "k"}})
        self.assertEqual(self.reopen(), default)
        self.save_pi_auth({"openrouter": {"key": "k"}})
        self.vm.settings_path.write_text(json.dumps({"cpus": 2, "install_agents": ["codex"]}))
        self.assertEqual(self.reopen(), ["codex", "openrouter"])
        self.assertEqual(self.vm.settings()["cpus"], 2)
        self.assertNotIn("openrouter", default)
        self.save(install_agents=["codex"])
        self.assertEqual(self.reopen(), ["codex"])

    def test_openrouter_cleared_in_the_settings_stays_cleared(self):
        self.save(install_agents=["codex"])
        self.save_pi_auth({"openrouter": {"key": "k"}})
        self.assertEqual(self.reopen(), ["codex"])

    def test_invalid_settings_are_not_saved(self):
        for changes in (
            {"ram_gb": 0}, {"ram_gb": 257}, {"ram_gb": True}, {"cpus": 0}, {"system_disk_gb": 79},
            {"data_disk_gb": 5000}, {"install_agents": ["unknown"]}, {"install_agents": ["copilot", "copilot"]},
            {"ram_gb": 15, "install_agents": ["minicpm"]}, {"other": 1},
        ):
            with self.subTest(changes), self.assertRaises(ValueError):
                self.save(**changes)
        with self.assertRaises(ValueError):
            self.vm.save_settings(None)
        self.assertFalse(self.vm.settings_path.exists())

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

    def test_manager_prefetches_base_image_in_background(self):
        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        manager = vm_manager.VMManager(
            Path(self.tmp.name) / "data",
            runtime_dir=Path(self.tmp.name) / "run",
            guest_agent_dir=Path(self.tmp.name) / "agent",
        )
        with (
            patch.object(vm_manager, "download_prebuilt_base_image", return_value=None) as download,
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
        ):
            manager.prefetch_base_image()

        download.assert_called_once()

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
            patch.object(vm_manager, "download_prebuilt_base_image", return_value=None),
            patch.object(vm_manager, "build_base_image"),
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
        ):
            self.vm.build_base(settings=dict(vm_manager.DEFAULT_SETTINGS))

        self.assertTrue(self.vm.get_autostart())

    def test_build_can_start_vm_when_image_is_ready(self):
        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        with (
            patch.object(vm_manager.Path, "exists", return_value=True),
            patch.object(
                vm_manager, "download_prebuilt_base_image",
                return_value=Path("base-default.qcow2"),
            ),
            patch.object(vm_manager, "build_base_image"),
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
            patch.object(self.vm, "start") as start_vm,
        ):
            self.vm.build_base(start_after_build=True)

        start_vm.assert_called_once_with(after_build=True)
        self.assertEqual(self.vm.status()["onboarding_state"], "active")

    def test_setup_fails_instead_of_building_when_prebuilt_image_is_unavailable(self):
        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        with (
            patch.object(vm_manager.Path, "exists", return_value=True),
            patch.object(vm_manager, "download_prebuilt_base_image", return_value=None),
            patch.object(vm_manager, "build_base_image") as build_image,
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
        ):
            self.vm.build_base(start_after_build=True)

        build_image.assert_not_called()
        self.assertEqual(self.vm.status()["state"], "error")
        self.assertIn("published base image required", self.vm.status()["error"])

    def test_setup_uses_prefetched_image_already_on_disk(self):
        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        image = self.vm.images_dir / "base-prebuilt.qcow2"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.touch()
        with (
            patch.object(vm_manager.Path, "exists", return_value=True),
            patch.object(vm_manager, "download_prebuilt_base_image", return_value=image) as download,
            patch.object(vm_manager, "build_base_image") as build_image,
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
            patch.object(self.vm, "start") as start_vm,
        ):
            self.vm.build_base(start_after_build=True)

        download.assert_called_once()
        build_image.assert_not_called()
        start_vm.assert_called_once_with(after_build=True)

    def test_build_uses_prebuilt_image_without_rebuilding(self):
        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        with (
            patch.object(vm_manager.Path, "exists", return_value=True),
            patch.object(
                vm_manager, "download_prebuilt_base_image",
                return_value=Path("base-default.qcow2"),
            ),
            patch.object(vm_manager, "build_base_image") as build_image,
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
        ):
            self.vm.build_base()

        build_image.assert_not_called()
        self.assertEqual(self.vm.status()["state"], "stopped")

    def test_build_uses_image_downloaded_while_waiting_for_prefetch(self):
        class ImageAppearsOnLock:
            def __enter__(self):
                self.vm.images_dir.mkdir(parents=True, exist_ok=True)
                self.vm.base_image_path().touch()
                return self

            def __exit__(self, *_args):
                return False

        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        lock = ImageAppearsOnLock()
        lock.vm = self.vm
        image = self.vm.images_dir / "base-prebuilt.qcow2"
        with (
            patch.object(vm_manager.Path, "exists", return_value=True),
            patch.object(vm_manager, "_BASE_IMAGE_DOWNLOAD_LOCK", lock),
            patch.object(vm_manager, "download_prebuilt_base_image", return_value=image) as download,
            patch.object(vm_manager, "build_base_image") as build_image,
            patch.object(vm_manager.threading, "Thread", ImmediateThread),
        ):
            self.vm.build_base()

        download.assert_called_once()
        build_image.assert_not_called()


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

    def test_backs_up_guest_gh_login_to_private_per_vm_vault(self):
        self.assertFalse(self.vm.has_saved_github_auth())
        hosts = b"github.com:\n    user: octo\n    oauth_token: ghp_private\n"
        pulled = {"files": {".config/gh/hosts.yml": base64.b64encode(hosts).decode("ascii")}, "claude_meta": {}}
        self.vm._state = "ready"
        self.vm._ssh_port = 2222
        done = subprocess.CompletedProcess([], 0, json.dumps(pulled).encode(), b"")
        with patch.object(self.vm, "_remote", return_value=done):
            self.vm.backup_agent_credentials()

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

    def test_agy_unified_token_survives_a_home_reset(self):
        rel = ".gemini/antigravity-cli/antigravity-oauth-token-unified"
        self.vm._state = "ready"
        self.vm._ssh_port = 2222
        with tempfile.TemporaryDirectory() as old_home, tempfile.TemporaryDirectory() as new_home:
            def guest(home):
                def remote(command, *, input_data=None, timeout=120):
                    return subprocess.run(
                        ["/bin/sh", "-c", command], input=input_data, capture_output=True,
                        timeout=timeout, check=True, env={**os.environ, "HOME": home},
                    )
                return patch.object(self.vm, "_remote", side_effect=remote)

            token = Path(old_home) / rel
            token.parent.mkdir(parents=True)
            token.write_bytes(b"agy-token")
            with guest(old_home):
                self.vm.backup_agent_credentials()
            with guest(new_home):
                self.vm.restore_agent_credentials()

            restored = Path(new_home) / rel
            self.assertEqual(restored.read_bytes(), b"agy-token")
            self.assertEqual(restored.stat().st_mode & 0o777, 0o600)


class AuthStatusTests(unittest.TestCase):
    def probe_code(self):
        """The Python script that auth_status runs in the VM."""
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
        return shlex.split(captured["probe"])[2]

    def test_agents_that_are_not_installed_do_not_hide_the_github_login(self):
        def run(command, **_kwargs):
            if command[0] != "gh":
                raise FileNotFoundError(command[0])
            return subprocess.CompletedProcess(command, 0, "Logged in to github.com account octo (hosts.yml)", "")

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}), \
                patch.object(subprocess, "run", side_effect=run), \
                patch.object(shutil, "which", return_value=None), contextlib.redirect_stdout(output):
            exec(self.probe_code(), {})
        off = {"authenticated": False, "detail": "Not logged in"}
        missing = {**off, "installed": False}
        self.assertEqual(json.loads(output.getvalue()), {
            "gh": {"authenticated": True, "detail": "octo", "login": "octo"},
            "claude": missing, "agy": missing, "codex": missing, "openrouter": off,
        })

    def test_installed_agents_are_reported_when_signed_out(self):
        def run(command, **_kwargs):
            return subprocess.CompletedProcess(command, 1, "", "")

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}), \
                patch.object(subprocess, "run", side_effect=run), \
                patch.object(shutil, "which", side_effect=lambda name, path: None if name == "codex" else "/bin/" + name), \
                contextlib.redirect_stdout(output):
            exec(self.probe_code(), {})
        status = json.loads(output.getvalue())
        self.assertEqual({name: status[name].get("installed") for name in ("gh", "claude", "agy", "codex")},
                         {"gh": None, "claude": True, "agy": True, "codex": False})

    def test_gh_login_and_agy_email_are_parsed_from_auth_status(self):
        code = self.probe_code()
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

        agy_code = code[code.index("p_agy = "):code.index("p_cx = ")]
        for returncode, stdout, expected in (
            (0, "Signed in as me@example.com (Google OAuth).\n", {"authenticated": True, "detail": "me@example.com"}),
            (0, "Signed in.\n", {"authenticated": True, "detail": "Logged in"}),
            (1, "", off),
        ):
            status_proc = subprocess.CompletedProcess(["agy", "login", "--status"], returncode, stdout, "")
            ns = {"re": re, "out": {}, "run": lambda _command: status_proc}
            exec(agy_code, ns)
            self.assertEqual(ns["out"]["agy"], expected)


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

    def test_guest_github_login_uses_file_credential_storage(self):
        command = self.vm.ssh_pty_command("gh", wide_login=True)

        self.assertIn("gh auth login -h github.com -p https -w --insecure-storage", command[-1])

    def test_session_terminal_needs_a_valid_pane(self):
        self.assertIn("link-window -k -s %5 ", self.vm.ssh_pty_command("session", pane="12:%5")[-1])
        for pane in (None, "", "%5", "12:%5; id", "12:%5\n"):
            with self.subTest(pane=pane), self.assertRaises(ValueError):
                self.vm.ssh_pty_command("session", pane=pane)

    def test_guest_agy_login_uses_explicit_no_browser_login(self):
        command = self.vm.ssh_pty_command("agy", wide_login=True)

        self.assertIn("exec agy login --no-browser", command[-1])

    def test_guest_agy_login_signs_out_of_an_existing_account_first(self):
        remote_cmd = self.vm.ssh_pty_command("agy", wide_login=True)[-1]
        for status_rc, logout_rc, expected in (
            (0, 0, ["login --status", "logout", "login --no-browser"]),
            (1, 0, ["login --status", "login --no-browser"]),
            (0, 1, ["login --status", "logout"]),
        ):
            with self.subTest(status_rc=status_rc, logout_rc=logout_rc), \
                    tempfile.TemporaryDirectory() as tmp:
                calls = Path(tmp) / "calls"
                agy = Path(tmp) / "agy"
                agy.write_text(
                    f"#!/bin/sh\necho \"$*\" >> {calls}\n"
                    f"case \"$*\" in \"login --status\") exit {status_rc};; logout) exit {logout_rc};; esac\n"
                )
                agy.chmod(0o755)
                # Only the fake agy may be on PATH, never a real one.
                guest_path = "PATH=/opt/yolodesk/bin:/home/flynn/.local/bin:/usr/local/bin:/usr/bin:/bin;"
                self.assertIn(guest_path, remote_cmd)
                proc = subprocess.run(["/bin/sh", "-c", remote_cmd.replace(guest_path, f"PATH={tmp};")])
                self.assertEqual(calls.read_text().splitlines(), expected)
                self.assertEqual(proc.returncode, logout_rc)

    def test_github_login_skips_git_credential_helper_prompt(self):
        session = vm_manager.LoginSession(self.vm, "gh")
        session.send_raw = self.sent.append

        session._handle_line("> Set up gh as your Git credential helper (recommended)")
        session._handle_line("Continue without it (you manage Git credentials yourself)")

        self.assertEqual(self.sent, ["\x1b[B\r"])

    def test_agy_login_automatically_selects_continue_with_google(self):
        session = vm_manager.LoginSession(self.vm, "agy")
        session.send_raw = self.sent.append

        session._handle_line("> 1. Continue with Google")
        session._handle_line("> 1. Continue with Google")

        self.assertEqual(self.sent, ["\r"])

    def test_github_login_sets_up_git_and_copilot_and_backs_up(self):
        session = vm_manager.LoginSession(self.vm, "gh")
        with (
            patch.object(self.vm, "setup_gh_git") as setup_git,
            patch.object(self.vm, "sync_copilot_login", return_value=None) as copilot,
            patch.object(self.vm, "fill_git_identity") as fill_identity,
            patch.object(self.vm, "backup_agent_credentials") as backup,
        ):
            session._finish_login()

        for step in (setup_git, copilot, fill_identity, backup):
            step.assert_called_once_with()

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

    def usage_wait(self):
        probe = subprocess.CompletedProcess([], 0, b'{"codex": {"authenticated": true}}', b"")
        with patch.object(self.vm, "_remote", return_value=probe):
            return self.vm.auth_status()["codex"].get("usage_wait")

    def test_new_login_waits_for_usage(self):
        self.assertIsNone(self.usage_wait())
        self.vm._login = self.session
        self.session._was_authenticated = False
        self.assertEqual(self.usage_wait(), {})
        with patch.object(self.vm, "backup_agent_credentials"):
            self.session._finish_login()
        self.session._state = "success"
        wait = self.usage_wait()
        self.assertEqual(wait["usage_since"], self.session._started_time)
        self.assertGreaterEqual(wait["signed_in_at"], wait["usage_since"])
        self.vm._new_logins["codex"]["signed_in_at"] -= vm_manager.LOGIN_USAGE_WAIT_SECONDS
        self.assertIsNone(self.usage_wait())

    def test_repeated_login_waits_for_usage_measured_after_it(self):
        self.vm._login = self.session
        self.session._was_authenticated = True
        self.assertIsNone(self.usage_wait())
        with patch.object(self.vm, "backup_agent_credentials"):
            self.session._finish_login()
        self.session._state = "success"
        wait = self.usage_wait()
        self.assertEqual(wait["usage_since"], wait["signed_in_at"])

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
