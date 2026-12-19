"""Disk cache keyed on (provider, schema, effort, system, prompt).

Same input -> same saved answer with no API call. This is also what makes resume cheap: a run that stopped on a
quota limit replays its earlier calls from the cache and only pays for the calls it had not made yet.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pydantic import ValidationError

from ...ports import LLM, Effort, T
from .errors import LLMError
from .usage import UsageTracker


class CachedLLM:
    def __init__(self, inner: LLM, cache_dir: Path, namespace: str, usage: UsageTracker | None = None,
                 replay_only: bool = False):
        self.replay_only = replay_only
        self.inner = inner
        self.dir = cache_dir
        self.namespace = namespace
        self.usage = usage
        self.dir.mkdir(parents=True, exist_ok=True)

    def _key(self, system: str, prompt: str, schema: type, effort: str) -> Path:
        schema_sig = json.dumps(schema.model_json_schema(), sort_keys=True)
        raw = "\x1f".join([self.namespace, schema.__name__, schema_sig, effort, system, prompt])
        return self.dir / f"{schema.__name__}-{hashlib.sha256(raw.encode()).hexdigest()[:24]}.json"

    def has(self, *, system: str, prompt: str, schema: type, effort: str) -> bool:
        return self._key(system, prompt, schema, effort).exists()

    def structured(self, *, system: str, prompt: str, schema: type[T], effort: Effort = "medium",
                   max_tokens: int = 16000) -> T:
        path = self._key(system, prompt, schema, effort)
        if path.exists():
            try:
                result = schema.model_validate_json(path.read_text(encoding="utf-8"))
                if self.usage:
                    self.usage.record(self.namespace, cached=True)
                return result
            except ValidationError:
                path.unlink(missing_ok=True)
        if self.replay_only:
            raise LLMError(f"replay mode: no recorded {schema.__name__} response for this prompt (record the eval "
                           "with a live model first, or the prompts changed since it was recorded)")
        result = self.inner.structured(system=system, prompt=prompt, schema=schema, effort=effort,
                                       max_tokens=max_tokens)
        path.write_text(result.model_dump_json(), encoding="utf-8")
        return result
