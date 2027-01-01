"""HTTP API of agent sessions: launching, terminal previews, input and shares.

The Web UI queues a job and an agent collects it by long polling the matching
/api/agent/v1 endpoint, then posts the result there.
"""

from __future__ import annotations

from hashlib import sha256
from http import HTTPStatus
import json
import re
import threading
import time
from typing import Any
from urllib.parse import quote
import uuid

from yolodesk_server.api import ApiError, ApiHandler, route
from yolodesk_server.common import (
    DEFAULT_AGENT_HOSTNAME,
    SESSION_ID_PATTERN,
    SESSION_RUNTIMES,
    TMUX_PANE_PATTERN,
    normalize_agent_hostname,
    session_metadata_title,
    validate_session_metadata,
)
from yolodesk_server.files import FILE_LINK, FILE_MAX_BYTES, FileStore, attachment_type

ATTACHMENT_WAIT_SECONDS = 30
ATTACHMENT_MAX_JOBS = 8  # each may hold a whole file


def valid_attachments(value: Any) -> dict[str, Any] | None:
    """The attachments of the session in a pane, as listed by the agent, or None."""
    if not isinstance(value, dict):
        return None
    session_id, files = value.get("session_id"), value.get("files")
    if (not isinstance(session_id, str) or not re.fullmatch(SESSION_ID_PATTERN, session_id)
            or not isinstance(files, list) or len(files) > 100):
        return None
    result = []
    for item in files:
        if not isinstance(item, dict):
            return None
        name, size, modified = (item.get(key) for key in ("name", "size", "modified"))
        if not isinstance(name, str) or not 0 < len(name) <= 255 or type(size) is not int or type(modified) is not int:
            return None
        result.append({"name": name, "size": size, "modified": modified})
    return {"session_id": session_id, "files": result}


class SessionJobs:
    """Jobs waiting for an agent or for its result; each kind has its own condition."""

    def __init__(self) -> None:
        self.share_condition = threading.Condition()
        self.share_job: dict[str, Any] = {}
        self.preview_condition = threading.Condition()
        self.preview_jobs: dict[tuple[str, str], dict[str, Any]] = {}
        self.input_jobs: dict[tuple[str, str], dict[str, Any]] = {}
        self.launch_condition = threading.Condition()
        self.launch_jobs: dict[str, dict[str, Any]] = {}
        self.attachment_condition = threading.Condition()
        self.attachment_jobs: dict[str, dict[str, Any]] = {}

    def expire_launches(self) -> None:
        now = time.monotonic()
        for job_id, job in list(self.launch_jobs.items()):
            if now >= job["expires"]:
                del self.launch_jobs[job_id]
            elif job["state"] in ("pending", "claimed") and now >= job["deadline"]:
                job.pop("request", None)
                job.update(state="finished", result={"error": "The agent did not confirm the launch."})

    def prune_previews(self) -> None:
        now = time.monotonic()
        for jobs in (self.preview_jobs, self.input_jobs):
            for key, job in list(jobs.items()):
                if now >= job["deadline"]:
                    del jobs[key]

    def expire_share(self) -> None:
        if self.share_job and time.monotonic() >= self.share_job["deadline"]:
            self.share_job.clear()


class SessionsApi(ApiHandler):
    jobs: SessionJobs  # set by make_handler
    files: FileStore  # set by make_handler

    def _read_file(self) -> bytes:
        length = int(self.headers.get("Content-Length") or "0")
        # Until the body has been read, the connection cannot take another request.
        self.close_connection = True
        # A form on another site cannot send this type.
        if self.headers.get_content_type() != "application/octet-stream":
            raise ValueError("Expected application/octet-stream")
        if length <= 0:
            raise ValueError("The file is empty.")
        if length > FILE_MAX_BYTES:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                           f"The file is larger than {FILE_MAX_BYTES // 1024 // 1024} MB.")
        self.connection.settimeout(60)
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("The file was cut off")
        return data

    @route("POST", "/api/ui/files")
    def _add_file(self) -> None:
        data = self._read_file()
        self._send_json(HTTPStatus.CREATED, {"id": self.files.save(data, self.query.get("name", ""))})

    @route("POST", "/api/agent/v1/files/get")
    def _fetch_file(self) -> None:
        found = self.files.get(self._read_agent_json().get("id"))
        if found is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "file_not_found")
        name, data = found
        self._send_body(data, "application/octet-stream", {
            "X-File-Name": quote(name), "Cache-Control": "no-store",
        })

    @route("GET", "/api/ui/sessions/attachment")
    def _get_attachment(self) -> None:
        session_id, name = self.query.get("session_id", ""), self.query.get("name", "")
        if not re.fullmatch(SESSION_ID_PATTERN, session_id) or not 0 < len(name) <= 255:
            raise ValueError("Invalid attachment.")
        host = normalize_agent_hostname(self.query.get("hostname"))
        if time.time() - self.usage.host_reported_at().get(host, 0) >= 120:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "The agent is not running, so its files cannot be opened.")
        job: dict[str, Any] = {"id": uuid.uuid4().hex, "hostname": host, "session_id": session_id, "name": name}
        jobs = self.jobs.attachment_jobs
        with self.jobs.attachment_condition:
            if len(jobs) >= ATTACHMENT_MAX_JOBS:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Too many files are being opened. Try again.")
            jobs[job["id"]] = job
            try:
                self.jobs.attachment_condition.notify_all()
                self.jobs.attachment_condition.wait_for(lambda: "result" in job, timeout=ATTACHMENT_WAIT_SECONDS)
            finally:
                del jobs[job["id"]]
        data = job.get("result")
        if data is None:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "The agent did not send the file.")
        if isinstance(data, str):
            raise ApiError(HTTPStatus.NOT_FOUND, data)
        content_type = attachment_type(name, data)
        self._send_body(data, content_type, {
            "Cache-Control": "no-store",
            # Opened as a page of its own, a file must not run scripts on this site.
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:",
            "X-Content-Type-Options": "nosniff",
            **({"Content-Disposition": "attachment"} if content_type == "application/octet-stream" else {}),
        })

    @route("POST", "/api/agent/v1/attachments")
    def _claim_attachment(self) -> None:
        host = normalize_agent_hostname(self._read_agent_json().get("hostname"))
        with self.jobs.attachment_condition:
            job = self.jobs.attachment_condition.wait_for(
                lambda: next((job for job in self.jobs.attachment_jobs.values()
                              if not job.get("claimed") and job["hostname"] == host), None), timeout=20)
            if job:
                job["claimed"] = True
        self._send_json(HTTPStatus.OK, {"job": {key: job[key] for key in ("id", "session_id", "name")} if job else None})

    @route("POST", "/api/agent/v1/attachments/([0-9a-f]{32})")
    def _add_attachment(self, job_id: str) -> None:
        if self.headers.get_content_type() == "application/json":
            error = self._read_agent_json().get("error")
            result: str | bytes = error[:200] if isinstance(error, str) and error else "Could not read the file."
        else:
            result = self._read_file()
        with self.jobs.attachment_condition:
            job = self.jobs.attachment_jobs.get(job_id)
            if job is None or "result" in job:
                raise ApiError(HTTPStatus.NOT_FOUND, "This request has expired.")
            job["result"] = result
            self.jobs.attachment_condition.notify_all()
        self._send_json(HTTPStatus.OK, {})

    @route("GET", "/api/ui/sessions")
    def _get_sessions(self) -> None:
        report, _ = self._sessions_with_launches()
        self._send_json(HTTPStatus.OK, report)

    @route("GET", "/api/ui/sessions/launch/([0-9a-f]{32})")
    def _get_session_launch(self, job_id: str) -> None:
        with self.jobs.launch_condition:
            self.jobs.expire_launches()
            job = self.jobs.launch_jobs.get(job_id)
            if job is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Launch not found.")
            result = {"state": job["state"], **job.get("result", {})}
        self._send_json(HTTPStatus.OK, result)

    def _resolve_pane_host(
        self, pane: Any, report: dict[str, Any], requested_host: Any = None,
    ) -> str | None:
        if not isinstance(pane, str) or not report["reported_at"]:
            return None
        wanted = normalize_agent_hostname(requested_host, default=None)
        host_times = self.usage.host_reported_at()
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
        with self.jobs.launch_condition:
            return self._sessions_with_launches_locked()

    def _sessions_with_launches_locked(self) -> tuple[dict[str, Any], dict[tuple[str, str], str]]:
        report = self.usage.sessions_snapshot()
        rows = report["sessions"]
        if not report["reported_at"]:
            return report, {}
        host_times = self.usage.host_reported_at()
        self.jobs.expire_launches()
        # A confirmed exit supersedes reports collected before it.
        for job in reversed(self.jobs.launch_jobs.values()):
            job_host = job["hostname"]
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
        for job in self.jobs.launch_jobs.values():
            job_host = job["hostname"]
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
        for job in reversed(self.jobs.launch_jobs.values()):
            row = job.get("launched_session")
            if row is None:
                continue
            job_host = job["hostname"]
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

    @route("POST", "/api/ui/sessions/launch")
    def _queue_session_launch(self) -> None:
        self._require_json_content()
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
                if not isinstance(pane, str) or not re.fullmatch(TMUX_PANE_PATTERN, pane):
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
                if (runtime, model) not in {preset[1:] for preset in self.hub.agent_presets().values()}:
                    raise ValueError("Unknown session model")
                data["model"] = model
            metadata = validate_session_metadata(payload.get("metadata"))
            if metadata:
                data["metadata"] = metadata
        else:
            raise ValueError("Unknown launch action")
        request = {"id": job_id, "action": action, **data}
        if action != "delete_recent_many":
            request["runtime"] = runtime
        fingerprint = sha256(json.dumps({**request, "hostname": requested_host}, sort_keys=True).encode()).digest()
        with self.jobs.launch_condition:
            self.jobs.expire_launches()
            previous = self.jobs.launch_jobs.get(job_id)
            if previous:
                if previous["fingerprint"] == fingerprint:
                    status, result = HTTPStatus.ACCEPTED, {"id": job_id}
                else:
                    status, result = HTTPStatus.CONFLICT, {"error": "This launch ID is already in use."}
            else:
                now = time.monotonic()
                report, _ = self._sessions_with_launches_locked()
                rows = report["sessions"]
                host_times = self.usage.host_reported_at()
                matched_row = None
                target_host = requested_host
                if action == "start":
                    if target_host is None:
                        project_name = data.get("metadata", {}).get("project")
                        target_host = (self.hub.projects.hostname_for_project_name(project_name)
                                       or self.usage.default_hostname())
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
                target_host = target_host or self.usage.default_hostname()
                action_key = (
                    (target_host, action, runtime, data["session_id"])
                    if action not in ("start", "delete_recent_many") else None
                )
                duplicate = next((key for key, job in self.jobs.launch_jobs.items() if action_key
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
                elif sum(job["state"] != "finished" for job in self.jobs.launch_jobs.values()) >= 8:
                    status, result = HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Too many launches are pending."}
                else:
                    self.jobs.launch_jobs[job_id] = {
                        "request": request, "fingerprint": fingerprint, "hostname": target_host,
                        "action_key": action_key, "action": action, "state": "pending",
                        "deadline": now + 45, "expires": now + 600,
                    }
                    if action in ("resume", "close"):
                        self.jobs.launch_jobs[job_id]["session"] = matched_row
                    elif action == "delete_recent_many":
                        self.jobs.launch_jobs[job_id]["sessions"] = list(request["sessions"])
                    elif action == "start":
                        meta = data.get("metadata", {})
                        self.jobs.launch_jobs[job_id]["session"] = {
                            "runtime": runtime, "cwd": directory, "status": "",
                            "hostname": target_host,
                            "name": (session_metadata_title(meta)
                                     or " ".join(FILE_LINK.sub(r"[\1]", prompt).split())[:240] or "New session"),
                            "metadata": meta,
                        }
                    self.jobs.launch_condition.notify_all()
                    status, result = HTTPStatus.ACCEPTED, {"id": job_id}
        self._send_json(status, result)

    @route("POST", "/api/agent/v1/sessions/launch")
    def _agent_session_launch(self) -> None:
        payload = self._read_agent_json()
        agent_host = normalize_agent_hostname(payload.get("hostname"))
        with self.jobs.launch_condition:
            if "id" not in payload:
                def pending_job():
                    self.jobs.expire_launches()
                    return next((job for job in self.jobs.launch_jobs.values()
                                 if job["state"] == "pending" and job["hostname"] == agent_host), None)

                job = self.jobs.launch_condition.wait_for(pending_job, timeout=20)
                if job:
                    job["state"] = "claimed"
                status, result = HTTPStatus.OK, {"job": job.pop("request") if job else None}
            else:
                self.jobs.expire_launches()
                job_id = payload["id"]
                job = self.jobs.launch_jobs.get(job_id) if isinstance(job_id, str) else None
                if job and job["hostname"] != agent_host:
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
                        self.hub.add_launched_session(launched["runtime"], row)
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
                    for launch in self.jobs.launch_jobs.values():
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
                    self.hub.rules.delete_session_rules({t["session_id"] for t in removed})
                    status, result = HTTPStatus.OK, {}
                elif job["action"] == "delete_recent" and payload.get("removed") is True:
                    job.update(state="finished", result={"removed": True}, removed_at=time.time())
                    self.hub.rules.delete_session_rules({job["action_key"][3]})
                    status, result = HTTPStatus.OK, {}
                elif (job["action"] in ("start", "resume") and isinstance(pane, str)
                      and re.fullmatch(TMUX_PANE_PATTERN, pane)
                      and (target is None or isinstance(target, str) and re.fullmatch(r"[0-9]+:%[0-9]+", target))):
                    if job["action"] == "start" and "session" in payload:
                        # Its first request may come before the next session report.
                        self.hub.add_launched_session(job["session"]["runtime"], payload["session"])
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

    @route("GET", "/api/ui/sessions/preview")
    def _get_tmux_preview(self) -> None:
        pane = self.query.get("pane", "")
        report, targets = self._sessions_with_launches()
        target_host = self._resolve_pane_host(pane, report, self.query.get("hostname"))
        if not target_host:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "This tmux session is no longer active."})
            return
        pane_key = (target_host, pane)
        with self.jobs.preview_condition:
            self.jobs.prune_previews()
            target = targets.get(pane_key)
            job = self.jobs.input_jobs.get(pane_key) or self.jobs.preview_jobs.get(pane_key)
            if target and job and job.get("target") != target:
                job = None
            if job is None:
                job = {"id": uuid.uuid4().hex, "hostname": target_host, "pane": pane, "deadline": time.monotonic() + 8}
                if target:
                    job["target"] = target
                self.jobs.preview_jobs[pane_key] = job
                self.jobs.preview_condition.notify_all()
            self.jobs.preview_condition.wait_for(lambda: "result" in job, timeout=6)
            result = job.get("result")
        self._send_json(
            HTTPStatus.OK if result and "screen" in result else HTTPStatus.SERVICE_UNAVAILABLE,
            result or {"error": "Waiting for a terminal snapshot from the agent."},
        )

    @route("POST", "/api/ui/sessions/input")
    def _send_tmux_input(self) -> None:
        self._require_json_content()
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
        with self.jobs.preview_condition:
            self.jobs.prune_previews()
            previous = self.jobs.input_jobs.get(pane_key)
            if previous and "result" not in previous:
                status, result = HTTPStatus.CONFLICT, {"error": "Terminal input is already pending."}
            else:
                job = {"id": uuid.uuid4().hex, "hostname": target_host, "pane": pane, "target": target, **action,
                       "deadline": time.monotonic() + 9}
                self.jobs.input_jobs[pane_key] = job
                self.jobs.preview_condition.notify_all()
                self.jobs.preview_condition.wait_for(lambda: "result" in job, timeout=9)
                result = job.get("result")
                if result and "screen" in result:
                    status = HTTPStatus.OK
                elif result and result.get("not_sent"):
                    status, result = HTTPStatus.SERVICE_UNAVAILABLE, {"error": result["not_sent"]}
                else:
                    status, result = HTTPStatus.SERVICE_UNAVAILABLE, {
                        "error": "Could not confirm input. Check the terminal before sending again.",
                    }
        self._send_json(status, result)

    @route("POST", "/api/agent/v1/tmux/preview")
    def _post_tmux_preview(self) -> None:
        payload = self._read_agent_json()
        agent_host = normalize_agent_hostname(payload.get("hostname"))
        with self.jobs.preview_condition:
            if "id" not in payload:
                def next_job():
                    self.jobs.prune_previews()
                    return next((job for jobs in (self.jobs.input_jobs, self.jobs.preview_jobs) for job in jobs.values()
                                 if not job.get("claimed") and job["hostname"] == agent_host), None)

                job = self.jobs.preview_condition.wait_for(next_job, timeout=20)
                claim = None
                if job:
                    job["claimed"] = True
                    claim = {key: job[key] for key in ("id", "pane", "target", "text", "key")
                             if key in job}
                status, response = HTTPStatus.OK, {"job": claim}
            else:
                self.jobs.prune_previews()
                job = next((job for jobs in (self.jobs.input_jobs, self.jobs.preview_jobs) for job in jobs.values()
                            if job["id"] == payload["id"] and job["hostname"] == agent_host), None)
                cols, rows, screen, target = (payload.get(key) for key in ("cols", "rows", "screen", "target"))
                if not job or not job.get("claimed") or "result" in job:
                    status, response = HTTPStatus.NOT_FOUND, {"error": "Terminal preview expired."}
                elif payload.get("failed") is True:
                    job["result"] = {"error": "The agent could not capture this pane."}
                    not_sent = payload.get("not_sent")
                    if isinstance(not_sent, str):
                        job["result"]["not_sent"] = not_sent[:200]
                    status, response = HTTPStatus.OK, {}
                elif (type(cols) is int and type(rows) is int and isinstance(screen, str)
                      and 1 <= cols <= 1000 and 1 <= rows <= 1000 and cols * rows <= 100000
                      and (target is None or isinstance(target, str) and re.fullmatch(r"[0-9]+:%[0-9]+", target))
                      and ("target" not in job or target == job["target"])):
                    job["result"] = {"cols": cols, "rows": rows, "screen": screen}
                    if target is not None:
                        job["result"]["target"] = target
                    if attachments := valid_attachments(payload.get("attachments")):
                        job["result"]["attachments"] = {**attachments, "hostname": agent_host}
                    status, response = HTTPStatus.OK, {}
                else:
                    status, response = HTTPStatus.BAD_REQUEST, {"error": "Invalid terminal snapshot."}
                if status == HTTPStatus.OK:
                    job["deadline"] = time.monotonic() + 2
                    self.jobs.preview_condition.notify_all()
        self._send_json(status, response)

    @route("POST", "/api/ui/sessions/share")
    def _share_session(self) -> None:
        self._require_json_content()
        payload = self._read_agent_json()
        pane = payload.get("pane")
        report, targets = self._sessions_with_launches()
        target_host = self._resolve_pane_host(pane, report, payload.get("hostname"))
        if not target_host:
            raise ValueError("This tmux session is no longer active.")
        share_job = self.jobs.share_job
        with self.jobs.share_condition:
            self.jobs.expire_share()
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
                self.jobs.share_condition.notify_all()
        self._send_json(HTTPStatus.ACCEPTED, {"id": job_id})

    @route("GET", "/api/ui/sessions/share/([0-9a-f]{32})")
    def _get_session_share(self, job_id: str) -> None:
        with self.jobs.share_condition:
            self.jobs.expire_share()
            if job_id != self.jobs.share_job.get("id"):
                raise ApiError(HTTPStatus.NOT_FOUND, "Terminal share expired.")
            result = self.jobs.share_job.get("result", {})
        self._send_json(HTTPStatus.OK, result)

    @route("POST", "/api/agent/v1/tmux")
    def _agent_session_share(self) -> None:
        payload = self._read_agent_json()
        agent_host = normalize_agent_hostname(payload.get("hostname"))
        share_job = self.jobs.share_job

        def pending() -> bool:
            return share_job.get("state") == "pending" and share_job.get("hostname") == agent_host

        with self.jobs.share_condition:
            self.jobs.expire_share()
            if "id" not in payload:
                self.jobs.share_condition.wait_for(pending, timeout=20)
                self.jobs.expire_share()
                job = None
                if pending():
                    share_job["state"] = "claimed"
                    job = {key: share_job[key] for key in ("id", "pane", "target") if key in share_job}
                response = {"job": job}
            elif payload.get("check") is True:
                response = {"keep": payload["id"] == share_job.get("id") and share_job.get("hostname") == agent_host}
            elif (payload["id"] != share_job.get("id")
                  or share_job.get("hostname") != agent_host
                  or share_job.get("state") == "pending"):
                if payload.get("closed") is not True:
                    raise ApiError(HTTPStatus.NOT_FOUND, "Terminal share expired.")
                response = {}
            else:
                url = payload.get("url")
                if payload.get("closed") is True or payload.get("failed") is True:
                    message = "Terminal share closed." if payload.get("closed") else "The agent could not start the terminal."
                    share_job.update(state="finished", result={"error": message}, deadline=time.monotonic() + 75)
                elif (share_job["state"] == "claimed" and isinstance(url, str)
                      and re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com/[A-Za-z0-9_-]{32}/?", url)):
                    share_job.update(state="active", result={"url": url}, deadline=time.monotonic() + 600)
                else:
                    raise ValueError("Invalid terminal share result.")
                response = {}
        self._send_json(HTTPStatus.OK, response)
