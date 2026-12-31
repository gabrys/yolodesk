"""Files added to messages in the Web UI, kept until the agent has saved its copy.

A message names a file as `[image](ID)` or `[file](ID)`. The Yolodesk Agent downloads
it and puts the path of its copy there before the message reaches the coding agent.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
import re
import secrets

FILE_MAX_BYTES = 10 * 1024 * 1024
FILE_ID_PATTERN = r"[0-9a-f]{10}"
FILE_EXTENSION_PATTERN = r"[a-z0-9]{1,10}"
# Same as FILE_LINK in yolodesk_agent.py and in app.js.
FILE_LINK = re.compile(rf"\[(image|file)\]\(({FILE_ID_PATTERN})\)")


class FileStore:
    """Files DIRECTORY/YYYY-MM-DD/ID.EXTENSION, by the day they were added."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def save(self, data: bytes, extension: str) -> str:
        folder = self.directory / date.today().isoformat()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        file_id = secrets.token_hex(5)
        extension = extension.lower()
        # Anything unusual is left out, as the path goes into a Markdown link.
        suffix = f".{extension}" if re.fullmatch(FILE_EXTENSION_PATTERN, extension) else ""
        temp = folder / f".{file_id}.tmp"
        temp.write_bytes(data)
        temp.replace(folder / f"{file_id}{suffix}")
        return file_id

    def get(self, file_id: object) -> tuple[str, bytes] | None:
        """Extension, which may be empty, and content."""
        path = self._find(file_id)
        try:
            return (path.suffix[1:], path.read_bytes()) if path else None
        except FileNotFoundError:
            return None

    def delete(self, file_id: object) -> None:
        if path := self._find(file_id):
            path.unlink(missing_ok=True)

    def _find(self, file_id: object) -> Path | None:
        if not isinstance(file_id, str) or not re.fullmatch(FILE_ID_PATTERN, file_id):
            return None
        return next(self.directory.glob(f"????-??-??/{file_id}*"), None)
