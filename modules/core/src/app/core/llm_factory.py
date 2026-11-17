"""LLM factory: provider-based client creation and the Google GenAI streaming client."""

import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Any

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

_HTTP_ATTEMPTS: int = 6


@dataclass(frozen=True)
class LLMResult:
    """Immutable result of one LLM generation call."""

    text: str
    finish_reason: str
    output_tokens: int
    reasoning_tokens: int


def _require_env(key: str, provider: str) -> str:
    """Return the environment variable's value; raise ValueError if missing or empty."""
    value = os.environ.get(key)
    if not value:
        raise ValueError(
            f"Missing {key} environment variable for provider {provider!r}"
        )
    return value


class GeminiClient:
    """Google GenAI client wrapper that always streams."""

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
                timeout=int(timeout * 1000) if timeout is not None else None,
                retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS),
            ),
        )
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature

    async def generate(self, system: str, prompt: str) -> LLMResult:
        start = time.monotonic()
        try:
            stream = await self._client.aio.models.generate_content_stream(
                model=self._model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system or None,
                    max_output_tokens=self._max_output_tokens,
                    temperature=self._temperature,
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(
                        disable=True
                    ),
                    thinking_config=types.ThinkingConfig(include_thoughts=True),
                ),
            )
            fragments: list[str] = []
            finish_reason = ""
            output_tokens = 0
            reasoning_tokens = 0
            async for chunk in stream:
                candidates = chunk.candidates
                if candidates:
                    candidate = candidates[0]
                    content = candidate.content
                    for part in (content.parts if content else None) or []:
                        if part.text and not part.thought:
                            fragments.append(part.text)
                    if candidate.finish_reason is not None:
                        finish_reason = candidate.finish_reason.name
                usage = chunk.usage_metadata
                if usage is not None:
                    thoughts = usage.thoughts_token_count or 0
                    output_tokens = (usage.candidates_token_count or 0) + thoughts
                    reasoning_tokens = thoughts
        except Exception as exc:
            logger.info(
                "LLM call failed: model=%s duration=%.1fs error=%s",
                self._model,
                time.monotonic() - start,
                type(exc).__name__,
            )
            raise

        logger.info(
            "LLM call: model=%s duration=%.1fs finish_reason=%s "
            "output_tokens=%d reasoning_tokens=%d",
            self._model,
            time.monotonic() - start,
            finish_reason,
            output_tokens,
            reasoning_tokens,
        )
        return LLMResult(
            text="".join(fragments),
            finish_reason=finish_reason,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
        )


def create_llm_client(provider: str, model: str, **kwargs: Any) -> GeminiClient:
    """Create the client for ``provider`` (case-insensitive: 'google' or 'gemini')."""
    if provider.lower() in {"google", "gemini"}:
        api_key = _require_env("GOOGLE_API_KEY", "google")
        return GeminiClient(model=model, api_key=api_key, **kwargs)
    raise ValueError(
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )


def log_calls_to_stderr() -> None:
    """Route this module's call log lines to stderr; idempotent."""
    if any(getattr(h, "_llm_factory_stderr", False) for h in logger.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler._llm_factory_stderr = True  # type: ignore[attr-defined]
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
