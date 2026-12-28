import ast
import asyncio
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import httpx
import pytest
from google.genai import types

from app.core import llm_factory
from app.core.llm_factory import GeminiClient, LLMResult, create_llm_client

LOGGER_NAME = "app.core.llm_factory"


def make_chunk(texts=(), thought=False, finish=None, candidates=None, thoughts=None, usage=False):
    parts = [types.Part(text=t, thought=thought or None) for t in texts]
    cand = types.Candidate(
        content=types.Content(role="model", parts=parts) if parts else None,
        finish_reason=finish,
    )
    usage_metadata = None
    if usage:
        usage_metadata = types.GenerateContentResponseUsageMetadata(
            candidates_token_count=candidates, thoughts_token_count=thoughts
        )
    return types.GenerateContentResponse(candidates=[cand], usage_metadata=usage_metadata)


class FakeStream:
    def __init__(self, chunks, exc=None):
        self._chunks = list(chunks)
        self._exc = exc

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for chunk in self._chunks:
            yield chunk
        if self._exc is not None:
            raise self._exc


class HangingStream:
    def __init__(self):
        self.started = asyncio.Event()

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        self.started.set()
        await asyncio.Event().wait()
        yield None  # pragma: no cover


@pytest.fixture
def sdk(monkeypatch):
    """Patch genai.Client; yields (Client class mock, generate_content_stream mock)."""
    with mock.patch.object(llm_factory.genai, "Client") as client_cls:
        stream_mock = mock.AsyncMock(return_value=FakeStream([]))
        client_cls.return_value.aio.models.generate_content_stream = stream_mock
        client_cls.return_value.aio.models.generate_content = mock.AsyncMock()
        yield client_cls, stream_mock


def make_client(**kwargs):
    return GeminiClient(model=kwargs.pop("model", "m"), api_key="k", **kwargs)


# ---- 1. Provider dispatch and kwargs forwarding ----


@pytest.mark.parametrize("provider", ["google", "GOOGLE", "gemini", "Gemini"])
def test_google_and_gemini_return_gemini_client(sdk, monkeypatch, provider):
    monkeypatch.setenv("GOOGLE_API_KEY", "secret")
    client = create_llm_client(provider, "gemini-x")
    assert isinstance(client, GeminiClient)
    assert sdk[0].call_args.kwargs["api_key"] == "secret"


def test_kwargs_forwarded_to_gemini_client(sdk, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "secret")
    with mock.patch.object(llm_factory, "GeminiClient") as gc:
        create_llm_client(
            "google", "gm", timeout=30, temperature=0.2, max_output_tokens=65536
        )
    gc.assert_called_once_with(
        model="gm", api_key="secret", timeout=30, temperature=0.2, max_output_tokens=65536
    )


def test_kwargs_reach_client_and_no_default_budget(sdk, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "secret")
    client = create_llm_client("google", "gm", timeout=30, temperature=0.2, max_output_tokens=65536)
    assert client._max_output_tokens == 65536
    assert client._temperature == 0.2
    bare = create_llm_client("google", "gm")
    assert bare._max_output_tokens is None
    assert bare._temperature is None


@pytest.mark.parametrize("value", [None, ""])
def test_missing_api_key_raises_value_error(sdk, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)
    with pytest.raises(ValueError) as info:
        create_llm_client("google", "gm")
    assert str(info.value) == "Missing GOOGLE_API_KEY environment variable for provider 'google'"
    assert not isinstance(info.value, KeyError)
    sdk[0].assert_not_called()


# ---- 2. Provider rejection ----


@pytest.mark.parametrize("provider", ["anthropic", "Anthropic", "ANTHROPIC", "openai"])
def test_unknown_provider_rejected(sdk, monkeypatch, provider):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "present")
    monkeypatch.setenv("GOOGLE_API_KEY", "present")
    with pytest.raises(ValueError) as info:
        create_llm_client(provider, "m")
    assert str(info.value) == (
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )
    sdk[0].assert_not_called()


# ---- 3. GeminiClient property suite ----


async def test_generate_streams_and_never_calls_generate_content(sdk):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream([make_chunk(["hi"], finish=types.FinishReason.STOP)])
    client = make_client()
    result = await client.generate("s", "p")
    assert isinstance(result, LLMResult)
    stream_mock.assert_awaited_once()
    sdk[0].return_value.aio.models.generate_content.assert_not_called()


def test_timeout_converted_to_milliseconds_and_retry_attempts(sdk):
    make_client(timeout=30)
    assert sdk[0].call_count == 1
    kwargs = sdk[0].call_args.kwargs
    assert kwargs["api_key"] == "k"
    assert kwargs["http_options"].timeout == 30000
    assert kwargs["http_options"].retry_options.attempts == 6


def test_timeout_none_stays_none(sdk):
    make_client()
    assert sdk[0].call_args.kwargs["http_options"].timeout is None


async def test_thought_excluded_and_split_text_joined(sdk):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream(
        [
            make_chunk(["secret thinking"], thought=True),
            make_chunk(["Hello, "]),
            make_chunk(["wor"]),
            make_chunk(["ld"], finish=types.FinishReason.STOP),
        ]
    )
    result = await make_client().generate("s", "p")
    assert result.text == "Hello, world"
    assert "secret" not in result.text


async def test_finish_reason_is_name_of_last_set_value(sdk):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream(
        [
            make_chunk(["a"], finish=types.FinishReason.STOP),
            make_chunk(["b"], finish=types.FinishReason.MAX_TOKENS),
            make_chunk(["c"], finish=None),
        ]
    )
    result = await make_client().generate("s", "p")
    assert result.finish_reason == "MAX_TOKENS"


async def test_finish_reason_empty_when_none_set(sdk):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream([make_chunk(["a"])])
    result = await make_client().generate("s", "p")
    assert result.finish_reason == ""


@pytest.mark.parametrize(
    "candidates,thoughts,out,reasoning",
    [(8, 4, 12, 4), (None, 5, 5, 5), (7, None, 7, 0), (None, None, 0, 0)],
)
async def test_token_counts(sdk, candidates, thoughts, out, reasoning):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream(
        [make_chunk(["a"], usage=True, candidates=candidates, thoughts=thoughts)]
    )
    result = await make_client().generate("s", "p")
    assert result.output_tokens == out
    assert result.reasoning_tokens == reasoning


async def test_no_usage_metadata_gives_zero_counts(sdk):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream([make_chunk(["a"])])
    result = await make_client().generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (0, 0)


async def test_token_counts_come_from_last_usage_chunk(sdk):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream(
        [
            make_chunk(["a"], usage=True, candidates=1, thoughts=1),
            make_chunk(["b"]),
            make_chunk(["c"], usage=True, candidates=1500, thoughts=900),
            make_chunk(["d"]),
        ]
    )
    result = await make_client().generate("s", "p")
    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


async def test_call_arguments_and_config(sdk):
    _, stream_mock = sdk
    client = make_client(model="the-model", max_output_tokens=65536, temperature=0.2)
    await client.generate("persona", "the prompt")
    kwargs = stream_mock.await_args.kwargs
    assert kwargs["model"] == "the-model"
    assert kwargs["contents"] == "the prompt"
    config = kwargs["config"]
    assert config.system_instruction == "persona"
    assert config.max_output_tokens == 65536
    assert config.temperature == 0.2
    assert config.automatic_function_calling.disable is True
    assert config.thinking_config.include_thoughts is True


async def test_empty_system_becomes_none(sdk):
    _, stream_mock = sdk
    await make_client().generate("", "p")
    assert stream_mock.await_args.kwargs["config"].system_instruction is None


# ---- 4. Logging ----


async def test_success_logs_one_info_record(sdk, caplog):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream(
        [make_chunk(["a"], finish=types.FinishReason.STOP, usage=True, candidates=8, thoughts=4)]
    )
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        await make_client().generate("s", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP output_tokens=12 reasoning_tokens=4",
        records[0].getMessage(),
    )


async def test_exception_logs_one_failure_record_and_propagates(sdk, caplog):
    _, stream_mock = sdk
    stream_mock.return_value = FakeStream(
        [make_chunk(["a"])], exc=httpx.RemoteProtocolError("boom")
    )
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.RemoteProtocolError):
            await make_client().generate("s", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError",
        records[0].getMessage(),
    )


async def test_cancellation_logs_one_failure_record_and_propagates(sdk, caplog):
    _, stream_mock = sdk
    hanging = HangingStream()
    stream_mock.return_value = hanging
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        task = asyncio.ensure_future(make_client().generate("s", "p"))
        await asyncio.wait_for(hanging.started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=CancelledError",
        records[0].getMessage(),
    )


@pytest.fixture
def clean_logger(monkeypatch):
    """Reset the module logger and the switch's own first-call tracking."""
    lg = logging.getLogger(LOGGER_NAME)
    saved_handlers, saved_level = list(lg.handlers), lg.level
    lg.handlers = []
    monkeypatch.setattr(llm_factory, "_stderr_handler_installed", False)
    yield lg
    lg.handlers = saved_handlers
    lg.setLevel(saved_level)


def test_log_calls_to_stderr_is_idempotent(clean_logger):
    root_handlers = list(logging.getLogger().handlers)
    llm_factory.log_calls_to_stderr()
    llm_factory.log_calls_to_stderr()
    assert len(clean_logger.handlers) == 1
    handler = clean_logger.handlers[0]
    assert type(handler) is logging.StreamHandler
    assert handler.stream is sys.stderr
    assert handler.formatter._fmt == "%(message)s"
    assert clean_logger.level == logging.INFO
    assert logging.getLogger().handlers == root_handlers


def test_log_calls_to_stderr_ignores_preexisting_handlers(clean_logger):
    external = logging.NullHandler()
    clean_logger.addHandler(external)
    llm_factory.log_calls_to_stderr()
    assert len(clean_logger.handlers) == 2
    assert clean_logger.level == logging.INFO
    stderr_handlers = [h for h in clean_logger.handlers if h is not external]
    assert len(stderr_handlers) == 1 and stderr_handlers[0].stream is sys.stderr
    llm_factory.log_calls_to_stderr()
    assert len(clean_logger.handlers) == 2


# ---- 5. Package architecture and deferred instantiation ----


def test_no_forbidden_imports_under_app_core():
    core_dir = Path(llm_factory.__file__).parent
    files = sorted(core_dir.rglob("*.py"))
    assert core_dir / "llm_factory.py" in files
    forbidden = {"langchain", "langgraph", "anthropic"}
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""] if node.level == 0 else []
            else:
                continue
            for name in names:
                assert name.split(".")[0] not in forbidden, f"{path}: imports {name}"


def test_import_without_api_key_never_builds_a_client(tmp_path):
    script = (
        "from unittest import mock\n"
        "import google.genai\n"
        "with mock.patch('google.genai.Client') as c:\n"
        "    import app.core.llm_factory\n"
        "    assert not c.called\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "GOOGLE_API_KEY"}
    env["PYTHONPATH"] = str(Path(llm_factory.__file__).resolve().parents[2])
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
