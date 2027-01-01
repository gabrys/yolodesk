"""Which AI reviewer checks a script, and what it answers."""

from __future__ import annotations

import json
import random
import re
import subprocess
from typing import Any

SIMPLE_SCRIPT_HINT = "Prefer simple, explicit scripts."


def normalize_review(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        raise ValueError("Review output must be a JSON object")
    explanation = data.get("explanation")
    deny_reason = data.get("deny_reason")
    decision = data.get("decision")
    if (
        decision not in ("accept", "reject")
        or not isinstance(explanation, str)
        or not isinstance(deny_reason, str)
        or (decision == "accept" and (not explanation.strip() or deny_reason.strip()))
        or (decision == "reject" and not deny_reason.strip())
    ):
        raise ValueError("Invalid review output; expected decision, explanation and deny_reason")
    # Reviewers may leave it out. An acceptance without it waits for the operator.
    confidence = data.get("confidence")
    extra = {"confidence": confidence} if confidence in ("high", "low") else {}
    if decision == "accept":
        return {"decision": "approved", "explanation": explanation.strip(), "deny_reason": "", **extra}
    return {
        "decision": "denied",
        "explanation": explanation.strip(),
        "deny_reason": f"{deny_reason.strip()} {SIMPLE_SCRIPT_HINT}",
        **extra,
    }


def run_python_review(review_cmd: list[str], script: str) -> dict[str, str]:
    """Run the reviewer and preserve the script explanation and actionable denial."""
    try:
        proc = subprocess.run(
            review_cmd,
            input=script,
            text=True,
            capture_output=True,
            timeout=130,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise ValueError(
                f"Auto-review exited with {proc.returncode}" + (f": {err}" if err else "")
            )
        return normalize_review(json.loads(proc.stdout))
    except Exception as exc:
        deny_reason = f"Auto-review error: {exc}. Fix the reviewer setup and retry."
    return {
        "decision": "denied",
        "explanation": "",
        "deny_reason": f"{deny_reason} {SIMPLE_SCRIPT_HINT}",
    }
# Reviewer candidates: review mode -> (CLI, usage provider, model). Models
# match REVIEW_MODELS, CLAUDE_CODE_MODEL, CODEX_MODEL, COPILOT_MODEL and OPENROUTER_MODELS in
# yolodesk-agent/review_python.py. agy no longer offers GPT models, so there is no agy GPT reviewer.
REVIEW_CANDIDATES: dict[str, tuple[str, str, str]] = {
    "claude": ("agy", "agy", "claude-sonnet-5-5-medium"),
    "gemini": ("agy", "agy", "gemini-4-hydrogen-low"),
    "claude-code": ("claude-code", "claude", "sonnet"),
    "codex": ("codex", "codex", "gpt-6-luna"),
    "copilot": ("copilot", "copilot", "auto"),
    "or-gpt": ("pi", "openrouter", "openai/gpt-6.2-sol"),
    "or-claude": ("pi", "openrouter", "anthropic/claude-sonnet-5.6"),
    "or-kimi": ("pi", "openrouter", "~moonshotai/kimi-latest"),
}
# Extra penalty and its reason. Copilot picks its own model, possibly a weak one;
# OpenRouter bills every review instead of using a subscription. Without measured
# usage (not installed, signed out or no API key) they are not used at all.
REVIEW_RESERVES: dict[str, tuple[int, str]] = {
    "copilot": (1, "reserve"),
    "or-gpt": (1, "paid per review"),
    "or-claude": (1, "paid per review"),
    "or-kimi": (1, "paid per review"),
}
# Request runtime -> (CLI, model family when the runtime fixes it).
REVIEW_PRODUCERS: dict[str, tuple[str, str | None]] = {
    "claude-code": ("claude-code", "claude"),
    "codex": ("codex", "gpt"),
    "antigravity": ("agy", None),
    "agy": ("agy", None),
    "copilot": ("copilot", None),
}
# Usage penalties: above 60% is a mild one; above 80% (exhausted included)
# rules a reviewer out unless every candidate is that full.
REVIEW_BUSY_PERCENT, REVIEW_BUSY_PENALTY = 60, 1
REVIEW_FULL_PERCENT, REVIEW_FULL_PENALTY = 80, 100
REVIEW_UNKNOWN_USAGE_PENALTY = 1
# A model the provider's plan does not offer (Claude on free Antigravity) fails.
REVIEW_UNAVAILABLE_PENALTY = 1000
# A re-review prefers another reviewer than the previous one when it costs at
# most this many penalty points more than the best candidate.
REVIEW_SWITCH_TOLERANCE = 1


def model_family(model: str) -> str | None:
    """Model family of a model name such as gemini-4-hydrogen-medium."""
    name = model.lower().rpartition("/")[2]  # OpenRouter: vendor/model
    if "gemini" in name:
        return "gemini"
    if "gpt" in name:
        return "gpt"
    if any(word in name for word in ("claude", "sonnet", "opus", "haiku", "fable")):
        return "claude"
    for family in ("mai", "grok", "kimi"):
        if name.startswith(f"{family}-"):
            return family
    return None


def groups_for_model(groups: list[Any], model: str | None) -> list[dict[str, Any]]:
    """Usage groups a model draws on: provider-wide ("*") ones and those listing
    a model the id names, whole words only; a listed name without a version
    covers every version. Same rule as
    yolodesk-agent/ai_usage.py; a group from an agent too old to list its
    models counts as provider-wide."""
    slug = "-" + re.sub(r"[^a-z0-9]+", "-", (model or "").lower()).strip("-") + "-"
    unversioned = re.sub(r"-\d+(?=-)", "", slug)
    return [
        group for group in groups
        if isinstance(group, dict) and any(
            prefix == "*" or f"-{prefix}-" in slug or f"-{prefix}-" in unversioned
            for prefix in group.get("models", ["*"]) or []
        )
    ]


def quota_groups(data: dict[str, Any] | None, provider: str, model: str | None) -> list[dict[str, Any]]:
    """The usage groups `model` on `provider` draws on; empty when unknown."""
    entry = ((data or {}).get("providers") or {}).get(provider) or {}
    if entry.get("error"):
        return []
    return groups_for_model(entry.get("groups") or [], model)


def quota_used(data: dict[str, Any] | None, provider: str, model: str | None) -> float | None:
    """Fullest window (5h or weekly) of the groups `model` draws on; None when unknown.

    Any window running out blocks the model, so the fullest one counts.
    """
    used = [
        float(window["used_percent"])
        for group in quota_groups(data, provider, model)
        for window in group.get("windows") or []
        if isinstance(window, dict) and isinstance(window.get("used_percent"), (int, float))
    ]
    return max(used) if used else None


def model_offered(data: dict[str, Any] | None, provider: str, model: str | None) -> bool | None:
    """Whether the provider's plan offers `model`; None when unknown.

    The agent lists the models of some CLIs. Without a list, a provider that
    reported quota groups but none covering the model does not offer it. Free
    Antigravity, for example, has no Claude. Same rule as agentPresetUsage() in the UI.
    """
    entry = ((data or {}).get("providers") or {}).get(provider) or {}
    groups = entry.get("groups") or []
    if not model or entry.get("error"):
        return None
    if entry.get("models"):
        return model in entry["models"]
    if not groups:
        return None
    return bool(groups_for_model(groups, model))


def provider_available(data: dict[str, Any] | None, provider: str) -> bool:
    """Whether `provider` is usable: reported without an error such as "Not logged in".

    True until usage is reported. Same rule as agentPresetAvailable() in the UI.
    """
    providers = (data or {}).get("providers")
    if not providers:
        return True
    entry = providers.get(provider)
    return bool(entry and not entry.get("error"))


def quota_ahead_of_weekly_pace(data: dict[str, Any] | None, provider: str, model: str | None) -> bool:
    """Whether a weekly window `model` draws on is used faster than time passes.

    A plan with only a weekly limit (free Antigravity) has no 5h window to
    smooth usage, so running ahead of pace there is what leaves it empty for days.
    """
    return any(
        window.get("duration_s") == 7 * 24 * 3600
        and isinstance(window.get("used_percent"), (int, float))
        and isinstance(window.get("expected_percent"), (int, float))
        and window["used_percent"] > window["expected_percent"]
        for group in quota_groups(data, provider, model)
        for window in group.get("windows") or []
        if isinstance(window, dict)
    )


def review_penalties(
    runtime: str, model: str | None, data: dict[str, Any] | None,
) -> dict[str, tuple[int, list[str]]]:
    """Penalty and its reasons for every reviewer candidate.

    +1 for the CLI that produced the code, +1 for its model family, +1 above
    60% usage or ahead of weekly pace and a prohibitive +100 above 80%;
    unknown usage counts +1, a model the plan does not offer +1000. Reserve and
    paid reviewers cost +1 more, and +1000 when their usage is unknown.
    """
    producer_cli, family = REVIEW_PRODUCERS.get(runtime, (runtime, None))
    if model:
        family = model_family(model) or family
    penalties = {}
    for agent, (cli, provider, candidate_model) in REVIEW_CANDIDATES.items():
        score, why = 0, []
        if cli == producer_cli:
            score, why = score + 1, why + ["same CLI"]
        if family is not None and model_family(candidate_model) == family:
            score, why = score + 1, why + ["same model family"]
        if agent in REVIEW_RESERVES:
            penalty, reason = REVIEW_RESERVES[agent]
            score, why = score + penalty, why + [reason]
        used = quota_used(data, provider, candidate_model)
        if model_offered(data, provider, candidate_model) is False:
            score, why = score + REVIEW_UNAVAILABLE_PENALTY, why + ["not on plan"]
        elif used is None and agent in REVIEW_RESERVES:
            score, why = score + REVIEW_UNAVAILABLE_PENALTY, why + ["usage unknown"]
        elif used is None:
            score, why = score + REVIEW_UNKNOWN_USAGE_PENALTY, why + ["usage unknown"]
        else:
            ahead = quota_ahead_of_weekly_pace(data, provider, candidate_model)
            if used > REVIEW_BUSY_PERCENT or ahead:
                score += REVIEW_BUSY_PENALTY
            if ahead:
                why.append("ahead of weekly pace")
            if used > REVIEW_FULL_PERCENT:
                score += REVIEW_FULL_PENALTY
            why.append(f"{used:g}% used")
        penalties[agent] = (score, why)
    return penalties


def choose_review_agent(
    runtime: str, data: dict[str, Any] | None, model: str | None = None,
    *, previous: list[str] | None = None, choice: Any = random.choice,
) -> tuple[str, str]:
    """Pick a random reviewer among the candidates with the lowest penalty.

    Candidates whose provider is unavailable (signed out, say) are left out,
    unless that leaves none.

    On a re-review, `previous` lists the earlier reviewers, oldest first. They
    are skipped when another candidate costs at most REVIEW_SWITCH_TOLERANCE
    more than the best one; if none does, the oldest ones become eligible
    again first, so the most recent reviewer is avoided longest.
    """
    all_penalties = review_penalties(runtime, model, data)
    penalties = {
        name: entry for name, entry in all_penalties.items()
        if provider_available(data, REVIEW_CANDIDATES[name][1])
    } or all_penalties
    # OpenRouter is optional, so its absence is not worth a note.
    skipped = [
        name for name in all_penalties
        if name not in penalties and REVIEW_CANDIDATES[name][1] != "openrouter"
    ]
    best = min(score for score, _ in penalties.values())
    previous = [name for name in previous or [] if name in penalties]
    pool = penalties
    for start in range(len(previous)):
        avoided = set(previous[start:])
        others = {
            name: entry for name, entry in penalties.items()
            if name not in avoided and entry[0] <= best + REVIEW_SWITCH_TOLERANCE
        }
        if others:
            pool = others
            break
    pool_best = min(score for score, _ in pool.values())
    agent = choice(sorted(name for name, (score, _) in pool.items() if score == pool_best))
    summary = "; ".join(
        f"{name} {score} ({', '.join(why)})" for name, (score, why) in penalties.items()
    )
    note = f" Unavailable: {', '.join(skipped)}." if skipped else ""
    note += f" Previous reviewers: {', '.join(previous)}." if previous else ""
    return agent, f"Code by {runtime or 'unknown runtime'} ({model or 'model unknown'}). Penalties: {summary}.{note}"


def review_history(review: Any) -> list[str]:
    """Every agent that has reviewed a script so far, oldest first."""
    if not isinstance(review, dict):
        return []
    history = [name for name in review.get("previous_agents") or [] if isinstance(name, str)]
    if isinstance(review.get("agent"), str):
        history.append(review["agent"])
    return history
