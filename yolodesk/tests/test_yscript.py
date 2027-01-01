import contextlib
from hashlib import sha256
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import uuid
from yolodesk_server.approvals import (
    APPEAL_HINT,
    DIRECTORY_HINT,
    DIRECTORY_RULE_ID,
    ApprovalHub,
    SCRIPT_MAX_PENDING,
    SCRIPT_TTL_SECONDS,
    YSCRIPT_UNKNOWN_REASON,
)
from yolodesk_server.rules import BUNDLED_RULES_PATH, Rule, RuleStore
from yolodesk_server.shell import (
    PIPED_CODE_REASON,
    TEMP_PYTHON_REASON,
    TEMP_SHELL_REASON,
    UnsupportedShell,
    YscriptWord,
    _command_matches_prefix,
    _has_yscript,
    parse_shell_command,
    part_directories,
)
from yolodesk_server.web import make_handler

AGENT_DIR = Path(__file__).resolve().parents[2] / "yolodesk-agent"
with patch.object(sys, "path", [str(AGENT_DIR), *sys.path]):
    import review_python
    import yolodesk_agent
    import yscript

CODE = "import sys\nprint('hello', sys.argv[1:])\n"
ID = "abc123"
RUN = f"python3 -I <(yscript get {ID})"


class HubCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.rules = RuleStore(self.tmp / "rules.json", BUNDLED_RULES_PATH)
        # Reviews only become jobs, so no reviewer runs.
        self.hub = ApprovalHub(self.rules, remote_review=True)
        self.hub._script_ids[sha256(CODE.encode()).digest()] = ID

    def request(self, command, cwd="/root"):
        return self.hub.create_request(
            {"tool": "Bash", "arguments": {"command": command}, "context": {"cwd": cwd}},
            str(len(self.hub._requests)),
        )[0]

    def submit(self, code=CODE, cwd="/root"):
        review_id = self.hub.submit_script(code, cwd, "/tmp/x.py")["id"]
        return self.hub._pending_script(review_id)["id"]

    def accept(self, code=CODE, cwd="/root"):
        return self.hub.decide_request(self.submit(code, cwd), "approved")

    def assertDenied(self, command, reason, **kwargs):
        record = self.request(command, **kwargs)
        self.assertEqual((record["status"], (record["decision"] or {}).get("reason")), ("denied", reason), command)


class ParserTests(unittest.TestCase):
    def test_substitution_is_one_special_word(self):
        part, = parse_shell_command(RUN + " --flag value 2>&1")
        self.assertEqual(part.words, ["python3", "-I", "<yscript>", "--flag", "value"])
        self.assertIsInstance(part.words[2], YscriptWord)
        self.assertEqual(part.words[2].script_id, ID)
        for command in (f"timeout 5 {RUN}", f"cat data | {RUN} | head -1", f"cd /x && {RUN}", f"bash -c '{RUN}'"):
            with self.subTest(command=command):
                words = [w for p in parse_shell_command(command) for w in p.words]
                self.assertTrue(_has_yscript(words))

    def test_other_substitutions_and_forms_are_rejected(self):
        sub = f"<(yscript get {ID})"
        for command in (
            "python3 -I <(cat /tmp/x.py)", f"python3 -I <(yscript get {ID}; id)", f"python3 -I <(yscript get {ID[:-1]})",
            f"python3 -I <(yscript  get {ID})", f"python3 -I x{sub}", f"python3 -I {sub}x", f"python3 -I {sub}{sub}",
            f"python3 -I < {sub}", f"python3 -I >{sub}", f"python3 {sub}", f"python3 -i {sub}", f"python3 -I -i {sub}",
            f"python3 -I x.py {sub}", f"python3 -I {sub} {sub}", f"X=1 {RUN}", f"env X=1 {RUN}", f"env -C /x {RUN}",
            f"X=1 bash -c '{RUN}'", f"cat x | xargs {RUN}", f"cat x | xargs --unknown {RUN}", sub, f"X={sub} ls",
        ):
            with self.subTest(command=command), self.assertRaises(UnsupportedShell):
                parse_shell_command(command)

    def test_only_the_token_matches(self):
        matches = _command_matches_prefix
        self.assertTrue(matches(RUN, "python3 -I <yscript>"))
        self.assertTrue(matches(RUN + " -v", "python3 -I <yscript> *"))
        self.assertTrue(matches(RUN + " -v", "python3 * <yscript> -v"))
        self.assertFalse(matches(RUN + " -v", "python3 -I <yscript>"))
        for prefix in ("*", "python3 *", "python3 -I *", "python3 -I <*", "python3 -I <yscript*", "* *"):
            with self.subTest(prefix=prefix):
                self.assertFalse(matches(RUN, prefix))
        for text in ("'<yscript>'", f"'<(yscript get {ID})'"):
            with self.subTest(text=text):
                self.assertFalse(matches(f"python3 -I {text}", "python3 -I <yscript>"))

    def test_directories(self):
        def last(command, cwd="/a"):
            return part_directories(parse_shell_command(command), cwd)[-1]

        for command, expected in (
            ("ls", "/a"), ("cd b && ls", "/a/b"), ("cd /b && cd .. && ls | wc", "/"), ("cd b; ls", None),
            ("cd b && ls; pwd", None), ("cd b || ls", None), ("ls || cd b && ls", None), ("cd - && ls", None),
            ("pushd /b && ls", None), ("ls | cd b && ls", None), ("bash -c 'cd b && ls' && ls", None),
        ):
            with self.subTest(command=command):
                self.assertEqual(last(command), expected)
        self.assertIsNone(last("ls", None))


class HubTests(HubCase):
    REASON = "Too broad. Prefer simple, explicit scripts."

    def test_accepted_script_runs_repeatedly_without_arguments(self):
        self.assertDenied(RUN, YSCRIPT_UNKNOWN_REASON)
        submitted = self.hub.submit_script(CODE, "/root", "/tmp/x.py")
        self.assertEqual(submitted["status"], "pending")
        self.assertDenied(RUN, YSCRIPT_UNKNOWN_REASON)
        self.accept()
        self.assertEqual(self.hub.submit_script(CODE, "/root", "/tmp/x.py"),
                         {"id": submitted["id"], "status": "accepted", "script_id": ID})
        self.assertIsNone(self.hub.fetch_script(submitted["id"]))
        self.assertEqual(self.hub.fetch_script(ID), CODE)
        for command in (RUN, RUN, f"echo a | {RUN} | wc -l"):
            self.assertEqual(self.request(command)["status"], "approved", command)
        self.assertEqual(self.request(RUN, cwd="/home/u")["status"], "approved")
        self.assertEqual(self.hub.submit_script(CODE, "/home/u", "/tmp/x.py")["status"], "accepted")
        self.assertEqual([r for r in self.rules.list_rules() if not r.get("bundled")], [])

    def test_a_call_with_arguments_is_an_ordinary_command(self):
        for rule in (Rule(id="t", kind="tool", tool="*"),
                     Rule(id="p", kind="command_prefix", tool="run", prefix="python3 *")):
            self.rules.add_rule(rule)
        self.accept()
        for command in (RUN + " --delete /home", f"cd /home/u && {RUN} -v"):
            with self.subTest(command=command):
                record = self.request(command)
                self.assertEqual(record["status"], "pending")
                target = record["subcommands"][1] if record["subcommands"] else record
                self.assertEqual((target["python_script"], target["review"]), (None, None))
                self.hub.decide_request(record["id"], "approved", allow_always="exact", sub_index=target.get("index"))
                self.assertEqual(self.request(command)["status"], "approved")
        self.assertEqual(self.request(RUN + " --delete /")["status"], "pending")
        self.hub.revoke_script(ID)
        self.assertDenied(RUN + " --delete /home", YSCRIPT_UNKNOWN_REASON)

    def test_rule_may_name_an_argument(self):
        self.accept()
        self.rules.add_rule(Rule(id="v", kind="command_prefix", tool="run", prefix="python3 -I <yscript> -v"))
        self.assertEqual(self.request(RUN + " -v")["status"], "approved")
        self.assertEqual(self.request(RUN + " -v -x")["status"], "pending")

    def test_only_the_submission_is_reviewed(self):
        self.submit()
        job = self.hub.claim_review_job(wait=0)
        self.assertEqual((job["type"], job["cwd"], job["code"]), ("review_python", "/root", CODE))
        self.accept()
        for command in (RUN + " -v", f"cd sub && {RUN} -v"):
            self.assertEqual(self.request(command)["status"], "pending")
        self.assertIsNone(self.hub.claim_review_job(wait=0))

    def test_reviews_and_accepted_codes_have_ids_of_different_length(self):
        first, second = (self.hub.submit_script(code, "/root", "/tmp/x.py")["id"] for code in ("print(1)", "print(2)"))
        self.assertRegex(first, "^[0-9a-f]{8}$")
        self.assertEqual(self.hub.submit_script("print(1)", "/other", "/tmp/y.py")["id"], first)
        self.assertNotEqual(first, second)
        self.hub.decide_request(self.hub._pending_script(first)["id"], "approved")
        accepted = self.hub.script_status(first)["script_id"]
        self.assertRegex(accepted, "^[0-9a-f]{6}$")
        with patch.object(uuid, "uuid4", side_effect=[Mock(hex=accepted + "0"), Mock(hex="fedcba0")]):
            self.assertEqual(self.hub._script_id(b"print(3)"), "fedcba")

    def test_other_programs_ask_once(self):
        self.accept()
        for command in ("node /tmp/x.js", "node ../tmp/x.js"):
            with self.subTest(command=command):
                for _ in range(2):
                    record = self.request(command)
                    self.assertEqual(record["status"], "pending")
                    self.hub.decide_request(record["id"], "approved", allow_always="exact")
        record = self.request("node app.js")
        self.hub.decide_request(record["id"], "approved", allow_always="exact")
        self.assertEqual(self.request("node app.js")["status"], "approved")

    def test_acceptance_expires_can_be_revoked_and_ends_with_a_restart(self):
        self.accept()
        script, = self.hub.ui_state()["scripts"]
        self.assertEqual((script["id"], script["name"]), (ID, "/tmp/x.py"))
        self.assertEqual(ApprovalHub(self.rules).ui_state()["scripts"], [])
        with patch("time.time", return_value=time.time() + SCRIPT_TTL_SECONDS + 1):
            self.assertDenied(RUN, YSCRIPT_UNKNOWN_REASON)
            self.assertIsNone(self.hub.fetch_script(ID))
        self.accept()
        self.assertTrue(self.hub.revoke_script(ID))
        self.assertDenied(RUN, YSCRIPT_UNKNOWN_REASON)

    def test_pending_script_ends_with_a_restart(self):
        self.submit()
        self.assertEqual(ApprovalHub(self.rules, remote_review=True).ui_state()["pending"], [])

    def test_an_id_never_gets_other_code(self):
        self.accept()
        self.accept("print('old')")
        self.assertEqual(self.hub.fetch_script(ID), CODE)
        other = self.hub.submit_script("print('old')", "/root", "/tmp/x.py")
        self.assertEqual(other["status"], "accepted")
        self.assertEqual(self.hub.fetch_script(other["script_id"]), "print('old')")

    def test_repeated_submission_gets_the_same_decision(self):
        req_id = self.submit()
        review_id = self.hub.submit_script(CODE, "/root", "/tmp/x.py")["id"]
        self.assertEqual(len(self.hub._requests), 1)
        self.hub.decide_request(req_id, "denied", "Deletes too much.")
        rejected = {"id": review_id, "status": "rejected", "reason": "Deletes too much.", "can_appeal": False}
        self.assertEqual(self.hub.submit_script(CODE, "/root", "/tmp/x.py"), rejected)
        self.assertEqual(self.hub.appeal_script(review_id, "Please."), rejected)

    def review(self, req_id, decision, **verdict):
        """The Yolodesk Agent reports a verdict on the only script under review."""
        job = self.hub.claim_review_job(wait=0)
        verdict = {"decision": decision, "explanation": "Prints.",
                   "deny_reason": "Too broad." if decision == "reject" else "", **verdict}
        self.assertEqual(self.hub.submit_review_result(job["id"], {"lease": job["lease"], "result": verdict}), 200)
        return self.hub.get_request(req_id)

    def review_denies(self, req_id):
        decided = self.review(req_id, "reject")
        self.assertEqual((decided["status"], decided["decision"]["labels"]), ("denied", ["ai-review", "auto"]))
        return decided

    def test_clear_verdicts_apply_at_once(self):
        inline = "python3 -c 'a = 1\nb = 2\nc = 3\nprint(a)'"
        self.rules.add_rule(Rule(id="ask", kind="command_prefix", tool="run", prefix="python3 *", action="ask-deny"))
        for decision, extra, status in (
            ("accept", {"confidence": "high"}, "approved"), ("accept", {"confidence": "low"}, "pending"),
            ("accept", {}, "pending"), ("reject", {"confidence": "low"}, "denied"),
            ("reject", {"confidence": "high"}, "denied"),
        ):
            for name, submit in (
                ("yscript", lambda: self.submit(f"print({decision!r}, {extra!r})")),
                ("inline", lambda: self.request(inline)["id"]),
                ("directory", lambda: self.request(inline, cwd="/etc")["id"]),
            ):
                with self.subTest(name=name, decision=decision, extra=extra):
                    record = self.review(submit(), decision, **extra)
                    self.assertEqual(record["status"], status)
                    self.hub.decide_request(record["id"], "denied")

    def test_an_accepted_script_does_not_accept_the_other_commands(self):
        script = "python3 -c 'a = 1\nb = 2\nc = 3\nprint(a)'"
        record = self.review(self.request(f"{script} && zed x")["id"], "accept", confidence="high")
        self.assertEqual(record["status"], "pending")
        self.assertEqual([s["status"] for s in record["subcommands"]], ["approved", "pending"])

    def test_a_failed_review_waits_for_the_operator(self):
        req_id = self.submit()
        job = self.hub.claim_review_job(wait=0)
        self.hub.submit_review_result(job["id"], {"lease": job["lease"], "failed": True, "error": "x"})
        self.assertEqual(self.hub.get_request(req_id)["status"], "pending")

    def test_the_reviewer_gets_the_directory_after_cd(self):
        script = "python3 -c 'a = 1\nb = 2\nc = 3\nprint(a)'"
        for command, cwd in ((script, "/root"), (f"cd /home/u && {script}", "/home/u"), (f"cd /home/u; {script}", "")):
            with self.subTest(command=command):
                record = self.request(command)
                self.assertEqual(self.hub.claim_review_job(wait=0)["cwd"], cwd)
                self.hub.decide_request(record["id"], "denied")

    def test_an_appeal_goes_straight_to_the_operator(self):
        self.review_denies(self.submit())
        status = self.hub.submit_script(CODE, "/root", "/tmp/x.py")
        rid = status["id"]
        self.assertEqual(status, {"id": rid, "status": "rejected", "reason": self.REASON, "can_appeal": True})
        for args in ((rid, ""), (rid, " "), (rid, None), (rid, "a" * 1001), (rid, "\0"), (ID, "x"), (None, "x")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.hub.appeal_script(*args)

        for _ in range(2):  # repeating the call keeps waiting
            self.assertEqual(self.hub.appeal_script(rid, "It is only\na test."), {"id": rid, "status": "pending"})
        record, = self.hub.ui_state()["pending"]
        self.assertEqual((record["python_script"], record["review"]), (CODE, None))
        self.assertEqual(record["appeal"], {"justification": "It is only\na test.", "reason": self.REASON})
        self.assertIsNone(self.hub.claim_review_job(wait=0))
        self.hub.review_request(record["id"])  # asked for by hand, it still decides nothing
        self.assertEqual(self.review(record["id"], "accept", confidence="high")["status"], "pending")

        self.hub.decide_request(record["id"], "denied", "No.")
        self.assertEqual(self.hub.appeal_script(rid, "Please."),
                         {"id": rid, "status": "rejected", "reason": "No.", "can_appeal": False})
        self.assertEqual(self.hub.ui_state()["pending"], [])

    def test_inline_python_denied_by_the_review_can_be_appealed(self):
        code = "a = 1\nb = 2\nc = 3\nprint(a)"
        script = f"python3 -c '{code}'"
        for command, sub_index in ((script, None), (f"cd /root && {script}", 1)):
            with self.subTest(command=command):
                reason = self.review_denies(self.request(command)["id"])["decision"]["reason"]
                rid = next(reversed(self.hub._reviews))
                self.assertEqual(reason, f"{self.REASON} {APPEAL_HINT.format(review_id=rid)}")
                self.assertEqual(self.hub.appeal_script(rid, "Needed.")["status"], "pending")
                self.hub.decide_request(self.hub._pending_script(rid)["id"], "approved")
                script_id = self.hub.appeal_script(rid, "Needed.")["script_id"]
                self.assertEqual(self.request(f"python3 -I <(yscript get {script_id})")["status"], "approved")
                self.assertEqual(self.hub.fetch_script(script_id), code)
                self.assertTrue(self.hub.revoke_script(script_id))
                decided = self.hub.decide_request(
                    self.request(command)["id"], "denied", "No.", sub_index=sub_index)
                self.assertEqual(decided["decision"]["reason"], "No.")

    def test_rules_never_decide_a_submitted_script(self):
        self.rules.add_rule(Rule(id="all", kind="tool", tool="*"))
        req_id = self.submit()
        record = self.hub.create_request({"tool": "Other", "arguments": {}}, "other")[0]
        self.hub.decide_request(record["id"], "approved", allow_always="tool")
        self.assertEqual(self.hub.get_request(req_id)["status"], "pending")

    def test_submission_limits(self):
        for code, cwd in (("", "/root"), (None, "/root"), ("a" * 100_001, "/root"), ("\0", "/root"), ("a", "work")):
            with self.subTest(cwd=cwd), self.assertRaises(ValueError):
                self.hub.submit_script(code, cwd, "/tmp/x.py")
        for n in range(SCRIPT_MAX_PENDING):
            self.hub.submit_script(f"print({n})", "/root", "/tmp/x.py")
        with self.assertRaises(ValueError):
            self.hub.submit_script("print('more')", "/root", "/tmp/x.py")

    def test_temporary_scripts_are_pointed_to_yscript(self):
        self.rules.add_rule(Rule(id="all", kind="tool", tool="*"))
        for command in ("python3 /tmp/x.py", "python3 -u -W ignore /tmp/x.py a", "python3 /root/../tmp/x.py",
                        "timeout 5 python3 /var/tmp/x.py", "FOO=1 python3 /dev/shm/x.py", "/tmp/x.py",
                        "cd /tmp && python3 x.py", "bash -c 'python3 /tmp/x.py'", "ls && python3 -- /tmp/x.py"):
            self.assertDenied(command, TEMP_PYTHON_REASON)
        self.assertDenied("python3 x.py", TEMP_PYTHON_REASON, cwd="/tmp/job")
        for command in ("bash /tmp/x.sh", "sh -e /tmp/x", "source /tmp/x.sh", ". /tmp/x.sh", "/tmp/x.sh"):
            self.assertDenied(command, TEMP_SHELL_REASON)
        for command in ("cat /tmp/x | bash", "cat x | python3", "cat x | timeout 5 python3 -", "cat x | bash -s"):
            self.assertDenied(command, PIPED_CODE_REASON)
        for command in ("python3 x.py /tmp/data", "python3 -m pytest /tmp/x.py", "cat /tmp/x.py", "bash run.sh /tmp/x",
                        "cat x | python3 -c 'print(1)'", "cat x | python3 -m json.tool", "python3 --version"):
            self.assertEqual(self.request(command)["status"], "approved", command)


class WorkingDirectoryTests(HubCase):
    def test_commands_need_a_directory_that_may_be_read(self):
        self.rules.add_rule(Rule(id="ro", kind="path_prefix", tool="*", prefix="/srv/ok/*", mode="ro"))
        for command, cwd, allowed in (
            ("ls", "/home/u", True), ("ls", "/root", True), ("ls", "/home/u/.ssh", False), ("ls", "/home", False),
            ("ls", "/srv/ok/a", True), ("ls", "/srv/ok/../x", False), ("ls", "/etc", False), ("ls", None, True),
            ("cd /home/u", "/etc", True), ("cd /home/u && ls", "/etc", True), ("cd /etc && ls", "/home/u", False),
            ("cd /srv/ok; ls", "/home/u", True), ("cd /etc; ls", "/home/u", False), ("cd /srv/ok; ls", "/etc", False),
            ("cd - && ls", "/home/u", False), ("ls | wc", "/etc", False),
        ):
            with self.subTest(command=command, cwd=cwd):
                record = self.request(command, cwd=cwd)
                self.assertEqual(record["status"], "approved" if allowed else "pending")
                if not allowed:
                    target = next((s for s in record["subcommands"] if s["status"] == "pending"), record)
                    self.assertEqual(target["ask_rule_id"], DIRECTORY_RULE_ID)
                    self.assertIn(DIRECTORY_HINT, target["ask_reason"])

    def test_denial_gives_the_directory_and_exact_accept_is_remembered(self):
        record = self.request("ls", cwd="/etc")
        decided = self.hub.decide_request(record["id"], "denied", lazy=True)
        self.assertEqual(decided["decision"]["reason"], f"Commands may not run in /etc. {DIRECTORY_HINT}")
        self.hub.decide_request(self.request("ls", cwd="/etc")["id"], "approved", allow_always="exact")
        self.assertEqual(self.request("ls", cwd="/etc")["status"], "approved")
        self.assertEqual(self.request("ls -l", cwd="/etc")["status"], "pending")

    def test_deny_and_ask_rules_come_first(self):
        self.assertEqual(self.request("git status", cwd="/etc")["status"], "denied")
        self.assertEqual(self.request("find . -delete", cwd="/etc")["ask_rule_id"], "bundled-find-delete")
        self.assertEqual(self.request("git clone x", cwd="/etc")["ask_rule_id"], DIRECTORY_RULE_ID)

    def test_new_rule_does_not_accept_other_calls_held_for_their_directory(self):
        first, second = self.request("zed 1", cwd="/etc"), self.request("zed 2", cwd="/etc")
        self.hub.decide_request(first["id"], "approved", allow_always="prefix", prefix="zed *")
        self.assertEqual([self.hub.get_request(r["id"])["status"] for r in (first, second)], ["approved", "pending"])


class AskRuleReasonTests(HubCase):
    def test_denial_uses_the_ask_rule_reason_unless_another_is_given(self):
        for command, sub_index in (("find . -delete", None), ("cd x && find . -delete", 1)):
            for typed, lazy in (("", False), ("", True), ("Not now.", False)):
                with self.subTest(command=command, typed=typed, lazy=lazy):
                    record = self.request(command)
                    decided = self.hub.decide_request(record["id"], "denied", typed, sub_index=sub_index, lazy=lazy)
                    expected = typed or self.rules.reason_of("bundled-find-delete")
                    self.assertEqual(decided["decision"]["reason"], expected)

    def test_bundled_ask_rules_have_reasons(self):
        rules = [r for r in self.rules.list_rules() if r["action"] in {"ask-deny", "ask-allow"}]
        self.assertTrue(rules)
        self.assertEqual([r["id"] for r in rules if not r["reason"]], [])


class EndToEndTests(HubCase):
    """yscript -> agent socket -> server, and the accepted script run by bash."""

    def setUp(self):
        super().setUp()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub))
        self.serve(server)
        self.socket = self.tmp / "yscript.sock"
        self.serve(yolodesk_agent.yscript_server(f"http://127.0.0.1:{server.server_address[1]}", {}, self.socket))
        socket_path = patch.object(yscript, "socket_path", return_value=self.socket)
        socket_path.start()
        self.addCleanup(socket_path.stop)
        self.script = self.tmp / "x.py"
        self.script.write_text(CODE, encoding="utf-8")

    def serve(self, server):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def yscript(self, *args):
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            status = yscript.main(list(args))
        out.flush()
        return status, out.buffer.getvalue().decode()

    def test_review_reports_the_decision(self):
        self.assertEqual(oct(self.socket.stat().st_mode & 0o777), "0o600")
        for decision, expected in (("denied", (1, "REJECTED: Too broad.\n")), ("approved", (0, "ACCEPTED."))):
            def decide():
                while not (pending := [r for r in list(self.hub._requests.values()) if r["status"] == "pending"]):
                    time.sleep(0.01)
                record, = pending
                self.hub.decide_request(record["id"], decision, "Too broad." if decision == "denied" else "")
            self.script.write_text(CODE + f"# {decision}\n", encoding="utf-8")
            thread = threading.Thread(target=decide)
            thread.start()
            status, output = self.yscript("review", str(self.script))
            thread.join()
            self.assertEqual(status, expected[0])
            self.assertTrue(output.startswith(expected[1]), output)
        self.assertIn(f"python3 -I <(yscript get {self.script_id()})", output)
        with patch.object(yscript, "WAIT_SECONDS", 0):
            self.script.write_text("print(3)", encoding="utf-8")
            self.assertTrue(self.yscript("review", str(self.script))[1].startswith("PENDING."))

    def test_a_second_agent_does_not_take_the_socket(self):
        with self.assertRaisesRegex(OSError, "already listening"):
            yolodesk_agent.yscript_server("http://127.0.0.1:1", {}, self.socket)
        with patch.object(yscript, "WAIT_SECONDS", 0):
            self.assertTrue(self.yscript("review", str(self.script))[1].startswith("PENDING."))

    def test_a_socket_left_behind_is_replaced(self):
        path = self.tmp / "old.sock"
        yolodesk_agent.yscript_server("http://127.0.0.1:1", {}, path).server_close()
        self.assertTrue(path.exists())
        self.serve(yolodesk_agent.yscript_server("http://127.0.0.1:1", {}, path))
        with patch.object(yscript, "socket_path", return_value=path):
            with self.assertRaisesRegex(yscript.YscriptError, "Yolodesk is unreachable"):
                yscript.ask_agent({"op": "get", "id": ID})

    def test_appeal_through_the_agent(self):
        req_id = self.submit()
        self.hub._requests[req_id]["review"] = {"status": "done", "decision": "denied", "deny_reason": "Too broad."}
        self.hub.decide_request(req_id, "denied", "Too broad.", auto=True)
        status, output = self.yscript("review", str(self.script))
        rid, = self.hub._reviews
        self.assertEqual((status, output), (1, f"REJECTED: Too broad.\n{APPEAL_HINT.format(review_id=rid)}\n"))
        self.assertEqual(self.request(f"yscript appeal {rid} 'It is needed.'")["status"], "approved")
        status, output = self.yscript("get", rid)
        self.assertEqual(status, 1)
        self.assertIn("invalid ID", output)
        with patch.object(yscript, "WAIT_SECONDS", 0):
            self.assertTrue(self.yscript("appeal", rid, "Needed.")[1].startswith("PENDING."))
        self.hub.decide_request(self.hub._pending_script(rid)["id"], "approved")
        self.assertIn(f"python3 -I <(yscript get {ID})", self.yscript("appeal", rid, "Needed.")[1])
        for args in ((), ("appeal", rid), ("appeal",), ("get", rid, "x"), ("other", "x")):
            with self.subTest(args=args):
                self.assertEqual(self.yscript(*args), (2, ""))

    def script_id(self):
        return self.hub._script_ids.get(sha256(self.script.read_bytes()).digest(), "")

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_bash_runs_the_accepted_code(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        command = bin_dir / "yscript"
        command.write_text(
            f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(AGENT_DIR)!r})\nimport yscript\n"
            f"yscript.socket_path = lambda: {str(self.socket)!r}\nsys.exit(yscript.main(sys.argv[1:]))\n",
            encoding="utf-8")
        command.chmod(0o755)

        def run(text):
            return subprocess.run(["bash", "-c", text], capture_output=True, text=True, timeout=30, input="",
                                  env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"})

        refused = run(RUN)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("not accepted", refused.stderr)
        self.accept()
        self.script.write_text("print('changed')", encoding="utf-8")
        done = run(RUN + " --flag 'a b'")
        self.assertEqual((done.returncode, done.stdout), (0, "hello ['--flag', 'a b']\n"), done.stderr)

    def test_review_accepts_only_temporary_python_files(self):
        link = self.tmp / "link.py"
        link.symlink_to("/etc/hostname")
        other = self.tmp / "x.sh"
        other.write_text("ls", encoding="utf-8")
        for path in (link, other, AGENT_DIR / "yscript.py", self.tmp / "missing.py"):
            with self.subTest(path=path):
                self.assertEqual(self.yscript("review", str(path)), (1, ""))
        self.assertEqual(self.hub._requests, {})


if __name__ == "__main__":
    unittest.main()
