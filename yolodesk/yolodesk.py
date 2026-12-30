#!/usr/bin/env python3
"""Yolodesk: Lightweight AAP (Agent Approval Protocol) server and Web UI."""

from __future__ import annotations

import argparse
import base64
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import fcntl
from hashlib import sha1, sha256
import html
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import queue
import random
import re
import select
import shlex
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from typing import Any
import urllib.parse
import uuid

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_RULES_PATH = Path.home() / ".config" / "yolodesk" / "rules.json"
# Default rules shipped with Yolodesk; only an update changes this file.
BUNDLED_RULES_PATH = Path(__file__).resolve().parent / "bundled_rules.json"
APK_PATH = Path(__file__).resolve().parent / "downloads" / "yolodesk.apk"
DEFAULT_AGENT_HOSTNAME = "default"
HOSTNAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}"
SESSION_ID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# Agents identify panes as "<tmux server pid>:%<pane id>", which survives window renumbering.
# Older agents report "<window index>:<pane index>"; accept both while they are upgraded.
TMUX_PANE_PATTERN = r"[0-9]{1,10}:%?[0-9]{1,10}"
MODEL_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}"
# OpenRouter's own model ID, such as ~moonshotai/kimi-latest; in a session it follows "openrouter/".
OPENROUTER_MODEL_PATTERN = r"~?[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:-]*"
SESSION_MODEL_PATTERN = rf"{MODEL_PATTERN}|openrouter/{OPENROUTER_MODEL_PATTERN}"
TERMINAL_STATUSES = {"approved", "denied", "expired", "cancelled"}
# An approved decision must be consumed (the call started) within this window.
AAP_APPROVAL_VALIDITY_SECONDS = 600.0
# AAP ErrorResponse: HTTP status -> error type, and default messages per code.
AAP_ERROR_TYPES = {
    400: "invalid_request",
    401: "authentication",
    403: "authorization",
    404: "not_found",
    409: "conflict",
    422: "invalid_request",
    429: "rate_limit",
    500: "internal",
    503: "dependency",
}
AAP_ERROR_MESSAGES = {
    "request_not_found": "No approval request with this id.",
    "idempotency_conflict": "This Idempotency-Key was already used with a different request body.",
    "not_approved": "The request is pending, denied, expired or cancelled.",
    "approval_expired": "The request is approved, but decision.expires_at has passed.",
    "already_terminal": "The request already has a decision and cannot be cancelled.",
    "already_consumed": "Another execution attempt consumed this approval.",
    "not_consumed": "The approval must be consumed before an outcome is reported.",
    "outcome_conflict": "A different outcome was already reported for this request.",
    "unknown_field": "Only status and note are allowed.",
    "invalid_status": "status must be succeeded or failed.",
    "invalid_note": "note must be a string of 1 to 1000 characters.",
}
# A Python script under AI review stays out of the queue (web UI and mobile
# notifications) until the verdict is in, but at most this long.
REVIEW_HIDE_SECONDS = 45.0
REVIEW_JOB_TIMEOUT = 300.0
# Longer than REVIEW_TIMEOUT_SECONDS in yolodesk-agent/review_python.py, plus upload time.
REVIEW_LEASE_SECONDS = 140.0
REVIEW_POLL_SECONDS = 25.0
UNSUPPORTED_SHELL_REASON = (
    "This command contains unsupported shell constructs. Rewrite it as a single "
    "python3 -c '…' command, or run several commands separately if that makes "
    "sense for the task."
)
PYTHON_C_EXTRAS_REASON = (
    "Inline Python must run as python3 -c '…' (or python3 -I -c '…') with no "
    "environment variables before it and no arguments after the script; put "
    "those values inside the script."
)
# Scripts submitted with `ypaste put` (yolodesk-agent/ypaste.py). Their ID is the
# SHA-256 of the code, so what was accepted is exactly what runs.
YPASTE_TOOL = "ypaste"
YPASTE_TOKEN = "<ypaste>"  # stands for `<(ypaste get ID)` in command rules
SCRIPT_ID_PATTERN = r"[0-9a-f]{64}"
SCRIPT_MAX_BYTES = 100_000  # the reviewer gets its prompt as one argument (Linux: 128 KiB)
SCRIPT_TTL_SECONDS = 12 * 3600
SCRIPT_MAX_PENDING = 20
YPASTE_FORM_REASON = (
    "Run a submitted script as python3 -I <(ypaste get ID) [ARG]..., with no "
    "environment variables, xargs or other Python options before the script."
)
YPASTE_UNKNOWN_REASON = (
    "This script is not accepted, or its acceptance has expired. Submit it with "
    "ypaste put FILE.py and use the command it prints."
)
TEMP_PYTHON_REASON = (
    "Python scripts in temporary directories run only after a review of their "
    "code. Submit the script with ypaste put FILE.py (as a separate command) "
    "and use the command it prints."
)
TEMP_SHELL_REASON = (
    "Shell scripts in temporary directories cannot be reviewed. Rewrite the "
    "script in Python, submit it with ypaste put FILE.py and use the command it "
    "prints, or run its commands separately."
)
PIPED_CODE_REASON = (
    "Code piped into an interpreter cannot be reviewed. Write it to a .py file "
    "in /tmp, submit it with ypaste put FILE.py and use the command it prints."
)
TEMP_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")
_YPASTE_SUBSTITUTION = re.compile(rf"<\(ypaste get ({SCRIPT_ID_PATTERN})\)(?=[ \t\n;|&]|\Z)")
SUBAGENT_REASON = (
    "Built-in rule: agents may not start subagents. Do the work yourself in "
    "this session."
)
FILE_REDIRECTION_REASON = (
    "File redirections are not supported. Perform file operations separately "
    "using tools whose file access is checked against path-based rules."
)
_ASSIGNMENT = re.compile(r"^[a-zA-Z_][a-zA-Z_0-9]*=")
_RESERVED_WORDS = {
    "for", "while", "until", "if", "then", "else", "elif", "fi", "do", "done",
    "case", "esac", "in", "function", "select", "time", "coproc", "!", "[[", "]]",
}
_NESTED_SHELLS = {"bash", "sh", "zsh"}
_ENV_BINARIES = {"env", "/usr/bin/env", "/bin/env"}
_ENV_SHORT_FLAGS = {"i", "0", "v"}
_ENV_SHORT_ARG_OPTS = {"u", "C", "a"}
_ENV_LONG_FLAGS = {
    "--ignore-environment",
    "--null",
    "--debug",
    "--list-signal-handling",
    "--help",
    "--version",
}
_ENV_LONG_ARG_OPTS = {"--unset", "--chdir", "--argv0"}
_ENV_LONG_OPT_ARG_OPTS = {"--block-signal", "--default-signal", "--ignore-signal"}
_XARGS_FLAGS = {
    "0", "o", "p", "r", "t", "x",
}
_XARGS_ARG_OPTS = {
    "a", "d", "E", "I", "J", "L", "n", "P", "s",
}
_XARGS_LONG_FLAGS = {
    "--exit",
    "--help",
    "--interactive",
    "--no-run-if-empty",
    "--null",
    "--open-tty",
    "--show-limits",
    "--verbose",
    "--version",
}
_XARGS_LONG_ARG_OPTS = {
    "--arg-file",
    "--delimiter",
    "--eof",
    "--max-args",
    "--max-chars",
    "--max-lines",
    "--max-procs",
    "--process-slot-var",
    "--replace",
}


@dataclass
class ShellCommand:
    text: str
    words: list[str]
    assignments: int  # 1 for a `NAME=VALUE` part, 0 for a command
    operator_after: str = ""


class UnsupportedShell(ValueError):
    pass


class YpasteWord(str):
    """The word `<(ypaste get ID)`. A type of its own, so that a quoted argument
    with the same text never counts as one."""

    script_id: str

    def __new__(cls, script_id: str) -> "YpasteWord":
        word = super().__new__(cls, YPASTE_TOKEN)
        word.script_id = script_id
        return word


def _has_ypaste(words: list[str]) -> bool:
    return any(isinstance(word, YpasteWord) for word in words)


def _is_python(word: str) -> bool:
    return re.match(r"^python3?(?:\.\d+)*$", Path(word).name) is not None


def _check_ypaste_form(words: list[str]) -> None:
    """Reject commands that could steer an accepted script out of sight."""
    if not words or not _has_ypaste(words):
        return
    program = Path(words[0]).name
    if program in {"xargs", "env", "timeout"} or (_is_python(words[0]) and not (
        len(words) >= 3 and words[1] == "-I" and isinstance(words[2], YpasteWord)
        and not _has_ypaste(words[3:])
    )):
        raise UnsupportedShell(YPASTE_FORM_REASON)


def _parse_env_wrapper(words: list[str], start_idx: int) -> tuple[int, int]:
    """Parse `env [OPTION]... [-] [NAME=VALUE]... [COMMAND [ARG]...]`.

    Returns (opt_end, cmd_idx) where words[start_idx:opt_end] is `env` and its
    options, words[opt_end:cmd_idx] are `NAME=VALUE` assignments to attach to
    the wrapped command, and cmd_idx == len(words) if there is no command.
    """
    k = start_idx + 1
    while k < len(words):
        w = words[k]
        if w in {"--", "-"}:
            k += 1
            break
        if w.startswith("--"):
            opt, eq, _ = w.partition("=")
            if opt in _ENV_LONG_FLAGS:
                if eq:
                    raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
                k += 1
            elif opt in _ENV_LONG_OPT_ARG_OPTS:
                k += 1
            elif opt in _ENV_LONG_ARG_OPTS:
                k += 1 if eq else 2
            else:
                # Reject --split-string, abbreviated long options, and unknown options.
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            continue
        if w.startswith("-") and len(w) > 1:
            j = 1
            needs_arg = False
            while j < len(w):
                ch = w[j]
                if ch in _ENV_SHORT_FLAGS:
                    j += 1
                elif ch in _ENV_SHORT_ARG_OPTS:
                    if j + 1 == len(w):
                        needs_arg = True
                    break
                else:
                    # Reject -S and any unknown short option.
                    raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            k += 2 if needs_arg else 1
            continue
        break

    if k > len(words):
        return len(words), len(words)

    opt_end = k
    while k < len(words) and "=" in words[k]:
        if not _ASSIGNMENT.match(words[k]):
            raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
        k += 1
    return opt_end, k


def _parse_xargs_wrapper(words: list[str], start_idx: int) -> int | None:
    """Return the command index for a recognized xargs invocation."""
    k = start_idx + 1
    while k < len(words):
        word = words[k]
        if word == "--":
            k += 1
            break
        if word.startswith("--"):
            option, equals, value = word.partition("=")
            if option in _XARGS_LONG_FLAGS and not equals:
                k += 1
            elif option in _XARGS_LONG_ARG_OPTS:
                if equals:
                    if not value:
                        return None
                    k += 1
                elif k + 1 < len(words):
                    k += 2
                else:
                    return None
            else:
                return None
            continue
        if word.startswith("-") and len(word) > 1:
            option_index = 1
            needs_next_word = False
            while option_index < len(word):
                option = word[option_index]
                if option in _XARGS_FLAGS:
                    option_index += 1
                elif option in _XARGS_ARG_OPTS:
                    if option_index + 1 == len(word):
                        needs_next_word = True
                    break
                else:
                    return None
            k += 2 if needs_next_word else 1
            if k > len(words):
                return None
            continue
        break

    if k >= len(words):
        return None
    return k


def _python_c_parts(words: list[str]) -> tuple[str, list[str]] | None:
    """(script, arguments after it) when words are `python[3] [-I] -c SCRIPT ...`
    or `python[3] -Ic SCRIPT ...`; None for anything else."""
    if not words or not _is_python(words[0]):
        return None
    rest = words[1:]
    if rest[:1] == ["-I"]:
        rest = rest[1:]
    elif rest[:1] == ["-Ic"]:
        rest = ["-c", *rest[1:]]
    if len(rest) < 2 or rest[0] != "-c":
        return None
    return rest[1], rest[2:]


def _steered_python_c(words: list[str], env_modified: bool) -> bool:
    """Whether words are reviewable inline Python steered by the environment or
    arguments, which the review and the Python card do not show."""
    parts = _python_c_parts(words)
    return parts is not None and is_reviewable_python_script(parts[0]) and (env_modified or bool(parts[1]))


def _is_nested_shell(words: list[str]) -> bool:
    """Whether words are `bash|sh|zsh -c|-lc SCRIPT ...` (also by full path)."""
    return len(words) >= 3 and Path(words[0]).name in _NESTED_SHELLS and words[1] in {"-c", "-lc"}


def parse_shell_command(command: str, *, allow_assignment: bool = False) -> list[ShellCommand]:
    """Parse the supported shell subset without evaluation; retain source/operators.

    This deliberately rejects full Bash syntax. Normalized words omit only the
    supported descriptor duplications and output redirections to /dev/null.
    `bash -c SCRIPT` yields the `bash -c` wrapper, then the commands in SCRIPT.
    `<(ypaste get ID)` is the only process substitution; it yields a YpasteWord.
    `NAME=VALUE cmd` and `env NAME=VALUE cmd` yield each assignment as a part of
    its own. A lone assignment is rejected unless `allow_assignment` is set,
    which is for parsing such a part again.
    """
    tokens: list[tuple[str, str, int, int]] = []
    decoded_words: dict[int, str] = {}
    i = 0
    while i < len(command):
        ch = command[i]
        if ch in " \t":
            i += 1
            continue
        start = i
        script = _YPASTE_SUBSTITUTION.match(command, i)
        # Joined to the text before it, it would be only a piece of a word.
        if script is not None and (i == 0 or command[i - 1] in " \t\n;|&"):
            i = script.end()
            tokens.append(("word", script[0], start, i))
            decoded_words[start] = YpasteWord(script[1])
            continue
        if ch in ";\n|&<>":
            op = next((op for op in (
                ";;&", "<<<", "<<-", "&>>", "&&", "||", "|&", "<<", ">>",
                ">&", "<&", "&>", "<>", ">|", ";;", ";&",
            ) if command.startswith(op, i)), ch)
            i += len(op)
            if op not in {"&&", "||", "|", ";", "\n", ">", ">>", ">&", "<", "<&", "&>", "&>>", "<>", ">|"}:
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            kind = "separator" if op in {"&&", "||", "|", ";", "\n"} else "redirect"
            tokens.append((kind, op, start, i))
            continue
        quote = ""
        decoded: list[str] = []
        while i < len(command):
            ch = command[i]
            if not quote and (ch in " \t\n" or ch in ";|&<>"):
                break
            if not quote and ch.isspace():
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            if ch == "\\" and quote != "'":
                if i + 1 >= len(command) or command[i + 1] == "\n":
                    raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
                if quote == '"' and command[i + 1] not in '\\"$`':
                    decoded.append("\\")
                decoded.append(command[i + 1])
                i += 2
                continue
            if ch in "\"'":
                if not quote:
                    quote = ch
                elif quote == ch:
                    quote = ""
                else:
                    decoded.append(ch)
                i += 1
                continue
            if quote != "'" and ch in "$`":
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            if not quote and (ch in "(){}*?[]~" or (ch == "#" and i == start)):
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            decoded.append(ch)
            i += 1
        if quote:
            raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
        tokens.append(("word", command[start:i], start, i))
        decoded_words[start] = "".join(decoded)

    result: list[ShellCommand] = []
    words: list[str] = []
    word_spans: list[tuple[int, int]] = []
    assignments = 0
    has_redirect = False
    start = 0
    j = 0

    def _format_assignment(idx: int) -> str:
        raw_word = command[word_spans[idx][0]:word_spans[idx][1]]
        if _ASSIGNMENT.match(raw_word):
            return raw_word
        name, _, val = words[idx].partition("=")
        return f"{name}={shlex.quote(val)}"

    def emit(end: int, operator: str):
        nonlocal words, word_spans, assignments, has_redirect
        lone_assignment = (
            allow_assignment and assignments == len(words) == 1
            and not operator and not result and not has_redirect
        )
        if len(words) <= assignments and not lone_assignment:
            raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)

        idx = assignments
        pending_wrappers = [ShellCommand(_format_assignment(k), [words[k]], 1, "") for k in range(assignments)]
        if lone_assignment:
            result.extend(pending_wrappers)
            words = []
            word_spans = []
            assignments = 0
            return
        env_modified = bool(assignments)
        from_timeout = False
        from_xargs = False

        while idx < len(words):
            cmd_word = words[idx]
            if cmd_word == "timeout":
                split_idx = next(
                    (k for k in range(idx + 1, len(words))
                     if words[k] == "--" or words[k][:1].isalpha() or "/" in words[k]),
                    None,
                )
                if split_idx is None:
                    break
                wrapper_text = command[word_spans[idx][0]:word_spans[split_idx][0]].strip()
                pending_wrappers.append(ShellCommand(wrapper_text, words[idx:split_idx], 0, ""))
                idx = split_idx
                from_timeout = True
                continue
            if cmd_word in _ENV_BINARIES:
                opt_end, cmd_idx = _parse_env_wrapper(words, idx)
                if cmd_idx >= len(words):
                    break
                wrapper_text = command[word_spans[idx][0]:word_spans[opt_end - 1][1]].strip()
                pending_wrappers.append(ShellCommand(wrapper_text, words[idx:opt_end], 0, ""))
                if opt_end > idx + 1 and words[idx + 1:opt_end] != ["--"]:
                    env_modified = True
                if cmd_idx > opt_end:
                    env_modified = True
                    for k in range(opt_end, cmd_idx):
                        pending_wrappers.append(ShellCommand(_format_assignment(k), [words[k]], 1, ""))
                idx = cmd_idx
                from_timeout = False
                continue
            if Path(cmd_word).name == "xargs":
                cmd_idx = _parse_xargs_wrapper(words, idx)
                if cmd_idx is None:
                    break
                wrapper_text = command[word_spans[idx][0]:word_spans[cmd_idx][0]].strip()
                pending_wrappers.append(ShellCommand(
                    wrapper_text, words[idx:cmd_idx], 0, ""
                ))
                idx = cmd_idx
                from_xargs = True
                from_timeout = False
                break
            break

        shell_idx = idx + 1 if from_timeout and words[idx:idx + 1] == ["--"] else idx
        if any(_ASSIGNMENT.match(word) for word in words[shell_idx:shell_idx + 1]):
            # A program named like an assignment (`timeout 5 A=b`, `"A"=b`)
            # must not pass as an approved assignment.
            raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
        if from_xargs and (
            Path(words[shell_idx]).name in _NESTED_SHELLS
            or _python_c_parts(words[shell_idx:]) is not None
            or Path(words[shell_idx]).name in _ENV_BINARIES | {"timeout", "xargs"}
        ):
            raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
        if _has_ypaste(words):
            if env_modified or from_xargs or _has_ypaste(words[:shell_idx + 1]):
                raise UnsupportedShell(YPASTE_FORM_REASON)
            _check_ypaste_form(words[shell_idx:])
        if not from_xargs and _is_nested_shell(words[shell_idx:]):
            if len(words) > shell_idx + 3:
                # Positional parameters would be invisible in the inner commands.
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            inner = parse_shell_command(words[shell_idx + 2])
            inner[-1].operator_after = operator
            result.extend(pending_wrappers)
            wrapper_text = command[word_spans[shell_idx][0]:word_spans[shell_idx + 1][1]]
            result.append(ShellCommand(wrapper_text, words[shell_idx:shell_idx + 2], 0, ""))
            for part in inner:
                if _steered_python_c(part.words[part.assignments:], env_modified):
                    raise UnsupportedShell(PYTHON_C_EXTRAS_REASON)
                if env_modified and _has_ypaste(part.words):
                    raise UnsupportedShell(YPASTE_FORM_REASON)
                result.append(part)
            words = []
            word_spans = []
            assignments = 0
            has_redirect = False
            return

        # A reviewed script's review and Python card only see the script, so
        # nothing else may steer it: no env assignments or env-modifying flags
        # before python3 (also through `timeout` / `env`) and no arguments
        # after the script. Short scripts are ordinary commands, shown and
        # matched in full, so they may.
        py_starts = [idx]
        if from_timeout and words[idx:idx + 1] == ["--"]:
            py_starts.append(idx + 1)
        for k in py_starts:
            if _steered_python_c(words[k:], env_modified):
                raise UnsupportedShell(PYTHON_C_EXTRAS_REASON)

        if pending_wrappers:
            result.extend(pending_wrappers)
            result.append(ShellCommand(command[word_spans[idx][0]:end].strip(), words[idx:], 0, operator))
        else:
            result.append(ShellCommand(command[start:end].strip(), words, 0, operator))
        words = []
        word_spans = []
        assignments = 0
        has_redirect = False

    while j < len(tokens):
        kind, raw, begin, end = tokens[j]
        if kind == "separator":
            if words:
                emit(begin, raw)
            elif raw != "\n" or has_redirect:
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            start = end
            j += 1
            continue
        fd = ""
        if (kind == "word" and raw.isascii() and raw.isdigit() and j + 1 < len(tokens)
                and tokens[j + 1][0] == "redirect" and end == tokens[j + 1][2]
                and tokens[j + 1][1] not in {"&>", "&>>"}):
            fd = raw
            j += 1
            kind, raw, begin, end = tokens[j]
        if kind == "redirect":
            has_redirect = True
            if j + 1 >= len(tokens) or tokens[j + 1][0] != "word":
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            target = decoded_words[tokens[j + 1][2]]
            if raw in {">&", "<&"}:
                if raw != ">&" or (fd, target) not in {("2", "1"), ("1", "2")}:
                    raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
            elif not (raw in {">", ">>", "&>", "&>>"} and target == "/dev/null"
                      and fd in {"", "1", "2"}):
                raise UnsupportedShell(FILE_REDIRECTION_REASON)
            j += 2
            continue
        value = decoded_words[begin]
        if len(words) == assignments:
            if _ASSIGNMENT.match(raw):
                assignments += 1
            elif raw in _RESERVED_WORDS:
                raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
        words.append(value)
        word_spans.append((begin, end))
        j += 1
    if words:
        emit(len(command), "")
    elif has_redirect or (result and result[-1].operator_after in {"&&", "||", "|"}):
        raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
    if not result:
        raise UnsupportedShell(UNSUPPORTED_SHELL_REASON)
    return result


def part_directories(parts: list[ShellCommand], cwd: Any) -> list[str | None]:
    """The directory each part runs in, or None where `cd` leaves it uncertain."""
    here = os.path.normpath(cwd) if isinstance(cwd, str) and cwd.startswith("/") else None
    # A `cd` after `||` may not run, and one inside `bash -c` ends with it.
    traceable = not any(
        part.operator_after == "||" or (len(part.words) == 2 and Path(part.words[0]).name in _NESTED_SHELLS
                                       and part.words[1] in {"-c", "-lc"})
        for part in parts
    )
    out: list[str | None] = []
    moved = False
    before = ""
    for part in parts:
        out.append(here)
        words, after = part.words, part.operator_after
        if words[0] in {"cd", "pushd", "popd"}:
            moved = True
            target = words[1] if words[0] == "cd" and len(words) == 2 else ""
            if not (traceable and after == "&&" and before != "|") or not target or target.startswith("-"):
                here = None
            elif target.startswith("/"):
                here = os.path.normpath(target)
            else:
                here = os.path.normpath(os.path.join(here, target)) if here else None
        elif moved and after not in {"&&", "|", ""}:
            here = None  # after `;` it matters whether the `cd` ran
        before = after or before
    return out


def _is_temp_path(word: str, here: str | None) -> bool:
    if not word.startswith("/"):
        if here is None:
            return False
        word = os.path.join(here, word)
    path = os.path.normpath(word)
    return path.startswith(tuple(root + "/" for root in TEMP_ROOTS))


_CODE_INTERPRETERS = {"node", "nodejs", "deno", "bun", "tsx", "ts-node", "perl", "ruby", "php", "lua"}
_PYTHON_ARG_OPTS = {"-W", "-X", "--check-hash-based-pycs"}
_SHELL_ARG_OPTS = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}


def _interpreter_operand(words: list[str], arg_opts: set[str], inline: str) -> str | None:
    """The script an interpreter gets: a path, "-" for standard input, or None
    when an option matching `inline` supplies the code or only shows help."""
    k = 1
    while k < len(words):
        word = words[k]
        if word == "--":
            return words[k + 1] if k + 1 < len(words) else "-"
        if word == "-" or word[:1] not in {"-", "+"}:
            return word
        if word in {"--version", "--help", "-V", "-h"} or re.match(inline, word):
            return None
        k += 2 if word in arg_opts else 1
    return "-"


def temp_script_error(parts: list[ShellCommand], directories: list[str | None]) -> str:
    """Why a command that runs an unreviewed script from a temporary directory
    is refused, or "". This only points agents to `ypaste`: a call it misses
    still goes through the ordinary rules."""
    before = ""
    for part, here in zip(parts, directories):
        words = part.words[1:] if part.words[:1] == ["--"] else part.words
        piped, before = before == "|", part.operator_after or before
        if part.assignments or not words:
            continue
        name = Path(words[0]).name
        if _is_python(words[0]):
            operand, reason = _interpreter_operand(words, _PYTHON_ARG_OPTS, r"-[a-zA-Z]*[cm]"), TEMP_PYTHON_REASON
        elif name in _NESTED_SHELLS:
            operand, reason = _interpreter_operand(words, _SHELL_ARG_OPTS, r"-[a-zA-Z]*c"), TEMP_SHELL_REASON
        elif words[0] in {"source", "."}:
            operand, reason = words[1] if len(words) > 1 else None, TEMP_SHELL_REASON
        elif "/" in words[0] and words[0].endswith((".py", ".sh", ".bash", ".zsh")):
            operand, reason = words[0], TEMP_PYTHON_REASON if words[0].endswith(".py") else TEMP_SHELL_REASON
        else:
            continue
        if operand is None or isinstance(operand, YpasteWord):
            continue
        if operand == "-":
            if piped:
                return PIPED_CODE_REASON
        elif _is_temp_path(operand, here):
            return reason
    return ""


def runs_unpinned_code(part: ShellCommand, here: str | None) -> bool:
    """Whether a part runs code an exact 12h approval would not pin: a temporary
    file that can change later, or an accepted script in an unusual way."""
    words = part.words[1:] if part.words[:1] == ["--"] else part.words
    return _has_ypaste(words) or (
        bool(words) and Path(words[0]).name in _CODE_INTERPRETERS
        and any(_is_temp_path(word, here) for word in words[1:] if not word.startswith("-"))
    )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def utc_after_iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def parse_timeout_seconds(value: Any, default: float = 604800.0) -> float:
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return default
    raw = value.strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if raw[-1] in units:
        try:
            return max(1.0, float(raw[:-1]) * units[raw[-1]])
        except ValueError:
            return default
    try:
        return max(1.0, float(raw))
    except ValueError:
        return default


def _iso_to_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _datetime_to_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def aap_approval_expires_at(decided_at: str) -> str:
    """When an approved decision stops being usable for consume (AAP expires_at)."""
    return _datetime_to_iso(_iso_to_datetime(decided_at) + timedelta(seconds=AAP_APPROVAL_VALIDITY_SECONDS))


def aap_view(record: dict[str, Any]) -> dict[str, Any]:
    """Project an internal request record onto the AAP ApprovalRequest schema.

    The schema forbids extra properties, so UI-only fields stay out; the tool
    name is returned exactly as submitted, and decision.reason becomes note.
    """
    view: dict[str, Any] = {
        "id": record["id"],
        "tool": record.get("raw_tool") or record["tool"],
        "arguments": record.get("arguments") or {},
        "timeout": record.get("timeout") or "604800s",
        "status": record["status"],
        "created_at": record["created_at"],
        "deadline_at": _datetime_to_iso(
            _iso_to_datetime(record["created_at"])
            + timedelta(seconds=parse_timeout_seconds(record.get("timeout")))
        ),
    }
    if record.get("server"):
        view["server"] = record["server"]
    if record.get("agent_reasoning"):
        view["agent_reasoning"] = record["agent_reasoning"]
    # source_host is added server-side for guest VMs; aap rejects a response
    # whose context differs from what it sent, so keep it internal.
    context = {k: v for k, v in (record.get("context") or {}).items() if k != "source_host"}
    if context:
        view["context"] = context
    decision = record.get("decision")
    if record["status"] != "pending" and decision:
        out: dict[str, Any] = {"status": decision["status"], "decided_at": decision["decided_at"]}
        if decision.get("reason"):
            out["note"] = decision["reason"]
        if decision["status"] == "approved":
            out["expires_at"] = aap_approval_expires_at(decision["decided_at"])
        view["decision"] = out
    consumption = record.get("consumption")
    if record["status"] == "approved" and consumption:
        view["consumption"] = consumption
    return view


def split_compound_command(command: str) -> list[str]:
    """Return supported commands; preserve rejected input for legacy callers."""
    try:
        return [part.text for part in parse_shell_command(command)]
    except UnsupportedShell:
        return [command.strip()] if command.strip() else []


def extract_python_c_script(command: str) -> str | None:
    """Return the inline script if command is `python[3] -c '<script>'`,
    optionally isolated: `python3 -I -c '<script>'` or `python3 -Ic '<script>'`."""
    text = command.strip()
    if not text:
        return None
    try:
        parts = parse_shell_command(text)
        if len(parts) != 1:
            return None
        part = parts[0]
        tokens = part.words[part.assignments:]
    except ValueError:
        return None
    parsed = _python_c_parts(tokens)
    return None if parsed is None else parsed[0]


def is_reviewable_python_script(script: str | None) -> bool:
    return script is not None and (len(script.splitlines()) > 3 or len(script) > 200)


def extract_reviewable_python_script(command: str) -> str | None:
    script = extract_python_c_script(command)
    return script if is_reviewable_python_script(script) else None


def command_has_ypaste(command: str) -> bool:
    try:
        return any(_has_ypaste(part.words) for part in parse_shell_command(command, allow_assignment=True))
    except UnsupportedShell:
        return False


def _split_word_segments(word: str) -> list[str]:
    """Split /paths and http(s)://URLs into slash-prefixed segments."""
    if word.startswith(("http://", "https://")):
        idx = word.find("://")
        scheme = word[: idx + 2]  # e.g. "http:/" or "https:/"
        rest = word[idx + 2 :]
        segs = re.findall(r"/[^/]*", rest)
        return [scheme, *segs] if segs else [word]
    if word.startswith("/") and len(word) > 1:
        segs = re.findall(r"/[^/]*", word)
        return segs if segs else [word]
    return [word]


def _with_trailing_wildcard(prefix: str) -> str:
    p = prefix.strip()
    if not p or p.endswith("*"):
        return p
    try:
        tokens = shlex.split(p)
        last = tokens[-1] if tokens else ""
    except ValueError:
        last = p.split()[-1] if p.split() else ""
    if _is_path_or_url_prefix(last):
        return (p + "*" if p.endswith("/") else p + "/*") + " *"
    return p + " *"


def command_tokens_and_prefixes(command: str) -> tuple[list[str], list[str]]:
    """Return (tokens, shlex-joined wildcard prefixes) for interactive prefix selection."""
    if not command or not command.strip():
        return [], []
    try:
        parts = parse_shell_command(command, allow_assignment=True)
        if len(parts) != 1:
            return [], []
        words = parts[0].words
    except ValueError:
        return [], []
    if parts[0].assignments:
        name, _, value = words[0].partition("=")
        if not value:
            return [f"{name}="], [f"{name}="]
        return [f"{name}=", value], [f"{name}=*", shlex.quote(words[0])]
    if not words:
        return [], []

    tokens: list[str] = []
    prefixes: list[str] = []
    prior_words: list[str] = []
    for word in words:
        segs = _split_word_segments(word)
        acc = ""
        for seg in segs:
            acc += seg
            tokens.append(seg)
            prefix = shlex.join([*prior_words, acc]).replace(shlex.quote(YPASTE_TOKEN), YPASTE_TOKEN)
            prefixes.append(_with_trailing_wildcard(prefix))
        prior_words.append(word)
    return tokens, prefixes


def suggest_command_prefixes(command: str) -> list[str]:
    """Return sensible command prefixes (1-token, 2-token, etc.) for Bash."""
    if not command or not command.strip():
        return []
    try:
        parts = parse_shell_command(command, allow_assignment=True)
        if len(parts) != 1:
            return []
        tokens = parts[0].words
    except ValueError:
        return []
    if not tokens:
        return []
    prefixes: list[str] = []
    if len(tokens) >= 2:
        prefixes.append(shlex.join(tokens[:2]))
    prefixes.append(shlex.join(tokens[:1]))
    if len(tokens) >= 3:
        prefixes.append(shlex.join(tokens[:3]))
    # Deduplicate preserving order
    seen: set[str] = set()
    return [p for p in prefixes if not (p in seen or seen.add(p))]


def _is_path_or_url_prefix(token: str) -> bool:
    return token.startswith(("/", "http:/", "https:/"))


def _match_token_wildcard(pattern_tok: str, actual_tok: str) -> bool:
    if isinstance(actual_tok, YpasteWord) or pattern_tok == YPASTE_TOKEN:
        return isinstance(actual_tok, YpasteWord) and pattern_tok == YPASTE_TOKEN
    if "*" not in pattern_tok:
        return pattern_tok == actual_tok
    # A trailing /* includes the base itself and slash descendants.
    if pattern_tok.endswith("/*"):
        base = pattern_tok[:-2]
        regex = ".*".join(re.escape(part) for part in base.split("*"))
        return re.fullmatch(regex + r"(?:/.*)?", actual_tok) is not None
    regex = "^" + ".*".join(re.escape(part) for part in pattern_tok.split("*")) + "$"
    return re.match(regex, actual_tok) is not None


def _command_matches_prefix(command: str, prefix: str) -> bool:
    cmd = command.strip()
    pref = prefix.strip()
    if not cmd or not pref:
        return False
    try:
        parts = parse_shell_command(cmd, allow_assignment=True)
        if len(parts) != 1:
            return False
        cmd_tokens = parts[0].words
        pref_tokens = shlex.split(pref)
    except ValueError:
        return False
    if not pref_tokens:
        return False
    return _match_token_sequence(pref_tokens, cmd_tokens)


def _match_token_sequence(pattern: list[str], tokens: list[str]) -> bool:
    """Match command tokens against pattern tokens. A standalone "*" token
    matches 0 or more tokens at any position (start, middle or end); other
    tokens match one token each, with in-token `*` wildcards. Only the token
    `<ypaste>` matches `<(ypaste get ID)`; no `*` does."""
    n, m = len(pattern), len(tokens)
    # reachable[j]: pattern[:i] can match tokens[:j]
    reachable = [True] + [False] * m
    for i in range(n):
        pat = pattern[i]
        nxt = [False] * (m + 1)
        if pat == "*":
            seen = False
            for j in range(m + 1):
                if j and isinstance(tokens[j - 1], YpasteWord):
                    seen = False
                seen = seen or reachable[j]
                nxt[j] = seen
        else:
            for j in range(m):
                if reachable[j] and _match_token_wildcard(pat, tokens[j]):
                    nxt[j + 1] = True
        reachable = nxt
        if not any(reachable):
            return False
    return reachable[m]


# Canonical tool names across runtimes (Claude Code, Codex, Antigravity, Copilot CLI).
# Copilot's edit, glob, grep and web_fetch already use the canonical names. Its
# write_bash types into a running shell, so it stays unmapped and asks every time.
TOOL_ALIASES: dict[str, str] = {
    # Shell execution
    "Bash": "run",
    "run_command": "run",
    "bash": "run",
    # Copilot CLI
    "view": "read",
    "create": "write",
    "ask_user": "ask",
    "task": "subagent",
    "read_bash": "manage_task",
    "stop_bash": "manage_task",
    "list_bash": "manage_task",
    # File read (ro)
    "Read": "read",
    "read_file": "read",
    "view_file": "read",
    "view_image": "read",
    # File search / list (ro)
    "Glob": "glob",
    "find_by_name": "glob",
    "Grep": "grep",
    "grep_search": "grep",
    # File edit / write (rw)
    "Edit": "edit",
    "MultiEdit": "edit",
    "edit_file": "edit",
    "replace_file_content": "edit",
    "multi_replace_file_content": "edit",
    "Write": "write",
    "write_file": "write",
    "write_to_file": "write",
    # User questions
    "AskUserQuestion": "ask",
    "ask_question": "ask",
    "request_user_input": "ask",
    "request_user_input_async": "ask",
    # Web
    "WebFetch": "web_fetch",
    "read_url_content": "web_fetch",
    "search_web": "web_search",
    "WebSearch": "web_search",
    # Background tasks & subagents
    "TaskStop": "manage_task",
    "TaskOutput": "manage_task",
    "Agent": "subagent",
    "Task": "subagent",
    "invoke_subagent": "subagent",
    "spawn_agent": "subagent",
}


def canonical_tool(tool: str) -> str:
    return TOOL_ALIASES.get(tool, tool)


def request_tool(tool: str, arguments: dict[str, Any]) -> str:
    """Canonical tool of a request. Claude Code's Monitor runs `command` in the
    same shell as Bash, so it counts as "run". It can open a WebSocket (`ws`)
    instead; that is no shell command and stays "Monitor", so that a rule
    allowing all of "run" does not let it reach any URL."""
    if tool == "Monitor" and "ws" not in arguments and isinstance(arguments.get("command"), str):
        return "run"
    return canonical_tool(tool)


READ_PATH_TOOLS = {"read", "glob", "grep", "list_dir"}
WRITE_PATH_TOOLS = {"edit", "write", "NotebookEdit", "apply_patch"}
SESSION_METADATA_TOOLS = {"read", "write", "edit"}
SESSION_METADATA_FILE_REASON = "Built-in rule: session metadata file"


def _path_tool_level(tool: str) -> str | None:
    tool = canonical_tool(tool)
    if tool in READ_PATH_TOOLS:
        return "ro"
    if tool in WRITE_PATH_TOOLS:
        return "rw"
    return None


PATH_ARG_KEYS = ("Path", "file_path", "path", "TargetFile", "DirectoryPath", "SearchPath")


def _extract_path_arg(arguments: dict[str, Any]) -> str | None:
    for key in PATH_ARG_KEYS:
        val = arguments.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def is_session_metadata_file_access(tool: str, arguments: dict[str, Any]) -> bool:
    """Built-in non-materialized allow rule for reading/writing session metadata
    JSON files in <state_home>/yolodesk-agent/sessions/<uuid>.json."""
    if canonical_tool(tool) not in SESSION_METADATA_TOOLS:
        return False
    path_val = _extract_path_arg(arguments)
    if not isinstance(path_val, str):
        return False
    raw = path_val.strip()
    if not raw or any(ch in raw for ch in ("\0", "\r", "\n")):
        return False
    home_rel = raw.startswith("~/")
    if home_rel:
        parts = [p for p in raw[2:].split("/") if p]
    elif raw.startswith("/"):
        parts = [p for p in raw.split("/") if p]
    else:
        return False
    if any(p in (".", "..") for p in parts) or len(parts) < 3:
        return False
    if parts[-3] != "yolodesk-agent" or parts[-2] != "sessions":
        return False
    filename = parts[-1]
    if not filename.endswith(".json"):
        return False
    if not re.fullmatch(SESSION_ID_PATTERN, filename[:-5].lower()):
        return False
    prefix = parts[:-3]
    if home_rel:
        return prefix == [".local", "state"]
    if (
        (len(prefix) == 4 and prefix[0] in {"home", "Users"} and prefix[2:] == [".local", "state"])
        or prefix == ["root", ".local", "state"]
    ):
        return True
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state.startswith("/"):
        xdg_parts = [p for p in xdg_state.split("/") if p]
        if xdg_parts and not any(p in (".", "..") for p in xdg_parts) and prefix == xdg_parts:
            return True
    return False


_DOMAIN_HOST = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_SITE_OPERATOR = re.compile(r"(?:^|\s)site:\s*(?:https?://)?([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)", re.IGNORECASE)
# Codex webrun operations that name a page by `ref_id` (a URL, or a reference
# like "turn0search3" to an earlier search result) and ones that send a query.
WEBRUN_PAGE_OPS = ("open", "find", "click", "screenshot")
WEBRUN_QUERY_OPS = ("search_query", "image_query")
WEBRUN_OPTION_KEYS = {"response_length"}
WEB_TOOLS = {"webrun", "web_search", "web_fetch"}


def _url_host(value: Any) -> str | None:
    if not isinstance(value, str) or not re.match(r"(?i)\s*https?://", value):
        return None
    try:
        host = urllib.parse.urlsplit(value.strip()).hostname
    except ValueError:
        return None
    return host.rstrip(".").lower() if host else None


def _domain_host(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    host = _url_host(s)
    if host is not None:
        return host
    s = s.rstrip(".").lower()
    return s if _DOMAIN_HOST.match(s) else None


def extract_web_domains(tool: str, arguments: dict[str, Any]) -> tuple[list[str], bool]:
    """Domains a web tool call reaches, and whether part of it reaches
    somewhere unknown (an unrestricted search, a result reference instead of
    a URL, an unrecognised operation). Allow domain rules only cover calls
    with no unknown part; deny domain rules fire on any listed domain."""
    tool = canonical_tool(tool)
    domains: list[str] = []
    unresolved = False

    def add(host: str | None) -> None:
        nonlocal unresolved
        if host:
            if host not in domains:
                domains.append(host)
        else:
            unresolved = True

    if tool == "web_search":
        q = arguments.get("query")
        sites = _SITE_OPERATOR.findall(q) if isinstance(q, str) else []
        dom = arguments.get("domain")
        allowed = arguments.get("allowed_domains")
        if isinstance(dom, str) and dom.strip():
            add(_domain_host(dom))
            for s in sites:
                add(s.rstrip(".").lower())
            if len(sites) > 1:
                unresolved = True
        elif isinstance(allowed, list) and allowed:
            for d in allowed:
                add(_domain_host(d))
            for s in sites:
                add(s.rstrip(".").lower())
            if len(sites) > 1:
                unresolved = True
        else:
            add(sites[0].rstrip(".").lower() if len(sites) == 1 else None)
    elif tool == "web_fetch":
        add(_url_host(arguments.get("url") or arguments.get("Url")))
    elif tool == "webrun":
        for key, items in arguments.items():
            if key in WEBRUN_OPTION_KEYS:
                continue
            if key not in WEBRUN_PAGE_OPS + WEBRUN_QUERY_OPS or not isinstance(items, list):
                unresolved = True
                continue
            for item in items:
                item = item if isinstance(item, dict) else {}
                if key in WEBRUN_PAGE_OPS:
                    add(_url_host(item.get("ref_id")))
                else:
                    q = item.get("q")
                    sites = _SITE_OPERATOR.findall(q) if isinstance(q, str) else []
                    # One site: keeps the search on that site; with several
                    # (or none) results may come from anywhere.
                    add(sites[0].rstrip(".").lower() if len(sites) == 1 else None)
    else:
        unresolved = True
    return domains, unresolved


WEBRUN_SEARCH_REASON = (
    "Every web search must name exactly one site with a `site:` operator "
    "(with a colon), e.g. `site:docs.python.org asyncio timeout`, so it can be "
    "checked against the allowed domains. To search several sites, send a "
    "separate query per site. Rejected queries: "
)


WEBRUN_REF_REASON = (
    "Open, find, click and screenshot need the page's full http(s) URL as "
    "`ref_id`, not a result reference like turn0search3, so its domain can be "
    "checked against the allowed domains. Take the URL from the search "
    "results. Rejected ref_ids: "
)


def web_domain_error(tool: str, arguments: dict[str, Any]) -> str:
    """Deny reason for a web search or webrun call whose domain cannot be
    known: a search without a domain / allowed_domains / single `site:`, or a
    webrun page op whose `ref_id` is not a URL (e.g. turn0search3).
    "" when every part names its domain."""
    tool = canonical_tool(tool)
    if tool == "web_search":
        domains, unresolved = extract_web_domains(tool, arguments)
        if domains and not unresolved:
            return ""
        return WEBRUN_SEARCH_REASON + json.dumps(arguments.get("query"), ensure_ascii=False)
    if tool != "webrun":
        return ""

    def items(keys: tuple[str, ...]) -> list[dict[str, Any]]:
        out = []
        for key in keys:
            val = arguments.get(key)
            out += [i if isinstance(i, dict) else {} for i in (val if isinstance(val, list) else [])]
        return out

    bad_q = [i.get("q") for i in items(WEBRUN_QUERY_OPS)
             if not isinstance(i.get("q"), str) or len(_SITE_OPERATOR.findall(i["q"])) != 1]
    bad_ref = [i.get("ref_id") for i in items(WEBRUN_PAGE_OPS) if _url_host(i.get("ref_id")) is None]
    fmt = lambda vals: ", ".join(dict.fromkeys(json.dumps(v, ensure_ascii=False) for v in vals))
    reasons = []
    if bad_q:
        reasons.append(WEBRUN_SEARCH_REASON + fmt(bad_q))
    if bad_ref:
        reasons.append(WEBRUN_REF_REASON + fmt(bad_ref))
    return "\n".join(reasons)


def _domain_matches(pattern: str, host: str) -> bool:
    """`example.com` matches only that host; `*.example.com` matches it and
    every subdomain; other `*` wildcards match any characters."""
    pattern = pattern.strip().lower()
    if pattern.startswith("*.") and "*" not in pattern[2:]:
        base = pattern[2:]
        return host == base or host.endswith("." + base)
    return _match_token_wildcard(pattern, host)


def _rule_path_level(rule: "Rule") -> str:
    if rule.mode in {"ro", "rw"}:
        return rule.mode
    return "rw" if _path_tool_level(rule.tool) == "rw" else "ro"


# Tools that run a shell command line (Claude Code/Codex, Antigravity).
SHELL_TOOLS = {"run", "Bash", "run_command"}


MOBILE_TEXT_CHARS = 80
MOBILE_AUTO_KEEP_SECONDS = 3600.0  # how long auto-decided requests stay listed


def _one_line(text: str, limit: int = MOBILE_TEXT_CHARS) -> str:
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if line != text.strip() or len(line) > limit:
        line = line[: limit - 1].rstrip() + "…"
    return line


def _mobile_text(req: dict[str, Any]) -> str:
    """One short line: the AI review's summary for Python, else the command or path."""
    review = req.get("review") or {}
    if req.get("python_script") is not None:
        if review.get("explanation"):
            return _one_line(review["explanation"].split(". ")[0])
        return f"{len(req['python_script'].splitlines())}-line script"
    args = req.get("arguments") or {}
    text = args.get("command") or args.get("CommandLine")
    if not isinstance(text, str):
        path = _extract_path_arg(args)
        if isinstance(path, str):
            pat = args.get("pattern") or args.get("Query") or args.get("Pattern")
            text = f"{path} [{pat}]" if isinstance(pat, str) and pat else path
        else:
            text = json.dumps(args, ensure_ascii=False)
    return _one_line(text)


def mobile_notifications(state: dict[str, Any], now: float | None = None) -> list[dict[str, str]]:
    """Notifications for the Android app; it shows new ids, updates known ones
    and dismisses ids that are gone. Requests awaiting a decision are listed;
    a manual decision drops them, an automatic one (the UI's countdown) turns
    them into "auto-approved"/"auto-denied" for MOBILE_AUTO_KEEP_SECONDS."""
    now = time.time() if now is None else now
    out = []
    for req in state.get("pending", []):
        if req.get("status") == "pending":
            out.append({"id": req["id"], "title": f"{_mobile_who(req)}: waiting", "text": _mobile_text(req)})
    for req in state.get("history", []):
        d = req.get("decision") or {}
        labels = d.get("labels") or []
        if "lazy" not in labels or "click" in labels or not d.get("decided_at"):
            continue
        decided = datetime.fromisoformat(d["decided_at"].replace("Z", "+00:00")).timestamp()
        if now - decided <= MOBILE_AUTO_KEEP_SECONDS:
            out.append({"id": req["id"], "title": f"{_mobile_who(req)}: auto-{req['status']}",
                        "text": _mobile_text(req)})
    return out


def _mobile_who(req: dict[str, Any]) -> str:
    if req.get("python_script") is not None:
        return "Python"
    return canonical_tool(str(req.get("tool") or ""))

# Where a decision came from, stored as decision["labels"] (in this order):
#   rule      - an existing permanent rule matched
#   prior     - an earlier Accept (12h exact-call rule) matched
#   ai-review - a finished AI review of the script was available
#   click     - the operator clicked
#   lazy      - no operator reaction; applied automatically after 30s
#   new-12h   - this decision accepted this exact call for 12h (exact rule)
#   new-rule  - this decision created a permanent rule
DECISION_LABELS = ["rule", "prior", "ai-review", "click", "lazy", "new-12h", "new-rule"]


def rule_decision_reason(rule: "Rule") -> str:
    if rule.action == "deny" and rule.reason.strip():
        return rule.reason.strip()
    return f"Matched rule ({rule.kind})"


def rule_specificity(rule: "Rule") -> tuple[int, int]:
    """How narrowly a rule targets calls: exact calls over prefix rules over
    whole-tool rules, then by the literal (non-wildcard) length of the prefix,
    so `git status *` (10) is more specific than `git *` (3)."""
    if rule.kind == "exact":
        return (2, 0)
    if rule.kind in {"command_prefix", "path_prefix", "domain"}:
        return (1, len(rule.prefix.replace("*", "").strip()))
    return (0, 0 if rule.tool == "*" else 1)


def rule_label(rule: "Rule") -> str:
    return "prior" if rule.kind == "exact" else "rule"


def merge_labels(*groups: Any) -> list[str]:
    """Union of label lists, in DECISION_LABELS order."""
    found = {label for group in groups for label in (group or []) if label in DECISION_LABELS}
    return [label for label in DECISION_LABELS if label in found]


def _exact_match_key(tool: str, arguments: dict[str, Any] | None) -> Any:
    args = arguments or {}
    if canonical_tool(tool) == "run":
        cmd = args.get("command")
        if not isinstance(cmd, str):
            cmd = args.get("CommandLine")
        if isinstance(cmd, str):
            return ("run", cmd)
    return args


RECENT_HITS_SECONDS = 3 * 86400


def _prune_recent_hits(stamps: list[int] | None, now: float | None = None) -> list[int]:
    cutoff = (time.time() if now is None else now) - RECENT_HITS_SECONDS
    return [int(ts) for ts in (stamps or ()) if isinstance(ts, (int, float)) and ts >= cutoff]


@dataclass
class Rule:
    id: str
    kind: str  # "tool" | "command_prefix" | "path_prefix" | "domain" | "exact"
    tool: str
    action: str = "allow"  # "allow" | "deny" | "ask" (queue it, as if no rule matched)
    prefix: str = ""
    mode: str = ""  # "ro" | "rw" for path_prefix rules
    arguments: dict[str, Any] | None = None
    created_at: str = field(default_factory=utc_now_iso)
    expires_at: str | None = None
    hits: int = 0
    recent_hits: list[int] = field(default_factory=list)
    # deny rules: told to the agent instead of "Matched rule (...)";
    # ask rules: the reason when the call is denied without another one.
    reason: str = ""

    def __post_init__(self) -> None:
        if self.tool != "*":
            self.tool = canonical_tool(self.tool)
        self.recent_hits = _prune_recent_hits(self.recent_hits)

    def is_expired(self, now: datetime | None = None) -> bool:
        if not self.expires_at:
            return False
        try:
            exp = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
        except ValueError:
            return False
        return (now or datetime.now(timezone.utc)) >= exp

    def matches(self, tool: str, arguments: dict[str, Any]) -> bool:
        tool = canonical_tool(tool)
        command = arguments.get("command") or arguments.get("CommandLine")
        if (self.action == "allow" and isinstance(command, str)
                and extract_reviewable_python_script(command) is not None):
            return False
        # Only a command rule that names <ypaste> may allow running a submitted script.
        if (self.action == "allow" and self.kind != "command_prefix" and canonical_tool(tool) == "run"
                and isinstance(command, str) and command_has_ypaste(command)):
            return False
        if self.is_expired():
            return False
        if self.kind == "path_prefix":
            req_level = _path_tool_level(tool)
            if req_level is not None and (self.mode in {"ro", "rw"} or self.tool == "*" or _path_tool_level(self.tool) is not None):
                rule_level = _rule_path_level(self)
                if rule_level == "ro" and req_level != "ro":
                    return False
            elif self.tool != "*" and self.tool != tool:
                return False
            path_val = _extract_path_arg(arguments)
            return isinstance(path_val, str) and _match_token_wildcard(self.prefix, path_val)
        if self.tool != "*" and self.tool != tool and not (
            (self.kind == "command_prefix" and self.tool in SHELL_TOOLS and tool in SHELL_TOOLS)
            or (self.kind == "domain" and self.tool in WEB_TOOLS and tool in WEB_TOOLS)
        ):
            return False
        if self.kind == "tool":
            return True
        if self.kind == "command_prefix":
            command = arguments.get("command") or arguments.get("CommandLine")
            return isinstance(command, str) and _command_matches_prefix(command, self.prefix)
        if self.kind == "domain":
            if self.prefix == "*":
                return True
            domains, unresolved = extract_web_domains(tool, arguments)
            hits = [d for d in domains if _domain_matches(self.prefix, d)]
            if self.action != "allow":
                return bool(hits)
            return bool(domains) and not unresolved and len(hits) == len(domains)
        if self.kind == "exact":
            return _exact_match_key(self.tool, self.arguments) == _exact_match_key(tool, arguments)
        return False

    def to_dict(self) -> dict[str, Any]:
        recent = _prune_recent_hits(self.recent_hits)
        return {
            "id": self.id,
            "kind": self.kind,
            "tool": self.tool,
            "action": self.action,
            "prefix": self.prefix,
            "mode": self.mode,
            "arguments": self.arguments,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "hits": self.hits,
            "hits_3d": len(recent),
            "recent_hits": recent,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Rule":
        return cls(
            id=str(data.get("id") or uuid.uuid4()),
            kind=str(data.get("kind") or "tool"),
            tool=str(data.get("tool") or "*"),
            action=str(data.get("action") or "allow"),
            prefix=str(data.get("prefix") or ""),
            mode=str(data.get("mode") or ""),
            arguments=data.get("arguments"),
            created_at=str(data.get("created_at") or utc_now_iso()),
            expires_at=data.get("expires_at"),
            hits=int(data.get("hits") or 0),
            recent_hits=_prune_recent_hits(data.get("recent_hits")),
            reason=str(data.get("reason") or ""),
        )


# Which action wins between equally specific rules (highest first).
_ACTION_PRIORITY = {"deny": 2, "allow": 1, "ask": 0}

BUILTIN_COMMAND_RULES = (
    Rule(
        id="builtin-curl-url-first",
        kind="command_prefix",
        tool="Bash",
        action="deny",
        prefix="curl -* *",
        reason="Put the URL first in the curl command so Yolodesk can filter by URL.",
    ),
    Rule(
        id="builtin-wget-url-first",
        kind="command_prefix",
        tool="Bash",
        action="deny",
        prefix="wget -* *",
        reason="Put the URL first in the wget command so Yolodesk can filter by URL.",
    ),
)


def _match_builtin_command_rule(tool: str, arguments: dict[str, Any]) -> Rule | None:
    """Match built-in rules on the program itself: unlike saved rules, they
    also cover `/usr/bin/curl ...` and the `-- curl ...` left after unpacking
    `timeout 5 -- curl ...`."""
    command = arguments.get("command") or arguments.get("CommandLine")
    if canonical_tool(tool) != "run" or not isinstance(command, str):
        return None
    try:
        parts = parse_shell_command(command)
    except UnsupportedShell:
        return None
    if len(parts) != 1:
        return None
    words = parts[0].words
    if words[:1] == ["--"]:
        words = words[1:]
    if not words:
        return None
    words = [Path(words[0]).name, *words[1:]]
    for rule in BUILTIN_COMMAND_RULES:
        if _match_token_sequence(shlex.split(rule.prefix), words):
            return rule
    return None


class RuleStore:
    """Thread-safe JSON-backed rule store, plus read-only bundled rules."""

    def __init__(self, path: Path, bundled_path: Path | None = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._rules: list[Rule] = []
        self._bundled: list[Rule] = []
        # Hit counters by rule id, kept apart so that matching never rewrites the rules.
        self._hits_path = path.with_name("rule-hits.json")
        if bundled_path is not None:
            self._bundled = [Rule.from_dict(item) for item in json.loads(bundled_path.read_text(encoding="utf-8"))]
            for rule in self._bundled:
                rule.created_at = ""
        self._load()
        self._load_hits()

    def _load(self) -> None:
        if not self.path.exists():
            self._rules = []
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._rules = [Rule.from_dict(item) for item in data if isinstance(item, dict)]
        except (OSError, json.JSONDecodeError):
            self._rules = []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        counters = {"hits", "hits_3d", "recent_hits"}
        rules = [{k: v for k, v in r.to_dict().items() if k not in counters} for r in self._rules]
        tmp.write_text(json.dumps(rules, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self._save_hits()

    def _load_hits(self) -> None:
        try:
            data = json.loads(self._hits_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for rule in (*self._rules, *self._bundled):
            saved = data.get(rule.id) if isinstance(data, dict) else None
            if isinstance(saved, dict):
                rule.hits = int(saved.get("hits") or 0)
                rule.recent_hits = _prune_recent_hits(saved.get("recent_hits"))

    def _save_hits(self) -> None:
        self._hits_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._hits_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            r.id: {"hits": r.hits, "recent_hits": r.recent_hits}
            for r in (*self._rules, *self._bundled) if r.hits
        }), encoding="utf-8")
        tmp.replace(self._hits_path)

    def _prune_expired_locked(self) -> None:
        now = datetime.now(timezone.utc)
        kept = [r for r in self._rules if not r.is_expired(now)]
        if len(kept) != len(self._rules):
            self._rules = kept
            self._save()

    def list_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_expired_locked()
            return [
                *(r.to_dict() for r in self._rules),
                *({**r.to_dict(), "bundled": True} for r in self._bundled),
            ]

    def reason_of(self, rule_id: str | None) -> str:
        with self._lock:
            return next((r.reason.strip() for r in (*self._rules, *self._bundled) if r.id == rule_id), "")

    def match(self, tool: str, arguments: dict[str, Any], record_hit: bool = True) -> Rule | None:
        """The most specific matching rule wins; on equal specificity deny
        beats allow, allow beats ask, then the newest rule wins. So [deny `git *`]
        + [allow `git status *`] allows `git status` but no other git command,
        and [allow `find *`] + [ask `find * -delete *`] queues only deletions."""
        builtin = _match_builtin_command_rule(tool, arguments)
        if builtin is not None:
            return builtin
        with self._lock:
            self._prune_expired_locked()
            best: Rule | None = None
            best_key: tuple[tuple[int, int], int] | None = None
            for rule in (*self._rules, *self._bundled):
                if rule.matches(tool, arguments):
                    key = (rule_specificity(rule), _ACTION_PRIORITY.get(rule.action, 0))
                    if best_key is None or key > best_key:
                        best, best_key = rule, key
            if best is not None and record_hit:
                now_ts = int(time.time())
                best.hits += 1
                best.recent_hits = _prune_recent_hits([*best.recent_hits, now_ts], now=now_ts)
                self._save_hits()
            return best

    @staticmethod
    def _superseded_by(existing: Rule, rule: Rule) -> bool:
        """True if allow-rw path rule `rule` covers allow path rule `existing`
        (same path or a subpath, ro or rw)."""
        if not (rule.kind == existing.kind == "path_prefix"):
            return False
        if rule.action != "allow" or existing.action != "allow":
            return False
        if _rule_path_level(rule) != "rw":
            return False
        if rule.tool not in ("*", existing.tool):
            return False
        base = existing.prefix[:-2] if existing.prefix.endswith("/*") else existing.prefix
        return existing.prefix == rule.prefix or _match_token_wildcard(rule.prefix, base)

    def add_rule(self, rule: Rule) -> Rule:
        with self._lock:
            # A new rw path rule replaces ro/rw rules for the same path or subpaths.
            replaced = [r for r in self._rules if self._superseded_by(r, rule)]
            if replaced:
                rule.hits += sum(r.hits for r in replaced)
                rule.recent_hits = _prune_recent_hits(
                    [*rule.recent_hits, *(ts for r in replaced for ts in r.recent_hits)]
                )
                self._rules = [r for r in self._rules if r not in replaced]
                self._rules.insert(0, rule)
                self._save()
                return rule
            def same_target(r: Rule) -> bool:
                return (
                    r.kind == rule.kind
                    and (
                        r.tool == rule.tool
                        or (r.kind == "domain" and r.tool in WEB_TOOLS and rule.tool in WEB_TOOLS)
                        or (r.kind == "command_prefix" and r.tool in SHELL_TOOLS and rule.tool in SHELL_TOOLS)
                    )
                    and r.prefix == rule.prefix
                    and _rule_path_level(r) == _rule_path_level(rule)
                    and _exact_match_key(r.tool, r.arguments) == _exact_match_key(rule.tool, rule.arguments)
                )

            # The same rule with the opposite action is replaced.
            self._rules = [r for r in self._rules if not (same_target(r) and r.action != rule.action)]
            # Avoid duplicate identical rules
            for existing in self._rules:
                if same_target(existing):
                    if rule.hits > 0:
                        existing.hits += rule.hits
                    if rule.recent_hits:
                        existing.recent_hits = _prune_recent_hits([*existing.recent_hits, *rule.recent_hits])
                    if rule.reason.strip():
                        existing.reason = rule.reason.strip()
                    if rule.hits > 0 or rule.recent_hits or rule.reason.strip():
                        self._save()
                    return existing
            self._rules.insert(0, rule)
            self._save()
            return rule

    def record_hit(self, rule_id: str) -> None:
        with self._lock:
            for rule in self._rules:
                if rule.id == rule_id:
                    now_ts = int(time.time())
                    rule.hits += 1
                    rule.recent_hits = _prune_recent_hits([*rule.recent_hits, now_ts], now=now_ts)
                    self._save_hits()
                    return

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules if r.id != rule_id]
            if len(self._rules) != before:
                self._save()
                return True
            return False

    def update_rule(
        self,
        rule_id: str,
        action: str | None = None,
        prefix: str | None = None,
        arguments: dict[str, Any] | None = None,
        mode: str | None = None,
        reason: str | None = None,
    ) -> Rule | None:
        with self._lock:
            for rule in self._rules:
                if rule.id == rule_id:
                    if action in _ACTION_PRIORITY:
                        rule.action = action
                    if isinstance(reason, str):
                        rule.reason = reason.strip()
                    if prefix is not None and rule.kind in {"command_prefix", "path_prefix", "domain"}:
                        rule.prefix = prefix.strip()
                    if mode in {"ro", "rw"} and rule.kind == "path_prefix":
                        rule.mode = mode
                    if arguments is not None and rule.kind == "exact":
                        rule.arguments = arguments
                    self._save()
                    return rule
            return None



SIMPLE_SCRIPT_HINT = "Prefer simple, explicit scripts."


def normalize_review(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        raise ValueError("Review output must be a JSON object")
    explanation = data.get("explanation")
    deny_reason = data.get("deny_reason")
    decision = data.get("decision")
    if (
        decision not in ("accept", "reject")
        or not isinstance(explanation, str)
        or not isinstance(deny_reason, str)
        or (decision == "accept" and (not explanation.strip() or deny_reason.strip()))
        or (decision == "reject" and not deny_reason.strip())
    ):
        raise ValueError("Invalid review output; expected decision, explanation and deny_reason")
    if decision == "accept":
        return {"decision": "approved", "explanation": explanation.strip(), "deny_reason": ""}
    return {
        "decision": "denied",
        "explanation": explanation.strip(),
        "deny_reason": f"{deny_reason.strip()} {SIMPLE_SCRIPT_HINT}",
    }


def run_python_review(review_cmd: list[str], script: str) -> dict[str, str]:
    """Run the reviewer and preserve the script explanation and actionable denial."""
    try:
        proc = subprocess.run(
            review_cmd,
            input=script,
            text=True,
            capture_output=True,
            timeout=130,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise ValueError(
                f"Auto-review exited with {proc.returncode}" + (f": {err}" if err else "")
            )
        return normalize_review(json.loads(proc.stdout))
    except Exception as exc:
        deny_reason = f"Auto-review error: {exc}. Fix the reviewer setup and retry."
    return {
        "decision": "denied",
        "explanation": "",
        "deny_reason": f"{deny_reason} {SIMPLE_SCRIPT_HINT}",
    }


# Agent presets of the New session launcher, an agent CLI with a model:
# name -> (usage provider, runtime, model). The model picks the preset's quota
# groups (groups_for_model); None leaves it to the CLI, which then draws on
# the provider-wide quota. Provider "local" has no quota: its model runs on the
# agent's host, which reports it in "local_models" while its server is up.
AGENT_PRESETS: dict[str, tuple[str, str, str | None]] = {
    "agy-claude": ("agy", "antigravity", "claude-sonnet-5-5-medium"),
    "claude-code": ("claude", "claude", None),
    "codex": ("codex", "codex", None),
    # GitHub Copilot CLI; its model is set in Copilot.
    "copilot": ("copilot", "copilot", None),
    "gemini": ("agy", "antigravity", "gemini-4-hydrogen-medium"),
    # Pi CLI with a small CPU-only model.
    "maple": ("local", "pi", "maple"),
}
# Runtimes of reported sessions (local_sessions.SESSION_RUNTIMES in yolodesk-agent).
SESSION_RUNTIMES = ("codex", "claude", "antigravity", "copilot", "pi")
# Reviewer candidates: review mode -> (CLI, usage provider, model). Models
# match REVIEW_MODELS, CLAUDE_CODE_MODEL, COPILOT_MODEL and OPENROUTER_MODELS in
# yolodesk-agent/review_python.py. agy no longer offers GPT models, so there is no agy GPT reviewer.
REVIEW_CANDIDATES: dict[str, tuple[str, str, str]] = {
    "claude": ("agy", "agy", "claude-sonnet-5-5-medium"),
    "gemini": ("agy", "agy", "gemini-4-hydrogen-low"),
    "claude-code": ("claude-code", "claude", "sonnet"),
    "copilot": ("copilot", "copilot", "auto"),
    "or-gpt": ("pi", "openrouter", "openai/gpt-6.2-sol"),
    "or-claude": ("pi", "openrouter", "anthropic/claude-sonnet-5.6"),
    "or-kimi": ("pi", "openrouter", "~moonshotai/kimi-latest"),
}
# Extra penalty and its reason. Copilot picks its own model, possibly a weak one;
# OpenRouter bills every review instead of using a subscription. Without measured
# usage (not installed, signed out or no API key) they are not used at all.
REVIEW_RESERVES: dict[str, tuple[int, str]] = {
    "copilot": (1, "reserve"),
    "or-gpt": (1, "paid per review"),
    "or-claude": (1, "paid per review"),
    "or-kimi": (1, "paid per review"),
}
# Request runtime -> (CLI, model family when the runtime fixes it).
REVIEW_PRODUCERS: dict[str, tuple[str, str | None]] = {
    "claude-code": ("claude-code", "claude"),
    "codex": ("codex", "gpt"),
    "antigravity": ("agy", None),
    "agy": ("agy", None),
    "copilot": ("copilot", None),
}
# Usage penalties: above 60% is a mild one; above 80% (exhausted included)
# rules a reviewer out unless every candidate is that full.
REVIEW_BUSY_PERCENT, REVIEW_BUSY_PENALTY = 60, 1
REVIEW_FULL_PERCENT, REVIEW_FULL_PENALTY = 80, 100
REVIEW_UNKNOWN_USAGE_PENALTY = 1
# A model the provider's plan does not offer (Claude on free Antigravity) fails.
REVIEW_UNAVAILABLE_PENALTY = 1000
# A re-review prefers another reviewer than the previous one when it costs at
# most this many penalty points more than the best candidate.
REVIEW_SWITCH_TOLERANCE = 1


def model_family(model: str) -> str | None:
    """Model family of a model name such as gemini-4-hydrogen-medium."""
    name = model.lower().rpartition("/")[2]  # OpenRouter: vendor/model
    if "gemini" in name:
        return "gemini"
    if "gpt" in name:
        return "gpt"
    if any(word in name for word in ("claude", "sonnet", "opus", "haiku", "fable")):
        return "claude"
    for family in ("mai", "grok", "kimi"):
        if name.startswith(f"{family}-"):
            return family
    return None


def groups_for_model(groups: list[Any], model: str | None) -> list[dict[str, Any]]:
    """Usage groups a model draws on: provider-wide ("*") ones and those listing
    a model the id names, whole words only; a listed name without a version
    covers every version. Same rule as
    yolodesk-agent/ai_usage.py; a group from an agent too old to list its
    models counts as provider-wide."""
    slug = "-" + re.sub(r"[^a-z0-9]+", "-", (model or "").lower()).strip("-") + "-"
    unversioned = re.sub(r"-\d+(?=-)", "", slug)
    return [
        group for group in groups
        if isinstance(group, dict) and any(
            prefix == "*" or f"-{prefix}-" in slug or f"-{prefix}-" in unversioned
            for prefix in group.get("models", ["*"]) or []
        )
    ]


def quota_groups(data: dict[str, Any] | None, provider: str, model: str | None) -> list[dict[str, Any]]:
    """The usage groups `model` on `provider` draws on; empty when unknown."""
    entry = ((data or {}).get("providers") or {}).get(provider) or {}
    if entry.get("error"):
        return []
    return groups_for_model(entry.get("groups") or [], model)


def quota_used(data: dict[str, Any] | None, provider: str, model: str | None) -> float | None:
    """Fullest window (5h or weekly) of the groups `model` draws on; None when unknown.

    Any window running out blocks the model, so the fullest one counts.
    """
    used = [
        float(window["used_percent"])
        for group in quota_groups(data, provider, model)
        for window in group.get("windows") or []
        if isinstance(window, dict) and isinstance(window.get("used_percent"), (int, float))
    ]
    return max(used) if used else None


def model_offered(data: dict[str, Any] | None, provider: str, model: str | None) -> bool | None:
    """Whether the provider's plan offers `model`; None when unknown.

    A provider that reported quota groups but none covering the model does not
    offer it: free Antigravity lists only its single Gemini model, so Claude on
    agy fails there.
    """
    entry = ((data or {}).get("providers") or {}).get(provider) or {}
    groups = entry.get("groups") or []
    if not model or entry.get("error") or not groups:
        return None
    return bool(groups_for_model(groups, model))


def provider_available(data: dict[str, Any] | None, provider: str) -> bool:
    """Whether `provider` is usable: reported without an error such as "Not logged in".

    True until usage is reported. Same rule as agentPresetAvailable() in the UI.
    """
    providers = (data or {}).get("providers")
    if not providers:
        return True
    entry = providers.get(provider)
    return bool(entry and not entry.get("error"))


def quota_ahead_of_weekly_pace(data: dict[str, Any] | None, provider: str, model: str | None) -> bool:
    """Whether a weekly window `model` draws on is used faster than time passes.

    A plan with only a weekly limit (free Antigravity) has no 5h window to
    smooth usage, so running ahead of pace there is what leaves it empty for days.
    """
    return any(
        window.get("duration_s") == 7 * 24 * 3600
        and isinstance(window.get("used_percent"), (int, float))
        and isinstance(window.get("expected_percent"), (int, float))
        and window["used_percent"] > window["expected_percent"]
        for group in quota_groups(data, provider, model)
        for window in group.get("windows") or []
        if isinstance(window, dict)
    )


def review_penalties(
    runtime: str, model: str | None, data: dict[str, Any] | None,
) -> dict[str, tuple[int, list[str]]]:
    """Penalty and its reasons for every reviewer candidate.

    +1 for the CLI that produced the code, +1 for its model family, +1 above
    60% usage or ahead of weekly pace and a prohibitive +100 above 80%;
    unknown usage counts +1, a model the plan does not offer +1000. Reserve and
    paid reviewers cost +1 more, and +1000 when their usage is unknown.
    """
    producer_cli, family = REVIEW_PRODUCERS.get(runtime, (runtime, None))
    if model:
        family = model_family(model) or family
    penalties = {}
    for agent, (cli, provider, candidate_model) in REVIEW_CANDIDATES.items():
        score, why = 0, []
        if cli == producer_cli:
            score, why = score + 1, why + ["same CLI"]
        if family is not None and model_family(candidate_model) == family:
            score, why = score + 1, why + ["same model family"]
        if agent in REVIEW_RESERVES:
            penalty, reason = REVIEW_RESERVES[agent]
            score, why = score + penalty, why + [reason]
        used = quota_used(data, provider, candidate_model)
        if model_offered(data, provider, candidate_model) is False:
            score, why = score + REVIEW_UNAVAILABLE_PENALTY, why + ["not on plan"]
        elif used is None and agent in REVIEW_RESERVES:
            score, why = score + REVIEW_UNAVAILABLE_PENALTY, why + ["usage unknown"]
        elif used is None:
            score, why = score + REVIEW_UNKNOWN_USAGE_PENALTY, why + ["usage unknown"]
        else:
            ahead = quota_ahead_of_weekly_pace(data, provider, candidate_model)
            if used > REVIEW_BUSY_PERCENT or ahead:
                score += REVIEW_BUSY_PENALTY
            if ahead:
                why.append("ahead of weekly pace")
            if used > REVIEW_FULL_PERCENT:
                score += REVIEW_FULL_PENALTY
            why.append(f"{used:g}% used")
        penalties[agent] = (score, why)
    return penalties


def choose_review_agent(
    runtime: str, data: dict[str, Any] | None, model: str | None = None,
    *, previous: list[str] | None = None, choice: Any = random.choice,
) -> tuple[str, str]:
    """Pick a random reviewer among the candidates with the lowest penalty.

    Candidates whose provider is unavailable (signed out, say) are left out,
    unless that leaves none.

    On a re-review, `previous` lists the earlier reviewers, oldest first. They
    are skipped when another candidate costs at most REVIEW_SWITCH_TOLERANCE
    more than the best one; if none does, the oldest ones become eligible
    again first, so the most recent reviewer is avoided longest.
    """
    all_penalties = review_penalties(runtime, model, data)
    penalties = {
        name: entry for name, entry in all_penalties.items()
        if provider_available(data, REVIEW_CANDIDATES[name][1])
    } or all_penalties
    # OpenRouter is optional, so its absence is not worth a note.
    skipped = [
        name for name in all_penalties
        if name not in penalties and REVIEW_CANDIDATES[name][1] != "openrouter"
    ]
    best = min(score for score, _ in penalties.values())
    previous = [name for name in previous or [] if name in penalties]
    pool = penalties
    for start in range(len(previous)):
        avoided = set(previous[start:])
        others = {
            name: entry for name, entry in penalties.items()
            if name not in avoided and entry[0] <= best + REVIEW_SWITCH_TOLERANCE
        }
        if others:
            pool = others
            break
    pool_best = min(score for score, _ in pool.values())
    agent = choice(sorted(name for name, (score, _) in pool.items() if score == pool_best))
    summary = "; ".join(
        f"{name} {score} ({', '.join(why)})" for name, (score, why) in penalties.items()
    )
    note = f" Unavailable: {', '.join(skipped)}." if skipped else ""
    note += f" Previous reviewers: {', '.join(previous)}." if previous else ""
    return agent, f"Code by {runtime or 'unknown runtime'} ({model or 'model unknown'}). Penalties: {summary}.{note}"


def review_history(review: Any) -> list[str]:
    """Every agent that has reviewed a script so far, oldest first."""
    if not isinstance(review, dict):
        return []
    history = [name for name in review.get("previous_agents") or [] if isinstance(name, str)]
    if isinstance(review.get("agent"), str):
        history.append(review["agent"])
    return history


def normalize_project_name(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("Project name must be a string.")
    name = raw.strip()
    if not name:
        raise ValueError("Project name is required.")
    if len(name) > 240:
        raise ValueError("Project name is too long.")
    return name


PROJECT_COLOR_COUNT = 10
# Marks an update argument that was not given, where None has a meaning of its own.
_UNSET: Any = object()


def normalize_project_color(raw: Any) -> int | None:
    """A palette index chosen by the user, or None for a project shown without a color."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw < PROJECT_COLOR_COUNT:
        raise ValueError(f"Project color must be an integer from 0 to {PROJECT_COLOR_COUNT - 1} or null.")
    return raw


def normalize_project_directories(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("Project directories must be a list.")
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("Each project directory must be a string.")
        path = item.strip()
        if not path:
            continue
        if len(path) > 4096:
            raise ValueError("Project directory path is too long.")
        if len(path) > 1:
            path = path.rstrip("/") or "/"
        if path not in seen:
            seen.add(path)
            result.append(path)
    result.sort(key=lambda path: (path.casefold(), path))
    return result


def normalize_agent_hostname(
    value: Any, *, default: str | None = DEFAULT_AGENT_HOSTNAME,
) -> str | None:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError("Invalid hostname")
    trimmed = value.strip()
    if not trimmed:
        return default
    if not re.fullmatch(HOSTNAME_PATTERN, trimmed):
        raise ValueError("Invalid hostname")
    return trimmed


@dataclass
class Project:
    id: str
    name: str
    directories: list[str] = field(default_factory=list)
    color: int | None = None
    hostname: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "directories": list(self.directories),
            "color": self.color,
            "hostname": self.hostname,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Project":
        name = normalize_project_name(data.get("name"))
        directories = normalize_project_directories(data.get("directories"))
        try:
            color = normalize_project_color(data.get("color"))
        except ValueError:
            color = None
        try:
            hostname = normalize_agent_hostname(data.get("hostname"), default=None)
        except ValueError:
            hostname = None
        created_at = str(data.get("created_at") or utc_now_iso())
        updated_at = str(data.get("updated_at") or created_at)
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            name=name,
            directories=directories,
            color=color,
            hostname=hostname,
            created_at=created_at,
            updated_at=updated_at,
        )


class ProjectStore:
    """Thread-safe JSON-backed project store."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._projects: list[Project] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._projects = []
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._projects = []
            return
        if not isinstance(data, list):
            self._projects = []
            return
        loaded: list[Project] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                loaded.append(Project.from_dict(item))
            except ValueError:
                continue
        self._projects = loaded

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([p.to_dict() for p in self._projects], indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def list_projects(self) -> list[dict[str, Any]]:
        with self._lock:
            return [p.to_dict() for p in self._projects]

    def hostname_for_project_name(self, name: Any) -> str | None:
        if not isinstance(name, str):
            return None
        key = name.strip().casefold()
        if not key:
            return None
        with self._lock:
            for project in self._projects:
                if project.name.strip().casefold() == key:
                    return project.hostname
        return None

    def add_project(
        self, name: Any, directories: Any = None, color: Any = None, hostname: Any = None,
    ) -> Project:
        """New projects need a color; only older ones may have none."""
        if normalize_project_color(color) is None:
            raise ValueError("Project color is required.")
        now = utc_now_iso()
        project = Project(
            id=uuid.uuid4().hex[:12],
            name=normalize_project_name(name),
            directories=normalize_project_directories(directories),
            color=normalize_project_color(color),
            hostname=normalize_agent_hostname(hostname, default=None),
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            self._projects.append(project)
            self._save()
        return project

    def update_project(
        self, project_id: str, name: Any = None, directories: Any = None,
        color: Any = _UNSET, hostname: Any = _UNSET,
    ) -> Project | None:
        """Change the given fields. An omitted color is kept, but no save may leave the
        project without one, so an older colorless project must get a color to be saved."""
        new_name = None if name is None else normalize_project_name(name)
        new_dirs = None if directories is None else normalize_project_directories(directories)
        new_color = None if color is _UNSET else normalize_project_color(color)
        new_hostname = None if hostname is _UNSET else normalize_agent_hostname(hostname, default=None)
        with self._lock:
            for project in self._projects:
                if project.id != project_id:
                    continue
                resulting_color = project.color if color is _UNSET else new_color
                if resulting_color is None:
                    raise ValueError("Project color is required.")
                if new_name is not None:
                    project.name = new_name
                if new_dirs is not None:
                    project.directories = new_dirs
                if hostname is not _UNSET:
                    project.hostname = new_hostname
                project.color = resulting_color
                project.updated_at = utc_now_iso()
                self._save()
                return project
        return None

    def delete_project(self, project_id: str) -> bool:
        with self._lock:
            before = len(self._projects)
            self._projects = [p for p in self._projects if p.id != project_id]
            if len(self._projects) == before:
                return False
            self._save()
            return True


DEFAULT_OPENROUTER_PRESETS = {"or-kimi": "~moonshotai/kimi-latest"}
DEFAULT_OPENROUTER_WEEKLY_BUDGET_USD = 10.0


def normalize_openrouter_preset(name: Any, model: Any) -> tuple[str, str]:
    """A preset's name, always or-..., and its OpenRouter model ID."""
    if not isinstance(name, str) or not isinstance(model, str):
        raise ValueError("A preset needs a name and a model.")
    name = "or-" + name.strip().lower().removeprefix("or-")
    if not re.fullmatch(r"or-[a-z0-9][a-z0-9._-]{0,36}", name):
        raise ValueError("Preset names use letters, digits, dots, dashes and underscores, such as or-kimi.")
    model = model.strip().removeprefix("openrouter/")
    if len(model) > 100 or not re.fullmatch(OPENROUTER_MODEL_PATTERN, model):
        raise ValueError("Enter an OpenRouter model ID, such as ~moonshotai/kimi-latest.")
    return name, model


def normalize_weekly_budget(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0 < raw <= 100_000:
        raise ValueError("The weekly budget must be an amount in USD above 0.")
    return round(float(raw), 2)


class OpenRouterStore:
    """Agent presets on OpenRouter models and the weekly budget their usage is shown against."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._presets = dict(DEFAULT_OPENROUTER_PRESETS)
        self._budget = DEFAULT_OPENROUTER_WEEKLY_BUDGET_USD
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("presets"), dict):
            self._presets = {}
            for name, model in data["presets"].items():
                try:
                    name, model = normalize_openrouter_preset(name, model)
                except ValueError:
                    continue
                self._presets[name] = model
        try:
            self._budget = normalize_weekly_budget(data.get("weekly_budget_usd"))
        except ValueError:
            pass

    def _save(self, presets: dict[str, str], budget: float) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"presets": presets, "weekly_budget_usd": budget}, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self._presets, self._budget = presets, budget

    def presets(self) -> dict[str, str]:
        with self._lock:
            return dict(self._presets)

    def weekly_budget(self) -> float:
        with self._lock:
            return self._budget

    def set_weekly_budget(self, budget: Any) -> None:
        budget = normalize_weekly_budget(budget)
        with self._lock:
            self._save(self._presets, budget)

    def save_preset(self, name: Any, model: Any, previous: Any = None) -> str:
        """Add a preset, or change the one named `previous`, keeping its place."""
        name, model = normalize_openrouter_preset(name, model)
        with self._lock:
            if previous is not None and previous not in self._presets:
                raise ValueError("This preset no longer exists.")
            if name != previous and name in self._presets:
                raise ValueError(f"There already is a preset named {name}.")
            if previous is None:
                presets = {**self._presets, name: model}
            else:
                presets = {name if key == previous else key: model if key == previous else value
                           for key, value in self._presets.items()}
            self._save(presets, self._budget)
        return name

    def delete_preset(self, name: str) -> bool:
        with self._lock:
            if name not in self._presets:
                return False
            self._save({key: value for key, value in self._presets.items() if key != name}, self._budget)
            return True


class ApprovalHub:
    """In-memory AAP request queue with long-polling and SSE notifications."""

    def __init__(
        self, rules: RuleStore, history_limit: int = 500, *, remote_review: bool = False,
    ) -> None:
        self.rules = rules
        self.projects = ProjectStore(self.rules.path.with_name("projects.json"))
        self.openrouter = OpenRouterStore(self.rules.path.with_name("openrouter.json"))
        self.remote_review = remote_review
        # `--agent <name>` is appended per review by choose_review_agent().
        self.review_cmd: list[str] = [
            sys.executable,
            str(Path(__file__).resolve().parent.parent / "yolodesk-agent" / "review_python.py"),
        ]
        self.usage: UsageCache | None = None
        self._cond = threading.Condition()
        self._requests: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, tuple[str, str]] = {}  # key -> (payload_hash, req_id)
        self._consume_keys: dict[str, str] = {}  # req_id -> Idempotency-Key that consumed it
        # Decisions on `ypaste put` scripts, kept for 12h or until a restart.
        self._scripts: dict[str, dict[str, Any]] = {}  # accepted, by ID
        self._rejected_scripts: dict[tuple[str, str], tuple[float, str]] = {}  # (ID, cwd) -> (until, reason)
        self._history: deque[str] = deque(maxlen=history_limit)
        self._subscribers: set[queue.Queue[str]] = set()
        self._queue_path = self.rules.path.with_name("queue.json")
        # Every decision is appended here (one JSON record per line), so the
        # History tab survives restarts and wait times can be analysed later.
        self._history_path = self.rules.path.with_name("history.jsonl")
        self._load_history()
        self._load_queue()

    def _load_history(self) -> None:
        """Restore the most recent decided records from history.jsonl."""
        if not self._history_path.exists():
            return
        latest: dict[str, dict[str, Any]] = {}
        try:
            with self._history_path.open(encoding="utf-8") as f:
                # A request can be logged more than once (e.g. expired, then
                # decided); the last line for an id wins.
                for line in deque(f, maxlen=(self._history.maxlen or 100) * 5):
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and item.get("id"):
                        latest.pop(item["id"], None)
                        latest[item["id"]] = item
        except OSError:
            return
        for item in latest.values():  # oldest first, so the newest ends up in front
            item.pop("logged_at", None)
            item["in_queue"] = False
            self._requests[item["id"]] = item
            self._history.appendleft(item["id"])

    def _add_history(self, req_id: str) -> None:
        """Move req_id to the front of the history and append it to the log."""
        if req_id in self._history:
            self._history.remove(req_id)
        self._history.appendleft(req_id)
        record = self._requests.get(req_id)
        if record is None:
            return
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({**self._public_view(record), "logged_at": utc_now_iso()}, ensure_ascii=False)
            with self._history_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _load_queue(self) -> None:
        if not self._queue_path.exists():
            return
        try:
            items = json.loads(self._queue_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            for target in [item, *(item.get("subcommands") or [])]:
                if (target.get("python_script") is not None and not target.get("script_id")
                        and not is_reviewable_python_script(target["python_script"])):
                    target["python_script"] = None
                    target.pop("review", None)
                    target.pop("_review_job", None)
                elif self.remote_review and (target.get("review") or {}).get("status") == "running":
                    if "_review_job" not in target:
                        self._finish_review(item, target, {"status": "error", "summary": "Review interrupted. Retry review."})
            item.setdefault("in_queue", True)
            item.setdefault("deadline_ts", time.monotonic() + parse_timeout_seconds(item.get("timeout")))
            self._requests[item["id"]] = item

    def _save_queue(self, *, required: bool = False) -> None:
        try:
            self._queue_path.parent.mkdir(parents=True, exist_ok=True)
            queued = [
                {key: value for key, value in r.items() if key != "deadline_ts"}
                for r in self._requests.values() if r.get("in_queue")
            ]
            tmp = self._queue_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(queued, indent=2), encoding="utf-8")
            tmp.replace(self._queue_path)
        except OSError:
            if required:
                raise

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._cond:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._cond:
            self._subscribers.discard(q)

    def _notify_ui(self, event: str = "update") -> None:
        dead: list[queue.Queue[str]] = []
        for q in self._subscribers:
            try:
                q.put_nowait(event)
            except queue.Full:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def create_request(
        self, payload: dict[str, Any], idempotency_key: str
    ) -> tuple[dict[str, Any], int]:
        received_at = time.time()
        canonical = json.dumps(payload, sort_keys=True)
        raw_tool = str(payload.get("tool") or "")
        arguments = payload.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        tool = request_tool(raw_tool, arguments)
        context = payload.get("context")
        if not isinstance(context, dict):
            context = {}
        timeout_sec = parse_timeout_seconds(payload.get("timeout"))
        project, agent_preset = self._request_session(context)

        with self._cond:
            if idempotency_key in self._idempotency:
                prev_payload, prev_id = self._idempotency[idempotency_key]
                if prev_payload != canonical:
                    raise ValueError("idempotency_conflict")
                return dict(self._requests[prev_id]), HTTPStatus.OK

            req_id = str(uuid.uuid4())
            now = utc_now_iso()
            # Only shell tools carry shell commands; other tools may use a
            # `command` key for something else (Codex apply_patch puts the
            # patch text there), which must not go through the shell parser.
            has_cmd = tool in SHELL_TOOLS and ("command" in arguments or "CommandLine" in arguments)
            cmd_str = str(arguments.get("command") or arguments.get("CommandLine") or "") if has_cmd else ""
            shell_parts: list[ShellCommand] = []
            shell_error = ""
            if has_cmd:
                try:
                    shell_parts = parse_shell_command(cmd_str)
                except UnsupportedShell as exc:
                    shell_error = str(exc)
            sub_cmds = [part.text for part in shell_parts]
            directories = part_directories(shell_parts, context.get("cwd"))
            wait_id = (
                shell_parts[0].words[2]
                if len(shell_parts) == 1 and len(shell_parts[0].words) == 3
                and shell_parts[0].words[:2] == ["ypaste", "wait"] else None
            )
            # A web search with no resolved domain, or a webrun page given by
            # result reference instead of URL, reaches a domain the rules cannot
            # check; it is denied ahead of every rule. Subagents are never
            # allowed, whatever the rules say.
            pre_deny = (
                (SUBAGENT_REASON if tool == "subagent" else "")
                or shell_error
                or temp_script_error(shell_parts, directories)
                or self._ypaste_error(shell_parts)
                or web_domain_error(tool, arguments)
            )
            # Per part: the accepted script it runs in a way that needs its own review.
            script_calls = [] if pre_deny else [
                self._script_call(part, here) for part, here in zip(shell_parts, directories)
            ]
            waiting_script: str | None = None

            subcommands: list[dict[str, Any]] = []
            ask_rule_id: str | None = None  # the "ask" rule that queued this call
            if pre_deny:
                status = "denied"
                decision = {"status": status, "decided_at": now, "reason": pre_deny}
            elif wait_id is not None:
                status, reason = self._script_wait_status(wait_id)
                decision = None if status == "pending" else {"status": status, "decided_at": now, "reason": reason}
                waiting_script = wait_id if status == "pending" else None
            elif len(sub_cmds) > 1:
                all_approved = True
                any_denied: Rule | None = None
                allow_labels: set[str] = set()
                for idx, sc in enumerate(sub_cmds):
                    sc_rule = self.rules.match(tool, {"command": sc})
                    sc_ask_id = None
                    if sc_rule is not None and sc_rule.action not in {"allow", "deny"}:
                        sc_rule, sc_ask_id = None, sc_rule.id
                    script_call = script_calls[idx]
                    if (sc_rule is not None and sc_rule.action == "allow"
                            and script_call and script_call["script_moved"]):
                        sc_rule = None
                    sc_tokens, sc_prefixes = command_tokens_and_prefixes(sc)
                    if sc_rule is not None and sc_rule.action == "allow":
                        allow_labels.add(rule_label(sc_rule))
                        sc_status = "approved"
                    elif sc_rule is not None and sc_rule.action == "deny":
                        sc_status = "denied"
                        any_denied = any_denied or sc_rule
                        all_approved = False
                    else:
                        sc_status = "pending"
                        all_approved = False
                    subcommands.append(
                        {
                            "index": idx,
                            "command": sc,
                            "operator_after": shell_parts[idx].operator_after,
                            "status": sc_status,
                            "command_tokens": sc_tokens,
                            "command_prefixes": sc_prefixes,
                            "python_script": extract_reviewable_python_script(sc),
                            "review": None,
                            "rule_id": sc_rule.id if sc_rule else None,
                            "ask_rule_id": sc_ask_id,
                            "labels": [rule_label(sc_rule)] if sc_rule else [],
                            "one_time": runs_unpinned_code(shell_parts[idx], directories[idx]),
                            **(script_call or {}),
                        }
                    )
                if any_denied is not None:
                    status = "denied"
                    decision = {
                        "status": "denied",
                        "decided_at": now,
                        "reason": rule_decision_reason(any_denied),
                        "rule_id": any_denied.id,
                        "labels": [rule_label(any_denied)],
                    }
                elif all_approved:
                    status = "approved"
                    decision = {
                        "status": "approved",
                        "decided_at": now,
                        "reason": "All subcommands matched allow rules",
                        "rule_ids": [sc["rule_id"] for sc in subcommands if sc.get("rule_id")],
                        "labels": merge_labels(allow_labels),
                    }
                else:
                    status = "pending"
                    decision = None
            else:
                matched = self.rules.match(tool, arguments)
                if (matched is not None and matched.action == "allow"
                        and script_calls and script_calls[0] and script_calls[0]["script_moved"]):
                    matched = None
                status = "pending"
                decision = None
                if matched is not None and matched.action not in {"allow", "deny"}:
                    ask_rule_id = matched.id
                elif matched is not None:
                    status = "approved" if matched.action == "allow" else "denied"
                    decision = {
                        "status": status,
                        "decided_at": now,
                        "reason": rule_decision_reason(matched),
                        "rule_id": matched.id,
                        "labels": [rule_label(matched)],
                    }
                elif is_session_metadata_file_access(tool, arguments):
                    status = "approved"
                    decision = {
                        "status": "approved",
                        "decided_at": now,
                        "reason": SESSION_METADATA_FILE_REASON,
                    }

            path_val = _extract_path_arg(arguments)
            path_mode: str | None = None
            if has_cmd:
                cmd_tokens, cmd_prefixes = command_tokens_and_prefixes(cmd_str)
            elif isinstance(path_val, str) and path_val.strip():
                segs = _split_word_segments(path_val.strip())
                cmd_tokens = segs
                cmd_prefixes = []
                acc = ""
                for seg in segs:
                    acc += seg
                    cmd_prefixes.append(acc + "*" if acc.endswith("/") else acc + "/*")
                path_mode = _path_tool_level(tool) or "ro"
            else:
                cmd_tokens, cmd_prefixes = [], []
            web_domains, web_unresolved = extract_web_domains(tool, arguments)
            record: dict[str, Any] = {
                "id": req_id,
                "tool": tool,
                "raw_tool": raw_tool,
                "server": payload.get("server") or "",
                "arguments": arguments,
                "agent_reasoning": payload.get("agent_reasoning") or "",
                "timeout": payload.get("timeout") or "604800s",
                "deadline_ts": time.monotonic() + timeout_sec,
                "context": context,
                "status": status,
                "created_at": now,
                "decision": decision,
                "ask_rule_id": ask_rule_id,
                "consumption": None,
                "suggested_prefixes": suggest_command_prefixes(cmd_str) if cmd_str else [],
                "command_tokens": cmd_tokens,
                "command_prefixes": cmd_prefixes,
                "subcommands": subcommands,
                "python_script": extract_reviewable_python_script(cmd_str) if (has_cmd and not subcommands) else None,
                "path_mode": path_mode,
                "domains": web_domains,
                "domains_unresolved": web_unresolved and tool in WEB_TOOLS,
                "review": None,
                "in_queue": status == "pending",
            }
            if waiting_script is not None:
                record["waiting_script"] = waiting_script
            if len(shell_parts) == 1:
                record["one_time"] = runs_unpinned_code(shell_parts[0], directories[0])
                if script_calls and script_calls[0]:
                    record.update(script_calls[0])
            if project:
                record["project"] = project
            if agent_preset:
                record["agent_preset"] = agent_preset
            python_targets = [
                target for target in [record, *subcommands]
                if target.get("python_script") is not None and target["status"] == "pending"
            ]
            if status == "pending" and python_targets:
                self._hide_during_review(record, received_at)
            self._requests[req_id] = record
            self._idempotency[idempotency_key] = (canonical, req_id)
            if status == "pending":
                if subcommands:
                    for sc in subcommands:
                        if sc["status"] == "pending" and sc.get("python_script") is not None:
                            self.review_request(req_id, sub_index=sc["index"])
                elif record["python_script"] is not None:
                    self.review_request(req_id)
            if status in TERMINAL_STATUSES:
                self._add_history(req_id)
            else:
                self._save_queue()
            self._cond.notify_all()
            self._notify_ui()
            return self._public_view(record), HTTPStatus.CREATED

    def _hide_during_review(self, record: dict[str, Any], received_at: float) -> None:
        record["ui_visible_after"] = received_at + REVIEW_HIDE_SECONDS
        reveal = threading.Timer(
            max(0.0, record["ui_visible_after"] - time.time()),
            lambda: self._reveal_request(record["id"]),
        )
        reveal.daemon = True
        reveal.start()

    def _accepted_script(self, script_id: str) -> dict[str, Any] | None:
        script = self._scripts.get(script_id)
        if script is not None and time.time() >= script["until"]:
            del self._scripts[script_id]
            return None
        return script

    def _ypaste_error(self, parts: list[ShellCommand]) -> str:
        """Why a command may not run the submitted scripts it names, or ""."""
        ids = [word.script_id for part in parts for word in part.words if isinstance(word, YpasteWord)]
        return YPASTE_UNKNOWN_REASON if any(self._accepted_script(i) is None for i in ids) else ""

    def _script_call(self, part: ShellCommand, here: str | None) -> dict[str, Any] | None:
        """Review fields for `python3 -I <(ypaste get ID) ARG...`. The accepted
        script was reviewed without arguments, for the directories in "cwds"."""
        words = part.words
        if len(words) < 3 or words[:2] != ["python3", "-I"] or not isinstance(words[2], YpasteWord):
            return None
        script = self._scripts[words[2].script_id]
        return {
            "python_script": script["code"],
            "script_id": script["id"],
            "script_args": [str(word) for word in words[3:]],
            "script_cwd": here or "",
            "script_moved": here not in script["cwds"],
        }

    def _pending_script(self, script_id: str, cwd: str | None = None) -> dict[str, Any] | None:
        for record in self._requests.values():
            if record["tool"] == YPASTE_TOOL and record.get("script_id") == script_id:
                self._check_expiry(record)
                if record["status"] == "pending" and cwd in (None, record["context"]["cwd"]):
                    return record
        return None

    def _rejected_script(self, script_id: str, cwd: str | None = None) -> str | None:
        now = time.time()
        self._rejected_scripts = {k: v for k, v in self._rejected_scripts.items() if v[0] > now}
        return next((reason for (rejected_id, rejected_cwd), (_, reason) in self._rejected_scripts.items()
                     if rejected_id == script_id and cwd in (None, rejected_cwd)), None)

    def _script_wait_status(self, script_id: str) -> tuple[str, str]:
        """Status and reason of a `ypaste wait ID` call, which itself does nothing:
        its approval is held until the script is decided."""
        if self._pending_script(script_id) is not None:
            return "pending", ""
        if self._accepted_script(script_id) is not None:
            return "approved", "The script is accepted"
        return "denied", self._rejected_script(script_id) or YPASTE_UNKNOWN_REASON

    def _script_status(self, script_id: str, cwd: str) -> dict[str, Any]:
        script = self._accepted_script(script_id)
        if script is not None and cwd in script["cwds"]:
            return {"id": script_id, "status": "accepted"}
        if self._pending_script(script_id, cwd) is not None:
            return {"id": script_id, "status": "pending"}
        reason = self._rejected_script(script_id, cwd)
        if reason is not None:
            return {"id": script_id, "status": "rejected", "reason": reason}
        return {"id": script_id, "status": "unknown"}

    def script_status(self, script_id: Any, cwd: Any, wait: Any = 0) -> dict[str, Any]:
        """Decision on a submitted script, waiting up to `wait` seconds for it."""
        if not isinstance(script_id, str) or not isinstance(cwd, str) or type(wait) not in (int, float):
            raise ValueError("Invalid script status request")
        cwd = os.path.normpath(cwd)
        until = time.monotonic() + max(0.0, min(wait, REVIEW_POLL_SECONDS))
        with self._cond:
            while True:
                status = self._script_status(script_id, cwd)
                left = until - time.monotonic()
                if status["status"] != "pending" or left <= 0:
                    return status
                self._cond.wait(left)

    def fetch_script(self, script_id: Any) -> str | None:
        """Code of an accepted script."""
        with self._cond:
            script = self._accepted_script(script_id) if isinstance(script_id, str) else None
            if script is None:
                return None
            script["runs"] += 1
            self._notify_ui()
            return script["code"]

    def revoke_script(self, script_id: str) -> bool:
        with self._cond:
            if self._scripts.pop(script_id, None) is None:
                return False
            self._notify_ui()
            return True

    def submit_script(self, code: Any, cwd: Any, path: Any, hostname: str | None = None) -> dict[str, Any]:
        """Queue a `ypaste put` script for review and a decision. Never consults
        the rules: a rule cannot see the code."""
        if not isinstance(code, str) or not code.strip():
            raise ValueError("The script is empty")
        encoded = code.encode("utf-8")
        if len(encoded) > SCRIPT_MAX_BYTES or "\0" in code:
            raise ValueError(f"The script must be text of at most {SCRIPT_MAX_BYTES} bytes")
        if not isinstance(cwd, str) or not cwd.startswith("/") or len(cwd) > 4096:
            raise ValueError("Invalid working directory")
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise ValueError("Invalid path")
        cwd = os.path.normpath(cwd)
        script_id = sha256(encoded).hexdigest()
        with self._cond:
            status = self._script_status(script_id, cwd)
            if status["status"] != "unknown":
                return status
            if sum(r["tool"] == YPASTE_TOOL and r["status"] == "pending"
                   for r in self._requests.values()) >= SCRIPT_MAX_PENDING:
                raise ValueError("Too many scripts are waiting for a decision")
            context = {"cwd": cwd}
            if hostname and hostname.startswith("vm:"):
                context["source_host"] = hostname
            command = f"ypaste put {shlex.quote(path)}"
            record: dict[str, Any] = {
                "id": str(uuid.uuid4()),
                "tool": YPASTE_TOOL,
                "raw_tool": YPASTE_TOOL,
                "server": "",
                "arguments": {"command": command},
                "agent_reasoning": "",
                "timeout": f"{SCRIPT_TTL_SECONDS}s",
                "deadline_ts": time.monotonic() + SCRIPT_TTL_SECONDS,
                "context": context,
                "status": "pending",
                "created_at": utc_now_iso(),
                "decision": None,
                "ask_rule_id": None,
                "consumption": None,
                "suggested_prefixes": [],
                "command_tokens": [],
                "command_prefixes": [],
                "subcommands": [],
                "python_script": code,
                "script_id": script_id,
                "path_mode": None,
                "domains": [],
                "domains_unresolved": False,
                "review": None,
                "in_queue": True,
            }
            self._hide_during_review(record, time.time())
            self._requests[record["id"]] = record
            self.review_request(record["id"])
            self._save_queue()
            self._notify_ui()
            return {"id": script_id, "status": "pending"}

    def _script_decided(self, record: dict[str, Any]) -> None:
        """Remember the decision on a submitted script and end the calls waiting for it."""
        if record["tool"] != YPASTE_TOOL or record["status"] == "pending":
            return
        script_id, cwd = record["script_id"], record["context"]["cwd"]
        reason = record["decision"]["reason"]
        until = time.time() + SCRIPT_TTL_SECONDS
        if record["status"] == "approved":
            script = self._accepted_script(script_id) or {
                "id": script_id, "code": record["python_script"], "cwds": [], "runs": 0,
                "name": shlex.split(record["arguments"]["command"])[-1], "created_at": utc_now_iso(),
            }
            script.update(until=until, expires_at=utc_after_iso(SCRIPT_TTL_SECONDS),
                          cwds=sorted({*script["cwds"], cwd}))
            self._scripts[script_id] = script
            self._rejected_scripts.pop((script_id, cwd), None)
        elif record["status"] == "denied":
            self._rejected_scripts[script_id, cwd] = (until, reason)
        for other in self._requests.values():
            if other.get("waiting_script") == script_id and other["status"] == "pending":
                approved = record["status"] == "approved"
                other["status"] = "approved" if approved else "denied"
                other["in_queue"] = False
                other["decision"] = {
                    "status": other["status"], "decided_at": utc_now_iso(),
                    "reason": "The script is accepted" if approved else reason,
                }
                self._add_history(other["id"])

    def _reveal_request(self, req_id: str) -> None:
        with self._cond:
            record = self._requests.get(req_id)
            if record is not None and record.get("in_queue"):
                self._notify_ui()

    def _check_expiry(self, record: dict[str, Any]) -> None:
        if record["status"] == "pending" and time.monotonic() >= record["deadline_ts"]:
            record["status"] = "expired"
            record["decision"] = {
                "status": "expired",
                "decided_at": utc_now_iso(),
                "reason": "Approval request timed out",
            }
            self._script_decided(record)
            self._add_history(record["id"])
            self._save_queue()
            self._cond.notify_all()
            self._notify_ui()

    @staticmethod
    def _public_view(record: dict[str, Any]) -> dict[str, Any]:
        view = {k: v for k, v in record.items() if k not in {"deadline_ts", "_review_job"}}
        if "subcommands" in view:
            view["subcommands"] = [
                {k: v for k, v in sub.items() if k != "_review_job"}
                for sub in view["subcommands"]
            ]
        return view

    def get_request(self, req_id: str, wait_sec: float = 0.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, min(wait_sec, 30.0))
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            self._check_expiry(record)
            while record["status"] == "pending" and time.monotonic() < deadline:
                remaining = min(deadline - time.monotonic(), max(0.1, record["deadline_ts"] - time.monotonic()))
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                self._check_expiry(record)
            return self._public_view(record)

    def _rule_for_decision(
        self,
        record: dict[str, Any],
        target_sub: dict[str, Any] | None,
        action: str,
        allow_always: str | None,
        prefix: str,
        reason: str = "",
    ) -> Rule | None:
        """The rule a UI decision creates: whole tool, domain, prefix, or
        (allow only) this exact call for 12h."""
        tool = record["tool"]
        args = {"command": target_sub["command"]} if target_sub is not None else record["arguments"]
        base = {
            "id": str(uuid.uuid4()),
            "tool": tool,
            "action": action,
            "hits": 1,
            "recent_hits": [int(time.time())],
            "reason": reason,
        }
        if allow_always == "tool":
            return Rule(kind="tool", **base)
        if allow_always == "domain":
            chosen = prefix.strip() or next(iter(record.get("domains") or []), "")
            return Rule(kind="domain", prefix=chosen, **{**base, "tool": "*"}) if chosen else None
        if allow_always == "prefix":
            chosen = prefix.strip() or (
                record["suggested_prefixes"][0] if record["suggested_prefixes"] else ""
            )
            if not chosen:
                return None
            if "command" in args or "CommandLine" in args:
                return Rule(kind="command_prefix", prefix=chosen, **base)
            # A deny path rule blocks reads and writes alike.
            mode = "rw" if action == "deny" else (_path_tool_level(tool) or "ro")
            return Rule(kind="path_prefix", prefix=chosen, mode=mode, **{**base, "tool": "*"})
        if action != "allow":
            return None
        # Plain Approve remembers this exact call with a 12h TTL
        return Rule(kind="exact", arguments=args, expires_at=utc_after_iso(12 * 3600), **base)

    def _apply_new_rule(
        self, rule: Rule, record: dict[str, Any], target_sub: dict[str, Any] | None
    ) -> None:
        """Decide other pending requests (and steps) that the new rule now
        governs, i.e. where it is the rule RuleStore.match picks."""

        def governs(tool: str, arguments: dict[str, Any]) -> bool:
            winner = self.rules.match(tool, arguments, record_hit=False)
            return winner is not None and winner.id == rule.id

        status = "approved" if rule.action == "allow" else "denied"
        for other in self._requests.values():
            if other["status"] != "pending":
                continue
            if other["tool"] == YPASTE_TOOL or other.get("waiting_script"):
                continue  # only a decision on the script itself ends these
            if status == "denied" and other is record:
                continue  # decide_request denies it itself
            other_subs = other.get("subcommands") or []
            if other_subs:
                hit = False
                for sc in other_subs:
                    if (sc["status"] == "pending" and not (status == "approved" and sc.get("script_moved"))
                            and governs(other["tool"], {"command": sc["command"]})):
                        sc["status"] = status
                        sc["rule_id"] = rule.id
                        sc["labels"] = [rule_label(rule)]
                        hit = True
                        if sc is not target_sub:
                            self.rules.record_hit(rule.id)
                if status == "approved" and all(sc["status"] == "approved" for sc in other_subs):
                    labels = merge_labels(*(s.get("labels") for s in other_subs))
                elif status == "denied" and hit:
                    labels = [rule_label(rule)]
                else:
                    continue
            elif (other is not record and not (status == "approved" and other.get("script_moved"))
                    and governs(other["tool"], other["arguments"])):
                labels = [rule_label(rule)]
                self.rules.record_hit(rule.id)
            else:
                continue
            other["status"] = status
            other["in_queue"] = False
            other["decision"] = {
                "status": status,
                "decided_at": utc_now_iso(),
                "reason": rule_decision_reason(rule),
                "rule_id": rule.id,
                "labels": labels,
            }
            self._add_history(other["id"])

    def decide_request(
        self,
        req_id: str,
        decision_status: str,
        reason: str = "",
        allow_always: str | None = None,
        prefix: str = "",
        sub_index: int | None = None,
        lazy: bool = False,
    ) -> dict[str, Any] | None:
        """Decide from the UI; `lazy` marks an automatic decision made because
        the operator did not react (labels the decision "lazy", not "click")."""
        if decision_status not in {"approved", "denied"}:
            raise ValueError("invalid_decision")
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            self._check_expiry(record)
            if record["status"] not in {"pending", "expired", "cancelled"} and not record.get("in_queue"):
                return self._public_view(record)

            subcommands: list[dict[str, Any]] = record.get("subcommands") or []
            target_sub: dict[str, Any] | None = None
            if subcommands and sub_index is not None:
                if 0 <= sub_index < len(subcommands):
                    target_sub = subcommands[sub_index]

            created_rule: dict[str, Any] | None = None
            one_time = (
                target_sub.get("python_script") is not None if target_sub is not None
                else record.get("python_script") is not None
                    or any(sc.get("python_script") is not None for sc in subcommands)
            )
            # Long Python scripts never create approval rules, and calls whose
            # code may change later only the prefix or tool rule asked for.
            # Denials create a rule only when one was asked for
            # (tool/domain/prefix); the deny reason becomes the rule's reason
            # for later matches.
            new_rule: Rule | None = None
            if allow_always not in {"tool", "domain", "prefix"}:
                one_time = one_time or bool((target_sub or record).get("one_time"))
            if record["tool"] == YPASTE_TOOL:
                pass  # the decision covers this script only
            elif decision_status == "approved" and not one_time:
                new_rule = self._rule_for_decision(record, target_sub, "allow", allow_always, prefix)
            elif decision_status == "denied" and allow_always in {"tool", "domain", "prefix"}:
                new_rule = self._rule_for_decision(record, target_sub, "deny", allow_always, prefix, reason.strip())
            if new_rule is not None:
                created_rule = self.rules.add_rule(new_rule).to_dict()
                self._apply_new_rule(Rule.from_dict(created_rule), record, target_sub)

            target = target_sub if target_sub is not None else record
            if decision_status == "denied" and not reason.strip():
                reason = self.rules.reason_of(target.get("ask_rule_id"))
            review = target.get("review")
            own_labels = merge_labels(
                ["ai-review"] if isinstance(review, dict) and review.get("status") == "done" and review.get("decision") else [],
                ["lazy" if lazy else "click"],
                [] if created_rule is None else ["new-12h" if created_rule.get("kind") == "exact" else "new-rule"],
            )

            if target_sub is not None:
                target_sub["status"] = decision_status
                target_sub["labels"] = own_labels
                if created_rule is not None:
                    target_sub["rule_id"] = created_rule["id"]
                if decision_status == "denied":
                    record["status"] = "denied"
                    record["in_queue"] = False
                    record["decision"] = {
                        "status": "denied",
                        "decided_at": utc_now_iso(),
                        "reason": reason.strip() or f"Denied subcommand: {target_sub['command']}",
                        "labels": own_labels,
                    }
                    if created_rule is not None:
                        record["decision"]["rule_id"] = created_rule["id"]
                    self._add_history(req_id)
                elif all(sc["status"] == "approved" for sc in subcommands):
                    record["status"] = "approved"
                    record["in_queue"] = False
                    record["decision"] = {
                        "status": "approved",
                        "decided_at": utc_now_iso(),
                        "reason": reason.strip() or "All subcommands approved",
                        "labels": merge_labels(*(sc.get("labels") for sc in subcommands)),
                    }
                    if created_rule is not None:
                        record["decision"]["rule_id"] = created_rule["id"]
                    self._add_history(req_id)
                self._save_queue()
                self._cond.notify_all()
                self._notify_ui()
                return self._public_view(record)

            record["status"] = decision_status
            record["in_queue"] = False
            record["decision"] = {
                "status": decision_status,
                "decided_at": utc_now_iso(),
                "reason": reason.strip() or (
                    "Approved in UI" if decision_status == "approved" else "Denied in UI"
                ),
                "labels": own_labels,
            }
            if created_rule is not None:
                record["decision"]["rule_id"] = created_rule["id"]
            self._script_decided(record)
            self._add_history(req_id)
            self._save_queue()
            self._cond.notify_all()
            self._notify_ui()
            return self._public_view(record)

    def review_request(self, req_id: str, sub_index: int | None = None) -> dict[str, Any] | None:
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            target: dict[str, Any] = record
            if sub_index is not None:
                subs = record.get("subcommands") or []
                if not isinstance(sub_index, int) or sub_index < 0 or sub_index >= len(subs):
                    raise ValueError("Invalid sub_index")
                target = subs[sub_index]
            script = target.get("python_script")
            if not isinstance(script, str) or not script:
                raise ValueError("Not a reviewable Python script")
            if self.remote_review and (record["status"] != "pending" or target["status"] != "pending"):
                return self._public_view(record)
            existing = target.get("review")
            if isinstance(existing, dict) and existing.get("status") == "running":
                return self._public_view(record)
            context = record.get("context") or {}
            previous = review_history(existing)
            agent, agent_why = self._pick_review_agent(context, previous)
            target["review"] = {
                "status": "running",
                "started_at": utc_now_iso(),
                "summary": "Reviewing script...",
                "agent": agent,
                "agent_reason": agent_why,
                "previous_agents": previous,
            }
            if self.remote_review:
                target["_review_job"] = {
                    "id": uuid.uuid4().hex,
                    "expires_at": time.time() + REVIEW_JOB_TIMEOUT,
                    "lease": None,
                    "lease_until": 0,
                }
                try:
                    self._save_queue(required=True)
                except OSError:
                    target.pop("_review_job")
                    self._finish_review(record, target, {"status": "error", "summary": "Could not save review job."})
                self._cond.notify_all()
                self._notify_ui()
                return self._public_view(record)
            review_cmd = [*self.review_cmd, "--agent", agent]
            cwd = self._script_cwd(record, target)
            if cwd:
                review_cmd += ["--cwd", cwd]
            if target.get("script_args"):
                review_cmd += ["--script-args", json.dumps(target["script_args"])]
            self._notify_ui()

        def _finish() -> None:
            # Only record the verdict; the user decides in the UI.
            verdict = run_python_review(review_cmd, script)
            with self._cond:
                self._finish_review(record, target, {"status": "done", **verdict})
                self._save_queue()
                self._notify_ui()

        threading.Thread(target=_finish, daemon=True).start()
        return self._public_view(record)

    @staticmethod
    def _script_cwd(record: dict[str, Any], target: dict[str, Any]) -> str:
        """Where a reviewed script runs; "" if unknown (e.g. after an uncertain `cd`)."""
        if "script_cwd" in target:
            return target["script_cwd"]
        return str((record.get("context") or {}).get("cwd") or "")

    @staticmethod
    def _finish_review(record: dict[str, Any], target: dict[str, Any], result: dict[str, Any]) -> None:
        prior = target["review"]
        target["review"] = {
            **result,
            "finished_at": utc_now_iso(),
            "agent": prior.get("agent"),
            "agent_reason": prior.get("agent_reason"),
            "previous_agents": prior.get("previous_agents") or [],
        }
        if not any(
            entry["status"] == "pending" and (entry.get("review") or {}).get("status") == "running"
            for entry in [record, *(record.get("subcommands") or [])]
        ):
            record["ui_visible_after"] = 0.0

    def _review_jobs(self):
        for record in self._requests.values():
            for target in [record, *(record.get("subcommands") or [])]:
                if job := target.get("_review_job"):
                    yield record, target, job

    @staticmethod
    def _review_pending(record: dict[str, Any], target: dict[str, Any]) -> bool:
        return (
            record.get("in_queue") and record["status"] == "pending"
            and target["status"] == "pending" and target["review"]["status"] == "running"
            and time.monotonic() < record["deadline_ts"]
        )

    def expire_review_jobs(self) -> None:
        with self._cond:
            now = time.time()
            changed = False
            for record, target, job in self._review_jobs():
                if target["review"]["status"] == "running" and job["expires_at"] <= now:
                    self._finish_review(record, target, {
                        "status": "error", "summary": "Review timed out waiting for the agent.",
                    })
                    changed = True
            if changed:
                self._save_queue()
                self._cond.notify_all()
                self._notify_ui()

    @staticmethod
    def _review_matches_host(record: dict[str, Any], hostname: str | None) -> bool:
        if not hostname:
            return True
        source_host = (record.get("context") or {}).get("source_host")
        if source_host:
            return source_host == hostname
        return not hostname.startswith("vm:")

    def claim_review_job(
        self, wait: float = REVIEW_POLL_SECONDS, *, hostname: str | None = None,
    ) -> dict[str, Any] | None:
        until = time.monotonic() + wait
        with self._cond:
            while True:
                now = time.time()
                available = None
                wake_in = until - time.monotonic()
                for record, target, job in self._review_jobs():
                    if job["expires_at"] <= now or not self._review_pending(record, target):
                        continue
                    if not self._review_matches_host(record, hostname):
                        continue
                    if job["lease_until"] > now:
                        available = None
                        wake_in = min(wake_in, job["lease_until"] - now)
                        break
                    if available is None:
                        available = record, target, job
                if available is not None:
                    record, target, job = available
                    leased = {
                        **job, "lease": uuid.uuid4().hex,
                        "lease_until": min(now + REVIEW_LEASE_SECONDS, job["expires_at"]),
                    }
                    target["_review_job"] = leased
                    try:
                        self._save_queue(required=True)
                    except OSError:
                        target["_review_job"] = job
                        raise
                    script_args = target.get("script_args")
                    return {
                        "id": job["id"], "type": "review_python_args" if script_args else "review_python",
                        "lease": leased["lease"], "lease_until": leased["lease_until"],
                        "agent": target["review"]["agent"], "code": target["python_script"],
                        "cwd": self._script_cwd(record, target),
                        **({"args": script_args} if script_args else {}),
                    }
                if wake_in <= 0:
                    return None
                self._cond.wait(wake_in)

    def submit_review_result(self, job_id: str, payload: dict[str, Any]) -> HTTPStatus:
        with self._cond:
            for record, target, job in self._review_jobs():
                if job["id"] != job_id:
                    continue
                if job["lease"] is None or payload.get("lease") != job["lease"]:
                    return HTTPStatus.CONFLICT
                if job.get("completed"):
                    return HTTPStatus.OK
                if not self._review_pending(record, target) or job["lease_until"] <= time.time():
                    return HTTPStatus.CONFLICT
                if payload.get("failed") is True:
                    summary = "Review agent could not complete the job."
                    error = payload.get("error")
                    if isinstance(error, str) and (error := " ".join(error.split())[:500]):
                        summary = f"Review agent could not complete the job: {error}"
                    result = {"status": "error", "summary": summary}
                else:
                    result = {"status": "done", **normalize_review(payload.get("result"))}
                prior = target["review"]
                visible_after = record.get("ui_visible_after", 0.0)
                self._finish_review(record, target, result)
                job["completed"] = True
                try:
                    self._save_queue(required=True)
                except OSError:
                    target["review"] = prior
                    record["ui_visible_after"] = visible_after
                    del job["completed"]
                    raise
                self._cond.notify_all()
                self._notify_ui()
                return HTTPStatus.OK
        return HTTPStatus.NOT_FOUND

    def _pick_review_agent(self, context: dict[str, Any], previous: list[str] | None = None) -> tuple[str, str]:
        data = self.usage.snapshot().get("data") if self.usage is not None else None
        runtime = str(context.get("runtime") or "")
        model = context.get("model")
        if not isinstance(model, str) or not model:
            # AAP clients do not send the model; the session metadata records the one chosen at launch.
            model = self._session_model(runtime, context.get("session_id"))
        return choose_review_agent(runtime, data, model, previous=previous)

    def agent_presets(self) -> dict[str, tuple[str, str, str | None]]:
        """The built-in agent presets and the user's OpenRouter ones."""
        return {**AGENT_PRESETS, **{
            name: ("openrouter", "pi", f"openrouter/{model}")
            for name, model in self.openrouter.presets().items()
        }}

    def _session_metadata(self, runtime: str, session_id: Any) -> dict[str, Any]:
        """Metadata of the reported session the request comes from, or {}."""
        if self.usage is None or not isinstance(session_id, str) or not session_id:
            return {}
        runtime = {"agy": "antigravity", "claude-code": "claude"}.get(runtime, runtime)
        for session in self.usage.sessions_snapshot()["sessions"]:
            if session.get("runtime") == runtime and session.get("session_id") == session_id.lower():
                return session.get("metadata") or {}
        return {}

    def _session_model(self, runtime: str, session_id: Any) -> str | None:
        model = self._session_metadata(runtime, session_id).get("model")
        return model if isinstance(model, str) and re.fullmatch(SESSION_MODEL_PATTERN, model) else None

    def _request_session(self, context: dict[str, Any]) -> tuple[str, str]:
        """Project and agent preset of the session a request comes from, kept on the record
        so the history log still names them after the session leaves the recent list."""
        session_id = context.get("session_id") or context.get("thread_id") or context.get("conversation_id")
        metadata = self._session_metadata(str(context.get("runtime") or ""), session_id)
        project = metadata.get("project")
        agent_preset = metadata.get("agent_preset") or metadata.get("preset")
        return (
            project.strip()[:200] if isinstance(project, str) else "",
            agent_preset if isinstance(agent_preset, str) and agent_preset in self.agent_presets() else "",
        )

    def consume_request(
        self, req_id: str, idempotency_key: str
    ) -> tuple[dict[str, Any] | None, int, str | None]:
        """Consume an approval once (AAP consume).

        Returns (record, http_status, error_code). Repeating with the key that
        consumed it returns the request again; any other key gets already_consumed.
        """
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None, HTTPStatus.NOT_FOUND, "request_not_found"
            self._check_expiry(record)
            if record["status"] != "approved":
                return None, HTTPStatus.CONFLICT, "not_approved"
            if record["consumption"] is not None:
                if self._consume_keys.get(req_id) == idempotency_key:
                    return self._public_view(record), HTTPStatus.OK, None
                return None, HTTPStatus.CONFLICT, "already_consumed"
            expires_at = aap_approval_expires_at(record["decision"]["decided_at"])
            if datetime.now(timezone.utc) >= _iso_to_datetime(expires_at):
                return None, HTTPStatus.CONFLICT, "approval_expired"
            record["consumption"] = {"consumed_at": utc_now_iso()}
            self._consume_keys[req_id] = idempotency_key
            self._save_queue()
            self._notify_ui()
            return self._public_view(record), HTTPStatus.OK, None

    def report_outcome(
        self, req_id: str, payload: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, int, str | None]:
        """Record the agent-reported result of a consumed approval (AAP outcome).

        Returns (record, http_status, error_code). Never changes status or decision.
        """
        extra = set(payload) - {"status", "note"}
        if extra:
            return None, HTTPStatus.BAD_REQUEST, "unknown_field"
        status = payload.get("status")
        if status not in ("succeeded", "failed"):
            return None, HTTPStatus.BAD_REQUEST, "invalid_status"
        note = payload.get("note")
        if note is not None and (not isinstance(note, str) or not 1 <= len(note) <= 1000):
            return None, HTTPStatus.BAD_REQUEST, "invalid_note"
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None, HTTPStatus.NOT_FOUND, "request_not_found"
            consumption = record.get("consumption")
            if record["status"] != "approved" or consumption is None:
                return self._public_view(record), HTTPStatus.CONFLICT, "not_consumed"
            existing = consumption.get("outcome")
            if existing is not None:
                if existing.get("status") == status and existing.get("note") == note:
                    return self._public_view(record), HTTPStatus.OK, None
                return self._public_view(record), HTTPStatus.CONFLICT, "outcome_conflict"
            outcome: dict[str, Any] = {"status": status, "reported_at": utc_now_iso()}
            if note is not None:
                outcome["note"] = note
            consumption["outcome"] = outcome
            self._save_queue()
            self._notify_ui()
            return self._public_view(record), HTTPStatus.OK, None

    def cancel_request(self, req_id: str) -> dict[str, Any] | None:
        with self._cond:
            record = self._requests.get(req_id)
            if record is None:
                return None
            if record["status"] == "pending":
                record["status"] = "cancelled"
                record["decision"] = {
                    "status": "cancelled",
                    "decided_at": utc_now_iso(),
                    "reason": "Cancelled by agent",
                }
                self._add_history(record["id"])
                self._save_queue()
                self._cond.notify_all()
                self._notify_ui()
            return self._public_view(record)

    def ui_state(self) -> dict[str, Any]:
        with self._cond:
            for r in list(self._requests.values()):
                self._check_expiry(r)
            pending = [
                self._public_view(r)
                for r in self._requests.values()
                if r.get("in_queue", r["status"] == "pending")
                and not r.get("waiting_script")  # decided together with its script
                and (
                    r["status"] != "pending"
                    or time.time() >= r.get("ui_visible_after", 0.0)
                )
            ]
            pending.sort(key=lambda r: r["created_at"])
            history = [
                self._public_view(self._requests[rid])
                for rid in self._history
                if rid in self._requests
            ]
            return {
                "pending": pending,
                "history": history[:500],
                "rules": self.rules.list_rules(),
                "scripts": [
                    {k: v for k, v in script.items() if k != "until"}
                    for script_id in list(self._scripts)
                    if (script := self._accepted_script(script_id)) is not None
                ],
                "projects": self.projects.list_projects(),
                "agent_presets": agent_presets_view(self.agent_presets()),
            }


USAGE_REFRESH_SECONDS = 15.0
# How far ahead of this server's clock an agent's measurement may be.
AGENT_CLOCK_SKEW_SECONDS = 30.0
USAGE_MAX_STALE_SECONDS = 12 * 60.0
# A host counts as active while its agent (reporting every 15s) has reported
# within this window.
HOST_ACTIVE_SECONDS = 120.0


def validate_session_metadata(metadata: Any) -> dict[str, Any]:
    if metadata is None:
        return {}
    if not isinstance(metadata, dict):
        raise ValueError("Invalid session metadata")
    try:
        encoded = json.dumps(metadata, ensure_ascii=False, sort_keys=True, allow_nan=False)
        encoded.encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid session metadata") from exc
    if len(encoded) > 4000 or "\0" in encoded:
        raise ValueError("Invalid session metadata")
    return metadata


def session_metadata_title(metadata: Any) -> str:
    if isinstance(metadata, dict):
        title = metadata.get("title")
        if isinstance(title, str):
            cleaned = " ".join(title.split())[:240]
            if cleaned:
                return cleaned
    return ""


def _valid_score(score: Any) -> bool:
    """A pace score: None or a finite number of percentage points."""
    return score is None or (type(score) in (int, float) and -1e9 <= score <= 1e9)


# History resolution in %: about 1 px of the 52 px tall chart.
USAGE_HISTORY_STEP = 2
# Dips of at most this many % below the last stored value are ignored.
USAGE_HISTORY_DIP_TOLERANCE = 2
# Reset times jitter (Claude's come from text); round them to tell windows apart.
USAGE_HISTORY_END_ROUNDING = 600
USAGE_HISTORY_KEEP_SECONDS = 60 * 24 * 3600


def append_usage_point(points: list[list[int]], percent: float, minute: int) -> None:
    """
    Add a measurement to a [[%, minutes since window start], ...]
    series, read as steps: each value holds until the next point.

    % is rounded down to USAGE_HISTORY_STEP and only changes are kept,
    plus a final point marking the latest measurement, so a
    non-decreasing series has at most 100 / USAGE_HISTORY_STEP + 2
    points. A dip of up to USAGE_HISTORY_DIP_TOLERANCE below the last
    stored value keeps that value (Agy's % jitters); larger decreases
    are kept like any other change.
    """
    whole = int(max(0.0, min(100.0, float(percent))) + 0.5)
    value = whole // USAGE_HISTORY_STEP * USAGE_HISTORY_STEP
    if points and 0 < points[-1][0] - whole <= USAGE_HISTORY_DIP_TOLERANCE:
        value = points[-1][0]
    if points and (
        # Same minute (or the clock went back): the newer value wins.
        points[-1][1] >= minute
        # The last point only marks the latest measurement.
        or (len(points) >= 2 and points[-1][0] == points[-2][0])
    ):
        minute = max(minute, points[-1][1])
        points.pop()
    points.append([value, minute])


class UsageHistory:
    """
    Usage over each window behind the AI usage charts, from the reports
    of every agent: one SQLite row per provider, model group and window,
    its series in the compact form append_usage_point keeps. Agents that
    share a quota add to the same series.
    """

    def __init__(self, path: Path | str) -> None:
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self._pruned_at = 0.0
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS usage_series (
                provider     TEXT    NOT NULL,
                model_group  TEXT    NOT NULL,
                label        TEXT    NOT NULL,
                window_end   INTEGER NOT NULL,  -- reset, unix s, rounded
                window_start INTEGER NOT NULL,  -- unix s
                step         INTEGER NOT NULL,  -- % resolution of points
                points       TEXT    NOT NULL,  -- JSON [[%, minute], ...]
                changed_at   INTEGER NOT NULL,  -- unix s
                PRIMARY KEY (provider, model_group, label, window_end)
            ) WITHOUT ROWID"""
        )
        self._db.commit()

    @staticmethod
    def window_bounds(window: dict[str, Any]) -> tuple[int, int] | None:
        """(start, rounded end) in unix s from a reported window; None if unknown."""
        span, reset = window.get("duration_s"), window.get("window_reset")
        if type(span) is not int or not 0 < span <= 366 * 24 * 3600 or not isinstance(reset, str):
            return None
        try:
            parsed = datetime.fromisoformat(reset)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        rounding = USAGE_HISTORY_END_ROUNDING
        end = round(parsed.timestamp() / rounding) * rounding
        return end - span, end

    def record(
        self, provider: str, group: str, window: dict[str, Any], measured_at: float,
    ) -> None:
        """Add a reported window's measurement taken at `measured_at` to its series."""
        bounds = self.window_bounds(window)
        used = window.get("used_percent")
        label = window.get("label")
        if bounds is None or type(used) not in (int, float) or not isinstance(label, str):
            return
        start, end = bounds
        minute = int(min(max(measured_at - start, 0), end - start) // 60)
        key = (provider, group, label, end)
        with self._lock:
            row = self._db.execute(
                "SELECT step, points FROM usage_series WHERE provider = ?"
                " AND model_group = ? AND label = ? AND window_end = ?",
                key,
            ).fetchone()
            points = json.loads(row[1]) if row and row[0] == USAGE_HISTORY_STEP else []
            # Another agent already reported a later measurement.
            if points and minute < points[-1][1]:
                return
            before = [list(point) for point in points]
            append_usage_point(points, used, minute)
            if points != before:
                with self._db:
                    self._db.execute(
                        "INSERT OR REPLACE INTO usage_series VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (*key, start, USAGE_HISTORY_STEP,
                         json.dumps(points, separators=(",", ":")), int(measured_at)),
                    )
            self._prune(measured_at)

    def series(self, provider: str, group: str, window: dict[str, Any]) -> dict[str, Any] | None:
        """The reported window's series as {"start", "end", "points"}; None if none."""
        bounds = self.window_bounds(window)
        if bounds is None or not isinstance(window.get("label"), str):
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT window_start, window_end, points FROM usage_series WHERE provider = ?"
                " AND model_group = ? AND label = ? AND window_end = ? AND step = ?",
                (provider, group, window["label"], bounds[1], USAGE_HISTORY_STEP),
            ).fetchone()
        if row is None:
            return None

        def iso(value: int) -> str:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()

        return {"start": iso(row[0]), "end": iso(row[1]), "points": json.loads(row[2])}

    def _prune(self, now: float) -> None:
        if now - self._pruned_at < 3600:
            return
        self._pruned_at = now
        with self._db:
            self._db.execute(
                "DELETE FROM usage_series WHERE window_end < ?",
                (int(now - USAGE_HISTORY_KEEP_SECONDS),),
            )


class UsageCache:
    """Store remote usage measurements for the UI and reviewer."""

    def __init__(
        self, path: Path | None = None, *, clock: Any = time.time,
        history: UsageHistory | None = None,
    ) -> None:
        self.path = path
        self.history = history
        # OpenRouter has no weekly quota: its spending is shown against this budget in USD.
        self.openrouter_budget: Any = lambda: DEFAULT_OPENROUTER_WEEKLY_BUDGET_USD
        self._clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {"measured_at": 0, "providers": {}, "hosts": {}}
        if path is not None:
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                loaded = None
            if isinstance(loaded, dict):
                self._state = self._upgrade_state(loaded)

    @staticmethod
    def _upgrade_state(state: dict[str, Any]) -> dict[str, Any]:
        if isinstance(state.get("hosts"), dict):
            return state
        measured_at = state.get("measured_at", 0)
        providers = state.get("providers") if isinstance(state.get("providers"), dict) else {}
        hosts: dict[str, Any] = {}
        if measured_at or providers or "sessions" in state:
            entry: dict[str, Any] = {"measured_at": measured_at, "providers": providers}
            if "sessions" in state and isinstance(state["sessions"], list):
                entry["sessions"] = [
                    {**row, "hostname": row.get("hostname") or DEFAULT_AGENT_HOSTNAME}
                    for row in state["sessions"] if isinstance(row, dict)
                ]
            hosts[DEFAULT_AGENT_HOSTNAME] = entry
        return {"measured_at": measured_at, "providers": providers, "hosts": hosts}

    @staticmethod
    def _usage_measured_at(host_state: dict[str, Any]) -> float:
        """When the host measured its usage; state saved by older versions has one time for all."""
        return host_state.get("usage_measured_at", host_state.get("measured_at", 0))

    @staticmethod
    def _merge_providers(hosts: dict[str, dict[str, Any]]) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        ordered = sorted(hosts.values(), key=UsageCache._usage_measured_at)
        for host_state in ordered:
            for key, record in host_state.get("providers", {}).items():
                existing = merged.get(key)
                good = record.get("good")
                if existing and existing.get("good"):
                    prev_good = existing["good"]
                    if good is None or prev_good.get("measured_at", 0) > good.get("measured_at", 0):
                        good = prev_good
                merged[key] = {
                    "name": record["name"],
                    "error": record["error"],
                    "good": good,
                }
        return merged

    def _with_openrouter_budget(self, provider: dict[str, Any]) -> dict[str, Any]:
        """The provider with its weekly spending turned into a percentage of the budget."""
        budget = self.openrouter_budget()
        groups = []
        for group in provider["groups"]:
            windows, scores = [], []
            for window in group["windows"]:
                spent = window.get("spent_usd")
                if type(spent) in (int, float) and spent >= 0:
                    used = min(100.0, spent / budget * 100)
                    window = {**window, "used_percent": int(used + 0.5), "budget_usd": budget}
                    if type(window.get("expected_percent")) in (int, float):
                        scores.append(used - window["expected_percent"])
                windows.append(window)
            groups.append({**group, "windows": windows, **({"score": max(scores)} if scores else {})})
        return {**provider, "groups": groups}

    def openrouter_models(self) -> list[str]:
        """Models the active hosts can start on OpenRouter."""
        now = self._clock()
        with self._lock:
            hosts = list(self._state.get("hosts", {}).values())
        return sorted({
            model for host_state in hosts if now - host_state.get("measured_at", 0) < HOST_ACTIVE_SECONDS
            for model in host_state.get("openrouter_models", [])
        }, key=lambda model: model.lstrip("~"))

    def ingest(self, data: dict[str, Any], *, sessions: list | None = None) -> None:
        hostname = normalize_agent_hostname(data.get("hostname"))
        measured_at = data.get("measured_at")
        if (
            type(measured_at) not in (int, float)
            or not 0 < measured_at <= self._clock() + AGENT_CLOCK_SKEW_SECONDS
        ):
            raise ValueError("Invalid measurement timestamp")
        # Usage is measured apart from the sessions: None before the first
        # measurement, absent from older agents, which measured both at once.
        usage_measured_at = data.get("usage_measured_at", measured_at)
        if usage_measured_at is not None and (
            type(usage_measured_at) not in (int, float)
            or not 0 < usage_measured_at <= self._clock() + AGENT_CLOCK_SKEW_SECONDS
        ):
            raise ValueError("Invalid usage measurement timestamp")
        providers = data.get("providers") if usage_measured_at is not None else {}
        if not isinstance(providers, dict) or (usage_measured_at is not None and not providers):
            raise ValueError("Expected usage providers")
        for provider in providers.values():
            if not isinstance(provider, dict) or not isinstance(provider.get("name"), str):
                raise ValueError("Invalid usage provider")
            groups, error = provider.get("groups"), provider.get("error")
            if (
                not isinstance(groups, list)
                or any(not isinstance(group, dict) or not isinstance(group.get("windows"), list)
                       or any(not isinstance(window, dict) for window in group["windows"])
                       or ("models" in group and (not isinstance(group["models"], list) or any(
                           not isinstance(model, str) for model in group["models"])))
                       or not _valid_score(group.get("score"))
                       for group in groups)
                or (error is not None and not isinstance(error, str))
            ):
                raise ValueError("Invalid usage provider data")

        # Absent from older agents.
        local_models = data.get("local_models", [])
        if (not isinstance(local_models, list) or len(local_models) > 16
                or any(not isinstance(model, str) or not re.fullmatch(MODEL_PATTERN, model)
                       for model in local_models)):
            raise ValueError("Invalid local models")
        openrouter_models = data.get("openrouter_models", [])
        if (not isinstance(openrouter_models, list) or len(openrouter_models) > 3000
                or any(not isinstance(model, str) or len(model) > 100
                       or not re.fullmatch(OPENROUTER_MODEL_PATTERN, model) for model in openrouter_models)):
            raise ValueError("Invalid OpenRouter models")
        # None from older agents: what is installed there is not known.
        runtimes = data.get("runtimes")
        if runtimes is not None and (
            not isinstance(runtimes, list) or any(runtime not in SESSION_RUNTIMES for runtime in runtimes)
        ):
            raise ValueError("Invalid runtimes")

        # The history comes from this server's store; older agents sent their own.
        providers = {
            key: {**provider, "groups": [
                {**group, "windows": [
                    {name: value for name, value in window.items() if name != "history"}
                    for window in group["windows"]
                ]}
                for group in provider["groups"]
            ]}
            for key, provider in providers.items()
        }
        if "openrouter" in providers:
            providers["openrouter"] = self._with_openrouter_budget(providers["openrouter"])

        with self._lock:
            hosts = dict(self._state.get("hosts", {}))
            prev_host = hosts.get(hostname, {"measured_at": 0, "providers": {}})
            if measured_at <= prev_host.get("measured_at", 0):
                return
            records = dict(prev_host.get("providers", {}))
            prev_usage_at = self._usage_measured_at(prev_host)
            if usage_measured_at is None or usage_measured_at <= prev_usage_at:
                # Nothing new: agents repeat the last usage until the next measurement.
                usage_measured_at, providers = prev_usage_at, {}
            for key, provider in providers.items():
                good = records.get(key, {}).get("good")
                if not provider.get("error") and provider["groups"]:
                    good = {"measured_at": usage_measured_at, "provider": provider}
                records[key] = {
                    "name": provider["name"],
                    "error": provider.get("error") or "No usage data returned",
                    "good": good,
                }
            host_state: dict[str, Any] = {
                "measured_at": measured_at, "usage_measured_at": usage_measured_at, "providers": records,
                "local_models": local_models, "runtimes": runtimes, "openrouter_models": openrouter_models,
            }
            if sessions is not None:
                host_state["sessions"] = [
                    ({**row, "hostname": hostname} if hostname != DEFAULT_AGENT_HOSTNAME else dict(row))
                    for row in sessions
                ]
            elif "sessions" in prev_host:
                host_state["sessions"] = prev_host["sessions"]
            hosts[hostname] = host_state
            state = {
                "measured_at": max(h.get("measured_at", 0) for h in hosts.values()),
                "providers": self._merge_providers(hosts),
                "hosts": hosts,
            }
            if self.path is not None:
                self._persist(self.path, state)
            self._state = state
            if self.history is not None:
                self._record_history(providers, usage_measured_at)

    def _record_history(self, providers: dict[str, Any], measured_at: float) -> None:
        for key, provider in providers.items():
            if provider.get("error"):
                continue
            for group in provider["groups"]:
                if not isinstance(group.get("name"), str):
                    continue
                for window in group["windows"]:
                    try:
                        self.history.record(key, group["name"], window, measured_at)
                    except (sqlite3.Error, ValueError, TypeError) as exc:
                        print(f"Usage history: cannot record {key}/{group['name']}: {exc}", flush=True)

    def ingest_report(self, data: dict[str, Any]) -> None:
        sessions = data.get("sessions")
        if not isinstance(sessions, list):
            raise ValueError("Expected a list of sessions")
        rows = []
        for session in sessions:
            if not isinstance(session, dict):
                raise ValueError("Invalid session")
            row = {key: session.get(key) for key in ("runtime", "cwd", "name", "status", "updated_at")}
            pane = session.get("tmux_pane")
            if (
                row["runtime"] not in SESSION_RUNTIMES
                or any(not isinstance(row[key], str) or len(row[key]) > limit
                       for key, limit in (("cwd", 4096), ("name", 240), ("status", 80)))
                or type(row["updated_at"]) not in (int, float)
                or not 0 < row["updated_at"] <= 253402300799
                or (pane is not None and (
                    not isinstance(pane, str) or re.fullmatch(TMUX_PANE_PATTERN,pane) is None
                ))
            ):
                raise ValueError("Invalid session metadata")
            if pane is not None:
                row["tmux_pane"] = pane
                activity = session.get("activity")
                if activity in ("working", "ready", "waiting_for_input", "waiting_for_approval"):
                    row["activity"] = activity
            identifier = session.get("session_id")
            if identifier is not None:
                if not isinstance(identifier, str) or not re.fullmatch(SESSION_ID_PATTERN, identifier):
                    raise ValueError("Invalid session ID")
                row["session_id"] = identifier
            directories = session.get("directories")
            if directories is not None:
                if (not isinstance(directories, list) or len(directories) > 16
                        or any(not isinstance(path, str) or not path or len(path) > 4096 or "\0" in path
                               for path in directories)):
                    raise ValueError("Invalid session directories")
                row["directories"] = directories
            row["metadata"] = validate_session_metadata(session.get("metadata"))
            meta_title = session_metadata_title(row["metadata"])
            if meta_title:
                row["name"] = meta_title
            rows.append(row)
        rows.sort(key=lambda row: row["updated_at"], reverse=True)
        self.ingest(data, sessions=rows)

    def host_reported_at(self) -> dict[str, float]:
        with self._lock:
            return {
                hostname: host_state["measured_at"]
                for hostname, host_state in self._state.get("hosts", {}).items()
                if "sessions" in host_state
            }

    def known_hosts(self) -> list[str]:
        with self._lock:
            return sorted(
                hostname for hostname, host_state in self._state.get("hosts", {}).items()
                if host_state.get("measured_at", 0) > 0
            )

    def active_hosts(self) -> list[str]:
        with self._lock:
            now = self._clock()
            return sorted(
                hostname for hostname, host_state in self._state.get("hosts", {}).items()
                if host_state.get("measured_at", 0) > 0
                and now - host_state["measured_at"] < HOST_ACTIVE_SECONDS
            )

    def measured_hosts(self) -> list[str]:
        """Active hosts whose reports already include usage: an agent's first ones do not."""
        active = self.active_hosts()
        with self._lock:
            hosts = self._state.get("hosts", {})
            return [hostname for hostname in active if self._usage_measured_at(hosts[hostname]) > 0]

    def default_hostname(self) -> str:
        with self._lock:
            hosts = self._state.get("hosts", {})
            with_sessions = [
                (h_state.get("measured_at", 0), h_name)
                for h_name, h_state in hosts.items()
                if "sessions" in h_state
            ]
            if with_sessions:
                return max(with_sessions)[1]
            any_hosts = [
                (h_state.get("measured_at", 0), h_name)
                for h_name, h_state in hosts.items()
                if h_state.get("measured_at", 0) > 0
            ]
            if any_hosts:
                return max(any_hosts)[1]
            return DEFAULT_AGENT_HOSTNAME

    def sessions_snapshot(self) -> dict[str, Any]:
        with self._lock:
            hosts = self._state.get("hosts", {})
            host_times = {
                hostname: host_state["measured_at"]
                for hostname, host_state in hosts.items()
                if "sessions" in host_state
            }
            if not host_times:
                return {"reported_at": None, "sessions": []}
            now = self._clock()
            fresh = [h for h, ts in host_times.items() if now - ts < HOST_ACTIVE_SECONDS]
            selected = fresh if fresh else list(host_times.keys())
            merged: list[dict[str, Any]] = []
            for hostname in selected:
                for row in hosts[hostname].get("sessions", []):
                    if hostname != DEFAULT_AGENT_HOSTNAME and "hostname" not in row:
                        merged.append({**row, "hostname": hostname})
                    else:
                        merged.append(row)
            merged.sort(key=lambda row: row["updated_at"], reverse=True)
            return {
                "reported_at": max(host_times.values()),
                "sessions": merged,
            }

    @staticmethod
    def _persist(path: Path, state: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            dir=path.parent, mode="w", encoding="utf-8", delete=False,
        )
        temp = Path(handle.name)
        try:
            with handle:
                json.dump(state, handle, allow_nan=False)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

    def _with_history(self, key: str, group: dict[str, Any]) -> dict[str, Any]:
        """The group with each window's series from the history store as "history"."""
        windows = []
        for window in group["windows"]:
            window = {name: value for name, value in window.items() if name != "history"}
            if isinstance(group.get("name"), str):
                try:
                    series = self.history.series(key, group["name"], window)
                except (sqlite3.Error, ValueError, TypeError):
                    series = None
                if series is not None:
                    window["history"] = series
            windows.append(window)
        return {**group, "windows": windows}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            records = self._state["providers"]
            hosts = self._state.get("hosts", {})
        now = self._clock()
        active = [
            host_state for host_state in hosts.values()
            if now - host_state.get("measured_at", 0) < HOST_ACTIVE_SECONDS
        ]
        local_models = sorted({model for host_state in active for model in host_state.get("local_models", [])})
        # None unless every active host says what it has installed.
        runtimes = None
        if active and all(host_state.get("runtimes") is not None for host_state in active):
            runtimes = sorted({runtime for host_state in active for runtime in host_state["runtimes"]})
        providers = {}
        newest = 0
        for key, record in records.items():
            good = record["good"]
            if good is not None and now - good["measured_at"] <= USAGE_MAX_STALE_SECONDS:
                newest = max(newest, good["measured_at"])
                provider = good["provider"]
                groups = provider["groups"]
                if self.history is not None:
                    groups = [self._with_history(key, group) for group in groups]
                providers[key] = {"name": provider["name"], "groups": groups, "error": None}
            else:
                providers[key] = {
                    "name": record["name"],
                    "groups": [],
                    "error": "No recent measurements" if good else record["error"],
                }
        return {
            "data": {"providers": providers} if providers else None,
            "local_models": local_models,
            "runtimes": runtimes,
            "error": None if providers else "Waiting for the first measurement from Yolodesk Agent",
            "updated_at": datetime.fromtimestamp(newest, timezone.utc).isoformat() if newest else None,
            "loading": False,
            "interval": USAGE_REFRESH_SECONDS,
        }


def ui_host_label() -> str:
    return (socket.gethostname() or "").strip() or "yolodesk"


def agent_presets_view(presets: dict[str, tuple[str, str, str | None]]) -> dict[str, dict[str, str | None]]:
    return {
        name: {"provider": provider, "runtime": runtime, "model": model}
        for name, (provider, runtime, model) in presets.items()
    }


def ui_agent_presets_json(presets: dict[str, tuple[str, str, str | None]] = AGENT_PRESETS) -> str:
    """Agent presets for the page script, safe inside <script>."""
    return json.dumps(agent_presets_view(presets)).replace("</", "<\\/")


def render_ui_html(presets: dict[str, tuple[str, str, str | None]] = AGENT_PRESETS) -> str:
    host = html.escape(ui_host_label())
    return UI_HTML.replace("__YOLODESK_HOST__", host).replace(
        "__YOLODESK_AGENT_PRESETS__", ui_agent_presets_json(presets))


UI_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>__YOLODESK_HOST__</title>
<link rel="stylesheet" href="/assets/xterm-5.5.0/xterm.css" />
<script src="/assets/xterm-5.5.0/xterm.js" defer></script>
<script src="/assets/xterm-5.5.0/addon-web-links-0.11.0.js" defer></script>
<script src="/assets/xterm-5.5.0/addon-unicode-graphemes-0.4.0.js" defer></script>
<link id="favicon" rel="icon" type="image/svg+xml" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><path d='M16 2 4 6v9c0 7.5 5.1 13.4 12 15 6.9-1.6 12-7.5 12-15V6z' fill='%23238636'/><path d='m10 16 4 4 8-8' fill='none' stroke='%23fff' stroke-width='3.2' stroke-linecap='round' stroke-linejoin='round'/></svg>" />
<style>
  :root {
    --bg: #0d1117; --card: #161b22; --border: #30363d; --text: #e6edf3;
    --muted: #8b949e; --green: #238636; --green-h: #2ea043;
    --blue: #1f6feb; --blue-h: #388bfd; --red: #da3633; --red-h: #f85149;
    --amber: #d29922;
    /* With a request the panel fits its card, between these bounds. */
    --queue-min-height: min(200px, calc(100dvh - 144px));
    --queue-max-height: min(640px, calc(100dvh - 144px));
    --queue-bar-height: 40px;
    --content-width: 738px;
    /* The content plus the 16px side padding of main and the queue panel. */
    --page-width: calc(var(--content-width) + 32px);
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }
  header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px 20px; padding: 14px 20px; border-bottom: 1px solid var(--border); background: var(--card); position: sticky; top: 0; z-index: 10; }
  header h1 { margin: 0; font-size: 16px; display: flex; align-items: center; gap: 10px; }
  .status-dot { flex: none; width: 10px; height: 10px; border-radius: 50%; background: var(--red-h); box-shadow: 0 0 0 3px rgba(248, 81, 73, 0.25); }
  .status-dot.online { background: var(--green-h); box-shadow: 0 0 0 3px rgba(46, 160, 67, 0.25); }
  .status-dot[hidden] { display: none; }
  .badge { font-size: 12px; padding: 2px 8px; border-radius: 999px; background: #21262d; color: var(--muted); }
  .badge.pending { background: rgba(210, 153, 34, 0.2); color: var(--amber); }
  .tabs { display: flex; gap: 8px; }
  .tab { background: transparent; border: 1px solid var(--border); color: var(--muted); padding: 6px 12px; border-radius: 6px; cursor: pointer; font-size: 13px; }
  .tab.active { background: #21262d; color: var(--text); border-color: #8b949e; }
  main { max-width: var(--page-width); margin: 20px auto; padding: 0 16px 40px; }
  .layout { display: flex; flex-direction: column; gap: 18px; }
  body { padding-bottom: var(--queue-bar-height); }
  body.session-terminal-open { padding-bottom: 0; }
  body.session-terminal-open #app { margin-block: 0; padding-block: 0; }
  .queue-panel { position: fixed; inset: auto 0 0; height: var(--queue-bar-height); z-index: 20; display: flex; flex-direction: column; background: #111b27; border-top: 1px solid var(--border); transition: height 180ms ease, border-color 180ms ease; }
  body.has-queue .queue-panel { height: auto; min-height: var(--queue-min-height); max-height: var(--queue-max-height); border-top-color: var(--amber); box-shadow: 0 -8px 28px rgba(0, 0, 0, 0.35); }
  body.has-queue.queue-collapsed .queue-panel { height: var(--queue-bar-height); min-height: var(--queue-bar-height); max-height: var(--queue-bar-height); overflow: hidden; cursor: pointer; }
  body.has-queue.queue-collapsed .queue-inner { padding: 7px 16px 0; justify-content: flex-start; overflow: hidden; }
  body.has-queue.queue-collapsed #queue-title { margin: 0 0 4px; line-height: 1.35; }
  body.has-queue.queue-collapsed #queue-prev,
  body.has-queue.queue-collapsed #queue-next,
  body.has-queue.queue-collapsed #queue-decision-error { display: none; }
  body.has-queue.queue-collapsed .queue-content { pointer-events: none; }
  .queue-toggle { display: inline-flex; align-items: center; gap: 8px; min-width: 0; }
  body.has-queue #queue-title { cursor: pointer; user-select: none; }
  body.has-queue #queue-title .queue-controls { cursor: default; }
  .queue-chevron { display: inline-flex; flex: none; color: var(--muted); }
  .queue-chevron[hidden] { display: none; }
  .queue-chevron svg { display: block; transition: transform 180ms ease; }
  body.queue-collapsed .queue-chevron svg { transform: rotate(180deg); }
  #queue-title:hover .queue-chevron { color: var(--text, #e6edf3); }
  .queue-inner { width: 100%; max-width: var(--page-width); flex: 1; min-height: 0; margin: 0 auto; padding: 10px 16px; display: flex; flex-direction: column; justify-content: center; }
  .queue-nav { display: inline-flex; align-items: center; gap: 8px; text-transform: none; letter-spacing: 0; font-variant-numeric: tabular-nums; }
  .queue-nav[hidden] { display: none; }
  .queue-nav button { min-width: 30px; padding: 2px 8px; font-size: 16px; line-height: 1.2; }
  .queue-nav button:disabled { opacity: 0.35; cursor: default; }
  body.has-queue .queue-inner { padding: 14px 16px; justify-content: flex-start; }
  body:not(.has-queue) #queue-title { margin: 0; font-weight: 400; text-transform: none; letter-spacing: 0; }
  #queue-title { flex-wrap: nowrap; gap: 8px; }
  body.has-queue #queue-title .queue-toggle { flex: 0 1 auto; white-space: nowrap; }
  body.has-queue #queue-label, body.has-queue #queue-title .queue-chevron, body.has-queue #queue-title:hover .queue-chevron { color: var(--amber); }
  #queue-label { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
  #queue-title .queue-controls { flex: none; gap: 8px; }
  #queue-title .queue-nav { gap: 4px; }
  #queue-title .queue-nav button { min-width: 24px; padding: 2px 5px; }
  .queue-controls { display: inline-flex; align-items: center; gap: 12px; margin-left: auto; text-transform: none; letter-spacing: 0; font-weight: 400; }
  .auto-toggle { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--muted); cursor: pointer; user-select: none; white-space: nowrap; }
  .auto-toggle:hover { color: var(--text); }
  .auto-toggle input { margin: 0; accent-color: var(--green-h); cursor: pointer; }
  .auto-toggle:has(input:checked) { color: var(--text); }
  @media (prefers-reduced-motion: reduce) {
    .queue-panel { transition: none; }
  }
  .queue-content { flex: 1; min-height: 0; overflow: hidden; }
  .queue-content:not([hidden]), .queue-request { display: flex; flex-direction: column; min-height: 0; }
  .queue-request { margin-bottom: 0; }
  .queue-request > :not(.queue-request-details) { flex-shrink: 0; }
  .queue-request-details { min-height: 0; overflow-y: auto; overscroll-behavior: contain; scrollbar-gutter: stable; }
  .actions.is-deciding { opacity: 0.5; filter: grayscale(1); }
  .actions.is-deciding :disabled { cursor: default; }
  #queue-decision-error { color: var(--red-h); margin: 0 0 8px; }
  #queue-decision-error:empty { display: none; }
  @media (max-width: 640px) {
    header { gap: 10px 14px; padding: 12px 16px; }
    .queue-content input.reason { min-width: 140px; }
    /* Keep Accept/Review/Deny on one row. The box stays in the DOM, so Deny still
       sends the reviewer's pre-filled reason; it just cannot be edited here. */
    .queue-content .actions input.reason { display: none; }
    /* The request time sits right-aligned after Deny instead of on its own row. */
    .queue-content .card-head .req-time { display: none; }
    .queue-content .card-head .meta:not(:has(> :not(.req-time))) { display: none; }
    .queue-content .actions .req-time-foot { display: inline; margin-left: auto; font-size: 12px; color: var(--muted); white-space: nowrap; }
  }
  .req-time-foot { display: none; }
  .panel-title { font-size: 13px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin: 0 0 10px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 12px; }
  .sort-pills { display: inline-flex; flex-wrap: wrap; max-width: 100%; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; background: #0d1117; text-transform: none; letter-spacing: 0; font-weight: 400; }
  .sort-btn { background: transparent; border: 0; border-radius: 0; color: var(--muted); padding: 3px 8px; font-size: 11.5px; font-weight: 400; cursor: pointer; line-height: 1.3; }
  .sort-btn + .sort-btn { border-left: 1px solid var(--border); }
  .sort-btn:hover { color: var(--text); background: #161b22; }
  .sort-btn.active { background: #21262d; color: var(--text); }
  .rules-nav { position: sticky; top: var(--header-h, 0px); z-index: 5; display: flex; flex-wrap: wrap; gap: 4px 18px; margin: -4px 0 14px; padding: 8px 0; background: var(--bg); border-bottom: 1px solid var(--border); }
  /* Plain text links in the style of the section titles they jump to. */
  .rules-nav-link { background: none; border: 0; border-radius: 0; padding: 2px 0; color: var(--muted); font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; cursor: pointer; }
  .rules-nav-link:hover { color: var(--text); text-decoration: underline; text-underline-offset: 3px; }
  .rules-nav-link:focus-visible { outline: 2px solid #58a6ff; outline-offset: 2px; color: var(--text); }
  .rules-nav { align-items: center; }
  .rules-nav .session-project-filter { margin: 0; }
  #sessions-nav:empty, #sessions-nav[hidden] { display: none; }
  /* The wrapper sticks: a sticky child can only stick within its parent, which is exactly its height. */
  #sessions-nav { position: sticky; top: var(--header-h, 0px); z-index: 5; background: var(--bg); }
  /* The bar's background and bottom line bleed to the window edges, in the list view and the grid
     alike; grid tiles grow past the content column and must be covered when scrolled. A border-image
     outset is ink overflow only, so it never adds a horizontal scrollbar. */
  #sessions-nav .rules-nav {
    border-image: linear-gradient(to top, var(--border) 1px, var(--bg) 1px) fill 0 / 0 / 0 100vw;
  }
  #sessions-nav > .rules-nav { position: static; }
  .sub-title { font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin: 14px 0 8px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px 16px; margin-bottom: 12px; }
  .rule-card, .session-card { background: #1c2128; border-color: #363d46; transition: border-color 0.1s, background 0.1s; }
  .rule-card .card-head { display: flow-root; margin-bottom: 0; }
  .rule-card .card-head > div:last-child { line-height: 1.65; }
  /* Approved (12h TTL): long commands are cut to 7 lines (full text in the tooltip). */
  .ttl-row { max-height: 7lh; overflow: clip; }
  .ttl-row .pill { white-space: nowrap; }
  .rule-card .btn-group { float: right; margin: 0 0 -3px 12px; }
  .rule-added { font-size: 11.5px; color: var(--muted); white-space: nowrap; font-variant-numeric: tabular-nums; margin-right: 2px; }
  @media (max-width: 666px) { .rule-added { display: none; } }
  .rule-bundled { font-size: 11.5px; color: var(--muted); white-space: nowrap; margin-right: 2px; cursor: help; }
  .ask-rule { color: var(--muted); font-size: 12px; margin-bottom: 6px; }
  .ask-rule .action-icon { vertical-align: middle; }
  .rule-card .action-icon { margin-right: 6px; position: relative; top: 2px; }
  .rule-card:hover { border-color: #58a6ff; background: #232a35; }
  /* Rules list tiles (Paths, Domains, Commands, TTL): sized like the Tools chips. */
  .card.rule-row { padding: 8px 12px; margin-bottom: 8px; font-size: 13px; }
  .rule-row .card-head { display: flex; flex-wrap: nowrap; align-items: center; gap: 10px; }
  .rule-row .card-head > div:last-child { flex: 1 1 auto; min-width: 0; line-height: 1.5; }
  .rule-row .btn-group { float: none; order: 2; flex: none; margin: 0 0 0 auto; }
  .rule-row .action-icon { top: 0; vertical-align: middle; }
  .rule-row .rule-code { font-size: 13px; }
  .card-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; flex-wrap: wrap; }
  .meta { font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .meta .auto-decide { margin-right: 6px; }
  .pill { font-size: 11px; padding: 2px 7px; border-radius: 4px; background: #21262d; color: var(--text); font-family: ui-monospace, monospace; }
  .pill.claude-code { background: rgba(210, 153, 34, 0.18); color: #f0b754; }
  .pill.codex { background: rgba(56, 139, 253, 0.18); color: #79c0ff; }
  .pill.antigravity { background: rgba(163, 113, 247, 0.18); color: #d2a8ff; }
  .pill.agy-claude { background: rgba(219, 97, 162, 0.18); color: #f0a6cf; }
  .pill.gemini { background: rgba(163, 113, 247, 0.18); color: #d2a8ff; }
  .pill.copilot { background: rgba(46, 160, 67, 0.18); color: #7ee787; }
  .pill.maple, .pill.pi { background: rgba(248, 81, 73, 0.16); color: #ffa198; }
  .pill[class*=" or-"] { background: rgba(57, 197, 207, 0.16); color: #56d4dd; }
  .pill.mode-ro { background: rgba(56, 139, 253, 0.14); color: #79c0ff; border: 1px solid rgba(88, 166, 255, 0.28); }
  .pill.mode-rw { background: rgba(210, 153, 34, 0.18); color: #f0b754; border: 1px solid rgba(210, 153, 34, 0.35); }
  .project-color-0 { --proj-rgb: 46, 160, 67; --proj-fg: #56d364; }
  .project-color-1 { --proj-rgb: 57, 197, 207; --proj-fg: #56d4dd; }
  .project-color-2 { --proj-rgb: 56, 139, 253; --proj-fg: #79c0ff; }
  .project-color-3 { --proj-rgb: 129, 140, 248; --proj-fg: #a5b4fc; }
  .project-color-4 { --proj-rgb: 163, 113, 247; --proj-fg: #d2a8ff; }
  .project-color-5 { --proj-rgb: 219, 97, 162; --proj-fg: #f778ba; }
  .project-color-6 { --proj-rgb: 248, 81, 73; --proj-fg: #ffa198; }
  .project-color-7 { --proj-rgb: 219, 109, 40; --proj-fg: #ffa657; }
  .project-color-8 { --proj-rgb: 210, 153, 34; --proj-fg: #f0b754; }
  .project-color-9 { --proj-rgb: 132, 189, 58; --proj-fg: #a5d66b; }
  .pill.project-pill { background: rgba(var(--proj-rgb, 139, 148, 158), 0.18); color: var(--proj-fg, var(--text)); }
  pre { margin: 8px 0; padding: 10px; background: #0d1117; border: 1px solid var(--border); border-radius: 6px; overflow-x: auto; font-size: 12.5px; line-height: 1.45; white-space: pre-wrap; word-break: break-word; }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; align-items: center; }
  .btn-group { display: flex; gap: 6px; align-items: center; }
  select.action-sel { background: #0d1117; border: 1px solid var(--border); color: var(--text); border-radius: 6px; padding: 6px 8px; font-size: 13px; }
  button { border: 0; border-radius: 6px; padding: 7px 12px; font-size: 13px; font-weight: 400; cursor: pointer; color: #fff; }
  button.approve { background: var(--green); } button.approve:hover { background: var(--green-h); }
  button.approve:disabled { cursor: default; }
  button.always { background: var(--blue); } button.always:hover { background: var(--blue-h); }
  button.deny { background: var(--red); } button.deny:hover { background: var(--red-h); }
  button.ghost { background: #21262d; color: var(--text); border: 1px solid var(--border); transition: background 0.1s, border-color 0.1s; }
  button.ghost:hover { background: #30363d; border-color: #8b949e; }
  button.del-btn { background: rgba(218, 54, 51, 0.16); color: #ffa198; border: 1px solid rgba(248, 81, 73, 0.35); transition: background 0.1s, color 0.1s, border-color 0.1s; }
  button.del-btn:hover { background: rgba(218, 54, 51, 0.48); color: #fff; border-color: var(--red); }
  button.icon-btn { display: inline-flex; align-items: center; justify-content: center; padding: 6px; }
  button.icon-btn[hidden] { display: none; }
  button.icon-btn svg { width: 15px; height: 15px; fill: none; stroke: currentColor; stroke-width: 1.9; stroke-linecap: round; stroke-linejoin: round; display: block; }
  .hits-pill { color: #79c0ff; border-color: rgba(88, 166, 255, 0.25); background: rgba(31, 111, 235, 0.08); font-variant-numeric: tabular-nums; }
  .hits-link { text-decoration: none; cursor: pointer; transition: background 0.1s, border-color 0.1s, color 0.1s; }
  .hits-link:hover { background: rgba(31, 111, 235, 0.24); border-color: #58a6ff; color: #fff; }
  .filter-bar { display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; font-size: 12.5px; color: var(--muted); }
  .filter-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .filter-meta { margin-left: auto; display: inline-flex; align-items: center; gap: 8px; font-variant-numeric: tabular-nums; }
  .filter-clear { padding: 2px 8px; font-size: 11.5px; }
  .rule-jump-link { display: inline-flex; align-items: center; gap: 4px; font-family: ui-monospace, monospace; font-size: 11.5px; color: #79c0ff; background: rgba(31, 111, 235, 0.12); border: 1px solid rgba(88, 166, 255, 0.3); border-radius: 4px; padding: 1px 7px; text-decoration: none; cursor: pointer; transition: background 0.1s, border-color 0.1s, color 0.1s; }
  /* Exact-call rules can carry whole file contents: clip the link to 2 lines. */
  .rule-jump-link { display: inline-block; vertical-align: top; max-width: 100%; max-height: calc(2 * 1.45em + 4px); overflow: hidden; line-height: 1.45; overflow-wrap: anywhere; }
  .rule-jump-link:hover { background: rgba(31, 111, 235, 0.28); border-color: #58a6ff; color: #fff; }
  @keyframes rulePulse {
    0% { border-color: #58a6ff; box-shadow: 0 0 0 3px rgba(88, 166, 255, 0.45); background: #263142; }
    100% { border-color: #58a6ff; box-shadow: 0 0 0 2px rgba(88, 166, 255, 0.22); background: #232a35; }
  }
  .rule-highlight { border-color: #58a6ff !important; background: #232a35 !important; box-shadow: 0 0 0 2px rgba(88, 166, 255, 0.25); animation: rulePulse 1.2s ease-out; }
  input.reason { background: #0d1117; border: 1px solid var(--border); color: var(--text); border-radius: 6px; padding: 6px 10px; font-size: 13px; flex: 1; min-width: 180px; }
  .empty { text-align: center; color: var(--muted); padding: 48px 16px; border: 1px dashed var(--border); border-radius: 8px; }
  .status-approved { color: #3fb950; } .status-denied, .status-expired, .status-cancelled { color: #f85149; }
  .prefix-builder { margin: 8px 0 4px; padding: 8px 10px; background: #0d1117; border: 1px solid var(--border); border-radius: 6px; }
  .prefix-label { font-size: 11px; color: var(--muted); margin-bottom: 6px; display: flex; justify-content: space-between; gap: 8px; min-width: 0; }
  .prefix-preview { font-family: ui-monospace, monospace; color: #79c0ff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
  .token-bar { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
  .approve-label { font-size: 12px; font-weight: 600; color: var(--muted); margin-right: 2px; }
  .token-btn { background: #21262d; color: var(--text); border: 1px solid var(--border); border-radius: 5px; padding: 4px 8px; font-size: 12.5px; font-family: ui-monospace, monospace; cursor: pointer; transition: background 0.08s, border-color 0.08s; max-width: 100%; white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word; text-align: left; }
  .token-btn.lit { background: rgba(31, 111, 235, 0.35); border-color: var(--blue-h); color: #fff; }
  .deny-mode .token-btn.lit { background: rgba(248, 81, 73, 0.3); border-color: #f85149; }
  .deny-mode .prefix-preview { color: #ff7b72; }
  button.mode-toggle { font-size: 12px; font-weight: 400; color: var(--muted); background: none; border: 1px dashed var(--border); border-radius: 5px; padding: 3px 7px; margin-right: 2px; cursor: pointer; }
  button.mode-toggle:hover { color: var(--text); border-color: var(--muted); }
  .deny-mode button.mode-toggle { color: #ff7b72; border-color: #f85149; border-style: solid; }
  .rule-reason-row { display: flex; margin-top: 6px; }
  input.reason.invalid { border-color: #f85149; }
  .rule-reason-text { margin-top: 4px; font-size: 12px; color: var(--muted); }
  code.rule-code { font-family: ui-monospace, monospace; font-size: 13px; background: #0d1117; border: 1px solid var(--border); padding: 2px 7px; border-radius: 4px; color: var(--text); overflow-wrap: anywhere; word-break: break-word; }
  .chip-row { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
  .rule-chip { flex: 1 1 auto; max-width: 100%; min-width: 0; display: flex; align-items: center; gap: 10px; background: #1c2128; border: 1px solid #363d46; border-radius: 8px; padding: 8px 12px; font-size: 13px; transition: border-color 0.1s, background 0.1s; }
  .rule-chip:hover { border-color: #58a6ff; background: #232a35; }
  .rule-chip code { font-family: ui-monospace, monospace; font-size: 13px; color: var(--text); min-width: 0; }
  .rule-chip .hits-pill { margin-left: auto; }
  .rule-chip .action-icon, .rule-chip .hits-pill, .rule-chip .del-btn { flex: none; }
  button.review-btn { background: #6e40c9; }
  button.review-btn:hover { background: #8957e5; }
  button.review-btn:disabled { opacity: 0.65; cursor: wait; }
  .u-agy { --u: #33d17a; } .u-claude { --u: #c061cb; } .u-codex { --u: #3584e4; }
  .u-copilot { --u: #33c7de; } .u-openrouter { --u: #e5a50a; }
  .u-status { text-transform: none; letter-spacing: 0; font-size: 12px; }
  .u-provider { margin-bottom: 18px; }
  .u-provider .panel-title > span:first-child { display: inline-flex; align-items: center; gap: 8px; color: var(--text); }
  .u-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--u); }
  /* One grid for all providers; each card is a subgrid, so text columns are
     as wide as their longest content in any card and the bar takes the rest. */
  .u-grid { display: grid; grid-template-columns: max-content max-content minmax(60px, 1fr) max-content max-content max-content; font-size: 13px; }
  .u-provider, .u-card { grid-column: 1 / -1; display: grid; grid-template-columns: subgrid; }
  .u-provider > .panel-title { grid-column: 1 / -1; }
  .u-card { padding: 4px 0; }
  .u-cell { display: flex; align-items: center; padding: 9px 16px; white-space: nowrap; border-top: 1px solid #21262d; }
  .u-cell.u-first { border-top-color: var(--border); }
  .u-th { font-weight: 500; font-size: 11.5px; color: var(--muted); padding: 8px 16px 6px; border-top: 0; }
  .u-c-model { grid-column: 1; font-weight: 600; align-items: flex-start; }
  .u-th.u-c-model { font-weight: 500; }
  .u-c-window { grid-column: 2; }
  .u-c-bar { grid-column: 3; }
  .u-c-used { grid-column: 4; justify-content: flex-end; font-variant-numeric: tabular-nums; }
  .u-c-pace { grid-column: 5; justify-content: flex-end; font-variant-numeric: tabular-nums; }
  .u-c-resets { grid-column: 6; justify-content: flex-end; text-align: right; }
  .u-c-rest { grid-column: 3 / -1; }
  .u-c-full { grid-column: 1 / -1; border-top: 0; min-width: 0; }
  .u-clip { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
  .u-group-row { grid-column: 1 / -1; display: none; }
  .u-track { position: relative; flex: 1; height: 10px; border-radius: 5px; background: #21262d; overflow: hidden; }
  .u-track span { position: absolute; top: 0; bottom: 0; }
  .u-elapsed { left: 0; background: rgba(139, 148, 158, 0.16); }
  .u-fill { left: 0; background: var(--u); }
  .u-over { background: #f85149; }
  .u-mark { width: 2px; margin-left: -1px; background: #e6edf3; opacity: 0.75; }
  .u-used { font-weight: 600; }
  .text-danger { color: #f85149; } .text-warn { color: var(--amber); } .u-dim { color: var(--muted); }
  .u-when { color: var(--muted); font-size: 11.5px; margin-left: 6px; }
  .u-alert { font-size: 11.5px; text-transform: none; letter-spacing: 0; color: #ffa198; background: rgba(218, 54, 51, 0.16); border: 1px solid rgba(248, 81, 73, 0.35); border-radius: 999px; padding: 1px 8px; }
  .u-heading { margin-bottom: 16px; }
  /* No data (not logged in, not measured lately): greyed out, listed last. */
  .u-provider.u-off { --u: #6e7681; opacity: 0.6; }
  .u-provider.u-off .panel-title > span:first-child { color: var(--muted); }
  .u-chart-cell { flex-direction: column; align-items: stretch; gap: 3px; min-width: 100px; }
  .u-chart { display: block; width: 100%; height: 27px; background: #0d1117; border: 1px solid #21262d; border-radius: 4px; overflow: hidden; }
  .u-chart .u-ch-future { fill: rgba(139, 148, 158, 0.07); }
  .u-chart .u-ch-grid { stroke: #21262d; stroke-width: 1; }
  .u-chart .u-ch-pace { stroke: #8b949e; stroke-width: 1; stroke-dasharray: 3 3; opacity: 0.6; }
  .u-chart .u-ch-area { fill: var(--u); opacity: 0.22; }
  .u-chart .u-ch-line { fill: none; stroke: var(--u); stroke-width: 1.5; stroke-linejoin: round; }
  /* Sections sit 24px apart in list and grid view alike, whether they end in a card or the empty state. */
  .session-section + .session-section { margin-top: 24px; }
  .session-section > .card:last-child { margin-bottom: 0; }
  .session-reviews > summary { display: list-item; cursor: pointer; user-select: none; font-weight: 700; }
  .session-reviews > summary:hover { color: var(--text); }
  .session-card {
    --session-action-height: 32px;
    display: grid; grid-template-columns: minmax(0, 1fr) fit-content(65%);
    grid-template-rows: auto minmax(var(--session-action-height), auto);
    width: 100%; align-items: center; gap: 6px 8px; padding: 10px 13px 9px; text-align: left;
  }
  .session-active-card { position: relative; }
  .session-open { position: absolute; inset: 0; background: transparent; }
  .session-action { position: relative; z-index: 1; }
  .session-card > .session-action { grid-area: 2 / 2; justify-self: end; }
  .session-card .session-terminal-actions { gap: 6px; }
  .session-card-actions { display: inline-flex; align-items: center; gap: 6px; }
  .session-continue-row { display: flex; flex-wrap: wrap; gap: 6px; }
  .session-continue-row[hidden] { display: none; }
  .session-continue-pill {
    display: inline-flex; align-items: center; gap: 6px; max-width: 100%;
    padding: 3px 8px; border-radius: 6px; font-size: 12.5px;
    color: var(--text); background: #21262d; border: 1px solid var(--border);
  }
  .session-continue-pill span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .session-continue-pill button {
    border: 0; background: transparent; color: var(--muted); cursor: pointer;
    padding: 0 4px; font-size: 14px; line-height: 1;
  }
  .session-continue-pill button:hover { color: #ffa198; }
  .session-new-prompt-wrap { position: relative; }
  .session-create-btn {
    position: absolute; top: 50%; right: 6px; transform: translateY(-50%);
    display: none; align-items: center; justify-content: center;
    height: 28px; padding: 0 10px; border: 1px solid var(--border); border-radius: 5px;
    background: #21262d; color: var(--text); font-size: 12px; line-height: 1; cursor: pointer;
  }
  .session-create-btn:hover { background: #30363d; }
  .session-launch-form.has-continue .session-new-prompt-wrap .session-prompt:placeholder-shown:enabled ~ .session-create-btn {
    display: inline-flex;
  }
  .session-launch-form.has-continue .session-new-prompt-wrap .session-prompt:placeholder-shown:enabled {
    padding-right: 76px;
  }
  .session-overflow { position: relative; display: none; }
  .session-overflow[hidden] { display: none; }
  .session-overflow-toggle { min-width: 32px; padding: 6px; }
  .session-overflow-toggle svg { width: 16px; height: 16px; display: block; }
  .session-overflow-menu {
    position: absolute; right: 0; top: calc(100% + 4px); z-index: 30;
    min-width: 148px; padding: 4px; background: var(--card);
    border: 1px solid var(--border); border-radius: 8px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
    display: flex; flex-direction: column; gap: 2px;
  }
  .session-overflow-menu[hidden] { display: none; }
  .session-overflow-menu button {
    width: 100%; justify-content: flex-start; text-align: left;
    border: 0; background: transparent; padding: 7px 10px;
    border-radius: 6px; white-space: nowrap;
  }
  .session-overflow-menu button:hover { background: #21262d; }
  .session-card:has(.session-overflow-menu:not([hidden])) { position: relative; z-index: 15; }
  /* The session bar keeps Close (and Done in copy mode); Select, ttyd and Fork in… are in its menu. */
  .session-terminal-bar .session-overflow:not([hidden]) { display: inline-flex; }
  .session-terminal-bar .session-overflow-toggle:not([hidden]) { min-width: 32px; padding: 0 6px; }
  .session-terminal-bar .session-overflow-menu button:not([hidden]) { justify-content: flex-start; height: auto; padding: 7px 10px; }
  @media (max-width: 640px) {
    .session-continue-inline { display: none; }
    .session-overflow:not([hidden]) { display: inline-flex; }
  }
  button.session-action, .session-action > button, .session-overflow-toggle { line-height: 16px; min-height: var(--session-action-height); }
  .session-trash-icon {
    display: block; width: 15px; height: 15px; fill: none;
    stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round;
  }
  .session-open:focus-visible { outline: 2px solid #58a6ff; outline-offset: 2px; }
  button.session-delete-toggle,
  button.session-grid-open { margin-left: auto; min-width: 36px; min-height: 32px; padding: 6px 10px; }
  button.session-delete-toggle svg,
  button.session-grid-open svg { width: 18px; height: 18px; }
  button.session-grid-open[aria-pressed="true"] { background: #30363d; border-color: #8b949e; color: var(--text); }
  /* Holds an invisible "Reopen" with the button's padding, border and font, so it takes
     exactly the Reopen button's box: the grid columns, the title's wrapping and the card
     height stay the same when the trash toggles delete mode, even with scaled text. */
  .session-delete-check {
    display: grid; align-items: center; pointer-events: none;
    min-height: var(--session-action-height); padding: 7px 12px; border: 1px solid transparent;
    font-size: 13px; font-weight: 400; line-height: 16px;
  }
  .session-delete-check > * { grid-area: 1 / 1; }
  .session-delete-sizer { visibility: hidden; white-space: nowrap; }
  .session-checkbox {
    justify-self: end;
    display: flex; align-items: center; justify-content: center; flex: none;
    /* The negative margins keep the 16px text line, not the box, in charge of the height,
       and put the box 10px from the card edge, as before. */
    width: 20px; height: 20px; margin: -2px -3px -2px 0; border: 2px solid var(--muted); border-radius: 4px; color: #fff;
    transition: background 0.1s, border-color 0.1s;
  }
  .session-checkbox svg { display: block; width: 14px; height: 14px; fill: none; stroke: currentColor; stroke-width: 3; stroke-linecap: round; stroke-linejoin: round; }
  .session-delete-card:hover .session-checkbox { border-color: #ffa198; }
  .session-delete-card { position: relative; }
  .session-delete-card .session-open { cursor: pointer; }
  .session-delete-marked { border-color: var(--red-h); background: rgba(218, 54, 51, 0.12); }
  .session-delete-marked .session-checkbox,
  .session-delete-marked:hover .session-checkbox { background: var(--red); border-color: var(--red); }
  .session-active-card:has(.session-open[aria-pressed="true"]) { border-color: #58a6ff; background: #232a35; }
  .session-pending-card { opacity: 0.65; border-style: dashed; }
  /* After the hover/selected rules (same specificity as the selected rule) so the project color stays on the left edge. */
  .card.session-card.project-edge { border-left-color: rgb(var(--proj-rgb)); }
  /* Higher specificity than the project color above, so the delete mark wins. */
  .session-card.session-delete-marked:has(.session-agent) { border-left-color: var(--red-h); }
  .session-description {
    display: grid; grid-area: 1 / 1 / 3 / -1; grid-template: subgrid / subgrid;
    align-items: center; min-width: 0;
  }
  .session-description > .session-name,
  .session-description > .session-title-row { grid-area: 1 / 1; }
  .session-title-row { display: flex; align-items: center; gap: 8px; min-width: 0; }
  .session-description .session-identity { grid-area: 2 / 1 / 3 / -1; max-width: none; }
  .session-card:has(> .session-action) .session-identity { grid-column-end: 2; }
  .session-meta { position: relative; grid-area: 1 / 2; justify-content: flex-end; min-width: 0; font-variant-numeric: tabular-nums; }
  .session-meta time { white-space: nowrap; }
  .session-activity, .session-pending-label { white-space: nowrap; }
  .session-status-bullet {
    flex: none; display: inline-flex; align-items: center; justify-content: center;
    width: 18px; height: 18px;
  }
  .session-status-icon {
    position: relative; flex: none; display: inline-flex; align-items: center; justify-content: center;
    width: 9px; height: 9px; border-radius: 50%;
  }
  .session-activity--ready .session-status-icon {
    background: var(--green-h); box-shadow: 0 0 0 3px rgba(46, 160, 67, 0.25);
  }
  .session-activity--working .session-status-icon {
    width: auto; height: 9px; border-radius: 0; gap: 2.5px;
  }
  .session-activity--working .session-status-icon > span {
    width: 4px; height: 4px; border-radius: 50%;
    background: var(--blue-h); box-shadow: 0 0 4px rgba(56, 139, 253, 0.45);
    animation: sessionWorkingDot 1.2s ease-in-out infinite;
  }
  .session-activity--working .session-status-icon > span:nth-child(2) { animation-delay: 0.18s; }
  .session-activity--working .session-status-icon > span:nth-child(3) { animation-delay: 0.36s; }
  .session-activity--waiting_for_approval .session-status-icon {
    background: var(--amber); box-shadow: 0 0 0 3px rgba(210, 153, 34, 0.28);
  }
  .session-activity--waiting_for_approval .session-status-icon::after {
    content: ""; position: absolute; inset: 0; border-radius: 50%;
    background: rgba(210, 153, 34, 0.65);
    animation: sessionApprovalPing 1.6s cubic-bezier(0, 0, 0.2, 1) infinite;
  }
  .session-activity--waiting_for_input .session-status-icon {
    width: 10px; height: 10px; background: transparent; border: 2px solid #a371f7;
    box-shadow: 0 0 0 2.5px rgba(163, 113, 247, 0.24);
    animation: sessionInputPulse 2s ease-in-out infinite;
  }
  .session-activity--pending .session-status-icon {
    width: 11px; height: 11px; background: transparent;
    border: 1.5px dashed var(--muted);
    animation: sessionPendingSpin 3s linear infinite;
  }
  /* The open session ended outside the UI: a still, hollow grey ring (Reopening… spins dashed). */
  .session-activity--closed .session-status-icon {
    width: 10px; height: 10px; background: transparent; border: 1.5px solid var(--muted);
  }
  @keyframes sessionWorkingDot {
    0%, 80%, 100% { opacity: 0.35; transform: scale(0.8); }
    40% { opacity: 1; transform: scale(1.15); }
  }
  @keyframes sessionApprovalPing {
    0% { transform: scale(1); opacity: 0.75; }
    70%, 100% { transform: scale(2.2); opacity: 0; }
  }
  @keyframes sessionInputPulse {
    0%, 100% { box-shadow: 0 0 0 2px rgba(163, 113, 247, 0.16); opacity: 0.85; }
    50% { box-shadow: 0 0 0 4.5px rgba(163, 113, 247, 0.36); opacity: 1; }
  }
  @keyframes sessionPendingSpin {
    to { transform: rotate(360deg); }
  }
  @media (prefers-reduced-motion: reduce) {
    .session-activity--working .session-status-icon > span,
    .session-activity--waiting_for_approval .session-status-icon::after,
    .session-activity--waiting_for_input .session-status-icon,
    .session-activity--pending .session-status-icon { animation: none; }
    .session-activity--waiting_for_approval .session-status-icon::after { display: none; }
  }
  .session-launch-controls { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 10px; }
  .session-launch-controls .panel-title { margin: 0; }
  .session-project-filter { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 12px; }
  .session-project-filter[hidden] { display: none; }
  .session-project-filter-buttons { display: contents; }
  .session-project-filter-btn {
    padding: 4px 10px; border: 1px solid var(--border); border-radius: 6px;
    background: transparent; color: var(--muted); font-size: 12px; font-weight: 400;
    line-height: 1.3; white-space: nowrap; transition: background 0.1s, border-color 0.1s, color 0.1s;
  }
  .session-project-filter-btn:hover { background: #21262d; color: var(--text); }
  .session-project-filter-btn[aria-pressed="true"] { background: #21262d; color: var(--text); border-color: #8b949e; }
  .session-project-filter-btn.project-pill {
    color: var(--proj-fg, var(--text));
    background: rgba(var(--proj-rgb, 139, 148, 158), 0.08);
    border-color: rgba(var(--proj-rgb, 139, 148, 158), 0.30);
  }
  .session-project-filter-btn.project-pill:hover {
    background: rgba(var(--proj-rgb, 139, 148, 158), 0.16);
    border-color: rgba(var(--proj-rgb, 139, 148, 158), 0.55);
  }
  .session-project-filter-btn.project-pill[aria-pressed="true"] {
    color: var(--proj-fg, #a5d6ff);
    background: rgba(var(--proj-rgb, 56, 139, 253), 0.24);
    border-color: var(--proj-fg, #388bfd);
    box-shadow: inset 0 0 0 1px rgba(var(--proj-rgb, 56, 139, 253), 0.45);
  }
  .session-project-filter-count { opacity: 0.7; font-variant-numeric: tabular-nums; }
  .session-project-filter-btn:focus-visible { outline: 2px solid var(--proj-fg, #58a6ff); outline-offset: 2px; }
  /* Wide screens have room for bigger, easier-to-hit project pills. */
  @media (min-width: 1024px) {
    .session-project-filter { gap: 8px; }
    .session-project-filter-btn { padding: 7px 16px; font-size: 14px; font-weight: 500; border-radius: 8px; }
  }
  #session-list-status:not(:empty) { margin-bottom: 12px; }
  #session-list-status:empty { display: none; }
  .session-new-title { margin: 0 0 12px; }
  .session-new-title[hidden], .session-launch-form[hidden] { display: none; }
  .session-launch-form { display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; margin-bottom: 16px; }
  /* The left edge takes the color of the project the session will start in, as on session cards. */
  .card.session-launch-form[class*="project-color-"] { border-left-color: rgb(var(--proj-rgb)); }
  .session-launch-options { display: flex; flex-wrap: wrap; gap: 8px; }
  .session-launch-agents {
    display: inline-flex; flex-wrap: wrap; max-width: 100%;
    border: 1px solid var(--border); border-radius: 6px; overflow: hidden;
    background: #0d1117;
  }
  .session-launch-agents label { position: relative; }
  .session-launch-agents label + label { border-left: 1px solid var(--border); }
  .session-launch-agents input { position: absolute; width: 1px; height: 1px; opacity: 0; }
  .session-launch-agents span {
    display: block; padding: 3px 8px; border: 0; border-radius: 0;
    background: transparent; color: var(--muted); font-size: 11.5px; font-weight: 400;
    line-height: 1.3; white-space: nowrap; cursor: pointer;
  }
  .session-launch-agents span:hover { color: var(--text); background: #161b22; }
  .session-launch-agents input:checked + span { background: #21262d; color: var(--text); }
  .session-launch-agents input:focus-visible + span { outline: 2px solid #58a6ff; outline-offset: -2px; }
  /* Usage colour as a bottom border (header meter thresholds); a used-up agent is struck through. */
  .session-launch-agents label.pace-roomy span { box-shadow: inset 0 -1px 0 #58a6ff; }
  .session-launch-agents label.pace-ok span { box-shadow: inset 0 -1px 0 #3fb950; }
  .session-launch-agents label.pace-ahead span { box-shadow: inset 0 -1px 0 var(--amber); }
  .session-launch-agents label.pace-far-ahead span { box-shadow: inset 0 -1px 0 #f85149; }
  .session-launch-agents label.agent-preset-exhausted span { text-decoration: line-through; opacity: 0.5; }
  .session-launch-agents input:disabled + span { cursor: not-allowed; background: transparent; color: var(--muted); }
  .session-launch-form select {
    width: 100%; padding: 8px; border: 1px solid var(--border); border-radius: 6px;
    background: var(--bg); color: var(--text); font: inherit;
  }
  .session-directory-picker { position: relative; min-width: 0; }
  .session-directory-custom { display: flex; gap: 4px; align-items: stretch; position: relative; }
  .session-directory-custom[hidden] { display: none; }
  .session-directory-custom input {
    flex: 1; min-width: 0; width: 100%; padding: 8px; border: 1px solid var(--border); border-radius: 6px;
    background: var(--bg); color: var(--text); font: 13px ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .session-directory-custom input:focus { outline: 2px solid #c9d1d9; outline-offset: -2px; }
  .session-dir-suggestions {
    position: absolute; top: calc(100% + 4px); left: 0; right: 0; z-index: 20;
    list-style: none; margin: 0; padding: 4px; max-height: 220px; overflow-y: auto;
    background: var(--card); border: 1px solid var(--border); border-radius: 6px;
    box-shadow: 0 8px 24px #0008;
  }
  .session-dir-suggestions[hidden] { display: none; }
  .session-dir-suggestions li {
    padding: 6px 8px; border-radius: 4px; cursor: pointer;
    font: 12.5px ui-monospace, SFMono-Regular, Menlo, monospace;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .session-dir-suggestions li:hover, .session-dir-suggestions li.active {
    background: #388bfd22; color: #a5d6ff;
  }
  #session-terminal {
    --terminal-gap: clamp(8px, 2vw, 28px);
    --preview-padding: 6px;
    position: fixed; z-index: 9;
    inset: calc(var(--header-height, 60px) + var(--terminal-gap)) var(--terminal-gap)
      calc(var(--queue-bar-height) + var(--terminal-gap));
    display: flex; flex-direction: column; min-height: 0; overflow: hidden;
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    box-shadow: 0 12px 40px #0008;
    /* Until the terminal is measured the window is as wide as the content column. */
    width: min(calc(var(--preview-grid-width, calc(var(--content-width) - 2 * var(--preview-padding) - 2px)) + 2 * var(--preview-padding) + 2px),
      calc(100% - 2 * var(--terminal-gap)));
    margin-inline: auto;
  }
  #session-terminal[hidden] { display: none; }
  .session-terminal-bar { display: flex; align-items: center; gap: 8px; padding: 9px 10px 10px; border-bottom: 1px solid var(--border); }
  .session-terminal-bar button:not([hidden]) { display: inline-flex; align-items: center; justify-content: center; gap: 4px; height: 32px; padding: 0 12px; }
  #session-terminal-close { width: 32px; padding: 0; font-size: 20px; line-height: 1; }
  .session-terminal-bar .panel-title { flex: 1; margin: 0; min-width: 0; flex-wrap: nowrap; justify-content: flex-start; gap: 6px; }
  .session-terminal-bar .pill { text-transform: none; letter-spacing: normal; }
  .session-terminal-bar button.project-pill:not([hidden]) { height: auto; padding: 2px 7px; border-radius: 4px; font-weight: 400; line-height: inherit; }
  .session-terminal-bar button.project-pill:hover { filter: brightness(1.25); }
  .session-terminal-bar button.project-pill:focus-visible { outline: 2px solid var(--proj-fg, #58a6ff); outline-offset: 2px; }
  /* The project pill always shows in full; the agent pill and the session name shrink instead. */
  .session-identity { display: flex; align-items: center; gap: 6px; min-width: 0; max-width: 60%; }
  .session-path { flex: none; white-space: nowrap; }
  .session-agent, .session-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .session-name {
    font: 400 13px Arial, sans-serif; color: var(--text);
    letter-spacing: normal; text-transform: none;
  }
  /* The preview of all active sessions sits in the page in place of their cards, and on wide
     screens grows past the content column (centered on it) to fit more terminal per tile. */
  #session-grid {
    --grid-width: min(calc(100vw - 32px), 1800px);
    width: max(100%, var(--grid-width));
    margin-inline: min(0px, calc((100% - var(--grid-width)) / 2));
    margin-bottom: 24px;
  }
  #session-grid[hidden] { display: none; }
  /* Without tiles the placeholder keeps to the content column, as in the list view. */
  #session-grid:has(> .session-grid-body[data-count="0"]) { width: auto; margin-inline: 0; }
  /* Columns grow no wider than a terminal at full font size (--grid-col-max, measured in JS);
     the leftover width is split around them, so the tiles stay side by side, centered. */
  .session-grid-body {
    --grid-col: minmax(0, var(--grid-col-max, var(--content-width)));
    display: grid; gap: 10px; justify-content: center;
    /* A fixed count: auto-fit would count columns by their maximum width, not the one they can shrink to. */
    grid-template-columns: repeat(3, var(--grid-col));
    grid-auto-rows: clamp(200px, 32vh, 330px);
  }
  .session-grid-body[data-count="1"] { grid-template-columns: var(--grid-col); grid-auto-rows: clamp(300px, 60vh, 640px); }
  .session-grid-body[data-count="2"] { grid-template-columns: repeat(2, var(--grid-col)); grid-auto-rows: clamp(300px, 55vh, 560px); }
  .session-grid-body[data-count="4"] { grid-template-columns: repeat(2, var(--grid-col)); }
  /* Empty grid: size the row to the placeholder so it matches the list-view empty state. */
  .session-grid-body[data-count="0"] { grid-template-columns: 1fr; grid-auto-rows: auto; }
  .session-grid-empty { grid-column: 1 / -1; }
  .session-grid-tile {
    position: relative; display: flex; flex-direction: column; min-width: 0; min-height: 0;
    margin-bottom: 0; padding: 0; overflow: hidden;
    background: #1c2128; border: 1px solid #363d46; border-left-width: 3px;
    border-radius: 8px; transition: border-color 0.1s, background 0.1s, opacity 0.3s;
  }
  /* A tile with no terminal drawn yet (starting or loading) is no wider than the content column,
     even when other tiles' terminals have made the grid's columns wider. */
  .session-grid-tile:has(> .session-grid-tile-body > .session-grid-preview:empty) {
    width: 100%; max-width: var(--content-width); justify-self: center;
  }
  .session-grid-tile:hover { border-color: #58a6ff; background: #232a35; }
  .session-grid-tile:has(.session-open:focus-visible) { border-color: #58a6ff; }
  .card.session-grid-tile.project-edge { border-left-color: rgb(var(--proj-rgb)); }
  .session-grid-tile > .session-open { z-index: 2; }
  .session-grid-tile-head {
    flex: none; display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 7px 10px; border-bottom: 1px solid var(--border); min-width: 0;
  }
  .session-grid-tile-head .session-title-row,
  .session-grid-tile-head .session-name { min-width: 0; flex: 1; }
  .session-grid-tile-head .session-identity { flex: none; max-width: 50%; }
  /* Above the tile-wide open button; the menu opens down over the preview. */
  .session-grid-tile-head .session-overflow { display: inline-flex; flex: none; z-index: 3; }
  .session-grid-tile-head .session-overflow-toggle { min-width: 28px; min-height: 26px; padding: 3px 5px; }
  .session-grid-tile-head .session-overflow-menu button { height: auto; }
  .session-grid-tile-body {
    position: relative; flex: 1; min-height: 0; display: flex; flex-direction: column;
    background: #0d1117; overflow: hidden; pointer-events: none;
  }
  .session-grid-status {
    margin: 0; padding: 6px 10px; font-size: 12px; color: var(--muted); flex: none;
  }
  .session-grid-status:empty { display: none; }
  .session-grid-preview {
    flex: 1; min-height: 0; overflow: hidden; padding: 4px 6px; background: #0d1117;
  }
  .session-grid-preview .xterm { width: max-content; overflow: clip; font-variant-ligatures: none; font-feature-settings: "liga" 0, "calt" 0; font-kerning: none; }
  .session-grid-preview .xterm-viewport { overflow: hidden; }
  /* A session still starting: the terminal panel it will become, greyed out. */
  .session-grid-tile--pending {
    opacity: 0.65; border-style: dashed;
    animation: sessionGridTileOpen 0.35s cubic-bezier(0.2, 0, 0, 1) both;
  }
  .session-grid-tile--pending:hover { border-color: #363d46; background: #1c2128; }
  @keyframes sessionGridTileOpen {
    from { opacity: 0; transform: scale(0.96); }
    to { opacity: 0.65; transform: none; }
  }
  @media (prefers-reduced-motion: reduce) {
    .session-grid-tile--pending { animation: none; }
  }
  @media (max-width: 1100px) {
    .session-grid-body { grid-template-columns: repeat(2, var(--grid-col)); }
  }
  @media (max-width: 720px) {
    .session-grid-body,
    .session-grid-body[data-count="1"],
    .session-grid-body[data-count="2"],
    .session-grid-body[data-count="4"] {
      grid-template-columns: 1fr; grid-auto-rows: clamp(200px, 36vh, 320px);
    }
  }
  .session-terminal-content { display: flex; flex-direction: column; flex: 1; min-height: 0; }
  .session-preview { flex: 1; min-height: 0; overflow: auto; scrollbar-gutter: stable; background: #0d1117; padding: var(--preview-padding); }
  .session-preview .xterm { width: max-content; overflow: clip; }
  /* The DOM renderer fits each glyph to its cell by measuring it alone; ligatures such as "fl"
     and kerning change the drawn width and leave gaps or overlaps in the grid. */
  .session-preview .xterm { font-variant-ligatures: none; font-feature-settings: "liga" 0, "calt" 0; font-kerning: none; }
  .session-preview .xterm-viewport { overflow-y: hidden; }
  /* Copy mode: a frozen plain-text snapshot of the screen, selectable natively on touch devices too. */
  .session-copy {
    display: block; flex: 1; min-height: 0; width: 100%; margin: 0; padding: var(--preview-padding);
    border: 0; border-radius: 0; outline: none; resize: none; overflow: auto; scrollbar-gutter: stable; white-space: pre;
    background: #0d1117; color: #e6edf3; font-size: 15px; line-height: 1.2;
    -webkit-text-size-adjust: none; text-size-adjust: none;
    font-variant-ligatures: none; font-feature-settings: "liga" 0, "calt" 0; font-kerning: none;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", "Liberation Mono", monospace;
  }
  .session-input { position: relative; flex: none; padding: 6px; border-top: 1px solid var(--border); }
  /* Copy mode: Done replaces the session bar's actions, and Select all / Copy / Done
     replace the prompt and its keys. */
  #session-copy-done-top, .session-input .session-copy-actions { display: none; }
  #session-terminal.copy-mode .session-terminal-actions > :not(#session-copy-done-top) { display: none; }
  #session-terminal.copy-mode #session-copy-done-top { display: inline-flex; }
  #session-terminal.copy-mode .session-input > :not(.session-copy-actions) { display: none; }
  #session-terminal.copy-mode .session-input .session-copy-actions { display: flex; gap: 6px; }
  .session-copy-actions button { flex: 1; min-height: 38px; padding: 8px 12px; font-size: 15px; line-height: 20px; }
  /* Terminal keys for touch devices; they only make sense, and only fit, while the prompt is empty. */
  .session-keys { position: absolute; top: 50%; right: 12px; transform: translateY(-50%); display: none; gap: 4px; }
  .session-input .session-prompt:placeholder-shown:enabled ~ .session-keys { display: flex; }
  .session-input .session-prompt:placeholder-shown:enabled { padding-right: 240px; }
  /* Phones lack room for the hint beside the keys; the placeholder stays so :placeholder-shown works. */
  @media (max-width: 640px) { #session-input::placeholder { color: transparent; } }
  .session-keys button {
    width: 30px; height: 28px; padding: 0; border: 1px solid var(--border); border-radius: 5px;
    background: #21262d; color: var(--text); font-size: 15px; line-height: 1;
  }
  .session-keys button:hover { background: #30363d; }
  .session-keys .session-key-wide { width: 38px; font-size: 12px; }
  /* Drawn rather than typed: the ↲ glyph only fills x-height in most fonts; this one spans cap height. */
  .session-keys .key-glyph {
    width: 0.62em; height: 0.75em; margin-left: 3px; vertical-align: baseline; overflow: visible;
    fill: none; stroke: currentColor; stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round;
  }
  /* Glyph-only Enter key: as narrow as the arrow keys, with the glyph centred. */
  .session-keys .session-key-glyph .key-glyph { margin-left: 0; }
  /* A closed session: its last screen dims, and one Reopen key replaces the terminal keys. */
  #session-terminal.session-closed .session-preview { opacity: 0.55; }
  #session-terminal.session-closed .session-keys { display: none; }
  .session-reopen-key {
    position: absolute; top: 50%; right: 12px; transform: translateY(-50%); display: none;
    height: 28px; padding: 0 10px; border: 1px solid var(--border); border-radius: 5px;
    background: #21262d; color: var(--text); font-size: 13px; line-height: 1;
  }
  .session-reopen-key:hover { background: #30363d; }
  #session-terminal.session-closed .session-input .session-prompt:placeholder-shown:enabled ~ .session-reopen-key { display: block; }
  #session-terminal.session-closed .session-input .session-prompt:placeholder-shown:enabled { padding-right: 90px; }
  .session-prompt {
    display: block; width: 100%; padding: 8px; border: 1px solid var(--border); border-radius: 6px;
    max-height: min(calc(10lh + 18px), 30dvh); overflow-y: auto; resize: none;
    background: var(--bg); color: var(--text); font: inherit; font-size: 16px; line-height: 20px;
  }
  .session-prompt::placeholder { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .session-terminal-actions { display: flex; align-items: center; gap: 12px; }
  .session-terminal-bar .session-terminal-actions { flex: none; gap: 6px; white-space: nowrap; }
  .session-prompt:focus { outline: 2px solid #c9d1d9; outline-offset: -2px; }
  .session-prompt:disabled { opacity: 0.5; cursor: not-allowed; }
  .session-terminal-status a { color: #58a6ff; }
  .session-terminal-status { margin: 0; padding: 4px 12px; color: var(--muted); }
  .session-terminal-status:empty { display: none; }
  @media (max-width: 640px) {
    .session-activity {
      position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
      overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
    }
    .session-launch-options { grid-template-columns: 1fr; }
    .session-terminal-bar {
      display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 6px 8px;
    }
    #session-terminal-close { grid-area: 1 / 1; }
    .session-terminal-bar .panel-title { grid-area: 1 / 2; }
    .session-terminal-bar .session-identity { grid-area: 2 / 1 / 3 / -1; max-width: none; }
    .session-terminal-bar .session-terminal-actions { grid-area: 1 / 3; white-space: nowrap; }
  }
  /* Header usage strip: one meter per model group. */
  /* Name + tabs on the left, usage strip on the right; the strip keeps all
     meters together on the first row if they fit, otherwise starts on a new
     row and lets individual meters wrap across lines. */
  .head-main { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 20px; }
  header h1, header .tabs { flex: none; white-space: nowrap; }
  /* Meters start at 116px, which decides the wrapping, then grow into free
     space up to 160px; --hu-n is the meter count (renderHeaderUsage). */
  .hu { flex: 1 0 auto; max-width: min(100%, calc(var(--hu-n, 1) * 168px - 8px)); display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .hu[hidden] { display: none; }
  .hu-meter { flex: 1 0 auto; position: relative; width: 116px; max-width: 160px; height: 26px; padding: 0; border-radius: 6px; background: #21262d; color: var(--text); font-family: inherit; border: 1px solid var(--border); overflow: hidden; cursor: pointer; }
  .hu-meter:hover { border-color: #8b949e; }
  /* Headroom (agent score below pace), as the summary line's green / blue dots. */
  .hu-meter.pace-roomy, .hu-meter.pace-roomy:hover { border-color: #58a6ff; }
  .hu-meter.pace-ok, .hu-meter.pace-ok:hover { border-color: #3fb950; }
  .hu-meter.pace-ahead, .hu-meter.pace-ahead:hover { border-color: var(--amber); }
  .hu-meter.pace-far-ahead, .hu-meter.pace-far-ahead:hover { border-color: #f85149; }
  /* Only the usage table is shown, framed like a popover. */
  .hu-pop { position: fixed; z-index: 40; width: min(720px, calc(100vw - 16px)); pointer-events: none; }
  .hu-pop[hidden] { display: none; }
  .hu-pop .u-provider { margin-bottom: 0; }
  .hu-pop .u-provider > .panel-title { display: none; }
  .hu-pop .u-card { margin: 0; border-color: #8b949e; box-shadow: 0 10px 30px rgba(0, 0, 0, 0.5); }
  .hu-meter > span { position: absolute; top: 0; bottom: 0; }
  .hu-fill { left: 0; background: var(--u); opacity: 0.45; }
  .hu-over { background: #f85149; opacity: 0.55; }
  .hu-mark { width: 1px; background: #e6edf3; opacity: 0.25; }
  .hu-meter > .hu-text { left: 0; right: 0; display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 0 8px; font-size: 12px; font-weight: 600; white-space: nowrap; text-shadow: 0 1px 2px rgba(0, 0, 0, 0.8); font-variant-numeric: tabular-nums; }
  /* One visible line: when space runs out the window label wraps out of sight
     first, then the name gets an ellipsis; the percentage is never cut. */
  .hu-label { flex: 0 1 auto; min-width: 0; height: 16px; line-height: 16px; display: flex; flex-wrap: wrap; column-gap: 4px; overflow: hidden; }
  .hu-name { max-width: 100%; overflow: hidden; text-overflow: ellipsis; }
  .hu-label small { font-weight: 400; color: var(--muted); }
  .hu-used { flex: none; }
  .hu .u-track { height: 6px; border-radius: 3px; }
  /* Phones: dot + tabs on the first row, all meters on one compact second row.
     The host name hides there to make room for the tabs (it is in the page
     title and stays for screen readers); wider screens show it. */
  @media (max-width: 640px) {
    header h1 .host-name { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
    .head-main { flex-wrap: nowrap; gap: 12px; }
    .hu { width: 100%; max-width: 100%; flex-wrap: nowrap; gap: 6px; }
    .hu-meter { flex: 1 1 0; min-width: 0; width: auto; max-width: none; height: 22px; border-radius: 5px; }
    .hu-meter > .hu-text { gap: 4px; padding: 0 6px; font-size: 11px; }
  }
  @media (max-width: 640px) {
    /* Model names move to a row above their windows; Pace and dates go. */
    .u-cell { padding-left: 10px; padding-right: 10px; }
    .u-c-model, .u-c-pace, .u-when, .u-status { display: none; }
    .u-group-row { display: flex; font-weight: 600; padding-top: 10px; padding-bottom: 2px; border-top-color: var(--border); }
    .u-cell.u-first { border-top: 0; }
  }
  /* Pills, the session button and the tool name differ in height; centre them on one axis. */
  .queue-request .card-head > div:first-child { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0; }
  .request-session {
    display: inline-block; max-width: min(28ch, 45vw); padding: 1px 8px;
    font-size: 12px; font-weight: 500; line-height: 1.5; color: var(--text);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .review-box { margin: 8px 0 4px; padding: 8px 10px; background: rgba(110, 64, 201, 0.12); border: 1px solid rgba(137, 87, 229, 0.4); border-radius: 6px; font-size: 12.5px; color: #d2a8ff; }
  .pill.python { background: rgba(55, 118, 171, 0.25); color: #79b8ff; border-color: rgba(55, 118, 171, 0.6); }
  .py-script, .queue-content pre.py-script, .call-cmd, .queue-content pre.call-cmd { max-height: calc(7.25em + 22px); overflow: hidden; white-space: pre-wrap; overflow-wrap: anywhere; }
  .py-script { border-left: 3px solid rgba(55, 118, 171, 0.7); }
  .copy-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 2px 0 8px; }
  .copy-meta { margin-left: auto; }
  /* Log tiles: compact, with the same space above the head as below the copy bar. */
  .card.log-card { padding: 10px 14px; margin-bottom: 8px; }
  .log-card .card-head { margin-bottom: 6px; }
  .log-card pre { margin: 0 0 6px; }
  .log-card .copy-bar { margin: 0; }
  .copy-btn { font-size: 11.5px; padding: 3px 8px; }
  .test-result { min-width: 0; overflow: hidden; padding: 10px 12px; border-radius: 6px; border: 1px solid var(--border); display: flex; flex-direction: column; gap: 6px; }
  .test-result > div { min-width: 0; overflow: hidden; }
  .queue-request-details .test-result > div { overflow-wrap: anywhere; }
  .test-result.approved { border-color: rgba(63, 185, 80, 0.6); background: rgba(63, 185, 80, 0.08); }
  .test-result.denied { border-color: rgba(248, 81, 73, 0.6); background: rgba(248, 81, 73, 0.08); }
  /* Decision-source labels in History. */
  .pill.dl { font-size: 11px; vertical-align: 1px; }
  .dl-rule { color: #79c0ff; border-color: rgba(56, 139, 253, 0.5); background: rgba(56, 139, 253, 0.12); }
  .dl-prior { color: #56d4dd; border-color: rgba(57, 197, 207, 0.5); background: rgba(57, 197, 207, 0.12); }
  .dl-ai-review { color: #d2a8ff; border-color: rgba(137, 87, 229, 0.5); background: rgba(137, 87, 229, 0.14); }
  .dl-click { color: #c9d1d9; border-color: var(--border); background: #21262d; }
  .dl-lazy { color: #e3b341; border-color: rgba(210, 153, 34, 0.5); background: rgba(210, 153, 34, 0.14); }
  .dl-new-rule, .dl-new-12h { color: #7ee787; border-color: rgba(63, 185, 80, 0.5); background: rgba(63, 185, 80, 0.12); }
  .verdict-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
  .auto-decide { display: inline-flex; align-items: center; gap: 8px; font-size: 12.5px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .auto-decide button { padding: 2px 10px; font-size: 12px; font-weight: 400; }
  .full-cmd-box { margin: 8px 0; padding: 8px 10px; background: rgba(110, 118, 129, 0.08); border: 1px dashed var(--border); border-radius: 6px; }
  .full-cmd-box summary { cursor: pointer; font-size: 11.5px; color: var(--muted); user-select: none; }
  .full-cmd-box pre { margin: 6px 0 0; max-height: 180px; overflow-y: auto; opacity: 0.9; white-space: pre-wrap; overflow-wrap: anywhere; }
  .queue-request-details pre:is(.call-cmd, .py-script), .queue-request-details .full-cmd-box pre {
    max-height: none; overflow: visible;
  }
  /* With a review verdict, the script gives way first, scrolling on its own, so a long script
     cannot push the verdict out of a short panel; the verdict shows whole up to half the panel. */
  .queue-request-details:has(> .test-result) { display: flex; flex-direction: column; overflow: hidden; }
  .queue-request-details:has(> .test-result) > * { flex-shrink: 0; }
  .queue-request-details:has(> .test-result) > :is(pre.py-script, pre.call-cmd, .full-cmd-box[open]) {
    flex-shrink: 1; overflow-y: auto; overscroll-behavior: contain;
  }
  .queue-request-details:has(> .test-result) > :is(pre.py-script, pre.call-cmd) { min-height: 32px; }
  .queue-request-details:has(> .test-result) > .full-cmd-box[open] { min-height: 64px; }
  .queue-request-details:has(> .test-result) > .test-result {
    flex-shrink: 0; min-height: 56px; max-height: calc(var(--queue-max-height) / 2);
    overflow-y: auto; overscroll-behavior: contain;
  }
  .queue-request-details > .test-result > div { flex-shrink: 0; }
  .projects-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
  .projects-header .panel-title { margin: 0; }
  .project-form { display: flex; flex-direction: column; gap: 10px; }
  .project-form label { display: flex; flex-direction: column; gap: 5px; font-size: 12px; font-weight: 600; color: var(--muted); }
  .project-field { display: flex; flex-direction: column; gap: 5px; }
  .project-form input[type="text"] {
    width: 100%; padding: 8px; border: 1px solid var(--border); border-radius: 6px;
    background: var(--bg); color: var(--text); font: inherit; font-weight: 400;
  }
  .project-form input[type="text"]:focus { outline: 2px solid #c9d1d9; outline-offset: -2px; }
  #project-host-field[hidden] { display: none; }
  .project-host-combo { position: relative; }
  .project-host-btn {
    width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px;
    background: var(--bg); color: var(--text);
    font: 13px ui-monospace, SFMono-Regular, Menlo, monospace;
    text-align: left; cursor: pointer;
    transition: border-color 0.1s;
  }
  .project-host-btn:hover { border-color: #484f58; }
  .project-host-btn:focus-visible { outline: 2px solid #c9d1d9; outline-offset: -2px; }
  .project-host-val { display: inline-flex; align-items: center; gap: 8px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .project-host-placeholder { color: var(--muted); font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; }
  .project-host-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--muted); flex: none; }
  .project-host-dot.online { background: #3fb950; }
  .project-host-chevron { color: var(--muted); width: 14px; height: 14px; flex: none; transition: transform 0.12s; }
  .project-host-combo.open .project-host-chevron { transform: rotate(180deg); }
  .project-host-menu {
    position: absolute; top: calc(100% + 4px); left: 0; right: 0; z-index: 20;
    list-style: none; margin: 0; padding: 4px; max-height: 220px; overflow-y: auto;
    background: var(--card); border: 1px solid var(--border); border-radius: 6px;
    box-shadow: 0 8px 24px #0008;
  }
  .project-host-menu[hidden] { display: none; }
  .project-host-menu li {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 7px 9px; border-radius: 4px; cursor: pointer;
    font: 12.5px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text);
  }
  .project-host-menu li:hover, .project-host-menu li.active { background: #388bfd22; color: #a5d6ff; }
  .project-host-menu li.selected { background: #21262d; }
  .project-host-menu li.selected:hover, .project-host-menu li.selected.active { background: #388bfd22; color: #a5d6ff; }
  .project-host-item-main { display: inline-flex; align-items: center; gap: 8px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .project-host-check { color: #58a6ff; font-size: 12px; flex: none; }
  .project-host-empty { padding: 7px 9px; font-size: 12.5px; color: var(--muted); }
  .project-dir-add-row { display: flex; gap: 8px; align-items: center; }
  .project-dir-add-row .session-directory-custom { flex: 1; min-width: 0; position: relative; }
  .project-dir-add-row input[type="text"] { font: 13px ui-monospace, SFMono-Regular, Menlo, monospace; }
  .project-dir-list { display: flex; flex-wrap: wrap; gap: 6px; }
  .project-dir-list:empty { display: none; }
  .project-dir-chip {
    display: inline-flex; align-items: center; gap: 6px; max-width: 100%;
    padding: 3px 8px; border-radius: 6px; background: #21262d; border: 1px solid var(--border);
    font: 12.5px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text);
  }
  .project-dir-chip span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .project-dir-chip button {
    padding: 0 4px; background: transparent; color: var(--muted); font-size: 14px; line-height: 1;
  }
  .project-dir-chip button:hover { color: #ffa198; }
  .project-dir-chip .repo-state, .session-dir-suggestions .repo-state { color: var(--muted); font-size: 11.5px; }
  .session-dir-suggestions .repo-state { margin-left: 8px; }
  .project-dir-chip .repo-state.failed { color: #ffa198; }
  .project-card-dirs .project-dir-chip { padding: 2px 7px; }
  .project-form-actions { display: flex; align-items: center; gap: 8px; }
  .project-field-label { display: block; margin-bottom: 5px; font-size: 12px; font-weight: 600; color: var(--muted); }
  .project-color-picker { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .project-form label.project-color-option { position: relative; flex-direction: row; gap: 0; cursor: pointer; }
  .project-color-option input { position: absolute; opacity: 0; width: 1px; height: 1px; }
  .project-color-swatch { display: block; width: 24px; height: 24px; border-radius: 50%; background: rgb(var(--proj-rgb)); border: 2px solid transparent; box-shadow: inset 0 0 0 2px var(--card); }
  .project-color-option.not-in-random-draw .project-color-swatch { filter: grayscale(0.45); opacity: 0.7; }
  .project-color-option input:checked + .project-color-swatch { border-color: var(--text); }
  .project-color-option input:focus-visible + .project-color-swatch { outline: 2px solid #c9d1d9; outline-offset: 2px; }
  .project-form-error { margin: 0; font-size: 12.5px; color: #ff7b72; }
  .project-form-error:empty { display: none; }
  .project-card {
    position: relative; background: #1c2128; border-color: #363d46;
    padding: 10px 14px;
    transition: border-color 0.1s, background 0.1s;
    cursor: pointer;
  }
  .project-card:focus-visible { outline: 2px solid #58a6ff; outline-offset: 2px; }
  .project-card:hover { border-color: #58a6ff; background: #232a35; }
  .card.project-card.project-edge { border-left-color: rgb(var(--proj-rgb)); }
  .project-edit-btn { margin-left: auto; min-height: 28px; padding: 4px 10px; }
  .project-card-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
  .project-card-name { font-size: 15px; font-weight: 600; color: var(--text); overflow-wrap: anywhere; }
  .project-delete-btn { position: relative; z-index: 1; line-height: 16px; min-height: 28px; padding: 4px 8px; }
  .project-card-dirs {
    display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px 12px;
    justify-items: start; margin-top: 12px;
  }
  @media (min-width: 720px) {
    .project-card-dirs { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  .project-card-dirs .pill {
    font: 12px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text);
    max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  #vm-repos-list:empty, #vm-repos-empty[hidden] { display: none; }
  #vm-repos-list .pill { padding: 2px 7px; border: 0; border-radius: 4px; }
  .project-card-dirs-empty { margin-top: 12px; font-size: 12px; color: var(--muted); }
  body.setup-onboarding header { justify-content: center; }
  body.setup-onboarding header .tabs,
  body.setup-onboarding #header-usage,
  body.setup-onboarding #header-usage-fallback,
  body.setup-onboarding #hu-pop,
  body.setup-onboarding #queue-panel { display: none !important; }
  body.setup-onboarding .head-main { width: min(760px, 100%); }
  body.setup-onboarding #app { max-width: 760px; margin: clamp(24px, 6vh, 56px) auto; padding: 0 16px; }
  .setup-page { display: grid; gap: 16px; }
  .setup-intro h2 { margin: 4px 0 6px; font-size: 24px; line-height: 1.25; }
  .setup-intro p { margin: 0; color: var(--muted); }
  .setup-page > .card, #setup-project .card { margin: 0; padding: 16px; }
  .setup-onboarding-card { border-color: var(--accent, #1f6feb); }
  .setup-onboarding-card h2 { margin: 0 0 6px; font-size: 18px; line-height: 1.3; }
  .setup-onboarding-card > p.meta { margin: 0 0 12px; font-size: 13px; }
  .setup-onboarding-card > :last-child { margin-bottom: 0; }
  @media (max-width: 640px) {
    body.setup-onboarding #app { margin-top: 16px; }
  }
  .setup-options { display: grid; gap: 14px; margin: 14px 0; padding: 14px; border: 1px solid var(--border); border-radius: 6px; }
  .setup-ram-label { display: flex; justify-content: space-between; gap: 12px; }
  .setup-ram-slider { width: 100%; accent-color: var(--blue-h); }
  .setup-ram-warning { color: var(--red-h); accent-color: var(--red-h); }
  .setup-agent-options { display: grid; grid-template-columns: repeat(auto-fit, minmax(135px, 1fr)); gap: 8px; border: 0; margin: 0; padding: 0; }
  .setup-agent-options legend { margin-bottom: 8px; font-weight: 600; }
  .setup-agent-option { display: flex; align-items: center; gap: 8px; }
  .setup-agent-option input { accent-color: var(--blue-h); }
  .setup-agent-option:has(input:disabled) { opacity: 0.5; cursor: not-allowed; }
  .setup-steps { display: grid; gap: 10px; margin: 14px 0; }
  .setup-step { display: grid; grid-template-columns: 28px 1fr auto; align-items: center; gap: 10px; padding: 10px; border: 1px solid var(--border); border-radius: 6px; }
  .setup-step.is-done { border-color: rgba(63, 185, 80, 0.5); }
  .setup-step-number { display: grid; place-items: center; width: 24px; height: 24px; border-radius: 50%; background: #30363d; font-weight: 700; }
  .setup-step.is-done .setup-step-number { background: #238636; }
  .setup-step strong { display: block; }
  .setup-step .meta { display: block; margin-top: 3px; }
  .setup-actions { display: flex; justify-content: flex-end; gap: 8px; }
  .setup-log-panel { margin-top: 16px; font-size: 13px; }
  .setup-logs { max-height: 220px; overflow: auto; margin: 6px 0 0; padding: 10px; border: 1px solid var(--border); border-radius: 6px; background: #0d1117; color: #c9d1d9; font: 12px/1.4 ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap; }
  @media (max-width: 600px) {
    .setup-step { grid-template-columns: 28px 1fr; }
    .setup-step > :last-child { grid-column: 2; justify-self: start; }
  }
  .vm-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
  .vm-gauges { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 14px 18px; margin: 14px 0 2px; }
  .vm-gauge { min-width: 0; }
  .vm-gauge-top { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
  .vm-gauge-label { font: 11px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--muted); letter-spacing: 0.04em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .vm-gauge-val { font: 600 15px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text); font-variant-numeric: tabular-nums; }
  .vm-gauge-val small { font-size: 11px; font-weight: 400; color: var(--muted); margin-left: 1px; }
  .vm-gauge-track { height: 3px; margin-top: 5px; background: var(--border); border-radius: 2px; overflow: hidden; }
  .vm-gauge-fill { height: 100%; background: var(--blue-h); border-radius: 2px; transition: width 0.4s ease; }
  .vm-gauge.warn .vm-gauge-fill { background: var(--amber); }
  .vm-gauge.crit .vm-gauge-fill { background: var(--red-h); }
  .vm-gauge-sub { margin-top: 4px; font: 11px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .vm-gauge-text.first { grid-column-start: 1; }
  .vm-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  .vm-actions button:disabled { opacity: 0.42; cursor: not-allowed; }
  .vm-term-host { background: #0d1117; border: 1px solid var(--border); border-radius: 6px; padding: 6px; min-height: 320px; overflow: hidden; margin-top: 10px; }
  .vm-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 10px; }
  .vm-row[hidden], .vm-login-box[hidden], .vm-term-host[hidden] { display: none; }
  .vm-row input { flex: 1 1 200px; min-width: 0; background: #0d1117; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 6px 10px; font-size: 13px; }
  .vm-pubkey { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; background: #0d1117; border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; word-break: break-all; color: #c9d1d9; margin-top: 8px; }
  .vm-auth-list { font-size: 13px; }
  .vm-auth-row { display: flex; align-items: center; gap: 9px; min-height: 42px; border-top: 1px solid var(--border); list-style: none; }
  .vm-auth-row strong { flex: none; }
  .vm-auth-row button { margin-left: auto; padding: 4px 10px; font-size: 12px; }
  summary.vm-auth-row { cursor: pointer; }
  summary.vm-auth-row::-webkit-details-marker { display: none; }
  summary.vm-auth-row::after { content: ""; flex: none; width: 7px; height: 7px; margin: -4px 1px 0; border: solid var(--muted); border-width: 0 1.5px 1.5px 0; transform: rotate(45deg); }
  details[open] > summary.vm-auth-row::after { margin-top: 4px; transform: rotate(225deg); }
  .vm-auth-dot { flex: none; box-sizing: border-box; width: 8px; height: 8px; border-radius: 50%; border: 2px solid var(--muted); }
  .vm-auth-dot.ok { border-color: #3fb950; background: #3fb950; }
  .vm-auth-dot.off { border-color: var(--amber); }
  .vm-auth-account { flex: 1; min-width: 0; text-align: right; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .vm-git-current-email:not(:empty)::before { content: " · "; }
  @media (max-width: 640px) { .vm-git-current-email { display: none; } }
  .vm-auth-state { color: var(--muted); }
  .vm-auth-state.off { color: var(--amber); }
  .vm-auth-more { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin: 0; padding: 0 0 12px 17px; }
  .vm-auth-more button { padding: 4px 10px; font-size: 12px; }
  .or-settings { display: grid; gap: 10px; margin: 0; padding: 0 0 12px 17px; }
  .or-settings .vm-row { margin-top: 0; }
  .or-settings button { padding: 4px 10px; font-size: 12px; }
  .or-settings label { flex: none; color: var(--muted); }
  .or-model-picker { position: relative; flex: 1 1 200px; min-width: 0; }
  .or-model-picker input { width: 100%; }
  .or-model-suggestions {
    position: absolute; top: calc(100% + 4px); left: 0; right: 0; z-index: 20;
    list-style: none; margin: 0; padding: 4px; max-height: min(220px, 30dvh); overflow-y: auto;
    background: var(--card); border: 1px solid var(--border); border-radius: 6px;
    box-shadow: 0 8px 24px #0008;
  }
  .or-model-suggestions[hidden] { display: none; }
  .or-model-suggestions li {
    padding: 6px 8px; border-radius: 4px; cursor: pointer;
    font: 12.5px ui-monospace, SFMono-Regular, Menlo, monospace;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .or-model-suggestions li:hover, .or-model-suggestions li.active { background: #388bfd22; color: #a5d6ff; }
  .vm-row input.or-budget { flex: 0 0 90px; }
  .or-preset { display: flex; align-items: center; gap: 8px; min-height: 32px; }
  .or-preset .meta { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  #vm-auth-msg:empty { display: none; }
  .vm-details { margin-top: 8px; }
  .vm-details summary { cursor: pointer; font-size: 12.5px; color: var(--muted); }
  .vm-card-dim { opacity: 0.45; pointer-events: none; }
  .vm-login-box { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--border); }
  .vm-login-code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 20px; font-weight: 700; letter-spacing: 0.12em; padding: 6px 12px; background: #0d1117; border: 1px solid var(--border); border-radius: 6px; color: #3fb950; }
  a.vm-login-link { display: inline-block; text-decoration: none; padding: 7px 14px; border-radius: 6px; background: var(--green); color: #fff; font-size: 13px; font-weight: 600; }
  a.vm-login-link:hover { background: var(--green-h); }
  .vm-state-ready { background: rgba(46, 160, 67, 0.2); color: #3fb950; }
  .vm-state-building, .vm-state-booting, .vm-state-provisioning, .vm-state-stopping { background: rgba(210, 153, 34, 0.2); color: var(--amber); }
  .vm-state-error { background: rgba(248, 81, 73, 0.2); color: var(--red-h); }
  .app-download { margin: 0; text-align: center; font-size: 13px; }
  .app-download a { color: var(--muted); }
  #vm-config-details > summary { justify-content: space-between; min-height: 0; border-top: 0; }
  #vm-config-details[open] > summary { margin-bottom: 12px; }
  #vm-msg:empty { display: none; }
  .vm-config-editor { width: 100%; min-height: 280px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; line-height: 1.45; background: #0d1117; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 10px 12px; resize: vertical; }
  .vm-logs { margin: 0; max-height: 320px; overflow: auto; background: #0d1117; border: 1px solid var(--border); border-radius: 6px; padding: 10px 12px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; line-height: 1.4; white-space: pre-wrap; word-break: break-word; color: #c9d1d9; }
  .vm-pane-toggle { display: inline-flex; }
  .vm-pane-toggle button { border-radius: 0; }
  .vm-pane-toggle button:first-child { border-radius: 6px 0 0 6px; }
  .vm-pane-toggle button:last-child { border-radius: 0 6px 6px 0; margin-left: -1px; }
  .vm-pane-toggle button.active { background: var(--accent, #1f6feb); color: #fff; border-color: var(--accent, #1f6feb); }
  .vm-logs-inline { margin-top: 10px; position: relative; }
  .vm-logs-inline[hidden] { display: none; }
  .vm-logs-inline-head { position: absolute; top: 6px; right: 6px; display: flex; gap: 6px; z-index: 1; }
  .vm-logs-inline:not(.expanded) .vm-logs-inline-head button { background: #0d1117; }
  .vm-logs-inline.expanded .vm-logs-inline-head { position: static; justify-content: flex-end; margin-bottom: 6px; }
  .vm-logs-inline-head button { padding: 2px 8px; font-size: 12px; }
  .vm-logs-inline-head button[hidden] { display: none; }
  .vm-logs-inline .vm-logs { height: 115px; max-height: 115px; padding: 8px 10px; font-size: 11.5px; display: flex; flex-direction: column; }
  /* margin-top:auto bottom-aligns short logs but collapses to 0 on overflow, so scrolling stays intact */
  .vm-logs-inline .vm-logs > span { margin-top: auto; }
  .vm-logs-inline.expanded { position: fixed; inset: 12px; z-index: 50; margin: 0; padding: 12px; background: var(--card); border: 1px solid var(--border); border-radius: 8px; display: flex; flex-direction: column; box-shadow: 0 12px 40px rgba(0, 0, 0, 0.7); }
  .vm-logs-inline.expanded .vm-logs { flex: 1 1 auto; height: auto; min-height: 0; max-height: none; font-size: 12px; }
  .vm-msg { font-size: 13px; margin: 8px 0 0; min-height: 18px; }
  .vm-msg.err { color: var(--red-h); }
  .vm-msg.ok { color: #3fb950; }
</style>
</head>
<body>
<header>
  <div class="head-main">
    <h1><span id="status-dot" class="status-dot" role="status" hidden></span><span class="host-name">__YOLODESK_HOST__</span></h1>
    <div class="tabs">
      <button class="tab active" data-tab="sessions">Sessions</button>
      <button class="tab" data-tab="projects">Projects</button>
      <button class="tab" data-tab="live">Rules</button>
      <button class="tab" data-tab="history">Log</button>
      <button class="tab" data-tab="vm">VM</button>
    </div>
  </div>
  <div id="header-usage" class="hu" aria-label="AI usage" hidden></div>
  <button id="header-usage-fallback" class="tab" data-tab="usage">AI usage</button>
  <div id="hu-pop" class="hu-pop" hidden></div>
</header>
<main id="app"></main>
<section id="queue-panel" class="queue-panel" aria-labelledby="queue-title">
  <div class="queue-inner">
    <h2 id="queue-title" class="panel-title">
      <span id="queue-toggle" class="queue-toggle" role="button" tabindex="0" aria-expanded="true" aria-controls="queue-content">
        <span id="queue-collapse" class="queue-chevron" aria-hidden="true" hidden><svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 6l4.5 4.5L12.5 6"/></svg></span><span id="queue-label">Nothing to review</span>
      </span>
      <span class="queue-controls">
        <label class="auto-toggle" title="Auto-accept requests after 10s idle + 30s countdown (or apply AI review verdict)">
          <input type="checkbox" id="auto-decide-toggle" />
          <span>Auto-accept</span>
        </label>
        <span id="queue-nav" class="queue-nav" hidden>
          <button id="queue-prev" class="ghost" onclick="queueStep(-1)" title="Previous request" aria-label="Previous request">&lsaquo;</button>
          <span id="queue-pos" aria-live="polite"></span>
          <button id="queue-next" class="ghost" onclick="queueStep(1)" title="Next request" aria-label="Next request">&rsaquo;</button>
        </span>
      </span></h2>
    <p id="queue-decision-error" role="status"></p>
    <div id="queue-content" class="queue-content" aria-label="Requests awaiting approval" hidden></div>
  </div>
</section>
<script>
// `initial` until the first fetch: an empty list then says nothing about what exists.
let state = { pending: [], history: [], rules: [], projects: [], initial: true };
let activeTab = 'sessions';
let editingRuleId = null;
let historyRuleFilter = null;
let highlightedRuleId = null;
let highlightTimer = null;
let queueMarkup = null;
let queueDeciding = false;
const reasonDrafts = new Map();
const seededReasons = new Map();  // reason input id -> reviewer reason already pre-filled

function reasonInputId(requestId, subIndex = null) {
  return 'reason-' + requestId + (subIndex === null ? '' : '-sub-' + subIndex);
}

document.getElementById('queue-content').addEventListener('input', event => {
  if (event.target.matches('input.reason')) {
    reasonDrafts.set(event.target.id, event.target.value);
    cancelAutoDecideForInput(event.target.id);
  }
});

document.getElementById('queue-content').addEventListener('keydown', event => {
  if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229 || event.repeat
      || !event.target.matches('.actions input.reason')) return;
  event.preventDefault();
  event.target.closest('.actions').querySelector('button.deny').click();
});

const TAB_PATHS = { live: '/rules', history: '/history', usage: '/ai-usage', sessions: '/sessions', projects: '/projects', vm: '/vm', setup: '/setup' };

// Verdict box for the queue's Review button.
function renderVerdict(decision, reason, stage, extra = '', explanation = '', headExtra = '') {
  const ok = decision === 'approved';
  return `
    <div class="test-result ${ok ? 'approved' : 'denied'}">
      <div class="verdict-head"><span><strong class="status-${esc(decision)}">${ok ? 'LOOKS GOOD' : 'REQUEST CHANGES'}</strong>
        <span class="pill">${esc(stage || '')}</span></span>${headExtra}</div>
      ${explanation ? `<div><strong>Script:</strong> ${esc(explanation)}</div>` : ''}
      ${reason ? `<div>${esc(reason)}</div>` : ''}
      ${extra}
    </div>`;
}

function tabFromPath() {
  if (sessionFromPath()) return 'sessions';
  // The root URL opens Sessions, and /sessions remains its direct link.
  return Object.keys(TAB_PATHS).find(t => TAB_PATHS[t] === location.pathname) || 'sessions';
}

// Switches tabs and keeps the URL in sync; `push` is false when the URL
// already says where we are (page load, back/forward).
function setTab(tab, push = true) {
  if (activeTab === 'sessions' && tab !== 'sessions') rememberOpenSession();
  if (activeTab === 'setup' && tab !== 'setup') {
    if (projectFormOpen) closeProjectForm();
  }
  clearSessionSelection();
  stopSessionsGrid();
  if (tab !== 'projects') clearProjectDirectorySuggestions();
  if (tab !== 'sessions') closeSessionOverflow();
  if (tab !== 'vm') closeVmTerminal();
  // Grid or list is a remembered view, not a place: it has no URL or history entry of its own.
  sessionGridOpen = tab === 'sessions' && prefGet(SESSION_GRID_PREF_KEY) === '1';
  activeTab = tab;
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  if (push && location.pathname !== TAB_PATHS[tab]) history.pushState({ tab }, '', TAB_PATHS[tab]);
  render();
  if (tab === 'usage') fetchUsage();
  if (tab === 'sessions') fetchSessions();
  if (tab === 'vm' || tab === 'setup') fetchVmStatus();
}

document.querySelectorAll('.tab').forEach(btn => {
  btn.onclick = () => {
    historyRuleFilter = null;
    // Coming back from another tab reopens the session left open; a click while
    // already on Sessions still leads to the list.
    const returning = btn.dataset.tab === 'sessions' && activeTab !== 'sessions';
    // A click while the list or grid is already showing drops its project filter.
    if (btn.dataset.tab === 'sessions' && activeTab === 'sessions' && !selectedSession) {
      sessionProjectFilter = '';
      prefSet(SESSION_PROJECT_FILTER_KEY, '');
    }
    setTab(btn.dataset.tab);
    if (returning) reopenRememberedSession();
  };
});

window.addEventListener('popstate', () => {
  historyRuleFilter = null;
  setTab(tabFromPath(), false);
});

let usage = null;
async function fetchUsage() {
  try {
    const res = await fetch('/api/ui/usage');
    usage = await res.json();
  } catch (e) {
    usage = { error: String(e), interval: usage ? usage.interval : 15 };
  }
  renderHeaderUsage();
  renderNewSessionAgentPresets();
  if (activeTab === 'usage') render();
}

// Header strip: one meter per model group, side by side, with the name and
// percentage inside it. Each meter shows the group's window furthest ahead
// of its expected usage; the full table lives in the AI usage tab.
let headerUsageMarkup = null;

// Colour of a usage percentage, shared by the header and the AI usage tab:
// red from 80% used, amber when ahead of the expected (even) pace.
function usageColorClass(used, expected) {
  if (used >= 80) return 'text-danger';
  return expected != null && used > expected ? 'text-warn' : '';
}

// Usage groups a model draws on: provider-wide ("*") ones and those listing a
// model the id names, whole words only; a listed name without a version covers
// every version (groups_for_model in yolodesk.py).
// A group from an agent too old to list its models counts as provider-wide.
function groupsForModel(groups, model) {
  const slug = '-' + String(model || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') + '-';
  const unversioned = slug.replace(/-[0-9]+(?=-)/g, '');
  return groups.filter(g => ('models' in g ? g.models || [] : ['*'])
    .some(m => m === '*' || slug.includes(`-${m}-`) || unversioned.includes(`-${m}-`)));
}

// Names of the AGENT_PRESETS that draw on usage group `group` of provider `key`.
function agentPresetsOfGroup(key, provider, group) {
  return Object.entries(AGENT_PRESETS)
    .filter(([, a]) => a.provider === key && groupsForModel(provider.groups || [], a.model).includes(group))
    .map(([name]) => name);
}


function huMeter(key, name, w, fallback, tip, group = '', score = null) {
  // Hovering shows this model group's AI usage rows in a popover.
  const paceClass = usagePaceClass(score);
  const open = `<button type="button" class="hu-meter u-${esc(key)}${paceClass ? ' ' + paceClass : ''}" data-provider="${esc(key)}" data-group="${esc(group)}" aria-label="${esc(tip)}" onclick="historyRuleFilter = null; setTab('usage')">`;
  if (!w || w.used_percent == null) {
    return open + `<span class="hu-text"><span class="hu-label"><span class="hu-name">${esc(name)}</span></span><span class="hu-used u-dim">n/a</span></span></button>`;
  }
  const clamp = v => Math.max(0, Math.min(100, v));
  const used = clamp(w.used_percent);
  const pace = w.expected_percent == null ? null : clamp(w.expected_percent);
  const onTime = pace == null ? used : Math.min(used, pace);
  return open +
    `<span class="hu-fill" style="width:${onTime}%"></span>` +
    (used > onTime ? `<span class="hu-over" style="left:${onTime}%;width:${used - onTime}%"></span>` : '') +
    (pace != null ? `<span class="hu-mark" style="left:${pace}%"></span>` : '') +
    `<span class="hu-text"><span class="hu-label"><span class="hu-name">${esc(name)}</span>${fallback ? `<small>${esc(fallback)}</small>` : ''}</span>` +
    `<span class="hu-used ${usageColorClass(w.used_percent, w.expected_percent)}">${w.used_percent}%</span></span></button>`;
}

function renderHeaderUsage() {
  const el = document.getElementById('header-usage');
  const data = usage && usage.data;
  const items = [];
  for (const [key, p] of Object.entries((data && data.providers) || {})) {
    const presetNames = Object.keys(AGENT_PRESETS)
      .filter(name => AGENT_PRESETS[name].provider === key);
    if ((presetNames.length || key === 'openrouter') && !presetNames.some(agentPresetAvailable)) continue;
    if (p.error) {
      items.push(huMeter(key, p.name, null, '', p.name + ': ' + p.error));
      continue;
    }
    const groups = (p.groups || []).filter(g => (g.windows || []).length);
    for (const g of groups) {
      // Named after the one agent preset drawing on it, else after the group.
      const presets = agentPresetsOfGroup(key, p, g);
      const name = presets.length === 1 ? presets[0]
        : groups.length === 1 || g.name === 'All models' ? p.name : g.name.replace(/ +models$/i, '');
      const tip = [groups.length === 1 ? p.name : `${p.name} · ${g.name}`].concat(g.windows.map(w => {
        if (w.used_percent == null) return `${w.label}: unavailable`;
        let t = `${w.label}: ${w.used_percent}% used`;
        if (w.budget_usd != null) t += ` (${fmtUsageBudget(w)})`;
        if (w.expected_percent != null) t += `, pace ${w.expected_percent}%`;
        if (w.reset) t += `, resets ${fmtIn(w.reset)} (${fmtWhen(w.reset)})`;
        return t;
      }));
      // Used% minus pace in points, the worse of 5h/7d (ai_usage UsageGroup.score).
      const score = typeof g.score === 'number' ? g.score : null;
      if (score != null) tip.push(`Pace: ${score > 0 ? '+' : ''}${Math.round(score)} pts`);
      // The window furthest ahead of its expected usage, labelled 5h/7d.
      const over = x => x.used_percent == null ? -Infinity : x.used_percent - (x.expected_percent ?? x.used_percent);
      const w = g.windows.reduce((a, b) => (over(b) > over(a) ? b : a));
      items.push(huMeter(key, name, w, { Weekly: '7d', Monthly: '30d' }[w.label] || w.label, tip.join('\\n'), g.name, score));
    }
  }
  const markup = items.join('');
  if (markup === headerUsageMarkup) return;
  headerUsageMarkup = markup;
  el.innerHTML = markup;
  el.style.setProperty('--hu-n', items.length || 1);
  el.hidden = !markup;
  document.getElementById('header-usage-fallback').hidden = Boolean(markup);
  if (huPopKey) showUsagePopover(huPopKey, huPopGroup);  // keep an open popover fresh
}

// Popover under a header meter with that model group's rows from the AI
// usage tab (same markup); a provider-level error shows the whole provider.
let huPopKey = null;
let huPopGroup = '';
let huPopAnchor = null;
function showUsagePopover(key, group, anchor = huPopAnchor) {
  const pop = document.getElementById('hu-pop');
  const p = usage && usage.data && usage.data.providers && usage.data.providers[key];
  if (!p || !anchor || !anchor.isConnected) {
    anchor = [...document.querySelectorAll('#header-usage .hu-meter')]
      .find(m => m.dataset.provider === key && m.dataset.group === group);
    if (!p || !anchor) { hideUsagePopover(); return; }
  }
  huPopKey = key;
  huPopGroup = group;
  huPopAnchor = anchor;
  const shown = group ? { ...p, groups: (p.groups || []).filter(g => g.name === group) } : p;
  const markup = `<div class="u-grid">${usageProvider(key, shown)}</div>`;
  if (pop.innerHTML !== markup) pop.innerHTML = markup;
  pop.hidden = false;
  const r = anchor.getBoundingClientRect();
  const width = pop.offsetWidth;
  pop.style.top = `${Math.round(r.bottom + 8)}px`;
  pop.style.left = `${Math.round(Math.max(8, Math.min(r.left, window.innerWidth - width - 8)))}px`;
}

function hideUsagePopover() {
  huPopKey = null;
  huPopGroup = '';
  huPopAnchor = null;
  document.getElementById('hu-pop').hidden = true;
}

// Only a real mouse hovers: touch browsers fake mouseover on tap, which would
// pop the table up instead of acting as the click (open the AI usage tab).
document.getElementById('header-usage').addEventListener('pointerover', e => {
  if (e.pointerType !== 'mouse') return;
  const meter = e.target.closest('.hu-meter');
  if (meter && meter !== huPopAnchor) showUsagePopover(meter.dataset.provider, meter.dataset.group, meter);
});
document.getElementById('header-usage').addEventListener('pointerout', e => {
  if (e.pointerType !== 'mouse') return;
  const to = e.relatedTarget;
  if (!to || !to.closest || !to.closest('.hu-meter')) hideUsagePopover();
});

// Where a decision came from (decision.labels, set by the server). Records
// without labels (decided before they existed) show none.
const DECISION_LABEL_INFO = {
  'rule': ['rule', 'An existing rule matched'],
  'prior': ['prior accept', 'An earlier Accept (12h) of this exact call matched'],
  'ai-review': ['AI review', 'Decided with an AI review of the script'],
  'click': ['click', 'The operator clicked'],
  'lazy': ['lazy', 'No operator reaction: applied automatically after 30s'],
  'new-12h': ['+ 12h', 'This decision accepted this exact call for 12h (linked below)'],
  'new-rule': ['+ rule', 'This decision created a permanent rule (linked below)'],
};

const GENERATED_REASONS = ['All subcommands matched allow rules', 'All subcommands approved', 'Approved in UI', 'Denied in UI'];
function isGeneratedReason(reason) {
  reason = reason || '';
  return GENERATED_REASONS.includes(reason) || reason.startsWith('Matched rule (')
    || reason.startsWith('Auto-accepted for 12h after') || reason.startsWith('Auto-accepted once after') || reason.startsWith('Auto-accepted after review');
}

function renderDecisionLabels(req) {
  const labels = (req.decision && req.decision.labels) || [];
  return labels.map(l => {
    const [text, tip] = DECISION_LABEL_INFO[l] || [l, ''];
    return ` <span class="pill dl dl-${esc(l)}" title="${esc(tip)}">${esc(text)}</span>`;
  }).join('');
}

// How long the agent waited for the decision (omitted for instant rule matches).
function fmtWaited(req) {
  const d = req.decision || {};
  const ms = Date.parse(d.decided_at) - Date.parse(req.created_at);
  if (isNaN(ms) || ms < 1000) return '';
  const s = Math.round(ms / 1000);
  const text = s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
  return `<span title="Time from request to decision">waited ${text}</span>`;
}

function fmtReset(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  if (isNaN(d)) return null;
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtIn(iso) {
  const ms = Date.parse(iso) - Date.now();
  if (isNaN(ms)) return null;
  if (ms <= 0) return 'now';
  const mins = Math.round(ms / 60000);
  const d = Math.floor(mins / 1440), h = Math.floor(mins % 1440 / 60), m = mins % 60;
  return 'in ' + (d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`);
}

function fmtTime24(d, withSeconds = false) {
  const p = n => String(n).padStart(2, '0');
  const base = `${p(d.getHours())}:${p(d.getMinutes())}`;
  return withSeconds ? `${base}:${p(d.getSeconds())}` : base;
}

function fmtWhen(iso) {
  const d = new Date(iso);
  const time = fmtTime24(d);
  if (d.toDateString() === new Date().toDateString()) return time;
  // Beyond a full week a bare weekday is ambiguous: show the date.
  if (d - Date.now() > 7 * 864e5)
    return d.toLocaleDateString([], { day: 'numeric', month: 'short' }) + ' ' + time;
  return d.toLocaleDateString([], { weekday: 'short' }) + ' ' + time;
}

// Bar: usage in the provider's color (red where it runs ahead of the
// elapsed share of the window), elapsed time shaded, a tick at the pace mark.
function usageBar(used, expected) {
  const clamp = v => Math.max(0, Math.min(100, v));
  used = clamp(used);
  const mark = expected == null ? null : clamp(expected);
  const onTime = mark == null ? used : Math.min(used, mark);
  let html = '';
  if (mark != null) html += `<span class="u-elapsed" style="width:${mark}%"></span>`;
  html += `<span class="u-fill" style="width:${onTime}%"></span>`;
  if (used > onTime) html += `<span class="u-over" style="left:${onTime}%;width:${used - onTime}%"></span>`;
  if (mark != null) html += `<span class="u-mark" style="left:${mark}%"></span>`;
  return `<div class="u-track">${html}</div>`;
}

// The AI usage tab shows bars (usage vs pace) for short windows and charts
// (usage over the window) for 7d+ windows; the header popover shows bars only.
const USAGE_LONG_WINDOW_MS = 7 * 24 * 60 * 60 * 1000;

function isLongUsageWindow(item) {
  const h = item && item.history;
  const start = Date.parse(h && h.start), end = Date.parse(h && h.end);
  if (!isNaN(start) && !isNaN(end) && end > start) {
    return (end - start) >= USAGE_LONG_WINDOW_MS;
  }
  const label = String((item && item.label) || '').trim().toLowerCase();
  if (label === 'weekly' || label === 'monthly') return true;
  const d = label.match(/^(\\d+(?:\\.\\d+)?)\\s*d$/);
  if (d) return parseFloat(d[1]) >= 7;
  const w = label.match(/^(\\d+(?:\\.\\d+)?)\\s*w$/);
  if (w) return parseFloat(w[1]) >= 1;
  return false;
}

// Usage over the window from the server's `history` ({start, end, points:
// [[%, minutes since start], ...] as steps}). X: window start → end,
// nothing right of now; Y: 0–100 % of the quota. A window that has not
// started (0 %, no reset) has no time scale: an empty chart at the start of
// its window (all of it still ahead), with the pace line.
const USAGE_CHART_NS = 'vector-effect="non-scaling-stroke"';
const USAGE_CHART_GRID = [25, 50, 75].map(y => `<line class="u-ch-grid" ${USAGE_CHART_NS} x1="0" x2="100" y1="${y}" y2="${y}"/>`).join('');

function usageChart(item) {
  const h = item.history;
  const start = Date.parse(h && h.start), end = Date.parse(h && h.end);
  if (!h || isNaN(start) || isNaN(end) || end <= start || !Array.isArray(h.points) || !h.points.length) {
    if (item.used_percent !== 0 || item.reset || item.reset_text) return `<span class="u-dim">no history</span>`;
    return `<svg class="u-chart" viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label="${esc(`${item.label}: not started, 0% used`)}">` +
      `<title>Not started: 0% used; the dashed line is the even pace</title>` +
      `<rect class="u-ch-future" x="0" y="0" width="100" height="100"/>${USAGE_CHART_GRID}` +
      `<line class="u-ch-pace" ${USAGE_CHART_NS} x1="0" y1="100" x2="100" y2="0"/></svg>`;
  }
  const clamp = v => Math.max(0, Math.min(100, v));
  const xOf = ms => clamp((ms - start) / (end - start) * 100);
  // Steps: each value holds until the next point.
  const pts = [];
  for (const [v, m] of h.points) {
    const x = xOf(start + m * 60000);
    if (pts.length) pts.push([x, pts[pts.length - 1][1]]);
    pts.push([x, clamp(v)]);
  }
  const line = pts.map(([x, y]) => `${x.toFixed(2)},${(100 - y).toFixed(2)}`).join(' ');
  const nowX = xOf(Date.now());
  const lastX = pts[pts.length - 1][0];
  const used = item.used_percent;
  const ns = USAGE_CHART_NS;
  return `<svg class="u-chart" viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label="${esc(`${item.label}: usage over the window`)}">` +
    `<title>${esc(used)}% used now; the dashed line is the even pace</title>` +
    `<rect class="u-ch-future" x="${nowX.toFixed(2)}" y="0" width="${(100 - nowX).toFixed(2)}" height="100"/>` +
    USAGE_CHART_GRID +
    `<line class="u-ch-pace" ${ns} x1="0" y1="100" x2="100" y2="0"/>` +
    `<polygon class="u-ch-area" points="${pts[0][0].toFixed(2)},100 ${line} ${lastX.toFixed(2)},100"/>` +
    `<polyline class="u-ch-line" ${ns} points="${line}"/></svg>`;
}

// OpenRouter: this week's spending against the budget set in Accounts.
function fmtUsageBudget(item) {
  return `$${Number(item.spent_usd).toFixed(2)} of $${Number(item.budget_usd).toFixed(2)}`;
}

// One grid row of a usage window; `first` marks the first row of a model group,
// `charts` draws 7d+ windows as charts instead of bars.
function usageCells(item, first, charts = false) {
  const cell = (cls, html, attrs = '') => `<div class="u-cell ${cls}${first ? ' u-first' : ''}"${attrs}>${html}</div>`;
  const used = item.used_percent;
  const label = cell('u-c-window', esc(item.label));
  if (used == null) return label + cell('u-c-rest u-dim', 'unavailable');
  const exp = item.expected_percent;
  let reset;
  if (item.reset) reset = `${esc(fmtIn(item.reset))}<span class="u-when">${esc(fmtWhen(item.reset))}</span>`;
  else if (item.reset_text) reset = esc(item.reset_text);
  else reset = `<span class="u-dim">${used === 0 ? 'not started' : 'unknown'}</span>`;
  if (item.budget_usd != null) reset += `<span class="u-when">${esc(fmtUsageBudget(item))}</span>`;
  return label +
    (charts && isLongUsageWindow(item) ? cell('u-c-bar u-chart-cell', usageChart(item))
      : cell('u-c-bar', usageBar(used, exp))) +
    cell(`u-c-used u-used ${usageColorClass(used, exp)}`, used + '%') +
    cell('u-c-pace u-dim', exp == null ? '–' : exp + '%') +
    cell('u-c-resets', reset, item.reset ? ` title="${esc(fmtReset(item.reset))}"` : '');
}

function usageProvider(key, p, charts = false) {
  const groups = p.groups || [];
  // Used-up windows: flag them next to the provider name.
  const exhausted = [];
  for (const g of groups) for (const w of g.windows) {
    if (w.used_percent == null || w.used_percent < 99) continue;
    let t = 'exhausted, resets ' + (w.reset ? fmtWhen(w.reset) : w.reset_text || '?');
    if (groups.length > 1 && g.name !== 'All models') t = g.name + ': ' + t;
    if (!exhausted.includes(t)) exhausted.push(t);
  }
  const alerts = exhausted.map(t => `<span class="u-alert">${esc(t)}</span>`).join(' ');
  let body;
  if (p.error) {
    body = `<div class="u-cell u-c-full u-dim" title="${esc(p.error)}"><span class="u-clip">Unavailable: ${esc(p.error)}</span></div>`;
  } else {
    // Every provider gets the same columns so all cards line up. A lone
    // group named after the provider itself (Codex) covers all its models.
    const modelName = g => groups.length === 1 && [key, p.name.toLowerCase()].includes(g.name.toLowerCase())
      ? 'All models' : g.name;
    body = '<div class="u-cell u-th u-c-model">Models</div><div class="u-cell u-th u-c-window">Window</div>' +
      '<div class="u-cell u-th u-c-bar">Usage</div>' +
      '<div class="u-cell u-th u-c-used">Used</div>' +
      '<div class="u-cell u-th u-c-pace" title="Elapsed share of the window">Pace</div>' +
      '<div class="u-cell u-th u-c-resets">Resets</div>' +
      groups.map(g =>
        `<div class="u-cell u-group-row">${esc(modelName(g))}</div>` +
        g.windows.map((w, i) =>
          (i === 0 ? `<div class="u-cell u-c-model u-first" style="grid-row: span ${g.windows.length}">${esc(modelName(g))}</div>` : '') +
          usageCells(w, i === 0, charts)).join('')).join('');
  }
  return `<section class="u-provider u-${esc(key)}${p.error ? ' u-off' : ''}">` +
    `<h2 class="panel-title"><span><span class="u-dot"></span>${esc(p.name)}</span><span>${alerts}</span></h2>` +
    `<div class="card u-card">${body}</div></section>`;
}

function renderUsage() {
  const u = usage || {};
  const status = [`refreshes every ${u.interval || 15}s`];
  if (u.loading) status.push('refreshing…');
  else if (u.updated_at) status.push('updated ' + fmtTime24(new Date(u.updated_at), true));
  let body;
  // Providers without data, mostly not logged in, go last.
  const providers = Object.entries((u.data && u.data.providers) || {}).sort(([, a], [, b]) => Boolean(a.error) - Boolean(b.error));
  if (u.data) body = '<div class="u-grid">' + providers.map(([k, p]) => usageProvider(k, p, true)).join('') + '</div>';
  else if (u.error && !u.loading) body = `<div class="empty text-danger">Unavailable: ${esc(u.error)}</div>`;
  else body = '';
  return `<h2 class="panel-title u-heading"><span>AI usage</span><span class="u-status">${esc(status.join(' · '))}</span></h2>${body}`;
}

const FAVICON_SHIELD = "M16 2 4 6v9c0 7.5 5.1 13.4 12 15 6.9-1.6 12-7.5 12-15V6z";
let faviconColor;
function setFavicon(pending) {
  const dot = document.getElementById('status-dot');
  const offline = !dot.hidden && !dot.classList.contains('online');
  const color = offline ? '%23f85149' : pending ? '%23d29922' : '%23238636';
  if (color === faviconColor) return;
  faviconColor = color;
  const glyph = offline || pending
    ? "<path d='M16 9v8' stroke='%230d1117' stroke-width='3.4' stroke-linecap='round'/><circle cx='16' cy='22.5' r='2' fill='%230d1117'/>"
    : "<path d='m10 16 4 4 8-8' fill='none' stroke='%23fff' stroke-width='3.2' stroke-linecap='round' stroke-linejoin='round'/>";
  const svg = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><path d='" + FAVICON_SHIELD +
    "' fill='" + color + "'/>" + glyph + "</svg>";
  document.getElementById('favicon').href = 'data:image/svg+xml,' + svg;
}

const HISTORY_FILTERS_STORAGE_KEY = 'yolodesk:history-filters';
const HISTORY_STATUS_MODES = [
  ['all', 'All', 'All statuses'],
  ['approved', 'Approved', 'Approved requests'],
  ['denied', 'Denied', 'Denied requests'],
  ['other', 'Other', 'Expired or cancelled requests'],
];
const HISTORY_SOURCE_MODES = [
  ['all', 'All', 'All decision sources'],
  ['non-rule', 'Non-rule', 'Exclude automatic rule and 12h matches'],
  ['lazy', 'Lazy', 'Auto-decided after 30s idle'],
  ['click', 'Manual', 'Decided manually by clicking'],
  ['ai-review', 'AI review', 'Python scripts with AI review'],
  ['rule', 'Rule', 'Matched a permanent rule or 12h acceptance'],
];

function defaultHistoryFilters() {
  return { status: 'all', source: 'all' };
}

function loadHistoryFilters() {
  const filters = defaultHistoryFilters();
  try {
    const raw = JSON.parse(prefGet(HISTORY_FILTERS_STORAGE_KEY) || '{}');
    if (raw && typeof raw === 'object') {
      if (HISTORY_STATUS_MODES.some(([m]) => m === raw.status)) filters.status = raw.status;
      if (HISTORY_SOURCE_MODES.some(([m]) => m === raw.source)) filters.source = raw.source;
    }
  } catch (e) {}
  return filters;
}

let historyFilters = loadHistoryFilters();

function saveHistoryFilters() {
  prefSet(HISTORY_FILTERS_STORAGE_KEY, JSON.stringify(historyFilters));
}

function setHistoryFilter(key, value) {
  historyFilters[key] = value;
  saveHistoryFilters();
  render();
}

function openRuleHistory(ruleId) {
  historyFilters = defaultHistoryFilters();
  saveHistoryFilters();
  historyRuleFilter = ruleId;
  setTab('history');
}

function clearHistoryRuleFilter() {
  historyRuleFilter = null;
  render();
}

function clearHistoryFilter() {
  historyRuleFilter = null;
  historyFilters = defaultHistoryFilters();
  saveHistoryFilters();
  render();
}

function jumpToRule(ruleId) {
  historyRuleFilter = null;
  highlightedRuleId = ruleId;
  setTab('live');
  const el = document.getElementById('rule-' + ruleId);
  if (el) {
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
  if (highlightTimer) clearTimeout(highlightTimer);
  highlightTimer = setTimeout(() => {
    highlightedRuleId = null;
    const cur = document.getElementById('rule-' + ruleId);
    if (cur) cur.classList.remove('rule-highlight');
  }, 2400);
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function fetchState() {
  const res = await fetch('/api/ui/state');
  if (!res.ok) throw new Error('Could not refresh approvals.');
  state = await res.json();
  applyAgentPresets(state.agent_presets);
  render();
}

async function decide(id, decision, allowAlways = null, prefix = '', subIndex = null, reasonOverride = null, feedbackButton = null) {
  if (queueDeciding) return;
  const reasonEl = document.getElementById(reasonInputId(id, subIndex));
  // The reason box is a deny reason only; approvals never carry a comment.
  const reason = decision === 'denied' ? reasonOverride ?? (reasonEl ? reasonEl.value : '') : '';
  const errorLabel = document.getElementById('queue-decision-error');
  errorLabel.textContent = '';
  const feedbackUntil = performance.now() + 600;
  const actions = feedbackButton?.closest('.actions');
  const disabledControls = actions?.querySelectorAll('button:enabled, input:enabled');
  if (actions) {
    queueDeciding = true;
    autoCurrent = null;
    feedbackButton.textContent = decision === 'denied' ? 'Denied' : 'Accepted';
    actions.classList.add('is-deciding');
    disabledControls.forEach(control => control.disabled = true);
  }
  try {
    const response = await fetch('/api/ui/requests/' + encodeURIComponent(id) + '/decision', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ decision, reason, allow_always: allowAlways, prefix, sub_index: subIndex }),
    });
    if (!response.ok) throw new Error('Could not record the decision.');
    await fetchState();
    if (actions) {
      await new Promise(resolve => setTimeout(resolve, Math.max(0, feedbackUntil - performance.now())));
    }
  } catch (error) {
    errorLabel.textContent = error.message;
  } finally {
    if (actions) {
      queueDeciding = false;
      actions.classList.remove('is-deciding');
      disabledControls.forEach(control => control.disabled = false);
      queueMarkup = null;
      render();
    }
  }
}

async function deleteRule(id) {
  if (editingRuleId === id) editingRuleId = null;
  await fetch('/api/ui/rules/' + encodeURIComponent(id), { method: 'DELETE' });
  await fetchState();
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && editingRuleId) {
    cancelEditRule();
  }
});

function startEditRule(id) {
  editingRuleId = id;
  render();
  const inp = document.getElementById('edit-val-' + id);
  if (inp && !inp.disabled) {
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
  }
}

function cancelEditRule() {
  editingRuleId = null;
  fetchState();
}

async function saveEditRule(id, kind) {
  const action = document.getElementById('edit-action-' + id).value;
  const val = document.getElementById('edit-val-' + id).value.trim();
  const body = { action };
  const reasonEl = document.getElementById('edit-reason-' + id);
  if (reasonEl && action !== 'allow') body.reason = reasonEl.value.trim();
  const modeEl = document.getElementById('edit-mode-' + id);
  if (modeEl) body.mode = modeEl.value;
  if (kind === 'command_prefix' || kind === 'path_prefix' || kind === 'domain') {
    body.prefix = val;
  } else if (kind === 'exact') {
    const rule = state.rules.find(r => r.id === id);
    const key = (rule && rule.arguments && 'CommandLine' in rule.arguments) ? 'CommandLine' : 'command';
    body.arguments = { [key]: val };
  }
  // Bundled rules are read-only: editing one saves a copy as a user rule.
  const source = state.rules.find(r => r.id === id);
  const copy = Boolean(source && source.bundled);
  if (copy) Object.assign(body, { kind, tool: source.tool });
  await fetch('/api/ui/rules' + (copy ? '' : '/' + encodeURIComponent(id)), {
    method: copy ? 'POST' : 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  editingRuleId = null;
  await fetchState();
}

// Expanded full-command boxes stay open across periodic re-renders.
const openScripts = new Set();

function isPython(target) {
  return !!target && target.python_script != null;
}

// Tool label for the card head: inline `python3 -c` scripts show as Python.
// Canonical tool names (`run`, `read`, `edit`, `ask`, ...) keep the raw
// agent-specific tool name in the tooltip when it differs.
const SHELL_TOOL_NAMES = ['run', 'Bash', 'run_command'];
function toolLabel(req, target = req) {
  if (isPython(target)) return `<span class="pill python">Python</span>`;
  const shown = SHELL_TOOL_NAMES.includes(req.tool) ? 'run' : req.tool;
  const raw = req.raw_tool || (shown !== req.tool ? req.tool : '');
  const tip = raw && raw !== shown ? ` title="${esc(raw)}"` : '';
  return `<span${tip}>${esc(shown)}</span>`;
}

// Keep the full source in the DOM; CSS limits the visible preview.
function renderPythonScript(script) {
  return `<pre class="py-script">${esc(script)}</pre>`;
}

const PATH_ARG_KEYS = ['Path', 'file_path', 'path', 'TargetFile', 'DirectoryPath', 'SearchPath'];

function extractPathArg(args) {
  if (!args) return null;
  for (const key of PATH_ARG_KEYS) {
    const val = args[key];
    if (typeof val === 'string' && val.trim()) return val;
  }
  return null;
}

function callSummary(req) {
  const args = req.arguments || {};
  if (typeof args.command === 'string') {
    const label = req.tool === 'apply_patch' ? 'Copy patch' : 'Copy command';
    return { text: args.command, copyText: args.command, copyLabel: label };
  }
  if (typeof args.CommandLine === 'string') {
    return { text: args.CommandLine, copyText: args.CommandLine, copyLabel: 'Copy command' };
  }
  if (req.tool === 'web_search' || req.tool === 'search_web') {
    const doms = args.domain || (Array.isArray(args.allowed_domains) && args.allowed_domains.length ? args.allowed_domains.join(', ') : '');
    const d = doms ? `[${doms}] ` : '';
    const q = String(args.query || '');
    return { text: `${d}${q}`, copyText: q || `${d}${q}`, copyLabel: 'Copy query' };
  }
  if (req.tool === 'web_fetch') {
    const u = args.url || args.Url;
    if (typeof u === 'string' && u) return { text: u, copyText: u, copyLabel: 'Copy URL' };
  }
  if (req.tool === 'webrun') {
    const parts = [];
    for (const [op, items] of Object.entries(args)) {
      if (!Array.isArray(items)) continue;
      for (const it of items) {
        const o = it || {};
        const what = o.q != null ? o.q : (o.ref_id != null ? o.ref_id : JSON.stringify(o));
        parts.push(`${op}: ${what}${o.pattern != null ? ` [${o.pattern}]` : ''}`);
      }
    }
    const d = (req.domains || []).length ? `[${req.domains.join(', ')}${req.domains_unresolved ? ', ?' : ''}] ` : '';
    const text = d + parts.join('\\n');
    return { text, copyText: text, copyLabel: 'Copy call' };
  }
  const p = extractPathArg(args);
  if (p !== null) {
    const s = args.StartLine;
    const e = args.EndLine;
    const pat = args.pattern || args.Query || args.Pattern;
    let text = (s || e) ? `${p} (L${s || 1}-${e || ''})` : p;
    if (typeof pat === 'string' && pat) text += ` [${pat}]`;
    return { text, copyText: p, copyLabel: 'Copy path' };
  }
  const json = JSON.stringify(args, null, 2);
  return { text: json, copyText: json, copyLabel: 'Copy args' };
}

function formatArgs(req) {
  return callSummary(req).text;
}

// Body of a card: the script for Python, otherwise the formatted call.
// `meta` (history: wait and time) goes right-aligned on the copy-button line.
function renderCallBody(req, target, key, meta = '') {
  const info = target === req
    ? callSummary(req)
    : { text: target.command, copyText: target.command, copyLabel: 'Copy command' };
  // Use the full text for copying, including when the history preview is clipped.
  const command = `<pre class="call-cmd">${esc(info.text)}</pre>`;
  let body = isPython(target) ? renderPythonScript(target.python_script) : command;
  // The code of a submitted script is not part of the command, so show both. In the
  // history, a run of an accepted script keeps the code folded: its submission shows it.
  if (isPython(target) && target.script_id) {
    if (target.tool !== 'ypaste' && key.startsWith('h-')) {
      const box = esc('script-' + key);
      body = `<details class="full-cmd-box" ${openScripts.has('script-' + key) ? 'open' : ''} ontoggle="if (this.open) openScripts.add('${box}'); else openScripts.delete('${box}')"><summary>Script</summary>${body}</details>`;
    }
    body = command + body;
  }
  const buttons = [copyBtn(key + '-cmd', info.copyLabel, info.copyText)];
  if (isPython(target)) buttons.push(copyBtn(key + '-py', 'Copy script', target.python_script));
  if (target !== req) buttons.push(copyBtn(key + '-full', 'Copy full command', formatArgs(req)));
  return body + `<div class="copy-bar">${buttons.join('')}${meta ? `<div class="meta copy-meta">${meta}</div>` : ''}</div>`;
}

// Texts behind the copy buttons, by key, so they stay out of the HTML attributes.
const copyTexts = new Map();

function copyBtn(key, label, text) {
  copyTexts.set(key, String(text));
  return `<button class="ghost copy-btn" onclick="copyText('${esc(key)}', this)">${esc(label)}</button>`;
}

async function copyText(key, btn) {
  await writeClipboard(copyTexts.get(key) || '');
  const label = btn.textContent;
  btn.textContent = 'Copied';
  btn.disabled = true;
  setTimeout(() => { btn.textContent = label; btn.disabled = false; }, 1200);
}

async function writeClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (e) {
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
  }
}

// Token bars start in Approve mode; the label toggles a card's bar to Deny
// mode, where a click creates a deny rule with the reason typed below it.
const denyModes = new Set();  // token bar keys in Deny mode

function tokenBarKey(reqId, subIndex = null) {
  return subIndex === null ? reqId : `${reqId}-sub-${subIndex}`;
}

function ruleReasonInputId(reqId, subIndex = null) {
  return 'rule-reason-' + tokenBarKey(reqId, subIndex);
}

function tokenPreviewIdle(deny) {
  return deny
    ? 'Type the reason, then click a token to deny always up to that prefix'
    : 'Hover & click a token to allow always up to that prefix';
}

function highlightTokens(reqId, idx) {
  const bar = document.getElementById('tokens-' + reqId);
  const preview = document.getElementById('preview-' + reqId);
  if (!bar) return;
  const deny = denyModes.has(reqId);
  const btns = bar.querySelectorAll('.token-btn');
  btns.forEach((b, i) => b.classList.toggle('lit', idx >= 0 && i <= idx));
  if (preview) {
    if (idx >= 0 && btns[idx]) {
      preview.textContent = (deny ? 'Click to deny always: ' : 'Click to allow always: ') + btns[idx].dataset.prefix;
    } else {
      preview.textContent = tokenPreviewIdle(deny);
    }
  }
}

function toggleTokenMode(reqId, subIndex = null) {
  const key = tokenBarKey(reqId, subIndex);
  if (denyModes.has(key)) {
    denyModes.delete(key);
  } else {
    denyModes.add(key);
    // Choosing Deny is a decision in progress: stop the auto-accept.
    if (autoCurrent && autoCurrent.reqId === reqId && autoCurrent.subIndex === subIndex) {
      cancelAutoDecide(autoCurrent.key);
    }
  }
  queueMarkup = null;
  render();
  const input = document.getElementById(ruleReasonInputId(reqId, subIndex));
  if (input) input.focus();
}

function tokenClick(btn, reqId, subIndex = null) {
  if (!denyModes.has(tokenBarKey(reqId, subIndex))) {
    decide(reqId, 'approved', 'prefix', btn.dataset.prefix, subIndex);
    return;
  }
  const input = document.getElementById(ruleReasonInputId(reqId, subIndex));
  const reason = input ? input.value.trim() : '';
  if (!reason) {
    if (input) { input.classList.add('invalid'); input.focus(); }
    return;
  }
  decide(reqId, 'denied', 'prefix', btn.dataset.prefix, subIndex, reason);
}

function renderTokenBar(reqId, tokens, prefixes, subIndex = null, approveLabel = 'Approve:') {
  if (!tokens.length || tokens.length !== prefixes.length) return '';
  const domKey = tokenBarKey(reqId, subIndex);
  const deny = denyModes.has(domKey);
  const subArg = subIndex === null ? 'null' : subIndex;
  const buttons = tokens.map((tok, i) =>
    `<button class="token-btn" data-prefix="${esc(prefixes[i])}"
      onmouseenter="highlightTokens('${esc(domKey)}', ${i})"
      onclick="tokenClick(this, '${esc(reqId)}', ${subArg})"
    >${esc(tok)}</button>`
  ).join('');
  const reasonRow = deny
    ? `<div class="rule-reason-row"><input class="reason" id="${esc(ruleReasonInputId(reqId, subIndex))}" placeholder="Deny reason, told to the agent (required)..." oninput="this.classList.remove('invalid')" /></div>`
    : '';
  return `
    <div class="prefix-builder${deny ? ' deny-mode' : ''}" onmouseleave="highlightTokens('${esc(domKey)}', -1)">
      <div class="prefix-label">
        <span id="preview-${esc(domKey)}" class="prefix-preview">${esc(tokenPreviewIdle(deny))}</span>
      </div>
      <div class="token-bar" id="tokens-${esc(domKey)}"><button class="mode-toggle" onclick="toggleTokenMode('${esc(reqId)}', ${subArg})" title="Switch between creating allow and deny rules">${esc(deny ? 'Deny:' : approveLabel)}</button>${buttons}</div>
      ${reasonRow}
    </div>`;
}

function renderReviewBtn(reqId, target, subIndex = null) {
  if (!target || !target.python_script) return '';
  const st = target.review && target.review.status;
  const label = st === 'running' ? 'Reviewing...' : (st === 'done' ? 'Re-review' : 'Review');
  const disabled = st === 'running' ? 'disabled' : '';
  const subArg = subIndex === null ? 'null' : subIndex;
  return `<button class="review-btn" ${disabled} onclick="startReview('${esc(reqId)}', ${subArg})">${label}</button>`;
}

function reviewBy(review) {
  const agent = review?.agent;
  if (agent === 'gpt') return ' by agy (GPT)';
  if (agent === 'claude') return ' by agy (Claude)';
  if (agent === 'gemini') return ' by agy (Gemini)';
  if (agent === 'claude-code') return ' by Claude Code';
  if (agent === 'copilot') return ' by Copilot';
  const paid = { 'or-gpt': 'GPT', 'or-claude': 'Claude', 'or-kimi': 'Kimi' }[agent];
  if (paid) return ` by OpenRouter (${paid})`;
  return agent ? ` by ${agent}` : '';
}

function renderReviewBox(review, autoHtml = '') {
  if (!review) return '';
  const by = reviewBy(review);
  if (review.status === 'running') {
    return `<div class="review-box" title="${esc(review.agent_reason || '')}">⏳ Reviewing${esc(by)}...</div>`;
  }
  if (!review.decision) return `<div class="review-box">🔎 ${esc(review.summary || review.status)}</div>`;
  return renderVerdict(review.decision, review.deny_reason ?? (review.explanation ? '' : review.summary), 'review' + by,
    review.agent_reason ? `<div class="meta">${esc(review.agent_reason)}</div>` : '', review.explanation, autoHtml);
}

// Auto-decision: only the request currently shown in the queue is decided
// automatically, and only while the operator is away. Any mouse or keyboard
// activity over the page stops the countdown; once there has been none for
// AUTO_IDLE_MS, a countdown of AUTO_DECIDE_MS starts. When it fires and the
// next request takes its place, that one gets its own countdown, so a long
// queue is decided one request at a time. Python scripts are auto-decided
// only after a review (its verdict is applied); requests queued by an ask rule
// are denied with that rule's reason; other requests are accepted for 12h
// (exact call). Typing a reason cancels the shown request's
// auto-decision for good.
// The Android app (User-Agent token "yolodesk-app/<version>") defaults
// auto-decide to off: its WebView may run in the background, unseen.
// When the app exposes window.YolodeskPrefs (on-device SharedPreferences bridge),
// preferences are persisted natively; otherwise localStorage is used.
const IN_APP = /\\byolodesk-app\\//.test(navigator.userAgent);
const AUTO_DECIDE_STORAGE_KEY = 'yolodesk:auto-decide';
const NEW_SESSION_RUNTIME_KEY = 'yolodesk:new-session-runtime';
const NEW_SESSION_DRAFT_KEY = 'yolodesk:new-session-draft';
// Agent presets of the New session launcher: name -> {provider, runtime, model}
// (ApprovalHub.agent_presets in yolodesk.py). applyAgentPresets keeps them up to date.
const AGENT_PRESETS = __YOLODESK_AGENT_PRESETS__;
const DEFAULT_AGENT_PRESET = 'copilot';
const AUTO_IDLE_MS = 10000;
const AUTO_DECIDE_MS = 30000;
const autoCancelled = new Set();
const autoFired = new Set();
let autoCurrent = null;  // {key, reqId, subIndex, decision, allowAlways, verb, review, deadline|null}
let lastActivity = Date.now();

function prefGet(key) {
  try {
    if (window.YolodeskPrefs && typeof window.YolodeskPrefs.getItem === 'function') {
      return window.YolodeskPrefs.getItem(key);
    }
  } catch (e) {}
  try {
    return localStorage.getItem(key);
  } catch (e) {}
  return null;
}

function prefSet(key, value) {
  try {
    if (window.YolodeskPrefs && typeof window.YolodeskPrefs.setItem === 'function') {
      window.YolodeskPrefs.setItem(key, String(value));
      return;
    }
  } catch (e) {}
  try {
    localStorage.setItem(key, String(value));
  } catch (e) {}
}

function loadAutoDecidePref() {
  const saved = prefGet(AUTO_DECIDE_STORAGE_KEY);
  if (saved === '1') return true;
  if (saved === '0') return false;
  return !IN_APP;
}

function saveAutoDecidePref(enabled) {
  prefSet(AUTO_DECIDE_STORAGE_KEY, enabled ? '1' : '0');
}

let autoDecideEnabled = loadAutoDecidePref();
const autoDecideToggle = document.getElementById('auto-decide-toggle');
if (autoDecideToggle) {
  autoDecideToggle.checked = autoDecideEnabled;
  autoDecideToggle.addEventListener('change', () => {
    autoDecideEnabled = autoDecideToggle.checked;
    saveAutoDecidePref(autoDecideEnabled);
    if (!autoDecideEnabled) autoCurrent = null;
    noteActivity();
    queueMarkup = null;
    render();
  });
}

function noteActivity() {
  lastActivity = Date.now();
  if (autoCurrent && autoCurrent.deadline !== null) {
    autoCurrent.deadline = null;
    updateAutoCounts();
  }
}
for (const ev of ['mousemove', 'mousedown', 'wheel', 'keydown', 'touchstart']) {
  document.addEventListener(ev, noteActivity, { capture: true, passive: true });
}

// Keyboard shortcut: Shift+A (outside text fields) presses Accept on the
// shown request, i.e. 12h for plain requests, once for Python scripts.
document.addEventListener('keydown', e => {
  if (e.code !== 'KeyA' || !e.shiftKey || e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;
  if (e.target.closest && e.target.closest('input, textarea, select, [contenteditable]')) return;
  const accept = document.querySelector('#queue-content button.approve');
  if (!accept) return;
  e.preventDefault();
  accept.click();
});

function autoAction(req, target, subIndex) {
  if (!autoDecideEnabled || req.status !== 'pending') return null;
  const base = req.id + '#' + (subIndex === null ? '' : subIndex);
  // An ask rule wants a person's consent: without one, the call is denied.
  if (target.ask_rule_id) {
    return { key: base + '@ask', reqId: req.id, subIndex, review: null,
             decision: 'denied', allowAlways: null, verb: 'Auto-deny' };
  }
  if (target.python_script != null) {
    const r = target.review;
    if (!(r && r.status === 'done' && r.decision)) return null;
    const approved = r.decision === 'approved';
    return { key: base + '@' + r.finished_at, reqId: req.id, subIndex, review: r,
             decision: approved ? 'approved' : 'denied', allowAlways: null,
             verb: approved ? 'Auto-accept' : 'Auto-deny' };
  }
  return { key: base, reqId: req.id, subIndex, review: null, once: Boolean(target.one_time),
           decision: 'approved', allowAlways: 'exact', verb: 'Auto-accept' };
}

function renderAutoDecide(action) {
  if (!action) return '';
  if (autoCancelled.has(action.key)) return '<span class="auto-decide u-dim">Auto-decision cancelled</span>';
  return `<span class="auto-decide ${action.decision === 'approved' ? 'status-approved' : 'status-denied'}">` +
    `<span class="auto-count"></span></span>`;
}

// Called by render() with the card now shown; keeps the running countdown
// while the same card stays shown. A newly shown card starts without one;
// autoDecideTick() starts it once the operator has been idle long enough.
function syncAutoCurrent(card) {
  const a = card && card.auto;
  if (!a || autoCancelled.has(a.key) || autoFired.has(a.key)) {
    autoCurrent = null;
    return;
  }
  const deadline = autoCurrent && autoCurrent.key === a.key ? autoCurrent.deadline : null;
  autoCurrent = { ...a, deadline };
}

function cancelAutoDecide(key) {
  autoCancelled.add(key);
  if (autoCurrent && autoCurrent.key === key) autoCurrent = null;
  queueMarkup = null;  // force the queue to re-render without the countdown
  render();
}

// Typing in the shown card's reason box cancels its auto-decision.
function cancelAutoDecideForInput(inputId) {
  if (autoCurrent && reasonInputId(autoCurrent.reqId, autoCurrent.subIndex) === inputId) {
    cancelAutoDecide(autoCurrent.key);
  }
}

// Tab title: pending count with the running auto-action countdown, then the
// host name, e.g. "3 requests (12s) · myhost"; just "myhost" when idle.
const APP_TITLE = document.title || 'yolodesk';
let titlePending = 0;
function updateTitle(now = Date.now()) {
  let title = APP_TITLE;
  if (titlePending) {
    let lead = `${titlePending} ${titlePending === 1 ? 'request' : 'requests'}`;
    if (autoCurrent && autoCurrent.deadline !== null) {
      lead += ` (${Math.max(0, Math.ceil((autoCurrent.deadline - now) / 1000))}s)`;
    }
    title = `${lead} · ${title}`;
  }
  if (document.title !== title) document.title = title;
}

function updateAutoCounts(now = Date.now()) {
  updateTitle(now);
  for (const el of document.querySelectorAll('.auto-count')) {
    if (!autoCurrent || autoCurrent.deadline === null) { el.textContent = ''; continue; }
    const left = Math.max(0, Math.ceil((autoCurrent.deadline - now) / 1000));
    el.textContent = `${autoCurrent.verb} in ${left}s`;
  }
}

async function autoDecideTick() {
  if (!autoDecideEnabled) return;
  const now = Date.now();
  const a = autoCurrent;
  if (a && a.deadline === null && now - lastActivity >= AUTO_IDLE_MS) a.deadline = now + AUTO_DECIDE_MS;
  updateAutoCounts(now);
  if (!a || a.deadline === null || now < a.deadline || autoFired.has(a.key)) return;
  autoFired.add(a.key);
  autoCurrent = null;
  const inputId = reasonInputId(a.reqId, a.subIndex);
  const input = document.getElementById(inputId);
  const typed = input ? input.value : (reasonDrafts.get(inputId) || '');
  const by = reviewBy(a.review);
  let reason;
  // An empty reason lets the server use the ask rule's.
  if (!a.review && a.decision === 'denied') reason = typed;
  else if (!a.review) reason = `Auto-accepted ${a.once ? 'once' : 'for 12h'} after ${AUTO_DECIDE_MS / 1000}s`;
  else if (a.decision === 'approved') reason = `Auto-accepted after review${by}`;
  else reason = typed || a.review.deny_reason || a.review.summary || `Auto-denied after review${by}`;
  try {
    await fetch('/api/ui/requests/' + encodeURIComponent(a.reqId) + '/decision', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision: a.decision, reason, allow_always: a.allowAlways, prefix: '', sub_index: a.subIndex, lazy: true }),
    });
  } catch (e) {}
  await fetchState();
}
setInterval(autoDecideTick, 500);

// Scripts from `ypaste put` and ordinary commands are accepted for 12h; other
// long Python scripts, and calls whose code may change later, once.
function renderApproveActions(reqId, target, subIndex = null) {
  const id = esc(reqId);
  const subArg = subIndex === null ? 'null' : subIndex;
  const submitted = target.tool === 'ypaste';
  const once = !submitted && (target.python_script != null || target.one_time);
  const allowAlways = target.python_script != null ? 'null' : "'exact'";
  const title = submitted ? 'Let agents run this script without arguments for 12h, or until Yolodesk restarts'
    : once ? 'Accept this call once' : 'Accept exact call for 12h';
  return `<button class="approve" onclick="decide('${id}','approved',${allowAlways},'',${subArg},null,this)" title="${title}">Accept${once ? '' : ' (12h)'}</button>`;
}

// What a review of a submitted script is about: the script itself, or a call
// of the accepted script with arguments or in another directory.
function renderScriptNote(target) {
  if (!target.script_id) return '';
  if (target.tool === 'ypaste') return `<div class="ask-rule">Submitted script <code>${esc(target.script_id.slice(0, 12))}</code></div>`;
  const args = target.script_args || [];
  const what = [
    args.length ? `with arguments <code>${args.map(a => esc(JSON.stringify(a))).join(' ')}</code>` : '',
    target.script_moved ? `in another directory: <code>${esc(target.script_cwd || 'unknown')}</code>` : '',
  ].filter(Boolean).join(', ');
  return `<div class="ask-rule">Accepted script <code>${esc(target.script_id.slice(0, 12))}</code>${what ? ' ' + what : ''}</div>`;
}

function askRule(target) {
  return (target.ask_rule_id && state.rules.find(r => r.id === target.ask_rule_id)) || null;
}

// When the reviewer suggests denial, pre-fill only the actionable deny reason;
// otherwise the reason of the ask rule that queued the call.
function suggestedReason(target) {
  const r = target && target.review;
  if (r && r.status === 'done' && r.decision === 'denied') return r.deny_reason ?? r.summary ?? '';
  return (target && askRule(target)?.reason) || '';
}

async function startReview(id, subIndex = null) {
  await fetch('/api/ui/requests/' + encodeURIComponent(id) + '/review', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(subIndex === null ? {} : { sub_index: subIndex }),
  });
}

// Why a call was queued although a broader rule may allow it.
function renderAskRule(target) {
  const rule = askRule(target);
  if (!rule) return '';
  return `<div class="ask-rule">${actionBadge('ask')} Asking because of rule <a href="#rule-${esc(rule.id)}" class="rule-jump-link" onclick="jumpToRule('${esc(rule.id)}');return false;" title="Jump to rule">${esc(ruleDisplayLabel(rule))}</a></div>`;
}

// One entry per decision the user has to make: {key, inputId, html}.
function renderQueue() {
  const cards = [];
  for (const req of state.pending) {
    const liveSession = sessionForRequest(req);
    const sessionLink = renderRequestSession(liveSession);
    const projectPill = renderProjectPill(requestProjectName(req));
    const stalePill = req.status && req.status !== 'pending'
      ? ` <span class="pill status-${esc(req.status)}">${esc(req.status)}</span>`
      : '';
    const subs = (req.subcommands || []).filter(sc => sc.status === 'pending');
    if (subs.length) {
      for (const sc of subs) {
        const tokenBar = sc.python_script != null ? '' : renderTokenBar(req.id, sc.command_tokens || [], sc.command_prefixes || [], sc.index);
        const approveAction = renderApproveActions(req.id, sc, sc.index);
        const auto = autoAction(req, sc, sc.index);
        cards.push({ key: req.id + '#' + sc.index, inputId: reasonInputId(req.id, sc.index), ruleReasonId: ruleReasonInputId(req.id, sc.index), barKey: tokenBarKey(req.id, sc.index), auto, html: `
          <div class="card queue-request">
            <div class="card-head">
              <div>${projectPill}${sessionLink} ${toolLabel(req, sc)} <span class="pill">step ${sc.index + 1}/${req.subcommands.length}</span>${stalePill}</div>
              <div class="meta">${renderAutoDecide(auto)}<span class="req-time" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span></div>
            </div>
            <div class="queue-request-details" tabindex="0" role="region" aria-label="Request details">
              ${renderAskRule(sc)}
              ${renderScriptNote(sc)}
              ${renderCallBody(req, sc, 'q-' + req.id + '-' + sc.index)}
              <details class="full-cmd-box" ${openScripts.has('full-' + req.id) ? 'open' : ''} ontoggle="if (this.open) openScripts.add('full-${esc(req.id)}'); else openScripts.delete('full-${esc(req.id)}')"><summary>Full command</summary><pre>${esc(formatArgs(req))}</pre></details>
              ${renderReviewBox(sc.review)}
              ${tokenBar}
            </div>
            <div class="actions">
              ${approveAction}
              ${renderReviewBtn(req.id, sc, sc.index)}
              <input class="reason" id="${esc(reasonInputId(req.id, sc.index))}" data-suggested="${esc(suggestedReason(sc))}" placeholder="Optional deny reason…" />
              <button class="deny" onclick="decide('${esc(req.id)}','denied',null,'',${sc.index},null,this)">Deny</button>
              <span class="req-time-foot" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span>
            </div>
          </div>` });
      }
      continue;
    }
    const tokenBarLabel = req.path_mode ? `Approve (${req.path_mode}):` : 'Approve:';
    const tokenBar = req.python_script != null ? '' : renderTokenBar(req.id, req.command_tokens || [], req.command_prefixes || [], null, tokenBarLabel);
    const approveAction = renderApproveActions(req.id, req);
    const domainBtn = (req.domains || []).map(dom =>
      `<button class="always" onclick="decide('${esc(req.id)}','approved','domain','${esc(dom)}')">Allow domain: ${esc(dom)}</button>`
    ).join('');
    const allowToolBtn = (tokenBar || domainBtn || req.python_script != null)
      ? ''
      : `<button class="always" onclick="decide('${esc(req.id)}','approved','tool')" title="Allow always: ${esc(req.tool)}">Allow</button>`;
    const auto = autoAction(req, req, null);
    cards.push({ key: req.id, inputId: reasonInputId(req.id), ruleReasonId: ruleReasonInputId(req.id), barKey: tokenBarKey(req.id), auto, html: `
      <div class="card queue-request">
        <div class="card-head">
          <div>${projectPill}${sessionLink} ${toolLabel(req)}${stalePill}</div>
          <div class="meta">${renderAutoDecide(auto)}<span class="req-time" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span></div>
        </div>
        <div class="queue-request-details" tabindex="0" role="region" aria-label="Request details">
          ${renderAskRule(req)}
          ${renderScriptNote(req)}
          ${renderCallBody(req, req, 'q-' + req.id)}
          ${renderReviewBox(req.review)}
          ${tokenBar}
        </div>
        <div class="actions">
          ${approveAction}
          ${domainBtn}
          ${renderReviewBtn(req.id, req)}
          ${allowToolBtn}
          <input class="reason" id="reason-${esc(req.id)}" data-suggested="${esc(suggestedReason(req))}" placeholder="Optional deny reason…" />
          <button class="deny" onclick="decide('${esc(req.id)}','denied',null,'',null,null,this)">Deny</button>
          <span class="req-time-foot" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span>
        </div>
      </div>` });
  }
  return cards;
}

// The queue shows one card at a time. queueKey follows the shown card while
// the list changes; when it disappears (decided), the card that took its
// place is shown, clamped to the end of the list.
let queueKey = null;
let queueIndex = 0;

function currentQueueIndex(cards) {
  const found = cards.findIndex(c => c.key === queueKey);
  queueIndex = found >= 0 ? found : Math.min(queueIndex, Math.max(cards.length - 1, 0));
  queueKey = cards.length ? cards[queueIndex].key : null;
  return queueIndex;
}

function queueStep(delta) {
  if (queueDeciding) return;
  const cards = renderQueue();
  if (!cards.length) return;
  const idx = Math.min(Math.max(currentQueueIndex(cards) + delta, 0), cards.length - 1);
  queueIndex = idx;
  queueKey = cards[idx].key;
  render();
}

function exactRuleSummary(r) {
  const args = r.arguments || {};
  return args.command || args.CommandLine || extractPathArg(args) || args.url || args.Url || args.query || `${r.tool} ${JSON.stringify(args)}`;
}

function formatCommandRule(r) {
  if (r.kind === 'tool') return '*';
  if (r.kind === 'command_prefix' || r.kind === 'path_prefix' || r.kind === 'domain') return (r.prefix || '').trim();
  return exactRuleSummary(r);
}

function ruleDisplayLabel(r) {
  if (!r) return '';
  if (r.kind === 'tool') return r.tool;
  return formatCommandRule(r) || r.tool || r.id;
}

const ICON_PENCIL = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m15 5 4 4M4 20l4-1L20 7a2.8 2.8 0 0 0-4-4L4 15z"/></svg>';
const ICON_COPY = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4V4h11v1"/></svg>';
const ICON_TRASH = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6m4-6v6"/></svg>';
const ICON_CHECK = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>';
const ICON_GRID = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>';
const ICON_MORE = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="5" r="1.5" fill="currentColor"/><circle cx="12" cy="12" r="1.5" fill="currentColor"/><circle cx="12" cy="19" r="1.5" fill="currentColor"/></svg>';

function actionBadge(action) {
  if (action === 'deny') {
    return `<span class="action-icon" title="deny" style="display:inline-flex;align-items:center;justify-content:center;font-size:13px">⛔</span>`;
  }
  if (action === 'ask') {
    return `<span class="action-icon" title="ask" style="display:inline-flex;align-items:center;justify-content:center"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="#d29922" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 6a3 3 0 1 1 4.2 2.7C8.3 9.1 8 9.6 8 10.5M8 13.5v.01"/></svg></span>`;
  }
  return `<span class="action-icon" title="allow" style="display:inline-flex;align-items:center;justify-content:center"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="#3fb950" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M3 8.5l3.5 3.5L13 4.5"/></svg></span>`;
}

function bundledBadge() {
  return '<span class="rule-bundled" title="Shipped with Yolodesk and changed only by updates. Copy and edit it to add your own rule.">bundled</span>';
}

function hitsLink(r) {
  const total = Number(r.hits || 0);
  const recent = Number(r.hits_3d || 0);
  const tip = `Hits: ${recent} in last 3 days / ${total} total · Show history for this rule`;
  return `<a href="#history" class="pill hits-pill hits-link" onclick="openRuleHistory('${esc(r.id)}');return false;" title="${esc(tip)}">${recent}/${total}</a>`;
}

function pathModeOf(r) {
  if (r.mode === 'ro' || r.mode === 'rw') return r.mode;
  const rwTools = new Set(['edit', 'write', 'edit_file', 'write_file', 'write_to_file', 'replace_file_content', 'multi_replace_file_content', 'Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'apply_patch']);
  return rwTools.has(r.tool) ? 'rw' : 'ro';
}

function renderRuleCard(r, editable = false) {
  if (editable && editingRuleId === r.id) {
    const curVal = (r.kind === 'command_prefix' || r.kind === 'path_prefix' || r.kind === 'domain')
      ? (r.prefix || '')
      : r.kind === 'exact'
        ? ((r.arguments && (r.arguments.command || r.arguments.CommandLine)) || '')
        : '*';
    const disabled = r.kind === 'tool' ? 'disabled' : '';
    const curMode = pathModeOf(r);
    const modeSel = r.kind === 'path_prefix'
      ? `<select class="action-sel" id="edit-mode-${esc(r.id)}"><option value="ro" ${curMode === 'ro' ? 'selected' : ''}>ro</option><option value="rw" ${curMode === 'rw' ? 'selected' : ''}>rw</option></select>`
      : '';
    return `
      <div class="card">
        <div class="actions" style="margin-top:0">
          <select class="action-sel" id="edit-action-${esc(r.id)}" onchange="document.getElementById('edit-reason-${esc(r.id)}').hidden = this.value === 'allow'">
            <option value="allow" ${r.action === 'allow' ? 'selected' : ''}>allow</option>
            <option value="ask" ${r.action === 'ask' ? 'selected' : ''}>ask</option>
            <option value="deny" ${r.action === 'deny' ? 'selected' : ''}>deny</option>
          </select>
          ${modeSel}
          <input class="reason" id="edit-val-${esc(r.id)}" value="${esc(curVal)}" ${disabled} onkeydown="if(event.key==='Enter')saveEditRule('${esc(r.id)}','${esc(r.kind)}')" />
          <button class="approve" onclick="saveEditRule('${esc(r.id)}','${esc(r.kind)}')">${r.bundled ? 'Save copy' : 'Save'}</button>
          <button class="ghost" onclick="cancelEditRule()">Cancel</button>
        </div>
        <div class="rule-reason-row">
          <input class="reason" id="edit-reason-${esc(r.id)}" value="${esc(r.reason || '')}" placeholder="Deny reason, told to the agent..." ${r.action === 'allow' ? 'hidden' : ''} onkeydown="if(event.key==='Enter')saveEditRule('${esc(r.id)}','${esc(r.kind)}')" />
        </div>
      </div>`;
  }
  const desc = editable
    ? formatCommandRule(r)
    : (r.kind === 'tool' ? r.tool : `${r.tool} ${JSON.stringify(r.arguments || {})}`);
  const editBtn = editable
    ? `<button class="ghost icon-btn" onclick="startEditRule('${esc(r.id)}')" ${r.bundled
      ? `title="Copy and edit" aria-label="Copy and edit">${ICON_COPY}` : `title="Edit" aria-label="Edit">${ICON_PENCIL}`}</button>`
    : '';
  const modeBadge = r.kind === 'path_prefix'
    ? `<span class="pill mode-${esc(pathModeOf(r))}">${esc(pathModeOf(r))}</span> `
    : '';
  const hitsBadge = hitsLink(r);
  const hl = highlightedRuleId === r.id ? ' rule-highlight' : '';
  const added = fmtRuleAdded(r.created_at);
  const titleAttr = added ? ` title="${esc(added)}"` : '';
  return `
    <div class="card rule-card rule-row${hl}" id="rule-${esc(r.id)}"${titleAttr}>
      <div class="card-head">
        <div class="btn-group">${r.bundled ? bundledBadge() + hitsBadge + editBtn : `${ruleAddedBadge(r)}${hitsBadge}${editBtn}<button class="del-btn icon-btn" onclick="deleteRule('${esc(r.id)}')" title="Delete" aria-label="Delete">${ICON_TRASH}</button>`}</div>
        <div>${actionBadge(r.action)} ${modeBadge}<code class="rule-code">${esc(desc)}</code></div>
      </div>
      ${r.action !== 'allow' && r.reason ? `<div class="rule-reason-text">${esc(r.reason)}</div>` : ''}
    </div>`;
}

function formatTtlLeft(iso) {
  if (!iso) return '';
  const ms = Date.parse(iso) - Date.now();
  if (ms <= 0) return 'expired';
  const mins = Math.ceil(ms / 60000);
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h ? `${h}h ${m}m` : `${m}m`;
}

function fmtDateTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return String(iso);
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${fmtTime24(d, true)}`;
}

function fmtHumanTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return String(iso);
  const time = fmtTime24(d);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return time;
  const opts = d.getFullYear() === now.getFullYear()
    ? { month: 'short', day: 'numeric' }
    : { year: 'numeric', month: 'short', day: 'numeric' };
  return `${d.toLocaleDateString([], opts)}, ${time}`;
}

function fmtRuleAdded(iso) {
  const exact = fmtDateTime(iso);
  return exact ? `Added ${exact}` : '';
}

function ruleAddedBadge(r) {
  const when = fmtHumanTime(r.created_at);
  return when ? `<span class="rule-added">${esc(when)}</span>` : '';
}

const RULE_SORT_STORAGE_KEY = 'yolodesk:rule-sort-mode';
const RULE_SORT_MODES = [
  ['alpha', 'A–Z', 'Sort alphabetically'],
  ['hits3d', 'Hits 3d', 'Sort by matches in the last 3 days'],
  ['hits', 'Hits', 'Sort by total match count (most matched first)'],
  ['newest', 'Newest', 'Sort by date added (newest first)'],
];

function loadRuleSortMode() {
  const saved = prefGet(RULE_SORT_STORAGE_KEY);
  if (RULE_SORT_MODES.some(([m]) => m === saved)) return saved;
  return 'alpha';
}

let ruleSortMode = loadRuleSortMode();

function setRuleSort(mode) {
  ruleSortMode = mode;
  prefSet(RULE_SORT_STORAGE_KEY, mode);
  render();
}

function renderRuleSortBar() {
  return `<span class="sort-pills" role="group" aria-label="Sort rules">` +
    RULE_SORT_MODES.map(([mode, label, tip]) =>
      `<button type="button" class="sort-btn${ruleSortMode === mode ? ' active' : ''}" onclick="setRuleSort('${mode}')" title="${esc(tip)}">${esc(label)}</button>`
    ).join('') + `</span>`;
}

function sortRules(list, labelFn) {
  return [...list].sort((a, b) => {
    if (ruleSortMode === 'hits' || ruleSortMode === 'hits3d') {
      const total = Number(b.hits || 0) - Number(a.hits || 0);
      const recent = Number(b.hits_3d || 0) - Number(a.hits_3d || 0);
      const diff = ruleSortMode === 'hits' ? (total || recent) : (recent || total);
      if (diff) return diff;
    } else if (ruleSortMode === 'newest') {
      const tb = Date.parse(b.created_at || '') || 0;
      const ta = Date.parse(a.created_at || '') || 0;
      if (tb !== ta) return tb - ta;
    }
    return labelFn(a).localeCompare(labelFn(b));
  });
}

function ttlRuleDesc(r) {
  return exactRuleSummary(r);
}

function jumpToRuleSection(id) {
  const el = document.getElementById(id);
  if (!el) return;
  const header = document.querySelector('header');
  const nav = document.querySelector('.rules-nav');
  el.style.scrollMarginTop = `${(header?.offsetHeight || 0) + (nav?.offsetHeight || 0) + 8}px`;
  el.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// Keeps --header-h in step with the sticky header, which grows when it wraps on narrow screens.
function trackHeaderHeight() {
  const header = document.querySelector('header');
  if (!header) return;
  const update = () => document.documentElement.style.setProperty('--header-h', `${header.offsetHeight}px`);
  update();
  if (window.ResizeObserver) new ResizeObserver(update).observe(header);
  else window.addEventListener('resize', update);
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', trackHeaderHeight);
else trackHeaderHeight();

function renderRulesNav(sections, extra = '', ariaLabel = 'Rule sections') {
  if (sections.length < 2 && !extra) return '';
  return `<nav class="rules-nav" aria-label="${esc(ariaLabel)}">` +
    sections.map(([id, label]) =>
      `<button type="button" class="rules-nav-link" onclick="jumpToRuleSection('${id}')">${esc(label)}</button>`
    ).join('') + extra + `</nav>`;
}

async function revokeScript(id) {
  await fetch('/api/ui/scripts/' + encodeURIComponent(id), { method: 'DELETE' });
  await fetchState();
}

// All rules, bundled and 12h ones included, for analysis elsewhere. Accepted
// scripts are not rules and stay out.
function renderRulesExport() {
  if (!state.rules.length) return '';
  copyTexts.set('rules-export', JSON.stringify(state.rules, null, 2));
  return `<button type="button" class="rules-nav-link" style="margin-left:auto" onclick="copyText('rules-export', this)" title="Copy all rules as JSON, without accepted scripts">Copy JSON</button>`;
}

function renderAcceptedScripts(scripts) {
  return `<section id="rules-scripts"><h2 class="panel-title"><span>Accepted scripts (12h or until restart)</span></h2>` + scripts.map(s => {
    const key = 'script-' + s.id;
    return `
      <div class="card rule-card rule-row">
        <div class="card-head">
          <div class="btn-group">${ruleAddedBadge(s)}<span class="pill hits-pill" title="Times fetched to run">${Number(s.runs || 0)}</span><button class="del-btn icon-btn" onclick="revokeScript('${esc(s.id)}')" title="Revoke" aria-label="Revoke">${ICON_TRASH}</button></div>
          <div class="ttl-row"><span class="pill">${esc(formatTtlLeft(s.expires_at))}</span> <code class="rule-code" title="${esc(`${s.id}\\n\\nRuns without arguments in:\\n${s.cwds.join('\\n')}`)}">${esc(s.name)} · ${esc(s.id.slice(0, 12))}</code></div>
        </div>
        <details class="full-cmd-box" ${openScripts.has(key) ? 'open' : ''} ontoggle="if (this.open) openScripts.add('${esc(key)}'); else openScripts.delete('${esc(key)}')"><summary>Script</summary>${renderPythonScript(s.code)}</details>
      </div>`;
  }).join('') + `</section>`;
}

function renderRules() {
  const scripts = [...(state.scripts || [])].sort((a, b) => b.created_at.localeCompare(a.created_at));
  if (!state.rules.length && !scripts.length) {
    return '<div class="empty">No saved rules yet. Approve a prefix, domain, or tool on any request to create one.</div>';
  }
  const ttlRules = sortRules(
    state.rules.filter(r => r.expires_at || r.kind === 'exact'),
    ttlRuleDesc,
  );
  const permRules = state.rules.filter(r => !(r.expires_at || r.kind === 'exact'));

  const isPathRule = r => r.kind === 'path_prefix';
  const isDomainRule = r => r.kind === 'domain';
  const isCommandRule = r => r.tool === 'run' || r.tool === 'run_command' || r.tool === 'Bash' || r.kind === 'command_prefix';
  const pathRules = sortRules(permRules.filter(isPathRule), formatCommandRule);
  const domainRules = sortRules(permRules.filter(isDomainRule), formatCommandRule);
  const cmdRules = sortRules(
    permRules.filter(r => !isPathRule(r) && !isDomainRule(r) && isCommandRule(r)),
    formatCommandRule,
  );
  const toolPills = sortRules(
    permRules.filter(r => !isPathRule(r) && !isDomainRule(r) && !isCommandRule(r)),
    r => r.tool || '',
  );

  let html = '';
  const sortBar = renderRuleSortBar();
  if (toolPills.length) {
    html += `<section id="rules-tools"><h2 class="panel-title"><span>Tools</span>${sortBar}</h2><div class="chip-row">` + toolPills.map(r => {
      const added = fmtRuleAdded(r.created_at);
      const titleAttr = added ? ` title="${esc(added)}"` : '';
      return `
      <span class="rule-chip${highlightedRuleId === r.id ? ' rule-highlight' : ''}" id="rule-${esc(r.id)}" style="flex-grow:${(r.tool || '').length + 18}"${titleAttr}>
        ${actionBadge(r.action)}
        <code class="rule-code">${esc(r.tool)}</code>
        ${r.bundled ? bundledBadge() + hitsLink(r) : `${hitsLink(r)}
        <button class="del-btn icon-btn" onclick="deleteRule('${esc(r.id)}')" title="Delete" aria-label="Delete">${ICON_TRASH}</button>`}
      </span>`;
    }).join('') + `</div></section>`;
  }
  if (pathRules.length) {
    html += `<section id="rules-paths"><h2 class="panel-title"><span>Paths</span>${sortBar}</h2>` + pathRules.map(r => renderRuleCard(r, true)).join('') + `</section>`;
  }
  if (domainRules.length) {
    html += `<section id="rules-domains"><h2 class="panel-title"><span>Domains</span>${sortBar}</h2>` + domainRules.map(r => renderRuleCard(r, true)).join('') + `</section>`;
  }
  if (cmdRules.length) {
    html += `<section id="rules-commands"><h2 class="panel-title"><span>Commands</span>${sortBar}</h2>` + cmdRules.map(r => renderRuleCard(r, true)).join('') + `</section>`;
  }
  if (ttlRules.length) {
    html += `<section id="rules-ttl"><h2 class="panel-title"><span>Approved (12h TTL)</span>${sortBar}</h2>` + ttlRules.map(r => {
      const desc = ttlRuleDesc(r);
      const ttl = formatTtlLeft(r.expires_at);
      const added = fmtRuleAdded(r.created_at);
      const cardTitle = added ? ` title="${esc(added)}"` : '';
      const codeTitle = added ? `${desc}\\n\\n${added}` : desc;
      return `
        <div class="card rule-card rule-row${highlightedRuleId === r.id ? ' rule-highlight' : ''}" id="rule-${esc(r.id)}"${cardTitle}>
          <div class="card-head">
            <div class="btn-group">${ruleAddedBadge(r)}${hitsLink(r)}<button class="del-btn icon-btn" onclick="deleteRule('${esc(r.id)}')" title="Delete" aria-label="Delete">${ICON_TRASH}</button></div>
            <div class="ttl-row"><span class="pill">${esc(ttl)}</span> <code class="rule-code" title="${esc(codeTitle)}">${esc(desc)}</code></div>
          </div>
        </div>`;
    }).join('') + `</section>`;
  }
  if (scripts.length) html += renderAcceptedScripts(scripts);
  const nav = renderRulesNav([
    ['rules-tools', 'Tools', toolPills.length],
    ['rules-paths', 'Paths', pathRules.length],
    ['rules-domains', 'Domains', domainRules.length],
    ['rules-commands', 'Commands', cmdRules.length],
    ['rules-ttl', '12h TTL', ttlRules.length],
    ['rules-scripts', 'Scripts', scripts.length],
  ].filter(([, , n]) => n), renderRulesExport());
  return nav + html;
}

let sessionReport;
let latestSessionReportAt = 0;
// Panes just sent a prompt, shown as working until agent reports catch up:
// `${runtime}/${pane}` -> { sessionId, at, reports }.
const sessionPromptActivity = new Map();
const PROMPT_ACTIVITY_TTL = 2 * 60 * 1000;
let selectedSession;
let sessionGridOpen = false;
// The Sessions tab remembers whether it shows the preview or the session cards.
const SESSION_GRID_PREF_KEY = 'yolodesk.sessions.grid';
let sessionGridState = null;
let sessionPreviewRevision = 0;
// A start is blocked only until the agent accepts it; resume and close are blocked
// per session (runtime/session_id) until they finish, so other sessions stay usable.
let startingSession = false;
const busySessions = new Set();
let pendingSessions = [];
// Sessions being closed show under Closed Sessions right away, until a report lists them without a pane.
let closingSessions = [];
const recentlyClosedAt = new Map();
// Closed sessions being deleted stay greyed out until a report no longer lists them.
let deletingSessions = [];
let sessionActionError = '';
const PENDING_SESSION_TTL = 5 * 60 * 1000;
// The agent reports up to 30 closed sessions (RECENT_LIMIT in local_sessions.py).
const CLOSED_SESSION_LIMIT = 30;
const sessionRuntimes = { codex: 'codex', claude: 'claude-code', antigravity: 'antigravity', copilot: 'copilot', pi: 'pi' };

function sessionFromPath() {
  const parts = location.pathname.split('/');
  const [, section, runtime, id] = parts;
  if (parts.length !== 4 || section !== 'sessions' || !Object.hasOwn(sessionRuntimes, runtime)
      || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id)) return null;
  return { runtime, id };
}

function setSessionPath(session) {
  const path = session?.session_id
    ? `${TAB_PATHS.sessions}/${session.runtime}/${session.session_id}` : TAB_PATHS.sessions;
  if (location.pathname !== path) history.pushState({ tab: 'sessions' }, '', path);
}

function isReviewPath(path) {
  return typeof path === 'string' && path.split('/').some(part => part.startsWith('yolodesk-review-'));
}

function isReviewSession(session) {
  const dirs = session.directories?.length ? session.directories : String(session.cwd || '').split(', ');
  return dirs.some(isReviewPath);
}

function sessionProjectName(session) {
  const meta = session?.metadata;
  if (!meta || typeof meta !== 'object') return '';
  return typeof meta.project === 'string' ? meta.project.trim() : '';
}

const PROJECT_COLOR_COUNT = 10;
const SESSION_PROJECT_FILTER_KEY = 'yolodesk.sessions.projectFilter';
let sessionProjectFilter = prefGet(SESSION_PROJECT_FILTER_KEY) || '';

function normalizeProjectKey(name) {
  return String(name || '').trim().toLowerCase();
}

function validProjectColor(color) {
  return Number.isInteger(color) && color >= 0 && color < PROJECT_COLOR_COUNT ? color : null;
}

// Projects without a color, and names matching no project, look like tiles with no project.
function projectColorClass(name) {
  const key = normalizeProjectKey(name);
  if (!key) return '';
  const project = (state.projects || []).find(p => normalizeProjectKey(p.name) === key);
  const color = validProjectColor(project?.color);
  return color === null ? '' : `project-color-${color}`;
}

function leastUsedProjectColors() {
  const uses = new Array(PROJECT_COLOR_COUNT).fill(0);
  for (const p of state.projects || []) {
    const color = validProjectColor(p.color);
    if (color !== null) uses[color] += 1;
  }
  const least = Math.min(...uses);
  return uses.flatMap((n, i) => (n === least ? [i] : []));
}

// A random palette color, preferring those the fewest other projects use.
function randomUnusedProjectColor() {
  const candidates = leastUsedProjectColors();
  return candidates[Math.floor(Math.random() * candidates.length)];
}

// Card classes that color the card's left edge with its project's color.
function projectEdgeClass(name) {
  const color = projectColorClass(name);
  return color ? ` project-edge ${color}` : '';
}

function sessionProjectFilterOptions() {
  const projects = [];
  const seen = new Set();
  const addProject = name => {
    const trimmed = String(name || '').trim();
    const key = trimmed.toLowerCase();
    if (!key || seen.has(key)) return;
    seen.add(key);
    projects.push({ key, name: trimmed });
  };
  for (const p of (Array.isArray(state.projects) ? state.projects : [])) {
    addProject(p.name);
  }
  const allSessions = [
    ...pendingSessions,
    ...(Array.isArray(sessionReport?.sessions) ? sessionReport.sessions.filter(s => !isReviewSession(s)) : []),
  ];
  for (const s of allSessions) {
    const name = sessionProjectName(s);
    if (name) addProject(name);
  }
  projects.sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }));
  return { projects };
}

function activeSessionProjectFilter() {
  if (!sessionProjectFilter) return '';
  const { projects } = sessionProjectFilterOptions();
  const key = normalizeProjectKey(sessionProjectFilter);
  return projects.some(p => p.key === key) ? key : '';
}

function matchesSessionProjectFilter(session) {
  const filter = activeSessionProjectFilter();
  if (!filter) return true;
  const key = normalizeProjectKey(sessionProjectName(session));
  return key === filter;
}

// Shared by the session list and the preview, so both say the same.
function renderNoActiveSessions() {
  return activeSessionProjectFilter() ? 'No active sessions for this project.' : 'No active sessions.';
}

function setSessionProjectFilter(value) {
  const next = value && value === activeSessionProjectFilter() ? '' : (value || '');
  sessionProjectFilter = next;
  prefSet(SESSION_PROJECT_FILTER_KEY, next);
  render();
}

function renderSessionProjectFilterButtons() {
  const { projects } = sessionProjectFilterOptions();
  if (!projects.length) return '';
  const active = activeSessionProjectFilter();
  // Active (live and starting) sessions per project, counted regardless of the filter.
  const activeCounts = new Map();
  for (const s of [...pendingSessions, ...getActiveLiveSessions(false)]) {
    const key = normalizeProjectKey(sessionProjectName(s));
    if (key) activeCounts.set(key, (activeCounts.get(key) || 0) + 1);
  }
  const countLabel = key => {
    const n = activeCounts.get(key) || 0;
    return n ? ` <span class="session-project-filter-count">(${n})</span>` : '';
  };
  const buttons = [
    `<button type="button" class="session-project-filter-btn" aria-pressed="${active === ''}" data-filter-key="" onclick="setSessionProjectFilter('')">All</button>`,
    ...projects.map(p =>
      `<button type="button" class="session-project-filter-btn project-pill ${projectColorClass(p.name)}" aria-pressed="${active === p.key}" data-filter-key="${esc(p.key)}" data-project-key="${esc(p.key)}" onclick="setSessionProjectFilter(this.dataset.projectKey)">${esc(p.name)}${countLabel(p.key)}</button>`
    ),
  ];
  return buttons.join('');
}

// The sticky nav bar (as on Rules), holding only the project filter that
// applies to every section of the page, New session included.
function renderSessionsNav(hidden) {
  const nav = document.getElementById('sessions-nav');
  if (!nav) return;
  nav.hidden = hidden;
  const buttons = renderSessionProjectFilterButtons();
  const filter = buttons
    ? `<span class="session-project-filter" role="group" aria-label="Filter sessions by project">${buttons}</span>` : '';
  const markup = renderRulesNav([], filter, 'Session project filter');
  if (nav.navMarkup === markup) return;
  const focusedFilter = nav.contains(document.activeElement)
    ? document.activeElement.closest('.session-project-filter-btn')?.dataset.filterKey
    : undefined;
  nav.innerHTML = markup;
  nav.navMarkup = markup;
  if (focusedFilter !== undefined) {
    nav.querySelector(`.session-project-filter-btn[data-filter-key="${CSS.escape(focusedFilter)}"]`)?.focus({ preventScroll: true });
  }
}

function commonDirectoryPrefix(items) {
  if (!items.length) return '';
  let prefix = items[0];
  for (let i = 1; i < items.length; i++) {
    while (prefix && !items[i].startsWith(prefix)) {
      prefix = prefix.slice(0, -1);
    }
  }
  return prefix;
}

// The project is the one picked in the sticky filter bar; the form has no picker of its own.
// Hidden unless the filter names a saved project (projects are created on the Projects tab):
// the filter also lists names from running sessions that cannot be launched in.
function renderNewSessionProjects() {
  const input = document.getElementById('new-session-project-id');
  if (!input) return;
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const activeFilter = activeSessionProjectFilter();
  const project = activeFilter ? projects.find(p => normalizeProjectKey(p.name) === activeFilter) : null;
  document.getElementById('new-session-title').hidden = !project;
  const form = document.getElementById('new-session-form');
  form.hidden = !project;
  input.value = project ? project.id : '';
  if (!project) return;
  form.className = ['card', 'session-launch-form', projectColorClass(project.name), pendingContinueFrom ? 'has-continue' : ''].filter(Boolean).join(' ');
  document.getElementById('new-session-prompt').placeholder = pendingContinueFrom
    ? CONTINUE_DEFAULT_PROMPT
    : `Work on ${project.name}`;
}

// Usage of an agent preset from the groups its model draws on: the worst pace score
// and, when a window is used up, the latest reset among the used-up ones.
// null without usage data for its provider. `unavailable` when the provider lists
// quota groups but none for the preset's model: its plan does not offer the model
// (Claude on free Antigravity).
function agentPresetAvailable(name) {
  const preset = AGENT_PRESETS[name];
  const providers = usage && usage.data && usage.data.providers;
  // A local model is offered only while its server runs.
  if (preset?.provider === 'local') return Boolean(usage?.local_models?.includes(preset.model));
  // Not installed on any host, for example left out in the VM's first-use setup.
  if (preset && Array.isArray(usage?.runtimes) && !usage.runtimes.includes(preset.runtime)) return false;
  // Keep choices visible until AI usage reports whether a provider is signed in.
  if (!preset || !providers) return true;
  const provider = providers[preset.provider];
  return Boolean(provider && !provider.error);
}

function agentPresetUsage(name) {
  const preset = AGENT_PRESETS[name];
  const p = preset && usage && usage.data && usage.data.providers && usage.data.providers[preset.provider];
  if (!p || p.error) return null;
  const groups = groupsForModel(p.groups || [], preset.model);
  if (preset.model && (p.groups || []).length && !groups.length) {
    return { score: null, exhausted: true, unavailable: true, reset: null };
  }
  let score = null, exhausted = false, reset = null;
  for (const g of groups) {
    if (typeof g.score === 'number' && (score === null || g.score > score)) score = g.score;
    for (const w of g.windows || []) {
      if (typeof w.used_percent !== 'number' || w.used_percent < 99) continue;
      exhausted = true;
      if (w.reset && (!reset || Date.parse(w.reset) > Date.parse(reset))) reset = w.reset;
    }
  }
  return { score, exhausted, reset };
}

// Colour class of a pace score (header meters, New session agent presets), with the
// summary line's thresholds: blue below -15 points, green to -3, none to +3,
// amber to +20, red above.
function usagePaceClass(score) {
  if (score == null || (score > -3 && score <= 3)) return '';
  if (score < -15) return 'pace-roomy';
  if (score <= -3) return 'pace-ok';
  return score <= 20 ? 'pace-ahead' : 'pace-far-ahead';
}

// The OpenRouter presets can be edited in Accounts, also from another browser.
function applyAgentPresets(presets) {
  if (!presets || JSON.stringify(presets) === JSON.stringify(AGENT_PRESETS)) return;
  for (const name of Object.keys(AGENT_PRESETS)) delete AGENT_PRESETS[name];
  Object.assign(AGENT_PRESETS, presets);
  const agents = document.querySelector('#new-session-form .session-launch-agents');
  if (agents) agents.innerHTML = renderAgentPresetInputs();
  renderNewSessionAgentPresets();
  renderHeaderUsage();
  if (activeTab === 'vm') fetchOpenrouter();
}

function renderAgentPresetInputs() {
  return Object.keys(AGENT_PRESETS).map(name => `<label><input type="radio" name="runtime" value="${esc(name)}"${
    name === DEFAULT_AGENT_PRESET ? ' checked' : ''}><span>${esc(name)}</span></label>`).join('');
}

function isLocalPreset(name) {
  return AGENT_PRESETS[name]?.provider === 'local';
}

// Hides agents that are not installed or have no successful AI usage data, frames usage, and disables
// used-up presets (unless all are). Selects the saved preset or the freest one.
function renderNewSessionAgentPresets() {
  const form = document.getElementById('new-session-form');
  if (!form) return;
  const inputs = [...form.querySelectorAll('input[name="runtime"]')];
  const states = new Map(inputs.map(input => [input, agentPresetUsage(input.value)]));
  const someFree = inputs.some(input =>
    agentPresetAvailable(input.value) && !states.get(input)?.exhausted
  );
  let availableCount = 0;
  for (const input of inputs) {
    const available = agentPresetAvailable(input.value);
    if (available) availableCount++;
    const state = states.get(input);
    const label = input.closest('label');
    label.hidden = !available;
    label.className = !state ? '' : state.exhausted ? 'agent-preset-exhausted' : usagePaceClass(state.score);
    input.disabled = !available || Boolean(state?.exhausted && someFree);
    const openrouter = AGENT_PRESETS[input.value]?.provider === 'openrouter';
    label.title = isLocalPreset(input.value) ? 'Runs on the VM, no usage limit'
      : openrouter && state?.exhausted ? 'Weekly OpenRouter budget used up; change it in Accounts'
      : openrouter ? `${AGENT_PRESETS[input.value].model.replace('openrouter/', '')}, paid per use`
      : !state ? ''
      : state.unavailable ? 'Not offered by your plan'
      : state.exhausted ? 'Usage limit reached' + (state.reset ? `, resets ${fmtIn(state.reset)} (${fmtWhen(state.reset)})` : '')
      : state.score == null ? '' : `Pace: ${state.score > 0 ? '+' : ''}${Math.round(state.score)} pts`;
  }
  const status = document.getElementById('new-session-agent-status');
  const createButton = document.getElementById('new-session-create-btn');
  const usageKnown = Boolean(usage?.data?.providers || Array.isArray(usage?.runtimes));
  if (status) {
    status.hidden = !usageKnown || availableCount > 0;
    status.textContent = availableCount > 0 ? '' : 'No agent is ready yet';
  }
  if (createButton) createButton.disabled = usageKnown && availableCount === 0;
  let saved = prefGet(NEW_SESSION_RUNTIME_KEY);
  if (saved === 'claude') saved = 'claude-code';  // saved before agent presets were named
  const availableInputs = inputs.filter(input => !input.closest('label').hidden);
  const wanted = availableInputs.find(input => input.value === saved)
    || availableInputs.find(input => input.value === DEFAULT_AGENT_PRESET);
  // OpenRouter is paid per use and a local model is weaker, so they are picked by
  // themselves only when nothing else is left.
  const cost = input => isLocalPreset(input.value) ? 1e9
    : AGENT_PRESETS[input.value]?.provider === 'openrouter' ? 1e8 : states.get(input)?.score ?? 0;
  const pick = wanted && !wanted.disabled ? wanted : availableInputs.filter(input => !input.disabled)
    .sort((a, b) => cost(a) - cost(b))[0];
  if (pick) pick.checked = true;
}

function initNewSessionForm() {
  renderNewSessionAgentPresets();
  renderNewSessionProjects();
  renderPendingContinueBanner();
  fillNewSessionPrompt(pendingContinueFrom ? continueDraft : newSessionDraft);
}

// Unsent New session prompt, kept across tabs and page reloads. Fork in… / Continue in…
// neither shows nor replaces it: text typed there is kept apart, with pendingContinueFrom.
let newSessionDraft = prefGet(NEW_SESSION_DRAFT_KEY) || '';
let continueDraft = '';

function setNewSessionDraft(text) {
  newSessionDraft = text;
  prefSet(NEW_SESSION_DRAFT_KEY, text);
}

function fillNewSessionPrompt(text) {
  const field = document.getElementById('new-session-prompt');
  if (!field) return;
  field.value = text;
  resizeSessionInput(field);
}

function handleNewSessionPromptInput(field) {
  resizeSessionInput(field);
  if (pendingContinueFrom) continueDraft = field.value;
  else setNewSessionDraft(field.value);
}

function submitNewSession(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (startingSession) return;
  if (!sessionReport?.reported_at || Date.now() - sessionReport.reported_at * 1000 >= 120000) {
    sessionActionError = 'The yolodesk agent is not reporting; cannot start a session.';
    render();
    return;
  }
  const data = new FormData(form);
  const projectId = String(data.get('project_id') || '').trim();
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const project = projects.find(p => p.id === projectId);
  if (!project) {
    sessionActionError = 'Pick a saved project in the filter.';
    render();
    return;
  }
  const requestedPreset = String(data.get('runtime') || '');
  const presetName = Object.hasOwn(AGENT_PRESETS, requestedPreset) ? requestedPreset : DEFAULT_AGENT_PRESET;
  if (!agentPresetAvailable(presetName)) {
    sessionActionError = 'Log in to the selected agent before starting a session.';
    render();
    return;
  }
  const preset = AGENT_PRESETS[presetName];
  // The session's metadata file keeps the agent preset, so its pill and requests name it.
  const metadata = {
    project: project.name,
    directories: sortProjectDirectories(project.directories),
    agent_preset: presetName,
  };
  let prompt = String(data.get('prompt') || '');
  if (pendingContinueFrom) {
    metadata.continued_from = pendingContinueFrom;
    const customPrompt = prompt.trim().replace(/\\s+/g, ' ');
    const title = (customPrompt || (pendingContinueFrom.name || '').trim()).slice(0, 240);
    if (title) metadata.title = title;
    const prefix = buildContinueSessionPrefix(pendingContinueFrom);
    const suffix = prompt.trim() || CONTINUE_DEFAULT_PROMPT;
    prompt = `${prefix}\\n\\n${suffix}`.slice(0, 8000);
    clearPendingContinueFrom();
  }
  launchSession({ action: 'start', runtime: preset.runtime, model: preset.model || undefined, directory: '~',
    prompt, metadata });
}

function matchesPendingSession(session, pending) {
  if (!session.tmux_pane || session.runtime !== pending.runtime) return false;
  if (pending.action === 'resume') return session.session_id === pending.session_id;
  return session.launch_id === pending.id || session.tmux_pane === pending.tmux_pane;
}

function prunePendingSessions() {
  const now = Date.now();
  const liveReport = sessionReport?.reported_at && now - sessionReport.reported_at * 1000 < 120000;
  const active = liveReport ? sessionReport.sessions.filter(s => s.tmux_pane) : [];
  pendingSessions = pendingSessions.filter(p =>
    (!p.tmux_pane || now - p.created_at < PENDING_SESSION_TTL)
    && !active.some(s => matchesPendingSession(s, p))
  );
  closingSessions = closingSessions.filter(p => {
    if (!p.confirmed) return true;
    const row = sessionReport?.sessions?.find(s => isClosingSession(s, p));
    return row?.tmux_pane && now - p.at < PENDING_SESSION_TTL;
  });
  deletingSessions = deletingSessions.filter(p => !p.confirmed
    || (now - p.at < PENDING_SESSION_TTL && sessionReport?.sessions?.some(s => isClosingSession(s, p))));
}

function deletingSessionFor(session) {
  return session.session_id && deletingSessions.find(p => isClosingSession(session, p));
}

function isClosingSession(session, closing) {
  return session.runtime === closing.runtime && session.session_id === closing.session_id;
}

function sessionBusy(runtime, sessionId) {
  return Boolean(sessionId) && busySessions.has(`${runtime}/${sessionId}`);
}

function closingSessionFor(session) {
  return session.session_id && closingSessions.find(p => isClosingSession(session, p));
}

async function waitForPendingSession(pending) {
  for (let i = 0; i < 30 && activeTab === 'sessions'; i++) {
    await fetchSessions();
    const liveReport = sessionReport?.reported_at && Date.now() - sessionReport.reported_at * 1000 < 120000;
    const session = liveReport && sessionReport.sessions.find(s => matchesPendingSession(s, pending));
    if (session ? session.session_id : !pendingSessions.includes(pending)) return;
    await new Promise(resolve => setTimeout(resolve, 2000));
  }
}

// options.selection: a closed session's open view that reopens in place (reopenClosedSession).
async function launchSession(action, options = {}) {
  const inPlace = action.action === 'resume' ? options.selection || null : null;
  const isDelete = action.action === 'delete_recent';
  const isStart = action.action === 'start';
  const isContinue = isStart && Boolean(action.metadata?.continued_from);
  const busyKey = !isDelete && !isStart ? `${action.runtime}/${action.session_id}` : null;
  if (isDelete) {
    if (deletingSessionFor(action)) return;
  } else if (isStart) {
    if (startingSession) return;
    startingSession = true;
  } else {
    if (busySessions.has(busyKey)) {
      if (inPlace) {
        inPlace.reopening = false;
        render();
      }
      return;
    }
    busySessions.add(busyKey);
  }
  sessionActionError = '';
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
  let pending = null;
  let closing = null;
  if (action.action === 'close' || action.action === 'delete_recent') {
    closing = { runtime: action.runtime, session_id: action.session_id, at: Date.now(), confirmed: false };
    const closeKey = `${action.runtime}/${action.session_id}`;
    if (action.action === 'close') {
      closingSessions.push(closing);
      recentlyClosedAt.set(closeKey, closing.at);
    } else {
      deletingSessions.push(closing);
      recentlyClosedAt.delete(closeKey);
    }
  } else {
    closingSessions = closingSessions.filter(p => !isClosingSession(action, p));
    if (action.session_id) recentlyClosedAt.delete(`${action.runtime}/${action.session_id}`);
    const existing = action.action === 'resume'
      ? sessionReport?.sessions?.find(s => s.runtime === action.runtime && s.session_id === action.session_id)
      : null;
    const metaTitle = typeof action.metadata?.title === 'string'
      ? action.metadata.title.trim().replace(/\\s+/g, ' ').slice(0, 240)
      : '';
    const name = action.action === 'resume'
      ? (existing?.name || 'Untitled')
      : (metaTitle || (action.prompt || '').trim().replace(/\\s+/g, ' ').slice(0, 240) || 'New session');
    pending = {
      id,
      action: action.action,
      runtime: action.runtime,
      cwd: action.action === 'resume' ? (existing?.cwd || '') : action.directory,
      metadata: action.action === 'resume' ? (existing?.metadata || {}) : (action.metadata || {}),
      hostname: action.action === 'resume' ? (existing?.hostname || null) : null,
      name,
      session_id: action.session_id || null,
      tmux_pane: null,
      created_at: Date.now(),
      pending: true,
    };
    pendingSessions.unshift(pending);
  }
  // The pending card now carries the prompt, so free the form for the next one.
  if (isStart) {
    if (!isContinue) setNewSessionDraft('');
    fillNewSessionPrompt('');
    // Drop focus so the keyboard (and on mobile the on-screen keyboard) gets out of the way.
    document.getElementById('new-session-prompt')?.blur();
  }
  if (action.action === 'resume' && !inPlace) {
    openSessionPane(pending, true, { returnToGrid: sessionGridOpen });
  } else {
    render();
  }
  const endpoint = '/api/ui/sessions/launch';
  try {
    const response = await fetch(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, ...action }),
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error);
    if (isStart) {
      // Accepted: the pending card tracks this launch, so the form can start another.
      startingSession = false;
      if (activeTab === 'sessions') render();
    }
    let result;
    for (let i = 0; i < 48; i++) {
      const status = await fetch(endpoint + '/' + request.id);
      result = await status.json();
      if (!status.ok || result.error) throw new Error(result.error);
      if (result.pane || result.closed || result.removed) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    if (action.action === 'close' || action.action === 'delete_recent') {
      if (!(action.action === 'close' ? result?.closed : result?.removed)) {
        throw new Error('The agent did not confirm the session action.');
      }
      if (closing) closing.confirmed = true;
      await fetchSessions();
      return;
    }
    const pane = result?.pane;
    if (!pane) throw new Error('The agent did not confirm the launch. Check tmux before retrying.');
    pending.tmux_pane = pane;
    // The fork is running; bring back the prompt that was typed before it.
    if (isContinue && !pendingContinueFrom && !document.getElementById('new-session-prompt')?.value) {
      fillNewSessionPrompt(newSessionDraft);
    }
    if (inPlace) {
      reattachClosedSelection(inPlace, pane, pending.hostname, Boolean((action.prompt || '').trim()));
    } else if (selectedSession?.pending && selectedSession.pendingId === id) {
      activatePendingSessionSelection(selectedSession, pane, pending.hostname);
    }
    // The initial prompt starts work right away; show it until agent reports catch up.
    if (action.action === 'start' && ((action.prompt || '').trim() || action.metadata)) {
      markSessionPrompted(action.runtime, pane, '');
    }
    prunePendingSessions();
    waitForPendingSession(pending);
  } catch (error) {
    if (closing) {
      closingSessions = closingSessions.filter(p => p !== closing);
      deletingSessions = deletingSessions.filter(p => p !== closing);
      if (action.action === 'close') recentlyClosedAt.delete(`${action.runtime}/${action.session_id}`);
    }
    if (pending) {
      pendingSessions = pendingSessions.filter(p => p.id !== id);
      if (selectedSession?.pending && selectedSession.pendingId === id) {
        clearSessionSelection();
        restoreSessionsView();
        setSessionPath();
      }
    }
    // Give a failed prompt back unless a new one was typed meanwhile.
    if (isStart) {
      if (!newSessionDraft) setNewSessionDraft(action.prompt || '');
      if (!pendingContinueFrom && !document.getElementById('new-session-prompt')?.value) {
        fillNewSessionPrompt(action.prompt || '');
      }
    }
    sessionActionError = error.message;
    // A closed view keeps its typed message and shows why reopening failed.
    if (inPlace && selectedSession === inPlace) {
      inPlace.reopening = false;
      const status = document.getElementById('session-preview-status');
      if (status) status.textContent = error.message;
    }
  } finally {
    if (isStart) startingSession = false;
    if (busyKey) busySessions.delete(busyKey);
    if (activeTab === 'sessions') render();
  }
}
function markSessionPrompted(runtime, pane, sessionId) {
  sessionPromptActivity.set(`${runtime}/${pane}`, { sessionId, at: Date.now(), reports: 0 });
}

// The first report after a prompt may come from a scan made before it (the
// agent sends a finished collection on its next tick), so only `working`
// takes over at once; other activity counts from the second newer report.
// A pane that never shows up expires after PROMPT_ACTIVITY_TTL.
function expirePromptActivity(report) {
  const now = Date.now();
  const newer = report.reported_at > latestSessionReportAt;
  if (newer) latestSessionReportAt = report.reported_at;
  for (const [key, entry] of sessionPromptActivity) {
    if (newer) entry.reports += 1;
    const row = newer && report.sessions.find(s => s.tmux_pane && `${s.runtime}/${s.tmux_pane}` === key
      && Object.hasOwn(SESSION_ACTIVITY_LABELS, s.activity));
    if (now - entry.at >= PROMPT_ACTIVITY_TTL || (row && (row.activity === 'working' || entry.reports > 1))) {
      sessionPromptActivity.delete(key);
    }
  }
}

async function fetchSessions() {
  try {
    const res = await fetch('/api/ui/sessions');
    if (!res.ok) throw new Error('Session list unavailable');
    sessionReport = await res.json();
    expirePromptActivity(sessionReport);
  } catch {
    sessionReport = { error: true };
  }
  prunePendingSessions();
  if (activeTab !== 'sessions') return;
  const route = sessionFromPath();
  const session = route && Date.now() - sessionReport.reported_at * 1000 < 120000
    && sessionReport.sessions.find(s => s.runtime === route.runtime && s.session_id === route.id && s.tmux_pane);
  const identified = selectedSession && !selectedSession.sessionId && selectedSession.pane && sessionReport.sessions?.find(s =>
    s.runtime === selectedSession.runtime && s.tmux_pane === selectedSession.pane && s.session_id
  );
  if (identified) {
    selectedSession.sessionId = identified.session_id;
    selectedSession.label = identified.name || selectedSession.label;
    setSessionPath(identified);
  } else if (session && selectedSession?.runtime === session.runtime && selectedSession.pane === session.tmux_pane
      && selectedSession.sessionId === session.session_id) {
    // Already open: reopening would rebuild the preview and wipe what is being typed.
    selectedSession.hostname ||= session.hostname || null;
  } else if (session && selectedSession?.pending && selectedSession.runtime === session.runtime
      && selectedSession.sessionId === session.session_id) {
    activatePendingSessionSelection(selectedSession, session.tmux_pane, session.hostname);
  } else if (session) {
    openSessionPane(session, false);
  } else if (!selectedSession && route) {
    const pendingRoute = pendingSessions.find(p =>
      p.action === 'resume' && p.runtime === route.runtime && p.session_id === route.id
    );
    if (pendingRoute) openSessionPane(pendingRoute, false);
  } else if (selectedSession?.pane && !selectedSession.pending && !selectedSession.closed
      && sessionReport.reported_at * 1000 > (selectedSession.openedAt || 0) + SESSION_CLOSED_GRACE
      && !selectionPaneLive(selectedSession)) {
    // A fresh report scanned well after the view opened no longer lists its pane.
    markSessionClosed(selectedSession);
    return;
  }
  render();
}

function getActiveLiveSessions(applyProjectFilter = true) {
  if (!sessionReport || sessionReport.error || !sessionReport.reported_at) return [];
  const liveReport = Date.now() - sessionReport.reported_at * 1000 < 120000;
  if (!liveReport) return [];
  const ready = s => sessionActivityState(s) === 'ready' ? 1 : 0;
  return sessionReport.sessions
    .filter(s => !isReviewSession(s) && s.tmux_pane && !closingSessionFor(s)
      && (!applyProjectFilter || matchesSessionProjectFilter(s)))
    .sort((a, b) => ready(a) - ready(b) || b.updated_at - a.updated_at);
}

// With the preview on, it shows the live and starting sessions, so they get no cards here.
function renderSessions(gridOpen = false) {
  if (!sessionReport) return '<div class="empty">Loading sessions…</div>';
  if (sessionReport.error) return '<div class="empty">Session list unavailable.</div>';
  if (!sessionReport.reported_at) return '<div class="empty">Waiting for the agent to report sessions.</div>';
  if (!sessionReport.sessions.length && !pendingSessions.length) return '<div class="empty">No local sessions found.</div>';
  prunePendingSessions();
  const filter = activeSessionProjectFilter();
  const regular = sessionReport.sessions.filter(s => !isReviewSession(s));
  const reviews = sessionReport.sessions.filter(s => isReviewSession(s) && matchesSessionProjectFilter(s))
    .sort((a, b) => b.updated_at - a.updated_at);
  const realActive = getActiveLiveSessions();
  const active = [...pendingSessions.filter(matchesSessionProjectFilter), ...realActive];
  const closingAt = s => closingSessionFor(s)?.at || 0;
  const closedSortAt = s => Math.max(
    s.updated_at * 1000,
    s.session_id ? (recentlyClosedAt.get(`${s.runtime}/${s.session_id}`) || 0) : 0,
  );
  const recent = regular.filter(s => closingSessionFor(s) || (!s.tmux_pane && s.status !== 'Archived'
    && !['', 'untitled'].includes(s.name.trim().toLowerCase())))
    .filter(s => !pendingSessions.some(p =>
      p.action === 'resume' && p.runtime === s.runtime && p.session_id === s.session_id
    ))
    .filter(matchesSessionProjectFilter)
    .sort((a, b) => (closingAt(b) - closingAt(a)) || (closedSortAt(b) - closedSortAt(a))).slice(0, CLOSED_SESSION_LIMIT);
  const emptyActive = renderNoActiveSessions();
  const emptyRecent = filter ? 'No closed sessions for this project.' : 'No closed sessions.';
  const activeSection = gridOpen ? '' : renderSessionSection('', active, true, emptyActive);
  return activeSection
    + renderSessionSection('Closed Sessions', recent, false, emptyRecent, renderSessionDeleteControls(recent))
    + (reviews.length ? renderReviewSessionsSection(reviews) : '');
}

function stopSessionPreview(selection) {
  if (!selection) return;
  selection.controller.abort();
  selection.resizeObserver?.disconnect();
  clearTimeout(selection.previewTimer);
  selection.terminal?.dispose();
  selection.terminal = undefined;
}

// Unsent terminal input per session, kept until the page reloads.
const sessionDrafts = new Map();

// A session just started has no ID yet, so its draft may be filed under its pane.
function sessionDraftKeys({ runtime, sessionId, hostname, pane }) {
  return [sessionId && `${runtime}/${sessionId}`, pane && `${runtime}/${hostname || ''}/${pane}`].filter(Boolean);
}

function saveSessionDraft(selection) {
  // The field belongs to the selection only once its view has been rendered.
  if (!selection || document.getElementById('session-terminal')?.sessionSelection !== selection) return;
  const text = document.getElementById('session-input')?.value;
  const [key] = sessionDraftKeys(selection);
  // Text already on its way must not come back as a draft and get sent twice.
  if (text && key && !selection.submittingText) sessionDrafts.set(key, text);
}

function takeSessionDraft(selection) {
  let draft = '';
  for (const key of sessionDraftKeys(selection)) {
    draft ||= sessionDrafts.get(key) || '';
    sessionDrafts.delete(key);
  }
  return draft;
}

function clearSessionSelection() {
  saveSessionDraft(selectedSession);
  stopSessionPreview(selectedSession);
  selectedSession = undefined;
  syncQueueCollapsed();
}

// The session open when the Sessions tab was last left, or null if the list was showing.
let rememberedSession = null;

function rememberOpenSession() {
  if (!selectedSession) {
    rememberedSession = null;
    return;
  }
  const { runtime, pane, hostname, sessionId, returnToGrid, openedAt } = selectedSession;
  rememberedSession = { runtime, pane, hostname, sessionId, returnToGrid, openedAt };
}

// Reopens the remembered session if it is still active or reopening; otherwise the list stays.
function reopenRememberedSession() {
  const left = rememberedSession;
  rememberedSession = null;
  if (!left) return;
  const session = sessionReport?.sessions?.find(s => s.runtime === left.runtime && s.tmux_pane && !closingSessionFor(s)
      && (left.sessionId ? s.session_id === left.sessionId
        : s.tmux_pane === left.pane && (!left.hostname || s.hostname === left.hostname)))
    || (left.sessionId && pendingSessions.find(p =>
      p.action === 'resume' && p.runtime === left.runtime && p.session_id === left.sessionId));
  if (!session) return;
  openSessionPane(session, true, { returnToGrid: left.returnToGrid });
  // Same pane as before: keep its age, so a session that ended meanwhile shows as closed at once.
  if (left.pane && selectedSession.pane === left.pane) selectedSession.openedAt = left.openedAt;
}

// Cards carry only some fields; the reported session adds the hostname, so a pane opened
// from a card matches the one the session poll later finds for its URL.
function reportedSession(runtime, pane, sessionId) {
  return sessionReport?.sessions?.find(s => s.runtime === runtime && s.tmux_pane === pane
    && (!sessionId || s.session_id === sessionId));
}

function selectActiveSession(row) {
  const { tmuxPane, runtime, project, sessionId } = row.dataset;
  openSessionPane({ tmux_pane: tmuxPane, name: row.closest('.session-card').querySelector('.session-name').textContent,
    runtime, project: project || '', session_id: sessionId,
    hostname: reportedSession(runtime, tmuxPane, sessionId)?.hostname });
}

function selectGridSession(button) {
  const { tmuxPane, runtime, project, sessionId } = button.dataset;
  const name = button.closest('.session-grid-tile').querySelector('.session-name').textContent;
  openSessionPane({ tmux_pane: tmuxPane, name, runtime, project: project || '', session_id: sessionId,
    hostname: reportedSession(runtime, tmuxPane, sessionId)?.hostname }, true, { returnToGrid: true });
}

function stopSessionsGrid() {
  const gridState = sessionGridState;
  sessionGridState = null;
  if (!gridState) return;
  gridState.controller.abort();
  clearTimeout(gridState.timer);
  for (const tile of gridState.tiles.values()) {
    tile.resizeObserver?.disconnect();
    tile.terminal?.dispose();
    tile.terminal = undefined;
  }
  gridState.tiles.clear();
}

// Switches between the preview and the session cards in place: no URL change, no history entry.
function toggleSessionsGrid() {
  sessionGridOpen = !sessionGridOpen;
  prefSet(SESSION_GRID_PREF_KEY, sessionGridOpen ? '1' : '');
  if (!sessionGridOpen) stopSessionsGrid();
  render();
}

// Leaving a session's terminal shows the Sessions tab in its remembered view.
function restoreSessionsView() {
  sessionGridOpen = prefGet(SESSION_GRID_PREF_KEY) === '1';
}

// xterm defaults to Unicode 6 widths, which give emoji such as ❌ and ✅ one column where
// tmux and the applications in it use two, shifting the rest of the row. The graphemes addon
// also widens sequences such as ⚠️, which addon-unicode11 leaves at one. Its API is proposed.
function createTerminal(options) {
  const terminal = new window.Terminal({ ...options, allowProposedApi: true });
  if (window.UnicodeGraphemesAddon) {
    terminal.loadAddon(new window.UnicodeGraphemesAddon.UnicodeGraphemesAddon());
  }
  return terminal;
}

const GRID_TILE_MAX_FONT = 12;
const GRID_TILE_FONT_FAMILY = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", "Liberation Mono", monospace';
let gridCellRatioProbe = 0;

// A cell's width per pixel of font size, measured once from the grid's font the way xterm
// measures it, so a tile's first paint already picks the font it keeps.
function gridCellRatio() {
  if (gridCellRatioProbe) return gridCellRatioProbe;
  const probe = document.createElement('span');
  probe.style.cssText = 'position:absolute;visibility:hidden;white-space:pre;left:-9999px;top:0;'
    + `font-size:${GRID_TILE_MAX_FONT}px;font-kerning:none;font-variant-ligatures:none`;
  probe.style.fontFamily = GRID_TILE_FONT_FAMILY;
  probe.textContent = 'W'.repeat(32);
  document.body.appendChild(probe);
  const width = probe.getBoundingClientRect().width;
  probe.remove();
  if (width > 0) gridCellRatioProbe = width / 32 / GRID_TILE_MAX_FONT;
  return gridCellRatioProbe || 0.61;
}

// `cellRatio` is a cell's width per pixel of font size: probed until the tile's terminal
// has been measured, then exact, so a tile sized to its terminal keeps the full font.
function gridTileFontSize(host, cols, cellRatio = gridCellRatio()) {
  const style = getComputedStyle(host);
  const width = host.getBoundingClientRect().width - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  if (!(width > 0) || !(cols > 0)) return 10;
  return Math.max(8, Math.min(GRID_TILE_MAX_FONT, Math.floor((width / cols) / cellRatio + 1e-6)));
}

// Measure the drawn terminal and cap the grid's columns at the width that fits the widest
// tile's terminal exactly at full font size.
function fitGridTileWidth(tile) {
  const screen = tile.previewEl.querySelector('.xterm-screen');
  const screenWidth = screen ? screen.getBoundingClientRect().width : 0;
  if (!(screenWidth > 0) || !tile.frame || !tile.fontSize) return;
  tile.cellRatio = screenWidth / tile.frame.cols / tile.fontSize;
  const style = getComputedStyle(tile.previewEl);
  const contentWidth = tile.previewEl.getBoundingClientRect().width
    - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const chrome = tile.el.getBoundingClientRect().width - contentWidth;
  const fitWidth = Math.ceil(tile.cellRatio * tile.frame.cols * GRID_TILE_MAX_FONT + chrome);
  tile.fitWidth = fitWidth;
  const body = tile.el.parentElement;
  if (!body || !sessionGridState) return;
  const widest = Math.max(...[...sessionGridState.tiles.values()].map(t => t.fitWidth || 0));
  body.style.setProperty('--grid-col-max', widest + 'px');
}

function gridTileVisibleRows(host, fontSize) {
  const style = getComputedStyle(host);
  const height = host.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
  if (!(height > 0)) return 24;
  return Math.max(4, Math.floor(height / (fontSize * 1.2)));
}

function paintGridTileScreen(gridState, tile, frame, force = false) {
  if (sessionGridState !== gridState || !frame) return;
  const host = tile.previewEl;
  const fontSize = gridTileFontSize(host, frame.cols, tile.cellRatio);
  const visibleRows = gridTileVisibleRows(host, fontSize);
  const previous = tile.frame;
  tile.frame = frame;
  if (!force && tile.terminal && previous?.screen === frame.screen
      && previous.cols === frame.cols && previous.rows === frame.rows
      && tile.fontSize === fontSize && tile.visibleRows === visibleRows) {
    return;
  }
  tile.fontSize = fontSize;
  tile.visibleRows = visibleRows;
  const lines = compactSessionRows(frame, visibleRows);
  const rows = lines.length;
  if (!tile.terminal) {
    tile.terminal = createTerminal({
      cols: frame.cols, rows, fontSize,
      theme: { background: '#0d1117', foreground: '#e6edf3' },
      disableStdin: true, convertEol: true, scrollback: 0, cursorInactiveStyle: 'none',
      fontFamily: GRID_TILE_FONT_FAMILY,
    });
    tile.terminal.open(host);
    tile.terminal.textarea.tabIndex = -1;
    tile.terminal.textarea.inert = true;
    tile.terminal.textarea.style.pointerEvents = 'none';
    if (window.ResizeObserver) {
      tile.resizeObserver = new ResizeObserver(() => {
        if (sessionGridState !== gridState || !tile.frame) return;
        const nextFont = gridTileFontSize(host, tile.frame.cols, tile.cellRatio);
        const nextRows = gridTileVisibleRows(host, nextFont);
        if (nextFont !== tile.fontSize || nextRows !== tile.visibleRows) {
          paintGridTileScreen(gridState, tile, tile.frame, true);
        }
      });
      tile.resizeObserver.observe(host);
    }
  } else if (tile.terminal.options.fontSize !== fontSize) {
    tile.terminal.options.fontSize = fontSize;
  }
  tile.terminal.resize(frame.cols, rows);
  tile.terminal.write('\\x1bc\\x1b[?25l' + lines.join('\\n'), () => {
    if (sessionGridState !== gridState) return;
    host.scrollTop = host.scrollHeight;
    const firstMeasure = tile.cellRatio === undefined;
    fitGridTileWidth(tile);
    // The first exact measurement can change the font the probe picked: repaint now rather
    // than on the next poll, so the text does not jump wider seconds later.
    if (firstMeasure && tile.cellRatio !== undefined
        && gridTileFontSize(host, frame.cols, tile.cellRatio) !== tile.fontSize) {
      paintGridTileScreen(gridState, tile, tile.frame, true);
    }
  });
}

async function fetchGridTilePreview(gridState, tile) {
  if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane)) return;
  try {
    if (!window.Terminal) throw new Error('The terminal renderer is unavailable.');
    const query = new URLSearchParams({ pane: tile.pane });
    if (tile.session?.hostname) query.set('hostname', tile.session.hostname);
    const response = await fetch('/api/ui/sessions/preview?' + query, {
      signal: gridState.controller.signal,
      cache: 'no-store',
    });
    const frame = await response.json();
    if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane)) return;
    if (!response.ok) throw new Error(frame.error || 'Terminal preview unavailable.');
    tile.statusEl.textContent = '';
    paintGridTileScreen(gridState, tile, frame);
  } catch (error) {
    if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane) || error.name === 'AbortError') return;
    if (!tile.frame) tile.statusEl.textContent = error.message;
  }
}

async function pollSessionGridPreviews(gridState) {
  if (sessionGridState !== gridState || gridState.polling) return;
  clearTimeout(gridState.timer);
  gridState.polling = true;
  const panes = [...gridState.order];
  let index = 0;
  const concurrency = Math.min(3, panes.length);
  try {
    await Promise.all(Array.from({ length: concurrency }, async () => {
      while (sessionGridState === gridState && index < panes.length) {
        const tile = gridState.tiles.get(panes[index++]);
        if (tile && !tile.pending) await fetchGridTilePreview(gridState, tile);
      }
    }));
  } finally {
    gridState.polling = false;
    if (sessionGridState === gridState) {
      gridState.timer = setTimeout(() => pollSessionGridPreviews(gridState), 3000);
    }
  }
}

function updateGridTileHeader(tile, session) {
  const pendingLabel = session.pending ? (session.action === 'resume' ? 'Reopening…' : 'Starting…') : '';
  const statusKind = pendingLabel ? 'pending' : sessionActivityState(session);
  const statusLabel = pendingLabel || SESSION_ACTIVITY_LABELS[statusKind] || '';
  const name = session.name || 'Untitled';
  const project = sessionProjectName(session);
  const heading = `${renderSessionTitle(name, renderSessionStatusIcon(statusKind, statusLabel))}<span class="session-identity">${renderSessionIdentity(session, project)}</span>`
    + (pendingLabel ? '' : renderGridTileOverflow(session, statusKind));
  if (tile.headMarkup !== heading) {
    tile.headEl.innerHTML = heading;
    tile.headMarkup = heading;
  }
  tile.el.className = `card rule-card session-grid-tile${pendingLabel ? ' session-grid-tile--pending' : ''}${projectEdgeClass(project)}`;
  tile.el.setAttribute('aria-busy', String(Boolean(pendingLabel)));
  tile.openBtn.hidden = Boolean(pendingLabel);
  if (pendingLabel) {
    tile.statusEl.textContent = pendingLabel;
    return;
  }
  tile.openBtn.setAttribute('aria-label', `Open ${name}`);
  tile.openBtn.dataset.tmuxPane = session.tmux_pane;
  tile.openBtn.dataset.runtime = session.runtime;
  tile.openBtn.dataset.project = project;
  tile.openBtn.dataset.sessionId = session.session_id || '';
}

// The tile header's ⋮ menu: the same actions as the session's card in the list view.
function renderGridTileOverflow(s, statusKind) {
  if (!s.session_id) return '';
  const closeRequested = Boolean(closingSessionFor(s));
  const busy = sessionBusy(s.runtime, s.session_id);
  const disabledAttr = busy ? ' disabled' : '';
  const overflowKey = `grid/${s.runtime}/${s.session_id}`;
  const menuOpen = openSessionOverflowKey === overflowKey;
  const data = `data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"`;
  const closeItem = statusKind !== 'working' || closeRequested
    ? `<button type="button" role="menuitem" ${data} data-pane="${esc(s.tmux_pane)}"
        onclick="closeSessionOverflow(); launchSession({action: 'close', runtime: this.dataset.runtime, session_id: this.dataset.sessionId, pane: this.dataset.pane})"
        ${disabledAttr}>${closeRequested ? 'Closing…' : 'Close'}</button>`
    : '';
  return `<div class="session-overflow">
    <button type="button" class="ghost icon-btn session-overflow-toggle"
      data-overflow-key="${esc(overflowKey)}" aria-haspopup="menu" aria-expanded="${menuOpen}"
      aria-label="More session actions" title="More actions"
      onclick="toggleSessionOverflow(this, event)">${ICON_MORE}</button>
    <div class="session-overflow-menu" role="menu"${menuOpen ? '' : ' hidden'}>
      <button type="button" role="menuitem" ${data} data-fork-mode="fork"
        onclick="continueOrForkSession(this, event)"${disabledAttr}>Fork in…</button>
      ${closeItem}
    </div>
  </div>`;
}

// Sessions still starting or reopening get a greyed tile shaped like the terminal panel
// they will become (header plus an empty terminal with its status); once the agent reports the session, that tile turns into its preview in place.
function gridTileKey(session) {
  return session.pending ? `pending:${session.id}` : session.tmux_pane;
}

function renderSessionsGrid(gridEl) {
  const body = gridEl.querySelector('.session-grid-body');
  const liveSessions = getActiveLiveSessions();
  const startingSessions = pendingSessions.filter(p => matchesSessionProjectFilter(p)
    && !liveSessions.some(s => matchesPendingSession(s, p)));
  if (!sessionGridState) {
    sessionGridState = { controller: new AbortController(), timer: null, tiles: new Map(), order: [], polling: false };
    body.replaceChildren();
  }
  const gridState = sessionGridState;
  const byKey = new Map([...startingSessions, ...liveSessions].map(s => [gridTileKey(s), s]));
  let added = false;
  // A session that just came up takes over the tile that stood in for its launch.
  for (const s of liveSessions) {
    if (gridState.tiles.has(s.tmux_pane)) continue;
    const handoff = [...gridState.tiles.entries()]
      .find(([key, tile]) => tile.pending && !byKey.has(key) && matchesPendingSession(s, tile.session));
    if (!handoff) continue;
    const [oldKey, tile] = handoff;
    gridState.tiles.delete(oldKey);
    gridState.tiles.set(s.tmux_pane, tile);
    gridState.order = gridState.order.map(key => key === oldKey ? s.tmux_pane : key);
    tile.pane = s.tmux_pane;
    tile.pending = false;
    tile.statusEl.textContent = 'Loading preview…';
    added = true;
  }
  // Keep existing tiles in place so they don't jump while watching; append new ones.
  const nextOrder = gridState.order.filter(key => byKey.has(key));
  for (const key of byKey.keys()) {
    if (!nextOrder.includes(key)) nextOrder.push(key);
  }
  for (const [key, tile] of [...gridState.tiles.entries()]) {
    if (!byKey.has(key)) {
      tile.resizeObserver?.disconnect();
      tile.terminal?.dispose();
      tile.el.remove();
      gridState.tiles.delete(key);
    }
  }
  gridState.order = nextOrder;
  const emptyEl = body.querySelector('.session-grid-empty');
  if (!nextOrder.length) {
    body.dataset.count = '0';
    const msg = !sessionReport ? 'Loading sessions…'
      : sessionReport.error ? 'Session list unavailable.'
      : renderNoActiveSessions();
    if (emptyEl?.emptyMarkup !== msg) {
      body.innerHTML = `<div class="empty session-grid-empty">${msg}</div>`;
      body.firstElementChild.emptyMarkup = msg;
    }
    return;
  }
  emptyEl?.remove();
  body.dataset.count = String(nextOrder.length);
  for (const key of nextOrder) {
    const session = byKey.get(key);
    let tile = gridState.tiles.get(key);
    if (!tile) {
      added ||= !session.pending;
      const article = document.createElement('article');
      article.className = 'card rule-card session-grid-tile';
      article.innerHTML = `<button type="button" class="session-open" onclick="selectGridSession(this)"></button>
        <div class="session-grid-tile-head"></div>
        <div class="session-grid-tile-body">
          <p class="session-grid-status" role="status">Loading preview…</p>
          <div class="session-grid-preview" aria-hidden="true"></div>
        </div>`;
      tile = {
        pane: session.pending ? null : key,
        pending: Boolean(session.pending),
        session,
        el: article,
        openBtn: article.querySelector('.session-open'),
        headEl: article.querySelector('.session-grid-tile-head'),
        statusEl: article.querySelector('.session-grid-status'),
        previewEl: article.querySelector('.session-grid-preview'),
        terminal: undefined,
        frame: undefined,
        resizeObserver: undefined,
        fontSize: undefined,
        cellRatio: undefined,
        visibleRows: undefined,
        headMarkup: '',
      };
      gridState.tiles.set(key, tile);
      body.appendChild(article);
    }
    tile.session = session;
    updateGridTileHeader(tile, session);
  }
  if (added && !gridState.polling) {
    pollSessionGridPreviews(gridState);
  }
}

function openSessionPane(session, navigate = true, options = {}) {
  const pane = session.tmux_pane || null;
  const { name, runtime, session_id: sessionId } = session;
  const hostname = session.hostname || null;
  const project = session.project ?? sessionProjectName(session);
  const returnToGrid = Boolean(options.returnToGrid);
  const pending = Boolean(session.pending && !pane);
  if (navigate) setSessionPath(session);
  if (selectedSession?.pane === pane && selectedSession.hostname === hostname
      && selectedSession.runtime === runtime && selectedSession.sessionId === sessionId
      && Boolean(selectedSession.pending) === pending) return;
  sessionPreviewRevision++;
  sessionGridOpen = false;
  closeSessionOverflow();
  stopSessionsGrid();
  clearSessionSelection();
  const selection = selectedSession = {
    pane,
    hostname,
    label: name || 'Untitled',
    runtime,
    project,
    metadata: session.metadata || {},
    sessionId,
    returnToGrid,
    pending,
    pendingId: pending ? (session.id || null) : null,
    controller: new AbortController(),
    pendingKeys: [],
    openedAt: Date.now(),
  };
  render();
  if (!pending) refreshSessionPreview(selection);
}

// A session opened while still reopening attaches to its tmux pane in place once the launch confirms.
function activatePendingSessionSelection(selection, pane, hostname = null) {
  if (!selection || selectedSession !== selection || !selection.pending || !pane) return;
  selection.pane = pane;
  selection.hostname ||= hostname || null;
  selection.pending = false;
  selection.pendingId = null;
  selection.openedAt = Date.now();
  render();
  const statusEl = document.getElementById('session-preview-status');
  if (statusEl && !selection.frame) statusEl.textContent = 'Loading terminal preview…';
  refreshSessionPreview(selection);
}

async function refreshSessionPreview(selection) {
  if (selectedSession !== selection) return;
  const status = document.getElementById('session-preview-status');
  const revision = selection.inputRevision;
  try {
    if (selection.sending) return;
    if (!window.Terminal) throw new Error('The terminal renderer is unavailable.');
    const query = new URLSearchParams({ pane: selection.pane });
    if (selection.hostname) query.set('hostname', selection.hostname);
    const response = await fetch('/api/ui/sessions/preview?' + query, {
      signal: selection.controller.signal,
      cache: 'no-store',
    });
    const frame = await response.json();
    if (selectedSession !== selection || revision !== selection.inputRevision) return;
    // Gone from the server and from the agent's fresh report: the session ended outside the UI.
    // A 404 alone can be brief (a restart in between), so the report has to agree.
    if (response.status === 404 && !selectionPaneLive(selection)
        && Date.now() - (selection.openedAt || 0) > SESSION_CLOSED_GRACE) {
      markSessionClosed(selection);
      return;
    }
    if (!response.ok) throw new Error(frame.error || 'Terminal preview unavailable.');
    renderSessionFrame(selection, frame);
    status.textContent = '';
  } catch (error) {
    if (selectedSession !== selection || revision !== selection.inputRevision) return;
    status.textContent = error.message;
  } finally {
    if (selectedSession === selection && !selection.closed) {
      selection.previewTimer = setTimeout(() => refreshSessionPreview(selection), 3000);
    }
  }
}

function compactSessionRows(frame, visibleRows) {
  const lines = frame.screen.replace(/\\n$/, '').split('\\n').slice(-frame.rows);
  const minimumGap = 4;
  const resetCodes = /\\x1b\\[(?:0|39|49|39;49)?m/g;
  let start = 0;
  let length = 0;
  let longestStart = 0;
  let longestLength = 0;
  for (let i = 0; i < lines.length; i++) {
    // Default-color reset codes can accompany blank rows. Other styles
    // may draw visible backgrounds even when there are no characters.
    if (lines[i].replace(resetCodes, '').trim() === '') {
      if (!length) start = i;
      length++;
      if (length >= longestLength) {
        longestStart = start;
        longestLength = length;
      }
    } else {
      length = 0;
    }
  }
  const gap = visibleRows == null ? 3 : Math.max(1, visibleRows - (lines.length - longestLength));
  if (longestLength >= minimumGap && longestLength > gap) {
    const lastBlank = longestStart + gap - 1;
    const removed = lines.splice(lastBlank, longestLength - gap);
    // Retain formatting resets so the following content keeps its colors.
    lines[lastBlank] = removed.flatMap(line => line.match(resetCodes) || []).join('') + lines[lastBlank];
  }
  return lines;
}

function observeSessionViewport(selection, host) {
  selection.resizeObserver = new ResizeObserver(() => {
    if (selectedSession !== selection) return;
    const screen = host.querySelector('.xterm-screen');
    const rowHeight = screen.getBoundingClientRect().height / selection.terminal.rows;
    if (!(rowHeight > 0)) return;
    const style = getComputedStyle(host);
    const clientHeight = host.clientHeight;
    const followBottom = host.scrollHeight - (selection.previewHeight ?? clientHeight) - host.scrollTop <= 2;
    selection.previewHeight = clientHeight;
    const height = clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
    const rows = Math.max(1, Math.floor(height / rowHeight));
    if (rows === selection.visibleRows) return;
    selection.visibleRows = rows;
    requestSessionPaint(selection, followBottom);
  });
  selection.resizeObserver.observe(host);
}

// Copy mode hides the terminal behind a frozen text snapshot; hold paints until it ends.
function requestSessionPaint(selection, scrollToBottom) {
  if (selection.terminal && selection.copyMode) {
    selection.paintPending = true;
    selection.pendingScrollToBottom ||= scrollToBottom;
    return;
  }
  selection.paintPending = false;
  selection.pendingScrollToBottom = false;
  paintSessionScreen(selection, selection.frame, scrollToBottom);
}

// xterm's default stack starts with Courier aliases that resolve to uneven fonts on some systems.
const SESSION_PREVIEW_FONT = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", "Liberation Mono", monospace';

// xterm's rows are positioned spans that native selection copies poorly, and every
// refresh redraws them; copy mode swaps in a read-only textarea holding the screen's text.
function toggleSessionCopyMode() {
  const selection = selectedSession;
  if (!selection?.terminal) return;
  const host = document.getElementById('session-preview');
  selection.copyMode = !selection.copyMode;
  // Input sent now would only show up after Done, so the prompt and its keys wait too.
  const input = document.getElementById('session-input');
  input.disabled = selection.copyMode || !selection.frame?.target;
  if (selection.copyMode) {
    const buffer = selection.terminal.buffer.active;
    const lines = [];
    for (let i = 0; i < buffer.length; i++) lines.push(buffer.getLine(i)?.translateToString(true) ?? '');
    while (lines.length && !lines[lines.length - 1]) lines.pop();
    const trimmed = buffer.length - lines.length;
    const field = document.createElement('textarea');
    field.id = 'session-copy';
    field.className = 'session-copy';
    field.readOnly = true;
    field.wrap = 'off';
    field.spellcheck = false;
    field.setAttribute('aria-label', 'Terminal text');
    field.value = lines.join('\\n');
    // Match xterm's cells, so the text keeps its size and wrapping.
    const screen = host.querySelector('.xterm-screen')?.getBoundingClientRect();
    const { scrollTop, scrollLeft } = host;
    host.hidden = true;
    host.after(field);
    render();
    if (screen?.width && screen.height) {
      const context = document.createElement('canvas').getContext('2d');
      context.font = `100px ${SESSION_PREVIEW_FONT}`;
      const advance = context.measureText('W').width / 100;
      const fontSize = screen.width / selection.terminal.cols / advance;
      const lineHeight = screen.height / selection.terminal.rows;
      field.style.fontSize = fontSize + 'px';
      field.style.lineHeight = lineHeight + 'px';
      // Chrome on Android enlarges the textarea's text by the system font size even with
      // text-size-adjust: none, but leaves xterm's rows alone; measure and undo it.
      // The computed style shows the enlarged sizes; failing that, the content's height does.
      const style = getComputedStyle(field);
      let fontScale = parseFloat(style.fontSize) / fontSize;
      let lineScale = parseFloat(style.lineHeight) / lineHeight;
      const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
      const contentHeight = field.scrollHeight - padding;
      const off = scale => !(scale > 0.99 && scale < 1.01);
      if (!off(fontScale) && !off(lineScale) && contentHeight > field.clientHeight - padding) {
        fontScale = lineScale = contentHeight / (lines.length * lineHeight);
      }
      if (off(fontScale) && fontScale > 0) field.style.fontSize = (fontSize / fontScale) + 'px';
      if (off(lineScale) && lineScale > 0) field.style.lineHeight = (lineHeight / lineScale) + 'px';
      // Reserve the trimmed trailing blank rows as bottom padding so scrollHeight matches xterm
      // and scrollTop is not clamped upward when scrolled to the bottom.
      if (trimmed > 0) {
        field.style.paddingBottom = (parseFloat(style.paddingBottom) + trimmed * lineHeight) + 'px';
      }
    }
    field.scrollTop = scrollTop;
    field.scrollLeft = scrollLeft;
  } else {
    const copy = document.getElementById('session-copy');
    const scrollTop = copy?.scrollTop;
    const scrollLeft = copy?.scrollLeft;
    copy?.remove();
    host.hidden = false;
    render();
    if (scrollTop != null) host.scrollTop = scrollTop;
    if (scrollLeft != null) host.scrollLeft = scrollLeft;
    if (selection.paintPending) requestSessionPaint(selection, selection.pendingScrollToBottom);
  }
}

function selectAllSessionCopy() {
  const field = document.getElementById('session-copy');
  if (!field) return;
  field.focus({ preventScroll: true });
  field.setSelectionRange(0, field.value.length);
}

// Copies the selection, or the whole snapshot when nothing is selected. A textarea
// keeps its selection range after the tap moves focus to the button.
async function copySessionCopy(btn) {
  const field = document.getElementById('session-copy');
  if (!field) return;
  const { selectionStart: start, selectionEnd: end, value } = field;
  await writeClipboard(start !== end ? value.slice(start, end) : value);
  btn.textContent = 'Copied';
  btn.disabled = true;
  setTimeout(() => { btn.textContent = 'Copy'; btn.disabled = false; }, 1200);
}

function renderSessionFrame(selection, frame, scrollToBottom = false) {
  const host = document.getElementById('session-preview');
  const previous = selection.frame;
  selection.frame = frame;
  const field = document.getElementById('session-input');
  field.disabled = !frame.target || Boolean(selection.copyMode);
  if (!selection.paintPending && previous?.screen === frame.screen
      && previous.cols === frame.cols && previous.rows === frame.rows) {
    if (scrollToBottom) host.scrollTop = host.scrollHeight;
    return;
  }
  requestSessionPaint(selection, scrollToBottom || !previous);
}

function openSessionPreviewLink(event, uri) {
  let url;
  try {
    url = new URL(uri);
  } catch {
    return;
  }
  if (url.protocol !== 'https:' && url.protocol !== 'http:') return;
  event.preventDefault();
  event.stopPropagation();
  if (IN_APP) window.location.assign(url.href);
  else window.open(url.href, '_blank', 'noopener,noreferrer');
}

function paintSessionScreen(selection, frame, scrollToBottom = false) {
  const host = document.getElementById('session-preview');
  const lines = compactSessionRows(frame, selection.visibleRows);
  const rows = lines.length;
  const oldCols = selection.terminal?.cols;
  if (!selection.terminal) {
    selection.terminal = createTerminal({
      cols: frame.cols, rows, theme: { background: '#0d1117', foreground: '#e6edf3' },
      disableStdin: true, convertEol: true, scrollback: 0, cursorInactiveStyle: 'none',
      fontFamily: SESSION_PREVIEW_FONT,
      linkHandler: { activate: openSessionPreviewLink },
    });
    if (window.WebLinksAddon) {
      selection.terminal.loadAddon(new window.WebLinksAddon.WebLinksAddon(openSessionPreviewLink));
    }
    // Without scrollback xterm turns wheel events into arrow keys and cancels
    // them, so the surrounding preview could only scroll from its padding.
    selection.terminal.attachCustomWheelEventHandler(() => false);
    selection.terminal.open(host);
    selection.terminal.textarea.tabIndex = -1;
    // xterm keeps its input textarea transparent over the cursor cell and focuses it on
    // mousedown; on a phone that opens the keyboard and moves the selection into it.
    // Touch selection goes through copy mode, so the textarea is unused.
    if (window.matchMedia('(pointer: coarse)').matches) {
      selection.terminal.textarea.inert = true;
      selection.terminal.textarea.style.pointerEvents = 'none';
    }
    // xterm's touch handlers cancel touchmove and its selection is mouse-only;
    // keep touches native so the preview scrolls.
    for (const type of ['touchstart', 'touchmove']) {
      host.addEventListener(type, event => event.stopPropagation(), { capture: true, passive: true });
    }
    // A long press fires contextmenu; xterm's right-click handler would then focus and
    // select its hidden textarea (moved under the finger with z-index 1000).
    host.addEventListener('contextmenu', event => {
      if (event.pointerType === 'touch' || event.sourceCapabilities?.firesTouchEvents) event.stopPropagation();
    }, { capture: true });
    observeSessionViewport(selection, host);
  }
  const terminal = selection.terminal;
  const followBottom = scrollToBottom || host.scrollHeight - host.clientHeight - host.scrollTop <= 2;
  terminal.resize(frame.cols, rows);
  terminal.write('\\x1bc\\x1b[?25l' + lines.join('\\n'), () => {
    if (selectedSession !== selection) return;
    const screen = host.querySelector('.xterm-screen');
    if (screen && oldCols !== frame.cols) {
      const gridWidth = screen.getBoundingClientRect().width * 100 / frame.cols;
      const scrollbarWidth = host.offsetWidth - host.clientWidth;
      host.closest('#session-terminal').style.setProperty(
        '--preview-grid-width', Math.ceil(gridWidth + scrollbarWidth) + 'px',
      );
    }
    if (followBottom) host.scrollTop = host.scrollHeight;
  });
}

function submitSessionInput(event) {
  event.preventDefault();
  const text = document.getElementById('session-input').value;
  if (selectedSession?.closed) {
    reopenClosedSession(text);
    return;
  }
  sendSessionInput({ text });
}

// A pane opened this recently may be missing from reports scanned before it started.
const SESSION_CLOSED_GRACE = 15000;

// The selected session's pane is live while a fresh agent report lists it.
function selectionPaneLive(selection) {
  return Boolean(sessionReport?.reported_at && Date.now() - sessionReport.reported_at * 1000 < 120000
    && sessionReport.sessions?.some(s => s.runtime === selection.runtime && s.tmux_pane === selection.pane));
}

// The open session ended outside the UI (exited, its tmux or VM restarted): keep its last
// screen, stop polling the dead pane, and let the prompt reopen it.
function markSessionClosed(selection) {
  if (!selection || selection.closed || selection.pending || !selection.pane) return;
  selection.closed = true;
  selection.reopening = false;
  clearTimeout(selection.previewTimer);
  selection.pendingKeys.length = 0;
  const status = document.getElementById('session-preview-status');
  if (selectedSession === selection && status) status.textContent = '';
  if (selectedSession === selection) render();
}

async function reopenClosedSession(text) {
  const selection = selectedSession;
  if (!selection?.closed || selection.reopening || !selection.sessionId) return;
  selection.reopening = true;
  const status = document.getElementById('session-preview-status');
  if (status) status.textContent = '';
  render();
  const prompt = text.trim() ? text : '';
  selection.submittingText = Boolean(prompt);
  await launchSession(
    { action: 'resume', runtime: selection.runtime, session_id: selection.sessionId, ...(prompt ? { prompt } : {}) },
    { selection },
  );
  selection.submittingText = false;
}

// The reopened session attaches to this view in place, keeping its last screen until the new one paints.
function reattachClosedSelection(selection, pane, hostname, prompted) {
  if (selectedSession !== selection) return;
  selection.pane = pane;
  selection.hostname = hostname || selection.hostname || null;
  selection.closed = false;
  selection.reopening = false;
  selection.openedAt = Date.now();
  selection.frame = undefined;
  const field = document.getElementById('session-input');
  if (field) {
    field.value = '';
    resizeSessionInput(field);
  }
  if (prompted) markSessionPrompted(selection.runtime, pane, selection.sessionId || '');
  render();
  refreshSessionPreview(selection);
}

function resizeSessionInput(field) {
  // An empty field's scrollHeight counts its wrapped placeholder (hidden on phones, squeezed by the keys).
  if (!field.value) {
    field.style.height = '';
    return;
  }
  field.style.height = 'auto';
  const border = field.offsetHeight - field.clientHeight;
  field.style.height = (field.scrollHeight + border) + 'px';
}

function handleSessionPromptKey(event) {
  if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229 || event.ctrlKey || event.metaKey) return;
  event.preventDefault();
  const field = event.currentTarget;
  if (field.readOnly) return;
  if (event.shiftKey || event.altKey) {
    if (field.value.length - (field.selectionEnd - field.selectionStart) >= field.maxLength) return;
    field.setRangeText('\\n', field.selectionStart, field.selectionEnd, 'end');
    // setRangeText fires no input event; the field's own handler resizes it and keeps drafts.
    field.dispatchEvent(new Event('input'));
  } else if (!event.repeat) {
    field.form.requestSubmit();
  }
}

async function sendSessionInput(action) {
  const selection = selectedSession;
  if (!selection?.frame?.target || selection.copyMode || selection.closed) return;
  const { key } = action;
  if (key && !selection.frame[tmuxKeyCapabilities[key] || 'can_send_arrows']) return;
  if (selection.sending) {
    if (key && selection.pendingKeys.length < 8) selection.pendingKeys.push(key);
    return;
  }
  const field = document.getElementById('session-input');
  const status = document.getElementById('session-preview-status');
  if (action.text?.includes('\\n') && !selection.frame.can_multiline) {
    status.textContent = 'Update the Yolodesk agent to send multiple lines.';
    return;
  }
  selection.sending = true;
  selection.submittingText = Boolean(action.text);
  selection.inputRevision = (selection.inputRevision || 0) + 1;
  field.readOnly = true;
  try {
    const response = await fetch('/api/ui/sessions/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        pane: selection.pane,
        target: selection.frame.target,
        ...(selection.hostname ? { hostname: selection.hostname } : {}),
        ...action,
      }),
      signal: selection.controller.signal,
    });
    const result = await response.json();
    if (selectedSession !== selection) return;
    if (!response.ok) throw new Error(result.error);
    if (!key) {
      if (action.text?.trim()) {
        markSessionPrompted(selection.runtime, selection.pane, selection.sessionId || '');
      }
      field.value = '';
      resizeSessionInput(field);
    }
    status.textContent = '';
    renderSessionFrame(selection, result, true);
  } catch (error) {
    selection.pendingKeys.length = 0;
    if (selectedSession === selection) status.textContent = error.message;
  } finally {
    selection.sending = false;
    selection.submittingText = false;
    field.readOnly = false;
    if (selectedSession === selection && selection.pendingKeys.length) {
      sendSessionInput({ key: selection.pendingKeys.shift() });
    }
  }
}

async function openSessionTtyd(event) {
  event.preventDefault();
  const selection = selectedSession;
  if (!selection || !selection.pane || selection.sharing) return;
  const tab = IN_APP ? null : window.open('about:blank', '_blank');
  let opened = false;
  selection.sharing = true;
  const statusLabel = document.getElementById('session-share-status');
  statusLabel.textContent = 'Starting ttyd…';
  const signal = selection.controller.signal;
  try {
    if (tab) {
      tab.opener = null;
      tab.document.title = 'ttyd';
      tab.document.body.textContent = 'Starting ttyd…';
      const referrer = tab.document.createElement('meta');
      referrer.name = 'referrer';
      referrer.content = 'no-referrer';
      tab.document.head.append(referrer);
    }
    const response = await fetch('/api/ui/sessions/share', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        pane: selection.pane,
        ...(selection.hostname ? { hostname: selection.hostname } : {}),
      }),
      signal,
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error || 'Could not request a terminal share.');
    for (let attempt = 0; attempt < 40 && selectedSession === selection; attempt++) {
      const status = await fetch('/api/ui/sessions/share/' + encodeURIComponent(request.id), { signal });
      const result = await status.json();
      if (selectedSession !== selection) return;
      if (!status.ok || result.error) throw new Error(result.error || 'Could not get the terminal URL.');
      if (result.url) {
        if (IN_APP) {
          statusLabel.textContent = '';
          window.location.assign(result.url);
        } else if (tab && !tab.closed) {
          tab.location.replace(result.url);
          opened = true;
          statusLabel.textContent = '';
        } else {
          const link = document.createElement('a');
          link.href = result.url;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.textContent = 'Open ttyd in a new tab ↗';
          statusLabel.replaceChildren(link);
        }
        return;
      }
      await new Promise(resolve => setTimeout(resolve, 2000));
    }
    throw new Error('Timed out waiting for the terminal.');
  } catch (error) {
    if (selectedSession === selection) statusLabel.textContent = error.message;
  } finally {
    if (!opened) tab?.close();
    selection.sharing = false;
  }
}

function renderProjectPill(project, extraClass = '') {
  if (!project) return '';
  const classes = ['pill', extraClass, 'project-pill', projectColorClass(project)].filter(Boolean).join(' ');
  return `<span class="${classes}" title="${esc(project)}">${esc(project)}</span>`;
}

// The session terminal's project pill is a button that shows that project's sessions.
function renderProjectFilterPill(project) {
  if (!project) return '';
  return `<button type="button" class="pill session-path project-pill ${projectColorClass(project)}" data-project="${esc(project)}"` +
    ` title="${esc(`Show ${project} sessions`)}" onclick="showProjectSessions(this.dataset.project)">${esc(project)}</button>`;
}

function showProjectSessions(project) {
  sessionProjectFilter = normalizeProjectKey(project);
  prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
  closeSessionTerminal();
}

// Agent label of a session: the agent preset it was started with from New session,
// else its runtime's name.
function sessionAgentLabel(session) {
  const preset = session.metadata && (session.metadata.agent_preset || session.metadata.preset);
  return typeof preset === 'string' && Object.hasOwn(AGENT_PRESETS, preset) && AGENT_PRESETS[preset].runtime === session.runtime
    ? preset : sessionRuntimes[session.runtime];
}

function renderSessionIdentity(session, project, linkProject = false) {
  const agent = sessionAgentLabel(session);
  return `${linkProject ? renderProjectFilterPill(project) : renderProjectPill(project, 'session-path')}<span class="pill session-agent ${esc(agent)}">${esc(agent)}</span>`;
}

function renderSessionTitle(label, statusIcon = '') {
  const title = `<strong class="session-name" title="${esc(label)}">${esc(label)}</strong>`;
  return statusIcon ? `<span class="session-title-row">${statusIcon}${title}</span>` : title;
}

function renderSessionHeading(session, project, label, statusIcon = '') {
  return `<span class="session-identity">${renderSessionIdentity(session, project)}</span>${renderSessionTitle(label, statusIcon)}`;
}

function renderSessionTime(activity) {
  return `<time datetime="${new Date(activity).toISOString()}" title="${esc(fmtDateTime(activity))}">${esc(fmtHumanTime(activity))}</time>`;
}

// Delete mode: the trash button in the Closed Sessions header turns it on, cards
// then toggle selection, and "Delete (N)" deletes every selected session at once.
let sessionDeleteMode = false;
const sessionsToDelete = new Set();
// Delete mode left with nothing selected turns itself off after a while.
const SESSION_DELETE_IDLE_MS = 15000;
let sessionDeleteIdleTimer = null;

function armSessionDeleteIdleTimer() {
  clearTimeout(sessionDeleteIdleTimer);
  sessionDeleteIdleTimer = sessionDeleteMode && !sessionsToDelete.size
    ? setTimeout(() => setSessionDeleteMode(false), SESSION_DELETE_IDLE_MS)
    : null;
}

const CONTINUE_DEFAULT_PROMPT = 'Briefly summarize where the session left off and ask how to proceed.';
let openSessionOverflowKey = null;
let pendingContinueFrom = null;

function renderPendingContinueBanner() {
  const row = document.getElementById('new-session-continue-pill');
  const form = document.getElementById('new-session-form');
  const promptEl = document.getElementById('new-session-prompt');
  if (form) form.classList.toggle('has-continue', Boolean(pendingContinueFrom));
  if (promptEl) {
    if (pendingContinueFrom) {
      promptEl.placeholder = CONTINUE_DEFAULT_PROMPT;
    } else {
      const projectId = document.getElementById('new-session-project-id')?.value || '';
      const project = (Array.isArray(state.projects) ? state.projects : []).find(p => p.id === projectId);
      promptEl.placeholder = project ? `Work on ${project.name}` : 'Initial prompt';
    }
  }
  if (!row) return;
  if (!pendingContinueFrom) {
    row.hidden = true;
    row.replaceChildren();
    return;
  }
  const title = pendingContinueFrom.name || 'Untitled';
  const point = pendingContinueFrom.log_timestamp || pendingContinueFrom.forked_at || '';
  const tip = `${pendingContinueFrom.runtime} · ${pendingContinueFrom.session_id}${point ? ` · ${point}` : ''}`;
  row.innerHTML = `<span class="session-continue-pill" title="${esc(tip)}">
    <span>Continue session ${esc(title)}</span>
    <button type="button" onclick="cancelPendingContinue()" title="Remove continued session" aria-label="Remove continued session">×</button>
  </span>`;
  row.hidden = false;
}

function clearPendingContinueFrom() {
  pendingContinueFrom = null;
  continueDraft = '';
  renderPendingContinueBanner();
}

// Text typed for the fork stays as the New session prompt; without any, the earlier prompt returns.
function cancelPendingContinue() {
  const typed = continueDraft;
  clearPendingContinueFrom();
  if (typed) setNewSessionDraft(typed);
  fillNewSessionPrompt(newSessionDraft);
}

function closeSessionOverflow() {
  if (!openSessionOverflowKey) return;
  openSessionOverflowKey = null;
  document.querySelectorAll('.session-overflow-menu:not([hidden])').forEach(menu => {
    menu.hidden = true;
    const btn = menu.previousElementSibling;
    if (btn) btn.setAttribute('aria-expanded', 'false');
  });
}

function toggleSessionOverflow(button, event) {
  if (event) event.stopPropagation();
  const key = button.dataset.overflowKey || '';
  const wasOpen = openSessionOverflowKey === key;
  closeSessionOverflow();
  if (wasOpen || !key) return;
  openSessionOverflowKey = key;
  const menu = button.nextElementSibling;
  if (menu) menu.hidden = false;
  button.setAttribute('aria-expanded', 'true');
}

document.addEventListener('click', event => {
  if (openSessionOverflowKey && !event.target.closest('.session-overflow')) {
    closeSessionOverflow();
  }
});

document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && openSessionOverflowKey) {
    closeSessionOverflow();
  }
});

function buildContinueSessionPrefix(meta) {
  const id = meta.session_id || '';
  const runtime = meta.runtime || '';
  const title = (meta.name || 'Untitled').trim();
  const runtimeLabel = {
    antigravity: 'Antigravity (agy)',
    claude: 'Claude Code',
    codex: 'Codex',
    copilot: 'GitHub Copilot CLI',
    pi: 'Pi',
  }[runtime] || runtime;
  return [
    `Continue the work from the ${runtimeLabel} session "${title}" (ID: ${id}).`,
    '',
    'Locate and read its local session transcript to recover full context, decisions, and current state.',
  ].join('\\n');
}

function startContinueOrForkSession(session, mode) {
  if (!session || !session.session_id) return;
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const sessProjectName = sessionProjectName(session);
  const matchedProject = sessProjectName
    ? projects.find(p => normalizeProjectKey(p.name) === normalizeProjectKey(sessProjectName))
    : null;
  const activeFilter = activeSessionProjectFilter();
  const currentProject = activeFilter
    ? projects.find(p => normalizeProjectKey(p.name) === activeFilter)
    : null;
  const targetProject = matchedProject || currentProject || (projects.length === 1 ? projects[0] : null);
  if (!targetProject) {
    sessionActionError = 'Pick a saved project in the filter to continue this session.';
    render();
    window.scrollTo({ top: 0, behavior: 'smooth' });
    return;
  }
  sessionActionError = '';
  const forkedAt = new Date().toISOString();
  const logTimestamp = session.updated_at ? new Date(session.updated_at * 1000).toISOString() : null;
  pendingContinueFrom = {
    runtime: session.runtime,
    session_id: session.session_id,
    name: (session.name || 'Untitled').trim().slice(0, 200),
    fork_mode: mode,
    forked_at: forkedAt,
    ...(logTimestamp ? { log_timestamp: logTimestamp } : {}),
  };
  const targetKey = normalizeProjectKey(targetProject.name);
  if (activeSessionProjectFilter() !== targetKey) {
    setSessionProjectFilter(targetKey);
  }
  renderPendingContinueBanner();
  continueDraft = '';
  fillNewSessionPrompt('');
  document.getElementById('new-session-prompt')?.focus({ preventScroll: true });
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function continueOrForkSession(button, event) {
  if (event) event.stopPropagation();
  closeSessionOverflow();
  const { sessionId, runtime, forkMode } = button.dataset;
  const mode = forkMode === 'fork' ? 'fork' : 'continue';
  const session = sessionReport?.sessions?.find(
    s => s.runtime === runtime && s.session_id === sessionId
      && (mode === 'fork' ? Boolean(s.tmux_pane) : !s.tmux_pane)
  );
  if (!session) return;
  startContinueOrForkSession(session, mode);
}

function renderSessionCardActions(s, mode, primaryBtnHtml, disabled) {
  const label = mode === 'fork' ? 'Fork in…' : 'Continue in…';
  const disabledAttr = disabled ? 'disabled' : '';
  const overflowKey = `${mode}/${s.runtime}/${s.session_id}`;
  const menuOpen = openSessionOverflowKey === overflowKey;
  const inlineBtn = `<button type="button" class="ghost session-continue-inline"
    data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-fork-mode="${mode}"
    onclick="continueOrForkSession(this, event)" ${disabledAttr}>${label}</button>`;
  const overflowMenu = `<div class="session-overflow">
    <button type="button" class="ghost icon-btn session-overflow-toggle"
      data-overflow-key="${esc(overflowKey)}" aria-haspopup="menu" aria-expanded="${menuOpen}"
      aria-label="More session actions" title="More actions"
      onclick="toggleSessionOverflow(this, event)" ${disabledAttr}>${ICON_MORE}</button>
    <div class="session-overflow-menu" role="menu"${menuOpen ? '' : ' hidden'}>
      <button type="button" role="menuitem"
        data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-fork-mode="${mode}"
        onclick="continueOrForkSession(this, event)">${label}</button>
    </div>
  </div>`;
  return `<div class="session-action session-card-actions">${inlineBtn}${primaryBtnHtml}${overflowMenu}</div>`;
}

function setSessionDeleteMode(on) {
  closeSessionOverflow();
  sessionDeleteMode = on;
  sessionsToDelete.clear();
  armSessionDeleteIdleTimer();
  render();
}

function toggleSessionForDelete(button) {
  const key = `${button.dataset.runtime}/${button.dataset.sessionId}`;
  if (!sessionsToDelete.delete(key)) sessionsToDelete.add(key);
  armSessionDeleteIdleTimer();
  render();
}

async function deleteSelectedSessions() {
  const sessions = [...sessionsToDelete].map(key => {
    const slash = key.indexOf('/');
    return { runtime: key.slice(0, slash), session_id: key.slice(slash + 1) };
  });
  if (!sessions.length) return;
  setSessionDeleteMode(false);
  const marks = sessions.map(s => ({ ...s, at: Date.now(), confirmed: false }));
  deletingSessions.push(...marks);
  for (const s of sessions) recentlyClosedAt.delete(`${s.runtime}/${s.session_id}`);
  sessionActionError = '';
  render();
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
  const endpoint = '/api/ui/sessions/launch';
  let failed = sessions;
  try {
    const response = await fetch(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, action: 'delete_recent_many', sessions }),
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error);
    let result;
    for (let i = 0; i < 48; i++) {
      const status = await fetch(endpoint + '/' + request.id);
      result = await status.json();
      if (!status.ok || result.error) throw new Error(result.error);
      if (result.removed) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    if (!result?.removed) throw new Error('The agent did not confirm the deletion.');
    failed = result.failed || [];
    if (failed.length) sessionActionError = `Could not delete ${failed.length} of ${sessions.length} sessions.`;
  } catch (error) {
    sessionActionError = error.message;
  }
  const isFailed = mark => failed.some(f => isClosingSession(f, mark));
  for (const mark of marks) mark.confirmed = !isFailed(mark);
  deletingSessions = deletingSessions.filter(p => !marks.includes(p) || p.confirmed);
  await fetchSessions();
}

function renderSessionDeleteControls(sessions) {
  const deletable = new Set(sessions.filter(canDeleteClosedSession).map(s => `${s.runtime}/${s.session_id}`));
  for (const key of sessionsToDelete) if (!deletable.has(key)) sessionsToDelete.delete(key);
  // With nothing to delete, an invisible stand-in keeps the header as tall as with the button.
  if (!sessionDeleteMode && !deletable.size) {
    return `<button type="button" class="ghost icon-btn session-delete-toggle" style="visibility:hidden"
    disabled tabindex="-1" aria-hidden="true">${ICON_TRASH}</button>`;
  }
  // The trash button enters delete mode and turns red; clicked again it deletes the
  // selected sessions, or leaves delete mode when nothing is selected.
  const count = sessionsToDelete.size;
  const [cls, action, label] = !sessionDeleteMode
    ? ['ghost', 'setSessionDeleteMode(true)', 'Select sessions to delete']
    : count
      ? ['del-btn', 'deleteSelectedSessions()', `Delete ${count} selected session${count === 1 ? '' : 's'}`]
      : ['del-btn', 'setSessionDeleteMode(false)', 'Cancel deleting'];
  return `<button type="button" class="${cls} icon-btn session-delete-toggle" onclick="${action}"
    title="${esc(label)}" aria-label="${esc(label)}">${ICON_TRASH}</button>`;
}

function canDeleteClosedSession(s) {
  if (!s.session_id || s.pending || deletingSessionFor(s)) return false;
  const closing = closingSessionFor(s);
  return Date.now() - sessionReport.reported_at * 1000 < 120000 && !(closing && !closing.confirmed);
}

const SESSION_ACTIVITY_LABELS = {
  waiting_for_approval: 'Waiting for approval',
  working: 'Working',
  ready: 'Ready',
  waiting_for_input: 'Waiting for input',
};

// A request belongs to a session when the agent's conversation id in its context matches.
function requestMatchesSession(request, session) {
  const context = request.context || {};
  const runtime = { 'claude-code': 'claude', agy: 'antigravity' }[context.runtime] || context.runtime;
  const id = context.session_id || context.thread_id || context.conversation_id;
  return Boolean(session.session_id) && runtime === session.runtime
    && typeof id === 'string' && id.toLowerCase() === session.session_id;
}

// The live tmux session a request comes from, if the latest session report knows it.
function sessionForRequest(request) {
  return sessionReport?.sessions?.find(s => s.tmux_pane && requestMatchesSession(request, s));
}

// The server records the session's project when the request arrives.
function requestProjectName(request) {
  return typeof request.project === 'string' ? request.project : '';
}

function renderRequestSession(session) {
  if (!session) return '';
  const name = session.name || 'Untitled';
  return `<button type="button" class="ghost request-session" data-tmux-pane="${esc(session.tmux_pane)}"
    data-runtime="${esc(session.runtime)}" onclick="openRequestSession(this)"
    title="Open terminal: ${esc(name)}">${esc(name)}</button>`;
}

function openRequestSession(button) {
  const { tmuxPane, runtime } = button.dataset;
  const session = sessionReport?.sessions?.find(s => s.tmux_pane === tmuxPane && s.runtime === runtime);
  if (!session) return;
  const fromGrid = activeTab === 'sessions' && sessionGridOpen;
  if (activeTab !== 'sessions') setTab('sessions');
  openSessionPane(session, true, { returnToGrid: fromGrid });
}

function sessionActivityState(session) {
  const awaitingApproval = state.pending.some(request =>
    request.status === 'pending' && requestMatchesSession(request, session));
  if (awaitingApproval) return 'waiting_for_approval';
  const prompted = sessionPromptActivity.get(`${session.runtime}/${session.tmux_pane}`);
  if (prompted && Date.now() - prompted.at < PROMPT_ACTIVITY_TTL
      && (!prompted.sessionId || prompted.sessionId === session.session_id)) return 'working';
  return Object.hasOwn(SESSION_ACTIVITY_LABELS, session.activity) ? session.activity : 'ready';
}

function renderSessionStatusIcon(kind, label) {
  if (!kind || !label) return '';
  const icon = kind === 'working'
    ? '<span class="session-status-icon" aria-hidden="true"><span></span><span></span><span></span></span>'
    : '<span class="session-status-icon" aria-hidden="true"></span>';
  return `<span class="session-status-bullet session-activity--${esc(kind)}" title="${esc(label)}" aria-hidden="true">${icon}</span>`;
}

function renderSessionActivityLabel(label) {
  return label ? `<span class="pill session-activity">${esc(label)}</span>` : '';
}

// Unlike activity labels, these stay visible on mobile: Starting/Reopening/Deleting
// cards have no other way to say what is happening.
function renderSessionPendingLabel(label) {
  return `<span class="pill session-pending-label">${esc(label)}</span>`;
}

// emptyHtml is markup (callers escape any text in it), so it can hold a link.
function renderSessionSection(title, sessions, interactive, emptyHtml, headerExtra = '') {
  const cards = sessions.map(s => {
    const project = sessionProjectName(s);
    const edge = projectEdgeClass(project);
    if (s.pending) {
      const status = s.action === 'resume' ? 'Reopening…' : 'Starting…';
      return `<article class="card session-card session-pending-card${edge}" aria-busy="true">
        <span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled', renderSessionStatusIcon('pending', status))}
        </span><span class="meta session-meta">${renderSessionPendingLabel(status)}</span></article>`;
    }
    const activity = s.updated_at * 1000;
    if (!interactive && deletingSessionFor(s)) {
      return `<article class="card session-card session-pending-card${edge}" aria-busy="true">
        <span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled')}
        </span><span class="meta session-meta">${renderSessionTime(activity)}</span>
        <span class="session-action session-terminal-actions">${renderSessionPendingLabel('Deleting…')}</span></article>`;
    }
    const closing = !interactive && closingSessionFor(s);
    const closingPending = Boolean(closing && !closing.confirmed);
    const statusKind = interactive ? sessionActivityState(s) : '';
    const statusLabel = interactive ? (SESSION_ACTIVITY_LABELS[statusKind] || '') : '';
    const statusPill = renderSessionActivityLabel(statusLabel);
    const contents = `<span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled', renderSessionStatusIcon(statusKind, statusLabel))}
    </span><span class="meta session-meta">
      ${statusPill}
      ${renderSessionTime(activity)}
    </span>`;
    if (!interactive) {
      const canManage = canDeleteClosedSession(s);
      if (sessionDeleteMode && canManage) {
        const marked = sessionsToDelete.has(`${s.runtime}/${s.session_id}`);
        return `<article class="card session-card session-delete-card${marked ? ' session-delete-marked' : ''}${edge}">
          <button type="button" class="session-open" aria-label="Mark ${esc(s.name || 'Untitled')} for deletion"
            aria-pressed="${marked}" data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"
            onclick="toggleSessionForDelete(this)"></button>${contents}
          <span class="session-action session-delete-check" aria-hidden="true"><span class="session-delete-sizer">Reopen</span><span class="session-checkbox">${marked ? ICON_CHECK : ''}</span></span></article>`;
      }
      let closedActions = '';
      if (canManage && !sessionDeleteMode) {
        const busy = sessionBusy(s.runtime, s.session_id);
        const canReopen = Boolean(s.directories?.length || s.cwd);
        const reopenBtn = canReopen
          ? `<button type="button" class="ghost" data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"
              onclick="launchSession({action: 'resume', runtime: this.dataset.runtime, session_id: this.dataset.sessionId})"
              ${busy ? 'disabled' : ''}>Reopen</button>`
          : '';
        closedActions = renderSessionCardActions(s, 'continue', reopenBtn, busy);
      } else if (closingPending) {
        // Closing… takes the slot the Reopen button gets once the close is confirmed.
        closedActions = `<span class="session-action session-terminal-actions">${renderSessionPendingLabel('Closing…')}</span>`;
      }
      return `<article class="card session-card${edge}">${contents}${closedActions}</article>`;
    }
    const selected = Boolean(selectedSession?.pane) && selectedSession.pane === s.tmux_pane;
    const closeRequested = Boolean(closingSessionFor(s));
    const activeBusy = sessionBusy(s.runtime, s.session_id);
    const closeButton = s.session_id && (statusKind !== 'working' || closeRequested) ? `<button type="button" class="ghost"
      data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-pane="${esc(s.tmux_pane)}"
      onclick="launchSession({action: 'close', runtime: this.dataset.runtime, session_id: this.dataset.sessionId, pane: this.dataset.pane})"
      ${activeBusy ? 'disabled' : ''}>${closeRequested ? 'Closing…' : 'Close'}</button>` : '';
    const activeActions = s.session_id
      ? renderSessionCardActions(s, 'fork', closeButton, activeBusy)
      : '';
    return `<article class="card rule-card session-card session-active-card${edge}">
      <button type="button" class="session-open" aria-label="Open ${esc(s.name || 'Untitled')}"
      data-tmux-pane="${esc(s.tmux_pane)}" data-runtime="${esc(s.runtime)}" data-project="${esc(project)}"
      data-session-id="${esc(s.session_id || '')}" aria-pressed="${selected}"
      onclick="selectActiveSession(this)"></button>${contents}${activeActions}</article>`;
  }).join('');
  const header = interactive ? ''
    : headerExtra ? `<div class="session-launch-controls"><h2 class="panel-title">${esc(title)}</h2>${headerExtra}</div>`
    : `<h2 class="panel-title">${esc(title)}</h2>`;
  return `<section class="session-section" ${interactive ? 'aria-labelledby="active-sessions-title"' : 'id="sessions-closed"'}>
    ${header}
    ${cards || `<div class="empty">${emptyHtml}</div>`}</section>`;
}

function renderReviewSessionsSection(reviews) {
  const cards = reviews.map(s => {
    const activity = s.updated_at * 1000;
    return `<article class="card session-card${projectEdgeClass(sessionProjectName(s))}"><span class="session-description">${renderSessionHeading(s, sessionProjectName(s), s.name || 'Untitled')}
      </span><span class="meta session-meta">
        <time datetime="${new Date(activity).toISOString()}" title="${esc(fmtDateTime(activity))}">${esc(fmtHumanTime(activity))}</time>
      </span></article>`;
  }).join('');
  return `<details id="sessions-reviews" class="session-section session-reviews">
    <summary class="panel-title">AI reviews (${reviews.length})</summary>
    ${cards}</details>`;
}

function renderSessionsView(app) {
  if (!document.getElementById('session-tables')) {
    app.innerHTML = `<div id="sessions-nav"></div><div id="session-launch">
        <h2 id="new-session-title" class="panel-title session-new-title">New session</h2>
        <form id="new-session-form" class="card session-launch-form" aria-labelledby="new-session-title"
          onsubmit="submitNewSession(event)">
          <input type="hidden" id="new-session-project-id" name="project_id" value="">
          <div class="session-launch-options">
            <div class="session-launch-agents" role="group" aria-label="Agent"
              onchange="prefSet(NEW_SESSION_RUNTIME_KEY, event.target.value)">
              ${renderAgentPresetInputs()}
            </div>
          </div>
          <div id="new-session-agent-status" class="meta" role="status" hidden></div>
          <div id="new-session-continue-pill" class="session-continue-row" hidden></div>
          <div class="session-new-prompt-wrap">
            <textarea id="new-session-prompt" class="session-prompt" name="prompt" aria-label="Initial prompt"
              placeholder="Initial prompt" maxlength="8000" rows="1" enterkeyhint="send"
              onkeydown="handleSessionPromptKey(event)" oninput="handleNewSessionPromptInput(this)"></textarea>
            <button id="new-session-create-btn" type="submit" class="session-create-btn">Create</button>
          </div>
        </form>
        <output id="session-list-status" class="meta" role="status"></output>
        <div class="session-launch-controls">
          <h2 id="active-sessions-title" class="panel-title">Active sessions</h2>
          <button id="sessions-grid-open" type="button" class="ghost icon-btn session-grid-open"
            onclick="toggleSessionsGrid()" title="Preview all" aria-label="Preview all" aria-pressed="false">${ICON_GRID}</button>
        </div>
      </div>
      <section id="session-grid" aria-label="Active sessions preview" hidden>
        <div class="session-grid-body"></div>
      </section>
      <div id="session-tables"></div>
      <section id="session-terminal" aria-labelledby="session-terminal-title" hidden>
        <div class="session-terminal-bar">
          <button id="session-terminal-close" type="button" class="ghost" aria-label="Back to sessions" onclick="closeSessionTerminal()">‹</button>
          <div id="session-terminal-identity" class="session-identity"></div>
          <h2 id="session-terminal-title" class="panel-title"></h2>
          <div class="session-terminal-actions">
            <button id="session-copy-done-top" type="button" class="ghost" onclick="toggleSessionCopyMode()" title="Leave copy mode">Done</button>
            <button id="session-terminate" type="button" class="ghost" onclick="closeSelectedSession()" hidden>Close</button>
            <div id="session-terminal-overflow" class="session-overflow">
              <button type="button" class="ghost icon-btn session-overflow-toggle"
                data-overflow-key="terminal" aria-haspopup="menu" aria-expanded="false"
                aria-label="More session actions" title="More actions"
                onclick="toggleSessionOverflow(this, event)">${ICON_MORE}</button>
              <div class="session-overflow-menu" role="menu" hidden>
                <button id="session-copy-mode-item" type="button" role="menuitem" title="Select text to copy"
                  onclick="closeSessionOverflow(); toggleSessionCopyMode()">Select</button>
                <button id="session-ttyd" type="button" role="menuitem"
                  onclick="closeSessionOverflow(); openSessionTtyd(event)">Start ttyd <span aria-hidden="true">↗</span></button>
                <button id="session-fork-item" type="button" role="menuitem" onclick="forkSelectedSession()">Fork in…</button>
              </div>
            </div>
          </div>
        </div>
        <div class="session-terminal-content"></div>
      </section>`;
    initNewSessionForm();
  }
  const overlayOpen = Boolean(selectedSession);
  document.getElementById('session-launch').hidden = overlayOpen;
  const awaitingRoute = sessionFromPath() && !selectedSession;
  const inactiveRoute = awaitingRoute && sessionReport?.reported_at;
  const routeStatus = awaitingRoute
    ? (inactiveRoute ? 'This session is not active in tmux.' : 'Waiting for the session list…') : '';
  const listStatus = document.getElementById('session-list-status');
  listStatus.textContent = sessionActionError || routeStatus;
  listStatus.classList.toggle('text-danger', Boolean(sessionActionError || inactiveRoute));
  renderNewSessionProjects();
  const gridToggle = document.getElementById('sessions-grid-open');
  gridToggle.setAttribute('aria-pressed', String(sessionGridOpen));
  gridToggle.title = sessionGridOpen ? 'Show session list' : 'Preview all';
  gridToggle.setAttribute('aria-label', gridToggle.title);
  const tables = document.getElementById('session-tables');
  tables.hidden = overlayOpen;
  const markup = renderSessions(sessionGridOpen);
  if (tables.sessionMarkup !== markup) {
    const focusedPane = document.activeElement?.closest('[data-tmux-pane]')?.dataset.tmuxPane;
    const focusedDeleteToggle = document.activeElement?.classList.contains('session-delete-toggle');
    const reviewsOpen = Boolean(tables.querySelector('.session-reviews')?.open);
    tables.innerHTML = markup;
    tables.sessionMarkup = markup;
    if (reviewsOpen) {
      const details = tables.querySelector('.session-reviews');
      if (details) details.open = true;
    }
    if (focusedPane) {
      tables.querySelector(`.session-open[data-tmux-pane="${CSS.escape(focusedPane)}"]`)?.focus();
    } else if (focusedDeleteToggle) {
      tables.querySelector('.session-delete-toggle')?.focus({ preventScroll: true });
    }
  }
  renderSessionsNav(overlayOpen);
  const grid = document.getElementById('session-grid');
  const showGrid = sessionGridOpen && !selectedSession;
  grid.hidden = !showGrid;
  if (showGrid) {
    renderSessionsGrid(grid);
  } else if (sessionGridState) {
    stopSessionsGrid();
    grid.querySelector('.session-grid-body').replaceChildren();
  }
  const terminal = document.getElementById('session-terminal');
  const opening = selectedSession && terminal.sessionSelection !== selectedSession;
  terminal.hidden = !selectedSession;
  const content = terminal.querySelector('.session-terminal-content');
  if (!selectedSession) {
    content.replaceChildren();
    terminal.sessionSelection = undefined;
    return;
  }
  const closeTermBtn = document.getElementById('session-terminal-close');
  const backLabel = selectedSession.returnToGrid ? 'Back to all sessions' : 'Back to sessions';
  closeTermBtn.setAttribute('aria-label', backLabel);
  closeTermBtn.title = backLabel;
  const { label, runtime, project, pane } = selectedSession;
  const closed = Boolean(selectedSession.closed);
  const reopening = Boolean(selectedSession.pending || selectedSession.reopening);
  const session = pane && !closed ? sessionReport?.sessions?.find(s => s.tmux_pane === pane && s.runtime === runtime) : null;
  const status = reopening ? 'pending' : (closed ? 'closed' : (session ? sessionActivityState(session) : ''));
  const statusLabel = reopening ? 'Reopening…' : (closed ? 'Closed' : SESSION_ACTIVITY_LABELS[status]);
  const title = document.getElementById('session-terminal-title');
  const heading = renderSessionTitle(label, renderSessionStatusIcon(status, statusLabel));
  if (title.sessionHeading !== heading) {
    title.innerHTML = heading;
    title.sessionHeading = heading;
  }
  const identity = document.getElementById('session-terminal-identity');
  const details = renderSessionIdentity(
    session || { runtime, metadata: selectedSession.metadata },
    (session ? sessionProjectName(session) : '') || project,
    true,
  );
  if (identity.sessionDetails !== details) {
    identity.innerHTML = details;
    identity.sessionDetails = details;
  }
  const sessionId = session?.session_id || selectedSession.sessionId;
  const closeRequested = Boolean(closingSessionFor({ runtime, session_id: sessionId }));
  const canClose = Boolean(pane && sessionId && (status !== 'working' || closeRequested));
  const termBusy = sessionBusy(runtime, sessionId);
  const terminateBtn = document.getElementById('session-terminate');
  // A session that ended outside the UI swaps Close for Reopen.
  terminateBtn.hidden = closed ? !sessionId : !canClose;
  terminateBtn.disabled = termBusy || reopening;
  terminateBtn.textContent = closed ? (reopening ? 'Reopening…' : 'Reopen') : (closeRequested ? 'Closing…' : 'Close');
  terminal.classList.toggle('session-closed', closed);
  const promptField = document.getElementById('session-input');
  if (promptField) {
    promptField.placeholder = closed ? 'Session closed · type to reopen' : '↲ to send · Shift+↲ for a new line';
    if (closed) promptField.disabled = reopening || !sessionId;
  }
  const ttydBtn = document.getElementById('session-ttyd');
  // A closed session has no pane for ttyd to attach to; reopening brings the item back.
  ttydBtn.hidden = closed;
  ttydBtn.disabled = !pane || closed;
  const forkItem = document.getElementById('session-fork-item');
  forkItem.hidden = !sessionId;
  // As on the session cards: a running session forks, a closed one continues.
  forkItem.textContent = closed ? 'Continue in…' : 'Fork in…';
  // Select and ttyd stay usable while the session is busy; only Fork waits.
  forkItem.disabled = termBusy;
  // Copy mode swaps the bar's actions and the prompt for its own buttons (see the CSS).
  terminal.classList.toggle('copy-mode', Boolean(selectedSession.copyMode));
  if (opening) {
    terminal.sessionSelection = selectedSession;
    terminal.style.removeProperty('--preview-grid-width');
    content.innerHTML = `<p id="session-preview-status" class="session-terminal-status" role="status">${selectedSession.pending ? 'Reopening session…' : 'Loading terminal preview…'}</p>
        <p id="session-share-status" class="session-terminal-status" role="status"></p>
        <div id="session-preview" class="session-preview" aria-label="Terminal screen"></div>
        <form class="session-input" onsubmit="submitSessionInput(event)">
          <textarea id="session-input" class="session-prompt" rows="1" aria-label="Terminal input"
            placeholder="↲ to send · Shift+↲ for a new line"
            onkeydown="handleSessionPromptKey(event)" oninput="resizeSessionInput(this)"
            maxlength="1024" autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="send" disabled></textarea>
          <div class="session-keys">
            <button type="button" class="session-key-wide" onclick="sendSessionInput({ key: 'TabOnly' })" title="Tab" aria-label="Send Tab">Tab</button>
            <button type="button" class="session-key-glyph" onclick="sendSessionInput({ text: '' })" title="Enter" aria-label="Send Enter"><svg class="key-glyph" viewBox="0 0 10 12" aria-hidden="true"><path d="M8.5 0.75V8.5H1.5M4.5 5.5L1.5 8.5L4.5 11.5"/></svg></button>
            <button type="button" class="session-key-wide" onclick="sendSessionInput({ key: 'Escape' })" title="Escape (Shift+Esc)" aria-label="Send Escape">Esc</button>
            <button type="button" onclick="sendSessionInput({ key: 'Up' })" title="Up (Shift+↑)" aria-label="Send Up">↑</button>
            <button type="button" onclick="sendSessionInput({ key: 'Down' })" title="Down (Shift+↓)" aria-label="Send Down">↓</button>
            <button type="button" onclick="sendSessionInput({ key: 'BSpace' })" title="16× Backspace (Shift+Backspace)" aria-label="Send 16 backspaces">⌫</button>
          </div>
          <button type="button" class="session-reopen-key" onclick="reopenClosedSession('')">Reopen</button>
          <div class="session-copy-actions">
            <button type="button" class="ghost" onclick="selectAllSessionCopy()">Select all</button>
            <button type="button" class="ghost" onclick="copySessionCopy(this)" title="Copy the selection, or everything when nothing is selected">Copy</button>
            <button type="button" class="ghost" onclick="toggleSessionCopyMode()" title="Leave copy mode">Done</button>
          </div>
        </form>`;
    const draft = takeSessionDraft(selectedSession);
    if (draft) {
      const field = document.getElementById('session-input');
      field.value = draft;
      resizeSessionInput(field);
    }
    document.getElementById('session-terminal-close').focus({ preventScroll: true });
  }
}

function forkSelectedSession() {
  if (!selectedSession) return;
  const { runtime, pane, hostname, closed } = selectedSession;
  const mode = closed ? 'continue' : 'fork';
  const session = pane && !closed ? sessionReport?.sessions?.find(
    s => s.tmux_pane === pane && s.runtime === runtime && (!hostname || s.hostname === hostname)
  ) : null;
  const sessionId = session?.session_id || selectedSession.sessionId;
  if (!sessionId || sessionBusy(runtime, sessionId)) return;
  closeSessionOverflow();
  const fallback = {
    runtime,
    session_id: sessionId,
    name: selectedSession.label,
    metadata: selectedSession.project ? { project: selectedSession.project } : {},
    tmux_pane: closed ? null : pane,
  };
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  render();
  startContinueOrForkSession(session || fallback, mode);
}

function closeSelectedSession() {
  if (selectedSession?.closed) {
    reopenClosedSession(document.getElementById('session-input')?.value || '');
    return;
  }
  if (!selectedSession?.pane) return;
  closeSessionOverflow();
  const { runtime, pane } = selectedSession;
  const session = sessionReport?.sessions?.find(s => s.tmux_pane === pane && s.runtime === runtime);
  const sessionId = session?.session_id || selectedSession.sessionId;
  if (!sessionId || sessionBusy(runtime, sessionId)) return;
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  launchSession({ action: 'close', runtime, session_id: sessionId, pane });
}

function closeSessionTerminal() {
  closeSessionOverflow();
  const pane = selectedSession.pane;
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  render();
  if (!pane) return;
  const scope = sessionGridOpen ? '#session-grid ' : '';
  document.querySelector(`${scope}.session-open[data-tmux-pane="${CSS.escape(pane)}"]`)?.focus({ preventScroll: Boolean(scope) });
}

const tmuxShortcutKeys = new Map([
  ['Escape', 'Escape'], ['ArrowUp', 'Up'], ['ArrowDown', 'Down'],
  ['ArrowLeft', 'Left'], ['ArrowRight', 'Right'], ['Backspace', 'BSpace'],
]);
// The agent flag that says a key can be sent; keys not listed are arrows.
const tmuxKeyCapabilities = { Escape: 'can_escape', BSpace: 'can_backspace', TabOnly: 'can_tab_only' };

document.addEventListener('keydown', event => {
  if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.altKey || event.metaKey
      || activeTab !== 'sessions') return;
  if (!selectedSession) return;
  if (!event.shiftKey && event.key === 'Escape') {
    event.preventDefault();
    closeSessionTerminal();
  } else if (event.shiftKey && event.target.closest?.('#session-terminal')) {
    const key = tmuxShortcutKeys.get(event.key);
    if (!key) return;
    // Terminal shortcuts apply only to an empty prompt, so editing keeps native keys.
    if (event.target.id === 'session-input' && event.target.value) return;
    // Each Shift+Backspace erases a whole chunk in tmux; holding it must not repeat that.
    if (key === 'BSpace' && event.repeat) return;
    event.preventDefault();
    sendSessionInput({ key });
  }
}, true);

let queueCollapsedManual = false;
let suppressQueueClickUntil = 0;

// Any text field outside the approval panel (terminal input, new-session
// prompt, directory, …) counts as typing: an arriving request then only
// shows the bar instead of covering the field.
const NON_TEXT_INPUT_TYPES = new Set(['button', 'checkbox', 'color', 'file', 'hidden', 'image', 'radio', 'range', 'reset', 'submit']);
function isTypingField(el) {
  if (!el || el.nodeType !== 1 || el.closest('#queue-panel, .xterm')) return false;
  if (el.matches('textarea')) return !el.readOnly && !el.disabled;
  if (el.matches('input')) return !NON_TEXT_INPUT_TYPES.has(el.type) && !el.readOnly && !el.disabled;
  return el.isContentEditable;
}

function syncQueueCollapsed(focusedOverride) {
  const body = document.body;
  const hasQueue = body.classList.contains('has-queue');
  const focused = Boolean(focusedOverride ?? isTypingField(document.activeElement));
  const collapsed = hasQueue && (focused || queueCollapsedManual);
  body.classList.toggle('queue-collapsed', collapsed);
  const queueContent = document.getElementById('queue-content');
  if (queueContent) queueContent.inert = collapsed;
  document.getElementById('queue-toggle').setAttribute('aria-expanded', String(!collapsed));
  document.getElementById('queue-title').title = hasQueue ? (collapsed ? 'Show request' : 'Hide request') : '';
}

function toggleQueueCollapse() {
  const body = document.body;
  if (!body.classList.contains('has-queue')) return;
  if (body.classList.contains('queue-collapsed') || Date.now() < suppressQueueClickUntil) {
    queueCollapsedManual = false;
    if (isTypingField(document.activeElement)) document.activeElement.blur();
    syncQueueCollapsed(false);
    return;
  }
  queueCollapsedManual = true;
  syncQueueCollapsed();
}

document.getElementById('queue-panel').addEventListener('click', event => {
  if (event.target.closest('.queue-controls')) return;
  if (event.target.closest('#queue-title') || document.body.classList.contains('queue-collapsed')) {
    toggleQueueCollapse();
  }
});
document.getElementById('queue-toggle').addEventListener('keydown', event => {
  if (event.key !== 'Enter' && event.key !== ' ') return;
  event.preventDefault();
  toggleQueueCollapse();
});
document.addEventListener('focusin', event => {
  if (isTypingField(event.target)) syncQueueCollapsed(true);
});
document.addEventListener('focusout', event => {
  // Moving between fields (e.g. directory → prompt) keeps the bar collapsed.
  if (isTypingField(event.target) && !isTypingField(event.relatedTarget)) {
    if (document.body.classList.contains('has-queue')) suppressQueueClickUntil = Date.now() + 300;
    syncQueueCollapsed(false);
  }
});
document.getElementById('queue-content').addEventListener('click', event => {
  if (Date.now() < suppressQueueClickUntil) {
    event.preventDefault();
    event.stopPropagation();
  }
}, true);

function renderApprovalQueue(pendingCount) {
  if (queueDeciding) return;
  const queueContent = document.getElementById('queue-content');
  queueContent.hidden = pendingCount === 0;
  document.body.classList.toggle('has-queue', pendingCount > 0);
  document.getElementById('queue-collapse').hidden = pendingCount === 0;
  if (pendingCount === 0) queueCollapsedManual = false;
  syncQueueCollapsed();
  document.getElementById('queue-label').textContent = pendingCount ? 'Approval Request' : 'Nothing to review';
  const cards = renderQueue();
  const idx = currentQueueIndex(cards);
  const nav = document.getElementById('queue-nav');
  nav.hidden = cards.length === 0;
  document.getElementById('queue-pos').textContent = cards.length ? (idx + 1) + '/' + cards.length : '';
  document.getElementById('queue-prev').disabled = idx <= 0;
  document.getElementById('queue-next').disabled = idx >= cards.length - 1;
  const markup = cards.length ? cards[idx].html : '';
  syncAutoCurrent(cards[idx]);
  // Drafts of cards that are only hidden (not decided) must survive.
  const liveInputIds = new Set(cards.flatMap(c => [c.inputId, c.ruleReasonId]));
  const liveBars = new Set(cards.map(c => c.barKey));
  for (const key of denyModes) {
    if (!liveBars.has(key)) denyModes.delete(key);
  }
  if (markup !== queueMarkup) {
    const focused = document.activeElement;
    const selection = queueContent.contains(focused) && focused.matches('input.reason')
      ? {id: focused.id, start: focused.selectionStart, end: focused.selectionEnd, direction: focused.selectionDirection}
      : null;
    for (const input of queueContent.querySelectorAll('input.reason')) {
      reasonDrafts.set(input.id, input.value);
    }
    const sameCard = queueContent.dataset.key === (queueKey || '');
    const details = queueContent.querySelector('.queue-request-details');
    const scrollTop = sameCard ? details?.scrollTop || 0 : 0;
    queueContent.innerHTML = markup;
    updateAutoCounts();
    queueContent.dataset.key = queueKey || '';
    const remaining = liveInputIds;
    for (const input of queueContent.querySelectorAll('input.reason')) {
      let value = reasonDrafts.get(input.id) ?? '';
      // Pre-fill the reviewer's deny reason once per review result unless the
      // user already typed something; afterwards it is an ordinary draft.
      const suggested = input.dataset.suggested || '';
      if (suggested && seededReasons.get(input.id) !== suggested) {
        seededReasons.set(input.id, suggested);
        if (!value) value = suggested;
      }
      input.value = value;
    }
    for (const key of reasonDrafts.keys()) {
      if (!remaining.has(key)) reasonDrafts.delete(key);
    }
    for (const key of seededReasons.keys()) {
      if (!remaining.has(key)) seededReasons.delete(key);
    }
    if (selection) {
      const input = document.getElementById(selection.id);
      if (input) {
        input.focus({preventScroll: true});
        input.setSelectionRange(selection.start, selection.end, selection.direction);
      }
    }
    const nextDetails = queueContent.querySelector('.queue-request-details');
    if (nextDetails) {
      nextDetails.scrollTop = scrollTop;
      if (sameCard && details && focused === details) nextDetails.focus({preventScroll: true});
    }
    queueMarkup = markup;
  }
}

let projectFormOpen = false;
let editingProjectId = null;
let projectFormDirectories = [];
// Directories of the open form that are repositories to clone on Save: path -> { repo, create }.
let projectFormRepos = new Map();
let projectFormSaving = false;
let knownHosts = [];
// Hosts whose agent reported within the last couple of minutes (green dot).
let activeHosts = [];
let defaultKnownHost = '';
// The managed VM's host: the only one repositories can be cloned on.
let vmKnownHost = '';
let projectHostMenuOpen = false;
let projectHostActiveIndex = -1;
let projectDirSuggestions = [];
let projectDirSuggestionIndex = -1;
let projectDirSuggestTimer = null;
let projectDirSuggestController = null;
let projectDirSuggestRequestId = 0;

function normalizeProjectDirectory(raw) {
  let path = String(raw || '').trim();
  if (!path) return '';
  while (path.length > 1 && path.endsWith('/')) path = path.slice(0, -1);
  return path;
}

function sortProjectDirectories(dirs) {
  return (Array.isArray(dirs) ? dirs : []).slice()
    .sort((a, b) => String(a || '').localeCompare(String(b || ''), undefined, { sensitivity: 'base' })
      || String(a || '').localeCompare(String(b || '')));
}

function projectFormOnVm() {
  return Boolean(vmKnownHost) && document.getElementById('project-host-select')?.value === vmKnownHost;
}

function isDirectoryPath(value) {
  return /^[~/]/.test(value);
}

function repoDirectory(repo) {
  return '~/git/' + repo.split('/')[1];
}

const REPO_NAME_RE = /^[A-Za-z0-9._-]+[/][A-Za-z0-9._-]+$/;
const REPO_STATE_LABELS = { cloned: 'cloned', cloning: 'cloning…', failed: 'clone failed', pending: 'not cloned' };

// Repositories matching the typed text: the VM's own first, then the rest of the GitHub account.
function projectRepoSuggestions(rawValue) {
  if (!projectFormOnVm()) return [];
  const typed = String(rawValue || '').trim();
  const q = typed.toLowerCase();
  const added = vmRepos?.repos || [];
  const known = new Set(added.map(r => r.repo.toLowerCase()));
  const items = added.map(r => ({ repo: r.repo, hint: REPO_STATE_LABELS[r.state] || '' }));
  if (vmStatus?.state === 'ready') {
    for (const repo of vmGithubRepos) {
      if (known.has(repo.toLowerCase())) continue;
      known.add(repo.toLowerCase());
      items.push({ repo, hint: 'clone to ' + repoDirectory(repo) });
    }
  }
  const found = items
    .filter(item => item.repo.toLowerCase().includes(q) && !projectFormDirectories.includes(repoDirectory(item.repo)))
    .slice(0, 30);
  const login = vmAuth?.gh?.login;
  const name = typed.includes('/') || !login ? typed : login + '/' + typed;
  // Offered only once the account's repositories are known, so an existing one is not offered as new.
  if (typed && vmGithubReposLoaded && vmStatus?.state === 'ready'
      && REPO_NAME_RE.test(name) && !known.has(name.toLowerCase())) {
    found.push({ repo: name, create: true, hint: 'create private repository' });
  }
  return found;
}

// What an empty field suggests: repositories if there are any, the home directory otherwise.
function emptyProjectDirectoryQuery() {
  return projectRepoSuggestions('').length ? '' : '~/';
}

// The host, the VM's repositories or the GitHub list changed under the open form.
function updateProjectDirectoryField() {
  const input = document.getElementById('project-dir-input');
  if (!input) return;
  const onVm = projectFormOnVm();
  input.placeholder = onVm ? '~/path or GitHub repository' : '~/ or /path/to/dir';
  input.setAttribute('aria-label', onVm ? 'Working directory or GitHub repository' : 'Working directory');
  renderProjectFormDirectories();
  if (document.activeElement === input && onVm && !isDirectoryPath(input.value)
      && projectDirSuggestionIndex < 0) {
    fetchProjectDirectorySuggestions(input.value || emptyProjectDirectoryQuery(), true);
  }
}

function setProjectFormError(message) {
  const errEl = document.getElementById('project-form-error');
  if (errEl) errEl.textContent = message;
}

// Adds a repository's ~/git directory to the form. Cloning or creating it waits for Save.
function addProjectRepo(repo, create = false) {
  const dir = repoDirectory(repo);
  const added = (vmRepos?.repos || []).find(r => r.repo.toLowerCase() === repo.toLowerCase());
  const other = projectFormRepos.get(dir)?.repo
    || (vmRepos?.repos || []).find(r => '~/git/' + r.dir === dir)?.repo;
  if (other && other.toLowerCase() !== repo.toLowerCase()) {
    setProjectFormError(`Cannot add ${repo}: ${dir} is already used by ${other}.`);
    return false;
  }
  if (added?.state !== 'cloned') {
    if (vmStatus?.state !== 'ready') {
      setProjectFormError('Start the VM to clone a repository.');
      return false;
    }
    projectFormRepos.set(dir, { repo: added?.repo || repo, create: create && !added });
  }
  if (!projectFormDirectories.includes(dir)) {
    projectFormDirectories = sortProjectDirectories([...projectFormDirectories, dir]);
  }
  const nameInput = document.getElementById('project-name-input');
  if (!editingProjectId && nameInput && !nameInput.value.trim()) nameInput.value = repo.split('/')[1];
  setProjectFormError('');
  renderProjectFormDirectories();
  return true;
}

// Creates and clones what the form is waiting for; returns an error message, or ''.
async function saveProjectFormRepos() {
  if (!projectFormRepos.size) return '';
  if (!projectFormOnVm()) {
    return 'Repositories can only be cloned in the VM. Pick its host or remove them.';
  }
  const post = async (action, body) => {
    const res = await fetch('/api/ui/vm/repos/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', ...body }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || 'Could not add the repository.');
    applyVmRepos(data);
  };
  try {
    for (const [dir, item] of [...projectFormRepos]) {
      if (!item.create) continue;
      await post('create', { repo: item.repo });
      vmGithubReposLoaded = false;
      // Created and cloning: saving again after a later error must not create it twice.
      projectFormRepos.delete(dir);
    }
    if (projectFormRepos.size) {
      await post('add', { repos: [...projectFormRepos.values()].map(item => item.repo) });
      projectFormRepos.clear();
    }
  } catch (error) {
    return error?.message || String(error);
  }
  return '';
}

function clearProjectDirectorySuggestions() {
  clearTimeout(projectDirSuggestTimer);
  projectDirSuggestTimer = null;
  projectDirSuggestController?.abort();
  projectDirSuggestController = null;
  projectDirSuggestRequestId++;
  projectDirSuggestions = [];
  projectDirSuggestionIndex = -1;
  const list = document.getElementById('project-dir-suggestions');
  const input = document.getElementById('project-dir-input');
  if (list) {
    list.hidden = true;
    list.replaceChildren();
  }
  if (input) {
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  }
}

function renderProjectDirectorySuggestions() {
  const list = document.getElementById('project-dir-suggestions');
  const input = document.getElementById('project-dir-input');
  if (!list || !input) return;
  if (!projectDirSuggestions.length) {
    list.hidden = true;
    list.replaceChildren();
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
    return;
  }
  // A suggestion is a directory path or, for a repository, an object.
  list.innerHTML = projectDirSuggestions.map((item, index) => {
    const active = index === projectDirSuggestionIndex;
    const label = typeof item === 'string'
      ? esc(item)
      : `${esc(item.repo)}<span class="repo-state">${esc(item.hint)}</span>`;
    return `<li id="project-dir-opt-${index}" role="option" class="${active ? 'active' : ''}"
      aria-selected="${active}" onmousedown="event.preventDefault()"
      onclick="applyProjectDirectorySuggestion(${index})">${label}</li>`;
  }).join('');
  list.hidden = false;
  input.setAttribute('aria-expanded', 'true');
  if (projectDirSuggestionIndex >= 0) {
    const activeId = `project-dir-opt-${projectDirSuggestionIndex}`;
    input.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else {
    input.removeAttribute('aria-activedescendant');
  }
}

function fetchProjectDirectorySuggestions(rawValue, immediate = false) {
  clearTimeout(projectDirSuggestTimer);
  projectDirSuggestTimer = null;
  projectDirSuggestController?.abort();
  projectDirSuggestController = null;
  if (!projectFormOpen) return;
  if (projectFormOnVm() && !isDirectoryPath(rawValue)) {
    projectDirSuggestRequestId++;
    projectDirSuggestions = projectRepoSuggestions(rawValue);
    projectDirSuggestionIndex = -1;
    renderProjectDirectorySuggestions();
    return;
  }
  const run = async () => {
    const input = document.getElementById('project-dir-input');
    if (!projectFormOpen || !input) return;
    const reqId = ++projectDirSuggestRequestId;
    const controller = projectDirSuggestController = new AbortController();
    try {
      const query = new URLSearchParams({ path: rawValue });
      const selectedHost = document.getElementById('project-host-select')?.value;
      if (selectedHost) query.set('hostname', selectedHost);
      const response = await fetch('/api/ui/sessions/directories?' + query, {
        signal: controller.signal,
        cache: 'no-store',
      });
      if (reqId !== projectDirSuggestRequestId || !projectFormOpen) return;
      if (!response.ok) {
        projectDirSuggestions = [];
        projectDirSuggestionIndex = -1;
        renderProjectDirectorySuggestions();
        return;
      }
      const data = await response.json();
      if (reqId !== projectDirSuggestRequestId || !projectFormOpen || document.activeElement !== input) return;
      projectDirSuggestions = Array.isArray(data.directories) ? data.directories : [];
      projectDirSuggestionIndex = -1;
      renderProjectDirectorySuggestions();
    } catch (error) {
      if (error?.name !== 'AbortError' && reqId === projectDirSuggestRequestId) {
        projectDirSuggestions = [];
        projectDirSuggestionIndex = -1;
        renderProjectDirectorySuggestions();
      }
    }
  };
  if (immediate) {
    run();
  } else {
    projectDirSuggestTimer = setTimeout(run, 120);
  }
}

function applyProjectDirectorySuggestion(index) {
  const path = projectDirSuggestions[index];
  const input = document.getElementById('project-dir-input');
  if (!path || !input) return;
  if (typeof path !== 'string') {
    if (addProjectRepo(path.repo, path.create)) input.value = '';
    clearProjectDirectorySuggestions();
    input.focus();
    return;
  }
  const next = path.endsWith('/') ? path : path + '/';
  input.value = next;
  input.focus();
  input.setSelectionRange(next.length, next.length);
  fetchProjectDirectorySuggestions(next, true);
}

function handleProjectDirectoryInput() {
  const input = document.getElementById('project-dir-input');
  if (!input || !projectFormOpen) return;
  fetchProjectDirectorySuggestions(input.value, false);
}

function handleProjectDirectoryFocus() {
  const input = document.getElementById('project-dir-input');
  if (!input || !projectFormOpen) return;
  if (projectFormOnVm()) ensureGithubReposLoaded();
  fetchProjectDirectorySuggestions(input.value || emptyProjectDirectoryQuery(), true);
}

function handleProjectDirectoryBlur() {
  clearProjectDirectorySuggestions();
}

function handleProjectDirectoryKey(event) {
  if (event.isComposing || event.keyCode === 229) return;
  const input = event.currentTarget;
  if (event.key === 'ArrowDown') {
    if (!projectDirSuggestions.length) {
      fetchProjectDirectorySuggestions(input.value || emptyProjectDirectoryQuery(), true);
      return;
    }
    event.preventDefault();
    projectDirSuggestionIndex = (projectDirSuggestionIndex + 1) % projectDirSuggestions.length;
    renderProjectDirectorySuggestions();
  } else if (event.key === 'ArrowUp') {
    if (!projectDirSuggestions.length) return;
    event.preventDefault();
    projectDirSuggestionIndex = projectDirSuggestionIndex <= 0
      ? projectDirSuggestions.length - 1 : projectDirSuggestionIndex - 1;
    renderProjectDirectorySuggestions();
  } else if (event.key === 'Tab' && projectDirSuggestions.length) {
    const repos = typeof projectDirSuggestions[0] !== 'string';
    // Tab completes typed text; it neither picks from the untyped list nor creates a repository.
    if (repos && projectDirSuggestionIndex < 0 && (!input.value.trim() || projectDirSuggestions[0].create)) return;
    event.preventDefault();
    if (projectDirSuggestionIndex >= 0) {
      applyProjectDirectorySuggestion(projectDirSuggestionIndex);
    } else if (repos || projectDirSuggestions.length === 1) {
      applyProjectDirectorySuggestion(0);
    } else {
      const prefix = commonDirectoryPrefix(projectDirSuggestions);
      if (prefix.length > input.value.length) {
        input.value = prefix;
        input.setSelectionRange(prefix.length, prefix.length);
        fetchProjectDirectorySuggestions(prefix, true);
      } else {
        applyProjectDirectorySuggestion(0);
      }
    }
  } else if (event.key === 'Enter') {
    event.preventDefault();
    if (projectDirSuggestions.length && projectDirSuggestionIndex >= 0) {
      applyProjectDirectorySuggestion(projectDirSuggestionIndex);
    } else if (input.value.trim()) {
      addProjectDirectoryFromInput();
    }
  } else if (event.key === 'Escape') {
    if (projectDirSuggestions.length) {
      event.preventDefault();
      clearProjectDirectorySuggestions();
    }
  }
}

function renderProjectFormDirectories() {
  const list = document.getElementById('project-dir-list');
  if (!list) return;
  const onVm = projectFormOnVm();
  list.innerHTML = projectFormDirectories.map((dir, index) => {
    const waiting = projectFormRepos.get(dir);
    const added = onVm ? (vmRepos?.repos || []).find(r => '~/git/' + r.dir === dir) : null;
    const repo = waiting?.repo || added?.repo;
    const status = waiting
      ? (waiting.create ? 'create on save' : 'clone on save')
      : (vmRepos?.vm_ready && REPO_STATE_LABELS[added?.state]) || '';
    const failed = !waiting && added?.state === 'failed';
    const title = [dir, repo, failed && added.error].filter(Boolean).join(' · ');
    return `
    <span class="project-dir-chip" title="${esc(title)}">
      <span>${esc(dir)}</span>
      ${repo ? `<span class="repo-state${failed ? ' failed' : ''}">${esc(repo)}${status ? ' · ' + esc(status) : ''}</span>` : ''}
      <button type="button" onclick="removeProjectDirectory(${index})" title="Remove from project" aria-label="Remove ${esc(dir)}">×</button>
    </span>`;
  }).join('');
}

// Returns false, with a message in the form, when the text is neither a path nor a repository.
function addProjectDirectoryFromInput() {
  const input = document.getElementById('project-dir-input');
  if (!input) return true;
  const dir = normalizeProjectDirectory(input.value);
  if (!dir) return true;
  if (projectFormOnVm() && !isDirectoryPath(dir)) {
    const known = projectRepoSuggestions(dir).filter(item => !item.create);
    const typed = dir.toLowerCase();
    const named = known.filter(item => item.repo.split('/')[1].toLowerCase() === typed);
    const repo = known.find(item => item.repo.toLowerCase() === typed)?.repo
      || (named.length === 1 ? named[0].repo : REPO_NAME_RE.test(dir) ? dir : '');
    if (!repo) {
      setProjectFormError('Enter a path starting with ~/ or /, or a repository as owner/name.');
      return false;
    }
    if (!addProjectRepo(repo)) return false;
  } else if (!projectFormDirectories.includes(dir)) {
    projectFormDirectories = sortProjectDirectories([...projectFormDirectories, dir]);
    renderProjectFormDirectories();
  }
  input.value = '';
  clearProjectDirectorySuggestions();
  input.focus();
  return true;
}

function removeProjectDirectory(index) {
  const [dir] = projectFormDirectories.splice(index, 1);
  projectFormRepos.delete(dir);
  renderProjectFormDirectories();
}

const PROJECT_COLOR_NAMES = ['Green', 'Teal', 'Blue', 'Indigo', 'Purple', 'Pink', 'Red', 'Orange', 'Amber', 'Lime'];

// Every save needs a color. A new project starts on a random one; an older project
// without a color starts with none picked, so it cannot be saved until one is.
let projectFormDefaultColor = null;

function renderProjectColorPicker(project) {
  const chosen = project ? validProjectColor(project.color) : projectFormDefaultColor;
  const lotteryColors = project ? null : new Set(leastUsedProjectColors());
  const swatch = (i, label) => {
    const lotteryClass = lotteryColors && !lotteryColors.has(i) ? ' not-in-random-draw' : '';
    return `<label class="project-color-option${lotteryClass}" title="${esc(label)}"><input type="radio" name="color" value="${i}"${chosen === i ? ' checked' : ''}><span class="project-color-swatch project-color-${i}" aria-label="${esc(label)}"></span></label>`;
  };
  return `
        <div class="project-field">
          <span class="project-field-label">Color</span>
          <div class="project-color-picker" role="radiogroup" aria-label="Project color">
            ${PROJECT_COLOR_NAMES.map((label, i) => swatch(i, label)).join('')}
          </div>
        </div>`;
}

function projectHostChoices(selected) {
  return Array.from(new Set([
    ...(Array.isArray(knownHosts) ? knownHosts : []),
    ...(selected ? [selected] : []),
  ])).sort().sort((a, b) => activeHosts.includes(b) - activeHosts.includes(a));
}

// With a single host there is nothing to pick, so the project form hides the field.
function isOnlyProjectHost(hostname) {
  return Boolean(hostname) && projectHostChoices(hostname).length === 1;
}

function renderProjectHostButtonContent(selected) {
  if (!selected) {
    return '<span class="project-host-placeholder">Select host…</span>';
  }
  const online = activeHosts.includes(selected);
  return `<i class="project-host-dot${online ? ' online' : ''}" aria-hidden="true"></i><span>${esc(selected)}</span>`;
}

function renderProjectHostMenuItems(selected) {
  const options = projectHostChoices(selected);
  if (!options.length) {
    return '<li class="project-host-empty" role="presentation">No hosts available</li>';
  }
  return options.map((h, index) => {
    const isSelected = selected === h;
    const isActive = index === projectHostActiveIndex;
    const online = activeHosts.includes(h);
    const cls = [isSelected ? 'selected' : '', isActive ? 'active' : ''].filter(Boolean).join(' ');
    return `<li id="project-host-opt-${index}" role="option" class="${cls}" aria-selected="${isSelected}"
      data-host="${esc(h)}" onmousedown="event.preventDefault()"
      onclick="selectProjectHost(this.dataset.host)">
      <span class="project-host-item-main"><i class="project-host-dot${online ? ' online' : ''}" aria-hidden="true"></i><span>${esc(h)}</span></span>
      <span class="project-host-check" aria-hidden="true">${isSelected ? '✓' : ''}</span>
    </li>`;
  }).join('');
}

function syncProjectHostPicker(selected) {
  const field = document.getElementById('project-host-field');
  if (field) field.hidden = isOnlyProjectHost(selected);
  const valEl = document.getElementById('project-host-val');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  if (valEl) valEl.innerHTML = renderProjectHostButtonContent(selected);
  if (menu) menu.innerHTML = renderProjectHostMenuItems(selected);
  if (btn && projectHostMenuOpen && projectHostActiveIndex >= 0) {
    const activeId = `project-host-opt-${projectHostActiveIndex}`;
    btn.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else if (btn) {
    btn.removeAttribute('aria-activedescendant');
  }
}

function closeProjectHostMenu() {
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  const combo = document.getElementById('project-host-combo');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  if (combo) combo.classList.remove('open');
  if (menu) menu.hidden = true;
  if (btn) {
    btn.setAttribute('aria-expanded', 'false');
    btn.removeAttribute('aria-activedescendant');
  }
}

function openProjectHostMenu() {
  const combo = document.getElementById('project-host-combo');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  const hidden = document.getElementById('project-host-select');
  if (!combo || !menu || !btn || !hidden) return;
  const current = hidden.value;
  const options = projectHostChoices(current);
  projectHostMenuOpen = true;
  projectHostActiveIndex = options.length ? Math.max(0, options.indexOf(current)) : -1;
  syncProjectHostPicker(current);
  combo.classList.add('open');
  menu.hidden = false;
  btn.setAttribute('aria-expanded', 'true');
}

function toggleProjectHostMenu() {
  if (projectHostMenuOpen) {
    closeProjectHostMenu();
  } else {
    openProjectHostMenu();
  }
}

function selectProjectHost(hostname) {
  const hidden = document.getElementById('project-host-select');
  if (!hidden) return;
  const changed = hidden.value !== hostname;
  hidden.value = hostname;
  closeProjectHostMenu();
  syncProjectHostPicker(hostname);
  if (changed) {
    clearProjectDirectorySuggestions();
    updateProjectDirectoryField();
  }
  document.getElementById('project-host-btn')?.focus();
}

function handleProjectHostKey(event) {
  const hidden = document.getElementById('project-host-select');
  const current = hidden?.value || '';
  const options = projectHostChoices(current);
  if (event.key === 'ArrowDown') {
    event.preventDefault();
    if (!projectHostMenuOpen) {
      openProjectHostMenu();
    } else if (options.length) {
      projectHostActiveIndex = (projectHostActiveIndex + 1) % options.length;
      syncProjectHostPicker(current);
    }
    return;
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault();
    if (!projectHostMenuOpen) {
      openProjectHostMenu();
    } else if (options.length) {
      projectHostActiveIndex = (projectHostActiveIndex - 1 + options.length) % options.length;
      syncProjectHostPicker(current);
    }
    return;
  }
  if (event.key === 'Enter' || event.key === ' ') {
    if (projectHostMenuOpen) {
      event.preventDefault();
      if (projectHostActiveIndex >= 0 && projectHostActiveIndex < options.length) {
        selectProjectHost(options[projectHostActiveIndex]);
      } else {
        closeProjectHostMenu();
      }
    }
    return;
  }
  if (event.key === 'Escape' && projectHostMenuOpen) {
    event.preventDefault();
    event.stopPropagation();
    closeProjectHostMenu();
    return;
  }
  if (event.key === 'Tab' && projectHostMenuOpen) {
    closeProjectHostMenu();
  }
}

document.addEventListener('click', event => {
  if (projectHostMenuOpen && !event.target.closest?.('#project-host-combo')) {
    closeProjectHostMenu();
  }
});

async function fetchKnownHosts() {
  try {
    const res = await fetch('/api/ui/hosts', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    knownHosts = Array.isArray(data.hosts) ? data.hosts : [];
    activeHosts = Array.isArray(data.active) ? data.active : [];
    defaultKnownHost = typeof data.default === 'string' ? data.default : '';
    vmKnownHost = typeof data.vm === 'string' ? data.vm : '';
    if (!vmAgentReported && vmStatus?.state === 'ready' && data.measured?.includes(vmKnownHost)) {
      vmAgentReported = true;
      fetchUsage();  // New session, where the setup ends, then starts with the right agents.
      if (activeTab === 'setup') updateVmOnboarding();
    }
    if (activeTab === 'projects') renderProjectsList();
    const hidden = document.getElementById('project-host-select');
    if (hidden) {
      let current = hidden.value;
      if (!current && !editingProjectId && defaultKnownHost) {
        current = defaultKnownHost;
        hidden.value = current;
      }
      syncProjectHostPicker(current);
      updateProjectDirectoryField();
    }
  } catch (e) { /* ignore */ }
}

function renderProjectFormMarkup(project = null) {
  const title = project ? 'Edit project' : 'New project';
  const inSetup = !project && activeTab === 'setup';
  const nameValue = project ? project.name : '';
  const hostValue = project?.hostname || (!project ? defaultKnownHost : '') || '';
  const projectAttr = project ? ` data-project-id="${esc(project.id)}"` : '';
  return `
    <div class="card project-card-editing">
      <form id="project-form" class="project-form"${projectAttr} onsubmit="submitProjectForm(event)">
        ${inSetup ? '' : `<div class="project-card-head">
          <span>${esc(title)}</span>
          <button type="button" class="ghost" onclick="closeProjectForm()" aria-label="Close project form">×</button>
        </div>`}
        <label>
          <span>Project name</span>
          <input id="project-name-input" type="text" name="name" value="${esc(nameValue)}"
            placeholder="Project name" required maxlength="240" autocomplete="off">
        </label>
        <div id="project-host-field" class="project-field" ${isOnlyProjectHost(hostValue) ? 'hidden' : ''}>
          <span id="project-host-label" class="project-field-label">Host</span>
          <div id="project-host-combo" class="project-host-combo">
            <input id="project-host-select" type="hidden" name="hostname" value="${esc(hostValue)}">
            <button id="project-host-btn" type="button" class="project-host-btn"
              aria-haspopup="listbox" aria-expanded="false" aria-labelledby="project-host-label project-host-btn"
              aria-controls="project-host-menu"
              onclick="toggleProjectHostMenu()" onkeydown="handleProjectHostKey(event)">
              <span id="project-host-val" class="project-host-val">${renderProjectHostButtonContent(hostValue)}</span>
              <svg class="project-host-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg>
            </button>
            <ul id="project-host-menu" class="project-host-menu" role="listbox" aria-labelledby="project-host-label" hidden>
              ${renderProjectHostMenuItems(hostValue)}
            </ul>
          </div>
        </div>
        ${renderProjectColorPicker(project)}
        <div class="project-field">
          <label for="project-dir-input">Working directories</label>
          <div id="project-dir-list" class="project-dir-list"></div>
          <div class="project-dir-add-row">
            <div class="session-directory-custom">
              <input id="project-dir-input" type="text" name="directory"
                aria-label="Working directory" aria-autocomplete="list"
                aria-controls="project-dir-suggestions" aria-expanded="false"
                placeholder="~/ or /path/to/dir" maxlength="4096"
                autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"
                oninput="handleProjectDirectoryInput()" onkeydown="handleProjectDirectoryKey(event)"
                onfocus="handleProjectDirectoryFocus()" onblur="handleProjectDirectoryBlur()">
              <ul id="project-dir-suggestions" class="session-dir-suggestions" role="listbox" hidden></ul>
            </div>
            <button type="button" class="ghost" onclick="addProjectDirectoryFromInput()">Add</button>
          </div>
        </div>
        <p id="project-form-error" class="project-form-error" role="status"></p>
        <div class="project-form-actions">
          <button id="project-save-btn" type="submit" class="approve" ${projectFormSaving ? 'disabled' : ''}>${inSetup ? 'Create project' : 'Save'}</button>
          ${inSetup
            ? ''
            : '<button type="button" class="ghost" onclick="closeProjectForm()">Cancel</button>'}
        </div>
      </form>
    </div>`;
}

function renderProjectForm() {
  const host = document.getElementById('projects-form-host');
  if (!host) return;
  if (!projectFormOpen || editingProjectId) {
    host.innerHTML = '';
    return;
  }
  host.innerHTML = renderProjectFormMarkup(null);
  renderProjectFormDirectories();
}

function openProjectForm(projectId = null) {
  clearProjectDirectorySuggestions();
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  if (projectId) {
    const project = (state.projects || []).find(p => p.id === projectId);
    if (!project) return;
    editingProjectId = project.id;
    projectFormDirectories = sortProjectDirectories(project.directories);
  } else {
    editingProjectId = null;
    projectFormDirectories = [];
    projectFormDefaultColor = randomUnusedProjectColor();
  }
  projectFormRepos.clear();
  projectFormOpen = true;
  projectFormSaving = false;
  renderProjectForm();
  renderProjectsList(true);
  updateProjectDirectoryField();
  fetchKnownHosts();
  fetchVmRepos();
  ensureGithubReposLoaded();
  document.getElementById('project-name-input')?.focus();
}

function closeProjectForm() {
  clearProjectDirectorySuggestions();
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  projectFormOpen = false;
  editingProjectId = null;
  projectFormDirectories = [];
  projectFormRepos.clear();
  projectFormSaving = false;
  renderProjectForm();
  renderProjectsList(true);
}

function selectedProjectFormColor() {
  const value = document.querySelector('#project-form input[name="color"]:checked')?.value;
  return value ? Number(value) : null;
}

async function submitProjectForm(event) {
  event.preventDefault();
  if (projectFormSaving) return;
  const nameInput = document.getElementById('project-name-input');
  const dirInput = document.getElementById('project-dir-input');
  const errEl = document.getElementById('project-form-error');
  // Typed but not added yet. A repository also names a project that has no name.
  if (!addProjectDirectoryFromInput()) {
    dirInput?.focus();
    return;
  }
  const name = String(nameInput?.value || '').trim();
  if (!name) {
    if (errEl) errEl.textContent = 'Project name is required.';
    nameInput?.focus();
    return;
  }
  const color = selectedProjectFormColor();
  if (color === null) {
    if (errEl) errEl.textContent = 'Pick a project color.';
    document.querySelector('#project-form input[name="color"]')?.focus();
    return;
  }
  const hostname = String(document.getElementById('project-host-select')?.value || '').trim();
  if (!hostname) {
    if (errEl) errEl.textContent = 'Pick a host.';
    document.getElementById('project-host-btn')?.focus();
    return;
  }
  const directories = projectFormDirectories.slice();

  projectFormSaving = true;
  const saveBtn = document.getElementById('project-save-btn');
  if (saveBtn) saveBtn.disabled = true;
  if (errEl) errEl.textContent = '';

  const isEdit = Boolean(editingProjectId);
  const url = isEdit ? '/api/ui/projects/' + encodeURIComponent(editingProjectId) : '/api/ui/projects';
  try {
    const repoError = await saveProjectFormRepos();
    if (repoError) {
      if (errEl) errEl.textContent = repoError;
      return;
    }
    const res = await fetch(url, {
      method: isEdit ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, directories, color, hostname }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      if (errEl) errEl.textContent = data.error || 'Could not save project.';
      return;
    }
    closeProjectForm();
    await fetchState();
    if (activeTab === 'setup') {
      // Sessions then opens on the new project, with its New session form.
      sessionProjectFilter = normalizeProjectKey(name);
      prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
      completeVmOnboarding();
    }
  } catch (error) {
    if (errEl) errEl.textContent = String(error);
  } finally {
    projectFormSaving = false;
    const btn = document.getElementById('project-save-btn');
    if (btn) btn.disabled = false;
  }
}

async function deleteProject(id) {
  const project = (state.projects || []).find(p => p.id === id);
  if (!window.confirm('Delete project?\\n\\n' + (project ? project.name : id))) return;
  const res = await fetch('/api/ui/projects/' + encodeURIComponent(id), { method: 'DELETE' });
  if (res.ok) {
    if (editingProjectId === id) {
      closeProjectForm();
    } else if (projectFormOpen && editingProjectId) {
      document.querySelector(`.project-card[data-project-id="${CSS.escape(id)}"]`)?.remove();
    }
    await fetchState();
  }
}

// Clicking a project tile (anywhere but its buttons) opens the session list filtered to it.
function projectCardActivate(event, card) {
  if (event.type === 'keydown' && event.key !== 'Enter' && event.key !== ' ') return;
  if (event.target !== card && event.target.closest('button, a, input, select, textarea')) return;
  event.preventDefault();
  sessionProjectFilter = normalizeProjectKey(card.dataset.projectName);
  prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
  setTab('sessions');
}

// A directory on a project tile; a repository that is not cloned also shows why, with a retry.
function renderProjectCardDirectory(dir, hostname) {
  const item = vmKnownHost && hostname === vmKnownHost
    ? (vmRepos?.repos || []).find(r => '~/git/' + r.dir === dir) : null;
  const state = item ? renderVmRepoState(item) : '';
  if (!state) return `<span class="pill" title="${esc(dir)}">${esc(dir)}</span>`;
  return `<span class="pill project-dir-chip" title="${esc([dir, item.repo, item.error].filter(Boolean).join(' · '))}">
    <span>${esc(dir)}</span>${state}</span>`;
}

function renderProjectsList(force = false) {
  const list = document.getElementById('projects-list');
  if (!list) return;
  const projects = (Array.isArray(state.projects) ? state.projects : []).slice()
    .sort((a, b) => String(a.name || '').localeCompare(String(b.name || ''), undefined, { sensitivity: 'base' }));
  if (projectFormOpen && editingProjectId) {
    if (!projects.some(p => p.id === editingProjectId)) {
      projectFormOpen = false;
      editingProjectId = null;
      projectFormDirectories = [];
      projectFormSaving = false;
    } else if (!force && document.getElementById('project-form')?.dataset.projectId === editingProjectId) {
      return;
    }
  }
  if (!projects.length) {
    list.innerHTML = '<div class="empty">No projects yet.</div>';
    return;
  }
  list.innerHTML = projects.map(p => {
    if (projectFormOpen && editingProjectId === p.id) {
      return renderProjectFormMarkup(p);
    }
    const dirs = sortProjectDirectories(p.directories);
    const dirsHtml = dirs.length
      ? `<div class="project-card-dirs">${dirs.map(d => renderProjectCardDirectory(d, p.hostname)).join('')}</div>`
      : '<div class="project-card-dirs-empty">No working directories</div>';
    const hostPill = p.hostname
      ? `<span class="pill" title="Host">${esc(p.hostname)}</span>`
      : '';
    return `
      <div class="card project-card${projectEdgeClass(p.name)}" data-project-id="${esc(p.id)}" data-project-name="${esc(p.name)}"
        role="link" tabindex="0" title="Show ${esc(p.name)} sessions"
        onclick="projectCardActivate(event, this)" onkeydown="projectCardActivate(event, this)">
        <div class="project-card-head">
          <div class="project-card-name">${esc(p.name)}</div>
          ${hostPill}
          <button type="button" class="ghost project-edit-btn" onclick="openProjectForm('${esc(p.id)}')" title="Edit project" aria-label="Edit ${esc(p.name)}">Edit</button>
          <button type="button" class="ghost project-delete-btn" onclick="deleteProject('${esc(p.id)}')" title="Delete project" aria-label="Delete ${esc(p.name)}"><svg class="session-trash-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6m4-6v6"/></svg></button>
        </div>
        ${dirsHtml}
      </div>`;
  }).join('');
  if (projectFormOpen && editingProjectId) {
    renderProjectFormDirectories();
  }
}

function renderProjectsView(app) {
  let root = document.getElementById('projects-view');
  if (!root || root.parentElement !== app) {
    app.innerHTML = `
      <div id="projects-view">
        <div class="projects-header">
          <h2 class="panel-title"><span>Projects</span></h2>
          <button id="new-project-btn" type="button" class="ghost" onclick="openProjectForm()">New project</button>
        </div>
        <div id="projects-form-host"></div>
        <div id="projects-list"></div>
        <p id="vm-repos-msg" class="vm-msg" role="status"></p>
      </div>`;
    renderProjectForm();
    fetchKnownHosts();
    fetchVmStatus();
    fetchVmRepos();
    updateVmReposCard();
  }
  renderProjectsList();
}

let vmStatus = null;
let vmAuth = null;
let vmLogin = null;
let vmRepos = null;
let vmGithubRepos = [];
let vmGithubReposLoaded = false;
let vmGithubReposLoading = false;
let vmReposMsg = '';
let vmReposMsgError = false;
let vmPane = null; // 'log' | 'terminal' | null
let vmPrevActiveOp = false;
let vmLogsExpanded = false;
let vmConfigDirty = false;
let vmGitDirty = false;
let vmBusy = false;
// "start" / "stop" right after a click: the power button shows Starting / Stopping, disabled.
let vmPowerPending = null;
const VM_POWER_PENDING_MS = 4000;
let vmMessage = '';
let vmMessageError = false;
let vmAuthMessage = '';
let vmAuthMessageError = false;
let vmTerm = null;
let vmTermWs = null;
let vmTermMode = null;
const VM_SETUP_AGENTS = [
  { id: 'copilot', label: 'Copilot' },
  { id: 'codex', label: 'Codex' },
  { id: 'antigravity', label: 'Antigravity' },
  { id: 'claude', label: 'Claude' },
  { id: 'maple', label: 'Maple (local model)', lowRamLabel: 'Maple (needs 8 GB RAM)', optional: true, minRamGb: 8 },
  // Installs nothing: the setup asks for the API key once the VM runs.
  { id: 'openrouter', label: 'OpenRouter', optional: true },
];
const VM_SETUP_DEFAULT_RAM_GB = 8;
let vmSetupRamGb = VM_SETUP_DEFAULT_RAM_GB;
let vmSetupRamChosen = false;
let vmSetupOpenrouterDone = false;  // key saved or skipped
let vmSetupAgents = new Set(VM_SETUP_AGENTS.filter(agent => !agent.optional).map(agent => agent.id));
let vmOnboardingState = '';
// The running VM's agent has sent its first full report: its host, and the agents installed and
// signed in there. Kept while the VM runs, so that a late report does not hide a form being filled.
let vmAgentReported = false;
let vmSetupRenderSignature = '';

function setVmSetupRam(value) {
  vmSetupRamGb = Number(value);
  vmSetupRamChosen = true;
  const output = document.getElementById('setup-ram-value');
  const overHalfHost = vmSetupRamOverHalfHost();
  if (output) {
    output.textContent = `${vmSetupRamGb} GB${overHalfHost ? ' · >50% host RAM' : ''}`;
    output.classList.toggle('setup-ram-warning', overHalfHost);
  }
  document.getElementById('setup-ram')?.classList.toggle('setup-ram-warning', overHalfHost);
  for (const agent of VM_SETUP_AGENTS) {
    const input = document.getElementById(`setup-agent-${agent.id}`);
    if (!input) continue;
    input.disabled = !vmSetupAgentFits(agent);
    input.checked = vmSetupAgentChosen(agent);
    input.nextElementSibling.textContent = vmSetupAgentLabel(agent);
  }
}

// 8 GB, but at most 40% of the host's memory.
function vmSetupDefaultRam() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  if (!Number.isFinite(hostRamGb) || hostRamGb <= 0) return VM_SETUP_DEFAULT_RAM_GB;
  return Math.max(1, Math.min(VM_SETUP_DEFAULT_RAM_GB, Math.floor(hostRamGb * 0.4)));
}

function vmSetupAgentLabel(agent) {
  return vmSetupAgentFits(agent) ? agent.label : agent.lowRamLabel;
}

// An agent that needs more memory is greyed out; its choice returns with the memory.
function vmSetupAgentFits(agent) {
  return vmSetupRamGb >= (agent.minRamGb || 0);
}

function vmSetupAgentChosen(agent) {
  return vmSetupAgents.has(agent.id) && vmSetupAgentFits(agent);
}

function vmSetupRamMax() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  return Number.isFinite(hostRamGb) && hostRamGb > 0
    ? Math.max(1, Math.min(32, Math.floor(hostRamGb)))
    : 32;
}

function vmSetupRamOverHalfHost() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  return Number.isFinite(hostRamGb) && hostRamGb > 0 && vmSetupRamGb > hostRamGb / 2;
}

function setVmSetupAgent(agent, enabled) {
  if (enabled) vmSetupAgents.add(agent);
  else vmSetupAgents.delete(agent);
}

function maybeStartVmOnboarding() {
  if (!vmStatus?.state) return;
  const persistedState = ['active', 'dismissed', 'complete'].includes(vmStatus.onboarding_state)
    ? vmStatus.onboarding_state
    : '';
  if (persistedState) vmOnboardingState = persistedState;
  else if (vmOnboardingState === 'active') vmOnboardingState = 'active';
  else vmOnboardingState = '';
  if (!vmOnboardingState && !vmStatus.system_disk_exists) vmOnboardingState = 'active';
  if (vmOnboardingState === 'active' && activeTab !== 'setup') {
    setTab('setup');
  }
}

async function finishVmOnboarding(state) {
  if (state === 'active' && activeTab !== 'setup') setTab('setup');
  try {
    const res = await fetch('/api/ui/vm/onboarding', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', state }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not save setup status.';
      vmAuthMessageError = true;
      updateVmOnboarding();
      return;
    }
    vmStatus = data;
    vmOnboardingState = data.onboarding_state || '';
    if (state === 'active') updateVmOnboarding();
    else setTab('sessions');
  } catch (e) {
    vmAuthMessage = `Could not save setup status: ${e}`;
    vmAuthMessageError = true;
    updateVmOnboarding();
  }
}

function updateActiveVmUi() {
  if (activeTab === 'vm') updateVmView();
  else if (activeTab === 'setup') {
    updateVmOnboarding();
    updateVmLoginBox();
  }
}

function completeVmOnboarding() {
  finishVmOnboarding('complete');
}

function resumeVmOnboarding() {
  finishVmOnboarding('active');
}

function returnToSessions() {
  setTab('sessions');
}

async function startVmOnboardingGithubLogin() {
  await startVmLogin('gh');
  const box = document.getElementById('vm-login-box');
  if (box && !box.hidden) box.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

// Once the VM runs, GitHub is connected and the VM's agent has reported, the first project is
// created, with its repositories.
// The form is a card of its own: the setup card is redrawn on every poll, which would wipe
// what is being typed.
function updateSetupProjectCard(ready) {
  const projectCard = document.getElementById('setup-project');
  if (!projectCard) return;
  if (ready && !projectFormOpen && !state.initial && !state.projects?.length) openProjectForm();
  projectCard.hidden = !ready || !projectFormOpen;
}

// Asks for the OpenRouter key when it was ticked. A card of its own, like the project form.
function vmSetupNeedsOpenrouterKey() {
  return vmOnboardingState === 'active' && vmStatus?.state === 'ready' && Boolean(vmStatus.setup_openrouter)
    && Boolean(vmStatus.github_auth_saved || vmAuth?.gh?.authenticated)
    && !vmSetupOpenrouterDone && !vmAuth?.openrouter?.authenticated;
}

function updateSetupOpenrouterCard() {
  const card = document.getElementById('setup-openrouter');
  if (!card) return;
  card.hidden = !vmSetupNeedsOpenrouterKey();
  document.getElementById('or-key-save').disabled = openrouterKeySaving;
  const msg = document.getElementById('or-msg');
  msg.textContent = openrouterKeySaving ? 'Checking the key…' : openrouterMsg;
  msg.className = 'vm-msg' + (openrouterMsgError && !openrouterKeySaving ? ' err' : '');
}

function skipSetupOpenrouter() {
  vmSetupOpenrouterDone = true;
  updateVmOnboarding();
}

function updateVmOnboarding() {
  const card = document.getElementById('setup-onboarding');
  if (!card) return;
  if (vmStatus?.state && vmStatus.state !== 'ready') vmAgentReported = false;
  updateSetupProjectCard(vmOnboardingState === 'active' && vmStatus?.state === 'ready' && vmAgentReported
    && Boolean(vmStatus.github_auth_saved || vmAuth?.gh?.authenticated) && !vmSetupNeedsOpenrouterKey());
  updateSetupOpenrouterCard();
  const renderCard = content => {
    if (vmSetupRenderSignature === content) return;
    vmSetupRenderSignature = content;
    card.innerHTML = content;
    const logOutput = card.querySelector('.setup-logs');
    if (logOutput) logOutput.scrollTop = logOutput.scrollHeight;
  };
  // Until the first answer the page does not know whether the setup is under way.
  if (!vmStatus) {
    renderCard('<h2>Preparing setup…</h2><p class="meta">Checking the Yolodesk VM.</p>');
    return;
  }
  if (vmOnboardingState !== 'active') {
    const title = vmOnboardingState === 'complete' ? 'Setup complete' : 'Setup not started';
    const detail = vmOnboardingState === 'complete'
      ? 'Your Yolodesk VM and GitHub authorization are ready.'
      : 'Start the guided setup to build the VM and authorize GitHub.';
    renderCard(`
      <h2>${title}</h2>
      <p class="meta">${detail}</p>
      <div class="setup-actions">
        ${vmOnboardingState === 'complete' ? '' : '<button type="button" class="approve" onclick="resumeVmOnboarding()">Start setup</button>'}
        <button type="button" class="ghost" onclick="returnToSessions()">Go to Sessions</button>
      </div>`);
    return;
  }
  const s = vmStatus;
  if (!s?.state) {
    renderCard('<h2>Preparing setup…</h2><p class="meta">Checking the Yolodesk VM.</p>');
    return;
  }
  const baseReady = Boolean(s.base_exists);
  const vmReady = s?.state === 'ready';
  const ghReady = Boolean(s?.github_auth_saved || vmAuth?.gh?.authenticated);
  const busyState = ['building', 'booting', 'provisioning', 'stopping'].includes(s?.state);
  const ghLoginPending = vmLogin?.provider === 'gh'
    && ['starting', 'waiting_user', 'success'].includes(vmLogin.state);
  const header = `
    <div class="vm-head">
      <strong>First-use setup</strong>
      <button type="button" class="ghost" onclick="finishVmOnboarding('dismissed')">Skip for now</button>
    </div>`;
  const logText = Array.isArray(s.logs) && s.logs.length
    ? esc(s.logs.join(String.fromCharCode(10)))
    : '';
  const logs = logText
    ? `<section class="setup-log-panel"><strong>VM setup log</strong><pre class="setup-logs">${logText}</pre></section>`
    : '';
  const progressLogs = logs || '<section class="setup-log-panel"><strong>VM setup log</strong><pre class="setup-logs">Waiting for log output…</pre></section>';
  const error = s.error
    ? `<p class="vm-msg err">${esc(s.error)}</p>`
    : vmAuthMessage && (!ghReady || vmAuthMessageError)
    ? `<p class="vm-msg${vmAuthMessageError ? ' err' : ''}">${esc(vmAuthMessage)}</p>`
    : '';
  const kvmError = s.kvm_available === false
    ? '<p class="vm-msg err">KVM is unavailable. The Yolodesk host must provide /dev/kvm to create a VM.</p>'
    : '';
  const ramMaxGb = vmSetupRamMax();
  if (!vmSetupRamChosen) vmSetupRamGb = vmSetupDefaultRam();
  vmSetupRamGb = Math.min(vmSetupRamGb, ramMaxGb);
  const ramOverHalfHost = vmSetupRamOverHalfHost();
  const setupOptions = `
    <div class="setup-options">
      <label class="setup-ram-label" for="setup-ram">
        <strong>VM memory</strong><output id="setup-ram-value" class="${ramOverHalfHost ? 'setup-ram-warning' : ''}">${vmSetupRamGb} GB${ramOverHalfHost ? ' · >50% host RAM' : ''}</output>
      </label>
      <input id="setup-ram" class="setup-ram-slider${ramOverHalfHost ? ' setup-ram-warning' : ''}" type="range" min="1" max="${ramMaxGb}" step="1"
        value="${vmSetupRamGb}" oninput="setVmSetupRam(this.value)">
      <fieldset class="setup-agent-options">
        <legend>Install coding agents</legend>
        ${VM_SETUP_AGENTS.map(agent => `
          <label class="setup-agent-option">
            <input type="checkbox" id="setup-agent-${agent.id}"
              ${vmSetupAgentChosen(agent) ? 'checked' : ''} ${vmSetupAgentFits(agent) ? '' : 'disabled'}
              onchange="setVmSetupAgent('${agent.id}', this.checked)">
            <span>${esc(vmSetupAgentLabel(agent))}</span>
          </label>`).join('')}
      </fieldset>
    </div>`;

  if (vmReady && !ghReady) {
    const authControl = ghLoginPending
      ? `<p class="meta">${vmLogin.state === 'success' ? 'Finishing GitHub authorization…' : 'Complete sign-in in the GitHub page.'}</p>`
      : '<button type="button" class="approve" onclick="startVmOnboardingGithubLogin()">Connect GitHub</button>';
    renderCard(`
      ${header}
      <h2>Connect GitHub</h2>
      <p class="meta">Your VM is running. Authorize GitHub in it for gh, Git and Copilot.</p>
      ${authControl}
      ${error}
      ${logs}`);
    return;
  }

  if (vmSetupNeedsOpenrouterKey()) {
    renderCard(`
      ${header}
      <h2>Add your OpenRouter key</h2>
      <p class="meta">OpenRouter is paid per use. Agents in the VM can read the key, so set a spending limit on it in OpenRouter. You can also add it later in VM &gt; Accounts.</p>`);
    return;
  }

  if (vmReady && !vmAgentReported) {
    renderCard(`
      ${header}
      <h2>Checking the coding agents</h2>
      <p class="meta">GitHub is connected. Waiting for the first full report from the VM, usually about a minute…</p>
      ${logs}`);
    fetchKnownHosts();  // asked again on every poll
    return;
  }

  if (vmReady) {
    renderCard(`
      ${header}
      ${state.projects?.length && !projectFormOpen ? `<h2>Yolodesk is ready</h2>
      <p class="meta">The VM is running and GitHub is connected.</p>
      <div class="setup-actions"><button type="button" class="approve" onclick="completeVmOnboarding()">Finish setup</button></div>`
      : `<h2>Create your first project</h2>
      <p class="meta">Sessions are started in a project. Pick the GitHub repositories to clone into the VM for it, or directories already there.</p>`}
      ${vmAuthMessage && vmAuthMessageError ? `<p class="vm-msg err">${esc(vmAuthMessage)}</p>` : ''}`);
    return;
  }

  if (busyState) {
    const progress = s.state === 'building'
      ? 'Building the VM image… It will start automatically when the build finishes.'
      : s.state === 'provisioning'
      ? 'Installing the selected tools and preparing the VM…'
      : 'Starting the VM…';
    renderCard(`
      ${header}
      <h2>Preparing your VM</h2>
      <p class="meta">${progress}</p>
      ${error}
      ${progressLogs}`);
    return;
  }

  if (baseReady) {
    const canChooseFirstUseOptions = vmOnboardingState === 'active' && !s.system_disk_exists;
    renderCard(`
      ${header}
      <h2>Start your VM</h2>
      <p class="meta">${canChooseFirstUseOptions
        ? 'The VM image is ready. Choose resources and coding tools before its first start.'
        : `The VM image is ready.${ghReady ? '' : ' You will connect GitHub once the VM is running.'}`}</p>
      ${canChooseFirstUseOptions ? setupOptions : ''}
      ${kvmError}
      ${error}
      <button type="button" class="approve" onclick="runVmAction('start')" ${s.kvm_available && !vmBusy ? '' : 'disabled'}>Start VM</button>
      ${logs}`);
    return;
  }

  const canBuild = !busyState && Boolean(s.kvm_available) && !vmBusy;
  renderCard(`
    ${header}
    <h2>Configure your VM</h2>
    <p class="meta">Choose the resources and coding tools. Yolodesk builds and starts the VM${ghReady ? '' : ', then you connect GitHub'}.</p>
    ${kvmError}
    ${setupOptions}
    <button type="button" class="approve" onclick="runVmAction('build')" ${canBuild ? '' : 'disabled'}>Build &amp; start VM</button>
    ${error}
    ${logs}
  `);
}

function closeVmTerminal() {
  if (vmTermWs) {
    try { vmTermWs.close(); } catch (e) {}
    vmTermWs = null;
  }
  if (vmTerm) {
    try { vmTerm.dispose(); } catch (e) {}
    vmTerm = null;
  }
  vmTermMode = null;
  if (vmPane === 'terminal') vmPane = null;
  const host = document.getElementById('vm-term-host');
  if (host) {
    host.hidden = true;
    host.replaceChildren();
  }
  updateActiveVmUi();
}

function openVmTerminal(mode = 'shell') {
  if (!vmStatus || vmStatus.state !== 'ready') return;
  closeVmTerminal();
  const host = document.getElementById('vm-term-host');
  if (!host || !window.Terminal) return;
  vmPane = 'terminal';
  host.hidden = false;
  host.replaceChildren();
  const cols = Math.max(40, Math.min(140, Math.floor((host.clientWidth - 16) / 7.8) || 80));
  const rows = 24;
  const term = createTerminal({
    cols,
    rows,
    cursorBlink: true,
    convertEol: false,
    fontSize: 13,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
    theme: { background: '#0d1117', foreground: '#e6edf3' },
  });
  if (window.WebLinksAddon?.WebLinksAddon) {
    term.loadAddon(new window.WebLinksAddon.WebLinksAddon());
  }
  term.open(host);
  vmTerm = term;
  vmTermMode = mode;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const qs = new URLSearchParams({ name: 'default', mode, cols: String(cols), rows: String(rows) });
  const ws = new WebSocket(`${proto}//${location.host}/api/ui/vm/terminal?${qs}`);
  vmTermWs = ws;
  updateActiveVmUi();

  ws.onopen = () => {
    term.focus();
  };
  ws.onmessage = event => {
    if (vmTerm === term && typeof event.data === 'string') {
      term.write(event.data);
    }
  };
  ws.onclose = () => {
    if (vmTerm === term) {
      term.write('\\r\\n\\x1b[90m[Disconnected]\\x1b[0m\\r\\n');
      vmTermWs = null;
      if (activeTab === 'vm') updateVmView();
    }
  };
  term.onData(data => {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'input', data }));
    }
  });
}

async function fetchVmLoginStatus() {
  try {
    const res = await fetch('/api/ui/vm/login/status?name=default', { cache: 'no-store' });
    if (res.ok) {
      const prevState = vmLogin?.state;
      vmLogin = await res.json();
      if (prevState !== 'success' && vmLogin.state === 'success') {
        fetchVmAuth();
        fetchVmStatus();
      }
    }
  } catch (e) { /* ignore */ }
  if (activeTab === 'vm' || activeTab === 'setup') updateVmLoginBox();
  if (activeTab === 'setup') updateVmOnboarding();
}

async function startVmLogin(provider) {
  try {
    const res = await fetch('/api/ui/vm/login/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', provider }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not start login.';
      vmAuthMessageError = true;
      updateVmAuthCard();
      updateVmOnboarding();
      return;
    }
    vmLogin = data;
    updateVmLoginBox();
    updateVmOnboarding();
  } catch (e) {
    vmAuthMessage = String(e);
    vmAuthMessageError = true;
    updateVmAuthCard();
    updateVmOnboarding();
  }
}

async function submitVmLogin(overrideValue = null) {
  const input = document.getElementById('vm-login-input');
  const value = overrideValue !== null ? overrideValue : String(input?.value || '');
  try {
    const res = await fetch('/api/ui/vm/login/submit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', value }),
    });
    const data = await res.json();
    if (res.ok) {
      vmLogin = data;
      if (overrideValue === null && input) input.value = '';
      updateVmLoginBox();
      updateVmOnboarding();
      setTimeout(fetchVmAuth, 1500);
    }
  } catch (e) { /* ignore */ }
}

async function cancelVmLogin() {
  try {
    const res = await fetch('/api/ui/vm/login/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default' }),
    });
    if (res.ok) {
      vmLogin = await res.json();
      updateVmLoginBox();
      updateVmOnboarding();
    }
  } catch (e) { /* ignore */ }
}

function copyVmText(text, label) {
  if (!text) return;
  navigator.clipboard?.writeText(text).then(() => {
    vmAuthMessage = label + ' copied.';
    vmAuthMessageError = false;
    updateVmAuthCard();
    updateVmOnboarding();
  });
}

function updateVmLoginBox() {
  const box = document.getElementById('vm-login-box');
  if (!box) return;
  const l = vmLogin;
  const setupGithubComplete = activeTab === 'setup' && l?.provider === 'gh'
    && (vmStatus?.github_auth_saved || vmAuth?.gh?.authenticated);
  // After a successful login the account list shows the result; the code and link are used up.
  if (!l || l.state === 'idle' || l.state === 'success' || setupGithubComplete) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const headEl = document.getElementById('vm-login-head');
  const actionsEl = document.getElementById('vm-login-actions');
  const inputRow = document.getElementById('vm-login-input-row');
  const logsEl = document.getElementById('vm-login-logs');
  const stateCls = l.state === 'success' ? 'vm-state-ready'
    : (l.state === 'failed' ? 'vm-state-error'
    : (l.active ? 'vm-state-booting' : ''));
  if (headEl) {
    headEl.innerHTML = `
      <div>
        <strong>Login: ${esc(l.provider || '')}</strong>
        <span class="pill ${esc(stateCls)}">${esc(l.state)}</span>
        ${l.error ? `<span class="vm-msg err" style="margin-left:8px">${esc(l.error)}</span>` : ''}
      </div>
      ${l.active ? '<button type="button" class="deny" onclick="cancelVmLogin()">Cancel</button>' : ''}`;
  }
  if (actionsEl) {
    const parts = [];
    if (l.active && l.code) {
      parts.push(`<span class="vm-login-code">${esc(l.code)}</span>`);
      parts.push(`<button type="button" class="ghost" onclick="copyVmText(${esc(JSON.stringify(l.code))}, 'Device code')">Copy code</button>`);
    }
    if (l.active && l.url) {
      parts.push(`<a class="vm-login-link" href="${esc(l.url)}" target="_blank" rel="noopener">Open Login Page ↗</a>`);
      parts.push(`<button type="button" class="ghost" onclick="copyVmText(${esc(JSON.stringify(l.url))}, 'Login URL')">Copy URL</button>`);
    } else if (l.active) {
      parts.push('<span class="meta">Waiting for login URL from CLI…</span>');
    }
    actionsEl.innerHTML = parts.join('');
  }
  if (inputRow) {
    const needsCodeInput = l.provider === 'agy' || l.provider === 'claude';
    inputRow.hidden = !l.active || !needsCodeInput;
  }
  if (logsEl) {
    const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 24;
    const text = Array.isArray(l.logs) && l.logs.length ? l.logs.join('\\n') : 'No login logs yet.';
    if (logsEl.textContent !== text) {
      logsEl.textContent = text;
      if (atBottom) logsEl.scrollTop = logsEl.scrollHeight;
    }
  }
}

async function fetchVmAuth() {
  try {
    const res = await fetch('/api/ui/vm/auth', { cache: 'no-store' });
    if (res.ok) {
      vmAuth = await res.json();
    }
  } catch (e) { /* ignore */ }
  if (activeTab === 'vm') updateVmAuthCard();
  updateVmOnboarding();
}

// Accounts > OpenRouter: the API key (kept in the VM), the weekly budget and the or-... presets.
let openrouterSettings = null;
let openrouterEditing = null;  // name of the preset in the form, null for a new one
let openrouterMsg = '';
let openrouterMsgError = false;
let openrouterKeySaving = false;
let openrouterModelSuggestions = [];
let openrouterModelSuggestionIndex = -1;

async function fetchOpenrouter() {
  try {
    const res = await fetch('/api/ui/openrouter', { cache: 'no-store' });
    if (res.ok) openrouterSettings = await res.json();
  } catch (e) { /* ignore */ }
  updateOpenrouterCard();
}

// Sends a change; true when it was saved.
async function sendOpenrouter(method, path, body, message) {
  openrouterMsg = '';
  openrouterMsgError = false;
  let ok = false;
  try {
    const res = await fetch(path, {
      method,
      headers: { 'Content-Type': 'application/json' },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    const data = await res.json();
    ok = res.ok;
    openrouterMsg = ok ? message : data.error || 'Could not save.';
  } catch (e) {
    openrouterMsg = String(e);
  }
  openrouterMsgError = !ok;
  await fetchOpenrouter();
  return ok;
}

async function saveOpenrouterKey(remove = false) {
  const input = document.getElementById('or-key');
  const key = remove ? '' : input.value.trim();
  if (openrouterKeySaving || !remove && !key) return;
  if (remove && !window.confirm('Remove the OpenRouter key from the VM?')) return;
  openrouterKeySaving = true;
  document.getElementById('or-key-save').disabled = true;
  updateSetupOpenrouterCard();
  const saved = await sendOpenrouter('PUT', '/api/ui/vm/openrouter-key', { name: 'default', key },
    remove ? 'Key removed.' : 'Key saved. The presets appear in New session within a minute.');
  openrouterKeySaving = false;
  if (saved) {
    input.value = '';
    vmSetupOpenrouterDone = !remove;
  }
  await fetchVmAuth();
}

function saveOpenrouterBudget() {
  const input = document.getElementById('or-budget');
  sendOpenrouter('PUT', '/api/ui/openrouter/budget', { weekly_budget_usd: input.valueAsNumber || 0 }, 'Budget saved.');
}

async function saveOpenrouterPreset() {
  const name = document.getElementById('or-preset-name').value;
  const model = document.getElementById('or-preset-model').value;
  const body = { name: name.trim() || openrouterPresetName(model), model };
  if (openrouterEditing) body.previous = openrouterEditing;
  if (await sendOpenrouter('POST', '/api/ui/openrouter/presets', body, 'Preset saved.')) editOpenrouterPreset(null);
}

// ~moonshotai/kimi-latest -> or-kimi
function openrouterPresetName(model) {
  const name = model.trim().split('/').pop().toLowerCase().replace(/-latest$/, '').replace(/[^a-z0-9._-]+/g, '-');
  return name ? 'or-' + name : '';
}

function openrouterModelMatches(query) {
  const needle = query.trim().toLowerCase();
  return (openrouterSettings?.models || []).filter(model => !needle || model.toLowerCase().includes(needle));
}

function closeOpenrouterModelSuggestions() {
  openrouterModelSuggestions = [];
  openrouterModelSuggestionIndex = -1;
  const input = document.getElementById('or-preset-model');
  const list = document.getElementById('or-model-suggestions');
  if (list) {
    list.hidden = true;
    list.replaceChildren();
  }
  if (input) {
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  }
}

function renderOpenrouterModelSuggestions() {
  const input = document.getElementById('or-preset-model');
  const list = document.getElementById('or-model-suggestions');
  if (!input || !list) return;
  openrouterModelSuggestions = openrouterModelMatches(input.value);
  if (!openrouterModelSuggestions.length) {
    closeOpenrouterModelSuggestions();
    return;
  }
  list.innerHTML = openrouterModelSuggestions.map((model, index) => {
    const active = index === openrouterModelSuggestionIndex;
    return `<li id="or-model-opt-${index}" role="option" class="${active ? 'active' : ''}"
      aria-selected="${active}" title="${esc(model)}" onmousedown="event.preventDefault()"
      onclick="applyOpenrouterModelSuggestion(${index})">${esc(model)}</li>`;
  }).join('');
  list.hidden = false;
  input.setAttribute('aria-expanded', 'true');
  if (openrouterModelSuggestionIndex >= 0) {
    const activeId = `or-model-opt-${openrouterModelSuggestionIndex}`;
    input.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else {
    input.removeAttribute('aria-activedescendant');
  }
}

function applyOpenrouterModelSuggestion(index) {
  const model = openrouterModelSuggestions[index];
  const input = document.getElementById('or-preset-model');
  if (model == null || !input) return;
  input.value = model;
  closeOpenrouterModelSuggestions();
  input.focus();
  input.setSelectionRange(model.length, model.length);
}

function handleOpenrouterModelKey(event) {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    if (!openrouterModelSuggestions.length) renderOpenrouterModelSuggestions();
    if (!openrouterModelSuggestions.length) return;
    event.preventDefault();
    const direction = event.key === 'ArrowDown' ? 1 : -1;
    const current = openrouterModelSuggestionIndex;
    openrouterModelSuggestionIndex = current < 0
      ? (direction > 0 ? 0 : openrouterModelSuggestions.length - 1)
      : (current + direction + openrouterModelSuggestions.length) % openrouterModelSuggestions.length;
    renderOpenrouterModelSuggestions();
  } else if (event.key === 'Enter' && openrouterModelSuggestionIndex >= 0) {
    event.preventDefault();
    applyOpenrouterModelSuggestion(openrouterModelSuggestionIndex);
  } else if (event.key === 'Escape' && openrouterModelSuggestions.length) {
    event.preventDefault();
    closeOpenrouterModelSuggestions();
  }
}

function editOpenrouterPreset(name) {
  const preset = (openrouterSettings?.presets || []).find(p => p.name === name);
  openrouterEditing = preset ? name : null;
  document.getElementById('or-preset-name').value = preset ? preset.name : '';
  document.getElementById('or-preset-model').value = preset ? preset.model : '';
  updateOpenrouterCard();
}

async function deleteOpenrouterPreset(name) {
  if (!window.confirm(`Delete the preset ${name}?`)) return;
  if (openrouterEditing === name) editOpenrouterPreset(null);
  await sendOpenrouter('DELETE', '/api/ui/openrouter/presets/' + encodeURIComponent(name), null, 'Preset deleted.');
}

// Leaves the inputs alone: they may be in use.
function updateOpenrouterCard() {
  const list = document.getElementById('or-presets');
  if (!list) return;
  const info = vmAuth?.openrouter;
  const signedIn = Boolean(info?.authenticated);
  const ready = Boolean(vmAuth?.vm_ready);
  document.getElementById('or-dot').className = 'vm-auth-dot ' + (signedIn ? 'ok' : ready ? 'off' : 'idle');
  document.getElementById('or-current').textContent = signedIn ? info.detail
    : !vmAuth ? '' : !ready ? 'VM not running' : 'No API key';
  document.getElementById('or-key-save').disabled = !ready || openrouterKeySaving;
  document.getElementById('or-key-remove').hidden = !signedIn;
  const s = openrouterSettings;
  const budget = document.getElementById('or-budget');
  if (s && document.activeElement !== budget) budget.value = s.weekly_budget_usd;
  const presets = s?.presets || [];
  list.innerHTML = presets.map(p => `<div class="or-preset"><span class="pill ${esc(p.name)}">${esc(p.name)}</span>
    <span class="meta">${esc(p.model)}</span>
    <button type="button" class="ghost" data-name="${esc(p.name)}" onclick="editOpenrouterPreset(this.dataset.name)">Edit</button>
    <button type="button" class="ghost" data-name="${esc(p.name)}" onclick="deleteOpenrouterPreset(this.dataset.name)">Delete</button>
  </div>`).join('') || '<span class="meta">No presets.</span>';
  if (document.activeElement === document.getElementById('or-preset-model')) renderOpenrouterModelSuggestions();
  document.getElementById('or-preset-save').textContent = openrouterEditing ? 'Save' : 'Add preset';
  document.getElementById('or-preset-cancel').hidden = !openrouterEditing;
  const msg = document.getElementById('or-msg');
  msg.textContent = openrouterMsg;
  msg.className = 'vm-msg' + (openrouterMsgError ? ' err' : '');
}

async function saveVmGitConfig() {
  const nameEl = document.getElementById('vm-git-name');
  const emailEl = document.getElementById('vm-git-email');
  vmAuthMessage = '';
  vmAuthMessageError = false;
  try {
    const res = await fetch('/api/ui/vm/git', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', git_name: nameEl?.value || '', git_email: emailEl?.value || '' }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not save Git config.';
      vmAuthMessageError = true;
    } else {
      vmGitDirty = false;
      if (vmAuth) vmAuth.git = data.git;
      vmAuthMessage = 'Git config saved.';
      vmAuthMessageError = false;
    }
  } catch (e) {
    vmAuthMessage = String(e);
    vmAuthMessageError = true;
  }
  updateVmAuthCard();
}

function updateVmAuthCard() {
  updateOpenrouterCard();
  const listEl = document.getElementById('vm-auth-list');
  const nameEl = document.getElementById('vm-git-name');
  const emailEl = document.getElementById('vm-git-email');
  const msgEl = document.getElementById('vm-auth-msg');
  if (!listEl) return;
  const a = vmAuth;
  if (!a) {
    listEl.innerHTML = '<span class="meta">Loading auth status…</span>';
    return;
  }
  // vmAuth can be older than vmStatus: it is not fetched again when the VM stops.
  const vmRunning = a.vm_ready && (!vmStatus?.state || vmStatus.state === 'ready');
  // Only the running VM can tell which agents are installed; `installed` is missing when the check failed.
  const items = !vmRunning ? [] : [
    { id: 'gh', label: 'GitHub', info: a.gh, note: 'Used by gh, git and Copilot.' },
    { id: 'agy', label: 'Antigravity', info: a.agy, note: "Signs out first; if you don't finish, Antigravity stays signed out." },
    { id: 'claude', label: 'Claude Code', info: a.claude },
    { id: 'codex', label: 'Codex', info: a.codex },
  ].filter(({ info }) => info?.installed !== false);
  const open = new Set([...listEl.querySelectorAll('details[open]')].map(el => el.dataset.id));
  listEl.innerHTML = items.map(({ id, label, info, note }) => {
    const detail = info?.detail || '';
    if (!info?.authenticated) {
      const ghSavedForVm = id === 'gh' && Boolean(vmStatus?.github_auth_saved);
      const state = ghSavedForVm
        ? 'Saved for VM'
        : detail.startsWith('Check failed') ? 'Check failed' : 'Signed out';
      const statusTitle = ghSavedForVm
        ? 'GitHub credentials are saved and will be restored to the VM.'
        : detail;
      return `
        <div class="vm-auth-row" title="${esc(statusTitle)}">
          <span class="vm-auth-dot ${ghSavedForVm ? 'idle' : 'off'}" aria-hidden="true"></span>
          <strong>${esc(label)}</strong>
          <span class="vm-auth-state ${ghSavedForVm ? '' : 'off'}">${esc(state)}</span>
          <button type="button" class="approve" onclick="startVmLogin('${esc(id)}')">Authorize</button>
        </div>`;
    }
    const account = (info.login || detail).replace(/^Logged in using (an )?/, '');
    const shown = ['', 'OK', 'Credentials found', 'Logged in'].includes(account) ? 'Signed in' : account;
    const main = `
      <span class="vm-auth-dot ok" aria-hidden="true"></span>
      <strong>${esc(label)}</strong>
      <span class="vm-auth-account" title="${esc(shown)}">${esc(shown)}</span>`;
    return `
      <details data-id="${esc(id)}" ${open.has(id) ? 'open' : ''}>
        <summary class="vm-auth-row">${main}</summary>
        <div class="vm-auth-more">
          ${note ? `<span class="meta">${esc(note)}</span>` : ''}
          <button type="button" class="ghost" onclick="startVmLogin('${esc(id)}')">Sign in again</button>
        </div>
      </details>`;
  }).join('');
  const gitDot = document.getElementById('vm-git-dot');
  const gitText = document.getElementById('vm-git-current');
  const gitSet = Boolean(a.git?.name && a.git?.email);
  if (gitDot) gitDot.className = 'vm-auth-dot ' + (gitSet ? 'ok' : 'off');
  if (gitText) {
    const name = a.git?.name || '';
    const email = a.git?.email || '';
    const nameEl = document.getElementById('vm-git-current-name');
    const emailEl = document.getElementById('vm-git-current-email');
    if (nameEl) nameEl.textContent = name || (!email ? 'Not set' : '');
    if (emailEl) emailEl.textContent = email;
    gitText.title = name || (!email ? 'Not set' : '');
  }
  if (nameEl && !vmGitDirty) nameEl.value = a.git?.name || '';
  if (emailEl && !vmGitDirty) emailEl.value = a.git?.email || '';
  if (msgEl) {
    msgEl.textContent = vmAuthMessage;
    msgEl.className = 'vm-msg' + (vmAuthMessage ? (vmAuthMessageError ? ' err' : ' ok') : '');
  }
}

async function fetchVmRepos() {
  try {
    const res = await fetch('/api/ui/vm/repos?name=default', { cache: 'no-store' });
    if (res.ok) applyVmRepos(await res.json());
  } catch (e) { /* ignore */ }
}

let vmReposPollTimer = null;

// Shows new repository states and keeps checking while something is being cloned.
function applyVmRepos(data) {
  vmRepos = data;
  clearTimeout(vmReposPollTimer);
  vmReposPollTimer = null;
  if (['projects', 'setup', 'vm'].includes(activeTab) && (data.repos || []).some(r => r.state === 'cloning')) {
    vmReposPollTimer = setTimeout(fetchVmRepos, 3000);
  }
  updateVmReposCard();
  updateProjectDirectoryField();
  if (activeTab === 'projects') renderProjectsList();
}

async function retryVmRepos() {
  vmReposMsg = '';
  vmReposMsgError = false;
  try {
    const res = await fetch('/api/ui/vm/repos/sync', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default' }),
    });
    const data = await res.json();
    if (res.ok) {
      applyVmRepos(data);
      return;
    }
    vmReposMsg = data.error || 'Could not clone repositories.';
  } catch (e) {
    vmReposMsg = String(e);
  }
  vmReposMsgError = true;
  updateVmReposCard();
}

async function ensureGithubReposLoaded() {
  if (vmGithubReposLoaded || vmGithubReposLoading || vmStatus?.state !== 'ready') return;
  vmGithubReposLoading = true;
  try {
    const res = await fetch('/api/ui/vm/repos/github?name=default', { cache: 'no-store' });
    if (res.ok) {
      const data = await res.json();
      vmGithubRepos = Array.isArray(data.repos)
        ? data.repos.map(r => r.repo).filter(Boolean).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }))
        : [];
      vmGithubReposLoaded = true;
      updateProjectDirectoryField();
    }
  } catch (e) { /* ignore */ } finally {
    vmGithubReposLoading = false;
  }
}

async function saveVmReposList(nextRepos) {
  vmReposMsg = '';
  vmReposMsgError = false;
  const sorted = Array.from(new Set(nextRepos)).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
  try {
    const res = await fetch('/api/ui/vm/repos', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', repos: sorted }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmReposMsg = data.error || 'Could not save repositories.';
      vmReposMsgError = true;
    } else {
      applyVmRepos(data);
    }
  } catch (e) {
    vmReposMsg = String(e);
    vmReposMsgError = true;
  }
  updateVmReposCard();
}

function removeVmRepo(repo) {
  const current = (vmRepos?.repos || []).map(r => r.repo).filter(r => r !== repo);
  saveVmReposList(current);
}

// The state of a repository that is not cloned, with a retry when nothing is cloning it; '' otherwise.
function renderVmRepoState(item) {
  const label = REPO_STATE_LABELS[item.state];
  if (!vmRepos?.vm_ready || !label || item.state === 'cloned') return '';
  return `<span class="repo-state${item.state === 'failed' ? ' failed' : ''}">${esc(label)}</span>`
    + (item.state === 'cloning' ? ''
      : `<button type="button" onclick="retryVmRepos()" title="Clone again" aria-label="Clone ${esc(item.repo)} again">↻</button>`);
}

// The list is on the VM tab only; the message is on the Projects tab too, for a retry there.
function updateVmReposCard() {
  const msgEl = document.getElementById('vm-repos-msg');
  if (msgEl) {
    msgEl.textContent = vmReposMsg;
    msgEl.className = 'vm-msg' + (vmReposMsg ? (vmReposMsgError ? ' err' : ' ok') : '');
  }
  const listEl = document.getElementById('vm-repos-list');
  if (!listEl) return;
  const items = (vmRepos?.repos || []).slice()
    .sort((a, b) => String(a.repo || '').localeCompare(String(b.repo || ''), undefined, { sensitivity: 'base' }));
  listEl.innerHTML = items.map(item => `
    <span class="pill project-dir-chip" title="${esc(['~/git/' + item.dir, item.error].filter(Boolean).join(' · '))}">
      <span>${esc(item.repo)}</span>
      ${renderVmRepoState(item)}
      <button type="button" onclick="removeVmRepo(${esc(JSON.stringify(item.repo))})" title="Remove from the list; ~/git/${esc(item.dir)} is kept" aria-label="Remove ${esc(item.repo)}">×</button>
    </span>`).join('');
  document.getElementById('vm-repos-empty').hidden = !vmRepos || items.length > 0;
}

async function fetchVmStatus() {
  const prevState = vmStatus?.state;
  try {
    const res = await fetch('/api/ui/vm', { cache: 'no-store' });
    const data = await res.json();
    if (!res.ok) {
      vmStatus = { error: data.error || 'VM status unavailable.' };
    } else {
      vmStatus = data;
      if (prevState !== 'ready' && data.state === 'ready') {
        vmGithubReposLoaded = false;
        fetchVmAuth();
        fetchVmRepos();
        ensureGithubReposLoaded();
      }
    }
  } catch (e) {
    vmStatus = { error: String(e) };
  }
  maybeStartVmOnboarding();
  if (activeTab === 'vm') {
    updateVmView();
    updateVmAuthCard();
  }
  else if (activeTab === 'setup') updateVmOnboarding();
}

async function saveVmConfig() {
  const editor = document.getElementById('vm-config-editor');
  if (!editor || vmBusy) return;
  vmBusy = true;
  vmMessage = '';
  vmMessageError = false;
  updateActiveVmUi();
  try {
    const res = await fetch('/api/ui/vm/config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config_toml: editor.value }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmMessage = data.error || 'Could not save config.';
      vmMessageError = true;
    } else {
      vmStatus = data;
      vmConfigDirty = false;
      vmMessage = 'Config saved.';
      vmMessageError = false;
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
  } finally {
    vmBusy = false;
    if (activeTab === 'vm') updateVmView();
  }
}

function toggleVmLogs(forceOpen = null) {
  const open = forceOpen !== null ? Boolean(forceOpen) : vmPane !== 'log';
  if (open) vmPane = 'log';
  else if (vmPane === 'log') vmPane = null;
  if (vmPane !== 'log') vmLogsExpanded = false;
  if (activeTab === 'vm') updateVmView();
}

function toggleVmPane(pane) {
  if (pane === 'terminal') {
    if (vmPane === 'terminal') {
      vmPane = null;
    } else if (vmTerm) {
      vmPane = 'terminal';
      vmLogsExpanded = false;
    } else {
      vmLogsExpanded = false;
      openVmTerminal('shell');
      return;
    }
    if (activeTab === 'vm') updateVmView();
  } else {
    toggleVmLogs();
  }
}

function toggleVmLogsExpand() {
  vmLogsExpanded = !vmLogsExpanded;
  if (vmLogsExpanded) vmPane = 'log';
  if (activeTab === 'vm') updateVmView();
}

async function runVmAction(action) {
  if (vmBusy) return;
  if (action === 'reset-system' && !window.confirm('Reset system disk (system.qcow2)?\\n\\nPersistent /home data (data.qcow2) will be preserved, but ad-hoc OS packages will be cleared.')) {
    return;
  }
  if (action === 'reset-data' && !window.confirm('Reset user data disk (data.qcow2)?\\n\\nAll files in /home/flynn will be deleted. Saved SSH keys, Git config, and AI/GitHub authorizations in Yolodesk will be backed up and restored on next start.')) {
    return;
  }
  vmBusy = true;
  const isPower = action === 'start' || action === 'stop';
  const clickedAt = Date.now();
  if (isPower) vmPowerPending = action;
  vmPane = 'log';
  vmMessage = '';
  vmMessageError = false;
  updateActiveVmUi();
  try {
    const payload = { name: 'default' };
    if (activeTab === 'setup' && vmOnboardingState === 'active'
        && (action === 'build' || (action === 'start' && !vmStatus?.system_disk_exists))) {
      payload.ram_gb = vmSetupRamGb;
      payload.install_agents = VM_SETUP_AGENTS.filter(vmSetupAgentChosen).map(agent => agent.id);
      if (action === 'build') payload.start_after_build = true;
    }
    const res = await fetch('/api/ui/vm/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      vmMessage = data.error || 'Action failed.';
      vmMessageError = true;
    } else {
      vmStatus = data;
      vmMessage = '';
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
  } finally {
    vmBusy = false;
    if (isPower) {
      if (vmMessageError) {
        vmPowerPending = null;
      } else {
        setTimeout(() => {
          vmPowerPending = null;
          updateActiveVmUi();
        }, Math.max(0, VM_POWER_PENDING_MS - (Date.now() - clickedAt)));
      }
    }
    updateActiveVmUi();
  }
}

async function toggleVmAutostart(enabled) {
  try {
    const res = await fetch('/api/ui/vm/autostart', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', autostart: Boolean(enabled) }),
    });
    const data = await res.json();
    if (res.ok) {
      vmStatus = data;
      updateVmView();
    } else {
      vmMessage = data.error || 'Could not update auto-start.';
      vmMessageError = true;
      updateVmView();
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
    updateVmView();
  }
}

function fmtVmUptime(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s % 60}s`;
  return `${s}s`;
}

function updateVmView() {
  const statusEl = document.getElementById('vm-status-card');
  const logsEl = document.getElementById('vm-logs');
  const editor = document.getElementById('vm-config-editor');
  const msgEl = document.getElementById('vm-msg');
  if (!statusEl) return;
  const s = vmStatus;
  if (!s) {
    statusEl.innerHTML = '<div class="meta">Loading VM status…</div>';
    return;
  }
  if (!s.state && s.error) {
    statusEl.innerHTML = `<div class="vm-msg err">${esc(s.error)}</div>`;
    return;
  }
  const st = s.state || 'stopped';
  const canBuild = (st === 'stopped' || st === 'error') && Boolean(s.kvm_available) && !vmBusy;
  const canStart = (st === 'stopped' || st === 'error') && Boolean(s.kvm_available) && Boolean(s.base_exists) && !vmBusy;
  const canStop = (st === 'booting' || st === 'provisioning' || st === 'ready') && !vmBusy;
  // One power button: Stop while the VM is up, Start otherwise. Ignoring the second click of a
  // double-click keeps it from stopping a VM that the first click has just started.
  const showStop = st === 'booting' || st === 'provisioning' || st === 'ready';
  const powerBtn = vmPowerPending === 'start'
    ? '<button type="button" class="approve" disabled>Starting</button>'
    : vmPowerPending === 'stop' || st === 'stopping'
    ? '<button type="button" class="deny" disabled>Stopping</button>'
    : showStop
    ? `<button type="button" class="deny" onclick="if (event.detail < 2) runVmAction('stop')" ${canStop ? '' : 'disabled'}>Stop</button>`
    : `<button type="button" class="approve" onclick="if (event.detail < 2) runVmAction('start')" ${canStart ? '' : 'disabled'}>Start</button>`;
  const canRestart = st === 'ready' && !vmBusy;
  const canReset = st !== 'building' && st !== 'stopping' && Boolean(s.system_disk_exists) && !vmBusy;
  const canResetData = st !== 'building' && st !== 'stopping' && Boolean(s.data_disk_exists) && !vmBusy;
  const stStats = s.stats;
  let statsHtml = '';
  const has = v => v !== null && v !== undefined;
  const gb = v => Number(v).toFixed(1);
  const gauge = (label, pct, sub) => {
      const p = Math.max(0, Math.min(100, Number(pct) || 0));
      const lvl = p >= 90 ? ' crit' : p >= 75 ? ' warn' : '';
      return `<div class="vm-gauge${lvl}" role="meter" aria-label="${esc(label)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${p}">
        <div class="vm-gauge-top"><span class="vm-gauge-label">${esc(label)}</span><span class="vm-gauge-val">${Math.round(p)}<small>%</small></span></div>
        <div class="vm-gauge-track"><div class="vm-gauge-fill" style="width:${p}%"></div></div>
        <div class="vm-gauge-sub">${esc(sub)}</div>
      </div>`;
    };
  const hd = s.host_disk;
  const hr = s.host_ram;
  const hostGauges = [];
  if (hr && has(hr.pct)) {
    hostGauges.push(gauge('host RAM', hr.pct, `${gb(hr.used_gb)} / ${gb(hr.total_gb)} GiB · ${gb(hr.free_gb)} avail`));
  }
  if (hd && has(hd.pct)) {
    hostGauges.push(gauge('host disk (qcow2)', hd.pct, `${gb(hd.used_gb)} / ${gb(hd.total_gb)} GiB · ${gb(hd.free_gb)} free`));
  }
  if (st === 'ready' && stStats) {
    const diskSub = (used, total) => has(used) && has(total) ? `${gb(used)} / ${gb(total)} GiB` : '';
    const gauges = [
      gauge('CPU', stStats.cpu_pct, `load ${Number(stStats.load_1m || 0).toFixed(2)}${stStats.ncpu ? ` · ${stStats.ncpu} cores` : ''}`),
      gauge('RAM', stStats.ram_pct, `${gb(stStats.ram_used_mb / 1024)} / ${gb(stStats.ram_total_mb / 1024)} GiB`),
    ];
    if (has(stStats.disk_sys_pct)) gauges.push(gauge('fs:/', stStats.disk_sys_pct, diskSub(stStats.disk_sys_used_gb, stStats.disk_sys_total_gb)));
    if (has(stStats.disk_data_pct)) gauges.push(gauge('fs:/persist', stStats.disk_data_pct, diskSub(stStats.disk_data_used_gb, stStats.disk_data_total_gb)));
    gauges.push(...hostGauges);
    const textCell = (label, value, cls) => `<div class="vm-gauge vm-gauge-text${cls}">
        <div class="vm-gauge-top"><span class="vm-gauge-label">${esc(label)}</span><span class="vm-gauge-val">${esc(value)}</span></div>
      </div>`;
    gauges.push(textCell('processes', String(stStats.procs), ' first'));
    gauges.push(textCell('uptime', fmtVmUptime(stStats.uptime_sec), ''));
    statsHtml = `<div class="vm-gauges">${gauges.join('')}</div>`;
  } else if (hostGauges.length) {
    statsHtml = `<div class="vm-gauges">${hostGauges.join('')}</div>`;
  }
  statusEl.innerHTML = `
    <div class="vm-head">
      <div>
        <strong>${esc(s.hostname || 'vm:default')}</strong>
        <span class="pill vm-state-${esc(st)}">${esc(st)}</span>
      </div>
      <label class="auto-toggle" title="Automatically start this VM when Yolodesk starts">
        <input type="checkbox" id="vm-autostart-toggle" onchange="toggleVmAutostart(this.checked)" ${s.autostart ? 'checked' : ''}>
        <span>Auto-start</span>
      </label>
    </div>
    ${s.kvm_available ? '' : '<div class="vm-msg err">KVM unavailable — cannot build or start the VM.</div>'}
    ${statsHtml}
    ${s.error ? `<div class="vm-msg err">${esc(s.error)}</div>` : ''}
    <div class="vm-actions">
      ${powerBtn}
      <button type="button" class="ghost" onclick="runVmAction('restart')" ${canRestart ? '' : 'disabled'}>Restart</button>
      <button type="button" class="ghost" onclick="runVmAction('build')" ${canBuild ? '' : 'disabled'}>${s.base_exists ? 'Rebuild base' : 'Build base'}</button>
      <button type="button" class="ghost" onclick="runVmAction('reset-system')" ${canReset ? '' : 'disabled'}>Reset system disk</button>
      <button type="button" class="ghost" onclick="runVmAction('reset-data')" ${canResetData ? '' : 'disabled'}>Reset data disk</button>
      <span class="vm-pane-toggle" role="group" aria-label="Log / Terminal">
        <button type="button" class="ghost${vmPane === 'log' ? ' active' : ''}" aria-pressed="${vmPane === 'log'}" onclick="toggleVmPane('log')">Log</button>
        <button type="button" class="ghost vm-term-open-btn${vmPane === 'terminal' ? ' active' : ''}" aria-pressed="${vmPane === 'terminal'}" onclick="toggleVmPane('terminal')" ${st === 'ready' || vmTerm ? '' : 'disabled'}>Terminal</button>
      </span>
    </div>`;
  const termBtns = document.querySelectorAll('.vm-term-open-btn');
  termBtns.forEach(btn => { btn.disabled = st !== 'ready' && !vmTerm; });
  const authCard = document.getElementById('vm-auth-card');
  if (authCard) authCard.classList.toggle('vm-card-dim', st !== 'ready');
  if (editor && !vmConfigDirty && typeof s.config_toml === 'string' && editor.value !== s.config_toml) {
    editor.value = s.config_toml;
  }
  if (msgEl) {
    msgEl.textContent = vmMessage;
    msgEl.className = 'vm-msg' + (vmMessage ? (vmMessageError ? ' err' : ' ok') : '');
  }
  const logsWrap = document.getElementById('vm-logs-wrap');
  const expandBtn = document.getElementById('vm-logs-expand-btn');
  const activeOp = st === 'building' || st === 'booting' || st === 'provisioning' || st === 'stopping' || st === 'error';
  if (activeOp && !vmPrevActiveOp && vmPane !== 'log') {
    vmPane = 'log';
    const pb = statusEl.querySelectorAll('.vm-pane-toggle button');
    pb.forEach((b, i) => {
      b.classList.toggle('active', i === 0);
      b.setAttribute('aria-pressed', String(i === 0));
    });
  }
  vmPrevActiveOp = activeOp;
  const showLogs = vmPane === 'log';
  const termHost = document.getElementById('vm-term-host');
  if (termHost) {
    const showTerm = vmPane === 'terminal' && Boolean(vmTerm);
    const wasHidden = termHost.hidden;
    termHost.hidden = !showTerm;
    if (showTerm && wasHidden) vmTerm.focus();
  }
  if (logsWrap) {
    logsWrap.hidden = !showLogs;
    logsWrap.classList.toggle('expanded', showLogs && vmLogsExpanded);
  }
  if (expandBtn) {
    expandBtn.hidden = vmLogsExpanded;
  }
  const closeBtn = document.getElementById('vm-logs-close-btn');
  if (closeBtn) closeBtn.hidden = !vmLogsExpanded;
  if (logsEl && showLogs) {
    const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 24;
    const text = Array.isArray(s.logs) && s.logs.length ? s.logs.join('\\n') : 'No logs yet.';
    const textEl = document.getElementById('vm-logs-text') || logsEl;
    if (textEl.textContent !== text) {
      textEl.textContent = text;
      if (atBottom) logsEl.scrollTop = logsEl.scrollHeight;
    }
  }
}

function renderSetupView(app) {
  let root = document.getElementById('setup-page');
  if (!root || root.parentElement !== app) {
    vmSetupRenderSignature = '';
    app.innerHTML = `
      <section id="setup-page" class="setup-page">
        <div class="setup-intro">
          <div class="meta">YOLODESK · FIRST USE</div>
          <h2>Welcome to Yolodesk</h2>
          <p>Prepare your isolated coding environment and connect it to GitHub.</p>
        </div>
        <div id="setup-onboarding" class="card setup-onboarding-card"></div>
        <div id="setup-openrouter" class="card" hidden>
          <div class="vm-row" style="margin-top:0">
            <input id="or-key" type="password" aria-label="OpenRouter API key" placeholder="Paste API key (sk-or-…)" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();saveOpenrouterKey();}">
            <button id="or-key-save" type="button" class="approve" onclick="saveOpenrouterKey()">Save key</button>
            <button type="button" class="ghost" onclick="skipSetupOpenrouter()">Skip</button>
          </div>
          <p id="or-msg" class="vm-msg" role="status"></p>
        </div>
        <div id="vm-login-box" class="card vm-login-box" hidden>
          <div id="vm-login-head" class="vm-head"></div>
          <div id="vm-login-actions" class="vm-actions" style="margin-top:0; align-items:center"></div>
          <div id="vm-login-input-row" class="vm-row">
            <input id="vm-login-input" type="text" placeholder="Paste authorization code from browser" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();submitVmLogin();}">
            <button type="button" class="approve" onclick="submitVmLogin()">Submit</button>
            <button type="button" class="ghost" onclick="submitVmLogin('')">Send Enter</button>
          </div>
          <div class="meta" style="margin-top:10px; margin-bottom:4px">Login log:</div>
          <pre id="vm-login-logs" class="vm-logs" style="max-height:200px">No login logs yet.</pre>
        </div>
        <div id="setup-project" hidden><div id="projects-form-host"></div></div>
      </section>`;
    fetchVmStatus();
    fetchVmAuth();
    fetchVmLoginStatus();
  }
  updateVmOnboarding();
  updateVmLoginBox();
}

function renderVmView(app) {
  let root = document.getElementById('vm-view');
  if (!root || root.parentElement !== app) {
    vmConfigDirty = false;
    vmGitDirty = false;
    openrouterEditing = null;
    app.innerHTML = `
      <div id="vm-view" class="layout">
        <div class="card">
          <div id="vm-status-card"></div>
          <div id="vm-term-host" class="vm-term-host" hidden></div>
          <div id="vm-logs-wrap" class="vm-logs-inline" hidden>
            <div class="vm-logs-inline-head">
              <button id="vm-logs-expand-btn" type="button" class="ghost" onclick="toggleVmLogsExpand()">Open <span aria-hidden="true">↗</span></button>
              <button id="vm-logs-close-btn" type="button" class="ghost" onclick="toggleVmLogsExpand()" aria-label="Close" title="Close" hidden>✕</button>
            </div>
            <pre id="vm-logs" class="vm-logs"><span id="vm-logs-text">No logs yet.</span></pre>
          </div>
        </div>
        <div id="vm-auth-card" class="card">
          <div class="vm-head">
            <strong>Accounts</strong>
            <button type="button" class="ghost" onclick="fetchVmAuth()">Refresh</button>
          </div>
          <div id="vm-auth-list" class="vm-auth-list"></div>
          <details id="vm-or-details" class="vm-auth-list" ontoggle="if (this.open) fetchOpenrouter()">
            <summary class="vm-auth-row">
              <span id="or-dot" class="vm-auth-dot idle" aria-hidden="true"></span>
              <strong>OpenRouter</strong>
              <span id="or-current" class="vm-auth-account"></span>
            </summary>
            <div class="or-settings">
              <div class="vm-row">
                <input id="or-key" type="password" aria-label="OpenRouter API key" placeholder="Paste API key (sk-or-…)" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();saveOpenrouterKey();}">
                <button id="or-key-save" type="button" class="approve" onclick="saveOpenrouterKey()">Save key</button>
                <button id="or-key-remove" type="button" class="ghost" onclick="saveOpenrouterKey(true)" hidden>Remove key</button>
              </div>
              <div class="vm-row">
                <label for="or-budget">Weekly budget, USD</label>
                <input id="or-budget" class="or-budget" type="number" min="0.01" step="any" inputmode="decimal">
                <button type="button" class="ghost" onclick="saveOpenrouterBudget()">Save budget</button>
              </div>
              <span class="meta">The budget only sets the AI usage scale and does not stop running sessions. For a hard limit, set one on the key in OpenRouter.</span>
              <div id="or-presets"></div>
              <div class="vm-row">
                <div class="or-model-picker">
                  <input id="or-preset-model" type="text" role="combobox" aria-autocomplete="list"
                    aria-controls="or-model-suggestions" aria-expanded="false" aria-haspopup="listbox"
                    aria-label="OpenRouter model" placeholder="Model, e.g. ~moonshotai/kimi-latest"
                    autocomplete="off" autocapitalize="off" spellcheck="false"
                    oninput="openrouterModelSuggestionIndex = -1; renderOpenrouterModelSuggestions()"
                    onfocus="renderOpenrouterModelSuggestions()" onblur="closeOpenrouterModelSuggestions()"
                    onkeydown="handleOpenrouterModelKey(event)">
                  <ul id="or-model-suggestions" class="or-model-suggestions" role="listbox" hidden></ul>
                </div>
                <input id="or-preset-name" type="text" aria-label="Preset name" placeholder="Name: or-…" autocomplete="off" spellcheck="false">
                <button id="or-preset-save" type="button" class="approve" onclick="saveOpenrouterPreset()">Add preset</button>
                <button id="or-preset-cancel" type="button" class="ghost" onclick="editOpenrouterPreset(null)" hidden>Cancel</button>
              </div>
              <p id="or-msg" class="vm-msg" role="status"></p>
            </div>
          </details>
          <details id="vm-git-details" class="vm-auth-list">
            <summary class="vm-auth-row">
              <span id="vm-git-dot" class="vm-auth-dot idle" aria-hidden="true"></span>
              <strong>Git identity</strong>
              <span id="vm-git-current" class="vm-auth-account"><span id="vm-git-current-name"></span><span id="vm-git-current-email" class="vm-git-current-email"></span></span>
            </summary>
            <div class="vm-auth-more vm-row">
              <input id="vm-git-name" type="text" aria-label="Git user.name" placeholder="Git user.name" oninput="vmGitDirty = true">
              <input id="vm-git-email" type="email" aria-label="Git user.email" placeholder="Git user.email" oninput="vmGitDirty = true">
              <button type="button" class="approve" onclick="saveVmGitConfig()">Save</button>
            </div>
          </details>
          <div id="vm-login-box" class="vm-login-box" hidden>
            <div id="vm-login-head" class="vm-head"></div>
            <div id="vm-login-actions" class="vm-actions" style="margin-top:0; align-items:center"></div>
            <div id="vm-login-input-row" class="vm-row">
              <input id="vm-login-input" type="text" placeholder="Paste authorization code from browser" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();submitVmLogin();}">
              <button type="button" class="approve" onclick="submitVmLogin()">Submit</button>
              <button type="button" class="ghost" onclick="submitVmLogin('')">Send Enter</button>
            </div>
            <div class="meta" style="margin-top:10px; margin-bottom:4px">Login log:</div>
            <pre id="vm-login-logs" class="vm-logs" style="max-height:200px">No login logs yet.</pre>
          </div>
          <p id="vm-auth-msg" class="vm-msg" role="status"></p>
        </div>
        <div id="vm-repos-card" class="card">
          <div class="vm-head"><strong>Cloned repositories (~/git/)</strong></div>
          <div id="vm-repos-list" class="project-card-dirs"></div>
          <p id="vm-repos-empty" class="meta" hidden>No repositories yet. Add them in a project's working directories.</p>
          <p id="vm-repos-msg" class="vm-msg" role="status"></p>
        </div>
        <div class="card">
          <details id="vm-config-details">
            <summary class="vm-auth-row"><strong>Configuration (config.toml)</strong></summary>
            <textarea id="vm-config-editor" class="vm-config-editor" spellcheck="false"
              aria-label="config.toml" oninput="vmConfigDirty = true"></textarea>
            <div class="vm-actions"><button type="button" class="approve" onclick="saveVmConfig()">Save config</button></div>
          </details>
          <p id="vm-msg" class="vm-msg" role="status"></p>
        </div>
        ${IN_APP ? '' : '<p class="app-download"><a href="/download/yolodesk.apk">Download the Android app</a></p>'}
      </div>`;
    fetchVmStatus();
    fetchVmAuth();
    fetchVmLoginStatus();
    fetchVmRepos();
    fetchOpenrouter();
    updateVmReposCard();
  }
  updateVmView();
  updateVmAuthCard();
  updateVmLoginBox();
}

function render() {
  document.body.classList.toggle('session-terminal-open', activeTab === 'sessions' && Boolean(selectedSession));
  document.body.classList.toggle('setup-onboarding', activeTab === 'setup');
  const pendingCount = state.pending.reduce((acc, req) => {
    const subs = (req.subcommands || []).filter(sc => sc.status === 'pending');
    return acc + (subs.length ? subs.length : 1);
  }, 0);
  titlePending = pendingCount;
  updateTitle();
  setFavicon(pendingCount > 0);
  renderApprovalQueue(pendingCount);

  const app = document.getElementById('app');
  if (activeTab === 'live') {
    if (!editingRuleId || !document.getElementById('edit-val-' + editingRuleId)) {
      app.innerHTML = '<div class="layout">' + renderRules() + '</div>';
    }
  } else if (activeTab === 'usage') {
    app.innerHTML = renderUsage();
  } else if (activeTab === 'sessions') {
    renderSessionsView(app);
  } else if (activeTab === 'projects') {
    renderProjectsView(app);
  } else if (activeTab === 'vm') {
    renderVmView(app);
  } else if (activeTab === 'setup') {
    renderSetupView(app);
  } else {
    const hasFilter = Boolean(
      historyRuleFilter
      || historyFilters.status !== 'all'
      || historyFilters.source !== 'all'
    );
    const items = state.history.filter(req => {
      const d = req.decision || {};
      const labels = Array.isArray(d.labels) ? d.labels : [];
      if (historyRuleFilter) {
        const hitRule = d.rule_id === historyRuleFilter || req.ask_rule_id === historyRuleFilter
          || (Array.isArray(d.rule_ids) && d.rule_ids.includes(historyRuleFilter))
          || (Array.isArray(req.subcommands) && req.subcommands.some(sc => sc.rule_id === historyRuleFilter || sc.ask_rule_id === historyRuleFilter));
        if (!hitRule) return false;
      }
      if (historyFilters.status === 'approved' && req.status !== 'approved') return false;
      if (historyFilters.status === 'denied' && req.status !== 'denied') return false;
      if (historyFilters.status === 'other' && (req.status === 'approved' || req.status === 'denied')) return false;
      if (historyFilters.source === 'non-rule' && (labels.includes('rule') || labels.includes('prior'))) return false;
      if (historyFilters.source === 'lazy' && !labels.includes('lazy')) return false;
      if (historyFilters.source === 'click' && !labels.includes('click')) return false;
      if (historyFilters.source === 'ai-review' && !labels.includes('ai-review') && !isPython(req)) return false;
      if (historyFilters.source === 'rule' && !labels.includes('rule') && !labels.includes('prior')) return false;
      return true;
    });

    const renderFilterPills = (key, ariaLabel, modes) =>
      `<span class="sort-pills" role="group" aria-label="${esc(ariaLabel)}">` +
      modes.map(([mode, label, tip = '']) =>
        `<button type="button" class="sort-btn${historyFilters[key] === mode ? ' active' : ''}" onclick="setHistoryFilter('${key}','${mode}')"${tip ? ` title="${esc(tip)}"` : ''}>${esc(label)}</button>`
      ).join('') + `</span>`;

    let filterBar = '';
    if (state.history.length || hasFilter) {
      const statusPills = renderFilterPills('status', 'Filter by status', HISTORY_STATUS_MODES);
      const sourcePills = renderFilterPills('source', 'Filter by decision source', HISTORY_SOURCE_MODES);
      const countText = hasFilter ? `${items.length}/${state.history.length}` : `${state.history.length}`;
      const clearBtn = hasFilter ? `<button type="button" class="ghost filter-clear" onclick="clearHistoryFilter()">Clear</button>` : '';
      let ruleRow = '';
      if (historyRuleFilter) {
        const ruleObj = state.rules.find(r => r.id === historyRuleFilter);
        const label = ruleObj ? ruleDisplayLabel(ruleObj) : historyRuleFilter;
        ruleRow = `<div class="filter-row"><span>Rule: <code class="rule-code">${esc(label)}</code></span><button type="button" class="ghost filter-clear" onclick="clearHistoryRuleFilter()" title="Remove rule filter" aria-label="Remove rule filter">×</button></div>`;
      }
      filterBar = `<div class="filter-bar"><div class="filter-row">${statusPills}${sourcePills}<span class="filter-meta"><span>${countText}</span>${clearBtn}</span></div>${ruleRow}</div>`;
    }
    if (!items.length) {
      app.innerHTML = filterBar + `<div class="empty">${hasFilter ? 'No history entries match the active filters.' : 'No decisions yet.'}</div>`;
      return;
    }
    app.innerHTML = filterBar + items.map(req => {
      // The session's agent preset when it was started from New session, else the runtime.
      const rt = req.agent_preset || req.preset || (req.context && req.context.runtime) || 'agent';
      const projectPill = renderProjectPill(requestProjectName(req));
      const d = req.decision || {};
      // Generated reasons ("Matched rule (...)", "Approved in UI", ...) are
      // never shown: the labels say where a decision came from.
      const reason = isGeneratedReason(d.reason) ? '' : (d.reason || '');
      const ruleIds = [];
      if (d.rule_id) ruleIds.push(d.rule_id);
      if (Array.isArray(d.rule_ids)) {
        for (const id of d.rule_ids) if (id && !ruleIds.includes(id)) ruleIds.push(id);
      }
      if (Array.isArray(req.subcommands)) {
        for (const sc of req.subcommands) if (sc.rule_id && !ruleIds.includes(sc.rule_id)) ruleIds.push(sc.rule_id);
      }
      const ruleLinks = ruleIds.map(rid => {
        const ruleObj = state.rules.find(r => r.id === rid);
        if (!ruleObj) return '';
        const lbl = ruleDisplayLabel(ruleObj) || rid;
        return `<a href="#rule-${esc(rid)}" class="rule-jump-link" onclick="jumpToRule('${esc(rid)}');return false;" title="Jump to rule: ${esc(lbl)}">↳ ${esc(lbl)}</a>`;
      }).filter(Boolean).join(' ');
      return `
        <div class="card log-card">
          <div class="card-head">
            <div>${projectPill ? projectPill + ' ' : ''}<span class="pill ${esc(rt)}">${esc(rt)}</span> ${toolLabel(req)} <span class="status-${esc(req.status)}">${esc(req.status)}</span>${renderDecisionLabels(req)}</div>
            <div class="meta">${ruleLinks}<span>${esc(reason)}</span></div>
          </div>
          ${renderCallBody(req, req, 'h-' + req.id, `${fmtWaited(req)}<span title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span>`)}
        </div>`;
    }).join('');
  }
}

setTab(tabFromPath(), false);
if (activeTab !== 'vm' && activeTab !== 'projects' && activeTab !== 'setup') fetchVmStatus();
fetchState();
// Header dot: green while GET /api/status answers OK, red otherwise.
let statusChecking = false;
async function checkStatus() {
  if (statusChecking) return;
  statusChecking = true;
  let online = false;
  try {
    const res = await fetch('/api/status', { cache: 'no-store', signal: AbortSignal.timeout(2500) });
    online = res.ok && (await res.json()).status === 'OK';
  } catch (e) { /* offline */ }
  statusChecking = false;
  const dot = document.getElementById('status-dot');
  const label = online ? `${APP_TITLE} is online` : `${APP_TITLE} is offline`;
  dot.classList.toggle('online', online);
  dot.title = label;
  dot.setAttribute('aria-label', label);
  dot.hidden = false;
  setFavicon(titlePending > 0);
}
checkStatus();
setInterval(checkStatus, 3000);

const ev = new EventSource('/api/ui/events');
ev.onmessage = () => fetchState();
ev.onerror = () => checkStatus();
ev.onopen = () => checkStatus();
setInterval(fetchState, 5000);
// The agent reports at most every 15 s; polling often only picks up
// a finished refresh sooner.
// The usage tab polls every 3s; elsewhere every 15s for the header strip.
let usageTick = 0;
setInterval(() => { if (activeTab === 'usage' || ++usageTick % 5 === 0) fetchUsage(); }, 3000);
fetchUsage();
setInterval(() => { if (activeTab === 'sessions') fetchSessions(); }, 10000);
setInterval(() => {
  if (activeTab === 'vm' || activeTab === 'projects' || activeTab === 'setup') {
    fetchVmStatus();
    if (vmLogin?.active) fetchVmLoginStatus();
  }
}, 2000);

new ResizeObserver(([entry]) => {
  document.body.style.setProperty('--header-height', entry.target.offsetHeight + 'px');
}).observe(document.querySelector('header'));
</script>
</body>
</html>
"""


def normalize_custom_directory(path: Any) -> str | None:
    if (not isinstance(path, str) or not path or len(path) > 4096
            or any(char in path for char in ("\0", "\r", "\n"))):
        return None
    collapsed = re.sub(r"/+", "/", path.strip())
    parts = collapsed.split("/")
    if not collapsed or ".." in parts or "." in parts:
        return None
    if collapsed in ("~", "~/"):
        return "~"
    if collapsed in ("/tmp", "/tmp/"):
        return "/tmp"
    if collapsed.startswith(("~/", "/tmp/")):
        return collapsed.rstrip("/")
    return None


_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_send_frame(sock: socket.socket, data: bytes, *, opcode: int = 0x1) -> None:
    length = len(data)
    header = bytearray([0x80 | opcode])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    sock.sendall(bytes(header) + data)


def _recv_exact(sock: socket.socket, count: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _ws_recv_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    head = _recv_exact(sock, 2)
    if head is None:
        return None
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if ext is None:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if ext is None:
            return None
        length = struct.unpack("!Q", ext)[0]
    if length > 256 * 1024:
        return None
    mask_key = _recv_exact(sock, 4) if masked else None
    if masked and mask_key is None:
        return None
    payload = _recv_exact(sock, length) if length else b""
    if payload is None:
        return None
    if mask_key is not None:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _bridge_websocket_pty(sock: socket.socket, cmd: list[str], *, cols: int = 100, rows: int = 30) -> None:
    master_fd, slave_fd = pty.openpty()
    try:
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass
    proc = subprocess.Popen(
        cmd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env={**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"},
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave_fd)
    sock.settimeout(None)
    try:
        while True:
            readable, _, _ = select.select([sock, master_fd], [], [], 1.0)
            if master_fd in readable:
                try:
                    chunk = os.read(master_fd, 8192)
                except OSError:
                    break
                if not chunk:
                    break
                _ws_send_frame(sock, chunk.decode("utf-8", errors="replace").encode("utf-8"), opcode=0x1)
            if sock in readable:
                frame = _ws_recv_frame(sock)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    _ws_send_frame(sock, payload, opcode=0xA)
                    continue
                if opcode in (0x1, 0x2):
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if isinstance(msg, dict) and msg.get("type") == "input" and isinstance(msg.get("data"), str):
                        os.write(master_fd, msg["data"].encode("utf-8"))
                    elif isinstance(msg, dict) and msg.get("type") == "resize":
                        c = max(20, min(300, int(msg.get("cols") or 100)))
                        r = max(5, min(120, int(msg.get("rows") or 30)))
                        try:
                            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))
                        except OSError:
                            pass
            if proc.poll() is not None:
                # Drain any trailing output before closing.
                while True:
                    r2, _, _ = select.select([master_fd], [], [], 0.05)
                    if not r2:
                        break
                    try:
                        chunk = os.read(master_fd, 8192)
                    except OSError:
                        break
                    if not chunk:
                        break
                    _ws_send_frame(sock, chunk.decode("utf-8", errors="replace").encode("utf-8"), opcode=0x1)
                break
    except OSError:
        pass
    finally:
        try:
            _ws_send_frame(sock, b"", opcode=0x8)
        except OSError:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def make_handler(
    hub: ApprovalHub,
    usage: UsageCache | None = None,
    vm_manager: Any = None,
) -> type[BaseHTTPRequestHandler]:
    usage_cache = usage or UsageCache()
    share_condition = threading.Condition()
    share_job: dict[str, Any] = {}
    preview_condition = threading.Condition()
    preview_jobs: dict[str, dict[str, Any]] = {}
    input_jobs: dict[str, dict[str, Any]] = {}
    launch_condition = threading.Condition()
    launch_jobs: dict[str, dict[str, Any]] = {}
    dir_condition = threading.Condition()
    dir_jobs: dict[str, dict[str, Any]] = {}
    xterm_assets = {
        "/assets/xterm-5.5.0/xterm.js": ("lib/xterm.js", "text/javascript"),
        "/assets/xterm-5.5.0/xterm.css": ("css/xterm.css", "text/css"),
        "/assets/xterm-5.5.0/addon-web-links-0.11.0.js": ("lib/addon-web-links-0.11.0.js", "text/javascript"),
        "/assets/xterm-5.5.0/addon-unicode-graphemes-0.4.0.js": ("lib/addon-unicode-graphemes-0.4.0.js", "text/javascript"),
    }
    xterm_dir = Path(__file__).resolve().parent / "vendor" / "xterm-5.5.0"

    def expire_launches():
        now = time.monotonic()
        for job_id, job in list(launch_jobs.items()):
            if now >= job["expires"]:
                del launch_jobs[job_id]
            elif job["state"] in ("pending", "claimed") and now >= job["deadline"]:
                job.pop("request", None)
                job.update(state="finished", result={"error": "The agent did not confirm the launch."})

    def prune_previews():
        now = time.monotonic()
        for jobs in (preview_jobs, input_jobs):
            for key, job in list(jobs.items()):
                if now >= job["deadline"]:
                    del jobs[key]

    def prune_dir_jobs():
        now = time.monotonic()
        for key, job in list(dir_jobs.items()):
            if now >= job["deadline"]:
                del dir_jobs[key]

    def expire_share():
        if share_job and time.monotonic() >= share_job["deadline"]:
            share_job.clear()

    class AAPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _request_id(self) -> str:
            # One id per HTTP exchange; AAP error bodies repeat it as request_id.
            if not getattr(self, "_xrid", None):
                self._xrid = str(uuid.uuid4())
            return self._xrid

        def _send_json(
            self, status: int, payload: Any, *, headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Request-ID", self._request_id())
            self._xrid = None
            # Live state: never let the browser serve a cached copy.
            self.send_header("Cache-Control", "no-store")
            if headers:
                for name, value in headers.items():
                    self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _aap_error(self, status: int, code: str, message: str, param: str | None = None) -> None:
            """Send an AAP ErrorResponse: {"error": {type, code, message, request_id[, param]}}."""
            error: dict[str, Any] = {
                "type": AAP_ERROR_TYPES.get(int(status), "internal"),
                "code": code,
                "message": message,
                "request_id": self._request_id(),
            }
            if param:
                error["param"] = param
            self._send_json(status, {"error": error})

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _read_agent_json(self, max_kib: int = 256) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= max_kib * 1024:
                raise ValueError(f"Expected an agent payload of at most {max_kib} KiB")
            self.connection.settimeout(10)
            return self._read_json()

        def _resolve_pane_host(
            self, pane: Any, report: dict[str, Any], requested_host: Any = None,
        ) -> str | None:
            if not isinstance(pane, str) or not report["reported_at"]:
                return None
            wanted = normalize_agent_hostname(requested_host, default=None)
            host_times = usage_cache.host_reported_at()
            now = time.time()
            for row in report["sessions"]:
                if row.get("tmux_pane") != pane:
                    continue
                row_host = row.get("hostname") or DEFAULT_AGENT_HOSTNAME
                if wanted is not None and row_host != wanted:
                    continue
                host_ts = host_times.get(row_host, report["reported_at"])
                if host_ts and now - host_ts < 120:
                    return row_host
            return None

        def _sessions_with_launches(self) -> tuple[dict[str, Any], dict[tuple[str, str], str]]:
            with launch_condition:
                return self._sessions_with_launches_locked()

        def _sessions_with_launches_locked(self) -> tuple[dict[str, Any], dict[tuple[str, str], str]]:
            report = usage_cache.sessions_snapshot()
            rows = report["sessions"]
            if not report["reported_at"]:
                return report, {}
            host_times = usage_cache.host_reported_at()
            expire_launches()
            # A confirmed exit supersedes reports collected before it.
            for job in reversed(launch_jobs.values()):
                job_host = job.get("hostname") or DEFAULT_AGENT_HOSTNAME
                host_reported = host_times.get(job_host, 0)
                if job.get("closed_at", 0) <= host_reported:
                    continue
                closed = job["session"]
                matches = [
                    s for s in rows
                    if (s.get("hostname") or DEFAULT_AGENT_HOSTNAME) == job_host
                    and s["runtime"] == closed["runtime"]
                    and s.get("session_id") == closed["session_id"]
                ]
                if any(s.get("tmux_pane") != closed["tmux_pane"] for s in matches):
                    continue
                rows = [s for s in rows if s not in matches]
                rows.append({key: value for key, value in closed.items()
                             if key not in ("tmux_pane", "launch_id", "activity")})
            removed = set()
            for job in launch_jobs.values():
                job_host = job.get("hostname") or DEFAULT_AGENT_HOSTNAME
                host_reported = host_times.get(job_host, 0)
                if job.get("removed_at", 0) > host_reported:
                    for key in (job.get("removed_keys") or [job["action_key"][2:]]):
                        removed.add((job_host, *key))
            if removed:
                rows = [
                    row for row in rows
                    if row.get("tmux_pane")
                    or (row.get("hostname") or DEFAULT_AGENT_HOSTNAME, row["runtime"], row.get("session_id")) not in removed
                ]
            now = time.time()
            targets: dict[tuple[str, str], str] = {}
            for job in reversed(launch_jobs.values()):
                row = job.get("launched_session")
                if row is None:
                    continue
                job_host = job.get("hostname") or row.get("hostname") or DEFAULT_AGENT_HOSTNAME
                host_reported = host_times.get(job_host, 0)
                if not host_reported or now - host_reported >= 120:
                    continue
                pane = row["tmux_pane"]
                identifier = row.get("session_id")
                fresh = host_reported >= row["updated_at"]
                confirmed = any(
                    (session.get("hostname") or DEFAULT_AGENT_HOSTNAME) == job_host
                    and session["runtime"] == row["runtime"] and (
                        session.get("tmux_pane") == pane and fresh
                        if identifier is None else
                        session.get("session_id") == identifier and session.get("tmux_pane")
                        and (session["tmux_pane"] == pane or fresh)
                    )
                    for session in report["sessions"]
                )
                if confirmed:
                    job.pop("launched_session")
                    continue
                if time.monotonic() >= job["visible_until"] or (job_host, pane) in targets:
                    continue
                targets[(job_host, pane)] = job["target"]
                # The placeholder hides the reported row for this pane, but
                # that row's activity already describes the new session.
                reported = next(
                    (session for session in rows
                     if (session.get("hostname") or DEFAULT_AGENT_HOSTNAME) == job_host
                     and session.get("tmux_pane") == pane
                     and session["runtime"] == row["runtime"] and "activity" in session),
                    None,
                )
                rows = [
                    session for session in rows
                    if (session.get("hostname") or DEFAULT_AGENT_HOSTNAME) != job_host
                    or (session.get("tmux_pane") != pane and not (
                        row.get("session_id") and session.get("session_id") == row["session_id"]
                        and session["runtime"] == row["runtime"]
                    ))
                ]
                rows.append({**row, "activity": reported["activity"]} if reported else dict(row))
            return {**report, "sessions": rows}, targets

        def _queue_session_launch(self) -> None:
            try:
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Expected application/json")
                payload = self._read_agent_json()
                job_id, action, runtime = (payload.get(key) for key in ("id", "action", "runtime"))
                requested_host = normalize_agent_hostname(payload.get("hostname"), default=None)
                if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
                    raise ValueError("Invalid launch ID")
                if action != "delete_recent_many" and runtime not in SESSION_RUNTIMES:
                    raise ValueError("Unknown agent")
                if action == "delete_recent_many":
                    sessions = payload.get("sessions")
                    if not isinstance(sessions, list) or not 0 < len(sessions) <= 50:
                        raise ValueError("Invalid session list")
                    targets = []
                    for item in sessions:
                        if (not isinstance(item, dict) or item.get("runtime") not in SESSION_RUNTIMES
                                or not isinstance(item.get("session_id"), str)
                                or not re.fullmatch(SESSION_ID_PATTERN, item["session_id"])):
                            raise ValueError("Invalid session ID")
                        target = {"runtime": item["runtime"], "session_id": item["session_id"]}
                        if target not in targets:
                            targets.append(target)
                    data = {"sessions": targets}
                elif action in ("resume", "close", "delete_recent"):
                    identifier = payload.get("session_id")
                    if not isinstance(identifier, str) or not re.fullmatch(SESSION_ID_PATTERN, identifier):
                        raise ValueError("Invalid session ID")
                    data = {"session_id": identifier}
                    if action == "resume" and payload.get("prompt") not in (None, ""):
                        # A closed session's open view reopens it with the message typed into it.
                        prompt = payload["prompt"]
                        if not isinstance(prompt, str) or len(prompt) > 8000 or "\0" in prompt:
                            raise ValueError("Invalid initial prompt")
                        prompt.encode("utf-8")
                        data["prompt"] = prompt
                    if action == "close":
                        pane = payload.get("pane")
                        if not isinstance(pane, str) or not re.fullmatch(TMUX_PANE_PATTERN,pane):
                            raise ValueError("Invalid tmux pane")
                        data["pane"] = pane
                elif action == "start":
                    directory = "~"
                    prompt = payload.get("prompt")
                    if not isinstance(prompt, str) or len(prompt) > 8000 or "\0" in prompt:
                        raise ValueError("Invalid initial prompt")
                    prompt.encode("utf-8")
                    data = {"directory": directory, "prompt": prompt}
                    model = payload.get("model")
                    if model is not None:
                        if (runtime, model) not in {preset[1:] for preset in hub.agent_presets().values()}:
                            raise ValueError("Unknown session model")
                        data["model"] = model
                    metadata = validate_session_metadata(payload.get("metadata"))
                    if metadata:
                        data["metadata"] = metadata
                else:
                    raise ValueError("Unknown launch action")
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            request = {"id": job_id, "action": action, **data}
            if action != "delete_recent_many":
                request["runtime"] = runtime
            fingerprint = sha256(json.dumps({**request, "hostname": requested_host}, sort_keys=True).encode()).digest()
            with launch_condition:
                expire_launches()
                previous = launch_jobs.get(job_id)
                if previous:
                    if previous["fingerprint"] == fingerprint:
                        status, result = HTTPStatus.ACCEPTED, {"id": job_id}
                    else:
                        status, result = HTTPStatus.CONFLICT, {"error": "This launch ID is already in use."}
                else:
                    now = time.monotonic()
                    report, _ = self._sessions_with_launches_locked()
                    rows = report["sessions"]
                    host_times = usage_cache.host_reported_at()
                    matched_row = None
                    target_host = requested_host
                    if action == "start":
                        if target_host is None:
                            project_name = data.get("metadata", {}).get("project")
                            target_host = hub.projects.hostname_for_project_name(project_name) or usage_cache.default_hostname()
                    elif action in ("resume", "delete_recent"):
                        matched_row = next(
                            (row for row in rows
                             if (target_host is None or (row.get("hostname") or DEFAULT_AGENT_HOSTNAME) == target_host)
                             and row["runtime"] == runtime and row.get("session_id") == identifier
                             and (action == "resume" or not row.get("tmux_pane") and row["status"] != "Archived")),
                            None,
                        )
                        if matched_row is not None:
                            target_host = matched_row.get("hostname") or DEFAULT_AGENT_HOSTNAME
                    elif action == "close":
                        matched_row = next(
                            (row for row in rows
                             if (target_host is None or (row.get("hostname") or DEFAULT_AGENT_HOSTNAME) == target_host)
                             and row["runtime"] == runtime and row.get("session_id") == identifier
                             and row.get("tmux_pane") == pane),
                            None,
                        )
                        if matched_row is not None:
                            target_host = matched_row.get("hostname") or DEFAULT_AGENT_HOSTNAME
                    elif action == "delete_recent_many":
                        # Skip sessions that are already gone; delete the rest.
                        matched_targets = []
                        for target in data["sessions"]:
                            row = next(
                                (r for r in rows
                                 if (target_host is None or (r.get("hostname") or DEFAULT_AGENT_HOSTNAME) == target_host)
                                 and r["runtime"] == target["runtime"] and r.get("session_id") == target["session_id"]
                                 and not r.get("tmux_pane") and r["status"] != "Archived"),
                                None,
                            )
                            if row is not None:
                                if target_host is None:
                                    target_host = row.get("hostname") or DEFAULT_AGENT_HOSTNAME
                                if (row.get("hostname") or DEFAULT_AGENT_HOSTNAME) == target_host:
                                    matched_targets.append(target)
                        request["sessions"] = matched_targets
                    target_host = target_host or usage_cache.default_hostname()
                    action_key = (
                        (target_host, action, runtime, data["session_id"])
                        if action not in ("start", "delete_recent_many") else None
                    )
                    duplicate = next((key for key, job in launch_jobs.items() if action_key
                                      and job["action_key"] == action_key and now < job["deadline"]
                                      and (action != "close" or job["state"] != "finished")
                                      and "error" not in job.get("result", {})), None)
                    host_reported = host_times.get(target_host, 0)
                    if duplicate:
                        status, result = HTTPStatus.ACCEPTED, {"id": duplicate}
                    elif not host_reported or time.time() - host_reported >= 120:
                        status, result = HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Waiting for a fresh session report."}
                    elif action == "delete_recent_many" and not request["sessions"]:
                        status, result = HTTPStatus.NOT_FOUND, {"error": "These sessions are no longer in the list."}
                    elif action in ("resume", "delete_recent") and matched_row is None:
                        status, result = HTTPStatus.NOT_FOUND, {"error": "This session is no longer in the list."}
                    elif action == "close" and matched_row is None:
                        status, result = HTTPStatus.NOT_FOUND, {"error": "This session is no longer in the selected pane."}
                    elif sum(job["state"] != "finished" for job in launch_jobs.values()) >= 8:
                        status, result = HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Too many launches are pending."}
                    else:
                        launch_jobs[job_id] = {"request": request, "fingerprint": fingerprint,
                                               "hostname": target_host,
                                               "action_key": action_key, "action": action, "state": "pending",
                                               "deadline": now + 45, "expires": now + 600}
                        if action in ("resume", "close"):
                            launch_jobs[job_id]["session"] = matched_row
                        elif action == "delete_recent_many":
                            launch_jobs[job_id]["sessions"] = list(request["sessions"])
                        elif action == "start":
                            meta = data.get("metadata", {})
                            launch_jobs[job_id]["session"] = {
                                "runtime": runtime, "cwd": directory, "status": "",
                                "hostname": target_host,
                                "name": session_metadata_title(meta) or " ".join(prompt.split())[:240] or "New session",
                                "metadata": meta,
                            }
                        launch_condition.notify_all()
                        status, result = HTTPStatus.ACCEPTED, {"id": job_id}
            self._send_json(status, result)

        def _agent_session_launch(self) -> None:
            try:
                payload = self._read_agent_json()
                agent_host = normalize_agent_hostname(payload.get("hostname"))
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            with launch_condition:
                if "id" not in payload:
                    def pending_job():
                        expire_launches()
                        return next((job for job in launch_jobs.values() if job["state"] == "pending"
                                     and job.get("hostname", DEFAULT_AGENT_HOSTNAME) == agent_host
                                     and (job["action"] != "close" or payload.get("accept_close") is True)
                                     and (job["action"] != "delete_recent"
                                          or payload.get("accept_delete_recent") is True)
                                     and (job["action"] != "delete_recent_many"
                                          or payload.get("accept_delete_recent_many") is True)), None)

                    job = launch_condition.wait_for(pending_job, timeout=20)
                    if job:
                        job["state"] = "claimed"
                    status, result = HTTPStatus.OK, {"job": job.pop("request") if job else None}
                else:
                    expire_launches()
                    job_id = payload["id"]
                    job = launch_jobs.get(job_id) if isinstance(job_id, str) else None
                    if job and job.get("hostname", DEFAULT_AGENT_HOSTNAME) != agent_host:
                        job = None
                    pane, error = payload.get("pane"), payload.get("error")
                    target = payload.get("target")
                    if job and job.get("launched_session") and "session" in payload:
                        row = payload["session"]
                        launched = job["launched_session"]
                        if (job["action"] == "start" and isinstance(row, dict)
                                and row.get("runtime") == launched["runtime"]
                                and row.get("tmux_pane") == launched["tmux_pane"]
                                and isinstance(identifier := row.get("session_id"), str)
                                and re.fullmatch(SESSION_ID_PATTERN, identifier)
                                and isinstance(name := row.get("name"), str) and len(name) <= 240):
                            launched.update(
                                session_id=identifier,
                                name=session_metadata_title(launched.get("metadata")) or name or launched["name"],
                            )
                            status, result = HTTPStatus.OK, {}
                        else:
                            status, result = HTTPStatus.BAD_REQUEST, {"error": "Invalid launched session metadata."}
                    elif not job or job["state"] != "claimed":
                        status, result = HTTPStatus.NOT_FOUND, {"error": "This launch is no longer pending."}
                    elif job["action"] == "close" and payload.get("closed") is True:
                        job.update(state="finished", result={"closed": True}, closed_at=time.time())
                        closed = job["session"]
                        for launch in launch_jobs.values():
                            row = launch.get("launched_session", {})
                            if (row.get("tmux_pane") == closed["tmux_pane"]
                                    and row.get("runtime") == closed["runtime"]
                                    and row.get("session_id") == closed["session_id"]):
                                launch.pop("launched_session")
                        status, result = HTTPStatus.OK, {}
                    elif job["action"] == "delete_recent_many" and isinstance(payload.get("removed"), list):
                        requested = job["sessions"]
                        removed = [target for target in requested if target in payload["removed"]]
                        job.update(state="finished",
                                   result={"removed": True, "failed": [t for t in requested if t not in removed]},
                                   removed_at=time.time(),
                                   removed_keys=[(t["runtime"], t["session_id"]) for t in removed])
                        status, result = HTTPStatus.OK, {}
                    elif job["action"] == "delete_recent" and payload.get("removed") is True:
                        job.update(state="finished", result={"removed": True}, removed_at=time.time())
                        status, result = HTTPStatus.OK, {}
                    elif (job["action"] in ("start", "resume") and isinstance(pane, str)
                          and re.fullmatch(TMUX_PANE_PATTERN,pane)
                          and (target is None or isinstance(target, str) and re.fullmatch(r"[0-9]+:%[0-9]+", target))):
                        job.update(state="finished", result={"pane": pane})
                        if target is not None:
                            job.update(target=target, visible_until=time.monotonic() + 120,
                                       launched_session={**job.pop("session"), "tmux_pane": pane,
                                                         "launch_id": job_id,
                                                         "updated_at": time.time()})
                        status, result = HTTPStatus.OK, {}
                    elif isinstance(error, str) and 0 < len(error) <= 500:
                        job.update(state="finished", result={"error": error})
                        status, result = HTTPStatus.OK, {}
                    else:
                        status, result = HTTPStatus.BAD_REQUEST, {"error": "Invalid launch result."}
            self._send_json(status, result)

        def _get_session_directories(self, raw_path: str, requested_host: Any = None) -> None:
            try:
                target_host = normalize_agent_hostname(requested_host, default=None) or usage_cache.default_hostname()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if (not isinstance(raw_path, str) or len(raw_path) > 4096
                    or any(char in raw_path for char in ("\0", "\r", "\n"))):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid directory path."})
                return
            host_reported = usage_cache.host_reported_at().get(target_host, 0)
            if not host_reported or time.time() - host_reported >= 120:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Waiting for a fresh session report."})
                return
            text = re.sub(r"/+", "/", raw_path.lstrip())
            if ".." in text.split("/"):
                self._send_json(HTTPStatus.OK, {"directories": []})
                return
            if text == "":
                self._send_json(HTTPStatus.OK, {"directories": ["~", "/tmp"]})
                return
            if text == "~":
                self._send_json(HTTPStatus.OK, {"directories": ["~"]})
                return
            if text in ("/", "/t", "/tm", "/tmp"):
                self._send_json(HTTPStatus.OK, {"directories": ["/tmp"]})
                return
            if not text.startswith(("~/", "/tmp/")):
                self._send_json(HTTPStatus.OK, {"directories": []})
                return
            parent = text[:-1] if text.endswith("/") else text.rpartition("/")[0]
            if not parent or "." in parent.split("/"):
                self._send_json(HTTPStatus.OK, {"directories": []})
                return
            dir_key = (target_host, text)
            with dir_condition:
                prune_dir_jobs()
                job = dir_jobs.get(dir_key)
                if job is None:
                    if len(dir_jobs) >= 16:
                        oldest = min(dir_jobs, key=lambda key: dir_jobs[key]["deadline"])
                        del dir_jobs[oldest]
                    job = {"id": uuid.uuid4().hex, "hostname": target_host, "path": text, "deadline": time.monotonic() + 5}
                    dir_jobs[dir_key] = job
                    dir_condition.notify_all()
                dir_condition.wait_for(lambda: "result" in job, timeout=4)
                result = job.get("result")
            self._send_json(
                HTTPStatus.OK if result and "directories" in result else HTTPStatus.SERVICE_UNAVAILABLE,
                result or {"error": "Waiting for directory suggestions from the agent."},
                headers={"Cache-Control": "no-store"},
            )

        def _post_session_directories(self) -> None:
            try:
                payload = self._read_agent_json()
                agent_host = normalize_agent_hostname(payload.get("hostname"))
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            with dir_condition:
                if "id" not in payload:
                    def next_job():
                        prune_dir_jobs()
                        return next((job for job in dir_jobs.values()
                                     if not job.get("claimed") and job.get("hostname") == agent_host), None)

                    job = dir_condition.wait_for(next_job, timeout=20)
                    claim = None
                    if job:
                        job["claimed"] = True
                        claim = {"id": job["id"], "path": job["path"]}
                    status, response = HTTPStatus.OK, {"job": claim}
                else:
                    prune_dir_jobs()
                    job = next((job for job in dir_jobs.values()
                                if job["id"] == payload["id"] and job.get("hostname") == agent_host), None)
                    directories = payload.get("directories")
                    if not job or not job.get("claimed") or "result" in job:
                        status, response = HTTPStatus.NOT_FOUND, {"error": "Directory lookup expired."}
                    elif payload.get("failed") is True:
                        job["result"] = {"error": "The agent could not list directories."}
                        status, response = HTTPStatus.OK, {}
                    elif (isinstance(directories, list) and len(directories) <= 100
                          and all(normalize_custom_directory(item) is not None for item in directories)):
                        job["result"] = {"directories": directories}
                        status, response = HTTPStatus.OK, {}
                    else:
                        status, response = HTTPStatus.BAD_REQUEST, {"error": "Invalid directory list."}
                    if status == HTTPStatus.OK:
                        job["deadline"] = time.monotonic() + 2
                        dir_condition.notify_all()
            self._send_json(status, response)

        def _get_tmux_preview(self, pane: str, requested_host: Any = None) -> None:
            report, targets = self._sessions_with_launches()
            try:
                target_host = self._resolve_pane_host(pane, report, requested_host)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if not target_host:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "This tmux session is no longer active."})
                return
            pane_key = (target_host, pane)
            with preview_condition:
                prune_previews()
                target = targets.get(pane_key)
                job = input_jobs.get(pane_key) or preview_jobs.get(pane_key)
                if target and job and job.get("target") != target:
                    job = None
                if job is None:
                    job = {"id": uuid.uuid4().hex, "hostname": target_host, "pane": pane, "deadline": time.monotonic() + 8}
                    if target:
                        job["target"] = target
                    preview_jobs[pane_key] = job
                    preview_condition.notify_all()
                preview_condition.wait_for(lambda: "result" in job, timeout=6)
                result = job.get("result")
            self._send_json(
                HTTPStatus.OK if result and "screen" in result else HTTPStatus.SERVICE_UNAVAILABLE,
                result or {"error": "Waiting for a terminal snapshot from the agent."},
                headers={"Cache-Control": "no-store"},
            )

        def _send_tmux_input(self) -> None:
            try:
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Expected application/json")
                payload = self._read_agent_json()
                pane, target = payload.get("pane"), payload.get("target")
                report, targets = self._sessions_with_launches()
                target_host = self._resolve_pane_host(pane, report, payload.get("hostname"))
                if not target_host:
                    raise ValueError("This tmux session is no longer active.")
                pane_key = (target_host, pane)
                if not isinstance(target, str) or not re.fullmatch(r"[0-9]+:%[0-9]+", target):
                    raise ValueError("Open the terminal preview before sending input.")
                if pane_key in targets and targets[pane_key] != target:
                    raise ValueError("The tmux pane has changed. Reopen the terminal preview.")
                if "key" in payload:
                    key = payload["key"]
                    if (key not in ("Escape", "Up", "Down", "Left", "Right", "BSpace", "TabOnly")
                            or "text" in payload):
                        raise ValueError("Unsupported terminal key.")
                    action = {"key": key}
                else:
                    text = payload.get("text")
                    if (not isinstance(text, str) or len(text) > 1024
                            or re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029]", text)):
                        raise ValueError("Enter up to 1024 characters of terminal input.")
                    text.encode("utf-8")
                    action = {"text": text}
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            with preview_condition:
                prune_previews()
                previous = input_jobs.get(pane_key)
                if previous and "result" not in previous:
                    status, result = HTTPStatus.CONFLICT, {"error": "Terminal input is already pending."}
                else:
                    job = {"id": uuid.uuid4().hex, "hostname": target_host, "pane": pane, "target": target, **action,
                           "deadline": time.monotonic() + 9}
                    input_jobs[pane_key] = job
                    preview_condition.notify_all()
                    preview_condition.wait_for(lambda: "result" in job, timeout=9)
                    result = job.get("result")
                    if result and "screen" in result:
                        status = HTTPStatus.OK
                    else:
                        status, result = HTTPStatus.SERVICE_UNAVAILABLE, {
                            "error": "Could not confirm input. Check the terminal before sending again.",
                        }
            self._send_json(status, result)

        def _post_tmux_preview(self) -> None:
            try:
                payload = self._read_agent_json()
                agent_host = normalize_agent_hostname(payload.get("hostname"))
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            with preview_condition:
                if "id" not in payload:
                    def next_job():
                        prune_previews()
                        pending = (input_jobs, preview_jobs) if payload.get("accept_input") is True else (preview_jobs,)
                        return next((job for jobs in pending for job in jobs.values()
                                     if not job.get("claimed")
                                     and job.get("hostname") == agent_host
                                     and ("\n" not in job.get("text", "") or payload.get("accept_multiline") is True)
                                     and ("key" not in job or payload.get(
                                         {"Escape": "accept_escape", "BSpace": "accept_backspace",
                                          "TabOnly": "accept_tab_only",
                                          }.get(job["key"], "accept_arrows"),
                                     ) is True)), None)

                    job = preview_condition.wait_for(next_job, timeout=20)
                    claim = None
                    if job:
                        job["claimed"] = True
                        claim = {key: job[key] for key in ("id", "pane", "target", "text", "key")
                                 if key in job}
                    status, response = HTTPStatus.OK, {"job": claim}
                else:
                    prune_previews()
                    job = next((job for jobs in (input_jobs, preview_jobs) for job in jobs.values()
                                if job["id"] == payload["id"] and job.get("hostname") == agent_host), None)
                    cols, rows, screen, target = (payload.get(key) for key in ("cols", "rows", "screen", "target"))
                    if not job or not job.get("claimed") or "result" in job:
                        status, response = HTTPStatus.NOT_FOUND, {"error": "Terminal preview expired."}
                    elif payload.get("failed") is True:
                        job["result"] = {"error": "The agent could not capture this pane."}
                        status, response = HTTPStatus.OK, {}
                    elif (type(cols) is int and type(rows) is int and isinstance(screen, str)
                          and 1 <= cols <= 1000 and 1 <= rows <= 1000 and cols * rows <= 100000
                          and (target is None or isinstance(target, str) and re.fullmatch(r"[0-9]+:%[0-9]+", target))
                          and ("target" not in job or target == job["target"])):
                        job["result"] = {"cols": cols, "rows": rows, "screen": screen}
                        if target is not None:
                            job["result"]["target"] = target
                        if payload.get("can_escape") is True:
                            job["result"]["can_escape"] = True
                        if payload.get("can_send_arrows") is True:
                            job["result"]["can_send_arrows"] = True
                        if payload.get("can_backspace") is True:
                            job["result"]["can_backspace"] = True
                        if payload.get("can_tab_only") is True:
                            job["result"]["can_tab_only"] = True
                        if payload.get("can_multiline") is True:
                            job["result"]["can_multiline"] = True
                        status, response = HTTPStatus.OK, {}
                    else:
                        status, response = HTTPStatus.BAD_REQUEST, {"error": "Invalid terminal snapshot."}
                    if status == HTTPStatus.OK:
                        job["deadline"] = time.monotonic() + 2
                        preview_condition.notify_all()
            self._send_json(status, response)

        def _check_guest_access(self, path: str) -> bool:
            is_aap_path = path == "/api/aap" or path.startswith("/api/aap/")
            if not getattr(self.server, "guest_only", False):
                if not is_aap_path:
                    return True
                expected_token = os.environ.get("YOLODESK_AAP_BEARER_TOKEN", "")
                if not expected_token:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "AAP authentication is not configured"})
                    return False
                auth_parts = self.headers.get("Authorization", "").split(None, 1)
                token = auth_parts[1].strip() if len(auth_parts) == 2 and auth_parts[0].lower() == "bearer" else ""
                if not token or not hmac.compare_digest(token.encode("utf-8"), expected_token.encode("utf-8")):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                    return False
                return True
            if not (is_aap_path or path.startswith("/api/agent/v1/")):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
                return False
            if is_aap_path and vm_manager is not None:
                auth = self.headers.get("Authorization", "")
                token = auth[7:].strip() if auth.startswith("Bearer ") else ""
                if not vm_manager.valid_internal_token(token):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                    return False
            return True

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            if not self._check_guest_access(path):
                return

            launch = re.fullmatch(r"/api/ui/sessions/launch/([0-9a-f]{32})", path)
            if launch:
                with launch_condition:
                    expire_launches()
                    job = launch_jobs.get(launch[1])
                    result = {"state": job["state"], **job.get("result", {})} if job else {"error": "Launch not found."}
                self._send_json(HTTPStatus.OK if job else HTTPStatus.NOT_FOUND, result)
                return

            if path in xterm_assets:
                filename, content_type = xterm_assets[path]
                try:
                    body = (xterm_dir / filename).read_bytes()
                except OSError:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "private, max-age=86400")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/ui/sessions/preview":
                self._get_tmux_preview(qs.get("pane", [""])[0], qs.get("hostname", [None])[0])
                return

            if path == "/api/ui/sessions/directories":
                self._get_session_directories(qs.get("path", [""])[0], qs.get("hostname", [None])[0])
                return

            if (path in ("/", "/rules", "/history", "/ai-usage", "/sessions", "/projects", "/vm", "/setup")
                    or re.fullmatch(rf"/sessions/(?:{'|'.join(SESSION_RUNTIMES)})/{SESSION_ID_PATTERN}", path)):
                body = render_ui_html(hub.agent_presets()).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/mobile/notification":
                self._send_json(HTTPStatus.OK, mobile_notifications(hub.ui_state()))
                return

            if path == "/api/status":
                self._send_json(HTTPStatus.OK, {"status": "OK"})
                return

            if path == "/download/yolodesk.apk":
                try:
                    body = APK_PATH.read_bytes()
                except FileNotFoundError:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                except OSError:
                    self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Disposition", 'attachment; filename="yolodesk.apk"')
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/ui/state":
                self._send_json(HTTPStatus.OK, hub.ui_state())
                return

            if path == "/api/ui/projects":
                self._send_json(HTTPStatus.OK, {"projects": hub.projects.list_projects()})
                return

            if path == "/api/ui/openrouter":
                self._send_json(HTTPStatus.OK, {
                    "presets": [{"name": name, "model": model} for name, model in hub.openrouter.presets().items()],
                    "weekly_budget_usd": hub.openrouter.weekly_budget(),
                    "models": usage_cache.openrouter_models(),
                })
                return

            if path == "/api/ui/hosts":
                self._send_json(HTTPStatus.OK, {
                    "hosts": usage_cache.known_hosts(),
                    "active": usage_cache.active_hosts(),
                    "measured": usage_cache.measured_hosts(),
                    "default": usage_cache.default_hostname(),
                    # The host GitHub repositories can be cloned on.
                    "vm": vm_manager.get().hostname if vm_manager is not None else None,
                })
                return

            if path == "/api/ui/vm":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                vm_name = qs.get("name", ["default"])[0]
                try:
                    self._send_json(HTTPStatus.OK, vm_manager.get(vm_name).status())
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/auth":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                vm_name = qs.get("name", ["default"])[0]
                try:
                    self._send_json(HTTPStatus.OK, vm_manager.get(vm_name).auth_status())
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/repos":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                vm_name = qs.get("name", ["default"])[0]
                try:
                    self._send_json(HTTPStatus.OK, vm_manager.get(vm_name).repos_status())
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/repos/github":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                vm_name = qs.get("name", ["default"])[0]
                try:
                    self._send_json(HTTPStatus.OK, {"repos": vm_manager.get(vm_name).list_github_repos()})
                except (ValueError, subprocess.SubprocessError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/login/status":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                vm_name = qs.get("name", ["default"])[0]
                try:
                    self._send_json(HTTPStatus.OK, vm_manager.get(vm_name).login_status())
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/terminal":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                ws_key = self.headers.get("Sec-WebSocket-Key", "").strip()
                if self.headers.get("Upgrade", "").lower() != "websocket" or not ws_key:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected WebSocket upgrade."})
                    return
                vm_name = qs.get("name", ["default"])[0]
                mode = qs.get("mode", ["shell"])[0]
                try:
                    cols = max(20, min(300, int(qs.get("cols", ["100"])[0])))
                    rows = max(5, min(120, int(qs.get("rows", ["30"])[0])))
                    cmd = vm_manager.get(vm_name).ssh_pty_command(mode)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                accept = base64.b64encode(sha1((ws_key + _WS_MAGIC).encode("ascii")).digest()).decode("ascii")
                response = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n"
                    "\r\n"
                ).encode("ascii")
                self.wfile.write(response)
                self.wfile.flush()
                self.close_connection = True
                _bridge_websocket_pty(self.connection, cmd, cols=cols, rows=rows)
                return

            if path == "/api/ui/usage":
                self._send_json(HTTPStatus.OK, usage_cache.snapshot())
                return

            if path == "/api/ui/sessions":
                report, _ = self._sessions_with_launches()
                self._send_json(HTTPStatus.OK, report)
                return

            share_match = re.fullmatch(r"/api/ui/sessions/share/([0-9a-f]{32})", path)
            if share_match:
                with share_condition:
                    expire_share()
                    result = share_job.get("result", {}) if share_match[1] == share_job.get("id") else None
                self._send_json(
                    HTTPStatus.OK if result is not None else HTTPStatus.NOT_FOUND,
                    result if result is not None else {"error": "Terminal share expired."},
                )
                return

            if path == "/api/ui/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = hub.subscribe()
                try:
                    self.wfile.write(b"data: connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=15.0)
                            self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    hub.unsubscribe(q)
                return

            if path.startswith("/api/aap/v1/requests/"):
                req_id = path[len("/api/aap/v1/requests/") :].strip("/")
                # AAP sends a Duration ("30s"); bare seconds ("25") still work.
                wait_sec = parse_timeout_seconds(qs["wait"][0], default=0.0) if "wait" in qs else 0.0
                record = hub.get_request(req_id, wait_sec=wait_sec)
                if record is None:
                    self._aap_error(HTTPStatus.NOT_FOUND, "request_not_found", AAP_ERROR_MESSAGES["request_not_found"])
                else:
                    self._send_json(HTTPStatus.OK, aap_view(record))
                return

            if path.startswith("/api/aap/"):
                self._aap_error(HTTPStatus.NOT_FOUND, "not_found", "No such AAP endpoint.")
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def _aap_hub_result(self, record: dict[str, Any] | None, status: int, error: str | None) -> None:
            if error is not None:
                self._aap_error(status, error, AAP_ERROR_MESSAGES.get(error, error))
            else:
                self._send_json(status, aap_view(record))

        def _aap_idempotency_key(self) -> str | None:
            idem = self.headers.get("Idempotency-Key", "").strip()
            if not idem:
                self._aap_error(
                    HTTPStatus.BAD_REQUEST, "missing_idempotency_key",
                    "The Idempotency-Key header is required.", param="Idempotency-Key",
                )
                return None
            return idem

        def _aap_read_json(self) -> dict[str, Any] | None:
            try:
                return self._read_json()
            except (ValueError, json.JSONDecodeError):
                self._aap_error(HTTPStatus.BAD_REQUEST, "invalid_json", "The request body must be a JSON object.")
                return None

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not self._check_guest_access(path):
                return

            if path == "/api/ui/vm/repos/sync":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    vm.start_repo_sync()
                    self._send_json(HTTPStatus.ACCEPTED, vm.repos_status())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/repos/add":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    vm.add_repos(payload.get("repos"))
                    vm.start_repo_sync()
                    self._send_json(HTTPStatus.OK, vm.repos_status())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/repos/create":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    created = vm.create_repo(payload.get("repo"))
                    vm.start_repo_sync()
                    self._send_json(HTTPStatus.OK, {**vm.repos_status(), "created": created})
                except (ValueError, json.JSONDecodeError, subprocess.SubprocessError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path in ("/api/ui/vm/login/start", "/api/ui/vm/login/submit", "/api/ui/vm/login/cancel"):
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    if path == "/api/ui/vm/login/start":
                        self._send_json(HTTPStatus.ACCEPTED, vm.start_login(str(payload.get("provider") or "")))
                    elif path == "/api/ui/vm/login/submit":
                        self._send_json(HTTPStatus.OK, vm.submit_login(str(payload.get("value") or "")))
                    else:
                        self._send_json(HTTPStatus.OK, vm.cancel_login())
                except OSError as exc:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/oauth-callback":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    self._send_json(HTTPStatus.OK, vm.forward_localhost_callback(payload.get("url", "")))
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/vm/onboarding":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    vm.set_onboarding_state(payload.get("state"))
                    self._send_json(HTTPStatus.OK, vm.status())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path in ("/api/ui/vm/build", "/api/ui/vm/start", "/api/ui/vm/stop",
                        "/api/ui/vm/restart", "/api/ui/vm/reset-system", "/api/ui/vm/reset-data"):
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    action = path.rsplit("/", 1)[-1]
                    if action == "build":
                        start_after_build = payload.get("start_after_build") is True
                        if start_after_build:
                            vm.build_base(
                                ram_gb=payload.get("ram_gb"),
                                install_agents=payload.get("install_agents"),
                                start_after_build=True,
                            )
                        elif "ram_gb" in payload or "install_agents" in payload:
                            vm.build_base(
                                ram_gb=payload.get("ram_gb"),
                                install_agents=payload.get("install_agents"),
                            )
                        else:
                            vm.build_base()
                    elif action == "start":
                        if "ram_gb" in payload or "install_agents" in payload:
                            vm.start(
                                ram_gb=payload.get("ram_gb"),
                                install_agents=payload.get("install_agents"),
                            )
                        else:
                            vm.start()
                    elif action == "stop":
                        threading.Thread(target=vm.stop, daemon=True).start()
                    elif action == "restart":
                        threading.Thread(target=vm.restart, daemon=True).start()
                    elif action == "reset-system":
                        threading.Thread(target=vm.reset_system, daemon=True).start()
                    elif action == "reset-data":
                        threading.Thread(target=vm.reset_data, daemon=True).start()
                    self._send_json(HTTPStatus.ACCEPTED, vm.status())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/sessions/launch":
                self._queue_session_launch()
                return

            if path == "/api/agent/v1/sessions/launch":
                self._agent_session_launch()
                return

            if path == "/api/agent/v1/sessions/directories":
                self._post_session_directories()
                return

            if path == "/api/agent/v1/tmux/preview":
                self._post_tmux_preview()
                return

            if path == "/api/ui/sessions/input":
                self._send_tmux_input()
                return

            if path == "/api/ui/sessions/share":
                try:
                    if self.headers.get_content_type() != "application/json":
                        raise ValueError("Expected application/json")
                    payload = self._read_agent_json()
                    pane = payload.get("pane")
                    report, targets = self._sessions_with_launches()
                    target_host = self._resolve_pane_host(pane, report, payload.get("hostname"))
                    if not target_host:
                        raise ValueError("This tmux session is no longer active.")
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                with share_condition:
                    expire_share()
                    target = targets.get((target_host, pane))
                    if (share_job.get("hostname") == target_host and share_job.get("pane") == pane
                            and share_job.get("target") == target
                            and not share_job.get("result", {}).get("error")):
                        job_id = share_job["id"]
                    else:
                        job_id = uuid.uuid4().hex
                        share_job.clear()
                        share_job.update(id=job_id, hostname=target_host, pane=pane, state="pending",
                                         deadline=time.monotonic() + 75)
                        if target:
                            share_job["target"] = target
                        share_condition.notify_all()
                self._send_json(HTTPStatus.ACCEPTED, {"id": job_id})
                return

            if path == "/api/agent/v1/tmux":
                try:
                    payload = self._read_agent_json()
                    agent_host = normalize_agent_hostname(payload.get("hostname"))
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                with share_condition:
                    expire_share()
                    if "id" not in payload:
                        share_condition.wait_for(
                            lambda: share_job.get("state") == "pending" and share_job.get("hostname") == agent_host,
                            timeout=20,
                        )
                        expire_share()
                        job = None
                        if share_job.get("state") == "pending" and share_job.get("hostname") == agent_host:
                            share_job["state"] = "claimed"
                            job = {key: share_job[key] for key in ("id", "pane", "target") if key in share_job}
                        status, response = HTTPStatus.OK, {"job": job}
                    elif payload.get("check") is True:
                        status, response = HTTPStatus.OK, {
                            "keep": payload["id"] == share_job.get("id") and share_job.get("hostname") == agent_host,
                        }
                    elif (payload["id"] != share_job.get("id")
                          or share_job.get("hostname") != agent_host
                          or share_job.get("state") == "pending"):
                        if payload.get("closed") is True:
                            status, response = HTTPStatus.OK, {}
                        else:
                            status, response = HTTPStatus.NOT_FOUND, {"error": "Terminal share expired."}
                    else:
                        url = payload.get("url")
                        if payload.get("closed") is True or payload.get("failed") is True:
                            message = "Terminal share closed." if payload.get("closed") else "The agent could not start the terminal."
                            share_job.update(state="finished", result={"error": message}, deadline=time.monotonic() + 75)
                            status, response = HTTPStatus.OK, {}
                        elif (share_job["state"] == "claimed" and isinstance(url, str)
                              and re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com/[A-Za-z0-9_-]{32}/?", url)):
                            share_job.update(state="active", result={"url": url},
                                             deadline=time.monotonic() + 600)
                            status, response = HTTPStatus.OK, {}
                        else:
                            status, response = HTTPStatus.BAD_REQUEST, {"error": "Invalid terminal share result."}
                self._send_json(status, response)
                return

            if path.startswith("/api/agent/v1/scripts/"):
                try:
                    payload = self._read_agent_json(1024)  # JSON may escape every character
                    if path.endswith("/scripts/put"):
                        self._send_json(HTTPStatus.OK, hub.submit_script(
                            payload.get("code"), payload.get("cwd"), payload.get("path"),
                            normalize_agent_hostname(payload.get("hostname"), default=None),
                        ))
                        return
                    if path.endswith("/scripts/status"):
                        self._send_json(HTTPStatus.OK, hub.script_status(
                            payload.get("id"), payload.get("cwd"), payload.get("wait"),
                        ))
                        return
                    code = hub.fetch_script(payload.get("id")) if path.endswith("/scripts/get") else None
                except (ValueError, RecursionError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if code is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "the script is not accepted, or has expired"})
                else:
                    self._send_json(HTTPStatus.OK, {"code": code})
                return

            if path == "/api/agent/v1/jobs/claim":
                try:
                    payload = self._read_json()
                    agent_host = normalize_agent_hostname(payload.get("hostname"))
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                try:
                    job = hub.claim_review_job(hostname=agent_host)
                except OSError:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "review_queue_unavailable"})
                else:
                    self._send_json(HTTPStatus.OK, {"job": job})
                return

            if path == "/api/aap/v1/requests":
                idem = self._aap_idempotency_key()
                if idem is None:
                    return
                payload = self._aap_read_json()
                if payload is None:
                    return
                if not payload.get("tool"):
                    self._aap_error(HTTPStatus.BAD_REQUEST, "missing_tool", "The tool field is required.", param="tool")
                    return
                if getattr(self.server, "guest_only", False) and vm_manager is not None:
                    auth = self.headers.get("Authorization", "")
                    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
                    source_host = vm_manager.hostname_for_internal_token(token)
                    if source_host:
                        ctx = dict(payload.get("context") or {}) if isinstance(payload.get("context"), dict) else {}
                        ctx["source_host"] = source_host
                        payload = {**payload, "context": ctx}
                try:
                    record, status = hub.create_request(payload, idem)
                except ValueError as exc:
                    if str(exc) == "idempotency_conflict":
                        self._aap_error(
                            HTTPStatus.CONFLICT, "idempotency_conflict",
                            AAP_ERROR_MESSAGES["idempotency_conflict"],
                        )
                        return
                    self._aap_error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
                    return
                self._send_json(status, aap_view(record))
                return

            if path.startswith("/api/aap/v1/requests/") and path.endswith("/consume"):
                req_id = path[len("/api/aap/v1/requests/") : -len("/consume")].strip("/")
                idem = self._aap_idempotency_key()
                if idem is None:
                    return
                self._aap_hub_result(*hub.consume_request(req_id, idem))
                return

            if path.startswith("/api/aap/v1/requests/") and path.endswith("/outcome"):
                req_id = path[len("/api/aap/v1/requests/") : -len("/outcome")].strip("/")
                payload = self._aap_read_json()
                if payload is None:
                    return
                self._aap_hub_result(*hub.report_outcome(req_id, payload))
                return

            if path.startswith("/api/aap/"):
                self._aap_error(HTTPStatus.NOT_FOUND, "not_found", "No such AAP endpoint.")
                return

            if path.startswith("/api/ui/requests/") and path.endswith("/review"):
                req_id = path[len("/api/ui/requests/") : -len("/review")].strip("/")
                try:
                    payload = self._read_json()
                    record = hub.review_request(
                        req_id=req_id,
                        sub_index=payload.get("sub_index"),
                    )
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if record is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "request_not_found"})
                else:
                    self._send_json(HTTPStatus.OK, record)
                return

            if path.startswith("/api/ui/requests/") and path.endswith("/decision"):
                req_id = path[len("/api/ui/requests/") : -len("/decision")].strip("/")
                try:
                    payload = self._read_json()
                    record = hub.decide_request(
                        req_id=req_id,
                        decision_status=str(payload.get("decision") or ""),
                        reason=str(payload.get("reason") or ""),
                        allow_always=payload.get("allow_always"),
                        prefix=str(payload.get("prefix") or ""),
                        sub_index=payload.get("sub_index"),
                        lazy=bool(payload.get("lazy")),
                    )
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if record is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "request_not_found"})
                else:
                    self._send_json(HTTPStatus.OK, record)
                return

            if path == "/api/ui/rules":
                try:
                    payload = self._read_json()
                    rule = hub.rules.add_rule(Rule.from_dict(payload))
                    self._send_json(HTTPStatus.CREATED, rule.to_dict())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/openrouter/presets":
                try:
                    payload = self._read_json()
                    name = hub.openrouter.save_preset(
                        payload.get("name"), payload.get("model"), payload.get("previous"))
                    hub._notify_ui()
                    self._send_json(HTTPStatus.OK, {"name": name})
                except (ValueError, TypeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ui/projects":
                try:
                    payload = self._read_json()
                    project = hub.projects.add_project(
                        name=payload.get("name"),
                        directories=payload.get("directories"),
                        color=payload.get("color"),
                        hostname=payload.get("hostname"),
                    )
                    hub._notify_ui()
                    self._send_json(HTTPStatus.CREATED, project.to_dict())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_PUT(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if not self._check_guest_access(path):
                return
            if path == "/api/ui/openrouter/budget":
                try:
                    hub.openrouter.set_weekly_budget(self._read_json().get("weekly_budget_usd"))
                    self._send_json(HTTPStatus.OK, {"weekly_budget_usd": hub.openrouter.weekly_budget()})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if path == "/api/ui/vm/openrouter-key":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm_manager.get(str(payload.get("name") or "default")).set_openrouter_key(payload.get("key"))
                    self._send_json(HTTPStatus.OK, {"ok": True})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if path == "/api/ui/vm/repos":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    vm.save_repos(payload.get("repos"))
                    vm.start_repo_sync()
                    self._send_json(HTTPStatus.OK, vm.repos_status())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if path == "/api/ui/vm/autostart":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    vm.set_autostart(bool(payload.get("autostart")))
                    self._send_json(HTTPStatus.OK, vm.status())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if path == "/api/ui/vm/git":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    saved = vm.save_git_config(payload.get("git_name", ""), payload.get("git_email", ""))
                    self._send_json(HTTPStatus.OK, {"git": saved})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if path == "/api/ui/vm/config":
                if vm_manager is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "VM manager unavailable."})
                    return
                try:
                    payload = self._read_json()
                    vm = vm_manager.get(str(payload.get("name") or "default"))
                    raw_toml = payload.get("config_toml")
                    if not isinstance(raw_toml, str):
                        raise ValueError("config_toml must be a string")
                    vm.save_config_toml(raw_toml)
                    self._send_json(HTTPStatus.OK, vm.status())
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if path == "/api/agent/v1/report":
                try:
                    usage_cache.ingest_report(self._read_agent_json())
                except (ValueError, RecursionError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except OSError:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "report_ingest_failed"})
                else:
                    self._send_json(HTTPStatus.OK, {"status": "OK"})
                return

            result_path = re.fullmatch(r"/api/agent/v1/jobs/([0-9a-f]{32})/result", path)
            if result_path:
                try:
                    status = hub.submit_review_result(result_path[1], self._read_agent_json())
                except (ValueError, RecursionError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except OSError:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "review_queue_unavailable"})
                else:
                    self._send_json(status, {"status": status.phrase})
                return

            if path.startswith("/api/ui/rules/"):
                rule_id = path[len("/api/ui/rules/") :].strip("/")
                try:
                    payload = self._read_json()
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                updated = hub.rules.update_rule(
                    rule_id=rule_id,
                    action=payload.get("action"),
                    prefix=payload.get("prefix"),
                    arguments=payload.get("arguments"),
                    mode=payload.get("mode"),
                    reason=payload.get("reason"),
                )
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "rule_not_found"})
                else:
                    self._send_json(HTTPStatus.OK, updated.to_dict())
                return
            if path.startswith("/api/ui/projects/"):
                project_id = path[len("/api/ui/projects/") :].strip("/")
                try:
                    payload = self._read_json()
                    updated = hub.projects.update_project(
                        project_id=project_id,
                        name=payload.get("name"),
                        directories=payload.get("directories"),
                        color=payload["color"] if "color" in payload else _UNSET,
                        hostname=payload["hostname"] if "hostname" in payload else _UNSET,
                    )
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "project_not_found"})
                else:
                    hub._notify_ui()
                    self._send_json(HTTPStatus.OK, updated.to_dict())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_DELETE(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if not self._check_guest_access(path):
                return
            if path.startswith("/api/aap/v1/requests/"):
                req_id = path[len("/api/aap/v1/requests/") :].strip("/")
                record = hub.cancel_request(req_id)
                if record is None:
                    self._aap_error(HTTPStatus.NOT_FOUND, "request_not_found", AAP_ERROR_MESSAGES["request_not_found"])
                elif record["status"] != "cancelled":
                    self._aap_error(HTTPStatus.CONFLICT, "already_terminal", AAP_ERROR_MESSAGES["already_terminal"])
                else:
                    self._send_json(HTTPStatus.OK, aap_view(record))
                return

            if path.startswith("/api/aap/"):
                self._aap_error(HTTPStatus.NOT_FOUND, "not_found", "No such AAP endpoint.")
                return

            if path.startswith("/api/ui/rules/"):
                rule_id = path[len("/api/ui/rules/") :].strip("/")
                if hub.rules.delete_rule(rule_id):
                    self._send_json(HTTPStatus.OK, {"deleted": rule_id})
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "rule_not_found"})
                return

            if path.startswith("/api/ui/scripts/"):
                script_id = path[len("/api/ui/scripts/") :]
                if hub.revoke_script(script_id):
                    self._send_json(HTTPStatus.OK, {"deleted": script_id})
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "script_not_found"})
                return

            if path.startswith("/api/ui/openrouter/presets/"):
                name = urllib.parse.unquote(path[len("/api/ui/openrouter/presets/") :])
                if hub.openrouter.delete_preset(name):
                    hub._notify_ui()
                    self._send_json(HTTPStatus.OK, {"deleted": name})
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "preset_not_found"})
                return

            if path.startswith("/api/ui/projects/"):
                project_id = path[len("/api/ui/projects/") :].strip("/")
                if hub.projects.delete_project(project_id):
                    hub._notify_ui()
                    self._send_json(HTTPStatus.OK, {"deleted": project_id})
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "project_not_found"})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    return AAPHandler


def serve(host: str, port: int, rules_path: Path, *, internal_port: int = 0) -> None:
    hub = ApprovalHub(RuleStore(rules_path, BUNDLED_RULES_PATH), remote_review=True)
    usage = UsageCache(
        rules_path.with_name("agent-usage.json"),
        history=UsageHistory(rules_path.with_name("usage-history.sqlite3")),
    )
    hub.usage = usage
    usage.openrouter_budget = hub.openrouter.weekly_budget
    vm_manager = None
    try:
        from vm_manager import VMManager
        vm_manager = VMManager(rules_path.parent, internal_port=internal_port or 8788)
    except ImportError:
        vm_manager = None

    handler = make_handler(hub, usage=usage, vm_manager=vm_manager)

    class YolodeskServer(ThreadingHTTPServer):
        def service_actions(self) -> None:
            hub.expire_review_jobs()

    server = YolodeskServer((host, port), handler)
    server.guest_only = False
    internal_server = None
    if internal_port > 0:
        internal_server = YolodeskServer(("127.0.0.1", internal_port), handler)
        internal_server.guest_only = True
        threading.Thread(target=internal_server.serve_forever, name="guest-api", daemon=True).start()
        print(f"Yolodesk internal guest API on http://127.0.0.1:{internal_port}", flush=True)

    if vm_manager is not None:
        vm_manager.prefetch_base_image()
        vm_manager.autostart_vms()

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    print(f"Yolodesk listening on http://{host}:{port} (rules: {rules_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if internal_server is not None:
            internal_server.shutdown()
            internal_server.server_close()
        if vm_manager is not None:
            vm_manager.shutdown_all()
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Yolodesk: Lightweight AAP server and Web UI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the Yolodesk server and Web UI")
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_serve.add_argument("--internal-port", type=int, default=0)
    p_serve.add_argument("--rules", type=Path, default=DEFAULT_RULES_PATH)

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        serve(args.host, args.port, args.rules, internal_port=args.internal_port)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
