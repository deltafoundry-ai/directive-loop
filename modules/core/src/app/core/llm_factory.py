"""LLM client factory and the streaming Gemini client."""
import asyncio  # noqa: F401  (declared by the milestone's import list)
import logging
import os
import sys
import time
from dataclasses import dataclass

from google import genai
from google.genai import types

_HTTP_ATTEMPTS = 6

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMResult:
    text: str
    finish_reason: str
    output_tokens: int
    reasoning_tokens: int


def _require_env(key: str, provider: str) -> str:
    """Return the environment variable, or raise ValueError when missing or empty."""
    if not os.environ.get(key):
        raise ValueError(f"Missing {key} environment variable for provider {provider!r}")
    return os.environ[key]


class GeminiClient:
    """Streaming client on the google-genai SDK."""

    def __init__(
        self,
        model: str,
        api_key: str,
        timeout: float | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> None:
        http_options = types.HttpOptions(
            timeout=int(timeout * 1000) if timeout is not None else None,
            retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS),
        )
        self._client = genai.Client(api_key=api_key, http_options=http_options)
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature

    async def generate(self, system: str, prompt: str) -> LLMResult:
        config = types.GenerateContentConfig(
            system_instruction=system or None,
            max_output_tokens=self._max_output_tokens,
            temperature=self._temperature,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(include_thoughts=True),
        )
        start = time.monotonic()
        try:
            texts: list[str] = []
            finish_reason = ""
            usage = None
            stream = await self._client.aio.models.generate_content_stream(
                model=self._model, contents=prompt, config=config
            )
            async for chunk in stream:
                if chunk.usage_metadata is not None:
                    usage = chunk.usage_metadata
                if not chunk.candidates:
                    continue
                candidate = chunk.candidates[0]
                if candidate.finish_reason is not None:
                    finish_reason = candidate.finish_reason.name
                content = candidate.content
                for part in (content.parts or []) if content is not None else []:
                    if part.text and not getattr(part, "thought", False):
                        texts.append(part.text)
            thoughts = (usage.thoughts_token_count or 0) if usage is not None else 0
            candidates = (usage.candidates_token_count or 0) if usage is not None else 0
            result = LLMResult(
                text="".join(texts),
                finish_reason=finish_reason,
                output_tokens=candidates + thoughts,
                reasoning_tokens=thoughts,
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


def log_calls_to_stderr() -> None:
    """Attach one stderr handler to this module's logger, once."""
    if logger.handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def create_llm_client(provider: str, model: str, **kwargs) -> GeminiClient:
    """Build the client for a provider; only 'google' / 'gemini' are supported."""
    if provider.lower() in ("google", "gemini"):
        api_key = _require_env("GOOGLE_API_KEY", "google")
        return GeminiClient(model=model, api_key=api_key, **kwargs)
    raise ValueError(f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'.")
