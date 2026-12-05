"""Provider-based LLM instantiation layer (Gemini streaming via ``google-genai``)."""

import logging
import os
import sys
import time
from dataclasses import dataclass

from google import genai
from google.genai import types

_HTTP_ATTEMPTS: int = 6

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMResult:
    text: str
    finish_reason: str
    output_tokens: int
    reasoning_tokens: int


def _require_env(key: str, provider: str) -> str:
    """Return the environment variable ``key`` or raise ``ValueError`` when missing or empty."""
    val = os.environ.get(key)
    if not val:
        raise ValueError(f"Missing {key} environment variable for provider {provider!r}")
    return val


class GeminiClient:
    def __init__(
        self,
        model: str,
        api_key: str,
        timeout: float | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> None:
        timeout_ms = int(timeout * 1000) if timeout is not None else None
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS),
            ),
        )
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature

    async def generate(self, system: str, prompt: str) -> LLMResult:
        start_time = time.monotonic()
        try:
            stream = await self._client.aio.models.generate_content_stream(
                model=self._model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system or None,
                    max_output_tokens=self._max_output_tokens,
                    temperature=self._temperature,
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    thinking_config=types.ThinkingConfig(include_thoughts=True),
                ),
            )
            text_parts: list[str] = []
            finish_reason = ""
            candidates_tokens = 0
            thoughts_tokens = 0
            async for chunk in stream:
                if chunk.candidates:
                    candidate = chunk.candidates[0]
                    content = getattr(candidate, "content", None)
                    for part in (getattr(content, "parts", None) or []):
                        if part.text and not getattr(part, "thought", False):
                            text_parts.append(part.text)
                    if candidate.finish_reason:
                        finish_reason = candidate.finish_reason.name
                usage = chunk.usage_metadata
                if usage is not None:
                    candidates_tokens = usage.candidates_token_count or 0
                    thoughts_tokens = usage.thoughts_token_count or 0
            result = LLMResult(
                text="".join(text_parts),
                finish_reason=finish_reason,
                output_tokens=candidates_tokens + thoughts_tokens,
                reasoning_tokens=thoughts_tokens,
            )
        except Exception as exc:
            duration = time.monotonic() - start_time
            logger.info(
                "LLM call failed: model=%s duration=%.1fs error=%s",
                self._model,
                duration,
                type(exc).__name__,
            )
            raise
        duration = time.monotonic() - start_time
        logger.info(
            "LLM call: model=%s duration=%.1fs finish_reason=%s output_tokens=%d reasoning_tokens=%d",
            self._model,
            duration,
            result.finish_reason,
            result.output_tokens,
            result.reasoning_tokens,
        )
        return result


def create_llm_client(provider: str, model: str, **kwargs) -> GeminiClient:
    """Instantiate the client for ``provider`` (case-insensitive: ``google`` or ``gemini``)."""
    if provider.lower() in {"google", "gemini"}:
        return GeminiClient(model=model, api_key=_require_env("GOOGLE_API_KEY", "google"), **kwargs)
    raise ValueError(f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'.")


def log_calls_to_stderr() -> None:
    """Route this module's per-call log lines to stderr, once."""
    if any(getattr(h, "_llm_factory_stderr", False) for h in logger.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler._llm_factory_stderr = True  # type: ignore[attr-defined]
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
