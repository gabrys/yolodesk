from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT.parent / "yolodesk-agent"

with patch.object(sys, "path", [str(AGENT_DIR), str(ROOT), *sys.path]):
    import yolodesk_agent
    import local_sessions


class CleanupHiddenSessionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.meta_dir = self.root / "yolo"
        self.meta_dir.mkdir()
        self.codex_dir = self.root / "codex"
        self.claude_dir = self.root / "claude"
        self.gemini_dir = self.root / "gemini"
        self.codex_dir.mkdir()
        (self.claude_dir / "projects" / "-home-flynn").mkdir(parents=True)
        (self.gemini_dir / "antigravity-cli").mkdir(parents=True)

        self.agy_id = "11111111-1111-1111-1111-111111111111"
        self.codex_id = "22222222-2222-2222-2222-222222222222"
        self.claude_id = "33333333-3333-3333-3333-333333333333"
        self.running_id = "44444444-4444-4444-4444-444444444444"
        self.visible_id = "55555555-5555-5555-5555-555555555555"

        for sid in (self.agy_id, self.codex_id, self.claude_id, self.running_id):
            self.write_metadata(sid, json.dumps({"hidden": True}))
        self.write_metadata(self.visible_id, json.dumps({"project": "keep"}))

        agy_db = self.gemini_dir / "antigravity-cli" / "conversation_summaries.db"
        with closing(sqlite3.connect(agy_db)) as db:
            db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT)")
            db.executemany(
                "INSERT INTO conversation_summaries VALUES (?)",
                [(self.agy_id,), (self.running_id,), (self.visible_id,)],
            )
            db.commit()

        codex_db = self.codex_dir / "state_1.sqlite"
        with closing(sqlite3.connect(codex_db)) as db:
            db.execute("CREATE TABLE threads (id TEXT)")
            db.execute("INSERT INTO threads VALUES (?)", (self.codex_id,))
            db.commit()

        self.claude_jsonl = self.claude_dir / "projects" / "-home-flynn" / f"{self.claude_id}.jsonl"
        self.claude_jsonl.write_text("{}\n")
        self.claude_sidecar = self.claude_dir / "projects" / "-home-flynn" / self.claude_id
        self.claude_sidecar.mkdir()
        (self.claude_sidecar / "tool.txt").write_text("x")

    def write_metadata(self, sid, text):
        (self.meta_dir / sid).mkdir()
        (self.meta_dir / sid / "ysession.json").write_text(text)

    def tearDown(self):
        self.tmp.cleanup()

    def _sources(self):
        return (
            (local_sessions.codex, self.codex_dir),
            (local_sessions.claude, self.claude_dir),
            (local_sessions.antigravity, self.gemini_dir),
        )

    def test_cleanup_deletes_hidden_sessions_skips_running_and_preserves_visible(self):
        commands = []
        worktree = self.meta_dir / self.claude_id / "repo"
        worktree.mkdir()

        def fake_run(cmd, *, stdin=None, capture_output=None, text=None, timeout=None, check=False):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch.object(local_sessions, "WORKSPACE_ROOT", self.meta_dir), \
             patch.object(local_sessions, "session_sources", side_effect=self._sources), \
             patch.object(local_sessions, "is_running", side_effect=lambda rt, sid: sid == self.running_id), \
             patch.object(yolodesk_agent.review_python, "_find_bin", side_effect=lambda name: f"/usr/bin/{name}"), \
             patch.object(yolodesk_agent.subprocess, "run", side_effect=fake_run):
            yolodesk_agent.cleanup_hidden_sessions()

        self.assertIn(["/usr/bin/agy", "conversations", "clean", "--yes", self.agy_id], commands)
        self.assertIn(["/usr/bin/codex", "delete", "--force", self.codex_id], commands)
        self.assertFalse(self.claude_jsonl.exists())
        self.assertFalse(self.claude_sidecar.exists())
        self.assertTrue(worktree.exists())
        self.assertFalse((self.meta_dir / self.agy_id).exists())
        self.assertFalse((self.meta_dir / self.agy_id / "ysession.json").exists())
        self.assertFalse((self.meta_dir / self.codex_id / "ysession.json").exists())
        self.assertFalse((self.meta_dir / self.claude_id / "ysession.json").exists())
        self.assertTrue((self.meta_dir / self.running_id / "ysession.json").exists())
        self.assertTrue((self.meta_dir / self.visible_id / "ysession.json").exists())

    def test_failed_delete_keeps_metadata_file(self):
        def fake_run(cmd, *, stdin=None, capture_output=None, text=None, timeout=None, check=False):
            raise subprocess.CalledProcessError(1, cmd, stderr="db locked")

        with patch.object(local_sessions, "WORKSPACE_ROOT", self.meta_dir), \
             patch.object(local_sessions, "session_sources", side_effect=self._sources), \
             patch.object(local_sessions, "is_running", return_value=False), \
             patch.object(yolodesk_agent.review_python, "_find_bin", side_effect=lambda name: f"/usr/bin/{name}"), \
             patch.object(yolodesk_agent.subprocess, "run", side_effect=fake_run):
            yolodesk_agent.cleanup_hidden_sessions()

        self.assertTrue((self.meta_dir / self.agy_id / "ysession.json").exists())
        self.assertTrue((self.meta_dir / self.codex_id / "ysession.json").exists())
        self.assertFalse((self.meta_dir / self.claude_id / "ysession.json").exists())


if __name__ == "__main__":
    unittest.main()
