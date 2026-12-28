"""Tests for the LLM factory and the streaming Gemini client. No real client is built."""

import ast
import asyncio
import dataclasses
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from google.genai import types

from app.core import llm_factory

LOGGER_NAME = "app.core.llm_factory"
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
CORE_DIR = SRC_DIR / "app" / "core"
BANNED_PACKAGES = {"langchain", "langgraph", "anthropic"}


@pytest.fixture(autouse=True)
def genai_client(monkeypatch) -> MagicMock:
    """Replace `genai.Client` in every test; return the patched class."""
    patched = MagicMock()
    patched.return_value.aio.models.generate_content_stream = AsyncMock()
    monkeypatch.setattr(llm_factory.genai, "Client", patched)
    return patched


@pytest.fixture(autouse=True)
def pristine_logger(monkeypatch):
    """Give each test a module logger with no handlers, no level and an unused switch."""
    logger = llm_factory.logger
    level = logger.level
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(llm_factory, "_stderr_handler_added", False)
    logger.setLevel(logging.NOTSET)
    yield logger
    logger.setLevel(level)


def _chunk(*texts, finish=None, usage=None, thought=None, more_candidates=()):
    """Build a real response chunk; `thought` is a thought part put before `texts`."""
    parts = [types.Part(text=text) for text in texts]
    if thought is not None:
        parts.insert(0, types.Part(text=thought, thought=True))
    candidates = [
        types.Candidate(
            content=types.Content(role="model", parts=parts), finish_reason=finish
        )
    ]
    candidates += [
        types.Candidate(content=types.Content(role="model", parts=[types.Part(text=text)]))
        for text in more_candidates
    ]
    metadata = None
    if usage is not None:
        metadata = types.GenerateContentResponseUsageMetadata(
            candidates_token_count=usage[0], thoughts_token_count=usage[1]
        )
    return types.GenerateContentResponse(candidates=candidates, usage_metadata=metadata)


async def _fake_stream(chunks, error=None):
    for chunk in chunks:
        yield chunk
    if error is not None:
        raise error


def _stream_of(genai_client, *chunks, error=None) -> AsyncMock:
    call = genai_client.return_value.aio.models.generate_content_stream
    call.return_value = _fake_stream(chunks, error)
    return call


async def _generate(system="s", prompt="p", **kwargs):
    client = llm_factory.GeminiClient(model="m", api_key="key", **kwargs)
    return await client.generate(system, prompt)


def _records(caplog):
    return [record for record in caplog.records if record.name == LOGGER_NAME]


def _assert_one_info_line(caplog, pattern):
    records = _records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(pattern, records[0].getMessage()), records[0].getMessage()


# --- LLMResult, dispatch and forwarding ---


def test_result_is_a_frozen_dataclass():
    result = llm_factory.LLMResult("t", "STOP", 2, 1)

    assert [field.name for field in dataclasses.fields(result)] == [
        "text",
        "finish_reason",
        "output_tokens",
        "reasoning_tokens",
    ]
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.text = "other"


@pytest.mark.parametrize("provider", ["google", "GOOGLE", "gemini", "Gemini"])
def test_provider_names_resolve_in_any_casing(monkeypatch, genai_client, provider):
    monkeypatch.setenv("GOOGLE_API_KEY", "the-key")

    client = llm_factory.create_llm_client(provider, "model")

    assert isinstance(client, llm_factory.GeminiClient)
    genai_client.assert_called_once()
    assert genai_client.call_args.kwargs["api_key"] == "the-key"


@pytest.mark.parametrize("provider", ["anthropic", "Anthropic", "ANTHROPIC", "openai"])
def test_unknown_provider_is_rejected(monkeypatch, genai_client, provider):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")

    with pytest.raises(ValueError) as raised:
        llm_factory.create_llm_client(provider, "model")

    assert str(raised.value) == (
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )
    genai_client.assert_not_called()


@pytest.mark.parametrize("value", [None, ""])
@pytest.mark.parametrize("provider", ["google", "gemini"])
def test_missing_api_key_raises_value_error(monkeypatch, genai_client, value, provider):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)

    with pytest.raises(ValueError) as raised:
        llm_factory.create_llm_client(provider, "model")

    assert str(raised.value) == (
        "Missing GOOGLE_API_KEY environment variable for provider 'google'"
    )
    genai_client.assert_not_called()


async def test_factory_forwards_kwargs(monkeypatch, genai_client):
    monkeypatch.setenv("GOOGLE_API_KEY", "the-key")
    call = _stream_of(genai_client, _chunk("x"))

    client = llm_factory.create_llm_client(
        "google", "model", timeout=30, temperature=0.7, max_output_tokens=65536
    )
    await client.generate("s", "p")

    assert genai_client.call_args.kwargs["http_options"].timeout == 30000
    assert call.call_args.kwargs["model"] == "model"
    assert call.call_args.kwargs["config"].temperature == 0.7
    assert call.call_args.kwargs["config"].max_output_tokens == 65536


async def test_factory_adds_no_default_budget(monkeypatch, genai_client):
    monkeypatch.setenv("GOOGLE_API_KEY", "the-key")
    call = _stream_of(genai_client, _chunk("x"))

    await llm_factory.create_llm_client("google", "model").generate("s", "p")

    assert genai_client.call_args.kwargs["http_options"].timeout is None
    assert call.call_args.kwargs["config"].temperature is None
    assert call.call_args.kwargs["config"].max_output_tokens is None


# --- client construction and stream properties ---


async def test_generate_streams_and_never_calls_generate_content(genai_client):
    call = _stream_of(genai_client, _chunk("x"))

    await _generate()

    call.assert_awaited_once()
    genai_client.return_value.aio.models.generate_content.assert_not_called()
    genai_client.return_value.models.generate_content.assert_not_called()


def test_timeout_seconds_become_milliseconds(genai_client):
    llm_factory.GeminiClient(model="m", api_key="key", timeout=30)

    genai_client.assert_called_once()
    assert genai_client.call_args.kwargs["http_options"].timeout == 30000


def test_client_retries_six_times(genai_client):
    llm_factory.GeminiClient(model="m", api_key="key")

    assert genai_client.call_args.kwargs["http_options"].retry_options.attempts == 6


async def test_text_drops_thoughts_and_joins_chunks(genai_client):
    _stream_of(genai_client, _chunk("Hel", thought="hmm"), _chunk("lo"))

    assert (await _generate()).text == "Hello"


async def test_chunks_without_candidates_content_or_parts_are_skipped(genai_client):
    _stream_of(
        genai_client,
        types.GenerateContentResponse(),
        types.GenerateContentResponse(candidates=[]),
        types.GenerateContentResponse(candidates=[types.Candidate()]),
        types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content())]),
        _chunk("ok"),
    )

    assert (await _generate()).text == "ok"


async def test_finish_reason_is_the_last_set_value(genai_client):
    _stream_of(
        genai_client,
        _chunk("a", finish=types.FinishReason.STOP),
        _chunk("b", finish=types.FinishReason.MAX_TOKENS),
        _chunk("c"),
    )

    assert (await _generate()).finish_reason == "MAX_TOKENS"


async def test_finish_reason_defaults_to_empty(genai_client):
    _stream_of(genai_client, _chunk("a"))

    assert (await _generate()).finish_reason == ""


@pytest.mark.parametrize(
    ("usage", "output_tokens", "reasoning_tokens"),
    [((8, 4), 12, 4), ((None, 5), 5, 5), ((7, None), 7, 0), (None, 0, 0)],
)
async def test_token_counts(genai_client, usage, output_tokens, reasoning_tokens):
    _stream_of(genai_client, _chunk("a", usage=usage))

    result = await _generate()

    assert result.output_tokens == output_tokens
    assert result.reasoning_tokens == reasoning_tokens


async def test_token_counts_come_from_the_last_usage_chunk(genai_client):
    _stream_of(
        genai_client,
        _chunk("a", usage=(1, 1)),
        _chunk("b", usage=(1500, 900)),
        _chunk("c"),
    )

    result = await _generate()

    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


async def test_call_configuration(genai_client):
    call = _stream_of(genai_client, _chunk("x"))

    await _generate("persona", "the prompt")

    config = call.call_args.kwargs["config"]
    assert call.call_args.kwargs["contents"] == "the prompt"
    assert config.system_instruction == "persona"
    assert config.automatic_function_calling.disable is True
    assert config.thinking_config.include_thoughts is True


async def test_empty_system_becomes_none(genai_client):
    call = _stream_of(genai_client, _chunk("x"))

    await _generate("", "p")

    assert call.call_args.kwargs["config"].system_instruction is None


async def test_text_comes_from_the_first_candidate_only(genai_client):
    _stream_of(genai_client, _chunk("a", more_candidates=("b",)))

    assert (await _generate()).text == "a"


# --- logging ---


async def test_success_logs_one_line(genai_client, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    _stream_of(genai_client, _chunk("a", finish=types.FinishReason.STOP, usage=(8, 4)))

    await _generate()

    _assert_one_info_line(
        caplog,
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP "
        r"output_tokens=12 reasoning_tokens=4",
    )


async def test_stream_error_logs_one_line_and_propagates(genai_client, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    error = httpx.RemoteProtocolError("peer closed connection")
    _stream_of(genai_client, _chunk("a"), error=error)

    with pytest.raises(httpx.RemoteProtocolError) as raised:
        await _generate()

    assert raised.value is error
    _assert_one_info_line(
        caplog, r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError"
    )


async def test_error_opening_the_stream_logs_one_line(genai_client, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    call = genai_client.return_value.aio.models.generate_content_stream
    call.side_effect = httpx.ConnectError("refused")

    with pytest.raises(httpx.ConnectError):
        await _generate()

    _assert_one_info_line(
        caplog, r"LLM call failed: model=m duration=\d+\.\ds error=ConnectError"
    )


async def test_cancellation_logs_one_line_and_propagates(genai_client, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    reading = asyncio.Event()

    async def stalled_stream():
        yield _chunk("a")
        reading.set()
        await asyncio.Event().wait()

    call = genai_client.return_value.aio.models.generate_content_stream
    call.return_value = stalled_stream()
    task = asyncio.create_task(_generate())
    await asyncio.wait_for(reading.wait(), timeout=5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_one_info_line(
        caplog, r"LLM call failed: model=m duration=\d+\.\ds error=CancelledError"
    )


def _assert_stderr_handler(handler):
    assert type(handler) is logging.StreamHandler
    assert handler.stream is sys.stderr
    assert handler.formatter._fmt == "%(message)s"


def test_stderr_switch_adds_one_handler_once(pristine_logger):
    root = logging.getLogger()
    root_before = (list(root.handlers), root.level)

    llm_factory.log_calls_to_stderr()
    llm_factory.log_calls_to_stderr()

    assert len(pristine_logger.handlers) == 1
    _assert_stderr_handler(pristine_logger.handlers[0])
    assert pristine_logger.level == logging.INFO
    assert (list(root.handlers), root.level) == root_before


def test_stderr_switch_ignores_handlers_of_others(pristine_logger):
    other = logging.NullHandler()
    pristine_logger.addHandler(other)

    llm_factory.log_calls_to_stderr()

    assert len(pristine_logger.handlers) == 2
    assert pristine_logger.handlers[0] is other
    _assert_stderr_handler(pristine_logger.handlers[1])
    assert pristine_logger.level == logging.INFO

    llm_factory.log_calls_to_stderr()

    assert len(pristine_logger.handlers) == 2


# --- architectural invariants ---


def _banned_imports(directory: Path) -> list[tuple[str, str]]:
    found = []
    for path in sorted(directory.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            else:
                continue
            found += [
                (path.name, name)
                for name in names
                if name.split(".")[0] in BANNED_PACKAGES
            ]
    return found


def test_core_imports_no_banned_package():
    assert (CORE_DIR / "llm_factory.py") in CORE_DIR.rglob("*.py")

    assert _banned_imports(CORE_DIR) == []


def test_banned_import_scan_reports_every_form(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "bad.py").write_text(
        "import os, anthropic as a\n"
        "from langchain.chat_models import x\n"
        "def f():\n    from langgraph import graph\n",
        encoding="utf-8",
    )
    (tmp_path / "fine.py").write_text(
        "from . import anthropic\nfrom .langchain import x\nimport langchain_like\n",
        encoding="utf-8",
    )

    assert sorted(_banned_imports(tmp_path)) == [
        ("bad.py", "anthropic"),
        ("bad.py", "langchain.chat_models"),
        ("bad.py", "langgraph"),
    ]


def test_import_needs_no_key_and_builds_no_client(tmp_path):
    script = (
        "import os, sys\n"
        "from unittest.mock import patch\n"
        "assert 'GOOGLE_API_KEY' not in os.environ\n"
        "with patch('google.genai.Client') as client:\n"
        "    import app.core.llm_factory\n"
        "sys.exit(1 if client.mock_calls else 0)\n"
    )
    env = {key: value for key, value in os.environ.items() if key != "GOOGLE_API_KEY"}
    env["PYTHONPATH"] = str(SRC_DIR)

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
