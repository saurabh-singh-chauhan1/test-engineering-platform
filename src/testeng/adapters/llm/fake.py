"""Scripted LLM for offline tests and demos: answers come from a function of (schema name, prompt)."""

from __future__ import annotations

from collections.abc import Callable

from ...ports import Effort, T


class ScriptedLLM:
    def __init__(self, respond: Callable[[str, str, str], dict]):
        self.respond = respond   # (schema name, system, prompt) -> dict for the schema
        self.calls: list[tuple[str, str]] = []

    def structured(self, *, system: str, prompt: str, schema: type[T], effort: Effort = "medium",
                   max_tokens: int = 16000) -> T:
        self.calls.append((schema.__name__, prompt))
        return schema.model_validate(self.respond(schema.__name__, system, prompt))
