"""HTTP API of agent reports, AI usage, hosts, OpenRouter settings and projects."""

from __future__ import annotations

from http import HTTPStatus
import urllib.parse

from yolodesk_server.api import ApiError, ApiHandler, route
from yolodesk_server.projects import _UNSET


class UsageApi(ApiHandler):
    @route("PUT", "/api/agent/v1/report")
    def _put_report(self) -> None:
        report = self._read_agent_json()
        try:
            self.usage.ingest_report(report)
        except OSError as exc:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "report_ingest_failed") from exc
        self._send_json(HTTPStatus.OK, {"status": "OK"})

    @route("GET", "/api/ui/usage")
    def _get_usage(self) -> None:
        self._send_json(HTTPStatus.OK, self.usage.snapshot())

    @route("GET", "/api/ui/hosts")
    def _get_hosts(self) -> None:
        self._send_json(HTTPStatus.OK, {
            "hosts": self.usage.known_hosts(),
            "active": self.usage.active_hosts(),
            "measured": self.usage.measured_hosts(),
            "default": self.usage.default_hostname(),
            # The host GitHub repositories can be cloned on.
            "vm": self.vm_manager.get().hostname if self.vm_manager is not None else None,
        })

    # --- OpenRouter

    @route("GET", "/api/ui/openrouter")
    def _get_openrouter(self) -> None:
        self._send_json(HTTPStatus.OK, {
            "presets": [{"name": name, "model": model} for name, model in self.hub.openrouter.presets().items()],
            "weekly_budget_usd": self.hub.openrouter.weekly_budget(),
            "models": self.usage.openrouter_models(),
        })

    @route("PUT", "/api/ui/openrouter/budget")
    def _put_openrouter_budget(self) -> None:
        self.hub.openrouter.set_weekly_budget(self._read_json().get("weekly_budget_usd"))
        self._send_json(HTTPStatus.OK, {"weekly_budget_usd": self.hub.openrouter.weekly_budget()})

    @route("POST", "/api/ui/openrouter/presets")
    def _save_openrouter_preset(self) -> None:
        payload = self._read_json()
        try:
            name = self.hub.openrouter.save_preset(
                payload.get("name"), payload.get("model"), payload.get("previous"))
        except TypeError as exc:
            raise ValueError(str(exc)) from exc
        self.hub._notify_ui()
        self._send_json(HTTPStatus.OK, {"name": name})

    @route("DELETE", "/api/ui/openrouter/presets/(.*)")
    def _delete_openrouter_preset(self, quoted_name: str) -> None:
        name = urllib.parse.unquote(quoted_name)
        if not self.hub.openrouter.delete_preset(name):
            raise ApiError(HTTPStatus.NOT_FOUND, "preset_not_found")
        self.hub._notify_ui()
        self._send_json(HTTPStatus.OK, {"deleted": name})

    # --- Projects

    @route("GET", "/api/ui/projects")
    def _get_projects(self) -> None:
        self._send_json(HTTPStatus.OK, {"projects": self.hub.projects.list_projects()})

    @route("POST", "/api/ui/projects")
    def _add_project(self) -> None:
        payload = self._read_json()
        project = self.hub.projects.add_project(
            name=payload.get("name"),
            directories=payload.get("directories"),
            color=payload.get("color"),
            hostname=payload.get("hostname"),
        )
        self.hub._notify_ui()
        self._send_json(HTTPStatus.CREATED, project.to_dict())

    @route("PUT", "/api/ui/projects/(.*)")
    def _update_project(self, project_id: str) -> None:
        payload = self._read_json()
        old_name = next((p["name"] for p in self.hub.projects.list_projects() if p["id"] == project_id), "")
        updated = self.hub.projects.update_project(
            project_id=project_id,
            name=payload.get("name"),
            directories=payload.get("directories"),
            color=payload.get("color", _UNSET),
            hostname=payload.get("hostname", _UNSET),
        )
        if updated is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "project_not_found")
        if old_name and old_name != updated.name:
            self.hub.rules.rename_project(old_name, updated.name)
        self.hub._notify_ui()
        self._send_json(HTTPStatus.OK, updated.to_dict())

    @route("DELETE", "/api/ui/projects/(.*)")
    def _delete_project(self, project_id: str) -> None:
        if not self.hub.projects.delete_project(project_id):
            raise ApiError(HTTPStatus.NOT_FOUND, "project_not_found")
        self.hub._notify_ui()
        self._send_json(HTTPStatus.OK, {"deleted": project_id})
