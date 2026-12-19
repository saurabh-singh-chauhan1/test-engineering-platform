"""Counts LLM calls per model per day (Gemini's free quotas reset at midnight Pacific time)."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


class UsageTracker:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    @staticmethod
    def today() -> str:
        return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def record(self, model: str, cached: bool = False) -> None:
        with self._lock:
            data = self._read()
            day = data.setdefault(self.today(), {})
            key = f"{model} (cached)" if cached else model
            day[key] = day.get(key, 0) + 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, indent=1), encoding="utf-8")

    def get_today(self) -> dict[str, int]:
        return self._read().get(self.today(), {})
