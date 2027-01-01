from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "yolodesk-agent"), *sys.path]):
    import yolodesk_agent


class AgentReportTests(unittest.TestCase):
    def test_sessions_are_sent_while_usage_is_still_being_measured(self):
        release = threading.Event()
        reports = []

        def slow_usage(**kwargs):
            release.wait(10)
            return {"providers": {"codex": {}}}

        def send(opener, url, credentials, payload, **kwargs):
            reports.append(payload)
            if len(reports) == 2:
                release.set()
            if payload["providers"] or len(reports) > 200:
                raise SystemExit(0)

        workers = ("work_reviews", "work_tmux_shares", "work_tmux_previews",
                   "work_session_launches", "work_attachments", "work_yscript", "run_every")
        for name in workers:
            patcher = patch.object(yolodesk_agent, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        # main() must not reach the Yolodesk, Pi, agy or model servers of the machine running the tests.
        with patch.object(sys, "argv", ["yolodesk_agent.py"]), \
                patch.object(yolodesk_agent, "local_models", return_value=[]), \
                patch.object(yolodesk_agent, "openrouter_models", return_value=[]), \
                patch.object(yolodesk_agent, "runtime_models", return_value={}), \
                patch.dict("os.environ", {"YOLODESK_URL": "http://127.0.0.1:1"}), \
                patch.object(yolodesk_agent, "INTERVAL", 0.02), \
                patch.object(yolodesk_agent.signal, "signal"), \
                patch.object(yolodesk_agent.ai_usage, "usage_data", side_effect=slow_usage), \
                patch.object(yolodesk_agent.local_sessions, "collect", return_value=["session"]), \
                patch.object(yolodesk_agent, "request_json", side_effect=send):
            with self.assertRaises(SystemExit):
                yolodesk_agent.main()

        self.assertEqual(reports[0]["providers"], {})
        self.assertIsNone(reports[0]["usage_measured_at"])
        self.assertEqual(reports[0]["sessions"], ["session"])
        self.assertLess(reports[0]["measured_at"], reports[1]["measured_at"])
        self.assertEqual(reports[-1]["providers"], {"codex": {}})
        self.assertLess(reports[-1]["usage_measured_at"], reports[-1]["measured_at"])


if __name__ == "__main__":
    unittest.main()
