import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from yolodesk_server.approvals import REVIEW_JOB_TIMEOUT, REVIEW_LEASE_SECONDS
from yolodesk_server.reviewers import REVIEW_CANDIDATES, SIMPLE_SCRIPT_HINT, normalize_review, run_python_review

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "yolodesk-agent"), *sys.path]):
    import review_python


CONVERSATION_ID = "b9db02e6-7be4-4739-89bd-84ee62856228"


def review(agent, code="print(1)", **options):
    """Review as the agent does for a job naming this reviewer."""
    cli, _, model = REVIEW_CANDIDATES[agent]
    return review_python.review(code, cli=cli, model=model, **options)


class ReviewerResponseTests(unittest.TestCase):
    def run_agent(self, payload, agent="claude"):
        # As printed by `agy --output-format json`.
        output = json.dumps({"conversation_id": CONVERSATION_ID, "status": "SUCCESS", "response": json.dumps(payload)})
        with patch.object(review_python, "_find_bin", return_value="agy"), patch.object(
            review_python.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, output, ""),
        ) as run:
            verdict = review(agent)
            cmd, clean = (call.args[0] for call in run.call_args_list)
            self.assertEqual(cmd[0], "agy")
            self.assertIn("--sandbox", cmd)
            self.assertIn('"toolPermission":"strict"', cmd[cmd.index("--settings") + 1])
            self.assertEqual(cmd[cmd.index("--model") + 1], REVIEW_CANDIDATES[agent][2])
            self.assertEqual(clean, ["agy", "conversations", "clean", "--yes", CONVERSATION_ID])
            return verdict

    def test_every_reviewer_uses_a_known_cli(self):
        self.assertEqual({cli for cli, _, _ in REVIEW_CANDIDATES.values()}, set(review_python.REVIEWER_CLIS))
        with self.assertRaisesRegex(ValueError, "Unsupported reviewer CLI"):
            review_python.review("print(1)", cli="other", model="")

    def test_finds_the_verdict_in_surrounding_text(self):
        verdict = '{"decision": "accept", "explanation": "Uses {}.", "deny_reason": ""}'
        for text in (verdict, f"Warning: run /login.{verdict}", f"```json\n{verdict}\n```", f'{{"a": 1}} {{x {verdict}'):
            with self.subTest(text=text):
                self.assertEqual(review_python._text_verdict(text), json.loads(verdict))
        for text in ("", "No.", '{"a": 1}', "{" * 5):
            with self.subTest(text=text):
                self.assertIsNone(review_python._text_verdict(text))

    def test_a_failed_agy_review_deletes_its_conversation_too(self):
        output = json.dumps({"conversation_id": CONVERSATION_ID, "status": "ERROR", "response": ""})
        for deleted in (subprocess.CompletedProcess([], 0, "", ""), OSError("broken")):
            with self.subTest(deleted=deleted), patch.object(review_python, "_find_bin", return_value="agy"), \
                    patch.object(review_python.logging, "warning") as warning, patch.object(
                review_python.subprocess, "run",
                side_effect=[subprocess.CompletedProcess([], 1, output, "quota exceeded"), deleted],
            ) as run:
                self.assertIn("quota exceeded", review("gemini")["deny_reason"])
                self.assertEqual(run.call_args.args[0][-1], CONVERSATION_ID)
                self.assertEqual(warning.called, isinstance(deleted, OSError))

    def test_both_models_preserve_separate_fields(self):
        for agent in ("claude", "gemini"):
            for decision, reason in (("accept", ""), ("reject", "Uses eval. Replace it with json.loads.")):
                with self.subTest(agent=agent, decision=decision):
                    payload = {"decision": decision, "explanation": "Parses input.", "deny_reason": reason}
                    self.assertEqual(self.run_agent(payload, agent), payload)

    def test_confidence_is_passed_on_but_optional(self):
        for decision, reason in (("accept", ""), ("reject", "Uses eval.")):
            base = {"decision": decision, "explanation": "Parses input.", "deny_reason": reason}
            for confidence in ("high", "low"):
                with self.subTest(decision=decision, confidence=confidence):
                    result = self.run_agent({**base, "confidence": confidence})
                    self.assertEqual(result, {**base, "confidence": confidence})
                    self.assertEqual(normalize_review(result)["confidence"], confidence)
            for confidence in ("medium", None, ["high"]):
                with self.subTest(decision=decision, confidence=confidence):
                    self.assertEqual(self.run_agent({**base, "confidence": confidence}), base)
                    self.assertNotIn("confidence", normalize_review({**base, "confidence": confidence}))

    def test_claude_code_runs_locked_down_claude(self):
        payload = {"decision": "reject", "explanation": "Runs curl | sh.", "deny_reason": "Downloads and runs code. Drop it."}
        # `claude -p --json-schema` puts the verdict in structured_output.
        output = json.dumps({"result": "", "structured_output": payload})
        with patch.object(review_python, "_find_bin", return_value="claude"), patch.object(
            review_python.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, output, ""),
        ) as run:
            self.assertEqual(review("claude-code"), payload)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:2], ["claude", "--print"])
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        for flag in ("--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--json-schema"):
            self.assertIn(flag, cmd)
        self.assertNotEqual(run.call_args.kwargs["cwd"], None)
        with patch.object(review_python, "_find_bin", return_value=None):
            result = review("claude-code")
        self.assertIn("claude was not found", result["deny_reason"])

    def test_codex_runs_without_tools_or_user_config(self):
        payload = {"decision": "accept", "explanation": "Prints 1.", "deny_reason": ""}

        def run(cmd, **kwargs):
            schema = json.loads((Path(kwargs["cwd"]) / cmd[cmd.index("--output-schema") + 1]).read_text())
            self.assertIs(schema["additionalProperties"], False)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

        with patch.object(review_python, "_find_bin", return_value="codex"), patch.object(
            review_python.subprocess, "run", side_effect=run,
        ) as called:
            self.assertEqual(review("codex"), payload)
        cmd = called.call_args.args[0]
        self.assertEqual(cmd[:2], ["codex", "exec"])
        for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        disabled = {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--disable"}
        self.assertLessEqual({"shell_tool", "unified_exec", "hooks", "apps", "plugins"}, disabled)
        self.assertEqual(cmd[cmd.index("--model") + 1], REVIEW_CANDIDATES["codex"][2])
        with patch.object(review_python, "_find_bin", return_value=None), patch.object(
            review_python.ai_usage, "bundled_codex", return_value=None,
        ):
            result = review("codex")
        self.assertIn("codex was not found", result["deny_reason"])

    def test_copilot_runs_without_tools_and_deletes_its_session(self):
        payload = {"decision": "accept", "explanation": "Prints 1.", "deny_reason": ""}
        with TemporaryDirectory() as home:
            def run(cmd, **kwargs):
                (Path(home) / "session-state" / cmd[cmd.index("--session-id") + 1]).mkdir(parents=True)
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

            (Path(home) / "session-state" / "other").mkdir(parents=True)
            with patch.object(review_python, "_find_bin", return_value="copilot"), patch.dict(
                review_python.os.environ, {"COPILOT_HOME": home},
            ), patch.object(review_python.subprocess, "run", side_effect=run) as called:
                self.assertEqual(review("copilot"), payload)
            self.assertEqual([p.name for p in (Path(home) / "session-state").iterdir()], ["other"])
        cmd = called.call_args.args[0]
        for flag in ("--available-tools=", "--disable-builtin-mcps", "--no-custom-instructions"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], REVIEW_CANDIDATES["copilot"][2])

    def test_openrouter_runs_the_exact_model_in_locked_down_pi(self):
        payload = {"decision": "accept", "explanation": "Prints 1.", "deny_reason": ""}
        self.assertTrue(review_python.PI_REVIEW_EXTENSION.is_file())
        models = {name: model for name, (cli, _, model) in REVIEW_CANDIDATES.items() if cli == "pi"}
        self.assertTrue(models)
        for agent, model in models.items():
            for listed in (model, f"{model}-mini"):
                with self.subTest(agent=agent, listed=listed):
                    calls = []

                    def run(cmd, **kwargs):
                        calls.append(cmd)
                        listing = f"provider  model  context\nopenrouter  {listed}  1M\n"
                        return subprocess.CompletedProcess(
                            cmd, 0, listing if "--list-models" in cmd else json.dumps(payload), "")

                    with patch.object(review_python, "_find_bin", return_value="pi"), patch.object(
                        review_python.subprocess, "run", side_effect=run,
                    ):
                        result = review(agent)
                    if listed != model:
                        self.assertIn(f"does not offer {model}", result["deny_reason"])
                        self.assertEqual(len(calls), 1)
                        continue
                    self.assertEqual(result, payload)
                    cmd = calls[1]
                    self.assertEqual(cmd[cmd.index("--model") + 1], f"openrouter/{model}")
                    self.assertEqual(cmd[cmd.index("--extension") + 1], str(review_python.PI_REVIEW_EXTENSION))
                    for flag in ("--print", "--no-session", "--no-tools", "--no-mcp", "--no-extensions",
                                 "--no-context-files", "--no-approve"):
                        self.assertIn(flag, cmd)

    def test_openrouter_requests_avoid_providers_that_store_the_script(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        with TemporaryDirectory() as tmp:
            module = Path(tmp) / "extension.mjs"
            shutil.copy(review_python.PI_REVIEW_EXTENSION, module)
            script = f"""import extension from {json.dumps(module.as_uri())};
let handler;
extension({{on: (name, fn) => {{ if (name === "before_provider_request") handler = fn; }}}});
console.log(JSON.stringify(handler({{payload: {{model: "m", max_tokens: 1, max_completion_tokens: 2}}}})));"""
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         {"model": "m", "provider": {"zdr": True, "data_collection": "deny"}})

    def test_invalid_response_fails_closed(self):
        for payload in (
            {"decision": "accept", "comment": "Safe"},
            {"decision": "accept", "explanation": {}, "deny_reason": ""},
            {"decision": "accept", "explanation": "Prints 1.", "deny_reason": "Unsafe"},
            {"decision": "reject", "explanation": "Uses eval.", "deny_reason": ""},
        ):
            with self.subTest(payload=payload):
                result = self.run_agent(payload)
                self.assertEqual(result["decision"], "reject")
                self.assertEqual(set(result), {"decision", "explanation", "deny_reason"})
                self.assertTrue(result["deny_reason"])

    def test_operational_errors_keep_response_shape(self):
        expected = {"decision", "explanation", "deny_reason"}
        self.assertEqual(set(review("gemini", "")), expected)
        with patch.object(review_python, "_find_bin", return_value=None):
            self.assertEqual(set(review("gemini")), expected)
        with patch.object(review_python, "_find_bin", return_value="agy"), patch.object(
            review_python.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", review_python.REVIEW_TIMEOUT_SECONDS),
        ):
            result = review("gemini")
            self.assertEqual(set(result), expected)
            self.assertEqual(result["decision"], "reject")
            with self.assertRaisesRegex(RuntimeError, "Review timed out"):
                review("gemini", raise_on_failure=True)

    def test_server_limits_outlast_the_reviewer(self):
        self.assertLess(review_python.REVIEW_TIMEOUT_SECONDS, REVIEW_LEASE_SECONDS)
        self.assertLess(REVIEW_LEASE_SECONDS, REVIEW_JOB_TIMEOUT)
        payload = {"decision": "accept", "explanation": "Prints 1.", "deny_reason": ""}
        with patch.object(
            subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
        ) as run:
            run_python_review(["reviewer"], "print(1)")
        self.assertLess(review_python.REVIEW_TIMEOUT_SECONDS, run.call_args.kwargs["timeout"])

    def test_ui_keeps_description_out_of_deny_reason(self):
        payload = {"decision": "reject", "explanation": "Evaluates input.", "deny_reason": "Uses eval. Use json.loads instead."}
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), "")):
            result = run_python_review(["reviewer"], "eval(data)")
        self.assertEqual(result["explanation"], payload["explanation"])
        self.assertEqual(result["deny_reason"], payload["deny_reason"] + " " + SIMPLE_SCRIPT_HINT)
        self.assertNotIn(payload["explanation"], result["deny_reason"])

    def test_ui_acceptance_has_no_deny_hint(self):
        payload = {"decision": "accept", "explanation": "Prints 1.", "deny_reason": ""}
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), "")):
            result = run_python_review(["reviewer"], "print(1)")
        self.assertEqual(result, {**payload, "decision": "approved"})

    def test_ui_invalid_response_fails_closed(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"decision":"accept"}', "")):
            result = run_python_review(["reviewer"], "print(1)")
        self.assertEqual(result["decision"], "denied")
        self.assertTrue(result["deny_reason"].endswith(SIMPLE_SCRIPT_HINT))


if __name__ == "__main__":
    unittest.main()
