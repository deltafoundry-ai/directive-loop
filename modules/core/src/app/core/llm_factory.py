"""LLM factory: build a provider client and stream one token-metered generation."""

import dataclasses
import logging
import os
import sys
import time

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

_HTTP_ATTEMPTS: int = 6

_stderr_handler_added = False


@dataclasses.dataclass(frozen=True)
class LLMResult:
    text: str
    finish_reason: str
    output_tokens: int
    reasoning_tokens: int


def log_calls_to_stderr() -> None:
    """Write this module's call lines to stderr; only the first call does anything."""
    global _stderr_handler_added
    if _stderr_handler_added:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    _stderr_handler_added = True


def _require_env(key: str, provider: str) -> str:
    """Return the environment variable `key`; raise ValueError if missing or empty."""
    value = os.environ.get(key)
    if not value:
        raise ValueError(f"Missing {key} environment variable for provider {provider!r}")
    return value


class GeminiClient:
    """A streaming Gemini client bound to one model."""

    def __init__(
        self,
        model: str,
        api_key: str,
        timeout: float | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> None:
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                # The SDK counts milliseconds.
                timeout=int(timeout * 1000) if timeout is not None else None,
                retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS),
            ),
        )
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature

    async def generate(self, system: str, prompt: str) -> LLMResult:
        """Stream one generation and log one line for it, success or failure."""
        start_time = time.monotonic()
        try:
            result = await self._stream(system, prompt)
        except BaseException as exc:  # a cancellation is logged too
            logger.info(
                "LLM call failed: model=%s duration=%.1fs error=%s",
                self._model,
                time.monotonic() - start_time,
                type(exc).__name__,
            )
            raise
        logger.info(
            "LLM call: model=%s duration=%.1fs finish_reason=%s output_tokens=%d reasoning_tokens=%d",
            self._model,
            time.monotonic() - start_time,
            result.finish_reason,
            result.output_tokens,
            result.reasoning_tokens,
        )
        return result

    async def _stream(self, system: str, prompt: str) -> LLMResult:
        stream = await self._client.aio.models.generate_content_stream(
            model=self._model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system or None,
                max_output_tokens=self._max_output_tokens,
                temperature=self._temperature,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                # Thought summaries keep bytes arriving while the model reasons.
                thinking_config=types.ThinkingConfig(include_thoughts=True),
            ),
        )

        texts: list[str] = []
        finish_reason = ""
        usage = None
        async for chunk in stream:
            if chunk.usage_metadata is not None:
                usage = chunk.usage_metadata
            if not chunk.candidates:
                continue
            candidate = chunk.candidates[0]
            if candidate.finish_reason:
                finish_reason = candidate.finish_reason.name
            if candidate.content is None:
                continue
            for part in candidate.content.parts or []:
                if part.text and not getattr(part, "thought", False):
                    texts.append(part.text)

        reasoning_tokens = (usage.thoughts_token_count or 0) if usage else 0
        candidates_tokens = (usage.candidates_token_count or 0) if usage else 0
        return LLMResult(
            text="".join(texts),
            finish_reason=finish_reason,
            output_tokens=candidates_tokens + reasoning_tokens,
            reasoning_tokens=reasoning_tokens,
        )


def create_llm_client(provider: str, model: str, **kwargs) -> GeminiClient:
    """Return a client for `provider` (any casing); `kwargs` pass through unchanged."""
    if provider.lower() in ("google", "gemini"):
        api_key = _require_env("GOOGLE_API_KEY", "google")
        return GeminiClient(model=model, api_key=api_key, **kwargs)
    raise ValueError(f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'.")
