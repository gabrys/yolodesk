import base64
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
import uuid

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT.parent / "yolodesk-agent"
EXTENSION = AGENT / "pi_yolodesk_extension.js"

with patch.object(sys, "path", [str(AGENT), str(ROOT), *sys.path]):
    import copilot_aap_hook
    import local_sessions
    from yolodesk_server.common import SESSION_RUNTIMES
    from yolodesk_server.page import UI_HTML, ui_agent_presets_json
    from yolodesk_server.usage import HOST_ACTIVE_SECONDS, UsageCache
    import yolodesk_agent

SESSION_ID = "0cb916db-26aa-40f2-86b5-1ba81b225fd2"
NEW_ID = "11111111-1111-4111-8111-111111111111"
PI_ARGS = ["/usr/bin/pi", "--no-extensions", "--extension", str(EXTENSION), "--no-mcp", "--no-approve", "--offline",
           "--tools", "read,bash,edit,write", "--model", "yolodesk/maple"]


def message(role, **fields):
    return {"type": "message", "message": {"role": role, **fields}}


class PiTestCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "pi"
        workspaces = patch.object(local_sessions, "WORKSPACE_ROOT", self.tmp / "yolo")
        workspaces.start()
        self.addCleanup(workspaces.stop)
        env = patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(self.root), "XDG_STATE_HOME": str(self.tmp / "state")})
        env.start()
        self.addCleanup(env.stop)

    def write_session(self, *entries, identifier=SESSION_ID, cwd="/srv/app"):
        directory = self.root / "sessions" / "--srv-app--"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"2026-12-27T20-00-00-000Z_{identifier}.jsonl"
        header = {"type": "session", "version": 3, "id": identifier, "cwd": cwd}
        path.write_text("".join(json.dumps(entry) + "\n" for entry in (header, *entries)))
        return path

    def write_live(self, pid, **fields):
        directory = self.tmp / "state" / "yolodesk-agent" / "pi-live"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": SESSION_ID, **fields}))


class PiSessionTests(PiTestCase):
    def test_closed_session_is_named_after_its_prompt_or_name(self):
        prompt = [{"type": "text", "text": '{"project": "demo"}\n\nFix the\nlogin\n\nSession metadata file: /x.json'}]
        self.write_session(message("system", content=""), message("user", content=prompt),
                           message("assistant", stopReason="stop"))
        self.write_session(identifier=NEW_ID)  # no messages
        self.write_session(message("user", content="review"), identifier=NEW_ID.replace("1", "2"),
                           cwd="/tmp/yolodesk-review-x")
        rows = local_sessions.pi(self.root)
        self.assertEqual([(r["runtime"], r["session_id"], r["cwd"], r["name"]) for r in rows],
                         [("pi", SESSION_ID, "/srv/app", "Fix the login")])
        self.assertNotIn("activity", rows[0])
        self.write_session(message("user", content="hi"), {"type": "session_info", "name": "Login bug"})
        self.assertEqual(local_sessions.pi(self.root)[0]["name"], "Login bug")

    def test_running_session_reports_pane_and_activity(self):
        pane = local_sessions.Pane("1:%3", os.getpid())
        self.write_live(os.getpid(), cwd="/srv/app")
        # Before the model's first reply there is no session file.
        row, = local_sessions.pi(self.root, [pane])
        self.assertEqual((row["session_id"], row["tmux_pane"], row["cwd"]), (SESSION_ID, "1:%3", "/srv/app"))
        for last, activity in ((message("user", content="hi"), "working"),
                               (message("assistant", stopReason="toolUse"), "working"),
                               (message("toolResult", content=[]), "working"),
                               (message("assistant", stopReason="aborted"), "ready")):
            self.write_session(message("user", content="hi"), last)
            local_sessions.pi_session.cache_clear()
            row, = local_sessions.pi(self.root, [pane])
            self.assertEqual((row["tmux_pane"], row["activity"]), ("1:%3", activity))

    def test_live_record_of_an_earlier_process_is_ignored(self):
        self.write_live(os.getpid(), procStart="1")
        self.assertIsNone(local_sessions.pi_live_id(self.root, local_sessions.Pane("1:%3", os.getpid())))

    def test_cleanup_removes_a_hidden_session(self):
        path = self.write_session(message("user", content="hi"))
        meta = local_sessions.session_metadata_path(SESSION_ID)
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({"hidden": True}))
        with patch.object(local_sessions, "is_running", return_value=False):
            yolodesk_agent.cleanup_hidden_sessions()
        self.assertFalse(path.exists())
        self.assertFalse(meta.exists())

    def test_server_accepts_pi_sessions(self):
        self.assertEqual(SESSION_RUNTIMES, local_sessions.SESSION_RUNTIMES)


class PiLaunchTests(PiTestCase):
    def launch(self, session_cwd="~", props={"is_sleeping": False}, **job):
        launched = []

        def fake_tmux(*args):
            launched.append(args)
            return "123:%7\n"

        with (
            patch.object(local_sessions, "collect", return_value=[
                {"runtime": "pi", "session_id": SESSION_ID, "name": "x", "cwd": session_cwd}]),
            patch.object(local_sessions, "is_running", return_value=False),
            patch.object(yolodesk_agent.shutil, "which", return_value="/usr/bin/pi"),
            patch.object(yolodesk_agent.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
            patch.object(yolodesk_agent, "preview_tmux", side_effect=fake_tmux),
            patch.object(yolodesk_agent, "server_props", return_value=props),
            patch.object(yolodesk_agent, "available_ram_gb", return_value=3.0),
            patch.object(yolodesk_agent.uuid, "uuid4", return_value=uuid.UUID(NEW_ID)),
        ):
            yolodesk_agent.launch_session({"id": "a" * 32, "runtime": "pi", **job})
        return json.loads(base64.urlsafe_b64decode(launched[-1][-1]))

    def test_start_runs_in_home_with_the_gate(self):
        metadata = {"directories": [str(self.tmp)]}
        cwd, argv = self.launch(action="start", prompt="Fix it", model="maple", metadata=metadata)
        self.assertEqual(cwd, os.path.expanduser("~"))
        self.assertEqual(argv[:-1], [*PI_ARGS, "--session-id", NEW_ID, "--"])
        self.assertIn("\n\nFix it\n\nSession metadata file: ", argv[-1])
        cwd, argv = self.launch(action="start", prompt="@notes")
        self.assertEqual((cwd, argv[-2:]), (os.path.expanduser("~"), ["--", " @notes"]))

    def test_resume_returns_to_the_session_directory(self):
        cwd, argv = self.launch(str(self.tmp), action="resume", session_id=SESSION_ID, prompt="Go on")
        self.assertEqual((cwd, argv), (str(self.tmp), [*PI_ARGS, "--session", SESSION_ID, "--", "Go on"]))
        with self.assertRaisesRegex(ValueError, "no longer exists"):
            self.launch("/nonexistent", action="resume", session_id=SESSION_ID)

    def test_no_start_without_the_extension_or_with_another_model(self):
        with patch.object(yolodesk_agent, "PI_EXTENSION", self.tmp / "missing.js"):
            with self.assertRaisesRegex(ValueError, "extension is missing"):
                self.launch(action="start", prompt="")
            with self.assertRaisesRegex(ValueError, "extension is missing"):
                self.launch(str(self.tmp), action="resume", session_id=SESSION_ID)
        with self.assertRaisesRegex(ValueError, "Unknown session model"):
            self.launch(action="start", prompt="", model="other")


    def test_no_start_without_the_model_server_or_memory_to_wake_it(self):
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.launch(props=None, action="start", prompt="")
        with self.assertRaisesRegex(ValueError, "needs 6.5 GB of free memory, but only 3.0 GB"):
            self.launch(props={"is_sleeping": True}, action="start", prompt="")

    def test_minicpm_starts_and_resumes_on_its_own_server(self):
        for job in ({"action": "start", "prompt": "Hi", "model": "minicpm", "metadata": {"project": "demo"}},
                    {"action": "resume", "session_id": NEW_ID}):
            with patch.object(sys.modules[__name__], "SESSION_ID", NEW_ID):
                _, argv = self.launch(**job)
            self.assertEqual(argv[argv.index("--model") + 1], "yolodesk-minicpm/minicpm")
        with self.assertRaisesRegex(ValueError, "MiniCPM5 needs 10.5 GB"):
            self.launch(props={"is_sleeping": True}, action="start", prompt="", model="minicpm")

    def test_nope_needs_only_its_marker(self):
        marker = self.tmp / "nope"
        metadata = {"project": "demo"}
        with patch.object(yolodesk_agent, "NOPE_MARKER", marker):
            with self.assertRaisesRegex(ValueError, "not installed"):
                self.launch(props=None, action="start", prompt="", model="nope")
            marker.touch()
            for job in ({"action": "start", "prompt": "Hi", "model": "nope", "metadata": metadata},
                        {"action": "resume", "session_id": NEW_ID}):
                with patch.object(sys.modules[__name__], "SESSION_ID", NEW_ID):
                    _, argv = self.launch(props=None, **job)
                self.assertEqual(argv[argv.index("--model") + 1], "yolodesk-nope/nope")


class LocalModelAvailabilityTests(PiTestCase):
    def test_agent_offers_local_models_only_with_pi_and_when_ready(self):
        marker = self.tmp / "nope"
        marker.touch()
        missing = self.tmp / "missing"
        for pi, props, nope, models in (
            ("/usr/bin/pi", {}, missing, ["maple"]), ("/usr/bin/pi", None, missing, []),
            ("/usr/bin/pi", None, marker, ["nope"]), ("/usr/bin/pi", {}, marker, ["maple", "nope"]),
            (None, {}, marker, []),
        ):
            with (patch.object(yolodesk_agent.shutil, "which", return_value=pi),
                  patch.object(yolodesk_agent, "NOPE_MARKER", nope),
                  patch.object(yolodesk_agent, "server_props",
                               side_effect=lambda model: props if model == "maple" else None)):
                self.assertEqual(yolodesk_agent.local_models(), models)
        with patch.dict(yolodesk_agent.LOCAL_SERVERS, {"maple": ("Maple", "http://127.0.0.1:1", 6.5)}):
            self.assertIsNone(yolodesk_agent.server_props("maple"))

    def test_server_passes_on_models_of_active_hosts(self):
        now = [1000.0]
        cache = UsageCache(clock=lambda: now[0])

        def report(**fields):
            cache.ingest({"hostname": "vm", "measured_at": now[0], "usage_measured_at": None, "providers": {},
                          "runtimes": [], "local_models": [], **fields})

        report(local_models=["maple"])
        self.assertEqual(cache.snapshot()["local_models"], ["maple"])
        now[0] += HOST_ACTIVE_SECONDS + 1
        self.assertEqual(cache.snapshot()["local_models"], [])
        for bad in (None, "maple", [1], ["a b"]):
            with self.assertRaisesRegex(ValueError, "Invalid local models"):
                report(local_models=bad)

    def test_agent_reports_installed_runtimes(self):
        with patch.object(yolodesk_agent.shutil, "which", side_effect=lambda name: name in ("agy", "claude") and name), \
                patch.object(yolodesk_agent.os, "access", return_value=False) as access:
            self.assertEqual(yolodesk_agent.installed_runtimes(), ["claude", "antigravity"])
            access.return_value = True  # the codex bundled with its app server
            self.assertEqual(yolodesk_agent.installed_runtimes(), ["codex", "claude", "antigravity"])

    def test_server_passes_on_runtimes_of_active_hosts(self):
        now = [1000.0]
        cache = UsageCache(clock=lambda: now[0])

        def report(hostname, **fields):
            cache.ingest({"hostname": hostname, "measured_at": now[0], "usage_measured_at": None, "providers": {},
                          "local_models": [], **fields})

        self.assertIsNone(cache.snapshot()["runtimes"])
        report("vm", runtimes=["codex"])
        self.assertEqual(cache.snapshot()["runtimes"], ["codex"])
        # Usage of an agent that no host has any more is left out.
        usage = {"usage_measured_at": now[0], "providers": {
            key: {"name": key, "groups": [], "error": "Signed out"} for key in ("claude", "codex", "openrouter")}}
        now[0] += 1
        report("vm", **usage, runtimes=["codex", "pi"])
        self.assertEqual(list(cache.snapshot()["data"]["providers"]), ["codex", "openrouter"])
        now[0] += 1
        report("vm", runtimes=["codex"])
        report("laptop", runtimes=["claude", "codex"])
        self.assertEqual(cache.snapshot()["runtimes"], ["claude", "codex"])
        now[0] += 1
        for bad in (None, "codex", ["other"], [1]):
            with self.assertRaisesRegex(ValueError, "Invalid runtimes"):
                report("vm", runtimes=bad)

    def test_server_passes_on_the_models_of_a_runtime_when_all_its_hosts_list_them(self):
        now = [1000.0]
        cache = UsageCache(clock=lambda: now[0])

        def models(hostname, runtimes, **fields):
            now[0] += 1
            agy = {"name": "agy", "error": None, "groups": [{"name": "Gemini", "windows": []}]}
            cache.ingest({"hostname": hostname, "measured_at": now[0], "usage_measured_at": now[0],
                          "providers": {"agy": agy}, "local_models": [], "runtimes": runtimes, **fields})
            return cache.snapshot()["data"]["providers"]["agy"].get("models")

        self.assertIsNone(models("vm", ["antigravity"]))
        self.assertEqual(models("vm", ["antigravity"], runtime_models={"antigravity": ["b", "a"]}), ["a", "b"])
        self.assertEqual(models("laptop", ["codex"]), ["a", "b"])
        self.assertIsNone(models("laptop", ["antigravity"]))
        self.assertEqual(models("laptop", ["antigravity"], runtime_models={"antigravity": ["c"]}), ["a", "b", "c"])
        for bad in (None, [], {"other": ["a"]}, {"antigravity": []}, {"antigravity": "a"}, {"antigravity": ["a b"]}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Invalid runtime models"):
                models("vm", ["antigravity"], runtime_models=bad)

    def test_launcher_marks_presets_whose_model_is_not_offered(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        source = UI_HTML[UI_HTML.index("function agentPresetUsage("):UI_HTML.index("function usagePaceClass(")]
        script = f"""const AGENT_PRESETS = {ui_agent_presets_json()};
let usage = null;
let covering = [];
const groupsForModel = () => covering;
{source}
const group = {{windows: []}};
const seen = [];
for (const [models, groups, covers] of [
  [["gemini-4-hydrogen-medium"], [group], []], [["other"], [group], [group]], [undefined, [group], []],
  [undefined, [group], [group]], [undefined, [], []]]) {{
  covering = covers;
  usage = {{data: {{providers: {{agy: {{models, groups}}}}}}}};
  seen.push(Boolean(agentPresetUsage("gemini").unavailable));
}}
console.log(JSON.stringify(seen));"""
        result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [False, True, True, False, False])

    def test_launcher_shows_only_available_presets(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = UI_HTML
        source = page[page.index("function runtimeInstalled("):page.index("function agentPresetUsage(")]
        script = f"""const AGENT_PRESETS = {ui_agent_presets_json()};
let usage = null;
{source}
const seen = [];
for (usage of [null, {{data: null, local_models: []}}, {{data: null, local_models: ["maple"]}},
               {{data: {{providers: {{}}}}, local_models: ["maple"]}},
               {{data: null, runtimes: null}}, {{data: null, runtimes: ["codex"]}}, {{data: null, runtimes: []}}])
  seen.push(["maple", "codex", "copilot"].map(agentPresetAvailable));
console.log(JSON.stringify(seen));"""
        result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [
            [False, True, True], [False, True, True], [True, True, True], [True, False, False],
            [False, True, True], [False, True, False], [False, False, False],
        ])


class PiGateTests(PiTestCase):
    def test_hook_tags_requests_as_pi_with_its_model(self):
        bodies = []

        def http(method, url, token, body, key, timeout):
            bodies.append(body)
            return {"id": "r1", "status": "denied"}

        event = {"toolName": "read", "toolArgs": {"path": "a"}, "sessionId": SESSION_ID, "cwd": "/srv", "model": "maple"}
        copilot_aap_hook.decide(event, "http://127.0.0.1:1", "tok", runtime="pi", http=http)
        self.assertEqual(bodies[0]["context"],
                         {"runtime": "pi", "session_id": SESSION_ID, "cwd": "/srv", "model": "maple"})
        out = io.StringIO()
        with patch.object(copilot_aap_hook, "config_path", return_value=self.tmp / "missing.json"):
            copilot_aap_hook.main(io.StringIO(json.dumps(event)), out, runtime="pi")
        self.assertEqual(json.loads(out.getvalue())["permissionDecision"], "deny")

    def node(self, script):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        module = self.tmp / "extension.mjs"
        shutil.copy(EXTENSION, module)
        result = subprocess.run([node, "--input-type=module", "-e",
                                 f"import * as x from {json.dumps(module.as_uri())};\n{script}"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_only_an_explicit_allow_passes(self):
        def answer(code):
            return ["/bin/sh", "-c", code]

        cases = [
            (answer("""echo '{"permissionDecision": "allow"}'"""), True),
            (answer("""echo '{"permissionDecision": "deny"}'"""), False),
            (answer("""echo '{"permissionDecision": "allow"}'; exit 1"""), False),
            (answer("echo broken"), False),
            (answer("echo null"), False),
            (answer("true"), False),
            (["/nonexistent"], False),
        ]
        results = self.node(f"""const out = [];
for (const command of {json.dumps([command for command, _ in cases])})
  out.push((await x.askYolodesk({{toolName: "bash"}}, undefined, command)).allowed);
const abort = new AbortController();
setTimeout(() => abort.abort(), 50);
out.push((await x.askYolodesk({{}}, abort.signal, ["/bin/sleep", "20"])).allowed);
console.log(JSON.stringify(out));""")
        self.assertEqual(results, [*(allowed for _, allowed in cases), False])

    def test_nope_streams_a_refusal(self):
        events, refusals, result = self.node("""const events = [];
const stream = x.refuse({ id: "nope", api: "a", provider: "p" });
for await (const event of stream) events.push(event);
console.log(JSON.stringify([events, x.REFUSALS, await stream.result()]));""")
        self.assertEqual([event["type"] for event in events],
                         ["start", "text_start", "text_delta", "text_end", "done"])
        self.assertIn(events[2]["delta"], refusals)
        self.assertEqual(events[-1]["message"]["content"], [{"type": "text", "text": events[2]["delta"]}])
        self.assertEqual(result, events[-1]["message"])

    def test_openrouter_requests_have_no_output_limit(self):
        # The registered handler gets the payload, so this also covers the wiring.
        cases = [
            ("openrouter", {"model": "m", "max_completion_tokens": 943718}, {"model": "m"}),
            ("openrouter", {"model": "m", "max_tokens": 8192}, {"model": "m"}),
            ("openrouter", {"model": "m"}, {"model": "m"}),
            ("yolodesk", {"max_completion_tokens": 943718}, None),
        ]
        results = self.node(f"""const handlers = {{}};
x.default({{registerProvider() {{}}, on: (name, handler) => {{ handlers[name] = handler; }}}});
console.log(JSON.stringify({json.dumps([case[:2] for case in cases])}.map(([provider, payload]) =>
  handlers.before_provider_request({{payload}}, {{model: {{provider}}}}) ?? null)));""")
        self.assertEqual(results, [expected for _, _, expected in cases])


if __name__ == "__main__":
    unittest.main()
