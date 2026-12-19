"""Ollama (local models, free, private): structured output by passing the JSON schema as `format`."""

from __future__ import annotations

import httpx
from pydantic import ValidationError

from ...ports import Effort, T
from .errors import LLMError, ModelUnavailable
from .usage import UsageTracker

# enough for a full test file; at ~50 tokens/s it also ends well before the default 300 s timeout
MAX_OUTPUT = 8192


class OllamaLLM:
    def __init__(self, model: str, host: str = "http://localhost:11434", timeout: float = 300,
                 usage: UsageTracker | None = None, client: httpx.Client | None = None):
        self.model = model
        self.host = host.rstrip("/")
        self.usage = usage
        self.client = client or httpx.Client(timeout=timeout)

    def available(self) -> bool:
        """Server reachable and the model pulled."""
        try:
            tags = self.client.get(f"{self.host}/api/tags", timeout=3).json()
        except (httpx.HTTPError, ValueError):
            return False
        names = {m.get("name", "") for m in tags.get("models", [])}
        return self.model in names or f"{self.model}:latest" in names

    def structured(self, *, system: str, prompt: str, schema: type[T], effort: Effort = "medium",
                   max_tokens: int = 16000) -> T:
        body = {
            "model": self.model, "stream": False, "format": schema.model_json_schema(),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            # capped so a model stuck repeating itself stops well inside the timeout
            "options": {"temperature": 0.2, "num_ctx": 16384, "num_predict": min(max_tokens, MAX_OUTPUT)},
        }
        try:
            resp = self.client.post(f"{self.host}/api/chat", json=body)
        except httpx.TimeoutException as e:
            raise ModelUnavailable(f"Ollama ({self.model}) timed out") from e
        except httpx.HTTPError as e:
            raise ModelUnavailable(f"Ollama is not reachable at {self.host} ({e})") from e
        if resp.status_code == 404:
            raise LLMError(f"Ollama model '{self.model}' is not pulled: run `ollama pull {self.model}`")
        if resp.status_code >= 400:
            raise LLMError(f"Ollama error {resp.status_code}: {resp.text[:300]}")
        if self.usage:
            self.usage.record(f"ollama:{self.model}")
        content = resp.json().get("message", {}).get("content", "")
        try:
            return schema.model_validate_json(content)
        except ValidationError as e:
            raise LLMError(f"{self.model} returned output that did not match {schema.__name__}") from e
