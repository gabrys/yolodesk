import base64
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "yolodesk-agent"), *sys.path]):
    import local_sessions
    import parent_transcript
    import yolodesk_agent

CHILD = "11111111-2222-3333-4444-555555555555"
PARENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
LONG = "x" * (parent_transcript.TOOL_CHARS + 7)

# Runtime -> transcript path and records; each says Question, Answer and a tool call.
TRANSCRIPTS = {
    "claude": (f".claude/projects/-home-u/{PARENT}.jsonl", [
        {"type": "user", "message": {"content": "Question"}},
        {"type": "user", "isMeta": True, "message": {"content": "HIDDEN"}},
        {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "HIDDEN"}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "HIDDEN"}, {"type": "text", "text": "Answer"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": LONG}]}},
    ]),
    "codex": (f".codex/sessions/2027/01/01/rollout-2027-01-01T00-00-00-{PARENT}.jsonl", [
        {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"text": "HIDDEN"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": "Question"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"text": "Answer"}]}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "Bash", "arguments": "ls"}},
        {"type": "response_item", "payload": {"type": "function_call_output", "output": LONG}},
    ]),
    "antigravity": (f".gemini/antigravity-cli/brain/{PARENT}/.system_generated/logs/transcript.jsonl", [
        {"type": "USER_INPUT", "content": "Question"},
        {"type": "PLANNER_RESPONSE", "content": "Answer", "tool_calls": [{"name": "Bash"}]},
        {"type": "GENERIC", "content": LONG},
    ]),
    "copilot": (f".copilot/session-state/{PARENT}/events.jsonl", [
        {"type": "user.message", "data": {"content": "Question"}},
        {"type": "assistant.message", "data": {"content": "Answer"}},
        {"type": "tool.execution_start", "data": {"toolName": "Bash", "arguments": {}}},
        {"type": "tool.execution_complete", "data": {"result": LONG}},
    ]),
    "pi": (f".pi/agent/sessions/-home-u/2027_{PARENT}.jsonl", [
        {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "Question"}]}},
        {"type": "message", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Answer"}, {"type": "toolCall", "name": "Bash", "arguments": {}}]}},
        {"type": "message", "message": {"role": "toolResult", "content": [{"type": "text", "text": LONG}]}},
    ]),
}


class ParentTranscriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.yolo = self.home / "yolo"
        for patcher in (patch.dict("os.environ", {"HOME": str(self.home)}, clear=True),
                        patch.object(local_sessions, "WORKSPACE_ROOT", self.yolo)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, runtime):
        name, records = TRANSCRIPTS[runtime]
        path = self.home / name
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records) + '{"type": "us')
        return {"runtime": runtime, "session_id": PARENT}

    def launch(self, runtime, parent, tmux=None):
        """Start a session and return its prompt."""
        launched = []

        def fake_tmux(*args):
            launched.append(args)
            return "123:%7\n"

        with (
            patch.object(yolodesk_agent.uuid, "uuid4", return_value=uuid.UUID(CHILD)),
            patch.object(local_sessions, "collect", return_value=[]),
            patch.object(yolodesk_agent.shutil, "which", return_value="/usr/bin/fake"),
            patch.object(yolodesk_agent, "trust_session_directory"),
            patch.object(yolodesk_agent, "start_codex_session", return_value=CHILD),
            patch.object(yolodesk_agent.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
            patch.object(yolodesk_agent, "preview_tmux", side_effect=tmux or fake_tmux),
        ):
            yolodesk_agent.launch_session({
                "id": "a" * 32, "action": "start", "runtime": runtime, "directory": "~", "prompt": "Go on",
                "metadata": {"project": "demo", **({"continued_from": parent} if parent else {})},
            })
        return json.loads(base64.urlsafe_b64decode(launched[-1][-1]))[1][-1]

    def test_reads_every_runtime(self):
        output = self.yolo / "out.md"
        for runtime in TRANSCRIPTS:
            with self.subTest(runtime=runtime):
                parent_transcript.save_parent_transcript(self.write(runtime), output)
                text = output.read_text()
                self.assertLess(text.index("## user\n\nQuestion"), text.index("## assistant\n\nAnswer"))
                self.assertIn("## tool call\n\n", text)
                self.assertIn("Bash", text)
                self.assertIn("[7 more characters]", text)
                self.assertNotIn("HIDDEN", text)
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(self.yolo.iterdir()), [output])

    def test_launch_saves_the_transcript_and_names_it_in_the_prompt(self):
        parent = self.write("pi")
        saved = self.yolo / CHILD / "parent-session.md"
        for runtime, path in (("claude", saved), ("codex", saved),
                              ("antigravity", self.yolo / "files" / "parent-session-aaaaaaaa.md")):
            with self.subTest(runtime=runtime):
                prompt = self.launch(runtime, parent)
                self.assertTrue(prompt.endswith(f"latest messages at the end: {path}"), prompt)
                self.assertIn("Answer", path.read_text())
                path.unlink()

    def test_other_sessions_get_no_transcript(self):
        self.assertNotIn("earlier session", self.launch("claude", None))
        self.assertFalse((self.yolo / CHILD / "parent-session.md").exists())

    def test_launch_goes_on_without_a_transcript(self):
        for parent in ({"runtime": "claude", "session_id": PARENT}, {"runtime": "claude", "session_id": "*"},
                       {"runtime": "other", "session_id": PARENT}, {"runtime": []}, "x"):
            with self.subTest(parent=parent):
                self.assertIn("could not be saved", self.launch("claude", parent))

    def test_a_failed_launch_leaves_no_transcript(self):
        with self.assertRaises(OSError):
            self.launch("claude", self.write("claude"), tmux=OSError("no tmux"))
        self.assertFalse((self.yolo / CHILD).exists())


if __name__ == "__main__":
    unittest.main()
