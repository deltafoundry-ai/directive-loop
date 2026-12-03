"""Provider-based LLM factory and streaming Gemini client wrapper."""
import logging
import os
import sys
import time
from dataclasses import dataclass

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

_HTTP_ATTEMPTS = 6

_SUPPORTED_PROVIDERS = {"google", "gemini"}


@dataclass(frozen=True)
class LLMResult:
    """Result of one LLM generation call."""

    text: str
    finish_reason: str
    output_tokens: int
    reasoning_tokens: int


def _require_env(key: str, provider: str) -> str:
    """Return the environment variable `key`, or raise ValueError if missing or empty."""
    value = os.environ.get(key)
    if not value:
        raise ValueError(f"Missing {key} environment variable for provider {provider!r}")
    return value


class GeminiClient:
    """Streaming wrapper around the Google GenAI SDK client."""

    def __init__(
        self,
        model: str,
        api_key: str,
        timeout: float | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ):
        http_options = types.HttpOptions(
            timeout=int(timeout * 1000) if timeout is not None else None,
            retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS),
        )
        self._client = genai.Client(api_key=api_key, http_options=http_options)
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature

    async def generate(self, system: str, prompt: str) -> LLMResult:
        """Stream one generation and return the aggregated result."""
        start = time.monotonic()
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
            parts_text: list[str] = []
            finish_reason = ""
            usage = None
            async for chunk in stream:
                candidates = getattr(chunk, "candidates", None)
                if candidates:
                    candidate = candidates[0]
                    content = getattr(candidate, "content", None)
                    for part in (getattr(content, "parts", None) or []):
                        if part.text and not part.thought:
                            parts_text.append(part.text)
                    if getattr(candidate, "finish_reason", None):
                        finish_reason = candidate.finish_reason.name
                if getattr(chunk, "usage_metadata", None) is not None:
                    usage = chunk.usage_metadata
        except Exception as exc:
            logger.info(
                "LLM call failed: model=%s duration=%.1fs error=%s",
                self._model,
                time.monotonic() - start,
                type(exc).__name__,
            )
            raise

        candidates_tokens = (usage.candidates_token_count or 0) if usage is not None else 0
        reasoning_tokens = (usage.thoughts_token_count or 0) if usage is not None else 0
        result = LLMResult(
            text="".join(parts_text),
            finish_reason=finish_reason,
            output_tokens=candidates_tokens + reasoning_tokens,
            reasoning_tokens=reasoning_tokens,
        )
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
    """Construct the client for `provider` (case-insensitive: 'google' or 'gemini')."""
    if provider.lower() in _SUPPORTED_PROVIDERS:
        return GeminiClient(
            model=model,
            api_key=_require_env("GOOGLE_API_KEY", "google"),
            **kwargs,
        )
    raise ValueError(f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'.")


def log_calls_to_stderr() -> None:
    """Attach one stderr handler to this module's logger and set it to INFO (idempotent)."""
    if any(getattr(h, "_llm_factory_stderr", False) for h in logger.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler._llm_factory_stderr = True  # type: ignore[attr-defined]
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
