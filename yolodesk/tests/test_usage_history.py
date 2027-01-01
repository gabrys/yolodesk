import datetime as dt
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from yolodesk_server.usage import USAGE_HISTORY_STEP, UsageCache, UsageHistory, append_usage_point


def series(*measurements):
    points = []
    for percent, minute in measurements:
        append_usage_point(points, percent, minute)
    return points

# What every agent report says about its host.
INSTALLED = {"runtimes": ["codex", "claude", "antigravity", "copilot", "pi"], "local_models": []}


class AppendPointTests(unittest.TestCase):
    def test_keeps_changes_and_the_latest_measurement(self):
        self.assertEqual(
            series((0, 0), (0, 1), (0, 2), (3, 3), (3.4, 4), (3.9, 5), (5, 9)),
            [[0, 0], [2, 3], [4, 5], [4, 9]],
        )
        self.assertEqual(series((0, 0), (1, 5), (1, 6), (1, 7)), [[0, 0], [0, 7]])

    def test_rounds_to_the_step_and_clamps(self):
        self.assertEqual(series((1.4, 0), (1.6, 1), (250, 2)), [[0, 0], [2, 1], [100, 2]])
        self.assertEqual(series((-3, 0)), [[0, 0]])

    def test_same_minute_keeps_the_newer_value(self):
        self.assertEqual(series((0, 0), (2, 4), (6, 4)), [[0, 0], [6, 4]])
        self.assertEqual(series((0, 0), (2, 4), (2, 3)), [[0, 0], [2, 4]])

    def test_keeps_decreases(self):
        self.assertEqual(series((10, 0), (6, 3), (6, 8)), [[10, 0], [6, 3], [6, 8]])

    def test_ignores_small_dips(self):
        # 1-2 % below the stored 12 keeps 12; 3 % below is a real decrease.
        self.assertEqual(series((12, 0), (11, 1), (10, 2), (12, 3)), [[12, 0], [12, 3]])
        self.assertEqual(series((12, 0), (9, 1)), [[12, 0], [8, 1]])
        # Measured 13 is stored as 12, so 11 is a dip of 1 and 10 of 2.
        self.assertEqual(series((13, 0), (11, 1), (10, 2)), [[12, 0], [12, 2]])

    def test_even_climb_stays_bounded(self):
        points = series(*((m / 10080 * 100, m) for m in range(10081)))
        self.assertEqual(len(points), 100 // USAGE_HISTORY_STEP + 2)
        self.assertEqual(points[-1], [100, 10080])


class UsageHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state" / "usage-history.sqlite3"
        self.reset = dt.datetime(2026, 12, 1, 12, 3, 20, tzinfo=dt.timezone.utc)
        # The reset rounded to 12:00, less 5 h.
        self.start = dt.datetime(2026, 12, 1, 7, 0, tzinfo=dt.timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def window(self, used, reset=None, **extra):
        return {
            "label": "5h", "used_percent": used, "duration_s": 5 * 3600,
            "window_reset": (reset or self.reset).isoformat(), **extra,
        }

    def at(self, minutes):
        return (self.start + dt.timedelta(minutes=minutes)).timestamp()

    def test_records_the_series_and_survives_a_restart(self):
        history = UsageHistory(self.path)
        history.record("claude", "All models", self.window(0), self.at(10))
        history.record("claude", "All models", self.window(5), self.at(20))
        reopened = UsageHistory(self.path)
        reopened.record("claude", "All models", self.window(5), self.at(30))
        self.assertEqual(reopened.series("claude", "All models", self.window(5)), {
            "start": "2026-12-01T07:00:00+00:00",
            "end": "2026-12-01T12:00:00+00:00",
            "points": [[0, 10], [4, 20], [4, 30]],
        })
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT provider, model_group, label, step, points FROM usage_series").fetchall()
        self.assertEqual(rows, [("claude", "All models", "5h", 2, "[[0,10],[4,20],[4,30]]")])

    def test_new_window_starts_a_new_series(self):
        history = UsageHistory(self.path)
        history.record("claude", "All models", self.window(40), self.at(295))
        next_window = self.window(0, self.reset + dt.timedelta(hours=5))
        history.record("claude", "All models", next_window, self.at(308))
        self.assertEqual(history.series("claude", "All models", next_window)["points"], [[0, 8]])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM usage_series").fetchone()[0], 2)

    def test_agents_add_to_one_series_and_older_measurements_are_skipped(self):
        history = UsageHistory(self.path)
        # A second agent's reset text jitters by a few minutes: the same window.
        other = self.window(12, self.reset + dt.timedelta(minutes=1))
        history.record("claude", "All models", self.window(10), self.at(20))
        history.record("claude", "All models", other, self.at(30))
        # The first agent's report from minute 25 arrives late.
        history.record("claude", "All models", self.window(11), self.at(25))
        self.assertEqual(history.series("claude", "All models", other)["points"], [[10, 20], [12, 30]])

    def test_unknown_windows_are_not_recorded(self):
        history = UsageHistory(self.path)
        for window in (
            {"label": "5h", "used_percent": 5},  # an older agent
            self.window(None),
            self.window(5, duration_s=0),
            {**self.window(5), "window_reset": "2026-12-01T12:00:00"},  # no time zone
            {**self.window(5), "window_reset": "soon"},
        ):
            history.record("agy", "Gemini", window, self.at(10))
            self.assertIsNone(history.series("agy", "Gemini", window))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM usage_series").fetchone()[0], 0)

    def test_prunes_old_windows(self):
        history = UsageHistory(self.path)
        history.record("codex", "codex", self.window(10), self.at(60))
        later = self.reset + dt.timedelta(days=70)
        history.record("codex", "codex", self.window(10, later), (later - dt.timedelta(hours=1)).timestamp())
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM usage_series").fetchone()[0], 1)


class UsageCacheHistoryTests(unittest.TestCase):
    def test_snapshot_reports_the_stored_series(self):
        reset = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
        now = (reset - dt.timedelta(hours=1)).timestamp()
        cache = UsageCache(None, clock=lambda: now, history=UsageHistory(":memory:"))
        windows = [
            {"label": "5h", "used_percent": 12, "duration_s": 5 * 3600, "window_reset": reset.isoformat()},
            {"label": "old", "used_percent": 3},
        ]
        cache.ingest_report({"hostname": "dev", "measured_at": now, "usage_measured_at": now, **INSTALLED, "sessions": [], "providers": {
            "claude": {"name": "Claude", "error": None, "groups": [{"name": "All models", "windows": windows}]},
        }})
        reported = cache.snapshot()["data"]["providers"]["claude"]["groups"][0]["windows"]
        self.assertEqual(reported[0]["history"], {
            "start": "2026-12-01T07:00:00+00:00", "end": "2026-12-01T12:00:00+00:00", "points": [[12, 240]],
        })
        self.assertNotIn("history", reported[1])
        stored = cache._state["providers"]["claude"]["good"]["provider"]["groups"][0]["windows"]
        self.assertTrue(all("history" not in window for window in stored))
        json.dumps(cache.snapshot(), allow_nan=False)


if __name__ == "__main__":
    unittest.main()
