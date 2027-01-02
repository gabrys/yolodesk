"""HTTP API of the managed VM."""

from __future__ import annotations

import base64
from hashlib import sha1
from http import HTTPStatus
import subprocess
import threading
from typing import Any

from yolodesk_server.api import ApiError, ApiHandler, route
from yolodesk_server.common import normalize_repo_names
from yolodesk_server.websocket import _WS_MAGIC, _bridge_websocket_pty


class VmApi(ApiHandler):
    def _vm(self, name: Any = None) -> Any:
        """The VM of a request; an unknown name raises ValueError."""
        if self.vm_manager is None:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "VM manager unavailable.")
        return self.vm_manager.get(str(name or "default"))

    @route("GET", "/api/ui/vm")
    def _get_vm(self) -> None:
        self._send_json(HTTPStatus.OK, self._vm(self.query.get("name")).status())

    @route("POST", "/api/ui/vm/(build|start|stop|restart|reset-system|reset-data)")
    def _control_vm(self, action: str) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        if action == "build":
            vm.build_base(settings=payload.get("settings"), start_after_build=payload.get("start_after_build") is True)
        elif action == "start":
            vm.start(settings=payload.get("settings"))
        else:
            threading.Thread(target=getattr(vm, action.replace("-", "_")), daemon=True).start()
        self._send_json(HTTPStatus.ACCEPTED, vm.status())

    @route("PUT", "/api/ui/vm/autostart")
    def _put_vm_autostart(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        vm.set_autostart(bool(payload.get("autostart")))
        self._send_json(HTTPStatus.OK, vm.status())

    @route("PUT", "/api/ui/vm/settings")
    def _put_vm_settings(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        vm.save_settings(payload.get("settings"))
        self._send_json(HTTPStatus.OK, vm.status())

    @route("POST", "/api/ui/vm/onboarding")
    def _set_vm_onboarding(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        vm.set_onboarding_state(payload.get("state"))
        self._send_json(HTTPStatus.OK, vm.status())

    @route("PUT", "/api/ui/vm/git")
    def _put_vm_git(self) -> None:
        payload = self._read_json()
        saved = self._vm(payload.get("name")).save_git_config(
            payload.get("git_name", ""), payload.get("git_email", ""))
        self._send_json(HTTPStatus.OK, {"git": saved})

    # --- Repositories

    @route("GET", "/api/ui/vm/repos")
    def _get_vm_repos(self) -> None:
        self._send_json(HTTPStatus.OK, self._vm(self.query.get("name")).repos_status())

    @route("GET", "/api/ui/vm/repos/github")
    def _get_github_repos(self) -> None:
        vm = self._vm(self.query.get("name"))
        try:
            repos = vm.list_github_repos()
        except (subprocess.SubprocessError, OSError) as exc:
            raise ValueError(str(exc)) from exc
        self._send_json(HTTPStatus.OK, {"repos": repos})

    @route("PUT", "/api/ui/vm/repos")
    def _put_vm_repos(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        repos = normalize_repo_names(payload.get("repos"))
        removed = {repo.lower() for repo in vm.get_repos()} - {repo.lower() for repo in repos}
        for project in self.hub.projects.list_projects():
            used = [repo for repo in project["repos"] if repo.lower() in removed]
            if used and project["hostname"] == vm.hostname:
                raise ApiError(HTTPStatus.CONFLICT, f"{used[0]} is used by the project {project['name']}.")
        vm.save_repos(repos)
        vm.start_repo_sync()
        self._send_json(HTTPStatus.OK, vm.repos_status())

    @route("POST", "/api/ui/vm/repos/add")
    def _add_vm_repos(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        vm.add_repos(payload.get("repos"))
        vm.start_repo_sync()
        self._send_json(HTTPStatus.OK, vm.repos_status())

    @route("POST", "/api/ui/vm/repos/create")
    def _create_vm_repo(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        try:
            created = vm.create_repo(payload.get("repo"))
            vm.start_repo_sync()
            status = vm.repos_status()
        except (subprocess.SubprocessError, OSError) as exc:
            raise ValueError(str(exc)) from exc
        self._send_json(HTTPStatus.OK, {**status, "created": created})

    @route("POST", "/api/ui/vm/repos/sync")
    def _sync_vm_repos(self) -> None:
        vm = self._vm(self._read_json().get("name"))
        vm.start_repo_sync()
        self._send_json(HTTPStatus.ACCEPTED, vm.repos_status())

    @route("POST", "/api/ui/vm/repos/fetch")
    def _fetch_vm_repos(self) -> None:
        vm = self._vm(self._read_json().get("name"))
        errors = vm.fetch_repos()
        self._send_json(HTTPStatus.OK, {**vm.repos_status(), "fetch_errors": errors})

    @route("POST", "/api/ui/vm/repos/review")
    def _review_vm_repo(self) -> None:
        payload = self._read_json()
        self._send_json(HTTPStatus.OK, self._vm(payload.get("name")).review_repo(payload.get("repo")))

    @route("POST", "/api/ui/vm/repos/pull")
    def _pull_vm_repo(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        vm.pull_repo(payload.get("repo"))
        self._send_json(HTTPStatus.OK, vm.repos_status())

    @route("POST", "/api/ui/vm/repos/push")
    def _push_vm_repo(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        vm.push_repo(payload.get("repo"), payload.get("head"), payload.get("target"))
        self._send_json(HTTPStatus.OK, vm.repos_status())

    # --- Accounts

    @route("GET", "/api/ui/vm/auth")
    def _get_vm_auth(self) -> None:
        vm = self._vm(self.query.get("name"))
        status = vm.auth_status()
        for provider, info in status.items():
            wait = info.pop("usage_wait", None) if isinstance(info, dict) else None
            if wait is not None:
                info["usage_pending"] = not self.usage.measured_since_login(vm.hostname, provider, wait)
        self._send_json(HTTPStatus.OK, status)

    @route("GET", "/api/ui/vm/login/status")
    def _get_vm_login(self) -> None:
        self._send_json(HTTPStatus.OK, self._vm(self.query.get("name")).login_status())

    @route("POST", "/api/ui/vm/login/(start|submit|cancel)")
    def _vm_login(self, action: str) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        try:
            if action == "start":
                status, result = HTTPStatus.ACCEPTED, vm.start_login(str(payload.get("provider") or ""))
            elif action == "submit":
                status, result = HTTPStatus.OK, vm.submit_login(str(payload.get("value") or ""))
            else:
                status, result = HTTPStatus.OK, vm.cancel_login()
        except OSError as exc:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, str(exc)) from exc
        self._send_json(status, result)

    @route("POST", "/api/ui/vm/oauth-callback")
    def _vm_oauth_callback(self) -> None:
        payload = self._read_json()
        vm = self._vm(payload.get("name"))
        self._send_json(HTTPStatus.OK, vm.forward_localhost_callback(payload.get("url", "")))

    @route("PUT", "/api/ui/vm/openrouter-key")
    def _put_vm_openrouter_key(self) -> None:
        payload = self._read_json()
        self._vm(payload.get("name")).set_openrouter_key(payload.get("key"))
        self._send_json(HTTPStatus.OK, {"ok": True})

    # --- Terminal

    @route("GET", "/api/ui/vm/terminal")
    def _vm_terminal(self) -> None:
        vm = self._vm(self.query.get("name"))
        ws_key = self.headers.get("Sec-WebSocket-Key", "").strip()
        if self.headers.get("Upgrade", "").lower() != "websocket" or not ws_key:
            raise ValueError("Expected WebSocket upgrade.")
        cols = max(20, min(300, int(self.query.get("cols", "100"))))
        rows = max(5, min(120, int(self.query.get("rows", "30"))))
        cmd = vm.ssh_pty_command(self.query.get("mode", "shell"), pane=self.query.get("pane"))
        accept = base64.b64encode(sha1((ws_key + _WS_MAGIC).encode("ascii")).digest()).decode("ascii")
        self.wfile.write((
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            "\r\n"
        ).encode("ascii"))
        self.wfile.flush()
        self.close_connection = True
        _bridge_websocket_pty(self.connection, cmd, cols=cols, rows=rows)
