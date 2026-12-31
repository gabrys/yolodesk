#!/usr/bin/env python3
"""
AI Usage Monitor — Codex, Claude Code, Antigravity, Copilot CLI, OpenRouter.

Python 3.9+, standard library only.

Usage:
    python3 ai_usage.py
    python3 ai_usage.py --once
    python3 ai_usage.py --json
    python3 ai_usage.py --only codex
    python3 ai_usage.py --interval 60
"""

import argparse
import calendar
import datetime as dt
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


# ------------------------------------------------------------
# Configuration
# ------------------------------------------------------------

REFRESH_INTERVAL = 30
TERMINAL_TITLE = "AI usage"
CODEX_TIMEOUT = 20
CLAUDE_TIMEOUT = 60
AGY_TIMEOUT = 60
AGY_LOGIN_PROMPT = "Authentication required"
COPILOT_TIMEOUT = 30
OPENROUTER_TIMEOUT = 20
OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"

FIVE_HOURS = dt.timedelta(hours=5)
SIX_HOURS = dt.timedelta(hours=6)
FIVE_HOUR_SHIFT = dt.timedelta(minutes=15)
ONE_WEEK = dt.timedelta(days=7)
EIGHT_DAYS = dt.timedelta(days=8)
ONE_WEEK_SHIFT = dt.timedelta(hours=6)
STALE_MAX_AGE = dt.timedelta(minutes=12)

# Temporary pacing overrides: virtual duration and shift past reset.
WINDOW_OVERRIDES = {
    FIVE_HOURS: (SIX_HOURS, FIVE_HOUR_SHIFT),
    ONE_WEEK: (EIGHT_DAYS, ONE_WEEK_SHIFT),
}

ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[90m",
    "light": "\033[37m",
    "red": "\033[91m",
    "codex": "\033[94m",
    "claude": "\033[95m",
    "agy": "\033[92m",
    "copilot": "\033[96m",
    "openrouter": "\033[93m",
}


# ------------------------------------------------------------
# Data models
# ------------------------------------------------------------

@dataclass
class UsageWindow:
    label: str
    used: Optional[float]
    reset: Optional[dt.datetime] = None
    reset_text: Optional[str] = None
    duration: Optional[dt.timedelta] = None
    disabled: bool = False
    # Spending in USD, for a provider without a quota of its own. Yolodesk
    # turns it into a percentage of the weekly budget set there.
    spent_usd: Optional[float] = None

    def expected(self, now, deadline=None):
        """
        Percentage of the window that has elapsed.

        Usage above this value is ahead of schedule.
        None when the reset time or duration is unknown.
        """
        if self.reset is None or not self.duration:
            return None

        # Temporary: extend 5h -> 6h (+15m past reset) and
        # 7d -> 8d (+6h past reset) for progress pacing.
        duration, shift = WINDOW_OVERRIDES.get(
            self.duration, (self.duration, dt.timedelta(0))
        )
        end = self.reset + shift
        if (
            self.duration == FIVE_HOURS
            and deadline is not None
            and deadline < self.reset
        ):
            start = end - duration
            end = deadline
            duration = end - start
            if duration <= dt.timedelta(0):
                return 100.0

        remaining = (
            end - now
        ) / duration

        return 100 * max(
            0.0, min(1.0, 1 - remaining)
        )


@dataclass
class UsageGroup:
    name: str
    windows: list = field(default_factory=list)
    # Models this quota covers ("gemini-4-neon", "sonnet"), or ["*"]
    # for a quota shared by all of the provider's models; see
    # groups_for_model.
    models: list = field(default_factory=list)

    def pacing_reset(self, item, now):
        if item.duration != FIVE_HOURS or item.reset is None:
            return item.reset
        deadline = min(
            (window.reset for window in self.windows
             if window.duration == ONE_WEEK and window.reset is not None
             and window.reset > now),
            default=None,
        )
        return min(item.reset, deadline) if deadline is not None else item.reset

    def expected(self, item, now):
        return item.expected(now, deadline=self.pacing_reset(item, now))

    def score(self, now):
        """
        How far this quota is ahead of its usage target.

        For every window the target is the elapsed share of the
        window; the score is `used - target` in percentage points,
        the larger of the 5h and 7d ones. Positive: using faster
        than time passes. Windows that have not started yet are
        skipped. None: no window to judge (e.g. unknown reset).
        """
        score = None

        for item in self.windows:
            expected = self.expected(item, now)

            if item.used is None or expected is None:
                continue

            if item.used == 0 and item.duration == FIVE_HOURS:
                # Window not started yet (e.g. an idle 5h
                # session): nothing to judge, let the weekly
                # window decide. Zero weekly usage still counts
                # as available headroom.
                continue

            delta = float(item.used) - expected

            if score is None or delta > score:
                score = delta

        return score


@dataclass
class ProviderResult:
    name: str
    source: str
    live: bool = True
    groups: list = field(default_factory=list)
    error: Optional[str] = None


# ------------------------------------------------------------
# Time helpers
# ------------------------------------------------------------

def now_local():
    return dt.datetime.now().astimezone()


def parse_time(value):
    if value is None:
        return None

    try:
        if isinstance(value, (int, float)):
            return dt.datetime.fromtimestamp(
                value, dt.timezone.utc
            ).astimezone()

        parsed = dt.datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(
                tzinfo=now_local().tzinfo
            )

        return parsed.astimezone()

    except (ValueError, TypeError, OverflowError):
        return None


def parse_claude_reset(raw):
    if not raw:
        return None

    parsed = parse_time(raw)
    if parsed:
        return parsed

    pattern = (
        r"([A-Za-z]{3})\s+(\d{1,2}),?\s+"
        # The year is given only when it is not the current one.
        r"(?:(\d{4}),?\s+)?"
        r"(\d{1,2})(?::(\d{2}))?(am|pm)"
        r"(?:\s*\(([^)]+)\))?"
    )

    match = re.fullmatch(
        pattern, str(raw).strip(), re.I
    )

    if not match:
        return None

    try:
        month = list(calendar.month_abbr).index(
            match.group(1).title()
        )

        day = int(match.group(2))
        year = match.group(3)
        hour = int(match.group(4)) % 12
        minute = int(match.group(5) or 0)

        if match.group(6).lower() == "pm":
            hour += 12

        zone_name = match.group(7)

        zone = (
            ZoneInfo(zone_name)
            if zone_name
            else now_local().tzinfo
        )

        current = dt.datetime.now(zone)

        candidate = dt.datetime(
            int(year) if year else current.year,
            month,
            day,
            hour,
            minute,
            tzinfo=zone,
        )

        if not year and candidate < current - dt.timedelta(days=1):
            candidate = candidate.replace(
                year=current.year + 1
            )

        return candidate.astimezone()

    except (ValueError, KeyError):
        return None


def format_time(value):
    if value is None:
        return None

    return value.astimezone().strftime(
        "%Y-%m-%d %H:%M"
    )


# ------------------------------------------------------------
# Codex — App Server JSON-RPC
# ------------------------------------------------------------

def bundled_codex():
    candidate = Path.home() / ".codex/packages/app-server-daemon/current/bin/codex"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def codex_app_request(method, params=None):
    proc = None

    try:
        codex = bundled_codex() or "codex"
        proc = subprocess.Popen(
            [codex, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

        messages = queue.Queue()

        def reader():
            try:
                for line in proc.stdout:
                    try:
                        messages.put(json.loads(line))
                    except json.JSONDecodeError:
                        pass
            finally:
                messages.put(None)

        threading.Thread(
            target=reader,
            daemon=True,
        ).start()

        def send(message):
            proc.stdin.write(
                json.dumps(message) + "\n"
            )
            proc.stdin.flush()

        def receive(request_id):
            deadline = (
                time.monotonic() + CODEX_TIMEOUT
            )

            while True:
                remaining = (
                    deadline - time.monotonic()
                )

                if remaining <= 0:
                    raise RuntimeError(
                        "App Server timeout"
                    )

                try:
                    message = messages.get(
                        timeout=remaining
                    )
                except queue.Empty:
                    raise RuntimeError(
                        "App Server timeout"
                    ) from None

                if message is None:
                    raise RuntimeError(
                        "App Server exited"
                    )

                if (
                    not isinstance(message, dict)
                    or message.get("id") != request_id
                ):
                    continue

                if "error" in message:
                    raise RuntimeError(
                        str(message["error"])
                    )

                return message.get("result") or {}

        send({
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {
                    "name": "ai_usage",
                    "title": "AI Usage Monitor",
                    "version": "2.0.0",
                }
            },
        })

        receive(1)

        send({
            "method": "initialized",
            "params": {},
        })

        request = {"id": 2, "method": method}
        if params is not None:
            request["params"] = params
        send(request)
        return receive(2)
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stdin.close()
            proc.stdout.close()


def window_label(minutes):
    """5h, Weekly (6-8 days), whole days or hours, else minutes."""
    if minutes == 300:
        return "5h"
    if 8640 <= minutes <= 11520:
        return "Weekly"
    if minutes % 1440 == 0:
        return f"{minutes // 1440:g}d"
    if minutes % 60 == 0:
        return f"{minutes // 60:g}h"
    return f"{minutes:g} min"


def fetch_codex():
    result = ProviderResult(name="Codex", source="app-server")

    try:
        response = codex_app_request("account/rateLimits/read")

        buckets = response.get(
            "rateLimitsByLimitId"
        )

        if not isinstance(buckets, dict) or not buckets:
            single = response.get("rateLimits")

            if isinstance(single, dict):
                buckets = {
                    single.get("limitId") or "default":
                    single
                }
            else:
                buckets = {}

        if not buckets:
            raise RuntimeError(
                "No rate limits returned"
            )

        for bucket_id, bucket in buckets.items():
            if not isinstance(bucket, dict):
                continue

            group = UsageGroup(
                name=(
                    bucket.get("limitName")
                    or str(bucket_id)
                ),
                # The "codex" limit covers every model; other
                # buckets are model-specific extras.
                models=(
                    ["*"]
                    if bucket_id == "codex" or len(buckets) == 1
                    else []
                ),
            )

            for slot in ("primary", "secondary"):
                item = bucket.get(slot)

                if not isinstance(item, dict):
                    continue

                duration = item.get(
                    "windowDurationMins"
                )

                if not isinstance(
                    duration, (int, float)
                ):
                    duration = None

                label = (
                    window_label(duration)
                    if duration is not None
                    else slot.title()
                )

                group.windows.append(
                    UsageWindow(
                        label=label,
                        used=item.get("usedPercent"),
                        reset=parse_time(
                            item.get("resetsAt")
                        ),
                        duration=(
                            dt.timedelta(
                                minutes=duration
                            )
                            if duration
                            else None
                        ),
                    )
                )

            if group.windows:
                result.groups.append(group)

        if not result.groups:
            raise RuntimeError(
                "No usable rate limits"
            )

    except Exception as exc:
        result.error = str(exc)

    return result


# ------------------------------------------------------------
# Claude — claude -p /usage
# ------------------------------------------------------------

def fetch_claude():
    result = ProviderResult(
        name="Claude",
        source="claude -p /usage",
    )

    try:
        process = subprocess.run(
            ["claude", "--no-session-persistence", "-p", "/usage"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CLAUDE_TIMEOUT,
        )

        if process.returncode != 0:
            raise RuntimeError(
                process.stderr.strip()
                or f"Exit code {process.returncode}"
            )

        pattern = re.compile(
            r"^\s*"
            r"Current (session|week)"
            r"(?:\s*\(([^)]*)\))?"
            r"\s*:\s*"
            r"([0-9]+(?:[.,][0-9]+)?)%"
            r"\s*used"
            # Other segments may sit between "used" and the reset,
            # e.g. "· 25m of 5h" or "· day 4 of 7".
            r"(?:\s*[·|](?!\s*resets\b)[^·|]*)*"
            r"(?:\s*[·|]\s*resets\s+(.+?))?"
            r"\s*$",
            re.I,
        )

        # The session limit covers every model; weekly limits
        # are reported per model scope, e.g. "(all models)"
        # or "(Fable)". Group windows by that scope.
        default_scope = "All models"
        groups = {}

        for line in process.stdout.splitlines():
            match = pattern.match(line)

            if not match:
                continue

            kind, scope, used, reset = match.groups()

            if kind.lower() == "session":
                label = "5h"
                duration = FIVE_HOURS
                scope = default_scope
            else:
                label = "Weekly"
                duration = ONE_WEEK
                scope = (scope or "").strip()
                scope = (
                    scope[0].upper() + scope[1:]
                    if scope
                    else default_scope
                )

            if scope not in groups:
                # "(Sonnet only)" -> the models named "sonnet".
                groups[scope] = UsageGroup(
                    name=scope,
                    models=(
                        ["*"] if scope == default_scope
                        else [model_slug(re.sub(
                            r"\bonly\b", "", scope, flags=re.I,
                        ))]
                    ),
                )

            parsed_reset = parse_claude_reset(
                reset
            )

            groups[scope].windows.append(
                UsageWindow(
                    label=label,
                    used=float(
                        used.replace(",", ".")
                    ),
                    reset=parsed_reset,
                    reset_text=(
                        reset
                        if reset and not parsed_reset
                        else None
                    ),
                    duration=duration,
                )
            )

        if not groups:
            raise RuntimeError(
                "Could not parse /usage output"
            )

        result.groups.extend(groups.values())

    except Exception as exc:
        result.error = str(exc)

    return result


# ------------------------------------------------------------
# Antigravity — agy -p /usage
# ------------------------------------------------------------

AGY_WINDOWS = {
    "5h": ("5h", FIVE_HOURS),
    "weekly": ("Weekly", ONE_WEEK),
}


def model_slug(name):
    """Model id prefix of a display name: "Claude Sonnet 5.5" -> "claude-sonnet-5-5"."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def agy_group_models(description):
    """
    Model id prefixes of an agy quota group, from its description,
    e.g. "Models within this group: Gemini 4 Neon, Gemini 4 Carbon".
    """
    if not isinstance(description, str) or ":" not in description:
        return []

    names = description.partition(":")[2].split(",")
    return [model_slug(name) for name in names if model_slug(name)]


def groups_for_model(groups, model):
    """
    The quota groups a model draws on: provider-wide ("*") groups
    and those listing a model the id names, whole words only
    ("claude-sonnet-5-5-low" names "claude-sonnet-5-5" and "sonnet",
    not "claude-sonnet-5"). A listed name without a version covers
    every version ("gemini-hydrogen" covers "gemini-4-hydrogen-low").
    Every one of them can run out.

    `groups` holds UsageGroup objects or their usage_data() dicts.
    """
    model = f"-{model_slug(model or '')}-"
    unversioned = re.sub(r"-\d+(?=-)", "", model)
    found = []

    for group in groups:
        models = (
            group.get("models") if isinstance(group, dict)
            else group.models
        ) or []

        if any(
            prefix == "*"
            or f"-{prefix}-" in model
            or f"-{prefix}-" in unversioned
            for prefix in models
        ):
            found.append(group)

    return found


def run_agy_usage():
    """
    Run `agy -p /usage`, giving up as soon as it asks for a login.

    Logged out, agy waits a minute for an authorization code
    that nobody will enter here.
    """
    command = ["agy", "-p", "/usage", "--output-format", "json"]
    proc = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    login_needed = threading.Event()
    stdout, stderr = [], []

    def read(pipe, lines):
        with pipe:
            for line in pipe:
                lines.append(line)
                if line.startswith(AGY_LOGIN_PROMPT):
                    login_needed.set()
                    proc.kill()

    readers = [
        threading.Thread(target=read, args=args, daemon=True)
        for args in ((proc.stdout, stdout), (proc.stderr, stderr))
    ]
    for reader in readers:
        reader.start()

    try:
        proc.wait(timeout=AGY_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError("agy /usage timeout") from None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for reader in readers:
            reader.join(timeout=2)

    if login_needed.is_set():
        raise RuntimeError("Not logged in")

    return subprocess.CompletedProcess(
        command, proc.returncode, "".join(stdout), "".join(stderr)
    )


def fetch_agy():
    result = ProviderResult(
        name="Antigravity",
        source="agy -p /usage",
    )

    try:
        process = run_agy_usage()

        if process.returncode != 0:
            raise RuntimeError(
                process.stderr.strip()
                or f"Exit code {process.returncode}"
            )

        try:
            data = json.loads(process.stdout)
        except json.JSONDecodeError:
            raise RuntimeError(
                "Could not parse /usage output"
            ) from None

        groups = (
            data.get("command", {})
            .get("data", {})
            .get("groups")
        )

        if not isinstance(groups, list):
            raise RuntimeError(
                "No quota groups in /usage output"
            )

        for entry in groups:
            if not isinstance(entry, dict):
                continue

            group = UsageGroup(
                name=str(
                    entry.get("name") or "Models"
                ),
                models=agy_group_models(
                    entry.get("description")
                ),
            )

            buckets = [
                bucket
                for bucket in entry.get("buckets", [])
                if isinstance(bucket, dict)
            ]

            # Show the 5h window before the weekly one.
            order = list(AGY_WINDOWS)

            buckets.sort(
                key=lambda bucket: (
                    order.index(bucket["window"])
                    if bucket.get("window") in order
                    else len(order)
                )
            )

            for bucket in buckets:
                remaining = bucket.get(
                    "remaining_fraction"
                )

                if not isinstance(
                    remaining, (int, float)
                ):
                    continue

                window = bucket.get("window")

                label, duration = AGY_WINDOWS.get(
                    window,
                    (
                        str(
                            bucket.get("name")
                            or window
                            or "Limit"
                        ),
                        None,
                    ),
                )

                group.windows.append(
                    UsageWindow(
                        label=label,
                        used=(1 - remaining) * 100,
                        reset=parse_time(
                            bucket.get("reset_time")
                        ),
                        duration=duration,
                        disabled=bool(bucket.get("disabled")),
                    )
                )

            if group.windows:
                result.groups.append(group)

        if not result.groups:
            raise RuntimeError(
                "No usable quotas in /usage output"
            )

    except Exception as exc:
        result.error = str(exc)

    return result


# ------------------------------------------------------------
# Copilot — headless server JSON-RPC
# ------------------------------------------------------------

# Quotas Copilot CLI draws on; the first one the plan meters counts:
# premium interactions on paid plans, chat on Copilot Free, which has
# no premium interactions. "completions" is for editors only.
COPILOT_QUOTAS = ("premium_interactions", "chat")


def copilot_request(method, params=None):
    """One request to `copilot --headless`, framed as the Copilot SDK does."""
    proc = None
    timer = None
    timed_out = threading.Event()

    # Every run writes a log file: keep them out of ~/.copilot/logs.
    log_dir = tempfile.mkdtemp(prefix="ai-usage-copilot-")

    try:
        proc = subprocess.Popen(
            [
                "copilot",
                "--headless",
                "--no-auto-update",
                "--log-dir",
                log_dir,
                "--stdio",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        def expire():
            timed_out.set()
            proc.kill()

        timer = threading.Timer(COPILOT_TIMEOUT, expire)
        timer.daemon = True
        timer.start()

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params or {},
        }).encode()
        proc.stdin.write(
            b"Content-Length: %d\r\n\r\n" % len(body) + body
        )
        proc.stdin.flush()

        while True:
            length = None

            while True:
                line = proc.stdout.readline()

                if not line:
                    raise RuntimeError("Copilot server exited")

                name, _, value = line.partition(b":")

                if name.strip().lower() == b"content-length":
                    length = int(value)
                elif not line.strip() and length is not None:
                    break

            message = json.loads(proc.stdout.read(length))

            # Skip notifications and the server's own requests.
            if (
                not isinstance(message, dict)
                or message.get("id") != 1
                or "method" in message
            ):
                continue

            if "error" in message:
                raise RuntimeError(str(message["error"]))

            return message.get("result") or {}

    except Exception:
        if timed_out.is_set():
            raise RuntimeError("Copilot server timeout") from None
        raise

    finally:
        if timer is not None:
            timer.cancel()
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass
        shutil.rmtree(log_dir, ignore_errors=True)


def month_before(value):
    """The same UTC day one month earlier, or that month's last day."""
    value = value.astimezone(dt.timezone.utc)
    year, month = (
        (value.year, value.month - 1)
        if value.month > 1
        else (value.year - 1, 12)
    )
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def fetch_copilot():
    result = ProviderResult(
        name="Copilot",
        source="copilot --headless",
    )

    try:
        quotas = copilot_request(
            "account.getQuota"
        ).get("quotaSnapshots")

        if not isinstance(quotas, dict):
            raise RuntimeError("No quotas returned")

        for key in COPILOT_QUOTAS:
            quota = quotas.get(key)

            if (
                not isinstance(quota, dict)
                or quota.get("isUnlimitedEntitlement")
                # 0: not in the plan, -1: unlimited.
                or (quota.get("entitlementRequests") or 0) <= 0
            ):
                continue

            # Not usedRequests: that one is rounded to whole units.
            remaining = quota.get("remainingPercentage")

            if not isinstance(remaining, (int, float)):
                continue

            reset = parse_time(quota.get("resetDate"))

            result.groups.append(UsageGroup(
                name="Copilot",
                models=["*"],
                windows=[UsageWindow(
                    label="Monthly",
                    used=100 - remaining,
                    reset=reset,
                    duration=(
                        reset - month_before(reset)
                        if reset
                        else None
                    ),
                )],
            ))
            break

        if not result.groups:
            raise RuntimeError(
                "No metered quota in the Copilot plan"
            )

    except Exception as exc:
        result.error = str(exc)

    return result


# ------------------------------------------------------------
# OpenRouter — spending of the API key stored in Pi
# ------------------------------------------------------------

# Made on boot in a managed VM whose settings leave OpenRouter out. Its key stays in Pi.
OPENROUTER_OFF_MARKER = Path("/run/yolodesk-openrouter-off")


def openrouter_key():
    """The OpenRouter key Pi uses, or None when it has none or OpenRouter is turned off."""
    if OPENROUTER_OFF_MARKER.exists():
        return None
    root = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")
    try:
        stored = json.loads((root / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = None

    if not (isinstance(stored, dict) and stored.get("openrouter")) and not os.environ.get("OPENROUTER_API_KEY"):
        return None

    process = subprocess.run(
        ["pi", "auth", "print-api-key", "--provider", "openrouter"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=OPENROUTER_TIMEOUT,
    )
    return process.stdout.strip() or None if process.returncode == 0 else None


def fetch_openrouter(now=None):
    result = ProviderResult(name="OpenRouter", source="openrouter.ai")

    try:
        key = openrouter_key()

        if key is None:
            raise RuntimeError("Not logged in")

        request = Request(OPENROUTER_KEY_URL, headers={"Authorization": f"Bearer {key}"})

        try:
            with urlopen(request, timeout=OPENROUTER_TIMEOUT) as response:
                data = json.load(response).get("data")
        except HTTPError as exc:
            exc.close()
            raise RuntimeError(
                "The API key was rejected" if exc.code in (401, 403)
                else f"OpenRouter answered HTTP {exc.code}"
            ) from None

        spent = data.get("usage_weekly") if isinstance(data, dict) else None

        if isinstance(spent, bool) or not isinstance(spent, (int, float)):
            raise RuntimeError("No weekly spending returned")

        # OpenRouter counts weeks from Monday 00:00 UTC.
        today = (now or now_local()).astimezone(dt.timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )

        result.groups.append(UsageGroup(
            name="OpenRouter",
            models=["*"],
            windows=[UsageWindow(
                label="Weekly",
                used=None,
                reset=today + dt.timedelta(days=7 - today.weekday()),
                duration=ONE_WEEK,
                spent_usd=float(spent),
            )],
        ))

    except Exception as exc:
        result.error = str(exc)

    return result


# ------------------------------------------------------------
# Parallel data collection
# ------------------------------------------------------------

# Display order: alphabetical.
FETCHERS = {
    "agy": fetch_agy,
    "claude": fetch_claude,
    "codex": fetch_codex,
    "copilot": fetch_copilot,
    "openrouter": fetch_openrouter,
}

NAMES = {
    "agy": "Antigravity",
    "claude": "Claude",
    "codex": "Codex",
    "copilot": "Copilot",
    "openrouter": "OpenRouter",
}

# Summary line: this many agent presets furthest above target,
# then "|", then this many furthest below.
SUMMARY_EXTREMES = 2

# Last successful result per provider: name -> (fetched_at, ProviderResult).
_HISTORY = {}
_HISTORY_LOCK = threading.Lock()


def collect(only=None, now=None, *, use_history=True):
    """
    Fetch providers concurrently.

    Each worker returns structured data.
    No worker prints anything.

    Rendering happens only after all futures complete.
    """
    selected = (
        [only]
        if only
        else list(FETCHERS)
    )

    with ThreadPoolExecutor(
        max_workers=len(selected)
    ) as executor:
        futures = {
            name: executor.submit(
                FETCHERS[name]
            )
            for name in selected
        }

        results = {}

        for name in selected:
            try:
                results[name] = (
                    futures[name].result()
                )
            except Exception as exc:
                results[name] = ProviderResult(
                    name=NAMES[name],
                    source="unknown",
                    error=str(exc),
                )

    if not use_history:
        return results

    now = now or now_local()

    with _HISTORY_LOCK:
        for name, result in list(results.items()):
            if not result.error and result.groups:
                _HISTORY[name] = (now, result)
            else:
                cached = _HISTORY.get(name)
                if (
                    cached is not None
                    and now - cached[0] <= STALE_MAX_AGE
                ):
                    results[name] = cached[1]

    return results


# ------------------------------------------------------------
# Terminal rendering
# ------------------------------------------------------------

def paint(text, style, enabled=True):
    if not enabled:
        return text

    return (
        ANSI[style]
        + text
        + ANSI["reset"]
    )


def progress_bar(
    used,
    expected,
    width,
    provider,
    colors,
):
    """
    Bar of `width` cells.

    Filled cells show usage. When the expected usage
    (elapsed share of the window) is known, the empty
    part is split into two shades of grey at that point
    (darker: time already elapsed, lighter: time left),
    and cells used beyond it are drawn in red: that
    usage is ahead of schedule.
    """
    used = max(
        0.0,
        min(100.0, float(used))
    )

    filled = round(width * used / 100)

    if expected is None:
        mark = None
        on_time = filled
    else:
        mark = round(width * expected / 100)
        on_time = min(filled, mark)

    cells = [
        ("█", provider)
        for _ in range(on_time)
    ]

    cells += [
        ("█" if colors else "▓", "red")
        for _ in range(filled - on_time)
    ]

    elapsed_empty = (
        max(filled, mark)
        if mark is not None
        else filled
    )

    cells += [
        ("▒" if not colors else "░", "dim")
        for _ in range(elapsed_empty - filled)
    ]

    cells += [
        ("░", "light" if mark is not None else "dim")
        for _ in range(width - elapsed_empty)
    ]

    return "".join(
        paint(char, style, colors)
        for char, style in cells
    )


def render_window(
    item,
    provider,
    label_width,
    bar_width,
    detail,
    colors,
):
    label = f"  {item['label']:<{label_width}}"

    used = item["used_percent"]

    if used is None and item.get("spent_usd") is not None:
        return f"{label}  ${item['spent_usd']:.2f} spent"

    if used is None:
        return f"{label}  unavailable"

    reset = format_time(parse_time(item["reset"]))

    # Narrow terminals: values only, no "used" / "resets".
    prefix = "resets " if detail else ""

    if reset:
        reset_text = prefix + reset
    elif item["reset_text"]:
        reset_text = prefix + item["reset_text"]
    elif used == 0:
        reset_text = "not started"
    else:
        reset_text = "reset unavailable"

    expected = item["expected_percent"]

    bar = progress_bar(
        used,
        expected,
        bar_width,
        provider,
        colors,
    )

    used_text = (
        f"{used:3d}% used"
        if detail
        else f"{used:3d}%"
    )

    if expected is not None and used > expected:
        # Ahead of schedule: flag the number as well.
        used_text = paint(used_text, "red", colors)

    return (
        f"{label}  [{bar}]  "
        + used_text
        + paint(
            f" · {reset_text}",
            "dim",
            colors,
        )
    )


# Placeholder for a horizontal rule; render_screen replaces it
# once the width of the widest content line is known.
DIVIDER = "\0divider"
HEADER = "\0header"
# Compact provider header: a rule with the name in it. The
# painted name follows the marker; render_screen fills in the
# rule once the width is known.
RULE = "\0rule"

# Minimum spaces between "AI usage" and the header's right part.
HEADER_GAP = 5

ANSI_ESCAPE = re.compile(r"\033\[[0-9;]*m")


def visible_width(text):
    """Width on screen, ignoring color codes."""
    return len(ANSI_ESCAPE.sub("", text))


def render_provider(
    provider,
    result,
    label_width,
    bar_width,
    detail,
    compact,
    colors,
):
    lines = []

    if not compact:
        lines.append(DIVIDER)

    name = result["name"]
    groups = result["groups"]

    header = paint(
        name if compact else f"  {name}",
        provider,
        colors,
    )

    # Windows that are used up: say in the header when
    # each of them resets, so it stands out.
    exhausted = []

    for group in groups:
        for item in group["windows"]:
            used = item["used_percent"]

            if used is None or used < 99:
                continue

            reset = (
                format_time(parse_time(item["reset"]))
                or item["reset_text"]
                or "unknown"
            )

            text = f"resets {reset}"

            # "All models" adds nothing: the limit applies to
            # everything, so the bare reset time says it all.
            if (
                len(groups) > 1
                and group["name"] != "All models"
            ):
                text = f"{group['name']} {text}"

            if text not in exhausted:
                exhausted.append(text)

    if exhausted:
        header += paint(
            " · " + " · ".join(exhausted),
            "red",
            colors,
        )

    if compact:
        lines.append(RULE + header)
    else:
        lines.append(header)
        lines.append(DIVIDER)

    if result["error"]:
        lines.append(
            paint(
                f"  Unavailable: "
                f"{result['error']}",
                "red",
                colors,
            )
        )
        return lines

    show_group_names = len(groups) > 1

    for index, group in enumerate(groups):
        if show_group_names:
            if index and not compact:
                lines.append("")

            lines.append(
                paint(
                    f"  {group['name'].upper()}",
                    "bold",
                    colors,
                )
            )

        for item in group["windows"]:
            lines.append(
                render_window(
                    item,
                    provider,
                    label_width,
                    bar_width,
                    detail,
                    colors,
                )
            )

    return lines


def render_screen(data, interval, compact=None):
    """
    Pure rendering of the usage_data() dict.

    No subprocesses, threads, or network requests.

    `compact` drops the header line and blank lines between
    groups, folds each provider header into a single rule
    and leaves out the closing rule. When
    None, the full layout is used if it fits the terminal
    height, the compact one otherwise.
    """
    size = shutil.get_terminal_size((100, 20))
    width = min(100, size.columns)

    if compact is None:
        full = render_screen(data, interval, False)

        # The screen ends with a newline, so the cursor needs
        # one more row; otherwise the terminal scrolls by one
        # line and the header is lost.
        if full.count("\n") < size.lines:
            return full

        return render_screen(data, interval, True)

    results = data["providers"]

    colors = (
        sys.stdout.isatty()
        and not os.environ.get(
            "NO_COLOR"
        )
    )

    label_width = max(
        (
            len(item["label"])
            for result in results.values()
            for group in result["groups"]
            for item in group["windows"]
        ),
        default=0,
    )

    # Same bar width on every line: leave room for the label,
    # brackets, "NNN% used" and "resets YYYY-MM-DD HH:MM".
    # When even a minimal bar does not fit, drop the words
    # "used" and "resets" (detail 0) and give the bar the
    # room they free up.
    MIN_BAR = 10
    detail = 0

    for level, reserved in ((1, 45), (0, 33)):
        if width - label_width - reserved >= MIN_BAR:
            detail = level
            break

    bar_width = max(
        MIN_BAR,
        min(36, width - label_width - reserved),
    )

    # The compact layout has no "AI usage" header line.
    lines = [] if compact else [HEADER]

    for provider, result in results.items():
        # A blank line between providers, none above the first.
        if lines and lines[-1] != HEADER:
            lines.append("")

        lines.extend(
            render_provider(
                provider,
                result,
                label_width,
                bar_width,
                detail,
                compact,
                colors,
            )
        )

    if not compact:
        lines.append("")
        lines.append(DIVIDER)

    # Rules one cell wider than the widest content line, for
    # symmetry with the indent, never wider than the terminal.
    divider_width = min(
        width,
        1
        + max(
            (
                visible_width(line)
                for line in lines
                if line not in (DIVIDER, HEADER)
                and not line.startswith(RULE)
            ),
            default=width,
        ),
    )

    divider = paint(
        "─" * divider_width,
        "dim",
        colors,
    )

    # Header spread over the same width as the rules: title
    # at the left edge, refresh info at the right edge.
    title = "AI usage"
    refresh = f"refreshing every {interval:g} seconds"
    exit_hint = "Ctrl+C to exit"

    # Drop the refresh note, then the exit hint, unless at
    # least HEADER_GAP cells separate them from the title.
    for info in (
        f"{refresh} · {exit_hint}",
        exit_hint,
        "",
    ):
        gap = divider_width - len(title) - len(info)

        if gap >= HEADER_GAP or not info:
            break

    gap = max(0, gap)

    header = (
        paint(title, "bold", colors)
        + " " * gap
        + paint(info, "dim", colors)
    )

    def rule_with(name):
        # "── Name ─────": the name keeps its own color.
        name = name[len(RULE):]
        rest = divider_width - visible_width(name) - 4

        return (
            paint("── ", "dim", colors)
            + name
            + paint(" " + "─" * max(0, rest), "dim", colors)
        )

    lines = [
        divider if line == DIVIDER
        else header if line == HEADER
        else rule_with(line) if line.startswith(RULE)
        else line
        for line in lines
    ]

    return "\n".join(lines) + "\n"


# ------------------------------------------------------------
# Agent presets: one score per preset, from the groups its model uses
# ------------------------------------------------------------

# Agent preset (agent CLI with a model) -> (short name, provider, model),
# as in yolodesk's AGENT_PRESETS. The model picks the preset's groups
# (groups_for_model);
# None means the provider-wide ones.
AGENT_PRESETS = {
    "agy-claude": ("agx", "agy", "claude-sonnet-5-5-medium"),
    "claude-code": ("cld", "claude", None),
    "codex": ("cdx", "codex", None),
    "copilot": ("cop", "copilot", None),
    "gemini": ("gem", "agy", "gemini-4-hydrogen-medium"),
}


def agent_preset_scores(results, now=None):
    """
    How far each agent preset is ahead of its usage target: the
    largest UsageGroup.score() of the preset's groups.
    None: no data (provider error, unknown reset).
    """
    now = now or now_local()
    scores = {}

    for preset, (_, provider, model) in AGENT_PRESETS.items():
        result = results.get(provider)
        score = None

        if result is not None and not result.error:
            for group in groups_for_model(result.groups, model):
                delta = group.score(now)

                if delta is not None and (score is None or delta > score):
                    score = delta

        scores[preset] = score

    return scores


# ------------------------------------------------------------
# One-line summary (window title)
# ------------------------------------------------------------

def short_reset(value, now):
    if value is None:
        return "?"

    value = value.astimezone()

    if value.date() == now.date():
        return value.strftime("%H:%M")

    return value.strftime("%d.%m")


def exhausted_resets(providers, now):
    """
    Preset -> reset time text of its used-up window, if any.

    `providers` is the "providers" part of usage_data().
    """
    resets = {}

    for preset, (_, provider, model) in AGENT_PRESETS.items():
        result = providers.get(provider)

        if result is None or result["error"]:
            continue

        for group in groups_for_model(result["groups"], model):
            for item in group["windows"]:
                used = item["used_percent"]

                if used is not None and used >= 99:
                    resets[preset] = short_reset(
                        parse_time(item["reset"]), now
                    )
                    break

            if preset in resets:
                break

    return resets


def summary_line(data):
    """
    Summary of the usage_data() dict for the terminal
    window title.

    Example: "🔵\u2009cld    🟢\u2009cdx    ⛔\u2009agx 18:41    🟠\u2009gem"

    Displays 4 items without numbers:
    Pos 1: Best preset
    Pos 2: 2nd best preset
    Pos 3: Worst preset (exhausted shows reset time)
    Pos 4: 2nd worst preset

    Circles by deviation (used% - elapsed%):
      🔵  < -15
      🟢  -15 to -3
      🟡  -3 to +3
      🟠  +3 to +20
      🔴  > +20
      ⛔  exhausted / used up (>= 99%)
    """
    now = now_local()
    scores = data["agent_presets"]
    resets = exhausted_resets(data["providers"], now)

    entries = []

    for preset, score in scores.items():
        short = AGENT_PRESETS[preset][0] if preset in AGENT_PRESETS else preset

        if preset in resets:
            # Exhausted: worst of all.
            entries.append(
                (float("inf"), f"⛔\u2009{short} {resets[preset]}")
            )
        elif score is not None:
            if score < -15:
                emoji = "🔵"
            elif score <= -3:
                emoji = "🟢"
            elif score <= 3:
                emoji = "🟡"
            elif score <= 20:
                emoji = "🟠"
            else:
                emoji = "🔴"

            entries.append(
                (score, f"{emoji}\u2009{short}")
            )

    if not entries:
        return TERMINAL_TITLE

    # Sort best (lowest score) to worst (highest score / inf)
    entries.sort(key=lambda entry: entry[0])

    if len(entries) <= 4:
        best = entries[:2]
        worst = sorted(entries[2:], key=lambda entry: -entry[0])
    else:
        best = entries[:SUMMARY_EXTREMES]
        worst = sorted(entries[-SUMMARY_EXTREMES:], key=lambda entry: -entry[0])

    parts = [text for _, text in best] + [text for _, text in worst]

    return "    ".join(parts)


# ------------------------------------------------------------
# JSON output
# ------------------------------------------------------------

def usage_data(only=None, now=None, results=None, *, use_history=True):
    """
    Fetch usage and compute everything shown.

    Returns a JSON-serializable dict: --json prints it
    as is and the TUI renders it. `results` skips the fetch
    (for tests). Disable `use_history` to report only results from this fetch.
    """
    now = now or now_local()

    if results is None:
        results = collect(only, now=now, use_history=use_history)

    def iso(value):
        return value.isoformat() if value else None

    def percent(value):
        # Same clamping and rounding as the screen.
        if value is None:
            return None

        return int(max(0.0, min(100.0, float(value))) + 0.5)

    def window(item, group):
        expected = group.expected(item, now)
        reset = group.pacing_reset(item, now)
        return {
            "label": item.label,
            "expected_percent": percent(expected),
            "used_percent": percent(item.used),
            "reset": iso(reset),
            "reset_text": item.reset_text if reset == item.reset else None,
            # The window itself, for the history Yolodesk keeps: "reset"
            # above is the pacing deadline, which can be earlier.
            "window_reset": iso(item.reset),
            "duration_s": int(item.duration.total_seconds()) if item.duration else None,
            **({"spent_usd": item.spent_usd} if item.spent_usd is not None else {}),
        }

    return {
        "providers": {
            key: {
                "name": result.name,
                "error": result.error,
                "groups": [
                    {
                        "name": group.name,
                        "models": group.models,
                        "score": group.score(now),
                        "windows": [
                            window(item, group)
                            for item in group.windows
                        ],
                    }
                    for group in result.groups
                ],
            }
            for key, result in results.items()
        },
        "agent_presets": agent_preset_scores(results, now),
    }


def set_title(text):
    if sys.stdout.isatty():
        # OSC 0: set the terminal window title.
        sys.stdout.write(f"\033]0;{text}\007")


# ------------------------------------------------------------
# Main loop
# ------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description=(
            "AI usage dashboard "
            "(stdlib only)"
        )
    )

    parser.add_argument(
        "--only",
        choices=list(FETCHERS),
    )

    parser.add_argument(
        "--once",
        action="store_true",
    )

    parser.add_argument(
        "--interval",
        type=float,
        default=REFRESH_INTERVAL,
    )

    parser.add_argument(
        "--json",
        action="store_true",
        help="print usage as JSON once and exit (implies --once)",
    )

    args = parser.parse_args()

    if args.json:
        args.once = True

    if args.interval <= 0:
        parser.error(
            "--interval must be positive"
        )

    if args.json:
        print(json.dumps(
            usage_data(args.only),
            indent=2,
            ensure_ascii=False,
        ))
        return

    tty = sys.stdout.isatty()

    def draw(data):
        if tty:
            sys.stdout.write("\033[H\033[2J")

        sys.stdout.write(
            render_screen(data, args.interval)
        )

    # Last data, redrawn when the terminal is resized.
    latest = {"data": None}

    def on_resize(signum, frame):
        if latest["data"] is not None:
            draw(latest["data"])
            sys.stdout.flush()

    if tty and hasattr(signal, "SIGWINCH"):
        signal.signal(signal.SIGWINCH, on_resize)

    try:
        set_title(TERMINAL_TITLE)

        if tty:
            # Hide the cursor; restored in the finally block.
            sys.stdout.write("\033[?25l")

        sys.stdout.write(
            "Collecting AI usage\n"
        )
        sys.stdout.flush()

        next_start = time.monotonic()

        while True:
            # Each fetch starts one interval after the previous
            # fetch started, so the screen refreshes at a steady
            # pace regardless of how long fetching takes.
            next_start += args.interval

            # 1. Fetch all providers in parallel and compute
            #    the data.
            data = usage_data(args.only)

            # 2. Render only after all fetches finish, and
            #    replace the entire terminal view.
            latest["data"] = data
            draw(data)
            set_title(summary_line(data))
            sys.stdout.flush()

            if args.once:
                break

            now = time.monotonic()

            if next_start < now:
                # Fetching took longer than the interval.
                next_start = now

            time.sleep(next_start - now)

    except KeyboardInterrupt:
        print("\nStopped.")

    finally:
        if tty:
            sys.stdout.write("\033[?25h")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
