"""Projects of the Web UI."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import threading
from typing import Any
import uuid

from yolodesk_server.common import normalize_agent_hostname, utc_now_iso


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
