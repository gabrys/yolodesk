"""AI usage and sessions reported by the agents."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from typing import Any

from yolodesk_server.common import (
    AGENT_PRESETS,
    DEFAULT_AGENT_HOSTNAME,
    MODEL_PATTERN,
    OPENROUTER_MODEL_PATTERN,
    SESSION_ID_PATTERN,
    SESSION_RUNTIMES,
    TMUX_PANE_PATTERN,
    normalize_agent_hostname,
    session_metadata_title,
    validate_session_metadata,
)
from yolodesk_server.openrouter import DEFAULT_OPENROUTER_WEEKLY_BUDGET_USD

USAGE_REFRESH_SECONDS = 15.0
# How far ahead of this server's clock an agent's measurement may be.
AGENT_CLOCK_SKEW_SECONDS = 30.0
USAGE_MAX_STALE_SECONDS = 12 * 60.0
# A host counts as active while its agent (reporting every 15s) has reported
# within this window.
HOST_ACTIVE_SECONDS = 120.0


def _valid_score(score: Any) -> bool:
    """A pace score: None or a finite number of percentage points."""
    return score is None or (type(score) in (int, float) and -1e9 <= score <= 1e9)


# History resolution in %: about 1 px of the 52 px tall chart.
USAGE_HISTORY_STEP = 2
# Dips of at most this many % below the last stored value are ignored.
USAGE_HISTORY_DIP_TOLERANCE = 2
# Reset times jitter (Claude's come from text); round them to tell windows apart.
USAGE_HISTORY_END_ROUNDING = 600
USAGE_HISTORY_KEEP_SECONDS = 60 * 24 * 3600


def append_usage_point(points: list[list[int]], percent: float, minute: int) -> None:
    """
    Add a measurement to a [[%, minutes since window start], ...]
    series, read as steps: each value holds until the next point.

    % is rounded down to USAGE_HISTORY_STEP and only changes are kept,
    plus a final point marking the latest measurement, so a
    non-decreasing series has at most 100 / USAGE_HISTORY_STEP + 2
    points. A dip of up to USAGE_HISTORY_DIP_TOLERANCE below the last
    stored value keeps that value (Agy's % jitters); larger decreases
    are kept like any other change.
    """
    whole = int(max(0.0, min(100.0, float(percent))) + 0.5)
    value = whole // USAGE_HISTORY_STEP * USAGE_HISTORY_STEP
    if points and 0 < points[-1][0] - whole <= USAGE_HISTORY_DIP_TOLERANCE:
        value = points[-1][0]
    if points and (
        # Same minute (or the clock went back): the newer value wins.
        points[-1][1] >= minute
        # The last point only marks the latest measurement.
        or (len(points) >= 2 and points[-1][0] == points[-2][0])
    ):
        minute = max(minute, points[-1][1])
        points.pop()
    points.append([value, minute])


class UsageHistory:
    """
    Usage over each window behind the AI usage charts, from the reports
    of every agent: one SQLite row per provider, model group and window,
    its series in the compact form append_usage_point keeps. Agents that
    share a quota add to the same series.
    """

    def __init__(self, path: Path | str) -> None:
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self._pruned_at = 0.0
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS usage_series (
                provider     TEXT    NOT NULL,
                model_group  TEXT    NOT NULL,
                label        TEXT    NOT NULL,
                window_end   INTEGER NOT NULL,  -- reset, unix s, rounded
                window_start INTEGER NOT NULL,  -- unix s
                step         INTEGER NOT NULL,  -- % resolution of points
                points       TEXT    NOT NULL,  -- JSON [[%, minute], ...]
                changed_at   INTEGER NOT NULL,  -- unix s
                PRIMARY KEY (provider, model_group, label, window_end)
            ) WITHOUT ROWID"""
        )
        self._db.commit()

    @staticmethod
    def window_bounds(window: dict[str, Any]) -> tuple[int, int] | None:
        """(start, rounded end) in unix s from a reported window; None if unknown."""
        span, reset = window.get("duration_s"), window.get("window_reset")
        if type(span) is not int or not 0 < span <= 366 * 24 * 3600 or not isinstance(reset, str):
            return None
        try:
            parsed = datetime.fromisoformat(reset)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        rounding = USAGE_HISTORY_END_ROUNDING
        end = round(parsed.timestamp() / rounding) * rounding
        return end - span, end

    def record(
        self, provider: str, group: str, window: dict[str, Any], measured_at: float,
    ) -> None:
        """Add a reported window's measurement taken at `measured_at` to its series."""
        bounds = self.window_bounds(window)
        used = window.get("used_percent")
        label = window.get("label")
        if bounds is None or type(used) not in (int, float) or not isinstance(label, str):
            return
        start, end = bounds
        minute = int(min(max(measured_at - start, 0), end - start) // 60)
        key = (provider, group, label, end)
        with self._lock:
            row = self._db.execute(
                "SELECT step, points FROM usage_series WHERE provider = ?"
                " AND model_group = ? AND label = ? AND window_end = ?",
                key,
            ).fetchone()
            points = json.loads(row[1]) if row and row[0] == USAGE_HISTORY_STEP else []
            # Another agent already reported a later measurement.
            if points and minute < points[-1][1]:
                return
            before = [list(point) for point in points]
            append_usage_point(points, used, minute)
            if points != before:
                with self._db:
                    self._db.execute(
                        "INSERT OR REPLACE INTO usage_series VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (*key, start, USAGE_HISTORY_STEP,
                         json.dumps(points, separators=(",", ":")), int(measured_at)),
                    )
            self._prune(measured_at)

    def series(self, provider: str, group: str, window: dict[str, Any]) -> dict[str, Any] | None:
        """The reported window's series as {"start", "end", "points"}; None if none."""
        bounds = self.window_bounds(window)
        if bounds is None or not isinstance(window.get("label"), str):
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT window_start, window_end, points FROM usage_series WHERE provider = ?"
                " AND model_group = ? AND label = ? AND window_end = ? AND step = ?",
                (provider, group, window["label"], bounds[1], USAGE_HISTORY_STEP),
            ).fetchone()
        if row is None:
            return None

        def iso(value: int) -> str:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()

        return {"start": iso(row[0]), "end": iso(row[1]), "points": json.loads(row[2])}

    def _prune(self, now: float) -> None:
        if now - self._pruned_at < 3600:
            return
        self._pruned_at = now
        with self._db:
            self._db.execute(
                "DELETE FROM usage_series WHERE window_end < ?",
                (int(now - USAGE_HISTORY_KEEP_SECONDS),),
            )


class UsageCache:
    """Store remote usage measurements for the UI and reviewer."""

    def __init__(
        self, path: Path | None = None, *, clock: Any = time.time,
        history: UsageHistory | None = None,
    ) -> None:
        self.path = path
        self.history = history
        # OpenRouter has no weekly quota: its spending is shown against this budget in USD.
        self.openrouter_budget: Any = lambda: DEFAULT_OPENROUTER_WEEKLY_BUDGET_USD
        self._clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {"measured_at": 0, "providers": {}, "hosts": {}}
        if path is not None:
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                loaded = None
            if isinstance(loaded, dict):
                self._state = self._upgrade_state(loaded)

    @staticmethod
    def _upgrade_state(state: dict[str, Any]) -> dict[str, Any]:
        if isinstance(state.get("hosts"), dict):
            return state
        measured_at = state.get("measured_at", 0)
        providers = state.get("providers") if isinstance(state.get("providers"), dict) else {}
        hosts: dict[str, Any] = {}
        if measured_at or providers or "sessions" in state:
            entry: dict[str, Any] = {"measured_at": measured_at, "providers": providers}
            if "sessions" in state and isinstance(state["sessions"], list):
                entry["sessions"] = [
                    {**row, "hostname": row.get("hostname") or DEFAULT_AGENT_HOSTNAME}
                    for row in state["sessions"] if isinstance(row, dict)
                ]
            hosts[DEFAULT_AGENT_HOSTNAME] = entry
        return {"measured_at": measured_at, "providers": providers, "hosts": hosts}

    @staticmethod
    def _usage_measured_at(host_state: dict[str, Any]) -> float:
        """When the host measured its usage; state saved by older versions has one time for all."""
        return host_state.get("usage_measured_at", host_state.get("measured_at", 0))

    @staticmethod
    def _merge_providers(hosts: dict[str, dict[str, Any]]) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        ordered = sorted(hosts.values(), key=UsageCache._usage_measured_at)
        for host_state in ordered:
            for key, record in host_state.get("providers", {}).items():
                existing = merged.get(key)
                good = record.get("good")
                if existing and existing.get("good"):
                    prev_good = existing["good"]
                    if good is None or prev_good.get("measured_at", 0) > good.get("measured_at", 0):
                        good = prev_good
                merged[key] = {
                    "name": record["name"],
                    "error": record["error"],
                    "good": good,
                }
        return merged

    def _with_openrouter_budget(self, provider: dict[str, Any]) -> dict[str, Any]:
        """The provider with its weekly spending turned into a percentage of the budget."""
        budget = self.openrouter_budget()
        groups = []
        for group in provider["groups"]:
            windows, scores = [], []
            for window in group["windows"]:
                spent = window.get("spent_usd")
                if type(spent) in (int, float) and spent >= 0:
                    used = min(100.0, spent / budget * 100)
                    window = {**window, "used_percent": int(used + 0.5), "budget_usd": budget}
                    if type(window.get("expected_percent")) in (int, float):
                        scores.append(used - window["expected_percent"])
                windows.append(window)
            groups.append({**group, "windows": windows, **({"score": max(scores)} if scores else {})})
        return {**provider, "groups": groups}

    def openrouter_models(self) -> list[str]:
        """Models the active hosts can start on OpenRouter."""
        now = self._clock()
        with self._lock:
            hosts = list(self._state.get("hosts", {}).values())
        return sorted({
            model for host_state in hosts if now - host_state.get("measured_at", 0) < HOST_ACTIVE_SECONDS
            for model in host_state.get("openrouter_models", [])
        }, key=lambda model: model.lstrip("~"))

    def ingest(self, data: dict[str, Any], *, sessions: list | None = None) -> None:
        hostname = normalize_agent_hostname(data.get("hostname"))
        measured_at = data.get("measured_at")
        if (
            type(measured_at) not in (int, float)
            or not 0 < measured_at <= self._clock() + AGENT_CLOCK_SKEW_SECONDS
        ):
            raise ValueError("Invalid measurement timestamp")
        # Usage is measured apart from the sessions: None before the first measurement.
        if "usage_measured_at" not in data:
            raise ValueError("Missing usage measurement timestamp; update Yolodesk Agent")
        usage_measured_at = data["usage_measured_at"]
        if usage_measured_at is not None and (
            type(usage_measured_at) not in (int, float)
            or not 0 < usage_measured_at <= self._clock() + AGENT_CLOCK_SKEW_SECONDS
        ):
            raise ValueError("Invalid usage measurement timestamp")
        providers = data.get("providers") if usage_measured_at is not None else {}
        if not isinstance(providers, dict) or (usage_measured_at is not None and not providers):
            raise ValueError("Expected usage providers")
        for provider in providers.values():
            if not isinstance(provider, dict) or not isinstance(provider.get("name"), str):
                raise ValueError("Invalid usage provider")
            groups, error = provider.get("groups"), provider.get("error")
            if (
                not isinstance(groups, list)
                or any(not isinstance(group, dict) or not isinstance(group.get("windows"), list)
                       or any(not isinstance(window, dict) for window in group["windows"])
                       or ("models" in group and (not isinstance(group["models"], list) or any(
                           not isinstance(model, str) for model in group["models"])))
                       or not _valid_score(group.get("score"))
                       for group in groups)
                or (error is not None and not isinstance(error, str))
            ):
                raise ValueError("Invalid usage provider data")

        local_models = data.get("local_models", [])
        if (not isinstance(local_models, list) or len(local_models) > 16
                or any(not isinstance(model, str) or not re.fullmatch(MODEL_PATTERN, model)
                       for model in local_models)):
            raise ValueError("Invalid local models")
        openrouter_models = data.get("openrouter_models", [])
        if (not isinstance(openrouter_models, list) or len(openrouter_models) > 3000
                or any(not isinstance(model, str) or len(model) > 100
                       or not re.fullmatch(OPENROUTER_MODEL_PATTERN, model) for model in openrouter_models)):
            raise ValueError("Invalid OpenRouter models")
        # None: what is installed there is not known.
        runtimes = data.get("runtimes")
        if runtimes is not None and (
            not isinstance(runtimes, list) or any(runtime not in SESSION_RUNTIMES for runtime in runtimes)
        ):
            raise ValueError("Invalid runtimes")

        if "openrouter" in providers:
            providers = {**providers, "openrouter": self._with_openrouter_budget(providers["openrouter"])}

        with self._lock:
            hosts = dict(self._state.get("hosts", {}))
            prev_host = hosts.get(hostname, {"measured_at": 0, "providers": {}})
            if measured_at <= prev_host.get("measured_at", 0):
                return
            records = dict(prev_host.get("providers", {}))
            prev_usage_at = self._usage_measured_at(prev_host)
            if usage_measured_at is None or usage_measured_at <= prev_usage_at:
                # Nothing new: agents repeat the last usage until the next measurement.
                usage_measured_at, providers = prev_usage_at, {}
            for key, provider in providers.items():
                good = records.get(key, {}).get("good")
                if not provider.get("error") and provider["groups"]:
                    good = {"measured_at": usage_measured_at, "provider": provider}
                records[key] = {
                    "name": provider["name"],
                    "error": provider.get("error") or "No usage data returned",
                    "good": good,
                }
            host_state: dict[str, Any] = {
                "measured_at": measured_at, "usage_measured_at": usage_measured_at, "providers": records,
                "local_models": local_models, "runtimes": runtimes, "openrouter_models": openrouter_models,
                "files": data.get("files") is True,
            }
            if sessions is not None:
                host_state["sessions"] = [
                    ({**row, "hostname": hostname} if hostname != DEFAULT_AGENT_HOSTNAME else dict(row))
                    for row in sessions
                ]
            elif "sessions" in prev_host:
                host_state["sessions"] = prev_host["sessions"]
            hosts[hostname] = host_state
            state = {
                "measured_at": max(h.get("measured_at", 0) for h in hosts.values()),
                "providers": self._merge_providers(hosts),
                "hosts": hosts,
            }
            if self.path is not None:
                self._persist(self.path, state)
            self._state = state
            if self.history is not None:
                self._record_history(providers, usage_measured_at)

    def _record_history(self, providers: dict[str, Any], measured_at: float) -> None:
        for key, provider in providers.items():
            if provider.get("error"):
                continue
            for group in provider["groups"]:
                if not isinstance(group.get("name"), str):
                    continue
                for window in group["windows"]:
                    try:
                        self.history.record(key, group["name"], window, measured_at)
                    except (sqlite3.Error, ValueError, TypeError) as exc:
                        print(f"Usage history: cannot record {key}/{group['name']}: {exc}", flush=True)

    def ingest_report(self, data: dict[str, Any]) -> None:
        sessions = data.get("sessions")
        if not isinstance(sessions, list):
            raise ValueError("Expected a list of sessions")
        rows = []
        for session in sessions:
            if not isinstance(session, dict):
                raise ValueError("Invalid session")
            row = {key: session.get(key) for key in ("runtime", "cwd", "name", "status", "updated_at")}
            pane = session.get("tmux_pane")
            if (
                row["runtime"] not in SESSION_RUNTIMES
                or any(not isinstance(row[key], str) or len(row[key]) > limit
                       for key, limit in (("cwd", 4096), ("name", 240), ("status", 80)))
                or type(row["updated_at"]) not in (int, float)
                or not 0 < row["updated_at"] <= 253402300799
                or (pane is not None and (
                    not isinstance(pane, str) or re.fullmatch(TMUX_PANE_PATTERN, pane) is None
                ))
            ):
                raise ValueError("Invalid session metadata")
            if pane is not None:
                row["tmux_pane"] = pane
                activity = session.get("activity")
                if activity in ("working", "ready", "waiting_for_input", "waiting_for_approval"):
                    row["activity"] = activity
            identifier = session.get("session_id")
            if identifier is not None:
                if not isinstance(identifier, str) or not re.fullmatch(SESSION_ID_PATTERN, identifier):
                    raise ValueError("Invalid session ID")
                row["session_id"] = identifier
            directories = session.get("directories")
            if directories is not None:
                if (not isinstance(directories, list) or len(directories) > 16
                        or any(not isinstance(path, str) or not path or len(path) > 4096 or "\0" in path
                               for path in directories)):
                    raise ValueError("Invalid session directories")
                row["directories"] = directories
            row["metadata"] = validate_session_metadata(session.get("metadata"))
            meta_title = session_metadata_title(row["metadata"])
            if meta_title:
                row["name"] = meta_title
            rows.append(row)
        rows.sort(key=lambda row: row["updated_at"], reverse=True)
        self.ingest(data, sessions=rows)

    def host_reported_at(self) -> dict[str, float]:
        with self._lock:
            return {
                hostname: host_state["measured_at"]
                for hostname, host_state in self._state.get("hosts", {}).items()
                if "sessions" in host_state
            }

    def host_accepts_files(self, hostname: str) -> bool:
        """Whether the host's agent is new enough to put files into messages."""
        with self._lock:
            return bool(self._state.get("hosts", {}).get(hostname, {}).get("files"))

    def known_hosts(self) -> list[str]:
        with self._lock:
            return sorted(
                hostname for hostname, host_state in self._state.get("hosts", {}).items()
                if host_state.get("measured_at", 0) > 0
            )

    def active_hosts(self) -> list[str]:
        with self._lock:
            now = self._clock()
            return sorted(
                hostname for hostname, host_state in self._state.get("hosts", {}).items()
                if host_state.get("measured_at", 0) > 0
                and now - host_state["measured_at"] < HOST_ACTIVE_SECONDS
            )

    def measured_hosts(self) -> list[str]:
        """Active hosts whose reports already include usage: an agent's first ones do not."""
        active = self.active_hosts()
        with self._lock:
            hosts = self._state.get("hosts", {})
            return [hostname for hostname in active if self._usage_measured_at(hosts[hostname]) > 0]

    def measured_since_login(self, hostname: str, provider: str, wait: dict[str, float]) -> bool:
        """Whether the host measured the provider after a login, given ManagedVM._usage_wait()."""
        if not wait:
            return False
        with self._lock:
            host_state = self._state.get("hosts", {}).get(hostname, {})
        good = host_state.get("providers", {}).get(provider, {}).get("good") or {}
        return (self._usage_measured_at(host_state) >= wait["signed_in_at"]
                or good.get("measured_at", 0) >= wait["usage_since"])

    def default_hostname(self) -> str:
        with self._lock:
            hosts = self._state.get("hosts", {})
            with_sessions = [
                (h_state.get("measured_at", 0), h_name)
                for h_name, h_state in hosts.items()
                if "sessions" in h_state
            ]
            if with_sessions:
                return max(with_sessions)[1]
            any_hosts = [
                (h_state.get("measured_at", 0), h_name)
                for h_name, h_state in hosts.items()
                if h_state.get("measured_at", 0) > 0
            ]
            if any_hosts:
                return max(any_hosts)[1]
            return DEFAULT_AGENT_HOSTNAME

    def sessions_snapshot(self) -> dict[str, Any]:
        with self._lock:
            hosts = self._state.get("hosts", {})
            host_times = {
                hostname: host_state["measured_at"]
                for hostname, host_state in hosts.items()
                if "sessions" in host_state
            }
            if not host_times:
                return {"reported_at": None, "sessions": []}
            now = self._clock()
            fresh = [h for h, ts in host_times.items() if now - ts < HOST_ACTIVE_SECONDS]
            selected = fresh if fresh else list(host_times.keys())
            merged: list[dict[str, Any]] = []
            for hostname in selected:
                for row in hosts[hostname].get("sessions", []):
                    if hostname != DEFAULT_AGENT_HOSTNAME and "hostname" not in row:
                        merged.append({**row, "hostname": hostname})
                    else:
                        merged.append(row)
            merged.sort(key=lambda row: row["updated_at"], reverse=True)
            return {
                "reported_at": max(host_times.values()),
                "sessions": merged,
            }

    @staticmethod
    def _persist(path: Path, state: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            dir=path.parent, mode="w", encoding="utf-8", delete=False,
        )
        temp = Path(handle.name)
        try:
            with handle:
                json.dump(state, handle, allow_nan=False)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

    def _with_history(self, key: str, group: dict[str, Any]) -> dict[str, Any]:
        """The group with each window's series from the history store as "history"."""
        windows = []
        for window in group["windows"]:
            window = dict(window)
            if isinstance(group.get("name"), str):
                try:
                    series = self.history.series(key, group["name"], window)
                except (sqlite3.Error, ValueError, TypeError):
                    series = None
                if series is not None:
                    window["history"] = series
            windows.append(window)
        return {**group, "windows": windows}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            records = self._state["providers"]
            hosts = self._state.get("hosts", {})
        now = self._clock()
        active = [
            host_state for host_state in hosts.values()
            if now - host_state.get("measured_at", 0) < HOST_ACTIVE_SECONDS
        ]
        local_models = sorted({model for host_state in active for model in host_state.get("local_models", [])})
        # None unless every active host says what it has installed.
        runtimes = None
        if active and all(host_state.get("runtimes") is not None for host_state in active):
            runtimes = sorted({runtime for host_state in active for runtime in host_state["runtimes"]})
        provider_runtimes = {provider: runtime for provider, runtime, _ in AGENT_PRESETS.values()}
        providers = {}
        newest = 0
        for key, record in records.items():
            if runtimes is not None and key in provider_runtimes and provider_runtimes[key] not in runtimes:
                continue  # not installed on any active host
            good = record["good"]
            if good is not None and now - good["measured_at"] <= USAGE_MAX_STALE_SECONDS:
                newest = max(newest, good["measured_at"])
                provider = good["provider"]
                groups = provider["groups"]
                if self.history is not None:
                    groups = [self._with_history(key, group) for group in groups]
                providers[key] = {"name": provider["name"], "groups": groups, "error": None}
            else:
                providers[key] = {
                    "name": record["name"],
                    "groups": [],
                    "error": "No recent measurements" if good else record["error"],
                }
        return {
            "data": {"providers": providers} if providers else None,
            "local_models": local_models,
            "runtimes": runtimes,
            "files": any(host_state.get("files") for host_state in active),
            "error": None if providers else "Waiting for the first measurement from Yolodesk Agent",
            "updated_at": datetime.fromtimestamp(newest, timezone.utc).isoformat() if newest else None,
            "loading": False,
            "interval": USAGE_REFRESH_SECONDS,
        }
