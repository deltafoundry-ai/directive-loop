"""Tests for ``app.core.llm_factory``. No test builds a real SDK client."""
import ast
import dataclasses
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from google.genai import types

from app.core import llm_factory
from app.core.llm_factory import GeminiClient, LLMResult, create_llm_client

LOGGER_NAME = "app.core.llm_factory"
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
CORE_DIR = SRC_DIR / "app" / "core"
BANNED_PACKAGES = {"langchain", "langgraph", "anthropic"}


@pytest.fixture
def sdk_client():
    """Patch the SDK client class for the duration of a test."""
    with patch("app.core.llm_factory.genai.Client") as client_cls:
        yield client_cls


def _chunk(*parts, finish_reason=None, usage=None) -> types.GenerateContentResponse:
    """Build a real response chunk; ``usage`` is ``(candidates, thoughts)``."""
    usage_metadata = None
    if usage is not None:
        usage_metadata = types.GenerateContentResponseUsageMetadata(
            candidates_token_count=usage[0], thoughts_token_count=usage[1]
        )
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(parts=list(parts)), finish_reason=finish_reason
            )
        ],
        usage_metadata=usage_metadata,
    )


async def _fake_stream(chunks, error=None):
    for chunk in chunks:
        yield chunk
    if error is not None:
        raise error


def _arm(sdk_client, chunks=(), error=None) -> AsyncMock:
    """Make the patched client stream ``chunks``; return the stream method mock."""
    method = AsyncMock(return_value=_fake_stream(list(chunks), error))
    sdk_client.return_value.aio.models.generate_content_stream = method
    return method


async def _generate(sdk_client, chunks, system="persona", prompt="the prompt"):
    method = _arm(sdk_client, chunks)
    result = await GeminiClient(model="m", api_key="k").generate(system, prompt)
    return result, method


def _records(caplog):
    return [r for r in caplog.records if r.name == LOGGER_NAME]


# --- Provider dispatch and environment resolution ---


@pytest.mark.parametrize("provider", ["google", "GOOGLE", "gemini", "Gemini"])
def test_google_vocabulary_dispatches_case_insensitively(sdk_client, monkeypatch, provider):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    client = create_llm_client(provider, "m")

    assert isinstance(client, GeminiClient)
    sdk_client.assert_called_once()
    assert sdk_client.call_args.kwargs["api_key"] == "test-key"


@pytest.mark.parametrize("value", [None, ""])
def test_missing_or_empty_api_key_raises_value_error(sdk_client, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)

    with pytest.raises(ValueError) as excinfo:
        create_llm_client("Gemini", "m")

    assert str(excinfo.value) == (
        "Missing GOOGLE_API_KEY environment variable for provider 'google'"
    )
    sdk_client.assert_not_called()


@pytest.mark.parametrize("provider", ["openai", "Claude", "", "anthropic", "Anthropic", "ANTHROPIC"])
def test_unknown_provider_raises_exact_value_error(sdk_client, monkeypatch, provider):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")

    with pytest.raises(ValueError) as excinfo:
        create_llm_client(provider, "m")

    assert str(excinfo.value) == (
        f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    )
    sdk_client.assert_not_called()


# --- Client construction and kwargs forwarding ---


def test_timeout_seconds_reach_sdk_as_milliseconds(sdk_client, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    create_llm_client("google", "m", timeout=30)

    http_options = sdk_client.call_args.kwargs["http_options"]
    assert isinstance(http_options, types.HttpOptions)
    assert http_options.timeout == 30000


def test_absent_timeout_stays_none_and_retries_six_times(sdk_client):
    GeminiClient(model="m", api_key="k")

    sdk_client.assert_called_once()
    http_options = sdk_client.call_args.kwargs["http_options"]
    assert http_options.timeout is None
    assert llm_factory._HTTP_ATTEMPTS == 6
    assert http_options.retry_options.attempts == 6


async def test_factory_forwards_kwargs_to_client_and_call(sdk_client, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    method = _arm(sdk_client, [_chunk(types.Part(text="ok"))])

    client = create_llm_client(
        "google", "the-model", timeout=1.5, max_output_tokens=123, temperature=0.25
    )
    await client.generate("s", "p")

    assert sdk_client.call_args.kwargs["http_options"].timeout == 1500
    assert method.call_args.kwargs["model"] == "the-model"
    config = method.call_args.kwargs["config"]
    assert config.max_output_tokens == 123
    assert config.temperature == 0.25


async def test_factory_adds_no_default_kwargs(sdk_client, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    method = _arm(sdk_client)

    await create_llm_client("google", "m").generate("s", "p")

    config = method.call_args.kwargs["config"]
    assert config.max_output_tokens is None
    assert config.temperature is None
    assert sdk_client.call_args.kwargs["http_options"].timeout is None


# --- Streaming and generation contract ---


async def test_generate_streams_and_never_calls_generate_content(sdk_client):
    result, method = await _generate(sdk_client, [_chunk(types.Part(text="hello"))])

    assert isinstance(result, LLMResult)
    assert result.text == "hello"
    method.assert_awaited_once()
    sdk_client.return_value.aio.models.generate_content.assert_not_called()
    sdk_client.return_value.models.generate_content.assert_not_called()


async def test_generate_passes_prompt_persona_and_call_config(sdk_client):
    _, method = await _generate(sdk_client, [])

    assert method.call_args.kwargs["contents"] == "the prompt"
    config = method.call_args.kwargs["config"]
    assert config.system_instruction == "persona"
    assert config.automatic_function_calling.disable is True
    assert config.thinking_config.include_thoughts is True


async def test_empty_system_is_passed_as_none(sdk_client):
    _, method = await _generate(sdk_client, [], system="", prompt="p")

    assert method.call_args.kwargs["config"].system_instruction is None


async def test_text_excludes_thoughts_and_joins_chunks(sdk_client):
    chunks = [
        _chunk(types.Part(text="pondering", thought=True), types.Part(text="Hel")),
        _chunk(types.Part(text="more pondering", thought=True)),
        _chunk(types.Part(text="lo"), types.Part(text=" world", thought=False)),
    ]

    result, _ = await _generate(sdk_client, chunks)

    assert result.text == "Hello world"


async def test_only_first_candidate_is_read_and_empty_chunks_are_tolerated(sdk_client):
    two_candidates = types.GenerateContentResponse(
        candidates=[
            types.Candidate(content=types.Content(parts=[types.Part(text="first")])),
            types.Candidate(
                content=types.Content(parts=[types.Part(text="second")]),
                finish_reason=types.FinishReason.SAFETY,
            ),
        ]
    )
    chunks = [
        two_candidates,
        types.GenerateContentResponse(),
        types.GenerateContentResponse(candidates=[]),
        types.GenerateContentResponse(candidates=[types.Candidate()]),
        types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content())]),
        _chunk(types.Part()),
    ]

    result, _ = await _generate(sdk_client, chunks)

    assert result.text == "first"
    assert result.finish_reason == ""


async def test_finish_reason_is_name_of_last_set_value(sdk_client):
    chunks = [
        _chunk(types.Part(text="a"), finish_reason=types.FinishReason.STOP),
        _chunk(types.Part(text="b"), finish_reason=types.FinishReason.MAX_TOKENS),
        _chunk(types.Part(text="c")),
    ]

    result, _ = await _generate(sdk_client, chunks)

    assert result.finish_reason == "MAX_TOKENS"


async def test_token_counts_come_from_last_chunk_with_usage(sdk_client):
    chunks = [
        _chunk(types.Part(text="a"), usage=(1, 1)),
        _chunk(types.Part(text="b"), usage=(1500, 900)),
        _chunk(types.Part(text="c")),
    ]

    result, _ = await _generate(sdk_client, chunks)

    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


@pytest.mark.parametrize(
    ("usage", "output_tokens", "reasoning_tokens"),
    [((None, 5), 5, 5), ((7, None), 7, 0), ((None, None), 0, 0), (None, 0, 0)],
)
async def test_missing_token_counts_read_as_zero(
    sdk_client, usage, output_tokens, reasoning_tokens
):
    result, _ = await _generate(sdk_client, [_chunk(types.Part(text="a"), usage=usage)])

    assert result.output_tokens == output_tokens
    assert result.reasoning_tokens == reasoning_tokens


def test_llm_result_is_frozen_with_exact_fields():
    result = LLMResult(text="t", finish_reason="STOP", output_tokens=1, reasoning_tokens=0)

    assert [f.name for f in dataclasses.fields(LLMResult)] == [
        "text",
        "finish_reason",
        "output_tokens",
        "reasoning_tokens",
    ]
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.text = "other"


# --- Logging contract ---


async def test_success_logs_one_info_line(sdk_client, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    chunks = [
        _chunk(types.Part(text="a"), finish_reason=types.FinishReason.STOP, usage=(8, 4))
    ]

    await _generate(sdk_client, chunks)

    [record] = _records(caplog)
    assert record.levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP "
        r"output_tokens=12 reasoning_tokens=4",
        record.getMessage(),
    )


@pytest.mark.parametrize("fails_during", ["call", "stream"])
async def test_failure_logs_one_info_line_and_propagates(sdk_client, caplog, fails_during):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    error = httpx.RemoteProtocolError("peer closed connection")
    if fails_during == "call":
        _arm(sdk_client).side_effect = error
    else:
        _arm(sdk_client, [_chunk(types.Part(text="partial"))], error=error)

    with pytest.raises(httpx.RemoteProtocolError) as excinfo:
        await GeminiClient(model="m", api_key="k").generate("s", "p")

    assert excinfo.value is error
    [record] = _records(caplog)
    assert record.levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError",
        record.getMessage(),
    )


@pytest.fixture
def clean_logger(monkeypatch):
    """Give ``log_calls_to_stderr`` a never-invoked module; restore it afterwards."""
    logger = logging.getLogger(LOGGER_NAME)
    handlers, level = logger.handlers[:], logger.level
    logger.handlers = []
    logger.setLevel(logging.NOTSET)
    monkeypatch.setattr(llm_factory, "_stderr_handler_installed", False)
    yield logger
    logger.handlers = handlers
    logger.setLevel(level)


def test_log_calls_to_stderr_installs_one_handler_once(clean_logger):
    root = logging.getLogger()
    root_handlers, root_level = root.handlers[:], root.level

    llm_factory.log_calls_to_stderr()
    llm_factory.log_calls_to_stderr()

    [handler] = clean_logger.handlers
    assert type(handler) is logging.StreamHandler
    assert handler.stream is sys.stderr
    assert handler.formatter._fmt == "%(message)s"
    assert clean_logger.level == logging.INFO
    assert root.handlers == root_handlers
    assert root.level == root_level


# --- Import safety and package cleanliness ---


def test_import_builds_no_client_without_api_key(tmp_path):
    script = (
        "import sys\n"
        "from unittest.mock import patch\n"
        "import google.genai\n"
        "with patch('google.genai.Client') as client:\n"
        "    import app.core.llm_factory\n"
        "sys.exit(1 if client.mock_calls else 0)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "GOOGLE_API_KEY"}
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


def _banned_imports(source: str) -> set[str]:
    """Return the banned top-level packages that ``source`` imports."""
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.append(node.module)
    return {name.split(".")[0] for name in names} & BANNED_PACKAGES


def test_banned_import_scan_detects_each_import_form():
    source = (
        "import anthropic\n"
        "from langchain.llms import X\n"
        "def f():\n"
        "    import langgraph.graph as g\n"
    )

    assert _banned_imports(source) == BANNED_PACKAGES


def test_core_package_imports_no_banned_package():
    paths = sorted(CORE_DIR.rglob("*.py"))
    assert CORE_DIR / "llm_factory.py" in paths

    offenders = {
        str(path): found
        for path in paths
        if (found := _banned_imports(path.read_text(encoding="utf-8")))
    }

    assert offenders == {}
