"""HTTP API of approvals: AAP requests, decisions, rules, scripts and AI review jobs."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from yolodesk_server.aap import AAP_ERROR_MESSAGES, aap_view
from yolodesk_server.api import ApiError, ApiHandler, route
from yolodesk_server.common import normalize_agent_hostname, parse_timeout_seconds
from yolodesk_server.rules import Rule


class ApprovalsApi(ApiHandler):
    # --- AAP, called by the agents' hooks

    @route("POST", "/api/aap/v1/requests")
    def _aap_create(self) -> None:
        idem = self._aap_idempotency_key()
        if idem is None:
            return
        payload = self._aap_read_json()
        if payload is None:
            return
        if not payload.get("tool"):
            self._aap_error(HTTPStatus.BAD_REQUEST, "missing_tool", "The tool field is required.", param="tool")
            return
        if getattr(self.server, "guest_only", False) and self.vm_manager is not None:
            source_host = self.vm_manager.hostname_for_internal_token(self._guest_token())
            if source_host:
                ctx = dict(payload.get("context") or {}) if isinstance(payload.get("context"), dict) else {}
                ctx["source_host"] = source_host
                payload = {**payload, "context": ctx}
        try:
            record, status = self.hub.create_request(payload, idem)
        except ValueError as exc:
            if str(exc) == "idempotency_conflict":
                self._aap_error(HTTPStatus.CONFLICT, "idempotency_conflict",
                                AAP_ERROR_MESSAGES["idempotency_conflict"])
            else:
                self._aap_error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
            return
        self._send_json(status, aap_view(record))

    @route("GET", "/api/aap/v1/requests/(.*)")
    def _aap_get(self, req_id: str) -> None:
        # AAP sends a Duration ("30s"); bare seconds ("25") still work.
        wait_sec = parse_timeout_seconds(self.query["wait"], default=0.0) if "wait" in self.query else 0.0
        record = self.hub.get_request(req_id, wait_sec=wait_sec)
        if record is None:
            self._aap_error(HTTPStatus.NOT_FOUND, "request_not_found", AAP_ERROR_MESSAGES["request_not_found"])
        else:
            self._send_json(HTTPStatus.OK, aap_view(record))

    @route("DELETE", "/api/aap/v1/requests/(.*)")
    def _aap_cancel(self, req_id: str) -> None:
        record = self.hub.cancel_request(req_id)
        if record is None:
            self._aap_error(HTTPStatus.NOT_FOUND, "request_not_found", AAP_ERROR_MESSAGES["request_not_found"])
        elif record["status"] != "cancelled":
            self._aap_error(HTTPStatus.CONFLICT, "already_terminal", AAP_ERROR_MESSAGES["already_terminal"])
        else:
            self._send_json(HTTPStatus.OK, aap_view(record))

    @route("POST", "/api/aap/v1/requests/(.*)/consume")
    def _aap_consume(self, req_id: str) -> None:
        idem = self._aap_idempotency_key()
        if idem is not None:
            self._aap_hub_result(*self.hub.consume_request(req_id, idem))

    @route("POST", "/api/aap/v1/requests/(.*)/outcome")
    def _aap_outcome(self, req_id: str) -> None:
        payload = self._aap_read_json()
        if payload is not None:
            self._aap_hub_result(*self.hub.report_outcome(req_id, payload))

    def _aap_hub_result(self, record: dict[str, Any] | None, status: int, error: str | None) -> None:
        if error is not None:
            self._aap_error(status, error, AAP_ERROR_MESSAGES.get(error, error))
        else:
            self._send_json(status, aap_view(record))

    def _aap_idempotency_key(self) -> str | None:
        idem = self.headers.get("Idempotency-Key", "").strip()
        if not idem:
            self._aap_error(
                HTTPStatus.BAD_REQUEST, "missing_idempotency_key",
                "The Idempotency-Key header is required.", param="Idempotency-Key",
            )
            return None
        return idem

    def _aap_read_json(self) -> dict[str, Any] | None:
        try:
            return self._read_json()
        except ValueError:
            self._aap_error(HTTPStatus.BAD_REQUEST, "invalid_json", "The request body must be a JSON object.")
            return None

    # --- Decisions and rules in the Web UI

    @route("POST", "/api/ui/requests/(.*)/review")
    def _review_request(self, req_id: str) -> None:
        payload = self._read_json()
        self._send_request(self.hub.review_request(req_id=req_id, sub_index=payload.get("sub_index")))

    @route("POST", "/api/ui/requests/(.*)/decision")
    def _decide_request(self, req_id: str) -> None:
        payload = self._read_json()
        self._send_request(self.hub.decide_request(
            req_id=req_id,
            decision_status=str(payload.get("decision") or ""),
            reason=str(payload.get("reason") or ""),
            allow_always=payload.get("allow_always"),
            prefix=str(payload.get("prefix") or ""),
            sub_index=payload.get("sub_index"),
            lazy=bool(payload.get("lazy")),
            scope=str(payload.get("scope") or "all"),
        ))

    @route("POST", "/api/ui/requests/(.*)/rule-check")
    def _check_rule_text(self, req_id: str) -> None:
        payload = self._read_json()
        matches = self.hub.rule_matches_request(req_id, str(payload.get("prefix") or ""), payload.get("sub_index"))
        if matches is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "request_not_found")
        self._send_json(HTTPStatus.OK, {"matches": matches})

    def _send_request(self, record: dict[str, Any] | None) -> None:
        if record is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "request_not_found")
        self._send_json(HTTPStatus.OK, record)

    @route("POST", "/api/ui/rules")
    def _add_rule(self) -> None:
        rule = self.hub.rules.add_rule(Rule.from_dict(self._read_json()))
        self._send_json(HTTPStatus.CREATED, rule.to_dict())

    @route("PUT", "/api/ui/rules/(.*)")
    def _update_rule(self, rule_id: str) -> None:
        payload = self._read_json()
        updated = self.hub.rules.update_rule(
            rule_id=rule_id,
            action=payload.get("action"),
            prefix=payload.get("prefix"),
            arguments=payload.get("arguments"),
            mode=payload.get("mode"),
            reason=payload.get("reason"),
            project=payload.get("project"),
            session=payload.get("session"),
        )
        if updated is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "rule_not_found")
        self._send_json(HTTPStatus.OK, updated.to_dict())

    @route("DELETE", "/api/ui/rules/(.*)")
    def _delete_rule(self, rule_id: str) -> None:
        if not self.hub.rules.delete_rule(rule_id):
            raise ApiError(HTTPStatus.NOT_FOUND, "rule_not_found")
        self._send_json(HTTPStatus.OK, {"deleted": rule_id})

    # --- Scripts sent with yscript, and AI review jobs

    @route("DELETE", "/api/ui/scripts/(.*)")
    def _revoke_script(self, script_id: str) -> None:
        if not self.hub.revoke_script(script_id):
            raise ApiError(HTTPStatus.NOT_FOUND, "script_not_found")
        self._send_json(HTTPStatus.OK, {"deleted": script_id})

    @route("POST", "/api/agent/v1/scripts/review")
    def _submit_script(self) -> None:
        payload = self._read_agent_json(1024)  # JSON may escape every character
        self._send_json(HTTPStatus.OK, self.hub.submit_script(
            payload.get("code"), payload.get("cwd"), payload.get("path"),
            normalize_agent_hostname(payload.get("hostname"), default=None),
        ))

    @route("POST", "/api/agent/v1/scripts/appeal")
    def _appeal_script(self) -> None:
        payload = self._read_agent_json()
        self._send_json(HTTPStatus.OK, self.hub.appeal_script(payload.get("id"), payload.get("justification")))

    @route("POST", "/api/agent/v1/scripts/status")
    def _script_status(self) -> None:
        payload = self._read_agent_json()
        self._send_json(HTTPStatus.OK, self.hub.script_status(payload.get("id"), payload.get("wait")))

    @route("POST", "/api/agent/v1/scripts/get")
    def _fetch_script(self) -> None:
        code = self.hub.fetch_script(self._read_agent_json().get("id"))
        if code is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "the script is not accepted, or has expired")
        self._send_json(HTTPStatus.OK, {"code": code})

    @route("POST", "/api/agent/v1/jobs/claim")
    def _claim_review_job(self) -> None:
        agent_host = normalize_agent_hostname(self._read_json().get("hostname"))
        try:
            job = self.hub.claim_review_job(hostname=agent_host)
        except OSError as exc:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "review_queue_unavailable") from exc
        self._send_json(HTTPStatus.OK, {"job": job})

    @route("PUT", "/api/agent/v1/jobs/([0-9a-f]{32})/result")
    def _submit_review_result(self, job_id: str) -> None:
        payload = self._read_agent_json()
        try:
            status = self.hub.submit_review_result(job_id, payload)
        except OSError as exc:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "review_queue_unavailable") from exc
        self._send_json(status, {"status": status.phrase})
