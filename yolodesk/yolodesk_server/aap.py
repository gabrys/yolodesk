"""The AAP (Agent Approval Protocol) view of requests."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from yolodesk_server.common import _datetime_to_iso, _iso_to_datetime, parse_timeout_seconds

TERMINAL_STATUSES = {"approved", "denied", "expired", "cancelled"}
# An approved decision must be consumed (the call started) within this window.
AAP_APPROVAL_VALIDITY_SECONDS = 600.0
# AAP ErrorResponse: HTTP status -> error type, and default messages per code.
AAP_ERROR_TYPES = {
    400: "invalid_request",
    401: "authentication",
    403: "authorization",
    404: "not_found",
    409: "conflict",
    422: "invalid_request",
    429: "rate_limit",
    500: "internal",
    503: "dependency",
}
AAP_ERROR_MESSAGES = {
    "request_not_found": "No approval request with this id.",
    "idempotency_conflict": "This Idempotency-Key was already used with a different request body.",
    "not_approved": "The request is pending, denied, expired or cancelled.",
    "approval_expired": "The request is approved, but decision.expires_at has passed.",
    "already_terminal": "The request already has a decision and cannot be cancelled.",
    "already_consumed": "Another execution attempt consumed this approval.",
    "not_consumed": "The approval must be consumed before an outcome is reported.",
    "outcome_conflict": "A different outcome was already reported for this request.",
    "unknown_field": "Only status and note are allowed.",
    "invalid_status": "status must be succeeded or failed.",
    "invalid_note": "note must be a string of 1 to 1000 characters.",
}


def aap_approval_expires_at(decided_at: str) -> str:
    """When an approved decision stops being usable for consume (AAP expires_at)."""
    return _datetime_to_iso(_iso_to_datetime(decided_at) + timedelta(seconds=AAP_APPROVAL_VALIDITY_SECONDS))


def aap_view(record: dict[str, Any]) -> dict[str, Any]:
    """Project an internal request record onto the AAP ApprovalRequest schema.

    The schema forbids extra properties, so UI-only fields stay out; the tool
    name is returned exactly as submitted, and decision.reason becomes note.
    """
    view: dict[str, Any] = {
        "id": record["id"],
        "tool": record.get("raw_tool") or record["tool"],
        "arguments": record.get("arguments") or {},
        "timeout": record.get("timeout") or "604800s",
        "status": record["status"],
        "created_at": record["created_at"],
        "deadline_at": _datetime_to_iso(
            _iso_to_datetime(record["created_at"])
            + timedelta(seconds=parse_timeout_seconds(record.get("timeout")))
        ),
    }
    if record.get("server"):
        view["server"] = record["server"]
    if record.get("agent_reasoning"):
        view["agent_reasoning"] = record["agent_reasoning"]
    # source_host is added server-side for guest VMs; aap rejects a response
    # whose context differs from what it sent, so keep it internal.
    context = {k: v for k, v in (record.get("context") or {}).items() if k != "source_host"}
    if context:
        view["context"] = context
    decision = record.get("decision")
    if record["status"] != "pending" and decision:
        out: dict[str, Any] = {"status": decision["status"], "decided_at": decision["decided_at"]}
        if decision.get("reason"):
            out["note"] = decision["reason"]
        if decision["status"] == "approved":
            out["expires_at"] = aap_approval_expires_at(decision["decided_at"])
        view["decision"] = out
    consumption = record.get("consumption")
    if record["status"] == "approved" and consumption:
        view["consumption"] = consumption
    return view
