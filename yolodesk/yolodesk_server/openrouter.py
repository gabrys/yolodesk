"""OpenRouter presets and budget."""

from __future__ import annotations

import json
from pathlib import Path
import re
import threading
from typing import Any

from yolodesk_server.common import OPENROUTER_MODEL_PATTERN

DEFAULT_OPENROUTER_PRESETS = {"or-kimi": "~moonshotai/kimi-latest"}
DEFAULT_OPENROUTER_WEEKLY_BUDGET_USD = 10.0


def normalize_openrouter_preset(name: Any, model: Any) -> tuple[str, str]:
    """A preset's name, always or-..., and its OpenRouter model ID."""
    if not isinstance(name, str) or not isinstance(model, str):
        raise ValueError("A preset needs a name and a model.")
    name = "or-" + name.strip().lower().removeprefix("or-")
    if not re.fullmatch(r"or-[a-z0-9][a-z0-9._-]{0,36}", name):
        raise ValueError("Preset names use letters, digits, dots, dashes and underscores, such as or-kimi.")
    model = model.strip().removeprefix("openrouter/")
    if len(model) > 100 or not re.fullmatch(OPENROUTER_MODEL_PATTERN, model):
        raise ValueError("Enter an OpenRouter model ID, such as ~moonshotai/kimi-latest.")
    return name, model


def normalize_weekly_budget(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0 < raw <= 100_000:
        raise ValueError("The weekly budget must be an amount in USD above 0.")
    return round(float(raw), 2)


class OpenRouterStore:
    """Agent presets on OpenRouter models and the weekly budget their usage is shown against."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._presets = dict(DEFAULT_OPENROUTER_PRESETS)
        self._budget = DEFAULT_OPENROUTER_WEEKLY_BUDGET_USD
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("presets"), dict):
            self._presets = {}
            for name, model in data["presets"].items():
                try:
                    name, model = normalize_openrouter_preset(name, model)
                except ValueError:
                    continue
                self._presets[name] = model
        try:
            self._budget = normalize_weekly_budget(data.get("weekly_budget_usd"))
        except ValueError:
            pass

    def _save(self, presets: dict[str, str], budget: float) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"presets": presets, "weekly_budget_usd": budget}, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self._presets, self._budget = presets, budget

    def presets(self) -> dict[str, str]:
        with self._lock:
            return dict(self._presets)

    def weekly_budget(self) -> float:
        with self._lock:
            return self._budget

    def set_weekly_budget(self, budget: Any) -> None:
        budget = normalize_weekly_budget(budget)
        with self._lock:
            self._save(self._presets, budget)

    def save_preset(self, name: Any, model: Any, previous: Any = None) -> str:
        """Add a preset, or change the one named `previous`, keeping its place."""
        name, model = normalize_openrouter_preset(name, model)
        with self._lock:
            if previous is not None and previous not in self._presets:
                raise ValueError("This preset no longer exists.")
            if name != previous and name in self._presets:
                raise ValueError(f"There already is a preset named {name}.")
            if previous is None:
                presets = {**self._presets, name: model}
            else:
                presets = {name if key == previous else key: model if key == previous else value
                           for key, value in self._presets.items()}
            self._save(presets, self._budget)
        return name

    def delete_preset(self, name: str) -> bool:
        with self._lock:
            if name not in self._presets:
                return False
            self._save({key: value for key, value in self._presets.items() if key != name}, self._budget)
            return True
