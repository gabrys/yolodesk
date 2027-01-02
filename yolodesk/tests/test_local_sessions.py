from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "yolodesk-agent"), *sys.path]):
    import yolodesk_agent
    import local_sessions


class PreviewWindowSizeTests(unittest.TestCase):
    def test_terminal_prompt_sends_enter_after_paste_window(self):
        events = []
        sizes = patch.object(yolodesk_agent.PreviewWindowSizes, "renew", return_value=False)

        def tmux(*args):
            events.append(args)
            if args[0] == "display-message":
                return "123 @1 %1 0 100 40 manual 0 main\n" if "#{window_id}" in args[4] else "100 40 0\n"
            return ""

        with (sizes, patch.object(yolodesk_agent, "active_tmux_target", return_value="%1"),
              patch.object(local_sessions, "session_id_at_pane", return_value=None),
              patch.object(yolodesk_agent, "preview_tmux", side_effect=tmux),
              patch.object(yolodesk_agent.time, "sleep", side_effect=lambda delay: events.append(delay))):
            yolodesk_agent.capture_tmux_pane("123:%1", yolodesk_agent.PreviewWindowSizes(),
                                            text="hi", expected_target="123:%1")

        self.assertEqual(events[1], ("send-keys", "-H", "-t", "%1", "68", "69"))
        self.assertEqual(events[2], 0.5)
        self.assertEqual(events[3], ("send-keys", "-t", "%1", "Enter"))

    def test_multiline_input_has_alt_enter_between_lines_and_one_final_enter(self):
        with (patch.object(yolodesk_agent, "preview_tmux") as tmux,
              patch.object(yolodesk_agent.time, "sleep")):
            yolodesk_agent.send_tmux_text("%1", "a\n\nb\n")
        command, submit = [call.args for call in tmux.call_args_list]
        self.assertEqual(command, ("send-keys", "-H", "-t", "%1", "61", ";",
                                   "send-keys", "-t", "%1", "M-Enter", ";",
                                   "send-keys", "-t", "%1", "M-Enter", ";",
                                   "send-keys", "-H", "-t", "%1", "62", ";",
                                   "send-keys", "-t", "%1", "M-Enter"))
        self.assertEqual(submit, ("send-keys", "-t", "%1", "Enter"))

    def test_new_frames_keep_one_window_open_while_other_windows_expire(self):
        sizes = yolodesk_agent.PreviewWindowSizes()
        with (
            patch.object(yolodesk_agent.time, "monotonic", return_value=100) as clock,
            patch.object(yolodesk_agent, "preview_tmux") as tmux,
        ):
            tmux.side_effect = ["", "", "manual", ""]
            sizes.renew("123", "@1", "80", "24", "latest")
            sizes.renew("123", "@2", "90", "35", "manual")
            tmux.assert_called_with("resize-window", "-t", "@2", "-x", "100", "-y", "300")
            clock.return_value += yolodesk_agent.PREVIEW_IDLE_SECONDS - 1
            self.assertFalse(sizes.renew("123", "@1", "100", "300", "manual"))
            self.assertEqual(tmux.call_count, 4)

            clock.return_value += 1
            tmux.side_effect = ["123 @1\n123 @2\n", ""]
            sizes.restore_expired()
            tmux.assert_called_with("resize-window", "-t", "@2", "-x", "90", "-y", "35", ";",
                                    "set-option", "-w", "-t", "@2", "window-size", "manual")
            self.assertEqual(set(sizes.windows), {("123", "@1")})

            tmux.side_effect = ["123 @1\n", ""]
            sizes.close()
            tmux.assert_called_with("set-option", "-wu", "-t", "@1", "window-size")
            self.assertFalse(sizes.windows)


class SessionPaneTests(unittest.TestCase):
    def test_codex_activity_tracks_questions_and_the_end_of_a_turn(self):
        with TemporaryDirectory() as directory:
            rollout = Path(directory) / "rollout.jsonl"
            events = [
                ("event_msg", {"type": "task_started"}, "working"),
                ("response_item", {"type": "function_call", "name": "request_user_input",
                                   "call_id": "question"}, "waiting_for_input"),
                ("response_item", {"type": "function_call_output", "call_id": "unrelated"}, "waiting_for_input"),
                ("response_item", {"type": "function_call_output", "call_id": "question"}, "working"),
                ("event_msg", {"type": "task_complete"}, "ready"),
            ]
            for kind, payload, expected in events:
                with rollout.open("a") as stream:
                    stream.write(json.dumps({"type": kind, "payload": payload}) + "\n")
                self.assertEqual(local_sessions.codex_activity(str(rollout)), expected)

    def test_claude_activity_distinguishes_input_from_tool_output(self):
        with TemporaryDirectory() as directory:
            transcript = Path(directory) / "00000000-0000-0000-0000-000000000001.jsonl"
            transcript.write_text('{"cwd": "/project", "summary": "Session"}\n')
            events = [
                ("user", {"content": "Prompt"}, "working"),
                ("assistant", {"stop_reason": "tool_use", "content": [
                    {"type": "tool_use", "name": "AskUserQuestion", "id": "question"},
                ]}, "waiting_for_input"),
                ("user", {"content": [{"type": "tool_result", "tool_use_id": "unrelated"}]}, "waiting_for_input"),
                ("user", {"content": [{"type": "tool_result", "tool_use_id": "question"}]}, "working"),
                ("assistant", {"stop_reason": "end_turn"}, "ready"),
                ("assistant", {"stop_reason": "tool_use", "content": [
                    {"type": "tool_use", "name": "ExitPlanMode", "id": "plan"},
                ]}, "waiting_for_approval"),
                ("user", {"content": [{"type": "tool_result", "tool_use_id": "unrelated"}]}, "waiting_for_approval"),
                ("user", {"content": [{"type": "tool_result", "tool_use_id": "plan"}]}, "working"),
                ("assistant", {"stop_reason": "tool_use", "content": [
                    {"type": "tool_use", "name": "Bash"},
                ]}, "working"),
            ]
            for kind, message, expected in events:
                with transcript.open("a") as stream:
                    stream.write(json.dumps({"type": kind, "message": message}) + "\n")
                stat = transcript.stat()
                self.assertEqual(local_sessions.claude_session(
                    transcript, stat.st_mtime_ns, stat.st_size,
                )["activity"], expected)

    def test_claude_compaction_keeps_the_activity(self):
        prompt = {"type": "user", "message": {"content": "Prompt"}}
        summary = {"type": "user", "isCompactSummary": True, "message": {"content": "This session is being continued"}}
        for stop_reason, expected in (("end_turn", "ready"), ("tool_use", "working")):
            with self.subTest(stop_reason), TemporaryDirectory() as directory:
                transcript = Path(directory) / "00000000-0000-0000-0000-000000000001.jsonl"
                reply = {"type": "assistant", "message": {"stop_reason": stop_reason}}
                records = [{"cwd": "/project"}, prompt, reply, summary]
                transcript.write_text("".join(json.dumps(record) + "\n" for record in records))
                stat = transcript.stat()
                row = local_sessions.claude_session(transcript, stat.st_mtime_ns, stat.st_size)
                self.assertEqual(row["activity"], expected)

    def test_claude_process_record_overrides_the_transcript(self):
        identifier = "00000000-0000-0000-0000-000000000001"

        def tool(name):
            return {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
                {"type": "tool_use", "name": name, "id": "call"}]}}

        done = {"type": "assistant", "message": {"stop_reason": "end_turn"}}
        interrupted = {"type": "user", "message": {"content": [
            {"type": "text", "text": "[Request interrupted by user for tool use]"}]}}
        cases = [
            ({"status": "idle"}, done, "ready"),
            ({"status": "idle"}, interrupted, "ready"),
            ({"status": "shell"}, done, "working"),
            ({"status": "busy"}, done, "working"),
            ({"status": "busy"}, tool("Bash"), "working"),
            ({"status": "busy"}, tool("AskUserQuestion"), "waiting_for_input"),
            ({"status": "waiting", "waitingFor": "permission prompt"}, tool("Bash"), "waiting_for_approval"),
            ({"status": "waiting", "waitingFor": "input needed"}, tool("AskUserQuestion"), "waiting_for_input"),
            ({"status": "waiting", "waitingFor": "input needed"}, tool("ExitPlanMode"), "waiting_for_approval"),
            # Without a known status, the transcript decides.
            ({}, done, "ready"),
            ({"status": "new"}, tool("Bash"), "working"),
        ]
        for status, record, expected in cases:
            with self.subTest(status=status, record=record), TemporaryDirectory() as directory:
                root = Path(directory)
                project = root / "projects" / "app"
                project.mkdir(parents=True)
                records = [{"cwd": "/project", "summary": "Session"}, record]
                (project / f"{identifier}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
                (root / "sessions").mkdir()
                live = {"pid": 101, "sessionId": identifier, **status}
                (root / "sessions" / "101.json").write_text(json.dumps(live))
                with patch.object(local_sessions, "run_listing", return_value=[]):
                    rows = local_sessions.claude(root, [local_sessions.Pane("9:%10", 101)])
                self.assertEqual(rows[0]["activity"], expected)

    def test_claude_and_codex_detect_native_tui_approval_prompts(self):
        identifier = "00000000-0000-0000-0000-000000000001"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            # Claude native TUI permission prompt while transcript says working
            proj = root / "projects" / "app"
            proj.mkdir(parents=True)
            transcript = proj / f"{identifier}.jsonl"
            transcript.write_text(
                '{"cwd": "/project", "summary": "Claude"}\n'
                '{"type": "assistant", "message": {"stop_reason": "tool_use", "content": [{"type": "tool_use", "name": "Bash"}]}}\n'
            )
            claude_prompt = [
                "Do you want to proceed?",
                "❯ 1. Yes",
                "  2. Yes, and don't ask again for git push",
                "  3. No",
                "Esc to cancel · Tab to amend",
            ]
            with (
                patch.object(local_sessions, "pane_addresses", return_value={identifier: "9:%10"}),
                patch.object(local_sessions, "run_listing", return_value=claude_prompt),
            ):
                rows = local_sessions.claude(root, [local_sessions.Pane("9:%10", 101)])
            self.assertEqual(rows[0]["activity"], "waiting_for_approval")

            # Codex native TUI approval prompt while rollout says working
            rollout = root / "rollout.jsonl"
            rollout.write_text('{"type": "event_msg", "payload": {"type": "task_started"}}\n')
            with closing(sqlite3.connect(root / "state_1.sqlite")) as db, db:
                db.execute("CREATE TABLE threads (id, cwd, title, updated_at, archived, source, rollout_path)")
                db.execute(
                    "INSERT INTO threads VALUES (?, '/project', 'Codex', 100, 0, 'cli', ?)",
                    (identifier, str(rollout)),
                )
            codex_prompt = [
                "Would you like to run the following command?",
                "$ git push origin main",
                "› 1. Yes, proceed (y)",
                "  2. Yes, and don't ask again for commands that start with git push (p)",
                "  3. No, and tell Codex what to do differently (esc)",
                "Press enter to confirm or esc to cancel",
            ]
            with (
                patch.object(local_sessions, "pane_addresses", return_value={identifier: "9:%11"}),
                patch.object(local_sessions, "run_listing", return_value=codex_prompt),
            ):
                rows = local_sessions.codex(root, [local_sessions.Pane("9:%11", 102)])
            self.assertEqual(rows[0]["activity"], "waiting_for_approval")

    def test_antigravity_activity_reads_transcript_and_tui_permission_prompt(self):
        identifier = "00000000-0000-0000-0000-000000000001"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            app = root / "antigravity-cli"
            logs = app / "brain" / identifier / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            transcript = logs / "transcript.jsonl"
            with closing(sqlite3.connect(app / "conversation_summaries.db")) as db, db:
                db.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id, workspace_uris, title, last_modified_time, status, killed, parent_conversation_id)"
                )
                db.execute(
                    "INSERT INTO conversation_summaries VALUES (?, '[]', 'Session', '2026-11-28T21:00:00Z', 'CASCADE_RUN_STATUS_IDLE', 0, '')",
                    (identifier,),
                )

            permission_screen = [
                "Requesting permission for:",
                "  git push origin main",
                "",
                "Run this command?",
                "> 1. Yes, run command",
                "  2. Yes, and always allow in this conversation",
                "  4. No, cancel",
                "",
                "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand",
                "esc to cancel",
            ]
            idle_screen = [
                "All done.",
                "> ",
            ]

            events = [
                ({"type": "USER_INPUT", "status": "DONE"}, idle_screen, "working"),
                ({"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command"}]},
                 idle_screen, "working"),
                ({"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command"}]},
                 permission_screen, "waiting_for_approval"),
                ({"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "ask_question"}]},
                 permission_screen, "waiting_for_input"),
                ({"type": "GENERIC", "status": "DONE"}, idle_screen, "working"),
                ({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Done."}, idle_screen, "ready"),
            ]
            for record, screen, expected in events:
                with transcript.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record) + "\n")
                with (
                    patch.object(local_sessions, "pane_addresses", return_value={identifier: "9:%10"}),
                    patch.object(local_sessions, "run_listing", return_value=screen),
                ):
                    rows = local_sessions.antigravity(root, [local_sessions.Pane("9:%10", 123)])
                self.assertEqual(rows[0]["activity"], expected)

    def test_report_launched_session_saves_agy_model_in_metadata(self):
        identifier = "00000000-0000-0000-0000-000000000001"
        result = {"pane": "1:%1", "target": "1:%1"}
        row = {"runtime": "antigravity", "session_id": identifier, "metadata": {}}
        with TemporaryDirectory() as directory:
            with (
                patch.object(local_sessions, "WORKSPACE_ROOT", Path(directory) / "yolo"),
                patch.object(yolodesk_agent, "launched_pane", return_value=result),
                patch.object(yolodesk_agent.local_sessions, "session_at_pane", return_value=row),
                patch.object(yolodesk_agent, "request_json") as sent,
            ):
                path = yolodesk_agent.local_sessions.session_metadata_path(identifier)
                job = {"id": "1" * 32, "action": "start", "runtime": "antigravity",
                       "model": "claude-sonnet-5-5-medium"}
                yolodesk_agent.report_launched_session("http://hub", None, job, result)
                self.assertEqual(json.loads(path.read_text()), {"model": "claude-sonnet-5-5-medium"})
                self.assertEqual(sent.call_args.args[3]["session"]["metadata"],
                                 {"model": "claude-sonnet-5-5-medium"})
                # The model is merged into metadata saved at the start.
                path.write_text(json.dumps({"project": "demo"}))
                job = {**job, "model": "gemini-4-hydrogen-medium", "metadata": {"project": "demo"}}
                yolodesk_agent.report_launched_session("http://hub", None, job, result)
                self.assertEqual(json.loads(path.read_text()),
                                 {"model": "gemini-4-hydrogen-medium", "project": "demo"})

    def test_delete_recent_antigravity_session_sets_hidden_metadata_before_recent_limit(self):
        identifier = "00000000-0000-0000-0000-000000000001"
        other = "00000000-0000-0000-0000-000000000002"
        with TemporaryDirectory() as directory, TemporaryDirectory() as state_home:
            root = Path(directory)
            app = root / "antigravity-cli"
            app.mkdir()
            path = app / "conversation_summaries.db"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE conversation_summaries "
                           "(conversation_id, workspace_uris, title, last_modified_time, status, killed, parent_conversation_id)")
                db.executemany("INSERT INTO conversation_summaries VALUES (?, '[]', ?, ?, 'IDLE', 0, '')", [
                    (identifier, "Hidden project", "2026-11-27T12:00:00Z"),
                    (other, "Older project", "2026-11-26T12:00:00Z"),
                ])
            job = {"runtime": "antigravity", "session_id": identifier}
            with (patch.object(local_sessions, "WORKSPACE_ROOT", Path(state_home) / "yolo"),
                  patch.object(local_sessions, "session_sources", return_value=((local_sessions.antigravity, root),)),
                  patch.object(local_sessions, "is_running", return_value=False),
                  patch.object(local_sessions, "RECENT_LIMIT", 1)):
                meta_path = local_sessions.session_metadata_path(identifier)
                meta_path.parent.mkdir(parents=True, exist_ok=True)
                meta_path.write_text(json.dumps({"project": "yolodesk"}))
                self.assertEqual(yolodesk_agent.delete_recent_session(job), {"removed": True})
                self.assertEqual(yolodesk_agent.delete_recent_session(job), {"removed": True})
                self.assertEqual(json.loads(meta_path.read_text()), {"hidden": True, "project": "yolodesk"})
                self.assertEqual([row["session_id"] for row in local_sessions.antigravity(root)], [other])
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("SELECT title FROM conversation_summaries WHERE conversation_id = ?",
                                                (identifier,)).fetchone()[0], "Hidden project")
                    with patch.object(local_sessions, "run_listing", return_value=[]):
                        active = local_sessions.antigravity_rows(db, {identifier: "9:%20"})
                    self.assertEqual((active[0]["name"], active[0]["tmux_pane"]), ("Hidden project", "9:%20"))

    def test_delete_recent_claude_session_sets_hidden_metadata_without_touching_transcript(self):
        identifier = "00000000-0000-0000-0000-000000000001"
        other = "00000000-0000-0000-0000-000000000002"
        with TemporaryDirectory() as directory, TemporaryDirectory() as state_home:
            root = Path(directory)
            project = root / "projects" / "example"
            project.mkdir(parents=True)
            transcript = project / f"{identifier}.jsonl"
            transcript.write_text(json.dumps({"type": "summary", "summary": "Hidden project", "cwd": "/x"}))
            (project / f"{other}.jsonl").write_text(json.dumps({"type": "summary", "summary": "Other", "cwd": "/x"}) + "\n")
            job = {"runtime": "claude", "session_id": identifier}
            sources = patch.object(local_sessions, "session_sources", return_value=((local_sessions.claude, root),))
            with (patch.object(local_sessions, "WORKSPACE_ROOT", Path(state_home) / "yolo"),
                  sources, patch.object(local_sessions, "tmux_panes", return_value={})):
                # Warm claude_session cache before hiding.
                self.assertEqual({row["session_id"] for row in local_sessions.claude(root)}, {identifier, other})
                with patch.object(local_sessions, "is_running", return_value=True):
                    with self.assertRaisesRegex(ValueError, "running session"):
                        yolodesk_agent.delete_recent_session(job)
                with patch.object(local_sessions, "is_running", return_value=False):
                    self.assertEqual(yolodesk_agent.delete_recent_session(job), {"removed": True})
                    self.assertEqual(yolodesk_agent.delete_recent_session(job), {"removed": True})
                self.assertEqual([row["session_id"] for row in local_sessions.claude(root)], [other])
                with patch.object(local_sessions, "pane_addresses", return_value={identifier: "9:%20"}):
                    active = [row for row in local_sessions.claude(root) if row["session_id"] == identifier]
                meta_path = local_sessions.session_metadata_path(identifier)
                self.assertEqual(json.loads(meta_path.read_text()), {"hidden": True})
            lines = transcript.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual((active[0]["name"], active[0]["tmux_pane"]), ("Hidden project", "9:%20"))
            self.assertEqual(active[0]["metadata"], {"hidden": True})

    def test_delete_recent_codex_session_sets_hidden_metadata(self):
        identifier = "00000000-0000-0000-0000-000000000001"
        with TemporaryDirectory() as state_home:
            with (
                patch.object(local_sessions, "WORKSPACE_ROOT", Path(state_home) / "yolo"),
                patch.object(local_sessions, "is_running", return_value=False),
                patch.object(yolodesk_agent.ai_usage, "codex_app_request") as request,
            ):
                self.assertEqual(yolodesk_agent.delete_recent_session({
                    "runtime": "codex", "session_id": identifier,
                }), {"removed": True})
                meta_path = local_sessions.session_metadata_path(identifier)
                self.assertEqual(json.loads(meta_path.read_text()), {"hidden": True})
            request.assert_not_called()

    def test_delete_recent_sessions_reports_which_ones_were_removed(self):
        hidden = "00000000-0000-0000-0000-000000000001"
        running = "00000000-0000-0000-0000-000000000002"
        sessions = [{"runtime": "codex", "session_id": hidden}, {"runtime": "codex", "session_id": running},
                    {"runtime": "codex", "session_id": "not-a-uuid"}]
        with TemporaryDirectory() as state_home:
            with (
                patch.object(local_sessions, "WORKSPACE_ROOT", Path(state_home) / "yolo"),
                patch.object(local_sessions, "is_running", side_effect=lambda _, i: i == running),
            ):
                self.assertEqual(yolodesk_agent.delete_recent_sessions({"sessions": sessions}),
                                 {"removed": sessions[:1]})
                self.assertEqual(json.loads(local_sessions.session_metadata_path(hidden).read_text()),
                                 {"hidden": True})
                self.assertFalse(local_sessions.session_metadata_path(running).exists())

    def test_codex_hidden_threads_leave_recent_but_stay_active(self):
        hidden_id = "00000000-0000-0000-0000-000000000001"
        shown_id = "00000000-0000-0000-0000-000000000002"
        with TemporaryDirectory() as directory, TemporaryDirectory() as state_home:
            root = Path(directory)
            with closing(sqlite3.connect(root / "state_1.sqlite")) as db, db:
                db.execute("CREATE TABLE threads (id, cwd, title, name, updated_at, archived, source)")
                db.executemany("INSERT INTO threads VALUES (?, '', 'Title', ?, ?, 0, 'cli')", [
                    (hidden_id, "Hidden", 3), (shown_id, "Shown", 2),
                ])
            with (patch.object(local_sessions, "WORKSPACE_ROOT", Path(state_home) / "yolo"),
                  patch.object(local_sessions, "RECENT_LIMIT", 1)):
                meta_path = local_sessions.session_metadata_path(hidden_id)
                meta_path.parent.mkdir(parents=True, exist_ok=True)
                meta_path.write_text(json.dumps({"hidden": True}))
                self.assertEqual([row["name"] for row in local_sessions.codex(root)], ["Shown"])
                with patch.object(local_sessions, "pane_addresses", return_value={hidden_id: "9:%1"}):
                    self.assertEqual([row["name"] for row in local_sessions.codex(root)], ["Hidden", "Shown"])

    def test_collect_keeps_all_older_tmux_sessions_and_ten_recent_sessions(self):
        addresses = {f"active-{i}": f"9:%{i}" for i in range(21)}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with closing(sqlite3.connect(root / "state_1.sqlite")) as db, db:
                db.execute("CREATE TABLE threads (id, cwd, title, updated_at, archived, source)")
                db.executemany(
                    "INSERT INTO threads VALUES (?, '', ?, ?, 0, 'cli')",
                    [(identifier, identifier if i else "", i + 1) for i, identifier in enumerate(addresses)]
                    + [(f"recent-{i}", f"recent-{i}", i + 100) for i in range(25)]
                    + [(f"blank-{i}", title, i + 200) for i, title in enumerate([" ", "Untitled", None])],
                )
                db.execute("INSERT INTO threads VALUES ('archived', '', 'Archived thread', 300, 1, 'cli')")
                db.execute("UPDATE threads SET archived = 1 WHERE id = 'active-0'")
            with (
                patch.dict("os.environ", {"CODEX_HOME": directory}),
                patch.object(local_sessions, "tmux_panes", return_value={}),
                patch.object(local_sessions, "pane_addresses", return_value=addresses),
                patch.object(local_sessions, "claude", return_value=[], __name__="claude"),
                patch.object(local_sessions, "antigravity", return_value=[], __name__="antigravity"),
                patch.object(local_sessions, "copilot", return_value=[], __name__="copilot"),
                patch.object(local_sessions, "pi", return_value=[], __name__="pi"),
                patch.object(local_sessions, "RECENT_LIMIT", 10),
            ):
                rows = local_sessions.collect()
        self.assertEqual({row["tmux_pane"] for row in rows[:21]}, set(addresses.values()))
        self.assertEqual([row["name"] for row in rows[21:]], [f"recent-{i}" for i in range(24, 14, -1)])

    def test_codex_id_comes_from_the_pane_process_lock(self):
        identifier = "01a208b1-c051-7c33-91a2-affad0000000"
        root = Path("/unused")
        pane = local_sessions.Pane("9:%11", 42)
        lock = root / "thread-writer-locks" / f"{identifier}.lock"
        with patch.object(local_sessions, "open_paths", return_value=[lock]) as open_paths:
            self.assertEqual(local_sessions.codex_live_id(root, pane), identifier)
        open_paths.assert_called_once_with(42)

    def test_codex_with_multiple_thread_locks_is_ambiguous(self):
        first = "01a208b1-c051-7c33-91a2-affad0000000"
        second = "01a208b1-c051-7c33-91a2-affad0000001"
        root = Path("/unused")
        pane = local_sessions.Pane("9:%11", 42)
        locks = [root / "thread-writer-locks" / f"{identifier}.lock" for identifier in (first, second)]
        with patch.object(local_sessions, "open_paths", return_value=locks):
            self.assertIsNone(local_sessions.codex_live_id(root, pane))

    def test_only_live_recognized_pane_processes_are_collected(self):
        panes = ["9:%11\t/dev/pts/3\t0", "9:%21\t/dev/pts/4\t1"]
        processes = ["123 pts/3 codex", "124 pts/3 bash", "125 pts/4 claude", "126 pts/7 agy",
                     "127 pts/3 node-MainThread", "128 pts/3 MainThread"]
        # Copilot's native binary renames its main thread, so it is known by its program file.
        exes = {"124": "/usr/bin/bash", "127": "/opt/node/bin/node",
                "128": "/opt/node/lib/node_modules/@github/copilot-linux-x64/copilot"}
        with (patch.object(local_sessions, "run_listing", side_effect=[panes, processes]),
              patch.object(local_sessions.os, "readlink", side_effect=lambda path: exes[path.split("/")[2]])):
            self.assertEqual(local_sessions.tmux_panes(), {
                "codex": [local_sessions.Pane("9:%11", 123)],
                "copilot": [local_sessions.Pane("9:%11", 128)],
            })

    def test_ai_review_sessions_are_excluded_across_runtimes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            # Antigravity DB with review sessions newer than a real session
            agy_dir = root / "antigravity-cli"
            agy_dir.mkdir()
            with closing(sqlite3.connect(agy_dir / "conversation_summaries.db")) as db, db:
                db.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id, workspace_uris, title, last_modified_time, status, killed, parent_conversation_id)"
                )
                db.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, '')",
                    [
                        ("00000000-0000-0000-0000-000000000001", '["file:///tmp/yolodesk-review-abc123"]',
                         "Review 1", "2026-11-25T15:00:00Z", "CASCADE_RUN_STATUS_IDLE", 0),
                        ("00000000-0000-0000-0000-000000000002", '["file:///home/flynn/git/lastlook"]',
                         "Real Agy", "2026-11-25T14:00:00Z", "CASCADE_RUN_STATUS_IDLE", 0),
                    ],
                )
            self.assertEqual([r["name"] for r in local_sessions.antigravity(root)], ["Real Agy"])

            # Codex DB with a review session and a real session
            with closing(sqlite3.connect(root / "state_1.sqlite")) as db, db:
                db.execute("CREATE TABLE threads (id, cwd, title, updated_at, archived, source)")
                db.executemany(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, 0, 'cli')",
                    [
                        ("00000000-0000-0000-0000-000000000003", "/tmp/yolodesk-review-xyz", "Review Codex", 200),
                        ("00000000-0000-0000-0000-000000000004", "/home/flynn/git/lastlook", "Real Codex", 100),
                    ],
                )
            self.assertEqual([r["name"] for r in local_sessions.codex(root)], ["Real Codex"])

            # Claude JSONL session in a review directory
            proj = root / "projects" / "review"
            proj.mkdir(parents=True)
            review_jsonl = proj / "00000000-0000-0000-0000-000000000005.jsonl"
            review_jsonl.write_text('{"cwd": "/tmp/yolodesk-review-999", "summary": "Review Claude"}\n')
            real_jsonl = proj / "00000000-0000-0000-0000-000000000006.jsonl"
            real_jsonl.write_text('{"cwd": "/home/flynn/git/lastlook", "summary": "Real Claude"}\n')
            self.assertEqual([r["name"] for r in local_sessions.claude(root)], ["Real Claude"])

    def test_untitled_claude_session_is_named_after_its_first_prompt(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            proj = root / "projects" / "app"
            proj.mkdir(parents=True)
            prompt = '{"project": "yolodesk"}\n\nFix   the\nlogin  ' + "x" * 200
            (proj / "00000000-0000-0000-0000-000000000007.jsonl").write_text(
                json.dumps({"cwd": "/home/flynn", "type": "user", "message": {"content": "<command-name>/login"}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": prompt}}) + "\n"
                + json.dumps({"type": "user", "message": {"content": "Second prompt"}}) + "\n"
            )
            with (patch.object(local_sessions, "WORKSPACE_ROOT", root / "yolo"),
                  patch.object(local_sessions, "tmux_panes", return_value={})):
                [row] = local_sessions.claude(root)
            self.assertEqual(row["name"], ("Fix the login " + "x" * 200)[:100])


class SessionLaunchTests(unittest.TestCase):
    def test_trust_session_directory_updates_codex_claude_and_antigravity_configs(self):
        with TemporaryDirectory() as root_str:
            home = Path(root_str) / "home"
            project = home / "git" / "new-repo"
            project.mkdir(parents=True)
            resolved = str(project.resolve())

            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text('model = "gpt-5"\n# keep comment\n', encoding="utf-8")

            claude_cfg = home / ".claude.json"
            claude_cfg.write_text(json.dumps({
                "theme": "dark",
                "projects": {"/existing": {"hasTrustDialogAccepted": True}},
            }), encoding="utf-8")

            agy_cfg = home / ".gemini" / "antigravity-cli" / "settings.json"
            agy_cfg.parent.mkdir(parents=True)
            agy_cfg.write_text(json.dumps({
                "model": "default",
                "trustedWorkspaces": ["/existing"],
            }), encoding="utf-8")

            env = {k: v for k, v in yolodesk_agent.os.environ.items()
                   if k not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR")}
            with (
                patch.object(yolodesk_agent.Path, "home", return_value=home),
                patch.dict(yolodesk_agent.os.environ, env, clear=True),
            ):
                yolodesk_agent.trust_session_directory("codex", str(project))
                yolodesk_agent.trust_session_directory("codex", str(project))
                codex_text = codex_cfg.read_text(encoding="utf-8")
                self.assertIn("# keep comment", codex_text)
                codex_data = yolodesk_agent.tomllib.loads(codex_text)
                self.assertEqual(codex_data["projects"][resolved], {"trust_level": "trusted"})
                self.assertEqual(codex_text.count(f"[projects.{json.dumps(resolved)}]"), 1)

                yolodesk_agent.trust_session_directory("claude", str(project))
                yolodesk_agent.trust_session_directory("claude", str(project))
                claude_data = json.loads(claude_cfg.read_text(encoding="utf-8"))
                self.assertEqual(claude_data["theme"], "dark")
                self.assertEqual(claude_data["projects"]["/existing"], {"hasTrustDialogAccepted": True})
                self.assertEqual(claude_data["projects"][resolved], {"hasTrustDialogAccepted": True})

                yolodesk_agent.trust_session_directory("antigravity", str(project))
                yolodesk_agent.trust_session_directory("antigravity", str(project))
                agy_data = json.loads(agy_cfg.read_text(encoding="utf-8"))
                self.assertEqual(agy_data["model"], "default")
                self.assertEqual(agy_data["trustedWorkspaces"], ["/existing", resolved])

    def test_launch_session_prepends_metadata_json_to_initial_prompt(self):
        import base64
        from types import SimpleNamespace
        import uuid

        with TemporaryDirectory(prefix="yolodesk-test-") as tmp_dir:
            state_home = Path(tmp_dir) / "state"
            launched = []

            def fake_tmux(*args):
                launched.append(args)
                return "123:%7\n"

            agy_id = "66666666-6666-4666-8666-666666666666"
            claude_ids = iter([
                uuid.UUID("11111111-1111-4111-8111-111111111111"),
                uuid.UUID("22222222-2222-4222-8222-222222222222"),
                uuid.UUID("33333333-3333-4333-8333-333333333333"),
            ])

            with (
                patch.object(local_sessions, "WORKSPACE_ROOT", Path(str(state_home)) / "yolo"),
                patch.object(yolodesk_agent.uuid, "uuid4", side_effect=lambda: next(claude_ids)),
                patch.object(yolodesk_agent, "start_antigravity_session", return_value=agy_id) as agy_start,
                patch.object(yolodesk_agent.local_sessions, "collect", return_value=[]),
                patch.object(yolodesk_agent.shutil, "which", return_value="/usr/bin/fake"),
                patch.object(yolodesk_agent, "trust_session_directory"),
                patch.object(yolodesk_agent.subprocess, "run",
                             return_value=SimpleNamespace(returncode=0)),
                patch.object(yolodesk_agent, "preview_tmux", side_effect=fake_tmux),
            ):
                result = yolodesk_agent.launch_session({
                    "id": "a" * 32,
                    "action": "start",
                    "runtime": "antigravity",
                    "directory": tmp_dir,
                    "prompt": "Check logs",
                    "metadata": {"source": "cron", "hidden": True},
                })
                agy_start.assert_called_once_with("/usr/bin/fake", str(Path.home()))
                cwd, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertEqual(cwd, str(Path.home()))
                meta_dir = state_home / "yolo"
                agy_workspace = f"{meta_dir}/{agy_id}"
                agy_metadata = {"source": "cron", "hidden": True, "workspace": agy_workspace}
                self.assertEqual(result, {"pane": "123:%7", "target": "123:%7",
                                          "session": {"session_id": agy_id, "metadata": agy_metadata}})
                self.assertEqual(json.loads(Path(agy_workspace, "ysession.json").read_text()), agy_metadata)
                agy_suffix = (f"Session metadata file: {agy_workspace}/ysession.json\n\n"
                              + yolodesk_agent.workspace_instructions(agy_workspace))
                self.assertEqual(argv, [
                    "/usr/bin/fake", "--conversation", agy_id,
                    f'--prompt-interactive={{"hidden": true, "source": "cron", "workspace": "{agy_workspace}"}}\n\n'
                    "Check logs\n\n" + agy_suffix,
                ])

                yolodesk_agent.launch_session({
                    "id": "9" * 32,
                    "action": "start",
                    "runtime": "antigravity",
                    "directory": tmp_dir,
                    "prompt": "",
                    "metadata": {"project_name": "demo"},
                })
                _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertEqual(argv, [
                    "/usr/bin/fake", "--conversation", agy_id,
                    f'--prompt-interactive={{"project_name": "demo", "workspace": "{agy_workspace}"}}\n\n'
                    + agy_suffix,
                ])

                result = yolodesk_agent.launch_session({
                    "id": "b" * 32,
                    "action": "start",
                    "runtime": "claude",
                    "directory": tmp_dir,
                    "prompt": "Fix bug",
                    "metadata": {"project_name": "demo"},
                })
                first_id = "11111111-1111-4111-8111-111111111111"
                first_workspace = f"{meta_dir}/{first_id}"
                first_metadata = {"project_name": "demo", "workspace": first_workspace}
                self.assertEqual(result, {
                    "pane": "123:%7", "target": "123:%7",
                    "session": {"session_id": first_id, "metadata": first_metadata},
                })
                first_meta_path = state_home / "yolo" / first_id / "ysession.json"
                self.assertEqual(json.loads(first_meta_path.read_text(encoding="utf-8")), first_metadata)
                self.assertTrue(first_meta_path.with_name("attachments").is_dir())
                _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertEqual(argv, [
                    "/usr/bin/fake", "--session-id", first_id, "--",
                    f'{{"project_name": "demo", "workspace": "{first_workspace}"}}\n\nFix bug\n\n'
                    f"Session metadata file: {first_meta_path}\n\n"
                    + yolodesk_agent.workspace_instructions(first_workspace),
                ])

                yolodesk_agent.launch_session({
                    "id": "e" * 32,
                    "action": "start",
                    "runtime": "claude",
                    "directory": tmp_dir,
                    "prompt": "",
                    "metadata": {"hidden": True},
                })
                second_id = "22222222-2222-4222-8222-222222222222"
                second_meta_path = state_home / "yolo" / second_id / "ysession.json"
                second_workspace = f"{meta_dir}/{second_id}"
                self.assertEqual(json.loads(second_meta_path.read_text(encoding="utf-8")),
                                 {"hidden": True, "workspace": second_workspace})
                _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertEqual(argv, [
                    "/usr/bin/fake", "--session-id", second_id, "--",
                    f'{{"hidden": true, "workspace": "{second_workspace}"}}\n\n'
                    f"Session metadata file: {second_meta_path}\n\n"
                    + yolodesk_agent.workspace_instructions(second_workspace),
                ])

                yolodesk_agent.launch_session({
                    "id": "1" * 32,
                    "action": "start",
                    "runtime": "antigravity",
                    "model": "claude-sonnet-5-5-medium",
                    "directory": tmp_dir,
                    "prompt": "Hi",
                })
                _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertEqual(argv, [
                    "/usr/bin/fake", "--model", "claude-sonnet-5-5-medium",
                    "--prompt-interactive=Hi",
                ])

                # With metadata, the chosen model is saved along with it.
                yolodesk_agent.launch_session({
                    "id": "3" * 32,
                    "action": "start",
                    "runtime": "antigravity",
                    "model": "gemini-4-hydrogen-medium",
                    "prompt": "Hi",
                    "metadata": {"project": "demo"},
                })
                _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertEqual(argv[1:4], ["--conversation", agy_id, "--model"])
                self.assertTrue(argv[5].startswith(
                    '--prompt-interactive={"model": "gemini-4-hydrogen-medium", "project": "demo", '
                    f'"workspace": "{agy_workspace}"}}\n\nHi\n\n'))

                with self.assertRaises(ValueError):
                    yolodesk_agent.launch_session({
                        "id": "2" * 32,
                        "action": "start",
                        "runtime": "antigravity",
                        "model": "unknown-model",
                        "directory": tmp_dir,
                        "prompt": "Hi",
                    })

                yolodesk_agent.launch_session({
                    "id": "c" * 32,
                    "action": "start",
                    "runtime": "codex",
                    "directory": tmp_dir,
                    "prompt": "Hi",
                    "metadata": {},
                })
                _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertEqual(argv, ["/usr/bin/fake", "--no-daemon", "--", "Hi"])

                codex_id = "55555555-5555-4555-8555-555555555555"
                codex_meta = {"project": "lastlook", "directories": ["~/git/lastlook"]}
                with patch.object(
                    yolodesk_agent.ai_usage, "codex_app_request",
                    return_value={"thread": {"id": codex_id}},
                ) as codex_rpc:
                    yolodesk_agent.launch_session({
                        "id": "8" * 32,
                        "action": "start",
                        "runtime": "codex",
                        "prompt": "Check tests",
                        "metadata": codex_meta,
                    })
                codex_rpc.assert_called_once_with(
                    "thread/start", {"cwd": str(Path.home()), "ephemeral": False},
                )
                codex_meta_path = state_home / "yolo" / codex_id / "ysession.json"
                workspace = f"{state_home}/yolo/{codex_id}"
                self.assertEqual(json.loads(codex_meta_path.read_text(encoding="utf-8")),
                                 {**codex_meta, "workspace": workspace})
                _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertEqual(argv, [
                    "/usr/bin/fake", "resume", "--no-daemon", codex_id, "--",
                    f'{{"directories": ["~/git/lastlook"], "project": "lastlook", "workspace": "{workspace}"}}\n\n'
                    f'Check tests\n\nSession metadata file: {codex_meta_path}\n\n'
                    + yolodesk_agent.workspace_instructions(workspace),
                ])
                self.assertIn(f"Session workspace: {workspace}\n", argv[-1])
                agents = state_home / "yolo" / "AGENTS.md"
                self.assertIn(f"read {agents}.", argv[-1])
                self.assertNotIn("worktree", argv[-1])
                self.assertEqual(agents.read_text(encoding="utf-8"), yolodesk_agent.WORKSPACE_AGENTS)
                readme = agents.with_name("README.md")
                for path in (agents, readme):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o444)
                    path.chmod(0o644)
                    path.write_text("My edits\n", encoding="utf-8")
                self.assertEqual(local_sessions.prompt_title(argv[-1]), "Check tests")

                yolodesk_agent.launch_session({
                    "id": "7" * 32, "action": "start", "runtime": "antigravity",
                    "prompt": "Check tests", "metadata": codex_meta,
                })
                _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                self.assertIn(f'"workspace": "{agy_workspace}"}}\n\nCheck tests\n\n', argv[-1])
                self.assertTrue(argv[-1].endswith(
                    f"\n\nSession workspace: {agy_workspace}\n"
                    f"Before running any other command, read {agents}."))
                # Each new session resets the shared files.
                for path, text in ((agents, yolodesk_agent.WORKSPACE_AGENTS),
                                   (readme, yolodesk_agent.WORKSPACE_README)):
                    self.assertEqual(path.read_text(encoding="utf-8"), text)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o444)

                # A failed write is only logged, separately for each file.
                with patch.object(yolodesk_agent, "_write_text_atomic", side_effect=OSError("disk full")), \
                        self.assertLogs(level="WARNING") as logs:
                    yolodesk_agent.reset_workspace_files()
                self.assertEqual(len(logs.output), 2)

                # A closed session's view reopens it with the typed message as its first prompt.
                for runtime, tail in (
                    ("codex", ["resume", "--no-daemon", codex_id, "--", "-go on"]),
                    ("claude", ["--resume", codex_id, "--", "-go on"]),
                    ("antigravity", ["--conversation", codex_id, "--prompt-interactive=-go on"]),
                ):
                    with self.subTest(resume=runtime), patch.object(
                        yolodesk_agent.local_sessions, "collect",
                        return_value=[{"runtime": runtime, "session_id": codex_id, "name": "x"}],
                    ), patch.object(yolodesk_agent.local_sessions, "is_running", return_value=False):
                        yolodesk_agent.launch_session({
                            "id": "9" * 32, "action": "resume", "runtime": runtime,
                            "session_id": codex_id, "prompt": "-go on",
                        })
                        _, argv = json.loads(base64.urlsafe_b64decode(launched[-1][-1]).decode())
                        self.assertEqual(argv, ["/usr/bin/fake", *tail])

                with patch.object(yolodesk_agent, "preview_tmux", side_effect=OSError("tmux down")):
                    with self.assertRaises(OSError):
                        yolodesk_agent.launch_session({
                            "id": "f" * 32,
                            "action": "start",
                            "runtime": "claude",
                            "directory": tmp_dir,
                            "prompt": "Hi",
                            "metadata": {"project_name": "cleanup"},
                        })
                third_meta_path = (
                    state_home / "yolo"
                    / "33333333-3333-4333-8333-333333333333"
                )
                self.assertFalse(third_meta_path.exists())
                self.assertIn("ysession.json", (state_home / "yolo" / "README.md").read_text())

                for bad_meta in (["a"], "str", {"k": "x" * 4000}, {"k": float("nan")}):
                    with self.subTest(bad_meta=bad_meta), self.assertRaises(ValueError):
                        yolodesk_agent.launch_session({
                            "id": "d" * 32,
                            "action": "start",
                            "runtime": "claude",
                            "directory": tmp_dir,
                            "prompt": "Hi",
                            "metadata": bad_meta,
                        })

    def test_antigravity_session_id_comes_from_its_acp_server(self):
        identifier = "66666666-6666-4666-8666-666666666666"
        with TemporaryDirectory(prefix="yolodesk-agy-") as tmp_dir:
            agy = Path(tmp_dir) / "agy"

            def start(reply, tail=""):
                agy.write_text(f"""#!{sys.executable}
import json, sys, time
assert sys.argv[1:] == ["acp"]
for line in sys.stdin:
    request = json.loads(line)
    print("log line")
    print(json.dumps({{"method": "session/update", "params": {{}}}}))
    if request["method"] == "session/new":
        {reply}
    else:
        print(json.dumps({{"id": request["id"], "result": {{}}}}), flush=True)
{tail}
""")
                agy.chmod(0o755)
                return yolodesk_agent.start_antigravity_session(str(agy), tmp_dir)

            answer = "print(json.dumps({'id': 2, %s}), flush=True)"
            # It may finish saving after its input ends.
            saved = Path(tmp_dir) / "saved"
            valid = answer % f"'result': {{'sessionId': '{identifier.upper()}'}}"
            self.assertEqual(start(valid, f"time.sleep(0.2); open({str(saved)!r}, 'w')"), identifier)
            self.assertTrue(saved.exists())
            for reply, error in (
                (answer % "'error': {'message': 'Authentication required'}", "Authentication required"),
                (answer % "'result': {'sessionId': '../x'}", "valid session ID"),
                ("sys.exit(1)", "stopped"),
            ):
                with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                    start(reply)
            with patch.object(yolodesk_agent, "ACP_TIMEOUT_SECONDS", 0.5), self.assertRaisesRegex(ValueError, "too long"):
                start("time.sleep(30)")

    def test_antigravity_models_are_listed_once_an_hour_without_leaving_a_session(self):
        identifier = "66666666-6666-4666-8666-666666666666"
        answer = {"sessionId": identifier, "models": {"availableModels": [{"modelId": "gemini-low"}, {"modelId": "b"}]}}
        now = [1000.0]
        with (
            patch.dict(yolodesk_agent._antigravity_models, {"next": 0.0, "models": []}),
            patch.object(yolodesk_agent, "runtime_executable", return_value="/usr/bin/agy") as executable,
            patch.object(yolodesk_agent.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(yolodesk_agent, "new_antigravity_session", return_value=answer) as new_session,
            patch.object(yolodesk_agent.subprocess, "run") as run,
        ):
            for _ in range(2):
                self.assertEqual(yolodesk_agent.runtime_models(), {"antigravity": ["gemini-low", "b"]})
            self.assertEqual(new_session.call_count, 1)
            self.assertEqual([call.args[0] for call in run.call_args_list],
                             [["/usr/bin/agy", "conversations", "clean", "--yes", identifier]])
            # Its empty session stays off the list even if it cannot be deleted.
            self.assertTrue(local_sessions.is_review_path(new_session.call_args.args[1]))
            run.side_effect = OSError("broken")
            now[0] += yolodesk_agent.ANTIGRAVITY_MODELS_SECONDS
            with self.assertLogs(level="WARNING"):
                self.assertEqual(yolodesk_agent.runtime_models(), {"antigravity": ["gemini-low", "b"]})
            # No list: unknown again, and asked again sooner.
            for bad in ({}, {"models": None}, {"models": {"availableModels": [{}]}}, ValueError("signed out")):
                now[0] += yolodesk_agent.ANTIGRAVITY_MODELS_SECONDS
                new_session.side_effect = [bad if isinstance(bad, Exception) else {"sessionId": identifier, **bad}]
                with self.subTest(bad=bad), self.assertLogs(level="WARNING"):
                    self.assertEqual(yolodesk_agent.runtime_models(), {})
            now[0] += yolodesk_agent.ANTIGRAVITY_MODELS_RETRY_SECONDS
            new_session.side_effect = None
            with self.assertLogs(level="WARNING"):
                self.assertEqual(yolodesk_agent.runtime_models(), {"antigravity": ["gemini-low", "b"]})
            executable.return_value = None
            self.assertEqual(yolodesk_agent.runtime_models(), {})

    def test_session_metadata_reads_persisted_file_only(self):
        with TemporaryDirectory(prefix="yolodesk-state-") as state_home:
            with patch.object(local_sessions, "WORKSPACE_ROOT", Path(state_home) / "yolo"):
                plain = local_sessions.session("codex", "~/git/lastlook", "Normal", 100.0)
                self.assertEqual(plain["metadata"], {})

                session_id = "44444444-4444-4444-8444-444444444444"
                meta_path = local_sessions.session_metadata_path(session_id)
                meta_path.parent.mkdir(parents=True, exist_ok=True)
                meta_path.write_text(json.dumps({"project": "alpha", "directories": ["~/git/lastlook"]}), encoding="utf-8")
                stored = local_sessions.session(
                    "claude", "~/git/lastlook", "Named", 100.0, identifier=session_id,
                )
                self.assertEqual(stored["metadata"], {
                    "project": "alpha", "directories": ["~/git/lastlook"],
                })
                self.assertEqual(stored["name"], "Named")

                meta_path.write_text(
                    json.dumps({"project": "alpha", "title": "  Custom   fork\ntitle  "}),
                    encoding="utf-8",
                )
                titled = local_sessions.session(
                    "codex", "~/git/lastlook", "Continue the work from...", 100.0, identifier=session_id,
                )
                self.assertEqual(titled["name"], "Custom fork title")

                meta_path.write_text(json.dumps({"title": "   "}), encoding="utf-8")
                blank_title = local_sessions.session(
                    "codex", "~/git/lastlook", "Fallback name", 100.0, identifier=session_id,
                )
                self.assertEqual(blank_title["name"], "Fallback name")
