"""Google Gemini (free tier), ported from the portfolio's shared llm.py (ai-recruiter version, with the
quota fallback and busy-model retry fixes).

`effort` low/medium -> the fast model (bigger daily quota), high and above -> the stronger model. When one model's
daily quota is used up, the call continues on the other; when the only model left is overloaded (503), it waits.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

from pydantic import ValidationError

from ...config import Settings
from ...ports import Effort, T
from .errors import LLMError, LLMRefusal, ModelUnavailable, QuotaExhausted
from .usage import UsageTracker

log = logging.getLogger(__name__)


class _Throttle:
    """Keeps each model under its requests-per-minute limit."""

    def __init__(self, rpm: int):
        self.interval = 60.0 / rpm if rpm > 0 else 0.0
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, model: str) -> None:
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next.get(model, 0.0))
            self._next[model] = start + self.interval
        if start > now:
            time.sleep(start - now)


class GeminiLLM:
    FAST_EFFORTS = {"low", "medium"}

    def __init__(self, cfg: Settings, client=None, usage: UsageTracker | None = None,
                 max_retries: int = 3):
        self.cfg = cfg
        if client is None:
            from google import genai
            from google.genai import types

            # reads GEMINI_API_KEY (or GOOGLE_API_KEY); timeout is in milliseconds
            client = genai.Client(http_options=types.HttpOptions(timeout=self.cfg.gemini_timeout_s * 1000))
        self.client = client
        self.usage = usage
        self.max_retries = max_retries
        self.throttle = _Throttle(self.cfg.gemini_rpm)
        self._no_thinking_cfg: set[str] = set()  # models that rejected a thinking level
        self._exhausted: set[str] = set()        # models whose daily free quota ran out in this session

    def _thinking(self, model: str):
        from google.genai import types

        level = self.cfg.gemini_thinking
        if level in ("", "default") or model in self._no_thinking_cfg:
            return None
        return types.ThinkingConfig(thinking_level=level.upper())

    def model_for(self, effort: Effort) -> str:
        return self.cfg.gemini_fast_model if effort in self.FAST_EFFORTS else self.cfg.gemini_model

    def structured(
        self, *, system: str, prompt: str, schema: type[T], effort: Effort = "medium", max_tokens: int = 16000
    ) -> T:
        return self._with_backup(self.model_for(effort),
                                 lambda m: self._call(m, system, prompt, schema, max_tokens))

    BUSY_WAITS = (20, 45, 90)  # seconds; free-tier 503 spikes usually pass within a minute or two

    def _patient(self, model: str, run, first: Exception):
        """The only model with quota left is overloaded: wait and retry it instead of giving up."""
        for wait in self.BUSY_WAITS:
            log.warning("%s is busy and the other model has no quota left; retrying in %ss", model, wait)
            time.sleep(wait)
            try:
                return run(model)
            except ModelUnavailable:
                continue
        raise ModelUnavailable(f"{model} stayed overloaded and the other model's daily quota is used up. "
                               "Finished steps are saved; try again in a few minutes.") from first

    def _with_backup(self, model: str, run):
        backup = self.cfg.gemini_fast_model if model == self.cfg.gemini_model else self.cfg.gemini_model
        if model in self._exhausted and backup not in self._exhausted:
            model, backup = backup, model
        try:
            return run(model)
        except QuotaExhausted:
            # Free-tier daily quotas are per model (the stronger one is small): finish the job on the other one.
            self._exhausted.add(model)
            if backup == model or backup in self._exhausted:
                raise
            log.warning("Daily quota for %s is used up; continuing on %s.", model, backup)
            try:
                return run(backup)
            except ModelUnavailable as busy:
                return self._patient(backup, run, busy)
        except ModelUnavailable as first:
            if backup == model:
                raise
            if backup in self._exhausted:
                return self._patient(model, run, first)
            log.warning("%s unavailable (%s); retrying on %s", model, first, backup)
            try:
                return run(backup)
            except QuotaExhausted:
                self._exhausted.add(backup)
                return self._patient(model, run, first)
            except ModelUnavailable as second:
                raise ModelUnavailable(f"Both Gemini models are unavailable right now ({first}). "
                                       "Free-tier demand spikes are usually short - try again in a few minutes.") from second

    def _call(self, model: str, system: str, prompt, schema: type[T], max_tokens: int) -> T:
        """One request with retries; returns a parsed `schema` object. `prompt` may be a list (file + text)."""
        from google.genai import errors, types

        def make_config():
            return types.GenerateContentConfig(
                system_instruction=system,
                response_mime_type="application/json",
                response_schema=schema,
                max_output_tokens=max_tokens,
                thinking_config=self._thinking(model),
            )

        config = make_config()
        for attempt in range(self.max_retries + 1):
            self.throttle.wait(model)
            try:
                resp = self.client.models.generate_content(model=model, contents=prompt, config=config)
                break
            except errors.APIError as e:
                if e.code == 400 and "thinking" in str(e.message).lower() and model not in self._no_thinking_cfg:
                    # This model doesn't accept that thinking level; fall back to its default.
                    self._no_thinking_cfg.add(model)
                    config = make_config()
                    continue
                if e.code == 429:
                    detail = json.dumps(e.details) if not isinstance(e.details, str) else e.details
                    if "PerDay" in detail or "per_day" in detail.lower():
                        raise QuotaExhausted(
                            f"Daily free-tier quota for {model} is used up (it resets at midnight Pacific time). "
                            "Cached results still work; or set TESTENG_GEMINI_MODEL / TESTENG_GEMINI_FAST_MODEL "
                            "to another free model."
                        ) from e
                    if attempt < self.max_retries:
                        m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', detail)
                        time.sleep(float(m.group(1)) + 1 if m else 15 * (attempt + 1))
                        continue
                    raise LLMError(f"Rate limited on {model}; wait a minute and retry.") from e
                if e.code in (401, 403) or (e.code == 400 and "API key" in str(e.message)):
                    raise LLMError("Gemini rejected the API key - check GEMINI_API_KEY in .env.") from e
                if e.code == 404:
                    raise LLMError(f"Gemini model '{model}' not found - check the model name in .env.") from e
                if e.code >= 500:
                    # One quick retry, then let _with_backup switch to the other model (free-tier 503s
                    # usually last minutes, so long waits on the same model just stall the plan).
                    if attempt < min(1, self.max_retries):
                        time.sleep(5 * (attempt + 1))
                        continue
                    raise ModelUnavailable(f"{model} is overloaded (HTTP {e.code})") from e
                raise LLMError(f"Gemini API error {e.code}: {e.message}") from e
            except ValueError as e:  # raised by the SDK when no key is configured
                if "api key" in str(e).lower() or "api_key" in str(e).lower():
                    raise LLMError("No Gemini API key found - set GEMINI_API_KEY in .env.") from e
                raise
            except Exception as e:
                if "timeout" not in type(e).__name__.lower() and "timed out" not in str(e).lower():
                    raise
                raise ModelUnavailable(
                    f"{model} took longer than {self.cfg.gemini_timeout_s}s (raise TESTENG_GEMINI_TIMEOUT "
                    "or set TESTENG_GEMINI_THINKING=minimal in .env)"
                ) from e

        if self.usage:
            self.usage.record(model)
        return self._parse(resp, schema, model)

    @staticmethod
    def _check_finish(resp, model: str) -> None:
        feedback = getattr(resp, "prompt_feedback", None)
        if feedback is not None and getattr(feedback, "block_reason", None):
            raise LLMRefusal(f"Gemini blocked the prompt ({feedback.block_reason}).")
        candidate = (resp.candidates or [None])[0]
        reason = str(getattr(candidate, "finish_reason", "") or "")
        if "SAFETY" in reason or "PROHIBITED" in reason or "BLOCKLIST" in reason:
            raise LLMRefusal(f"Gemini stopped the response for safety reasons ({reason}).")
        if "MAX_TOKENS" in reason:
            raise LLMError(f"{model} hit its output limit before finishing; try again or use a shorter input.")

    @classmethod
    def _parse(cls, resp, schema: type[T], model: str) -> T:
        cls._check_finish(resp, model)
        if isinstance(resp.parsed, schema):
            return resp.parsed
        try:
            return schema.model_validate_json(resp.text or "")
        except ValidationError as e:
            raise LLMError(f"{model} returned output that did not match {schema.__name__}: {e.errors()[:2]}") from e
