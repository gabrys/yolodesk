from pathlib import Path
import tempfile
import shlex
import unittest
import time
from unittest.mock import patch

from yolodesk_server.approvals import ApprovalHub
from yolodesk_server.rules import Rule, RuleStore
from yolodesk_server.shell import (
    FILE_REDIRECTION_REASON,
    PYTHON_C_EXTRAS_REASON,
    UNSUPPORTED_SHELL_REASON,
    UnsupportedShell,
    _command_matches_prefix,
    parse_shell_command,
)


class ShellPolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reviewer = patch("yolodesk_server.approvals.run_python_review", return_value={
            "decision": "approved", "explanation": "Prints a value.", "deny_reason": "",
        })
        reviewer.start()
        self.addCleanup(reviewer.stop)
        self.addCleanup(self.wait_for_reviews)
        self.hub = ApprovalHub(RuleStore(Path(tmp.name) / "rules.json"))

    def wait_for_reviews(self):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with self.hub._cond:
                targets = [
                    target
                    for record in self.hub._requests.values()
                    for target in [record, *(record.get("subcommands") or [])]
                ]
                if not any((target.get("review") or {}).get("status") == "running" for target in targets):
                    return
            time.sleep(0.01)
        self.fail("Background reviews did not finish")

    def request(self, command):
        record, _ = self.hub.create_request(
            {"tool": "Bash", "arguments": {"command": command}},
            str(len(self.hub._requests)),
        )
        return record

    def test_unsupported_syntax_is_denied_before_tool_rules(self):
        self.hub.rules.add_rule(Rule(
            id="allow-bash", kind="tool", tool="Bash", action="allow"
        ))
        commands = (
            "for x in 1 2; do echo x; done", "while true; do echo x; done",
            "if true; then echo yes; fi", "case x in x) echo yes;; esac",
            "f() { echo hi; }; f", "(echo hi)", "{ echo hi; }",
            "echo $(whoami)", 'echo "$(whoami)"', "echo `whoami`",
            "cat <(echo hi)", "echo hi >(cat)",
            "cat <<EOF\nhello\nEOF", "cat <<END\nhello\nEND",
            "cat <<-EOF\n\thello\nEOF", "cat <<'EOF'\nhello\nEOF",
            'cat <<< "hello"', "echo hi &", "echo hi |& cat",
            "S=/tmp", "S=/tmp && echo hi", 'echo "$S"', "echo $HOME",
            "echo $((1+2))", "ls *.py", "echo file?.txt", "echo [ab]",
            "echo {a,b}", "ls ~/tmp", "echo hi # comment",
            "echo 'unterminated", "echo trailing\\", "echo hi &&",
            "echo hi |", "&& echo hi", "echo hi && || echo bye",
            "echo hi >", "echo hi; ; echo bye", "", "\n",
            "echo hi && >/dev/null\necho bye",
            "f\\\nor x in a; do echo hi; done",
            "coproc echo hi", "echo hi\vthere", "echo hi\rthere",
        )
        for command in commands:
            with self.subTest(command=command):
                record = self.request(command)
                self.assertEqual(record["status"], "denied")
                self.assertEqual(record["decision"]["reason"], UNSUPPORTED_SHELL_REASON)
                self.assertFalse(record["in_queue"])
                self.assertEqual(record["subcommands"], [])

    def test_quoted_metacharacters_are_literal(self):
        for command in (
            "echo '$HOME *.py {a,b} ~ $(whoami) `whoami`'",
            'echo "a && b | c; d <<EOF"', r"echo \$HOME \* \~ \(x\)",
            "FOO='two words' cmd --flag",
            "python3 -c 'print(\"<<EOF $HOME *.py\")'",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.request(command)["status"], "pending")

    def test_chain_operators_and_original_source_are_preserved(self):
        command = "FOO='a b' first && second || third; fourth | fifth\nsixth"
        record = self.request(command)
        self.assertEqual(record["arguments"]["command"], command)
        self.assertEqual(
            [(sc["command"], sc["operator_after"]) for sc in record["subcommands"]],
            [("FOO='a b'", ""), ("first", "&&"), ("second", "||"), ("third", ";"), ("fourth", "|"),
             ("fifth", "\n"), ("sixth", "")],
        )

    def test_xargs_is_split_from_its_fixed_command(self):
        command = (
            'find . -type f \\( -name "*.py" -o -name "*.sh" -o -name "*.yml" '
            '-o -name "*.yaml" -o -name "*.md" -o -name "*.txt" \\) | '
            'xargs grep -l -i "qemu\\|onboarding" 2>/dev/null'
        )
        parts = parse_shell_command(command)
        self.assertEqual(
            [(part.text, part.operator_after) for part in parts],
            [
                (command.split(" | ")[0], "|"),
                ("xargs", ""),
                ('grep -l -i "qemu\\|onboarding" 2>/dev/null', ""),
            ],
        )

        options = parse_shell_command("xargs -0 -n 1 grep -l qemu")
        self.assertEqual([part.text for part in options], [
            "xargs -0 -n 1", "grep -l qemu",
        ])
        replacement = parse_shell_command("xargs -I '{}' grep '{}'")
        self.assertEqual([part.text for part in replacement], [
            "xargs -I '{}'", "grep '{}'",
        ])
        self.assertEqual(
            [part.text for part in parse_shell_command("xargs -0")],
            ["xargs -0"],
        )
        self.assertEqual(
            [part.text for part in parse_shell_command("xargs --unknown grep")],
            ["xargs --unknown grep"],
        )

    def test_xargs_requires_approval_for_wrapper_and_invoked_command(self):
        record = self.request("find . -type f | xargs -0 grep -l qemu")
        self.assertEqual(
            [part["command"] for part in record["subcommands"]],
            ["find . -type f", "xargs -0", "grep -l qemu"],
        )
        for index in range(3):
            record = self.hub.decide_request(record["id"], "approved", sub_index=index)
            self.assertEqual(record["status"], "approved" if index == 2 else "pending")

    def test_xargs_does_not_unpack_dynamic_shell_or_python_code(self):
        for command in (
            "xargs sh -c 'echo hi'",
            "xargs bash",
            "xargs -I '{}' sh -c 'echo {}'",
            "xargs python3 -c 'print(1)'",
            "xargs timeout 5 grep qemu",
            "xargs xargs grep qemu",
        ):
            with self.subTest(command=command):
                with self.assertRaises(UnsupportedShell):
                    parse_shell_command(command)

    def test_bash_quoting_and_escaping_are_decoded_without_evaluation(self):
        part, = parse_shell_command(r'''echo "\$HOME" "a\qb" 'x"y' a\ b''')
        self.assertEqual(part.words, ["echo", "$HOME", r"a\qb", 'x"y', "a b"])
        self.assertFalse(_command_matches_prefix(
            "'FOO=bar' cmd", "FOO=bar cmd *"
        ))

    def test_pipeline_requires_both_approvals(self):
        record = self.request("first | second")
        record = self.hub.decide_request(record["id"], "approved", sub_index=0)
        self.assertEqual(record["status"], "pending")
        record = self.hub.decide_request(record["id"], "approved", sub_index=1)
        self.assertEqual(record["status"], "approved")
        record = self.request("first | other")
        record = self.hub.decide_request(record["id"], "denied", sub_index=1)
        self.assertEqual(record["status"], "denied")

    def test_python_requires_one_time_approval_even_with_existing_allow_rule(self):
        for kind, prefix in (("tool", ""), ("command_prefix", "python3 *")):
            self.hub.rules.add_rule(Rule(
                id=kind, kind=kind, tool="Bash", action="allow", prefix=prefix
            ))
        script = shlex.quote("print(1)\n# line 2\n# line 3\n# line 4")
        for command in ("python3 -c " + script, "python3 -I -c " + script, "python3 -Ic " + script):
            with self.subTest(command=command):
                record = self.request(command)
                self.assertEqual(record["status"], "pending")
                before = len(self.hub.rules.list_rules())
                decided = self.hub.decide_request(
                    record["id"], "approved", allow_always="prefix", prefix="python3 *"
                )
                self.assertEqual(decided["status"], "approved")
                self.assertEqual(len(self.hub.rules.list_rules()), before)
                self.assertEqual(self.request(command)["status"], "pending")
        # Env assignments or trailing arguments are denied outright, even under allow rules.
        for command in ("FOO=bar python3 -c " + script, "python3 -c " + script + " arg"):
            with self.subTest(command=command):
                record = self.request(command)
                self.assertEqual(record["status"], "denied")
                self.assertEqual(record["decision"]["reason"], PYTHON_C_EXTRAS_REASON)

    def test_nested_shell_script_is_parsed(self):
        def parts(command):
            return [(p.text, p.operator_after) for p in parse_shell_command(command)]

        for shell in ("bash -c", "bash -lc", "sh -c", "zsh -lc", "/bin/bash -c", "/usr/bin/zsh -c"):
            with self.subTest(shell=shell):
                self.assertEqual(
                    parts(f"{shell} 'ls -la | tail -1; git status' 2>&1 && echo done"),
                    [(shell, ""), ("ls -la", "|"), ("tail -1", ";"), ("git status", "&&"), ("echo done", "")],
                )
        for command, expected in (
            ("timeout 5 bash -c 'ls'", ["timeout 5", "bash -c", "ls"]),
            ("timeout 5 /bin/bash -c 'ls'", ["timeout 5", "/bin/bash -c", "ls"]),
            ("timeout 5 -- bash -c 'ls'", ["timeout 5", "bash -c", "ls"]),
            ("env A=1 bash -c 'B=2 ls; pwd'", ["env", "A=1", "bash -c", "B=2", "ls", "pwd"]),
            ("bash -c \"sh -c 'ls; pwd'\"", ["bash -c", "sh -c", "ls", "pwd"]),
            ("bash -c", ["bash -c"]),
            ("bash script.sh", ["bash script.sh"]),
            ("echo bash -c 'ls; pwd'", ["echo bash -c 'ls; pwd'"]),
        ):
            with self.subTest(command=command):
                result = parse_shell_command(command)
                self.assertEqual([p.text for p in result], expected)
                for part in result:
                    again, = parse_shell_command(part.text, allow_assignment=True)
                    self.assertEqual((again.words, again.assignments), (part.words, part.assignments))

    def test_nested_shell_rejects_unsupported_scripts(self):
        self.hub.rules.add_rule(Rule(
            id="allow-bash", kind="tool", tool="Bash", action="allow"
        ))
        long_python = shlex.quote("print(1)\n# 2\n# 3\n# 4")
        cases = [
            ("bash -c 'until grep -q X /tmp/f; do sleep 10; done'", UNSUPPORTED_SHELL_REASON),
            ("sh -c 'echo $(whoami)'", UNSUPPORTED_SHELL_REASON),
            (r'bash -c "echo \$HOME"', UNSUPPORTED_SHELL_REASON),
            ("timeout 5 /bin/bash -lc 'ls *.py'", UNSUPPORTED_SHELL_REASON),
            ("zsh -c ''", UNSUPPORTED_SHELL_REASON),
            ("bash -c ls arg", UNSUPPORTED_SHELL_REASON),
            ("bash -c 'echo hi > /tmp/f'", FILE_REDIRECTION_REASON),
            ("FOO=1 bash -c " + shlex.quote("python3 -c " + long_python), PYTHON_C_EXTRAS_REASON),
        ]
        for command, reason in cases:
            with self.subTest(command=command):
                record = self.request(command)
                self.assertEqual(record["status"], "denied")
                self.assertEqual(record["decision"]["reason"], reason)

    def test_nested_shell_commands_use_their_own_rules(self):
        for prefix in ("bash -c *", "git status *", "timeout *"):
            self.hub.rules.add_rule(Rule(
                id=prefix, kind="command_prefix", tool="Bash", action="allow", prefix=prefix
            ))
        self.assertEqual(self.request("bash -c 'git status'")["status"], "approved")
        for command in (
            "bash -c 'git status; rm -rf /tmp/x'",
            "PATH=/tmp/evil bash -c 'git status'",
            "timeout 5 /bin/rm -rf /tmp/x",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.request(command)["status"], "pending")

    def test_non_shell_tool_command_argument_is_not_parsed_as_shell(self):
        # Codex sends apply_patch with the patch text under `command`.
        patch_text = (
            "*** Begin Patch\n*** Update File: /tmp/x/Main.java\n@@\n"
            "-import android.view.Gravity;\n+    private WebView loadingView; // $HOME `x` (y) *z\n"
            "*** End Patch\n"
        )
        record, _ = self.hub.create_request(
            {"tool": "apply_patch", "arguments": {"command": patch_text}}, "patch-1",
        )
        self.assertEqual(record["status"], "pending")
        self.assertIsNone(record["decision"])
        self.assertEqual(record["subcommands"], [])
        self.assertEqual(record["suggested_prefixes"], [])
        self.assertIsNone(record["python_script"])

        self.hub.rules.add_rule(Rule(
            id="allow-patch", kind="tool", tool="apply_patch", action="allow"
        ))
        record, _ = self.hub.create_request(
            {"tool": "apply_patch", "arguments": {"command": patch_text}}, "patch-2",
        )
        self.assertEqual(record["status"], "approved")


if __name__ == "__main__":
    unittest.main()
