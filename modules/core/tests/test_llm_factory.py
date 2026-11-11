import ast
import logging
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from google.genai import types

from app.core import llm_factory
from app.core.llm_factory import GeminiClient, LLMResult, create_llm_client, log_calls_to_stderr

LOGGER_NAME = "app.core.llm_factory"


def _chunk(text=None, thought=None, finish=None, usage=None):
    candidates = None
    if text is not None or finish is not None:
        parts = [types.Part(text=text, thought=thought)] if text is not None else []
        candidates = [
            types.Candidate(content=types.Content(role="model", parts=parts), finish_reason=finish)
        ]
    return types.GenerateContentResponse(candidates=candidates, usage_metadata=usage)


def _usage(candidates=None, thoughts=None):
    return types.GenerateContentResponseUsageMetadata(
        candidates_token_count=candidates, thoughts_token_count=thoughts
    )


class _Stream:
    def __init__(self, chunks, error=None):
        self._chunks = chunks
        self._error = error

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for c in self._chunks:
            yield c
        if self._error:
            raise self._error


@pytest.fixture
def sdk():
    """Patch genai.Client; yield (client_cls, models mock) with a configurable stream."""
    with patch.object(llm_factory.genai, "Client") as client_cls:
        models = client_cls.return_value.aio.models
        models.generate_content_stream = AsyncMock(return_value=_Stream([]))
        yield client_cls, models


def _client(sdk, chunks, error=None, **kwargs):
    _, models = sdk
    models.generate_content_stream = AsyncMock(return_value=_Stream(chunks, error))
    return GeminiClient(model=kwargs.pop("model", "m"), api_key="k", **kwargs), models


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "secret")


# ---- factory ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["google", "GOOGLE", "gemini", "Gemini"])
def test_provider_case_insensitive(sdk, api_key, name):
    assert isinstance(create_llm_client(name, "model"), GeminiClient)
    assert sdk[0].call_args.kwargs["api_key"] == "secret"


@pytest.mark.parametrize("value", [None, ""])
def test_missing_api_key_is_value_error(sdk, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)
    with pytest.raises(ValueError, match="Missing GOOGLE_API_KEY environment variable for provider 'google'"):
        create_llm_client("google", "model")


def test_unknown_provider_exact_message(sdk, api_key):
    with pytest.raises(ValueError) as exc:
        create_llm_client("openai", "model")
    assert str(exc.value) == "Unknown provider 'openai'. Supported providers: 'google', 'gemini'."


@pytest.mark.parametrize("name", ["anthropic", "Anthropic", "ANTHROPIC"])
def test_anthropic_rejected(sdk, api_key, monkeypatch, name):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    with pytest.raises(ValueError) as exc:
        create_llm_client(name, "claude-model")
    assert str(exc.value) == f"Unknown provider {name!r}. Supported providers: 'google', 'gemini'."


def test_kwargs_forwarded(sdk, api_key):
    client = create_llm_client("google", "m", timeout=30, temperature=0.5, max_output_tokens=65536)
    assert client._temperature == 0.5
    assert client._max_output_tokens == 65536
    assert sdk[0].call_args.kwargs["http_options"].timeout == 30000


def test_factory_adds_no_default_budget(sdk, api_key):
    client = create_llm_client("google", "m")
    assert client._max_output_tokens is None
    assert client._temperature is None


# ---- client -----------------------------------------------------------------


async def test_generate_streams_never_non_streaming(sdk):
    client, models = _client(sdk, [_chunk(text="hi")])
    result = await client.generate("s", "p")
    assert isinstance(result, LLMResult)
    models.generate_content_stream.assert_awaited_once()
    assert not sdk[0].return_value.aio.models.generate_content.called
    assert not sdk[0].return_value.models.generate_content.called


def test_timeout_seconds_to_milliseconds(sdk):
    GeminiClient(model="m", api_key="k", timeout=30)
    assert sdk[0].call_args.kwargs["http_options"].timeout == 30000


def test_timeout_none_stays_none(sdk):
    GeminiClient(model="m", api_key="k")
    assert sdk[0].call_args.kwargs["http_options"].timeout is None


def test_retry_attempts_is_six(sdk):
    GeminiClient(model="m", api_key="k")
    assert sdk[0].call_args.kwargs["http_options"].retry_options.attempts == 6
    assert llm_factory._HTTP_ATTEMPTS == 6


async def test_thoughts_excluded_and_text_joined(sdk):
    client, _ = _client(
        sdk,
        [
            _chunk(text="secret reasoning", thought=True),
            _chunk(text="Hel"),
            _chunk(text="lo", thought=False),
        ],
    )
    result = await client.generate("s", "p")
    assert result.text == "Hello"
    assert "secret" not in result.text


async def test_finish_reason_is_last_set_name(sdk):
    client, _ = _client(
        sdk,
        [
            _chunk(text="a", finish=types.FinishReason.STOP),
            _chunk(text="b", finish=types.FinishReason.MAX_TOKENS),
            _chunk(text="c"),
        ],
    )
    assert (await client.generate("s", "p")).finish_reason == "MAX_TOKENS"


async def test_finish_reason_defaults_empty(sdk):
    client, _ = _client(sdk, [_chunk(text="a")])
    assert (await client.generate("s", "p")).finish_reason == ""


async def test_tokens_sum_candidates_and_thoughts(sdk):
    client, _ = _client(sdk, [_chunk(text="a", usage=_usage(8, 4))])
    result = await client.generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (12, 4)


async def test_none_counts_read_as_zero(sdk):
    client, _ = _client(sdk, [_chunk(text="a", usage=_usage(None, 7))])
    result = await client.generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (7, 7)
    client, _ = _client(sdk, [_chunk(text="a", usage=_usage(5, None))])
    result = await client.generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (5, 0)


async def test_no_usage_metadata_is_zero(sdk):
    client, _ = _client(sdk, [_chunk(text="a")])
    result = await client.generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (0, 0)


async def test_usage_taken_from_last_chunk_only(sdk):
    client, _ = _client(
        sdk,
        [
            _chunk(text="a", usage=_usage(1, 1)),
            _chunk(text="b", usage=_usage(1500, 900)),
            _chunk(text="c"),
        ],
    )
    result = await client.generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (2400, 900)


async def test_call_config_and_arguments(sdk):
    client, models = _client(
        sdk, [_chunk(text="a")], model="gemini-x", max_output_tokens=65536, temperature=0.2
    )
    await client.generate("persona", "the prompt")
    kwargs = models.generate_content_stream.call_args.kwargs
    config = kwargs["config"]
    assert kwargs["model"] == "gemini-x"
    assert kwargs["contents"] == "the prompt"
    assert config.system_instruction == "persona"
    assert config.max_output_tokens == 65536
    assert config.temperature == 0.2
    assert config.automatic_function_calling.disable is True
    assert config.thinking_config.include_thoughts is True


async def test_empty_system_becomes_none(sdk):
    client, models = _client(sdk, [_chunk(text="a")])
    await client.generate("", "p")
    assert models.generate_content_stream.call_args.kwargs["config"].system_instruction is None


# ---- logging ----------------------------------------------------------------


async def test_success_logs_exactly_one_info_line(sdk, caplog):
    client, _ = _client(
        sdk, [_chunk(text="a", finish=types.FinishReason.STOP, usage=_usage(8, 4))]
    )
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        await client.generate("s", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.match(
        r"^LLM call: model=m duration=\d+\.\ds finish_reason=STOP output_tokens=12 reasoning_tokens=4$",
        records[0].getMessage(),
    )


async def test_failure_logs_one_line_and_propagates(sdk, caplog):
    client, _ = _client(sdk, [_chunk(text="a")], error=httpx.RemoteProtocolError("boom"))
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.RemoteProtocolError):
            await client.generate("s", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.match(
        r"^LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError$",
        records[0].getMessage(),
    )


async def test_call_failure_before_stream_logs_failure(sdk, caplog):
    _, models = sdk
    models.generate_content_stream = AsyncMock(side_effect=ValueError("x"))
    client = GeminiClient(model="m", api_key="k")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(ValueError):
            await client.generate("s", "p")
    messages = [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME]
    assert len(messages) == 1 and messages[0].endswith("error=ValueError")


@pytest.fixture
def clean_module_logger():
    lg = logging.getLogger(LOGGER_NAME)
    handlers, level = list(lg.handlers), lg.level
    lg.handlers = []
    yield lg
    lg.handlers = handlers
    lg.setLevel(level)


def test_log_calls_to_stderr_idempotent(clean_module_logger):
    lg = clean_module_logger
    root_handlers = list(logging.getLogger().handlers)
    log_calls_to_stderr()
    log_calls_to_stderr()
    assert len(lg.handlers) == 1
    handler = lg.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    assert handler.stream is sys.stderr
    assert handler.formatter._fmt == "%(message)s"
    assert lg.level == logging.INFO
    assert logging.getLogger().handlers == root_handlers


def test_stderr_switch_writes_message_only(clean_module_logger, capsys):
    log_calls_to_stderr()
    clean_module_logger.info("hello")
    assert capsys.readouterr().err == "hello\n"


# ---- module hygiene -----------------------------------------------------------


def test_no_forbidden_imports_in_core():
    core = Path(llm_factory.__file__).parent
    banned = ("langchain", "langgraph", "anthropic")
    for path in core.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                assert not name.split(".")[0] in banned, f"{path}: imports {name}"


def test_import_creates_no_client():
    """Importing the module in a fresh interpreter builds no SDK client and reads no key."""
    import subprocess

    code = (
        "from unittest.mock import patch\n"
        "from google import genai\n"
        "with patch.object(genai, 'Client') as c:\n"
        "    import app.core.llm_factory\n"
        "    assert not c.called\n"
    )
    env = {k: v for k, v in __import__("os").environ.items() if k != "GOOGLE_API_KEY"}
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=10, env=env
    )
    assert proc.returncode == 0, proc.stderr
