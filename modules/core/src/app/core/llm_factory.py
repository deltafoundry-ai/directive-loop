"""Provider-based LLM client factory on the ``google-genai`` SDK.

Importing this module reads no API key and builds no client: both happen inside
``create_llm_client``.
"""

import logging
import os
import sys
import time
from dataclasses import dataclass

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

# Includes the first request.
_HTTP_ATTEMPTS = 6

# Set by log_calls_to_stderr's first call. Handlers attached by others don't count.
_stderr_switch_on = False


@dataclass(frozen=True)
class LLMResult:
    """The outcome of one generation call."""

    text: str
    finish_reason: str
    output_tokens: int
    reasoning_tokens: int


def _require_env(key: str, provider: str) -> str:
    """Return the environment variable ``key``, which must be set and non-empty."""
    value = os.environ.get(key)
    if not value:
        raise ValueError(
            f"Missing {key} environment variable for provider {provider!r}"
        )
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
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                # Seconds here, milliseconds in the SDK.
                timeout=None if timeout is None else int(timeout * 1000),
                retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS),
            ),
        )

    async def generate(self, system: str, prompt: str) -> LLMResult:
        """Stream one response and log one line with its outcome."""
        started = time.monotonic()
        try:
            result = await self._stream(system, prompt)
        except BaseException as exc:  # CancelledError is logged too.
            logger.info(
                "LLM call failed: model=%s duration=%.1fs error=%s",
                self._model,
                time.monotonic() - started,
                type(exc).__name__,
            )
            raise
        logger.info(
            "LLM call: model=%s duration=%.1fs finish_reason=%s "
            "output_tokens=%d reasoning_tokens=%d",
            self._model,
            time.monotonic() - started,
            result.finish_reason,
            result.output_tokens,
            result.reasoning_tokens,
        )
        return result

    async def _stream(self, system: str, prompt: str) -> LLMResult:
        """Collect the streamed chunks into an ``LLMResult``."""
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
                # Thought summaries keep bytes flowing while the model reasons.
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
            if candidate.finish_reason is not None:
                finish_reason = candidate.finish_reason.name
            if candidate.content is None:
                continue
            texts.extend(
                part.text
                for part in candidate.content.parts or []
                if part.text is not None and not part.thought
            )
        thoughts = (usage.thoughts_token_count or 0) if usage else 0
        candidates = (usage.candidates_token_count or 0) if usage else 0
        return LLMResult(
            text="".join(texts),
            finish_reason=finish_reason,
            output_tokens=candidates + thoughts,
            reasoning_tokens=thoughts,
        )


def create_llm_client(provider: str, model: str, **kwargs) -> GeminiClient:
    """Build the client for ``provider``, matched without regard to case.

    ``kwargs`` go to ``GeminiClient`` unchanged; no default is added here.
    """
    if provider.lower() in {"google", "gemini"}:
        return GeminiClient(
            model=model,
            api_key=_require_env("GOOGLE_API_KEY", "google"),
            **kwargs,
        )
    raise ValueError(
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )


def log_calls_to_stderr() -> None:
    """Send this module's per-call log lines to stderr. Later calls do nothing."""
    global _stderr_switch_on
    if _stderr_switch_on:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    _stderr_switch_on = True
