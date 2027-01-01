import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT.parent / "yolodesk-agent"

with patch.object(sys, "path", [str(AGENT_DIR), str(ROOT), *sys.path]):
    import ai_usage
    import yolodesk_agent
    import local_sessions


def _agy_usage(groups=None, error=None):
    return ai_usage.ProviderResult(name="Antigravity", source="test", groups=groups or [], error=error)


class UsagePingTests(unittest.TestCase):
    def setUp(self):
        yolodesk_agent._unmatched_ping_models.clear()

    def test_local_sessions_ignores_ping_temp_dirs(self):
        self.assertTrue(local_sessions.is_review_path("/tmp/yolodesk-ping-abc123"))
        self.assertTrue(local_sessions.is_review_path("/tmp/yolodesk-review-abc123"))
        self.assertFalse(local_sessions.is_review_path("/home/flynn/git/lastlook"))

    def test_pings_claude_and_unstarted_agy_and_cleans_conversation(self):
        calls = []
        conv_id = "11111111-2222-3333-4444-555555555555"

        def fake_run(cmd, *, cwd=None, stdin=None, text=None, capture_output=None, timeout=None, check=False):
            calls.append((cmd, cwd, stdin))
            if cmd[0] == "/usr/bin/agy" and "--print" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"conversation_id": conv_id}), stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        usage = _agy_usage([
            ai_usage.UsageGroup("Gemini Models", [
                ai_usage.UsageWindow("5h", 0.0, duration=ai_usage.FIVE_HOURS),
                ai_usage.UsageWindow("Weekly", 12.0, duration=ai_usage.ONE_WEEK),
            ], models=["gemini-4-neon", "gemini-4-hydrogen"]),
            ai_usage.UsageGroup("Claude and GPT models", [
                ai_usage.UsageWindow("5h", 0.0, duration=ai_usage.FIVE_HOURS, disabled=True),
                ai_usage.UsageWindow("Weekly", 100.0, duration=ai_usage.ONE_WEEK),
            ], models=["claude-sonnet-5-5"]),
        ])

        with patch.object(yolodesk_agent.ai_usage, "fetch_agy", return_value=usage), \
             patch.object(yolodesk_agent.review_python, "_find_bin", side_effect=lambda name: f"/usr/bin/{name}"), \
             patch.object(yolodesk_agent.subprocess, "run", side_effect=fake_run):
            yolodesk_agent.run_usage_ping()

        claude_calls = [c for c in calls if c[0][0] == "/usr/bin/claude"]
        self.assertEqual(len(claude_calls), 1)
        self.assertIn("--no-session-persistence", claude_calls[0][0])
        self.assertIn("yolodesk-ping-", claude_calls[0][1])

        agy_print_calls = [c for c in calls if c[0][0] == "/usr/bin/agy" and "--print" in c[0]]
        self.assertEqual(len(agy_print_calls), 1)
        self.assertIn("gemini-4-hydrogen-low", agy_print_calls[0][0])

        agy_clean_calls = [c for c in calls if c[0][:4] == ["/usr/bin/agy", "conversations", "clean", "--yes"]]
        self.assertEqual(len(agy_clean_calls), 1)
        self.assertEqual(agy_clean_calls[0][0][4], conv_id)

    def test_skips_active_agy_groups(self):
        usage = _agy_usage([
            ai_usage.UsageGroup("Gemini Models", [
                ai_usage.UsageWindow("5h", 4.0, duration=ai_usage.FIVE_HOURS),
                ai_usage.UsageWindow("Weekly", 22.0, duration=ai_usage.ONE_WEEK),
            ], models=["gemini-4-hydrogen"]),
        ])
        self.assertFalse(yolodesk_agent._agy_needs_ping(usage, "gemini-4-hydrogen-low"))
        self.assertFalse(yolodesk_agent._agy_needs_ping(usage, "claude-sonnet-5-5-low"))
        self.assertFalse(yolodesk_agent._agy_needs_ping(_agy_usage(error="failed"), "gemini-4-hydrogen-low"))

    def test_finds_the_quota_by_model_not_group_name(self):
        usage = _agy_usage([
            ai_usage.UsageGroup("Renamed group", [
                ai_usage.UsageWindow("5h", 0.0, duration=ai_usage.FIVE_HOURS),
            ], models=["gemini-4-hydrogen"]),
        ])
        self.assertTrue(yolodesk_agent._agy_needs_ping(usage, "gemini-4-hydrogen-low"))
        self.assertFalse(yolodesk_agent._agy_needs_ping(usage, "claude-sonnet-5-5-low"))

    def test_finds_the_quota_when_agy_drops_the_version(self):
        usage = _agy_usage([
            ai_usage.UsageGroup("Gemini Models", [
                ai_usage.UsageWindow("Weekly", 0, duration=ai_usage.ONE_WEEK),
            ], models=["gemini-helium", "gemini-hydrogen"]),
        ])
        self.assertTrue(yolodesk_agent._agy_needs_ping(usage, "gemini-4-hydrogen-low"))

    def test_warns_once_when_no_quota_covers_the_model(self):
        window = ai_usage.UsageWindow("Weekly", 0, duration=ai_usage.ONE_WEEK)
        other = _agy_usage([ai_usage.UsageGroup("Gemini Models", [window], models=["gemini-helium"])])
        model = "gemini-4-hydrogen-low"
        with self.assertLogs(level="WARNING") as logs:
            self.assertFalse(yolodesk_agent._agy_needs_ping(other, model))
        self.assertIn(model, logs.output[0])
        self.assertIn("gemini-helium", logs.output[0])
        with self.assertNoLogs(level="WARNING"):
            self.assertFalse(yolodesk_agent._agy_needs_ping(other, model))
        found = _agy_usage([ai_usage.UsageGroup("Gemini Models", [window], models=["gemini-hydrogen"])])
        self.assertTrue(yolodesk_agent._agy_needs_ping(found, model))
        with self.assertLogs(level="WARNING"):
            self.assertFalse(yolodesk_agent._agy_needs_ping(other, model))


if __name__ == "__main__":
    unittest.main()
