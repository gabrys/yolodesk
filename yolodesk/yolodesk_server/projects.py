"""Projects of the Web UI."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import random
import threading
from typing import Any
import uuid

from yolodesk_server.common import normalize_agent_hostname, normalize_repo_names, utc_now_iso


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


def normalize_project_color(raw: Any) -> int:
    """A palette index chosen by the user."""
    if raw is None or raw == "":
        raise ValueError("Project color is required.")
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw < PROJECT_COLOR_COUNT:
        raise ValueError(f"Project color must be an integer from 0 to {PROJECT_COLOR_COUNT - 1}.")
    return raw


def random_unused_project_color(used: list[int]) -> int:
    """A random palette color, preferring those the fewest other projects use.
    Keep in step with randomUnusedProjectColor in ui/js/new-session.js, which picks it for new projects."""
    uses = [used.count(color) for color in range(PROJECT_COLOR_COUNT)]
    return random.choice([color for color, count in enumerate(uses) if count == min(uses)])


def normalize_project_repos(raw: Any) -> list[str]:
    return sorted(normalize_repo_names([] if raw is None else raw), key=str.lower)


@dataclass
class Project:
    id: str
    name: str
    color: int
    repos: list[str] = field(default_factory=list)
    hostname: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "repos": list(self.repos),
            "color": self.color,
            "hostname": self.hostname,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Project":
        name = normalize_project_name(data.get("name"))
        repos = normalize_project_repos(data.get("repos"))
        color = normalize_project_color(data.get("color"))
        try:
            hostname = normalize_agent_hostname(data.get("hostname"), default=None)
        except ValueError:
            hostname = None
        created_at = str(data.get("created_at") or utc_now_iso())
        updated_at = str(data.get("updated_at") or created_at)
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            name=name,
            repos=repos,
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
        used: list[int] = []
        colorless: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, dict):
                try:
                    used.append(normalize_project_color(item.get("color")))
                except ValueError:
                    colorless.append(item)
        for item in colorless:
            item["color"] = random_unused_project_color(used)
            used.append(item["color"])
        loaded: list[Project] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                loaded.append(Project.from_dict(item))
            except ValueError:
                continue
        self._projects = loaded
        if colorless:
            self._save()  # keep the drawn colors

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
        self, name: Any, repos: Any = None, color: Any = None, hostname: Any = None,
    ) -> Project:
        now = utc_now_iso()
        project = Project(
            id=uuid.uuid4().hex[:12],
            name=normalize_project_name(name),
            repos=normalize_project_repos(repos),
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
        self, project_id: str, name: Any = None, repos: Any = None,
        color: Any = _UNSET, hostname: Any = _UNSET,
    ) -> Project | None:
        """Change the given fields."""
        new_name = None if name is None else normalize_project_name(name)
        new_repos = None if repos is None else normalize_project_repos(repos)
        new_color = _UNSET if color is _UNSET else normalize_project_color(color)
        new_hostname = None if hostname is _UNSET else normalize_agent_hostname(hostname, default=None)
        with self._lock:
            for project in self._projects:
                if project.id != project_id:
                    continue
                if new_name is not None:
                    project.name = new_name
                if new_repos is not None:
                    project.repos = new_repos
                if hostname is not _UNSET:
                    project.hostname = new_hostname
                if new_color is not _UNSET:
                    project.color = new_color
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
