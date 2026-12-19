"""LLM router: which model does which job, and the per-run budget for cloud calls.

- bulk tier (writing and fixing tests): the local model when Ollama is reachable, otherwise the hard provider's
  fast model (effort "medium").
- hard tier (ambiguous failure classification, tests the bulk model failed on): the hard provider's strong model.

Cloud calls answered from the cache are free and do not count against TESTENG_RUN_BUDGET_CALLS.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Literal

from ...config import Settings
from ...observability import LLM_CALLS, span
from ...ports import LLM, T
from .cache import CachedLLM
from .errors import BudgetExhausted, LLMError
from .ollama import OllamaLLM
from .usage import UsageTracker

log = logging.getLogger(__name__)
Tier = Literal["bulk", "hard"]


@dataclass
class Provider:
    name: str          # "ollama:qwen2.5-coder:7b", "gemini", "anthropic"
    llm: LLM
    cloud: bool


@dataclass
class CallStats:
    cloud_calls: int = 0
    cached_calls: int = 0
    local_calls: int = 0
    bulk_fallbacks: int = 0   # local-model calls that failed and went to the hard model
    by_task: dict[str, int] = field(default_factory=dict)


class LLMRouter:
    def __init__(self, hard: Provider, bulk: Provider | None = None, budget: int = 50):
        self.hard_provider = hard
        self.bulk_provider = bulk
        self.budget = budget
        self.stats = CallStats()

    def describe(self) -> str:
        if self.bulk_provider:
            bulk = self.bulk_provider.name
        elif self.hard_provider.cloud:   # cloud providers have a cheaper fast model for bulk work
            bulk = f"{self.hard_provider.name} (fast model)"
        else:                            # a local model does both tiers itself
            bulk = self.hard_provider.name
        return f"bulk={bulk} · hard={self.hard_provider.name} · budget={self.budget} cloud calls"

    def call(self, tier: Tier, task: str, *, system: str, prompt: str, schema: type[T],
             max_tokens: int = 16000) -> T:
        if tier == "bulk" and self.bulk_provider is not None:
            try:
                return self._invoke(self.bulk_provider, "medium", tier, task, system=system, prompt=prompt,
                                    schema=schema, max_tokens=max_tokens)
            except BudgetExhausted:
                raise
            except LLMError as e:
                # a small local model can time out or ramble into broken JSON; one bad answer
                # should not stop the run, so this call goes to the hard model instead
                log.warning("%s failed on %s (%s); using %s for this call.",
                            self.bulk_provider.name, task, e, self.hard_provider.name)
                self.stats.bulk_fallbacks += 1
                return self._invoke(self.hard_provider, "medium", tier, task, system=system, prompt=prompt,
                                    schema=schema, max_tokens=max_tokens)
        effort = "high" if tier == "hard" else "medium"
        return self._invoke(self.hard_provider, effort, tier, task, system=system, prompt=prompt,
                            schema=schema, max_tokens=max_tokens)

    def _invoke(self, provider: Provider, effort: str, tier: Tier, task: str, *, system: str, prompt: str,
                schema: type[T], max_tokens: int) -> T:
        cached = isinstance(provider.llm, CachedLLM) and provider.llm.has(
            system=system, prompt=prompt, schema=schema, effort=effort)
        if provider.cloud and not cached and self.stats.cloud_calls >= self.budget:
            raise BudgetExhausted(f"this run used its {self.budget} cloud LLM calls (TESTENG_RUN_BUDGET_CALLS); "
                                  "progress is saved, `testeng resume <run>` continues with a fresh budget")
        source = "cache" if cached else ("cloud" if provider.cloud else "local")
        with span(f"llm.{task}", **{"gen_ai.system": provider.name.split(" ")[0].split(":")[0],
                                    "gen_ai.request.model": provider.name, "gen_ai.operation.name": "chat",
                                    "testeng.tier": tier, "testeng.task": task, "testeng.llm_source": source,
                                    "testeng.schema": schema.__name__}):
            result = provider.llm.structured(system=system, prompt=prompt, schema=schema,  # type: ignore[arg-type]
                                             effort=effort, max_tokens=max_tokens)
        LLM_CALLS.labels(provider.name, task, source).inc()
        if cached:
            self.stats.cached_calls += 1
        elif provider.cloud:
            self.stats.cloud_calls += 1
        else:
            self.stats.local_calls += 1
        self.stats.by_task[task] = self.stats.by_task.get(task, 0) + 1
        return result


class _ReplayOnly:
    """Stands in for a cloud model with no key in replay mode (CI's eval gate); the cache never calls it."""

    def structured(self, **_kw):
        raise LLMError("replay mode: this call was not recorded")


def _provider(spec: str, cfg: Settings, usage: UsageTracker) -> Provider:
    kind, _, model = spec.partition(":")
    kind = kind.strip().lower()
    if kind == "ollama":
        llm: LLM = OllamaLLM(model or "qwen2.5-coder:7b", cfg.ollama_host, cfg.ollama_timeout_s, usage)
        name, cloud = f"ollama:{model or 'qwen2.5-coder:7b'}", False
    elif kind == "gemini":
        from .gemini import GeminiLLM

        try:
            llm = GeminiLLM(cfg, usage=usage)
        except ValueError as e:  # the SDK refuses to build a client without a key
            if not (cfg.llm_replay and cfg.cache_enabled):
                raise LLMError("No Gemini API key: add GEMINI_API_KEY to .env (free key at "
                               "https://aistudio.google.com/apikey), or run fully local with "
                               "TESTENG_LLM_HARD=ollama:qwen2.5-coder:7b") from e
            llm = _ReplayOnly()  # replay answers from the cache and never calls the model, so no key is needed
        name, cloud = f"gemini ({cfg.gemini_fast_model} / {cfg.gemini_model})", True
    elif kind in ("anthropic", "claude"):
        from .claude import ClaudeLLM

        llm = ClaudeLLM(model or cfg.claude_model, usage=usage)
        name, cloud = f"anthropic:{model or cfg.claude_model}", True
    else:
        raise LLMError(f"unknown LLM provider '{spec}' (use ollama:<model>, gemini or anthropic)")
    if cfg.cache_enabled:
        llm = CachedLLM(llm, cfg.cache_dir, name, usage, replay_only=cfg.llm_replay)
    return Provider(name, llm, cloud)


def make_router(cfg: Settings) -> LLMRouter:
    usage = UsageTracker(cfg.usage_path)
    hard = _provider(cfg.llm_hard, cfg, usage)
    bulk = None
    if cfg.llm_bulk and cfg.llm_bulk.strip().lower() != cfg.llm_hard.strip().lower():
        bulk = _provider(cfg.llm_bulk, cfg, usage)
        inner = bulk.llm.inner if isinstance(bulk.llm, CachedLLM) else bulk.llm
        if isinstance(inner, OllamaLLM) and not inner.available():
            log.warning("Ollama model %s is not available at %s; bulk work uses %s's fast model instead.",
                        inner.model, inner.host, hard.name)
            bulk = None
    return LLMRouter(hard, bulk, cfg.run_budget_calls)
