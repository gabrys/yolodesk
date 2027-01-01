"""Files added to messages in the Web UI, on their way to the session's attachments.

A message names a file as `[image](ID)` or `[file](ID)`. Before the message reaches the
coding agent, the Yolodesk Agent saves the file in the attachments of the session and
puts its path there. Files are kept here for a while, so that a message that could not
be sent can be sent again.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import re
import secrets
import shutil
import unicodedata

FILE_MAX_BYTES = 10 * 1024 * 1024
FILE_KEEP_DAYS = 7
FILE_NAME_MAX = 60
FILE_ID_PATTERN = r"[0-9a-f]{10}"
# Same as FILE_LINK in yolodesk_agent.py and in ui/js/session-input.js.
FILE_LINK = re.compile(rf"\[(image|file)\]\(({FILE_ID_PATTERN})\)")
# The list of files under the text of a message; same as in ui/js/session-input.js and local_sessions.py.
FILE_LIST = re.compile(r"\n\nAttachments:(?:\n- \[(?:image|file)\]\([^()\n]*\))+\s*$")

IMAGE_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "svg": "image/svg+xml",
}


def prompt_title(prompt: str) -> str:
    """Name of a session after its first prompt, without the list of files unless there is nothing else."""
    return " ".join(FILE_LINK.sub(r"[\1]", FILE_LIST.sub("", prompt)).split())[:240]


def clean_file_name(name: str) -> str:
    """A name without spaces or brackets, as its path goes into a Markdown link."""
    name = re.sub(r"[^\w.-]+", "-", unicodedata.normalize("NFC", name)).strip(".-")
    stem, dot, extension = name.rpartition(".")
    if stem and len(extension) <= 10:
        return stem[:FILE_NAME_MAX - len(extension) - 1] + dot + extension
    return name[:FILE_NAME_MAX] or "file"


def attachment_type(name: str, data: bytes) -> str:
    """Content type for the Web UI, which shows images and text and offers the rest for download."""
    extension = name.rpartition(".")[2].lower()
    if extension in IMAGE_TYPES:
        return IMAGE_TYPES[extension]
    if extension not in ("html", "htm", "xhtml") and b"\0" not in data:
        try:
            data.decode("utf-8")
            return "text/plain; charset=utf-8"
        except UnicodeDecodeError:
            pass
    return "application/octet-stream"


class FileStore:
    """Files DIRECTORY/YYYY-MM-DD/ID-NAME, by the day they were added."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def save(self, data: bytes, name: str) -> str:
        self._delete_old()
        folder = self.directory / date.today().isoformat()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        file_id = secrets.token_hex(5)
        temp = folder / f".{file_id}.tmp"
        temp.write_bytes(data)
        temp.replace(folder / f"{file_id}-{clean_file_name(name)}")
        return file_id

    def get(self, file_id: object) -> tuple[str, bytes] | None:
        """Name and content."""
        if not isinstance(file_id, str) or not re.fullmatch(FILE_ID_PATTERN, file_id):
            return None
        path = next(self.directory.glob(f"????-??-??/{file_id}-*"), None)
        try:
            return (path.name.partition("-")[2], path.read_bytes()) if path else None
        except FileNotFoundError:
            return None

    def _delete_old(self) -> None:
        oldest = (date.today() - timedelta(days=FILE_KEEP_DAYS)).isoformat()
        for folder in self.directory.glob("????-??-??"):
            if folder.name < oldest:
                shutil.rmtree(folder, ignore_errors=True)
