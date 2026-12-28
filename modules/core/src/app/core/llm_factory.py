"""Provider-dispatched LLM client factory (Gemini via the google-genai SDK)."""
import logging
import os
import sys
import time
from dataclasses import dataclass

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

_HTTP_ATTEMPTS = 6

_stderr_handler_installed = False


@dataclass(frozen=True)
class LLMResult:
    text: str
    finish_reason: str
    output_tokens: int
    reasoning_tokens: int


def _require_env(key: str, provider: str) -> str:
    """Return the environment variable ``key`` or raise ValueError if missing/empty."""
    value = os.environ.get(key)
    if not value:
        raise ValueError(f"Missing {key} environment variable for provider {provider!r}")
    return value


class GeminiClient:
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
            text_parts: list[str] = []
            finish_reason = ""
            usage = None
            async for chunk in stream:
                candidates = chunk.candidates
                if candidates:
                    candidate = candidates[0]
                    content = candidate.content
                    for part in (content.parts if content is not None else None) or []:
                        if part.text and not part.thought:
                            text_parts.append(part.text)
                    if candidate.finish_reason is not None:
                        finish_reason = candidate.finish_reason.name
                if chunk.usage_metadata is not None:
                    usage = chunk.usage_metadata
            candidates_tokens = (usage.candidates_token_count if usage else None) or 0
            thoughts_tokens = (usage.thoughts_token_count if usage else None) or 0
            result = LLMResult(
                text="".join(text_parts),
                finish_reason=finish_reason,
                output_tokens=candidates_tokens + thoughts_tokens,
                reasoning_tokens=thoughts_tokens,
            )
        except BaseException as exc:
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
    """Build the client for ``provider`` (case-insensitive: 'google' or 'gemini')."""
    if provider.lower() in {"google", "gemini"}:
        return GeminiClient(
            model=model, api_key=_require_env("GOOGLE_API_KEY", "google"), **kwargs
        )
    raise ValueError(
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )


def log_calls_to_stderr() -> None:
    """Attach one stderr handler to this module's logger and set it to INFO (idempotent)."""
    global _stderr_handler_installed
    if _stderr_handler_installed:
        return
    _stderr_handler_installed = True
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
