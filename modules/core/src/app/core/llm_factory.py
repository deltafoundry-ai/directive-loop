"""Provider-based LLM factory wrapping the Google GenAI SDK.

``create_llm_client`` dispatches on a case-insensitive provider name to a
``GeminiClient``, whose ``generate`` always streams and returns an ``LLMResult``.
No client is built at import time; the API key is read only when the factory runs.
"""

import logging
import os
import sys
import time
from dataclasses import dataclass

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

_HTTP_ATTEMPTS = 6

_GOOGLE_PROVIDERS = frozenset({"google", "gemini"})


@dataclass(frozen=True)
class LLMResult:
    """The outcome of one ``generate`` call."""

    text: str
    finish_reason: str
    output_tokens: int
    reasoning_tokens: int


def _require_env(key: str, provider: str) -> str:
    """Return the environment variable ``key``, raising ``ValueError`` when missing or empty."""
    value = os.environ.get(key)
    if not value:
        raise ValueError(f"Missing {key} environment variable for provider {provider!r}")
    return value


class GeminiClient:
    """A Google GenAI client that streams every call."""

    def __init__(
        self,
        model: str,
        api_key: str,
        timeout: float | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> None:
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature
        timeout_ms = int(timeout * 1000) if timeout is not None else None
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS),
            ),
        )

    async def generate(self, system: str, prompt: str) -> LLMResult:
        """Stream one completion and aggregate it into an ``LLMResult``."""
        start = time.monotonic()
        try:
            config = types.GenerateContentConfig(
                system_instruction=system or None,
                max_output_tokens=self._max_output_tokens,
                temperature=self._temperature,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                thinking_config=types.ThinkingConfig(include_thoughts=True),
            )
            stream = await self._client.aio.models.generate_content_stream(
                model=self._model, contents=prompt, config=config
            )
            parts_text: list[str] = []
            finish_reason = ""
            usage = None
            async for chunk in stream:
                if chunk.usage_metadata is not None:
                    usage = chunk.usage_metadata
                if not chunk.candidates:
                    continue
                candidate = chunk.candidates[0]
                if candidate.finish_reason is not None:
                    finish_reason = candidate.finish_reason.name
                if candidate.content is None or not candidate.content.parts:
                    continue
                for part in candidate.content.parts:
                    if part.text is not None and not part.thought:
                        parts_text.append(part.text)
            candidates_tokens = (usage.candidates_token_count or 0) if usage is not None else 0
            thoughts_tokens = (usage.thoughts_token_count or 0) if usage is not None else 0
            result = LLMResult(
                text="".join(parts_text),
                finish_reason=finish_reason,
                output_tokens=candidates_tokens + thoughts_tokens,
                reasoning_tokens=thoughts_tokens,
            )
        except Exception as exc:
            logger.info(
                "LLM call failed: model=%s duration=%.1fs error=%s",
                self._model,
                time.monotonic() - start,
                type(exc).__name__,
            )
            raise
        logger.info(
            "LLM call: model=%s duration=%.1fs finish_reason=%s output_tokens=%d reasoning_tokens=%d",
            self._model,
            time.monotonic() - start,
            result.finish_reason,
            result.output_tokens,
            result.reasoning_tokens,
        )
        return result


def create_llm_client(provider: str, model: str, **kwargs) -> GeminiClient:
    """Build the LLM client for ``provider``, forwarding ``kwargs`` to it unchanged."""
    if provider.lower() in _GOOGLE_PROVIDERS:
        return GeminiClient(model=model, api_key=_require_env("GOOGLE_API_KEY", "google"), **kwargs)
    raise ValueError(f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'.")


def log_calls_to_stderr() -> None:
    """Send this module's call log lines to stderr, once; touches no other logger."""
    if any(getattr(handler, "_llm_call_handler", False) for handler in logger.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler._llm_call_handler = True  # type: ignore[attr-defined]
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
