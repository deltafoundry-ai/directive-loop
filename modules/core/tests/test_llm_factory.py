"""Tests for ``app.core.llm_factory``. No test builds a real client."""

import ast
import asyncio
import dataclasses
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from google.genai import types

import app.core
from app.core import llm_factory

LOGGER_NAME = "app.core.llm_factory"
FORBIDDEN_PACKAGES = {"langchain", "langgraph", "anthropic"}


@pytest.fixture(autouse=True)
def genai_client(monkeypatch):
    """Replace the SDK client class and give every test a Google key."""
    client_class = MagicMock(name="Client")
    monkeypatch.setattr(llm_factory.genai, "Client", client_class)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    return client_class


@pytest.fixture
def stream_call(genai_client):
    """The mocked ``generate_content_stream``, returning an empty stream."""
    call = AsyncMock(return_value=fake_stream([]))
    genai_client.return_value.aio.models.generate_content_stream = call
    return call


async def fake_stream(chunks, error=None):
    for item in chunks:
        yield item
    if error is not None:
        raise error


def part(text, thought=None):
    return types.Part(text=text, thought=thought)


def candidate(*parts, finish_reason=None):
    content = types.Content(role="model", parts=list(parts)) if parts else None
    return types.Candidate(content=content, finish_reason=finish_reason)


def usage(candidates=None, thoughts=None):
    return types.GenerateContentResponseUsageMetadata(
        candidates_token_count=candidates, thoughts_token_count=thoughts
    )


def chunk(*parts, finish_reason=None, usage_metadata=None):
    return types.GenerateContentResponse(
        candidates=[candidate(*parts, finish_reason=finish_reason)],
        usage_metadata=usage_metadata,
    )


async def generate(stream_call, chunks, system="s", prompt="p", **kwargs):
    stream_call.return_value = fake_stream(chunks)
    client = llm_factory.create_llm_client("google", "m", **kwargs)
    return await client.generate(system, prompt)


# --- Provider dispatch, key validation and kwargs forwarding ---


@pytest.mark.parametrize(
    "provider", ["google", "gemini", "GOOGLE", "Gemini", "GEMINI"]
)
def test_google_aliases_dispatch_in_any_case(provider, genai_client):
    client = llm_factory.create_llm_client(provider, "m")

    assert isinstance(client, llm_factory.GeminiClient)
    assert client._model == "m"
    genai_client.assert_called_once()
    assert genai_client.call_args.kwargs["api_key"] == "test-key"


@pytest.mark.parametrize("value", [None, ""])
def test_missing_or_empty_key_raises_value_error(value, monkeypatch, genai_client):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY")
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)

    with pytest.raises(ValueError) as raised:
        llm_factory.create_llm_client("gemini", "m")

    assert str(raised.value) == (
        "Missing GOOGLE_API_KEY environment variable for provider 'google'"
    )
    genai_client.assert_not_called()


async def test_kwargs_reach_the_client(stream_call, genai_client):
    await generate(
        stream_call, [], max_output_tokens=65536, temperature=0.0, timeout=30
    )

    config = stream_call.call_args.kwargs["config"]
    assert config.max_output_tokens == 65536
    assert config.temperature == 0.0
    assert genai_client.call_args.kwargs["http_options"].timeout == 30000


async def test_factory_supplies_no_provider_defaults(stream_call, genai_client):
    await generate(stream_call, [])

    config = stream_call.call_args.kwargs["config"]
    assert config.max_output_tokens is None
    assert config.temperature is None
    assert genai_client.call_args.kwargs["http_options"].timeout is None


@pytest.mark.parametrize(
    "provider",
    ["anthropic", "Anthropic", "ANTHROPIC", "openai", "google ", ""],
)
def test_unknown_provider_is_rejected(provider, monkeypatch, genai_client):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")

    with pytest.raises(ValueError) as raised:
        llm_factory.create_llm_client(provider, "m")

    assert str(raised.value) == (
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )
    genai_client.assert_not_called()


# --- GeminiClient.generate and SDK configuration ---


async def test_generate_streams_and_returns_a_frozen_result(
    stream_call, genai_client
):
    result = await generate(stream_call, [chunk(part("hi"))])

    sdk = genai_client.return_value
    stream_call.assert_awaited_once()
    sdk.aio.models.generate_content.assert_not_called()
    sdk.models.generate_content.assert_not_called()
    assert isinstance(result, llm_factory.LLMResult)
    assert result.text == "hi"
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.text = "changed"


@pytest.mark.parametrize(
    ("timeout", "milliseconds"), [(30, 30000), (1.5, 1500), (None, None)]
)
def test_timeout_is_converted_to_milliseconds(
    timeout, milliseconds, genai_client
):
    llm_factory.create_llm_client("google", "m", timeout=timeout)

    http_options = genai_client.call_args.kwargs["http_options"]
    assert http_options.timeout == milliseconds


def test_sdk_client_retries_six_attempts(genai_client):
    llm_factory.create_llm_client("google", "m")

    http_options = genai_client.call_args.kwargs["http_options"]
    assert http_options.retry_options.attempts == 6


async def test_thoughts_are_dropped_and_split_text_is_joined(stream_call):
    result = await generate(
        stream_call,
        [
            chunk(part("pondering", thought=True)),
            chunk(part("Hel")),
            chunk(part("more pondering", thought=True), part("lo")),
        ],
    )

    assert result.text == "Hello"


async def test_finish_reason_is_the_last_one_set(stream_call):
    result = await generate(
        stream_call,
        [
            chunk(part("a"), finish_reason=types.FinishReason.STOP),
            chunk(part("b"), finish_reason=types.FinishReason.MAX_TOKENS),
            chunk(part("c")),
        ],
    )

    assert result.finish_reason == "MAX_TOKENS"


@pytest.mark.parametrize(
    ("candidates", "thoughts", "output", "reasoning"),
    [(8, 4, 12, 4), (None, 7, 7, 7), (5, None, 5, 0)],
)
async def test_token_counts(stream_call, candidates, thoughts, output, reasoning):
    result = await generate(
        stream_call,
        [chunk(part("a"), usage_metadata=usage(candidates, thoughts))],
    )

    assert result.output_tokens == output
    assert result.reasoning_tokens == reasoning


async def test_token_counts_come_from_the_last_usage(stream_call):
    result = await generate(
        stream_call,
        [
            chunk(part("a"), usage_metadata=usage(1, 1)),
            chunk(part("b"), usage_metadata=usage(1500, 900)),
            chunk(part("c")),
        ],
    )

    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


async def test_request_carries_model_prompt_system_and_config(stream_call):
    await generate(stream_call, [], system="persona", prompt="the prompt")

    kwargs = stream_call.call_args.kwargs
    assert kwargs["model"] == "m"
    assert kwargs["contents"] == "the prompt"
    assert kwargs["config"].system_instruction == "persona"
    assert kwargs["config"].automatic_function_calling.disable is True
    assert kwargs["config"].thinking_config.include_thoughts is True


async def test_empty_system_is_passed_as_none(stream_call):
    await generate(stream_call, [], system="", prompt="p")

    assert stream_call.call_args.kwargs["config"].system_instruction is None


async def test_only_the_first_candidate_is_read(stream_call):
    response = types.GenerateContentResponse(
        candidates=[candidate(part("a")), candidate(part("b"))]
    )

    result = await generate(stream_call, [response])

    assert result.text == "a"


async def test_stream_without_metadata(stream_call):
    result = await generate(
        stream_call,
        [
            types.GenerateContentResponse(),
            chunk(),
            types.GenerateContentResponse(
                candidates=[types.Candidate(content=types.Content())]
            ),
            chunk(part("a")),
        ],
    )

    assert result == llm_factory.LLMResult("a", "", 0, 0)


# --- Per-call logging and log_calls_to_stderr ---


@pytest.fixture
def call_log(caplog):
    """Return a reader of the records logged by the module."""
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    return lambda: [r for r in caplog.records if r.name == LOGGER_NAME]


@pytest.fixture
def stopped_clock(monkeypatch):
    """Replace the module's ``time`` so that a call lasts 2.5 seconds."""
    readings = iter([10.0, 12.5])
    monkeypatch.setattr(
        llm_factory,
        "time",
        SimpleNamespace(monotonic=lambda: next(readings)),
    )


async def test_successful_call_logs_one_line(
    stream_call, call_log, stopped_clock
):
    await generate(
        stream_call,
        [
            chunk(
                part("a"),
                finish_reason=types.FinishReason.STOP,
                usage_metadata=usage(8, 4),
            )
        ],
    )

    (record,) = call_log()
    assert record.levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP "
        r"output_tokens=12 reasoning_tokens=4",
        record.getMessage(),
    )
    assert "duration=2.5s" in record.getMessage()


async def test_failed_stream_logs_one_line_and_raises(
    stream_call, call_log, stopped_clock
):
    error = httpx.RemoteProtocolError("peer closed connection")
    stream_call.return_value = fake_stream([chunk(part("a"))], error=error)
    client = llm_factory.create_llm_client("google", "m")

    with pytest.raises(httpx.RemoteProtocolError) as raised:
        await client.generate("s", "p")

    assert raised.value is error
    (record,) = call_log()
    assert record.levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError",
        record.getMessage(),
    )
    assert "duration=2.5s" in record.getMessage()


async def test_failure_to_open_the_stream_is_logged(stream_call, call_log):
    stream_call.side_effect = httpx.ConnectError("refused")
    client = llm_factory.create_llm_client("google", "m")

    with pytest.raises(httpx.ConnectError):
        await client.generate("s", "p")

    (record,) = call_log()
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=ConnectError",
        record.getMessage(),
    )


async def test_cancelled_call_logs_one_line_and_stays_cancelled(
    stream_call, call_log
):
    reading = asyncio.Event()

    async def hanging_stream():
        yield chunk(part("a"))
        reading.set()
        await asyncio.Event().wait()

    stream_call.return_value = hanging_stream()
    client = llm_factory.create_llm_client("google", "m")
    task = asyncio.create_task(client.generate("s", "p"))
    await asyncio.wait_for(reading.wait(), timeout=5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    (record,) = call_log()
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=CancelledError",
        record.getMessage(),
    )


@pytest.fixture
def module_logger(monkeypatch):
    """A bare module logger with the switch off, restored afterwards."""
    logger = logging.getLogger(LOGGER_NAME)
    handlers, level = logger.handlers[:], logger.level
    logger.handlers = []
    logger.setLevel(logging.NOTSET)
    monkeypatch.setattr(llm_factory, "_stderr_switch_on", False)
    yield logger
    logger.handlers = handlers
    logger.setLevel(level)


def assert_stderr_handler(handler):
    assert type(handler) is logging.StreamHandler
    assert handler.stream is sys.stderr
    assert handler.formatter._fmt == "%(message)s"


def test_stderr_switch_adds_one_handler(module_logger):
    root = logging.getLogger()
    root_before = (root.handlers[:], root.level)

    llm_factory.log_calls_to_stderr()
    llm_factory.log_calls_to_stderr()

    (handler,) = module_logger.handlers
    assert_stderr_handler(handler)
    assert module_logger.level == logging.INFO
    assert (root.handlers, root.level) == root_before


def test_stderr_switch_ignores_other_handlers(module_logger):
    other = logging.NullHandler()
    module_logger.addHandler(other)

    llm_factory.log_calls_to_stderr()

    first, added = module_logger.handlers
    assert first is other
    assert_stderr_handler(added)
    assert module_logger.level == logging.INFO

    llm_factory.log_calls_to_stderr()

    assert module_logger.handlers == [other, added]


# --- Import hygiene and deferred construction ---


def forbidden_imports(source):
    """Return the forbidden top-level packages that ``source`` imports."""
    names = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.append(node.module)
    return FORBIDDEN_PACKAGES & {name.split(".")[0] for name in names}


def test_app_core_imports_no_forbidden_package():
    files = [
        path
        for directory in app.core.__path__
        for path in Path(directory).rglob("*.py")
    ]

    assert Path(llm_factory.__file__) in files
    found = {
        str(path): names
        for path in files
        if (names := forbidden_imports(path.read_text(encoding="utf-8")))
    }
    assert not found


def test_forbidden_import_scan_finds_each_form():
    source = (
        "import anthropic\n"
        "def f():\n"
        "    from langgraph.graph import StateGraph\n"
        "import os, langchain.chains as chains\n"
    )

    assert forbidden_imports(source) == FORBIDDEN_PACKAGES
    assert forbidden_imports("from google import genai\nfrom . import x") == set()


def test_import_builds_no_client_and_needs_no_key(tmp_path):
    script = (
        "import sys\n"
        "from unittest import mock\n"
        "with mock.patch('google.genai.Client') as client:\n"
        "    import app.core.llm_factory\n"
        "sys.exit('Client was called' if client.mock_calls else 0)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "GOOGLE_API_KEY"}
    env["PYTHONPATH"] = str(Path(llm_factory.__file__).parents[2])

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
