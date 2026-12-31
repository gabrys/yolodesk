"""Deletes everything Yolodesk has saved, for a fresh start."""

from __future__ import annotations

from pathlib import Path
import shutil

# Files next to rules.json. The folder may be shared, so nothing else in it is touched.
DATA_FILES = (
    "rule-hits.json", "queue.json", "history.jsonl", "projects.json", "openrouter.json", "agent-usage.json",
    "usage-history.sqlite3", "usage-history.sqlite3-wal", "usage-history.sqlite3-shm",
)


def delete_all_data(rules_path: Path) -> None:
    """Delete all saved data, including the VMs. Downloaded base images are kept: they hold no user data."""
    for name in ("vms", "message-files"):
        if (folder := rules_path.with_name(name)).exists():
            shutil.rmtree(folder)
    for path in (rules_path, *map(rules_path.with_name, DATA_FILES)):
        path.unlink(missing_ok=True)
