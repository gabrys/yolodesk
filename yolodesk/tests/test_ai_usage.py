import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "yolodesk-agent"), *sys.path]):
    import ai_usage


# Trimmed `agy -p /usage --output-format json` output.
AGY_USAGE = {
    "command": {"name": "usage", "data": {"groups": [
        {
            "name": "Gemini Models",
            "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon, "
                           "Gemini 4 Hydrogen, Orchestrator (Neon)",
            "buckets": [{"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.75,
                         "reset_time": "2026-12-08T10:04:29Z"}],
        },
        {
            "name": "Claude and GPT models",
            "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
            "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.5,
                         "reset_time": "2026-12-09T12:56:36Z"}],
        },
    ]}},
}


class AgyGroupModelsTests(unittest.TestCase):
    def test_parses_model_ids_from_the_description(self):
        self.assertEqual(
            ai_usage.agy_group_models("Models within this group: Claude Opus 5.5, Claude Sonnet 5.5"),
            ["claude-opus-5-5", "claude-sonnet-5-5"],
        )
        self.assertEqual(
            ai_usage.agy_group_models("Models within this group: Gemini 4 Neon, Orchestrator (Argon)"),
            ["gemini-4-neon", "orchestrator-argon"],
        )

    def test_no_list_means_no_models(self):
        for description in (None, "", "Some quota", 42):
            self.assertEqual(ai_usage.agy_group_models(description), [])

    def test_fetch_agy_reports_models(self):
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(AGY_USAGE), stderr="")
        with patch.object(ai_usage, "run_agy_usage", return_value=done):
            result = ai_usage.fetch_agy()
        self.assertIsNone(result.error)
        self.assertEqual(
            {group.name: group.models for group in result.groups},
            {
                "Gemini Models": ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen", "orchestrator-neon"],
                "Claude and GPT models": ["claude-opus-5-5", "claude-sonnet-5-5"],
            },
        )


class AgyRunTests(unittest.TestCase):
    def fetch(self, script):
        with tempfile.TemporaryDirectory() as directory:
            agy = Path(directory) / "agy"
            agy.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
            agy.chmod(0o755)
            with patch.dict(os.environ, {"PATH": directory}):
                return ai_usage.fetch_agy()

    def test_login_prompt_ends_the_run_at_once(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                started = time.monotonic()
                result = self.fetch(
                    "import sys, time\n"
                    f"print('Authentication required. Please visit the URL', file=sys.{stream}, flush=True)\n"
                    "time.sleep(30)\n"
                )
                self.assertLess(time.monotonic() - started, 10)
                self.assertEqual(result.error, "Not logged in")
                self.assertEqual(result.groups, [])

    def test_reads_usage_from_the_cli(self):
        result = self.fetch(f"print({json.dumps(AGY_USAGE)!r})\n")
        self.assertIsNone(result.error)
        self.assertEqual(len(result.groups), 2)

    def test_timeout_and_failure_are_errors(self):
        with patch.object(ai_usage, "AGY_TIMEOUT", 0.2):
            self.assertEqual(self.fetch("import time; time.sleep(30)\n").error, "agy /usage timeout")
        self.assertEqual(self.fetch("import sys; sys.exit('broken')\n").error, "broken")


def copilot_quota(entitlement, remaining, **extra):
    return {"isUnlimitedEntitlement": entitlement == -1, "entitlementRequests": entitlement,
            "remainingPercentage": remaining, **extra}


class CopilotTests(unittest.TestCase):
    def fetch(self, snapshots):
        with patch.object(ai_usage, "copilot_request", return_value={"quotaSnapshots": snapshots}):
            return ai_usage.fetch_copilot()

    def test_free_plan_meters_chat(self):
        result = self.fetch({
            "chat": copilot_quota(200, 99.8, resetDate="2027-01-01T00:00:00.000Z"),
            "completions": copilot_quota(2000, 50),
            "premium_interactions": copilot_quota(0, 0),
        })
        self.assertIsNone(result.error)
        [group] = result.groups
        self.assertEqual(group.models, ["*"])
        [window] = group.windows
        self.assertEqual(window.label, "Monthly")
        self.assertAlmostEqual(window.used, 0.2)
        self.assertEqual(window.reset, datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc))
        self.assertEqual(window.duration, datetime.timedelta(days=31))

    def test_paid_plan_meters_premium_interactions(self):
        result = self.fetch({
            "chat": copilot_quota(-1, 100),
            "premium_interactions": copilot_quota(300, 25),
        })
        [group] = result.groups
        self.assertEqual(group.windows[0].used, 75)
        self.assertIsNone(group.windows[0].duration)

    def test_no_metered_quota_is_an_error(self):
        for snapshots in (None, {}, {"chat": copilot_quota(-1, 100)}):
            result = self.fetch(snapshots)
            self.assertTrue(result.error)
            self.assertEqual(result.groups, [])

    def test_month_before_clamps_the_day(self):
        utc = datetime.timezone.utc
        self.assertEqual(ai_usage.month_before(datetime.datetime(2027, 3, 31, tzinfo=utc)),
                         datetime.datetime(2027, 2, 28, tzinfo=utc))

    def run_server(self, script, timeout=10):
        popen = subprocess.Popen
        with patch.object(ai_usage, "COPILOT_TIMEOUT", timeout), patch.object(
            ai_usage.subprocess, "Popen",
            side_effect=lambda args, **kwargs: popen([sys.executable, "-c", script], **kwargs),
        ):
            return ai_usage.copilot_request("account.getQuota")

    def test_request_skips_other_messages(self):
        script = r"""
import json, sys
for m in ({"method": "note"}, {"id": 1, "method": "ask"}, {"id": 1, "result": {"ok": "ż"}}):
    body = json.dumps(m, ensure_ascii=False).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
sys.stdout.flush()
sys.stdin.read()
"""
        self.assertEqual(self.run_server(script), {"ok": "ż"})

    def test_request_reports_timeout_and_exit(self):
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            self.run_server("import time; time.sleep(30)", timeout=0.3)
        with self.assertRaisesRegex(RuntimeError, "exited"):
            self.run_server("import sys; sys.stdin.readline()")


class ClaudeResetTests(unittest.TestCase):
    def parse(self, raw, now):
        class FakeDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        with patch.object(ai_usage.dt, "datetime", FakeDatetime):
            return ai_usage.parse_claude_reset(raw)

    def test_reset_with_and_without_year(self):
        utc = datetime.timezone.utc
        now = datetime.datetime(2026, 12, 26, 9, 0, tzinfo=utc)
        for raw, expected in (
            ("Jan 1, 2027, 10am (UTC)", datetime.datetime(2027, 1, 1, 10, tzinfo=utc)),
            ("Jan 1, 2027, 10:30pm (UTC)", datetime.datetime(2027, 1, 1, 22, 30, tzinfo=utc)),
            ("Jan 1, 10am (UTC)", datetime.datetime(2027, 1, 1, 10, tzinfo=utc)),
            ("Dec 31, 10am (UTC)", datetime.datetime(2026, 12, 31, 10, tzinfo=utc)),
            ("Jan 1, 2026, 10am (UTC)", datetime.datetime(2026, 1, 1, 10, tzinfo=utc)),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(self.parse(raw, now), expected)


class GroupsForModelTests(unittest.TestCase):
    def setUp(self):
        self.gemini = ai_usage.UsageGroup("Gemini Models", models=["gemini-4-neon", "gemini-4-hydrogen"])
        self.third = ai_usage.UsageGroup("Claude and GPT models", models=["claude-sonnet-5-5"])
        self.groups = [self.gemini, self.third]

    def test_matches_model_variants(self):
        self.assertEqual(ai_usage.groups_for_model(self.groups, "claude-sonnet-5-5-medium"), [self.third])
        self.assertEqual(ai_usage.groups_for_model(self.groups, "claude-sonnet-5-5"), [self.third])
        self.assertEqual(ai_usage.groups_for_model(self.groups, "Gemini-4-Neon-Low"), [self.gemini])

    def test_matches_whole_words_only(self):
        self.assertEqual(ai_usage.groups_for_model(self.groups, "claude-sonnet-5-50"), [])
        self.assertEqual(ai_usage.groups_for_model(self.groups, "gemini-4"), [])

    def test_listed_name_without_version_covers_every_version(self):
        gemini = ai_usage.UsageGroup("Gemini Models", models=["gemini-helium", "gemini-hydrogen"])
        self.assertEqual(ai_usage.groups_for_model([gemini], "gemini-4-hydrogen-low"), [gemini])
        self.assertEqual(ai_usage.groups_for_model([gemini], "gemini-helium-low"), [gemini])
        self.assertEqual(ai_usage.groups_for_model([gemini], "gemini-4-neon-low"), [])
        self.assertEqual(ai_usage.groups_for_model(self.groups, "claude-sonnet-6-medium"), [])

    def test_wide_and_model_specific_limits_both_apply(self):
        everything = ai_usage.UsageGroup("All models", models=["*"])
        sonnet = ai_usage.UsageGroup("Sonnet only", models=["sonnet"])
        groups = [everything, sonnet]
        self.assertEqual(ai_usage.groups_for_model(groups, "claude-sonnet-5-5"), [everything, sonnet])
        self.assertEqual(ai_usage.groups_for_model(groups, "sonnet"), [everything, sonnet])
        self.assertEqual(ai_usage.groups_for_model(groups, "haiku"), [everything])
        self.assertEqual(ai_usage.groups_for_model(groups, None), [everything])

    def test_unknown_model(self):
        self.assertEqual(ai_usage.groups_for_model(self.groups, "gpt-6"), [])
        self.assertEqual(ai_usage.groups_for_model([], "gpt-6"), [])

    def test_accepts_usage_data_dicts(self):
        groups = [{"name": "All models", "models": ["*"]}, {"name": "Old agent"}]
        self.assertEqual(ai_usage.groups_for_model(groups, "x"), [groups[0]])

    def test_claude_scoped_weekly_limit_names_its_model(self):
        out = (
            "Current session: 5% used · resets 1pm (UTC)\n"
            "Current week (all models): 11% used · resets Dec 11, 10am (UTC)\n"
            "Current week (Sonnet only): 40% used · resets Dec 11, 10am (UTC)\n"
        )
        done = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
        with patch.object(ai_usage.subprocess, "run", return_value=done):
            result = ai_usage.fetch_claude()
        self.assertEqual({g.name: g.models for g in result.groups},
                         {"All models": ["*"], "Sonnet only": ["sonnet"]})

    def test_bundled_codex_finds_the_app_server_daemon(self):
        import tempfile
        with tempfile.TemporaryDirectory() as home:
            with patch.object(ai_usage.Path, "home", return_value=Path(home)):
                self.assertIsNone(ai_usage.bundled_codex())
                codex = Path(home) / ".codex/packages/app-server-daemon/current/bin/codex"
                codex.parent.mkdir(parents=True)
                codex.touch(mode=0o755)
                self.assertEqual(ai_usage.bundled_codex(), str(codex))

    def test_claude_skips_progress_segments_before_reset(self):
        out = (
            "Current session: 4% used · 25m of 5h · resets Dec 14, 8:50pm (UTC)\n"
            "Current week (all models): 10% used · day 4 of 7 · resets Dec 18, 10am (UTC)\n"
            "Current week (Fable): 7% used · day 4 of 7\n"
        )
        done = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
        with patch.object(ai_usage.subprocess, "run", return_value=done):
            result = ai_usage.fetch_claude()
        self.assertIsNone(result.error)
        windows = {(g.name, w.label): w for g in result.groups for w in g.windows}
        self.assertEqual({k: w.used for k, w in windows.items()},
                         {("All models", "5h"): 4.0, ("All models", "Weekly"): 10.0,
                          ("Fable", "Weekly"): 7.0})
        self.assertIsNotNone(windows[("All models", "5h")].reset)
        self.assertIsNotNone(windows[("All models", "Weekly")].reset)
        self.assertIsNone(windows[("Fable", "Weekly")].reset)


class GroupScoreTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.datetime(2026, 12, 8, 12, 0, tzinfo=datetime.timezone.utc)

    def window(self, used, duration, left):
        return ai_usage.UsageWindow("w", used, reset=self.now + left, duration=duration)

    def test_worst_window_ahead_of_its_pace(self):
        # Weekly: 8-day virtual window ending 6h past the reset, 4 days left -> pace 50%.
        weekly = self.window(60, ai_usage.ONE_WEEK, datetime.timedelta(days=4) - datetime.timedelta(hours=6))
        group = ai_usage.UsageGroup("g", [weekly])
        self.assertAlmostEqual(group.score(self.now), 60 - 50.0)

    def test_skips_idle_five_hour_window_and_unknowns(self):
        idle = self.window(0, ai_usage.FIVE_HOURS, datetime.timedelta(hours=1))
        unknown = ai_usage.UsageWindow("x", 30)
        self.assertIsNone(ai_usage.UsageGroup("g", [idle, unknown]).score(self.now))

    def test_usage_data_reports_group_scores(self):
        group = ai_usage.UsageGroup(
            "All models", [self.window(90, ai_usage.ONE_WEEK, datetime.timedelta(days=1))], models=["*"],
        )
        results = {"claude": ai_usage.ProviderResult(name="Claude", source="test", groups=[group])}
        data = ai_usage.usage_data(now=self.now, results=results)
        reported = data["providers"]["claude"]["groups"][0]
        self.assertEqual(reported["models"], ["*"])
        self.assertAlmostEqual(reported["score"], group.score(self.now))
        self.assertAlmostEqual(reported["score"], data["agent_presets"]["claude-code"])

    def test_usage_data_reports_the_window_apart_from_the_pacing_reset(self):
        weekly = self.window(10, ai_usage.ONE_WEEK, datetime.timedelta(hours=2))
        five = self.window(20, ai_usage.FIVE_HOURS, datetime.timedelta(hours=4))
        unknown = ai_usage.UsageWindow("x", 30)
        group = ai_usage.UsageGroup("g", [weekly, five, unknown])
        results = {"claude": ai_usage.ProviderResult(name="Claude", source="test", groups=[group])}
        windows = ai_usage.usage_data(now=self.now, results=results)["providers"]["claude"]["groups"][0]["windows"]
        self.assertEqual(windows[0]["duration_s"], 7 * 24 * 3600)
        self.assertEqual(windows[1]["duration_s"], 5 * 3600)
        self.assertEqual(windows[1]["window_reset"], (self.now + datetime.timedelta(hours=4)).isoformat())
        self.assertEqual(windows[1]["reset"], (self.now + datetime.timedelta(hours=2)).isoformat())
        self.assertIsNone(windows[2]["duration_s"])
        self.assertIsNone(windows[2]["window_reset"])

    def test_agent_presets_and_summary_follow_models(self):
        def group(name, models, used):
            return ai_usage.UsageGroup(
                name, [self.window(used, ai_usage.ONE_WEEK, datetime.timedelta(days=1))], models=models,
            )

        results = {
            "agy": ai_usage.ProviderResult(name="Antigravity", source="test", groups=[
                group("Renamed Gemini", ["gemini-4-hydrogen"], 10),
                group("Renamed 3p", ["claude-sonnet-5-5"], 100),
            ]),
            "claude": ai_usage.ProviderResult(name="Claude", source="test", groups=[group("All models", ["*"], 0)]),
            "codex": ai_usage.ProviderResult(name="Codex", source="test", error="boom"),
        }
        data = ai_usage.usage_data(now=self.now, results=results)
        self.assertEqual(set(data["agent_presets"]), {"agy-claude", "claude-code", "codex", "copilot", "gemini"})
        self.assertIsNone(data["agent_presets"]["copilot"])
        self.assertIsNone(data["agent_presets"]["codex"])
        self.assertGreater(data["agent_presets"]["agy-claude"], data["agent_presets"]["gemini"])
        self.assertEqual(set(ai_usage.exhausted_resets(data["providers"], self.now)), {"agy-claude"})
        with patch.object(ai_usage, "now_local", return_value=self.now):
            line = ai_usage.summary_line(data)
        self.assertIn("⛔ agx", line)
        self.assertIn("cld", line)


if __name__ == "__main__":
    unittest.main()
