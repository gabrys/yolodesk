"""Contract for command-local environment assignments in approval parsing."""

from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

import yolodesk


class CommandEnvironmentTests(unittest.TestCase):
    def test_assignments_are_split_from_the_command(self):
        cases = [
            ("FOO=bar cmd --flag", ["FOO=bar", "cmd --flag"]),
            ("FOO=bar CI=1 cmd --flag", ["FOO=bar", "CI=1", "cmd --flag"]),
            ("FOO= cmd", ["FOO=", "cmd"]),
            ("_NAME2=value cmd", ["_NAME2=value", "cmd"]),
            ("FOO='two words' cmd", ["FOO='two words'", "cmd"]),
            ('FOO="a && b; c | d" cmd', ['FOO="a && b; c | d"', "cmd"]),
            ("FOO='first\nsecond' cmd", ["FOO='first\nsecond'", "cmd"]),
            (r"FOO=two\ words cmd", [r"FOO=two\ words", "cmd"]),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(yolodesk.split_compound_command(command), expected)

    def test_assignments_are_split_in_each_chain_or_pipeline_part(self):
        for separator in (" && ", " || ", "; ", "\n", " | "):
            with self.subTest(separator=separator):
                self.assertEqual(
                    yolodesk.split_compound_command(
                        "FOO='a | b' cmd --flag" + separator + "OTHER=two next"
                    ),
                    ["FOO='a | b'", "cmd --flag", "OTHER=two", "next"],
                )

    def test_redirections_remain_with_the_command(self):
        self.assertEqual(
            yolodesk.split_compound_command(
                "CI=1 pytest -q 2>&1 | LABEL=tests tail -1"
            ),
            ["CI=1", "pytest -q 2>&1", "LABEL=tests", "tail -1"],
        )

    def test_bare_command_rule_does_not_allow_environment_changes(self):
        for command in (
            "CI=1 git status",
            "PATH=/tmp/bin git status",
            "LD_PRELOAD=/tmp/custom.so git status",
        ):
            with self.subTest(command=command):
                self.assertFalse(
                    yolodesk._command_matches_prefix(command, "git status *")
                )

    def test_assignment_rule_covers_one_value_or_all_values_of_one_variable(self):
        for command, prefix, expected in (
            ("FOO=bar", "FOO=bar", True),
            ("FOO=other", "FOO=bar", False),
            ("FOO=barbar", "FOO=bar", False),
            ("FOO=bar", "FOO=*", True),
            ("FOO=", "FOO=*", True),
            ("FOO=", "FOO=", True),
            ("FOO=bar", "FOO=", False),
            ("FOOD=bar", "FOO=*", False),
            ("LD_PRELOAD=/tmp/custom.so", "FOO=*", False),
            ("cmd", "FOO=*", False),
            # Several parts: each needs a rule of its own.
            ("FOO=bar cmd", "FOO=*", False),
            ("FOO=bar CI=1 cmd", "FOO=bar CI=1 cmd *", False),
        ):
            with self.subTest(command=command, prefix=prefix):
                self.assertEqual(yolodesk._command_matches_prefix(command, prefix), expected)

    def test_quoted_assignment_values_match_without_losing_word_boundaries(self):
        self.assertTrue(
            yolodesk._command_matches_prefix('FOO="two words"', "FOO='two words'")
        )
        self.assertFalse(
            yolodesk._command_matches_prefix("FOO=two words", "FOO='two words'")
        )

    def test_generated_prefixes_cover_a_single_part(self):
        self.assertEqual(
            yolodesk.command_tokens_and_prefixes("FOO='two words'"),
            (["FOO=", "two words"], ["FOO=*", "'FOO=two words'"]),
        )
        self.assertEqual(yolodesk.command_tokens_and_prefixes("FOO="), (["FOO="], ["FOO="]))
        self.assertEqual(yolodesk.suggest_command_prefixes("FOO='two words'"), ["'FOO=two words'"])
        for command in ("FOO='two words'", "FOO=bar", "FOO="):
            for prefix in yolodesk.command_tokens_and_prefixes(command)[1]:
                with self.subTest(command=command, prefix=prefix):
                    self.assertTrue(yolodesk._command_matches_prefix(command, prefix))
        # Prefixes are generated for one part, never for a command with its assignments.
        self.assertEqual(yolodesk.command_tokens_and_prefixes("CI=1 cmd --flag"), ([], []))
        self.assertEqual(yolodesk.suggest_command_prefixes("CI=1 cmd --flag"), [])

    def test_reviewed_python_with_environment_assignments_or_arguments_is_rejected(self):
        # Review and the Python card see only the script, so nothing else may steer it.
        script = shlex.quote('import os\n# 2\n# 3\nprint(os.environ["FOO"])')
        for command in (
            f"FOO=bar python3 -c {script}",
            f"FOO='two words' CI=1 python3 -I -c {script}",
            f"FOO= python3 -Ic {script}",
            f"python3 -c {script} /etc/passwd",
            f"python3 -Ic {script} --",
            f"FOO=1 timeout 5 python3 -c {script}",
            f"FOO=1 timeout 5 -- python3 -c {script}",
            f"timeout 5 python3 -c {script} arg",
            f"env FOO=1 python3 -c {script}",
            f"FOO=1 env python3 -c {script}",
            f"env -i python3 -c {script}",
            f"env -u FOO python3 -c {script}",
            f"env -C /tmp python3 -c {script}",
            f"env - python3 -c {script}",
            f"env python3 -c {script} arg",
            f"timeout 5 env FOO=1 python3 -c {script}",
            f"env FOO=1 timeout 5 python3 -c {script}",
            f"/usr/bin/env FOO=1 python3 -c {script}",
            f"ls && LD_PRELOAD=/tmp/x.so python3 -c {script}",
        ):
            with self.subTest(command=command):
                with self.assertRaises(yolodesk.UnsupportedShell) as ctx:
                    yolodesk.parse_shell_command(command)
                self.assertEqual(str(ctx.exception), yolodesk.PYTHON_C_EXTRAS_REASON)
                self.assertIsNone(yolodesk.extract_python_c_script(command))
        short = shlex.quote('import os; print(os.environ["FOO"])')
        for command in (f"python3 -c {script}", f"timeout 5 python3 -I -c {script}",
                        f"env python3 -c {script}", f"env -- python3 -I -c {script}",
                        f"timeout 5 env python3 -I -c {script}",
                        "FOO=bar python3 script.py arg", "python3 -m pytest -q",
                        # Short scripts are ordinary commands, shown and matched in full.
                        f"FOO=bar python3 -c {short}", f"python3 -Ic {short} arg",
                        f"env FOO=bar python3 -c {short}"):
            with self.subTest(command=command):
                yolodesk.parse_shell_command(command)
        # The script is taken from its own part, not from the command with its assignment.
        assigned = f"FOO=bar python3 -c {short}"
        self.assertIsNone(yolodesk.extract_python_c_script(assigned))
        self.assertEqual(yolodesk.extract_python_c_script(yolodesk.split_compound_command(assigned)[1]),
                         'import os; print(os.environ["FOO"])')

    def test_assignment_arguments_are_not_treated_as_environment_prefixes(self):
        self.assertIsNone(
            yolodesk.extract_python_c_script("echo FOO=bar python3 -c 'print(1)'")
        )
        self.assertIsNone(
            yolodesk.extract_python_c_script("FOO=bar echo python3 -c 'print(1)'")
        )

    def test_timeout_is_split_from_leading_assignments(self):
        command = "FITPANDA_TEST_URL=http://localhost:18123 timeout 300 python abc"
        parts = yolodesk.parse_shell_command(command)
        self.assertEqual(
            [(p.text, p.words, p.assignments, p.operator_after) for p in parts],
            [
                ("FITPANDA_TEST_URL=http://localhost:18123", ["FITPANDA_TEST_URL=http://localhost:18123"], 1, ""),
                ("timeout 300", ["timeout", "300"], 0, ""),
                ("python abc", ["python", "abc"], 0, ""),
            ],
        )
        # Rules for the commands do not cover the assignment.
        for prefix in ("timeout *", "python *"):
            self.assertFalse(yolodesk._command_matches_prefix(parts[0].text, prefix))
        self.assertTrue(yolodesk._command_matches_prefix(parts[0].text, "FITPANDA_TEST_URL=*"))
        self.assertTrue(yolodesk._command_matches_prefix(parts[1].text, "timeout *"))
        self.assertTrue(yolodesk._command_matches_prefix(parts[2].text, "python *"))

        multi = yolodesk.parse_shell_command("FOO='two words' CI=1 timeout 30 python abc && echo done")
        self.assertEqual(
            [(p.text, p.assignments, p.operator_after) for p in multi],
            [("FOO='two words'", 1, ""), ("CI=1", 1, ""), ("timeout 30", 0, ""),
             ("python abc", 0, "&&"), ("echo done", 0, "")],
        )

    def test_env_is_split_from_its_assignments_and_command(self):
        command = "env FITPANDA_TEST_URL=http://localhost:18123 python abc"
        parts = yolodesk.parse_shell_command(command)
        self.assertEqual(
            [(p.text, p.words, p.assignments, p.operator_after) for p in parts],
            [
                ("env", ["env"], 0, ""),
                ("FITPANDA_TEST_URL=http://localhost:18123", ["FITPANDA_TEST_URL=http://localhost:18123"], 1, ""),
                ("python abc", ["python", "abc"], 0, ""),
            ],
        )
        # Rules for `env` and the command do not cover the assignment.
        self.assertTrue(yolodesk._command_matches_prefix(parts[0].text, "env *"))
        for prefix in ("env *", "python *"):
            self.assertFalse(yolodesk._command_matches_prefix(parts[1].text, prefix))

        # Leading shell assignments come before `env`, its own after it.
        multi = yolodesk.parse_shell_command("A=1 env FOO='two words' CI=1 python abc && echo done")
        self.assertEqual(
            [(p.text, p.assignments, p.operator_after) for p in multi],
            [("A=1", 1, ""), ("env", 0, ""), ("FOO='two words'", 1, ""), ("CI=1", 1, ""),
             ("python abc", 0, "&&"), ("echo done", 0, "")],
        )

        # Fully quoted assignment arguments are normalized so re-parsing still recognizes them.
        quoted = yolodesk.parse_shell_command("env 'FOO=two words' cmd --flag")
        self.assertEqual(
            [(p.text, p.words, p.assignments) for p in quoted],
            [
                ("env", ["env"], 0),
                ("FOO='two words'", ["FOO=two words"], 1),
                ("cmd --flag", ["cmd", "--flag"], 0),
            ],
        )
        reparsed, = yolodesk.parse_shell_command(quoted[1].text, allow_assignment=True)
        self.assertEqual((reparsed.words, reparsed.assignments), (["FOO=two words"], 1))

        # Absolute env path and redirections.
        self.assertEqual(
            yolodesk.split_compound_command("/usr/bin/env FOO=1 /usr/bin/ls -la 2>&1 | tail -1"),
            ["/usr/bin/env", "FOO=1", "/usr/bin/ls -la 2>&1", "tail -1"],
        )

    def test_env_options_and_bare_invocations(self):
        cases = [
            ("env python abc", [("env", 0), ("python abc", 0)]),
            ("env -u FOO BAR=2 python abc", [("env -u FOO", 0), ("BAR=2", 1), ("python abc", 0)]),
            ("env -uFOO BAR=2 python abc", [("env -uFOO", 0), ("BAR=2", 1), ("python abc", 0)]),
            (
                "env -iu FOO --unset=BAR --chdir=/tmp BAZ=1 /usr/bin/ls -la",
                [("env -iu FOO --unset=BAR --chdir=/tmp", 0), ("BAZ=1", 1), ("/usr/bin/ls -la", 0)],
            ),
            ("env -i PATH=/usr/bin git status", [("env -i", 0), ("PATH=/usr/bin", 1), ("git status", 0)]),
            ("env - FOO=1 cmd arg", [("env -", 0), ("FOO=1", 1), ("cmd arg", 0)]),
            ("env -- FOO=1 /usr/bin/ls -la", [("env --", 0), ("FOO=1", 1), ("/usr/bin/ls -la", 0)]),
            ("env -- /usr/bin/ls -la", [("env --", 0), ("/usr/bin/ls -la", 0)]),
            ("env -C /tmp cmd", [("env -C /tmp", 0), ("cmd", 0)]),
            ("env --chdir /tmp cmd", [("env --chdir /tmp", 0), ("cmd", 0)]),
            ("env -a fake cmd", [("env -a fake", 0), ("cmd", 0)]),
            ("env --argv0=fake cmd", [("env --argv0=fake", 0), ("cmd", 0)]),
            ("env --block-signal=PIPE cmd", [("env --block-signal=PIPE", 0), ("cmd", 0)]),
            ("env --block-signal cmd", [("env --block-signal", 0), ("cmd", 0)]),
            ("env FOO=1 pytest --junitxml=out.xml",
             [("env", 0), ("FOO=1", 1), ("pytest --junitxml=out.xml", 0)]),
            # Bare env invocations (no wrapped command) remain unsplit.
            ("env", [("env", 0)]),
            ("env -0", [("env -0", 0)]),
            ("env FOO=1", [("env FOO=1", 0)]),
            ("FOO=1 env", [("FOO=1", 1), ("env", 0)]),
            ("env -u FOO", [("env -u FOO", 0)]),
            ("env -i FOO=1", [("env -i FOO=1", 0)]),
            ("env --", [("env --", 0)]),
            ("env -u", [("env -u", 0)]),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                parts = yolodesk.parse_shell_command(command)
                self.assertEqual([(p.text, p.assignments) for p in parts], expected)
                # Every emitted part must re-parse cleanly as a single atomic part.
                for part in parts:
                    reparsed = yolodesk.parse_shell_command(part.text, allow_assignment=True)
                    self.assertEqual(len(reparsed), 1)
                    self.assertEqual(reparsed[0].words, part.words)
                    self.assertEqual(reparsed[0].assignments, part.assignments)

    def test_env_rejects_split_string_unknown_options_and_non_identifier_assignments(self):
        for command in (
            'env -S "FOO=1 ls"',
            'env -iS "FOO=1 ls"',
            'env --split-string="FOO=1 ls"',
            'env --split-string "FOO=1 ls"',
            'env --split="FOO=1 ls"',
            '/usr/bin/env -S "ls"',
            "env -x ls",
            "env --unknown ls",
            "env --ignore-environment=1 ls",
            "env A.B=1 ls",
            "env '=1' ls",
            "env 123=456 ls",
        ):
            with self.subTest(command=command):
                with self.assertRaises(yolodesk.UnsupportedShell) as ctx:
                    yolodesk.parse_shell_command(command)
                self.assertEqual(str(ctx.exception), yolodesk.UNSUPPORTED_SHELL_REASON)

    def test_env_and_timeout_nested_wrappers(self):
        cases = [
            (
                "timeout 30 env FOO=1 python abc",
                [("timeout 30", 0, ""), ("env", 0, ""), ("FOO=1", 1, ""), ("python abc", 0, "")],
            ),
            (
                "env FOO=1 timeout 30 python abc",
                [("env", 0, ""), ("FOO=1", 1, ""), ("timeout 30", 0, ""), ("python abc", 0, "")],
            ),
            (
                "A=1 timeout 30 env -u X B=2 python abc && echo done",
                [
                    ("A=1", 1, ""),
                    ("timeout 30", 0, ""),
                    ("env -u X", 0, ""),
                    ("B=2", 1, ""),
                    ("python abc", 0, "&&"),
                    ("echo done", 0, ""),
                ],
            ),
            (
                "A=1 env B=2 timeout 30 python abc",
                [("A=1", 1, ""), ("env", 0, ""), ("B=2", 1, ""), ("timeout 30", 0, ""), ("python abc", 0, "")],
            ),
            (
                "timeout 30 env FOO=1",
                [("timeout 30", 0, ""), ("env FOO=1", 0, "")],
            ),
            (
                "env FOO=1 timeout 30",
                [("env", 0, ""), ("FOO=1", 1, ""), ("timeout 30", 0, "")],
            ),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                parts = yolodesk.parse_shell_command(command)
                self.assertEqual(
                    [(p.text, p.assignments, p.operator_after) for p in parts],
                    expected,
                )
                for part in parts:
                    reparsed = yolodesk.parse_shell_command(part.text, allow_assignment=True)
                    self.assertEqual(len(reparsed), 1)

    def test_env_rule_does_not_bypass_command_environment_rules(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reviewer = patch("yolodesk.run_python_review", return_value={
            "decision": "approved", "explanation": "ok", "deny_reason": "",
        })
        reviewer.start()
        self.addCleanup(reviewer.stop)
        hub = yolodesk.ApprovalHub(yolodesk.RuleStore(Path(tmp.name) / "rules.json"))
        hub.rules.add_rule(yolodesk.Rule(
            id="allow-env", kind="command_prefix", tool="Bash", action="allow", prefix="env *"
        ))
        hub.rules.add_rule(yolodesk.Rule(
            id="allow-git", kind="command_prefix", tool="Bash", action="allow", prefix="git status *"
        ))

        ok, _ = hub.create_request({"tool": "Bash", "arguments": {"command": "env git status"}}, "env-1")
        self.assertEqual(ok["status"], "approved")

        # Allowing `env *` and `git status *` must NOT auto-approve modified env vars.
        modified, _ = hub.create_request(
            {"tool": "Bash", "arguments": {"command": "env PATH=/tmp/evil git status"}}, "env-2"
        )
        self.assertEqual(modified["status"], "pending")
        self.assertEqual([sc["status"] for sc in modified["subcommands"]], ["approved", "pending", "approved"])
        self.assertEqual(modified["subcommands"][1]["command"], "PATH=/tmp/evil")

        # `-S` must be denied even with `env *` allowed.
        split_str, _ = hub.create_request(
            {"tool": "Bash", "arguments": {"command": 'env -S "rm -rf /"'}}, "env-3"
        )
        self.assertEqual(split_str["status"], "denied")
        self.assertEqual(split_str["decision"]["reason"], yolodesk.UNSUPPORTED_SHELL_REASON)


if __name__ == "__main__":
    unittest.main()
