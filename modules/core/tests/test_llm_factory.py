import ast
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from google.genai import types

from app.core import llm_factory
from app.core.llm_factory import GeminiClient, LLMResult, create_llm_client, log_calls_to_stderr

LOGGER_NAME = "app.core.llm_factory"


def make_chunk(text=None, thought=None, finish=None, usage=None):
    parts = [types.Part(text=text, thought=thought)] if text is not None else []
    candidate = types.Candidate(
        content=types.Content(role="model", parts=parts), finish_reason=finish
    )
    return types.GenerateContentResponse(candidates=[candidate], usage_metadata=usage)


def usage(candidates=None, thoughts=None):
    return types.GenerateContentResponseUsageMetadata(
        candidates_token_count=candidates, thoughts_token_count=thoughts
    )


class FakeSDK:
    """Stands in for llm_factory.genai.Client; records calls and replays a fake stream."""

    def __init__(self, chunks=(), error=None):
        self.chunks = list(chunks)
        self.error = error
        self.client_cls = MagicMock()
        self.sdk_client = self.client_cls.return_value
        self.sdk_client.aio.models.generate_content_stream = AsyncMock(side_effect=self._stream)

    async def _stream(self, **kwargs):
        async def gen():
            for chunk in self.chunks:
                yield chunk
            if self.error is not None:
                raise self.error

        return gen()

    @property
    def stream_mock(self):
        return self.sdk_client.aio.models.generate_content_stream

    @property
    def call_kwargs(self):
        return self.stream_mock.call_args.kwargs


@pytest.fixture
def sdk(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    fake = FakeSDK([make_chunk("ok", finish=types.FinishReason.STOP, usage=usage(1, 1))])
    with patch.object(llm_factory.genai, "Client", fake.client_cls):
        yield fake


def new_client(**kwargs):
    return create_llm_client("google", "m", **kwargs)


@pytest.mark.parametrize("provider", ["google", "gemini", "GOOGLE", "Gemini"])
def test_case_insensitive_dispatch(sdk, provider):
    client = create_llm_client(provider, "m")
    assert isinstance(client, GeminiClient)
    assert sdk.client_cls.call_args.kwargs["api_key"] == "test-key"


@pytest.mark.parametrize("value", [None, ""])
def test_missing_api_key_raises_value_error(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)
    fake = FakeSDK()
    with patch.object(llm_factory.genai, "Client", fake.client_cls):
        with pytest.raises(ValueError) as exc_info:
            create_llm_client("google", "m")
    assert str(exc_info.value) == "Missing GOOGLE_API_KEY environment variable for provider 'google'"
    fake.client_cls.assert_not_called()


@pytest.mark.parametrize("provider", ["anthropic", "Anthropic", "ANTHROPIC"])
def test_unknown_provider_rejected(sdk, monkeypatch, provider):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    with pytest.raises(ValueError) as exc_info:
        create_llm_client(provider, "m")
    assert str(exc_info.value) == (
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )
    sdk.client_cls.assert_not_called()


def test_timeout_converted_to_milliseconds(sdk):
    new_client(timeout=30)
    assert sdk.client_cls.call_args.kwargs["http_options"].timeout == 30000


def test_timeout_none_stays_none(sdk):
    new_client()
    assert sdk.client_cls.call_args.kwargs["http_options"].timeout is None


def test_kwargs_forwarded_without_factory_defaults(sdk):
    client = new_client(max_output_tokens=65536, temperature=0.3)
    assert client._max_output_tokens == 65536
    assert client._temperature == 0.3
    bare = new_client()
    assert bare._max_output_tokens is None
    assert bare._temperature is None


def test_retry_policy(sdk):
    new_client()
    http_options = sdk.client_cls.call_args.kwargs["http_options"]
    assert llm_factory._HTTP_ATTEMPTS == 6
    assert http_options.retry_options == types.HttpRetryOptions(attempts=6)


async def test_generate_streams_and_never_calls_generate_content(sdk):
    result = await new_client().generate("s", "p")
    assert isinstance(result, LLMResult)
    sdk.stream_mock.assert_awaited_once()
    assert not sdk.sdk_client.aio.models.generate_content.called
    assert not sdk.sdk_client.models.generate_content.called


async def test_generate_config_invariants(sdk):
    await new_client(max_output_tokens=100, temperature=0.5).generate("s", "p")
    config = sdk.call_kwargs["config"]
    assert sdk.call_kwargs["model"] == "m"
    assert config.automatic_function_calling == types.AutomaticFunctionCallingConfig(disable=True)
    assert config.thinking_config == types.ThinkingConfig(include_thoughts=True)
    assert config.max_output_tokens == 100
    assert config.temperature == 0.5


async def test_prompt_and_system_wiring(sdk):
    await new_client().generate("persona", "the prompt")
    assert sdk.call_kwargs["contents"] == "the prompt"
    assert sdk.call_kwargs["config"].system_instruction == "persona"


async def test_empty_system_instruction_is_none(sdk):
    await new_client().generate("", "p")
    assert sdk.call_kwargs["config"].system_instruction is None


async def test_thoughts_excluded_and_chunks_stitched(sdk):
    sdk.chunks = [
        make_chunk("secret reasoning", thought=True),
        make_chunk("Hel"),
        make_chunk("lo ", thought=False),
        make_chunk("world"),
    ]
    result = await new_client().generate("s", "p")
    assert result.text == "Hello world"


async def test_finish_reason_is_last_set(sdk):
    sdk.chunks = [
        make_chunk("a", finish=types.FinishReason.STOP),
        make_chunk("b", finish=types.FinishReason.MAX_TOKENS),
        make_chunk("c"),
    ]
    result = await new_client().generate("s", "p")
    assert result.finish_reason == "MAX_TOKENS"


async def test_finish_reason_empty_when_never_set(sdk):
    sdk.chunks = [make_chunk("a")]
    assert (await new_client().generate("s", "p")).finish_reason == ""


async def test_tokens_come_from_last_usage_chunk(sdk):
    sdk.chunks = [
        make_chunk("a", usage=usage(1, 1)),
        make_chunk("b", usage=usage(1500, 900)),
        make_chunk("c"),  # no usage_metadata: must not reset the last seen value
    ]
    result = await new_client().generate("s", "p")
    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


async def test_none_token_counts_read_as_zero(sdk):
    sdk.chunks = [make_chunk("a", usage=usage(None, 7))]
    result = await new_client().generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (7, 7)
    sdk.chunks = [make_chunk("a", usage=usage(5, None))]
    result = await new_client().generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (5, 0)


async def test_no_usage_metadata_yields_zero(sdk):
    sdk.chunks = [make_chunk("a")]
    result = await new_client().generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (0, 0)


async def test_success_log_line(sdk, caplog):
    sdk.chunks = [make_chunk("a", finish=types.FinishReason.STOP, usage=usage(8, 4))]
    # candidates 8 + thoughts 4 = 12 output tokens
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        await new_client().generate("s", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP output_tokens=12 reasoning_tokens=4",
        records[0].getMessage(),
    )


async def test_failure_log_line_and_propagation(sdk, caplog):
    sdk.chunks = [make_chunk("partial")]
    sdk.error = httpx.RemoteProtocolError("boom")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.RemoteProtocolError):
            await new_client().generate("s", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError",
        records[0].getMessage(),
    )


async def test_failure_when_stream_open_raises(sdk, caplog):
    sdk.stream_mock.side_effect = httpx.RemoteProtocolError("boom")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.RemoteProtocolError):
            await new_client().generate("s", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].getMessage().endswith("error=RemoteProtocolError")


def test_log_calls_to_stderr_is_idempotent():
    module_logger = logging.getLogger(LOGGER_NAME)
    saved_handlers = list(module_logger.handlers)
    saved_level = module_logger.level
    root_handlers = list(logging.getLogger().handlers)
    root_level = logging.getLogger().level
    try:
        for h in saved_handlers:
            module_logger.removeHandler(h)
        log_calls_to_stderr()
        log_calls_to_stderr()
        stream_handlers = [h for h in module_logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1
        handler = stream_handlers[0]
        assert handler.stream is sys.stderr
        assert handler.formatter is not None and handler.formatter._fmt == "%(message)s"
        assert module_logger.level == logging.INFO
        assert logging.getLogger().handlers == root_handlers
        assert logging.getLogger().level == root_level
    finally:
        for h in list(module_logger.handlers):
            module_logger.removeHandler(h)
        for h in saved_handlers:
            module_logger.addHandler(h)
        module_logger.setLevel(saved_level)


def test_import_has_no_side_effects(tmp_path):
    src_dir = Path(llm_factory.__file__).resolve().parents[2]
    code = (
        "from unittest.mock import patch\n"
        "with patch('google.genai.Client') as client_cls:\n"
        "    import app.core.llm_factory\n"
        "    assert not client_cls.called\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "GOOGLE_API_KEY"}
    env["PYTHONPATH"] = str(src_dir)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr


def test_core_package_imports_no_forbidden_frameworks():
    core_dir = Path(llm_factory.__file__).resolve().parent
    forbidden = {"langchain", "langgraph", "anthropic"}
    files = list(core_dir.rglob("*.py"))
    assert core_dir / "llm_factory.py" in files
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""] if node.level == 0 else []
            else:
                continue
            for name in names:
                assert name.split(".")[0] not in forbidden, f"{path}: imports {name}"
