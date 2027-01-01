"""OpenRouter: the or-... agent presets, the API key in the VM and the weekly budget."""

import base64
import datetime as dt
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import uuid

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT.parent / "yolodesk-agent"

with patch.object(sys, "path", [str(AGENT), str(ROOT), *sys.path]):
    import ai_usage
    import local_sessions
    import vm_manager
    from yolodesk_server.approvals import ApprovalHub
    from yolodesk_server.common import SESSION_MODEL_PATTERN
    from yolodesk_server.openrouter import normalize_openrouter_preset
    from yolodesk_server.page import UI_HTML, render_ui_html
    from yolodesk_server.reviewers import model_family
    from yolodesk_server.rules import RuleStore
    from yolodesk_server.usage import HOST_ACTIVE_SECONDS, UsageCache
    import yolodesk_agent

KIMI = "~moonshotai/kimi-latest"
KEY = "sk-or-v1-0123456789abcdef"
SESSION_ID = "0cb916db-26aa-40f2-86b5-1ba81b225fd2"

# What every agent report says about its host.
INSTALLED = {"runtimes": ["codex", "claude", "antigravity", "copilot", "pi"], "local_models": []}


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # The VM running the tests may have OpenRouter turned off.
        marker = patch.object(ai_usage, "OPENROUTER_OFF_MARKER", self.tmp / "openrouter-off")
        marker.start()
        self.addCleanup(marker.stop)


class PresetTests(TempDirTestCase):
    def hub(self):
        return ApprovalHub(RuleStore(self.tmp / "rules.json"))

    def test_or_kimi_is_there_by_default(self):
        hub = self.hub()
        self.assertEqual(hub.openrouter.presets(), {"or-kimi": KIMI})
        self.assertEqual(hub.agent_presets()["or-kimi"], ("openrouter", "pi", f"openrouter/{KIMI}"))
        self.assertEqual(hub.ui_state()["agent_presets"]["or-kimi"],
                         {"provider": "openrouter", "runtime": "pi", "model": f"openrouter/{KIMI}"})

    def test_every_name_starts_with_or(self):
        for name, expected in (("glm", "or-glm"), ("or-glm", "or-glm"), (" GLM-5.1 ", "or-glm-5.1"),
                               ("codex", "or-codex")):
            self.assertEqual(normalize_openrouter_preset(name, "z-ai/glm"), (expected, "z-ai/glm"))
        self.assertEqual(normalize_openrouter_preset("x", "openrouter/z-ai/glm:free")[1], "z-ai/glm:free")
        for name, model in (("", KIMI), ("or-", KIMI), ("a b", KIMI), ("a/b", KIMI), ("x" * 38, KIMI), (None, KIMI),
                            ("a", ""), ("a", "minicpm"), ("a", "a/b/c"), ("a", "a/b --x"), ("a", "--x/y"), ("a", None)):
            with self.subTest(name=name, model=model), self.assertRaises(ValueError):
                normalize_openrouter_preset(name, model)

    def test_changes_are_saved(self):
        store = self.hub().openrouter
        self.assertEqual(store.save_preset("glm", "z-ai/glm"), "or-glm")
        with self.assertRaisesRegex(ValueError, "already"):
            store.save_preset("or-kimi", "z-ai/glm")
        with self.assertRaisesRegex(ValueError, "already"):
            store.save_preset("or-glm", KIMI, previous="or-kimi")
        store.save_preset("k", KIMI, previous="or-kimi")
        with self.assertRaisesRegex(ValueError, "no longer exists"):
            store.save_preset("k2", KIMI, previous="or-kimi")
        store.set_weekly_budget(25)
        for bad in (0, -1, None, "5", True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                store.set_weekly_budget(bad)
        again = self.hub().openrouter
        self.assertEqual(list(again.presets().items()), [("or-k", KIMI), ("or-glm", "z-ai/glm")])
        self.assertEqual(again.weekly_budget(), 25.0)
        # Deleting the default does not bring it back.
        self.assertTrue(again.delete_preset("or-k"))
        self.assertFalse(again.delete_preset("or-k"))
        self.assertTrue(again.delete_preset("or-glm"))
        self.assertEqual(self.hub().openrouter.presets(), {})

    def test_reviewers_know_the_model_family(self):
        for model, family in ((f"openrouter/{KIMI}", "kimi"), (KIMI, "kimi"), ("x-ai/grok-5", "grok"),
                              ("openai/gpt-5.4", "gpt"), ("~anthropic/claude-opus-latest", "claude"),
                              ("google/gemini-4-neon", "gemini"), ("z-ai/glm", None)):
            self.assertEqual(model_family(model), family, model)
        self.assertRegex(f"openrouter/{KIMI}", f"^(?:{SESSION_MODEL_PATTERN})$")


class BudgetTests(TempDirTestCase):
    def report(self, cache, spent, expected=50, **fields):
        window = {"label": "Weekly", "used_percent": None, "expected_percent": expected, "reset": None,
                  "spent_usd": spent}
        cache.ingest({"hostname": "vm", "measured_at": self.now, "usage_measured_at": self.now, **INSTALLED, "providers": {
            "openrouter": {"name": "OpenRouter", "error": None,
                           "groups": [{"name": "OpenRouter", "models": ["*"], "score": None, "windows": [window]}]},
        }, **fields})
        group = cache.snapshot()["data"]["providers"]["openrouter"]["groups"][0]
        self.now += 1
        return group["score"], group["windows"][0]

    def test_spending_is_a_share_of_the_weekly_budget(self):
        self.now = 1000.0
        cache = UsageCache(clock=lambda: self.now)
        cache.openrouter_budget = lambda: 20.0
        score, window = self.report(cache, 5.0)
        self.assertEqual((score, window["used_percent"], window["budget_usd"]), (-25.0, 25, 20.0))
        score, window = self.report(cache, 80.0)
        self.assertEqual((score, window["used_percent"]), (50.0, 100))
        self.assertIsNone(self.report(cache, None)[1]["used_percent"])

    def test_models_come_from_active_hosts(self):
        self.now = 1000.0
        cache = UsageCache(clock=lambda: self.now)
        self.report(cache, 0, openrouter_models=["z-ai/glm", KIMI])
        self.assertEqual(cache.openrouter_models(), [KIMI, "z-ai/glm"])
        for bad in ("a/b", [1], ["minicpm"], ["a/b c"]):
            with self.assertRaisesRegex(ValueError, "Invalid OpenRouter models"):
                self.report(cache, 0, openrouter_models=bad)
        self.now += HOST_ACTIVE_SECONDS + 2
        self.assertEqual(cache.openrouter_models(), [])

    def fetch(self, answer, key=KEY):
        now = dt.datetime(2026, 12, 30, 15, tzinfo=dt.timezone.utc)  # a Wednesday
        with patch.object(ai_usage, "openrouter_key", return_value=key), \
                patch.object(ai_usage, "urlopen", side_effect=answer) as urlopen:
            result = ai_usage.fetch_openrouter(now)
        return result, urlopen

    def test_agent_reports_the_spending_of_this_week(self):
        def answer(request, timeout):
            self.assertEqual(request.get_header("Authorization"), f"Bearer {KEY}")
            return io.BytesIO(json.dumps({"data": {"usage": 99, "usage_weekly": 3.5}}).encode())

        result, _ = self.fetch(answer)
        self.assertIsNone(result.error)
        now = dt.datetime(2026, 12, 30, 15, tzinfo=dt.timezone.utc)
        window, = ai_usage.usage_data(now=now, results={"openrouter": result})["providers"]["openrouter"][
            "groups"][0]["windows"]
        self.assertEqual((window["label"], window["used_percent"], window["spent_usd"]), ("Weekly", None, 3.5))
        self.assertEqual(dt.datetime.fromisoformat(window["window_reset"]),
                         dt.datetime(2027, 1, 4, tzinfo=dt.timezone.utc))
        self.assertIsInstance(window["expected_percent"], int)

    def test_errors_do_not_name_the_key(self):
        def rejected(request, timeout):
            raise HTTPError(request.full_url, 401, "no", {}, io.BytesIO())

        self.assertEqual(self.fetch(rejected)[0].error, "The API key was rejected")
        result, urlopen = self.fetch(None, key=None)
        self.assertEqual(result.error, "Not logged in")
        urlopen.assert_not_called()

    def test_pi_is_not_started_without_a_stored_key(self):
        with patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(self.tmp)}), \
                patch.object(ai_usage.subprocess, "run") as run:
            os.environ.pop("OPENROUTER_API_KEY", None)
            self.assertIsNone(ai_usage.openrouter_key())
            run.assert_not_called()
            (self.tmp / "auth.json").write_text(json.dumps({"openrouter": {"type": "api_key", "key": KEY}}))
            run.return_value = SimpleNamespace(returncode=0, stdout=KEY + "\n")
            self.assertEqual(ai_usage.openrouter_key(), KEY)
            run.reset_mock()
            marker = self.tmp / "off"
            marker.touch()
            with patch.object(ai_usage, "OPENROUTER_OFF_MARKER", marker):
                self.assertIsNone(ai_usage.openrouter_key())
            run.assert_not_called()


class LaunchTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(self.tmp / "pi"),
                                      "XDG_STATE_HOME": str(self.tmp / "state")})
        workspaces = patch.object(local_sessions, "WORKSPACE_ROOT", self.tmp / "yolo")
        workspaces.start()
        self.addCleanup(workspaces.stop)
        env.start()
        self.addCleanup(env.stop)

    def launch(self, models=(KIMI,), **job):
        launched = []

        def fake_tmux(*args):
            launched.append(args)
            return "123:%7\n"

        with (
            patch.object(local_sessions, "collect", return_value=[
                {"runtime": "pi", "session_id": SESSION_ID, "name": "x", "cwd": "~"}]),
            patch.object(local_sessions, "is_running", return_value=False),
            patch.object(yolodesk_agent.shutil, "which", return_value="/usr/bin/pi"),
            patch.object(yolodesk_agent.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
            patch.object(yolodesk_agent, "preview_tmux", side_effect=fake_tmux),
            patch.object(yolodesk_agent, "server_props", return_value=None),
            patch.object(yolodesk_agent, "list_openrouter_models", return_value=list(models)),
        ):
            yolodesk_agent.launch_session({"id": "a" * 32, "runtime": "pi", **job})
        return json.loads(base64.urlsafe_b64decode(launched[-1][-1]))[1]

    def test_start_uses_the_model_and_the_gate_without_the_local_model(self):
        argv = self.launch(action="start", prompt="Hi", model=f"openrouter/{KIMI}", metadata={"project": "p"})
        self.assertEqual(argv[argv.index("--model") + 1], f"openrouter/{KIMI}")
        self.assertIn(str(yolodesk_agent.PI_EXTENSION), argv)
        identifier = argv[argv.index("--session-id") + 1]
        self.assertEqual(str(uuid.UUID(identifier)), identifier)
        self.assertEqual(local_sessions.read_session_metadata(identifier)["model"], f"openrouter/{KIMI}")

    def test_only_an_offered_model_starts(self):
        with self.assertRaisesRegex(ValueError, "does not offer z-ai/glm"):
            self.launch(action="start", prompt="", model="openrouter/z-ai/glm")
        with self.assertRaisesRegex(ValueError, "no key"):
            self.launch(models=(), action="start", prompt="", model=f"openrouter/{KIMI}")
        for model in ("openrouter/--x/y", "openrouter/a", "openai/gpt", "openrouter/a/b c"):
            with self.assertRaisesRegex(ValueError, "Unknown session model"):
                self.launch(action="start", prompt="", model=model)

    def test_resume_keeps_the_model_of_the_session(self):
        path = local_sessions.session_metadata_path(SESSION_ID)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"model": f"openrouter/{KIMI}"}))
        argv = self.launch(action="resume", session_id=SESSION_ID)
        self.assertNotIn("--model", argv)
        self.assertIn(str(yolodesk_agent.PI_EXTENSION), argv)

    def test_nothing_runs_on_openrouter_while_it_is_off(self):
        path = local_sessions.session_metadata_path(SESSION_ID)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"model": f"openrouter/{KIMI}"}))
        auth = self.tmp / "pi" / "auth.json"
        auth.parent.mkdir()
        auth.write_text("{}")
        marker = self.tmp / "off"
        marker.touch()
        with patch.object(ai_usage, "OPENROUTER_OFF_MARKER", marker):
            for job in ({"action": "start", "prompt": "", "model": f"openrouter/{KIMI}"},
                        {"action": "resume", "session_id": SESSION_ID}):
                with self.subTest(job["action"]), self.assertRaisesRegex(ValueError, "turned off"):
                    self.launch(**job)
            with patch.object(yolodesk_agent.shutil, "which", return_value="/usr/bin/pi"), \
                    patch.object(yolodesk_agent.subprocess, "run") as run, \
                    patch.dict(yolodesk_agent._openrouter):
                self.assertEqual(yolodesk_agent.openrouter_models(), [])
                run.assert_not_called()

    def test_model_list_is_read_from_pi(self):
        output = ("provider    model                    context\n"
                  f"openrouter  {KIMI}  1.0M\nother  a/b  1M\nopenrouter  z-ai/glm:free  1M\n")
        with patch.object(yolodesk_agent.subprocess, "run", return_value=SimpleNamespace(stdout=output)):
            self.assertEqual(yolodesk_agent.list_openrouter_models(), [KIMI, "z-ai/glm:free"])

    def test_model_list_is_updated_when_the_key_changes(self):
        runs = []

        def run(command, **_kwargs):
            runs.append(command[1])
            return SimpleNamespace(stdout=f"openrouter {KIMI} 1M\n")

        auth = self.tmp / "pi" / "auth.json"
        with patch.object(yolodesk_agent.shutil, "which", return_value="/usr/bin/pi"), \
                patch.object(yolodesk_agent.subprocess, "run", side_effect=run), \
                patch.dict(yolodesk_agent._openrouter):
            os.environ.pop("OPENROUTER_API_KEY", None)
            self.assertEqual(yolodesk_agent.openrouter_models(), [])
            self.assertEqual(runs, [])
            auth.parent.mkdir()
            auth.write_text("{}")
            for _ in range(2):
                self.assertEqual(yolodesk_agent.openrouter_models(), [KIMI])
            self.assertEqual(runs, ["update", "--offline"])
            os.utime(auth, (1, 1))
            yolodesk_agent.openrouter_models()
            self.assertEqual(runs, ["update", "--offline"] * 2)


class KeyTests(TempDirTestCase):
    def vm(self):
        vm = vm_manager.ManagedVM("default", data_dir=self.tmp / "data", runtime_dir=self.tmp / "run",
                                  guest_agent_dir=self.tmp / "agent", internal_port=0)
        vm._state, vm._ssh_port = "ready", 2222
        return vm

    def test_key_goes_through_stdin_only(self):
        vm = self.vm()
        with patch.object(vm, "_remote") as remote, patch.object(vm, "backup_agent_credentials") as backup, \
                patch.object(vm, "log") as log:
            vm.set_openrouter_key(f" {KEY}\n")
            backup.assert_called_once_with()
            self.assertEqual(remote.call_args.kwargs["input_data"], KEY.encode())
            self.assertNotIn(KEY, remote.call_args.args[0])
            self.assertNotIn(KEY, str(log.call_args_list))
            for bad in ("!rm -rf /", "$HOME", "sk-ant-0123456789abcdef", f"{KEY}\n!x", None):
                with self.assertRaisesRegex(ValueError, "not an OpenRouter API key"):
                    vm.set_openrouter_key(bad)
            remote.side_effect = subprocess.CalledProcessError(1, "ssh", stderr=b"OpenRouter rejected the key.\n")
            with self.assertRaisesRegex(ValueError, "rejected the key"):
                vm.set_openrouter_key(KEY)
        self.assertIn(".pi/agent/auth.json", vm_manager._AUTH_CREDENTIAL_FILES)

    def run_script(self, key):
        """The script run in the VM, with OpenRouter and the Pi check faked."""
        fake = ("import urllib.request, contextlib, pathlib\n"
                "urllib.request.urlopen = lambda *a, **k: contextlib.nullcontext()\n"
                "pathlib.Path.exists = lambda self: True\n")
        return subprocess.run([sys.executable, "-c", fake + vm_manager._OPENROUTER_KEY_SCRIPT], input=key, text=True,
                              capture_output=True, env={"HOME": str(self.tmp), "PATH": os.environ["PATH"]}, timeout=30)

    def test_script_changes_only_the_openrouter_entry(self):
        auth = self.tmp / ".pi" / "agent" / "auth.json"
        self.assertEqual(self.run_script(KEY).returncode, 0)
        self.assertEqual(json.loads(auth.read_text()), {"openrouter": {"type": "api_key", "key": KEY}})
        self.assertEqual(auth.stat().st_mode & 0o777, 0o600)
        auth.write_text(json.dumps({"openai": {"type": "api_key", "key": "k"}, "openrouter": {"key": "old"}}))
        self.assertEqual(self.run_script("").returncode, 0)
        self.assertEqual(json.loads(auth.read_text()), {"openai": {"type": "api_key", "key": "k"}})
        auth.write_text("damaged")
        result = self.run_script(KEY)
        self.assertEqual((result.returncode, auth.read_text()), (1, "damaged"))
        self.assertIn("not changing it", result.stderr)


class PageTests(unittest.TestCase):
    def test_page_script_parses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = render_ui_html()
        script = page[page.rindex("<script>") + len("<script>"):page.rindex("</script>")]
        result = subprocess.run([node, "--check", "-"], input=script, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_preset_name_is_suggested_from_the_model(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = UI_HTML
        source = page[page.index("function openrouterPresetName("):page.index("function editOpenrouterPreset(")]
        result = subprocess.run([node, "-e", source + f"""
console.log(JSON.stringify(['{KIMI}', 'z-ai/glm-5.1:free', ''].map(openrouterPresetName)));"""],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), ["or-kimi", "or-glm-5.1-free", ""])

    def test_openrouter_model_suggestions_filter_case_insensitively(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = UI_HTML
        source = page[page.index("function openrouterModelMatches("):page.index("function closeOpenrouterModelSuggestions(")]
        result = subprocess.run([node, "-e", """
let openrouterSettings = {models: ["anthropic/claude-sonnet", "openai/gpt-5"]};
""" + source + """
console.log(JSON.stringify([
  openrouterModelMatches("CLAUDE"),
  openrouterModelMatches("gpt"),
  openrouterModelMatches("")
]));
"""], capture_output=True, text=True, timeout=30)
        self.assertEqual(
            json.loads(result.stdout),
            [["anthropic/claude-sonnet"], ["openai/gpt-5"], ["anthropic/claude-sonnet", "openai/gpt-5"]],
        )

    def test_openrouter_model_suggestion_can_be_selected(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = UI_HTML
        source = page[page.index("function openrouterModelMatches("):page.index("function editOpenrouterPreset(")]
        result = subprocess.run([node, "-e", """
let openrouterSettings = {models: ["anthropic/claude-sonnet", "openai/gpt-5"]};
let openrouterModelSuggestions = [];
let openrouterModelSuggestionIndex = -1;
const attributes = {};
const input = {
  value: "claude",
  setAttribute: (name, value) => { attributes[name] = value; },
  removeAttribute: name => { delete attributes[name]; },
  focus: () => {},
  setSelectionRange: (start, end) => { input.selection = [start, end]; }
};
const list = {hidden: true, innerHTML: "", replaceChildren() { this.innerHTML = ""; }};
const document = {getElementById: id => id === "or-preset-model" ? input
  : id === "or-model-suggestions" ? list : null};
function esc(value) { return String(value); }
""" + source + """
renderOpenrouterModelSuggestions();
const visible = !list.hidden && list.innerHTML.includes("anthropic/claude-sonnet");
applyOpenrouterModelSuggestion(0);
console.log(JSON.stringify({visible, value: input.value, hidden: list.hidden, expanded: attributes["aria-expanded"]}));
"""], capture_output=True, text=True, timeout=30)
        self.assertEqual(
            json.loads(result.stdout),
            {"visible": True, "value": "anthropic/claude-sonnet", "hidden": True, "expanded": "false"},
        )


if __name__ == "__main__":
    unittest.main()
