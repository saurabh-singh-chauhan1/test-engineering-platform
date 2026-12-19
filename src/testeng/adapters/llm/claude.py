"""Anthropic Claude (optional, paid): `uv sync --extra claude` and set ANTHROPIC_API_KEY."""

from __future__ import annotations

from ...ports import Effort, T
from .errors import LLMError, LLMRefusal
from .usage import UsageTracker

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ClaudeLLM:
    def __init__(self, model: str, client=None, usage: UsageTracker | None = None):
        try:
            import anthropic
        except ImportError as e:
            raise LLMError("The Claude provider needs the optional extra: uv sync --extra claude") from e
        self.model = model
        self.client = client or anthropic.Anthropic()
        self.usage = usage

    def structured(self, *, system: str, prompt: str, schema: type[T], effort: Effort = "medium",
                   max_tokens: int = 16000) -> T:
        import anthropic

        try:
            resp = self.client.beta.messages.parse(
                model=self.model,
                max_tokens=max_tokens,
                # Each agent's system prompt is stable, so cache it.
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": prompt}],
                output_format=schema,
                output_config={"effort": effort},
                # If Claude declines for policy reasons, the API retries on Anthropic's recommended substitute.
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.AuthenticationError as e:
            raise LLMError("Anthropic authentication failed - check ANTHROPIC_API_KEY in .env.") from e
        except anthropic.RateLimitError as e:
            raise LLMError("Rate limited by the Anthropic API - wait a minute and retry.") from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"Anthropic API error {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise LLMError("Could not reach the Anthropic API - check your connection.") from e
        if self.usage:
            self.usage.record(self.model)
        if resp.stop_reason == "refusal":
            raise LLMRefusal("The model declined this request.")
        if resp.stop_reason == "max_tokens":
            raise LLMError("Response hit max_tokens before finishing.")
        if resp.parsed_output is None:
            raise LLMError("Model returned no structured output.")
        return resp.parsed_output
