import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yolodesk

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "yolodesk-agent"), *sys.path]):
    import review_python


class ReviewerResponseTests(unittest.TestCase):
    def run_agent(self, payload, agent="claude"):
        output = json.dumps(payload)
        if agent == "claude":
            output = json.dumps({"result": output})
        with patch.object(review_python, "_find_agy", return_value="agy"), patch.object(
            review_python.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, output, ""),
        ) as run:
            verdict = review_python.review("print(1)", agent=agent)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[0], "agy")
            self.assertIn("--sandbox", cmd)
            self.assertEqual(cmd[cmd.index("--model") + 1], review_python.REVIEW_MODELS[
                review_python.LEGACY_AGENTS.get(agent, agent)
            ])
            return verdict

    def test_both_models_preserve_separate_fields(self):
        for agent in ("claude", "gemini", "gpt", "codex"):
            for decision, reason in (("accept", ""), ("reject", "Uses eval. Replace it with json.loads.")):
                with self.subTest(agent=agent, decision=decision):
                    payload = {"decision": decision, "explanation": "Parses input.", "deny_reason": reason}
                    self.assertEqual(self.run_agent(payload, agent), payload)

    def test_claude_code_runs_locked_down_claude(self):
        payload = {"decision": "reject", "explanation": "Runs curl | sh.", "deny_reason": "Downloads and runs code. Drop it."}
        # `claude -p --json-schema` puts the verdict in structured_output.
        output = json.dumps({"result": "", "structured_output": payload})
        with patch.object(review_python, "_find_claude", return_value="claude"), patch.object(
            review_python.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, output, ""),
        ) as run:
            self.assertEqual(review_python.review("print(1)", agent="claude-code"), payload)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:2], ["claude", "--print"])
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        for flag in ("--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--json-schema"):
            self.assertIn(flag, cmd)
        self.assertNotEqual(run.call_args.kwargs["cwd"], None)
        with patch.object(review_python, "_find_claude", return_value=None):
            result = review_python.review("print(1)", agent="claude-code")
        self.assertIn("claude was not found", result["deny_reason"])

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
                self.assertEqual(review_python.review("print(1)", agent="copilot"), payload)
            self.assertEqual([p.name for p in (Path(home) / "session-state").iterdir()], ["other"])
        cmd = called.call_args.args[0]
        for flag in ("--available-tools=", "--disable-builtin-mcps", "--no-custom-instructions"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], yolodesk.REVIEW_CANDIDATES["copilot"][2])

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
        self.assertEqual(set(review_python.review("")), expected)
        with patch.object(review_python, "_find_agy", return_value=None):
            self.assertEqual(set(review_python.review("print(1)")), expected)
        with patch.object(review_python, "_find_agy", return_value="agy"), patch.object(
            review_python.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", review_python.REVIEW_TIMEOUT_SECONDS),
        ):
            result = review_python.review("print(1)")
            self.assertEqual(set(result), expected)
            self.assertEqual(result["decision"], "reject")
            with self.assertRaisesRegex(RuntimeError, "Review timed out"):
                review_python.review("print(1)", raise_on_failure=True)

    def test_server_limits_outlast_the_reviewer(self):
        self.assertLess(review_python.REVIEW_TIMEOUT_SECONDS, yolodesk.REVIEW_LEASE_SECONDS)
        self.assertLess(yolodesk.REVIEW_LEASE_SECONDS, yolodesk.REVIEW_JOB_TIMEOUT)
        payload = {"decision": "accept", "explanation": "Prints 1.", "deny_reason": ""}
        with patch.object(
            yolodesk.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
        ) as run:
            yolodesk.run_python_review(["reviewer"], "print(1)")
        self.assertLess(review_python.REVIEW_TIMEOUT_SECONDS, run.call_args.kwargs["timeout"])

    def test_ui_keeps_description_out_of_deny_reason(self):
        payload = {"decision": "reject", "explanation": "Evaluates input.", "deny_reason": "Uses eval. Use json.loads instead."}
        with patch.object(yolodesk.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), "")):
            result = yolodesk.run_python_review(["reviewer"], "eval(data)")
        self.assertEqual(result["explanation"], payload["explanation"])
        self.assertEqual(result["deny_reason"], payload["deny_reason"] + " " + yolodesk.SIMPLE_SCRIPT_HINT)
        self.assertNotIn(payload["explanation"], result["deny_reason"])

    def test_ui_acceptance_has_no_deny_hint(self):
        payload = {"decision": "accept", "explanation": "Prints 1.", "deny_reason": ""}
        with patch.object(yolodesk.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), "")):
            result = yolodesk.run_python_review(["reviewer"], "print(1)")
        self.assertEqual(result, {**payload, "decision": "approved"})

    def test_ui_invalid_response_fails_closed(self):
        with patch.object(yolodesk.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"decision":"accept"}', "")):
            result = yolodesk.run_python_review(["reviewer"], "print(1)")
        self.assertEqual(result["decision"], "denied")
        self.assertTrue(result["deny_reason"].endswith(yolodesk.SIMPLE_SCRIPT_HINT))


if __name__ == "__main__":
    unittest.main()
