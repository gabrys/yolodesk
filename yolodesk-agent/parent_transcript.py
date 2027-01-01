"""Save the transcript of the session that a new one continues or was forked from.

The Yolodesk Agent does this before it starts the new session, so that the coding agent
only reads a file. Messages are complete; tool calls and their results are shortened.
"""

import json
import os
from pathlib import Path
import re
import tempfile

import local_sessions

TOOL_CHARS = 1500


class TranscriptError(Exception):
    pass


def root_from(variable, default):
    return Path(os.environ.get(variable) or Path.home() / default)


# Runtime -> its directory and where a session's transcript is in it.
PATTERNS = {
    "claude": (lambda: root_from("CLAUDE_CONFIG_DIR", ".claude"), ("projects/*/{id}.jsonl",)),
    "codex": (lambda: root_from("CODEX_HOME", ".codex"),
              ("sessions/**/rollout-*{id}.jsonl", "archived_sessions/**/rollout-*{id}.jsonl")),
    "antigravity": (lambda: Path.home() / ".gemini",
                    ("antigravity*/brain/{id}/.system_generated/logs/transcript.jsonl",)),
    "copilot": (lambda: root_from("COPILOT_HOME", ".copilot"), ("session-state/{id}/events.jsonl",)),
    "pi": (lambda: root_from("PI_CODING_AGENT_DIR", ".pi/agent"), ("sessions/*/*_{id}.jsonl",)),
}


def find_transcript(runtime, identifier):
    root, patterns = PATTERNS[runtime]
    found = [path for pattern in patterns for path in root().glob(pattern.format(id=identifier)) if path.is_file()]
    if not found:
        raise TranscriptError(f"no transcript of the {runtime} session {identifier} on this machine")
    return max(found, key=lambda path: path.stat().st_mtime)


def shorten(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= TOOL_CHARS else f"{text[:TOOL_CHARS]}… [{len(text) - TOOL_CHARS} more characters]"


def block_texts(content):
    """Text of a message's content: a string, or a list of blocks."""
    if isinstance(content, str):
        return content
    blocks = content if isinstance(content, list) else []
    return "\n".join(b["text"] for b in blocks if isinstance(b, dict) and isinstance(b.get("text"), str))


def blocks_of(role, content):
    """Entries of a Claude Code or Pi message. Reasoning is left out."""
    if isinstance(content, str):
        yield role, content
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            yield role, block.get("text")
        elif kind in ("tool_use", "toolCall"):
            yield "tool call", f"{block.get('name')} {shorten(block.get('input', block.get('arguments')))}"
        elif kind == "tool_result":
            yield "tool result", shorten(block_texts(block.get("content")))


def claude_entries(record):
    message = record.get("message")
    if record.get("type") in ("user", "assistant") and isinstance(message, dict) \
            and not (record.get("isSidechain") or record.get("isMeta")):
        yield from blocks_of(record["type"], message.get("content"))


def codex_entries(record):
    payload = record.get("payload")
    if record.get("type") != "response_item" or not isinstance(payload, dict):
        return
    kind = payload.get("type")
    if kind == "message" and payload.get("role") in ("user", "assistant"):
        yield payload["role"], block_texts(payload.get("content"))
    elif kind in ("function_call", "custom_tool_call"):
        yield "tool call", f"{payload.get('name')} {shorten(payload.get('arguments', payload.get('input')))}"
    elif kind in ("function_call_output", "custom_tool_call_output"):
        yield "tool result", shorten(payload.get("output"))


def antigravity_entries(record):
    role = {"USER_INPUT": "user", "PLANNER_RESPONSE": "assistant"}.get(record.get("type"), "tool result")
    content = record.get("content")
    if isinstance(content, str):
        yield role, content if role != "tool result" else shorten(content)
    for call in record.get("tool_calls") or []:
        yield "tool call", shorten(call)


def copilot_entries(record):
    kind, data = record.get("type"), record.get("data")
    if not isinstance(data, dict):
        return
    if kind in ("user.message", "assistant.message"):
        yield kind.partition(".")[0], data.get("content")
    elif kind == "tool.execution_start":
        yield "tool call", f"{data.get('toolName')} {shorten(data.get('arguments'))}"
    elif kind == "tool.execution_complete":
        yield "tool result", shorten(data.get("result"))


def pi_entries(record):
    message = record.get("message")
    if record.get("type") != "message" or not isinstance(message, dict):
        return
    role = message.get("role")
    if role == "toolResult":
        yield "tool result", shorten(block_texts(message.get("content")))
    elif role in ("user", "assistant"):
        yield from blocks_of(role, message.get("content"))


ENTRIES = {"claude": claude_entries, "codex": codex_entries, "antigravity": antigravity_entries,
           "copilot": copilot_entries, "pi": pi_entries}


def render(runtime, identifier, transcript):
    parts = [f"# Transcript of the {runtime} session {identifier}\n\nSource: {transcript}\n"]
    found = False
    with transcript.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue  # such as a record still being written
            for role, text in ENTRIES[runtime](record) if isinstance(record, dict) else ():
                if isinstance(text, str) and text.strip():
                    found = found or role in ("user", "assistant")
                    parts.append(f"## {role}\n\n{text.strip()}\n")
    if not found:
        raise TranscriptError(f"found no messages in {transcript}")
    return "\n".join(parts)


def save(path, text):
    """Replace the file at once; a link at `path` is replaced, not followed."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with open(fd, "w", encoding="utf-8", errors="replace") as stream:
            stream.write(text)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def save_parent_transcript(parent, path):
    """Save the transcript of `parent`, the `continued_from` of the new session, to `path`."""
    runtime, identifier = (parent.get(key) if isinstance(parent, dict) else None for key in ("runtime", "session_id"))
    if (not isinstance(runtime, str) or runtime not in PATTERNS or not isinstance(identifier, str)
            or not re.fullmatch(local_sessions.UUID, identifier)):
        raise TranscriptError("the metadata names no valid session")
    text = render(runtime, identifier, find_transcript(runtime, identifier))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    save(path, text)
