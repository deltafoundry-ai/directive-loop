import logging
import re
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from google.genai import types

from app.core import llm_factory
from app.core.llm_factory import (
    GeminiClient,
    LLMResult,
    create_llm_client,
    log_calls_to_stderr,
)

LOGGER_NAME = "app.core.llm_factory"


def make_chunk(
    text=None,
    thought=None,
    finish=None,
    candidates_tokens=None,
    thoughts_tokens=None,
    usage=False,
):
    parts = [types.Part(text=text, thought=thought)] if text is not None else []
    candidate = types.Candidate(
        content=types.Content(parts=parts) if parts else None,
        finish_reason=finish,
    )
    usage_metadata = None
    if usage:
        usage_metadata = types.GenerateContentResponseUsageMetadata(
            candidates_token_count=candidates_tokens,
            thoughts_token_count=thoughts_tokens,
        )
    return types.GenerateContentResponse(
        candidates=[candidate], usage_metadata=usage_metadata
    )


def fake_stream(chunks, raise_after=None):
    async def gen():
        for chunk in chunks:
            yield chunk
        if raise_after is not None:
            raise raise_after

    return gen()


@pytest.fixture
def sdk():
    """Patch genai.Client; return the mock class (instance at .return_value)."""
    with patch.object(llm_factory.genai, "Client") as client_cls:
        instance = client_cls.return_value
        instance.aio.models.generate_content_stream = AsyncMock(
            return_value=fake_stream([make_chunk(text="ok")])
        )
        instance.aio.models.generate_content = AsyncMock()
        yield client_cls


def set_stream(sdk, chunks, raise_after=None):
    sdk.return_value.aio.models.generate_content_stream = AsyncMock(
        return_value=fake_stream(chunks, raise_after)
    )


def stream_mock(sdk):
    return sdk.return_value.aio.models.generate_content_stream


def make_client(**kwargs):
    return GeminiClient(model="m", api_key="k", **kwargs)


@pytest.fixture
def google_key(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")


# 1. Anthropic rejection
@pytest.mark.parametrize("provider", ["anthropic", "Anthropic", "ANTHROPIC"])
def test_anthropic_rejected_in_any_casing(provider, monkeypatch, google_key, sdk):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    with pytest.raises(ValueError) as excinfo:
        create_llm_client(provider, "claude-model")
    assert str(excinfo.value) == (
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )
    sdk.assert_not_called()


# 2. API key resolution
@pytest.mark.parametrize("value", [None, ""])
def test_missing_or_empty_google_key_raises_value_error(value, monkeypatch, sdk):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)
    with pytest.raises(ValueError) as excinfo:
        create_llm_client("google", "m")
    assert not isinstance(excinfo.value, KeyError)
    assert str(excinfo.value) == (
        "Missing GOOGLE_API_KEY environment variable for provider 'google'"
    )


# 3. Case-insensitivity & aliases
@pytest.mark.parametrize("provider", ["google", "GOOGLE", "gemini", "Gemini"])
def test_google_aliases_resolve_to_gemini_client(provider, google_key, sdk):
    client = create_llm_client(provider, "m")
    assert isinstance(client, GeminiClient)
    assert sdk.call_args.kwargs["api_key"] == "test-key"


# 4. kwargs forwarding
def test_kwargs_forwarded_to_gemini_client(google_key, sdk):
    client = create_llm_client(
        "google", "m", timeout=30, max_output_tokens=65536, temperature=0.7
    )
    assert client._max_output_tokens == 65536
    assert client._temperature == 0.7
    assert client._model == "m"
    assert sdk.call_args.kwargs["http_options"].timeout == 30000


def test_factory_injects_no_default_max_output_tokens(google_key, sdk):
    client = create_llm_client("google", "m")
    assert client._max_output_tokens is None
    assert client._temperature is None


# 5. Streaming call
async def test_generate_streams_and_never_calls_generate_content(sdk):
    result = await make_client().generate("sys", "prompt")
    assert isinstance(result, LLMResult)
    assert result.text == "ok"
    stream_mock(sdk).assert_awaited_once()
    sdk.return_value.aio.models.generate_content.assert_not_called()


# 6. Timeout conversion
def test_timeout_seconds_converted_to_milliseconds(sdk):
    make_client(timeout=30)
    assert sdk.call_args.kwargs["http_options"].timeout == 30000


def test_timeout_none_stays_none(sdk):
    make_client(timeout=None)
    assert sdk.call_args.kwargs["http_options"].timeout is None


# 7. HTTP retries
def test_http_retry_attempts_is_six(sdk):
    make_client()
    options = sdk.call_args.kwargs["http_options"]
    assert options.retry_options.attempts == 6
    assert llm_factory._HTTP_ATTEMPTS == 6
    assert sdk.call_count == 1


# 8. Thought filtering & concatenation
async def test_thought_text_excluded_and_text_joined_across_chunks(sdk):
    set_stream(
        sdk,
        [
            make_chunk(text="thinking...", thought=True),
            make_chunk(text="Hello, "),
            make_chunk(text="wor"),
            make_chunk(text="ld", finish=types.FinishReason.STOP),
        ],
    )
    result = await make_client().generate("", "p")
    assert result.text == "Hello, world"
    assert "thinking" not in result.text


# 9. Finish reason
async def test_finish_reason_is_last_set_value_name(sdk):
    set_stream(
        sdk,
        [
            make_chunk(text="a", finish=types.FinishReason.STOP),
            make_chunk(text="b", finish=types.FinishReason.MAX_TOKENS),
            make_chunk(text="c"),
        ],
    )
    result = await make_client().generate("", "p")
    assert result.finish_reason == "MAX_TOKENS"


async def test_finish_reason_empty_when_never_set(sdk):
    set_stream(sdk, [make_chunk(text="a"), make_chunk(text="b")])
    result = await make_client().generate("", "p")
    assert result.finish_reason == ""


# 10. Token counts
async def test_token_counts_sum_candidates_and_thoughts(sdk):
    set_stream(
        sdk, [make_chunk(text="a", usage=True, candidates_tokens=8, thoughts_tokens=4)]
    )
    result = await make_client().generate("", "p")
    assert result.output_tokens == 12
    assert result.reasoning_tokens == 4


async def test_none_token_counts_read_as_zero(sdk):
    set_stream(
        sdk,
        [make_chunk(text="a", usage=True, candidates_tokens=7, thoughts_tokens=None)],
    )
    result = await make_client().generate("", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (7, 0)

    set_stream(
        sdk,
        [make_chunk(text="a", usage=True, candidates_tokens=None, thoughts_tokens=5)],
    )
    result = await make_client().generate("", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (5, 5)


async def test_no_usage_metadata_gives_zero_counts(sdk):
    set_stream(sdk, [make_chunk(text="a")])
    result = await make_client().generate("", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (0, 0)


# 11. Automatic function calling disabled
async def test_automatic_function_calling_disabled(sdk):
    await make_client().generate("s", "p")
    config = stream_mock(sdk).call_args.kwargs["config"]
    assert config.automatic_function_calling.disable is True


# 12. Last-chunk usage invariant
async def test_usage_taken_from_last_chunk_not_first_or_sum(sdk):
    set_stream(
        sdk,
        [
            make_chunk(text="a", usage=True, candidates_tokens=1, thoughts_tokens=1),
            make_chunk(text="b", usage=True, candidates_tokens=1500, thoughts_tokens=900),
        ],
    )
    result = await make_client().generate("", "p")
    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


async def test_usage_survives_trailing_chunk_without_usage(sdk):
    set_stream(
        sdk,
        [
            make_chunk(text="a", usage=True, candidates_tokens=1500, thoughts_tokens=900),
            make_chunk(text="b"),
        ],
    )
    result = await make_client().generate("", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (2400, 900)


# 13. Prompt / persona mapping
async def test_prompt_and_persona_mapping(sdk):
    await make_client(max_output_tokens=99, temperature=0.3).generate(
        "persona", "the prompt"
    )
    kwargs = stream_mock(sdk).call_args.kwargs
    assert kwargs["model"] == "m"
    assert kwargs["contents"] == "the prompt"
    assert kwargs["config"].system_instruction == "persona"
    assert kwargs["config"].max_output_tokens == 99
    assert kwargs["config"].temperature == 0.3


async def test_empty_system_becomes_none(sdk):
    await make_client().generate("", "the prompt")
    config = stream_mock(sdk).call_args.kwargs["config"]
    assert config.system_instruction is None


# 14. Thinking config
async def test_thinking_config_requests_thoughts(sdk):
    await make_client().generate("s", "p")
    config = stream_mock(sdk).call_args.kwargs["config"]
    assert config.thinking_config.include_thoughts is True


# 15. Call logging
async def test_success_logs_one_info_line(sdk, caplog):
    set_stream(
        sdk,
        [
            make_chunk(
                text="a",
                finish=types.FinishReason.STOP,
                usage=True,
                candidates_tokens=8,
                thoughts_tokens=4,
            )
        ],
    )
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        await make_client().generate("", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP "
        r"output_tokens=12 reasoning_tokens=4",
        records[0].getMessage(),
    )


async def test_failure_logs_one_info_line_and_reraises(sdk, caplog):
    error = httpx.RemoteProtocolError("dropped")
    set_stream(sdk, [make_chunk(text="a")], raise_after=error)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.RemoteProtocolError) as excinfo:
            await make_client().generate("", "p")
    assert excinfo.value is error
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError",
        records[0].getMessage(),
    )


async def test_call_failure_before_stream_is_logged_too(sdk, caplog):
    stream_mock(sdk).side_effect = httpx.ConnectError("nope")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.ConnectError):
            await make_client().generate("", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].getMessage().endswith("error=ConnectError")


def test_log_calls_to_stderr_is_idempotent_single_handler(capsys):
    module_logger = logging.getLogger(LOGGER_NAME)
    root_handlers = list(logging.getLogger().handlers)
    saved_handlers = list(module_logger.handlers)
    saved_level = module_logger.level
    try:
        module_logger.handlers = []
        module_logger.setLevel(logging.NOTSET)
        log_calls_to_stderr()
        log_calls_to_stderr()
        assert len(module_logger.handlers) == 1
        handler = module_logger.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        assert handler.stream is sys.stderr
        assert handler.formatter._fmt == "%(message)s"
        assert module_logger.level == logging.INFO
        assert logging.getLogger().handlers == root_handlers
    finally:
        module_logger.handlers = saved_handlers
        module_logger.setLevel(saved_level)


def test_llm_result_is_frozen():
    result = LLMResult("t", "STOP", 1, 0)
    with pytest.raises(Exception):
        result.text = "x"  # type: ignore[misc]


def test_module_has_no_langchain_or_anthropic_imports():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(llm_factory))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    for name in names:
        assert not name.startswith(("langchain", "langgraph", "anthropic"))
