"""The shell subset of Yolodesk: commands are parsed, never evaluated."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
from typing import Any, Callable

UNSUPPORTED_SHELL_REASON = (
    "This command contains unsupported shell constructs. To change files, use your "
    "file-editing tool (e.g. Edit or apply_patch), not a script. Otherwise rewrite "
    "it as a single python3 -c '…' command, or run several commands separately if "
    "that makes sense for the task."
)
PYTHON_C_EXTRAS_REASON = (
    "Inline Python must run as python3 -c '…' (or python3 -I -c '…') with no "
    "environment variables before it and no arguments after the script; put "
    "those values inside the script."
)
YSCRIPT_TOKEN = "<yscript>"  # stands for `<(yscript get ID)` in command rules
NUM_TOKEN = "<num>"  # stands for digits in rules, also inside a word
SCRIPT_ID_PATTERN = r"[0-9a-f]{6}"
YSCRIPT_FORM_REASON = (
    "Run a submitted script as python3 -I <(yscript get ID) [ARG]..., with no "
    "environment variables, xargs or other Python options before the script."
)
TEMP_PYTHON_REASON = (
    'Scripts in temporary directories must be reviewed before they run. Submit '
    'the script with "yscript review FILE" (as a separate command), then use the '
    'command it prints to run the accepted script.'
)
TEMP_SHELL_REASON = (
    "Shell scripts in temporary directories cannot be reviewed. Rewrite the "
    "script in Python, submit it with yscript review FILE.py and use the command it "
    "prints, or run its commands separately."
)
PIPED_CODE_REASON = (
    "Code piped into an interpreter cannot be reviewed. Write it to a .py file "
    "in /tmp, submit it with yscript review FILE.py and use the command it prints."
)
TEMP_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")
_YSCRIPT_SUBSTITUTION = re.compile(rf"<\(yscript get ({SCRIPT_ID_PATTERN})\)(?=[ \t\n;|&]|\Z)")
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


class YscriptWord(str):
    """The word `<(yscript get ID)`. A type of its own, so that a quoted argument
    with the same text never counts as one."""

    script_id: str

    def __new__(cls, script_id: str) -> "YscriptWord":
        word = super().__new__(cls, YSCRIPT_TOKEN)
        word.script_id = script_id
        return word


def _has_yscript(words: list[str]) -> bool:
    return any(isinstance(word, YscriptWord) for word in words)


def _is_python(word: str) -> bool:
    return re.match(r"^python3?(?:\.\d+)*$", Path(word).name) is not None


def _check_yscript_form(words: list[str]) -> None:
    """Reject commands that could steer an accepted script out of sight."""
    if not words or not _has_yscript(words):
        return
    program = Path(words[0]).name
    if program in {"xargs", "env", "timeout"} or (_is_python(words[0]) and not (
        len(words) >= 3 and words[1] == "-I" and isinstance(words[2], YscriptWord)
        and not _has_yscript(words[3:])
    )):
        raise UnsupportedShell(YSCRIPT_FORM_REASON)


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
    `<(yscript get ID)` is the only process substitution; it yields a YscriptWord.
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
        script = _YSCRIPT_SUBSTITUTION.match(command, i)
        # Joined to the text before it, it would be only a piece of a word.
        if script is not None and (i == 0 or command[i - 1] in " \t\n;|&"):
            i = script.end()
            tokens.append(("word", script[0], start, i))
            decoded_words[start] = YscriptWord(script[1])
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
        if _has_yscript(words):
            if env_modified or from_xargs or _has_yscript(words[:shell_idx + 1]):
                raise UnsupportedShell(YSCRIPT_FORM_REASON)
            _check_yscript_form(words[shell_idx:])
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
                if env_modified and _has_yscript(part.words):
                    raise UnsupportedShell(YSCRIPT_FORM_REASON)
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


def possible_directories(parts: list[ShellCommand], cwd: Any) -> list[set[str] | None]:
    """All directories each part may run in, also where part_directories is not certain
    which; None when a part may run in an unknown one."""
    if not isinstance(cwd, str) or not cwd.startswith("/"):
        return [None] * len(parts)
    seen: set[str] | None = {os.path.normpath(cwd)}
    out: list[set[str] | None] = []
    for part, here in zip(parts, part_directories(parts, cwd)):
        out.append({here} if here else None if seen is None else set(seen))
        words = part.words
        if words[0] in {"cd", "pushd", "popd"} and seen is not None:
            if words[0] == "cd" and len(words) == 2 and not words[1].startswith("-"):
                seen |= {os.path.normpath(os.path.join(start, words[1])) for start in seen}
            else:
                seen = None
    return out


def argument_directories(parts: list[ShellCommand], cwd: Any) -> list[list[str] | None]:
    """All directories that relative paths in the arguments of each part may start from; None
    when that is not known. Unlike possible_directories, this heeds `env -C`."""
    out: list[list[str] | None] = []
    moved = False
    for part, possible in zip(parts, possible_directories(parts, cwd)):
        out.append(None if moved or possible is None else sorted(possible))
        # Any other option of env counts too: telling them apart is not worth it.
        moved = moved or (part.words[0] in _ENV_BINARIES and len(part.words) > 1)
    return out


def absolute_paths(path: str, cwds: list[str] | None) -> list[str]:
    """The path from each directory it may start from; none if that is not known. Paths with
    `..` keep it, as path rules treat them with care."""
    paths = [path] if path.startswith("/") else [f"{cwd}/{path}" for cwd in cwds or ()]
    return [p if ".." in p.split("/") else "/" + os.path.normpath(p).lstrip("/") for p in paths]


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
    is refused, or "". This only points agents to `yscript`: a call it misses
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
        if operand is None or isinstance(operand, YscriptWord):
            continue
        if operand == "-":
            if piped:
                return PIPED_CODE_REASON
        elif _is_temp_path(operand, here):
            return reason
    return ""


def runs_unpinned_code(part: ShellCommand, here: str | None) -> bool:
    """Whether a part runs code an exact 12h approval would not pin: a temporary
    file that can change later."""
    words = part.words[1:] if part.words[:1] == ["--"] else part.words
    return (
        bool(words) and Path(words[0]).name in _CODE_INTERPRETERS
        and any(_is_temp_path(word, here) for word in words[1:] if not word.startswith("-"))
    )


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


def command_has_yscript(command: str) -> bool:
    try:
        return any(_has_yscript(part.words) for part in parse_shell_command(command, allow_assignment=True))
    except UnsupportedShell:
        return False


# In rules, these stand for the directory of the session a request comes from and for the
# repositories of its project. Directories: {token: [absolute path, ...]}.
WORKDIR_TOKEN = "<workdir>"
GITDIR_TOKEN = "<gitdir>"
DIRECTORY_TOKENS = (WORKDIR_TOKEN, GITDIR_TOKEN)
Directories = dict[str, list[str]]

# In command rules, these stand for a path that the rules let file tools read or write.
# PathAllowed tells whether they do: (file tool, path as in the command) -> bool.
ALLOWED_PATH_TOKENS = {"<read-allowed-path>": "read", "<write-allowed-path>": "write"}
PathAllowed = Callable[[str, str], bool]


def expand_directories(pattern: str, directories: Directories | None) -> list[str]:
    """The pattern with its directory tokens replaced, once for each directory they may
    stand for; none when a directory is not known."""
    patterns = [pattern]
    for token in DIRECTORY_TOKENS:
        if token in pattern:
            patterns = [p.replace(token, path) for p in patterns for path in (directories or {}).get(token, [])]
    return patterns


def shorten_directories(word: str, directories: Directories | None) -> str:
    """The word with known directories replaced by their tokens, also after `--option=`."""
    for token, paths in (directories or {}).items():
        for path in paths:
            word = re.sub(rf"(?:^|(?<=[=:,])){re.escape(path)}(?=/|$)", token, word)
    return word


def _generalize_workdir(word: str) -> str:
    """The word with a path below `<workdir>` replaced by `<workdir>/*`, also after `--option=`.
    Paths with `..` and lists such as `<workdir>/a:/b` stay, as `*` would hide the rest."""
    head, token, rest = word.partition(WORKDIR_TOKEN + "/")
    if not token or not rest or re.search("[=:,]", rest) or ".." in rest.split("/"):
        return word
    return f"{head}{WORKDIR_TOKEN}/*"


def _generalize_words(words: list[str]) -> list[str]:
    """The words as rules suggest them: arguments below the session directory as `<workdir>/*`
    and whole numbers as `<num>`, since a rule for one process or pull request is of little use.
    The program keeps its name."""
    return [
        word if i == 0 else NUM_TOKEN if re.fullmatch("[0-9]+", word) else _generalize_workdir(word)
        for i, word in enumerate(words)
    ]


def _join_pattern(words: list[str]) -> str:
    """shlex.join, but without quoting a word just because of the tokens of rules."""
    stand_ins = {token: f"yolodesk.token.{i}" for i, token in enumerate((WORKDIR_TOKEN + "/*", *DIRECTORY_TOKENS, NUM_TOKEN))}
    for token, stand_in in stand_ins.items():
        words = [word.replace(token, stand_in) for word in words]
    text = shlex.join(words).replace(shlex.quote(YSCRIPT_TOKEN), YSCRIPT_TOKEN)
    for token, stand_in in stand_ins.items():
        text = text.replace(stand_in, token)
    return text


def path_tokens_and_prefixes(path: str, directories: Directories | None = None) -> tuple[list[str], list[str]]:
    """Return (tokens, wildcard prefixes) of a file path for interactive prefix selection."""
    tokens = _split_word_segments(shorten_directories(path, directories))
    prefixes = []
    acc = ""
    for token in tokens:
        acc += token
        prefixes.append(acc + "*" if acc.endswith("/") else acc + "/*")
    return tokens, prefixes


def _split_word_segments(word: str) -> list[str]:
    """Split /paths, <workdir>/paths and http(s)://URLs into slash-prefixed segments."""
    for token in DIRECTORY_TOKENS:
        if word.startswith(token + "/"):
            return [token, *re.findall(r"/[^/]*", word[len(token):])]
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


def command_tokens_and_prefixes(
    command: str, directories: Directories | None = None,
) -> tuple[list[str], list[str]]:
    """Return (tokens, shlex-joined wildcard prefixes) for interactive prefix selection.
    Arguments below the session directory become `<workdir>/*`, as the names of worktrees differ
    between sessions, and numbers become `<num>`. The program itself keeps its path."""
    if not command or not command.strip():
        return [], []
    try:
        parts = parse_shell_command(command, allow_assignment=True)
        if len(parts) != 1:
            return [], []
        words = [shorten_directories(word, directories) for word in parts[0].words]
    except ValueError:
        return [], []
    if parts[0].assignments:
        name, _, value = words[0].partition("=")
        if not value:
            return [f"{name}="], [f"{name}="]
        return [f"{name}=", value], [f"{name}=*", _join_pattern(words[:1])]
    if not words:
        return [], []

    tokens: list[str] = []
    prefixes: list[str] = []
    prior_words: list[str] = []
    for word, general in zip(words, _generalize_words(words)):
        if general != word:
            prior_words.append(general)
            tokens.append(general)
            prefixes.append(_join_pattern(prior_words) + " *")
            continue
        segs = _split_word_segments(word)
        acc = ""
        for seg in segs:
            acc += seg
            tokens.append(seg)
            prefixes.append(_with_trailing_wildcard(_join_pattern([*prior_words, acc])))
        prior_words.append(word)
    return tokens, prefixes


def exact_command_pattern(command: str, directories: Directories | None = None) -> str:
    """The rule text that matches just this command (a `*` in it stays a wildcard), but with
    arguments generalized like in the prefixes to pick."""
    try:
        parts = parse_shell_command(command, allow_assignment=True)
    except ValueError:
        return ""
    if len(parts) != 1:
        return ""
    words = [shorten_directories(word, directories) for word in parts[0].words]
    return _join_pattern(_generalize_words(words))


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
    return token.startswith(("/", "http:/", "https:/", *DIRECTORY_TOKENS))


def _wildcard_regex(pattern: str) -> str:
    regex = ".*".join(re.escape(part) for part in pattern.split("*"))
    return regex.replace(re.escape(NUM_TOKEN), "[0-9]+")


def _match_token_wildcard(pattern_tok: str, actual_tok: str, parents: bool = True) -> bool:
    """Without `parents`, wildcards in paths do not match paths with `..`, which may lead
    out of the directory that the pattern names."""
    if isinstance(actual_tok, YscriptWord) or pattern_tok == YSCRIPT_TOKEN:
        return isinstance(actual_tok, YscriptWord) and pattern_tok == YSCRIPT_TOKEN
    if "*" not in pattern_tok and NUM_TOKEN not in pattern_tok:
        return pattern_tok == actual_tok
    if not parents and "/" in pattern_tok and ".." in re.split("[/=:,]", actual_tok):
        return False
    # A trailing /* includes the base itself and slash descendants.
    if pattern_tok.endswith("/*"):
        return re.fullmatch(_wildcard_regex(pattern_tok[:-2]) + r"(?:/.*)?", actual_tok) is not None
    return re.match("^" + _wildcard_regex(pattern_tok) + "$", actual_tok) is not None


def _match_allowed_path(pattern_tok: str, actual_tok: str, path_allowed: PathAllowed | None) -> bool:
    """Match a pattern word with one of ALLOWED_PATH_TOKENS, which must end the word; the text
    before it, such as `--output=`, is compared literally."""
    for token, tool in ALLOWED_PATH_TOKENS.items():
        if pattern_tok.endswith(token):
            head = pattern_tok[:-len(token)]
            path = actual_tok[len(head):]
            return (path_allowed is not None and not isinstance(actual_tok, YscriptWord)
                    and actual_tok.startswith(head) and path[:1] not in {"", "-"} and path_allowed(tool, path))
    return False


def _command_matches_prefix(
    command: str, prefix: str, parents: bool = True, path_allowed: PathAllowed | None = None,
) -> bool:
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
    return _match_token_sequence(pref_tokens, cmd_tokens, parents, path_allowed)


def _match_token_sequence(
    pattern: list[str], tokens: list[str], parents: bool = True, path_allowed: PathAllowed | None = None,
) -> bool:
    """Match command tokens against pattern tokens. A standalone "*" token
    matches 0 or more tokens at any position (start, middle or end); other
    tokens match one token each, with in-token `*` wildcards and `<num>`. Only the token
    `<yscript>` matches `<(yscript get ID)`; no `*` does."""
    n, m = len(pattern), len(tokens)
    # reachable[j]: pattern[:i] can match tokens[:j]
    reachable = [True] + [False] * m
    for i in range(n):
        pat = pattern[i]
        nxt = [False] * (m + 1)
        if pat == "*":
            seen = False
            for j in range(m + 1):
                if j and isinstance(tokens[j - 1], YscriptWord):
                    seen = False
                seen = seen or reachable[j]
                nxt[j] = seen
        else:
            names_allowed_path = any(token in pat for token in ALLOWED_PATH_TOKENS)
            for j in range(m):
                if reachable[j] and (
                    _match_allowed_path(pat, tokens[j], path_allowed) if names_allowed_path
                    else _match_token_wildcard(pat, tokens[j], parents)
                ):
                    nxt[j + 1] = True
        reachable = nxt
        if not any(reachable):
            return False
    return reachable[m]
