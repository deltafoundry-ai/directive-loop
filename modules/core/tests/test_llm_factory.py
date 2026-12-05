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
from app.core.llm_factory import GeminiClient, LLMResult, create_llm_client

LOGGER_NAME = "app.core.llm_factory"
CORE_DIR = Path(llm_factory.__file__).resolve().parent
SRC_DIR = CORE_DIR.parent.parent


def make_chunk(text=None, *, thought=False, finish=None, candidates=None, thoughts=None, usage=False):
    """Build a real ``GenerateContentResponse`` chunk."""
    parts = [types.Part(text=text, thought=thought or None)] if text is not None else []
    candidate = types.Candidate(
        content=types.Content(role="model", parts=parts) if parts else None,
        finish_reason=finish,
    )
    metadata = (
        types.GenerateContentResponseUsageMetadata(
            candidates_token_count=candidates, thoughts_token_count=thoughts
        )
        if usage
        else None
    )
    return types.GenerateContentResponse(candidates=[candidate], usage_metadata=metadata)


async def _aiter(chunks, error=None):
    for chunk in chunks:
        yield chunk
    if error is not None:
        raise error


@pytest.fixture
def sdk():
    """Patch ``llm_factory.genai.Client``; expose the fake SDK client."""
    with patch("app.core.llm_factory.genai.Client") as client_cls:
        client = client_cls.return_value
        client.aio.models.generate_content_stream = AsyncMock()
        client.aio.models.generate_content = AsyncMock()
        yield client_cls, client


def set_stream(client, chunks, error=None):
    client.aio.models.generate_content_stream.return_value = _aiter(chunks, error)


def call_kwargs(client):
    return client.aio.models.generate_content_stream.call_args.kwargs


@pytest.fixture
def gemini(sdk):
    return GeminiClient(model="m", api_key="k")


def simple_chunks():
    return [make_chunk("hi", finish=types.FinishReason.STOP, candidates=8, thoughts=4, usage=True)]


async def test_generate_streams_and_never_calls_non_streaming(sdk, gemini):
    _, client = sdk
    set_stream(client, simple_chunks())
    result = await gemini.generate("s", "p")
    assert isinstance(result, LLMResult)
    client.aio.models.generate_content_stream.assert_awaited_once()
    client.aio.models.generate_content.assert_not_called()
    assert call_kwargs(client)["model"] == "m"


def test_timeout_seconds_reach_sdk_as_milliseconds(sdk, monkeypatch):
    client_cls, _ = sdk
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    create_llm_client("google", "m", timeout=30)
    options = client_cls.call_args.kwargs["http_options"]
    assert options.timeout == 30000
    assert client_cls.call_args.kwargs["api_key"] == "key"


def test_no_timeout_stays_none(sdk):
    client_cls, _ = sdk
    GeminiClient(model="m", api_key="k")
    assert client_cls.call_args.kwargs["http_options"].timeout is None


def test_http_retry_attempts_match_constant(sdk):
    client_cls, _ = sdk
    GeminiClient(model="m", api_key="k")
    assert llm_factory._HTTP_ATTEMPTS == 6
    assert client_cls.call_args.kwargs["http_options"].retry_options.attempts == 6


async def test_thought_parts_dropped_and_text_joined_across_chunks(sdk, gemini):
    _, client = sdk
    set_stream(
        client,
        [
            make_chunk("pondering", thought=True),
            make_chunk("Hel"),
            make_chunk("secret thought", thought=True),
            make_chunk("lo", finish=types.FinishReason.STOP),
        ],
    )
    result = await gemini.generate("s", "p")
    assert result.text == "Hello"


async def test_finish_reason_is_last_set_name(sdk, gemini):
    _, client = sdk
    set_stream(
        client,
        [
            make_chunk("a", finish=types.FinishReason.STOP),
            make_chunk("b", finish=types.FinishReason.MAX_TOKENS),
            make_chunk("c"),
        ],
    )
    assert (await gemini.generate("s", "p")).finish_reason == "MAX_TOKENS"


async def test_finish_reason_empty_when_never_set(sdk, gemini):
    _, client = sdk
    set_stream(client, [make_chunk("a")])
    assert (await gemini.generate("s", "p")).finish_reason == ""


@pytest.mark.parametrize(
    "candidates, thoughts, expected_output, expected_reasoning",
    [(8, 4, 12, 4), (None, 5, 5, 5), (7, None, 7, 0), (None, None, 0, 0)],
)
async def test_token_counts_treat_none_as_zero(
    sdk, gemini, candidates, thoughts, expected_output, expected_reasoning
):
    _, client = sdk
    set_stream(client, [make_chunk("a", candidates=candidates, thoughts=thoughts, usage=True)])
    result = await gemini.generate("s", "p")
    assert result.output_tokens == expected_output
    assert result.reasoning_tokens == expected_reasoning


async def test_no_usage_metadata_gives_zero_tokens(sdk, gemini):
    _, client = sdk
    set_stream(client, [make_chunk("a")])
    result = await gemini.generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (0, 0)


async def test_automatic_function_calling_disabled(sdk, gemini):
    _, client = sdk
    set_stream(client, simple_chunks())
    await gemini.generate("s", "p")
    assert call_kwargs(client)["config"].automatic_function_calling.disable is True


async def test_last_usage_metadata_wins(sdk, gemini):
    _, client = sdk
    set_stream(
        client,
        [
            make_chunk("a", candidates=1, thoughts=1, usage=True),
            make_chunk("b"),
            make_chunk("c", candidates=1500, thoughts=900, usage=True),
            make_chunk("d"),
        ],
    )
    result = await gemini.generate("s", "p")
    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


async def test_system_instruction_and_contents(sdk, gemini):
    _, client = sdk
    set_stream(client, simple_chunks())
    await gemini.generate("persona", "the prompt")
    kwargs = call_kwargs(client)
    assert kwargs["contents"] == "the prompt"
    assert kwargs["config"].system_instruction == "persona"


async def test_empty_system_passes_none(sdk, gemini):
    _, client = sdk
    set_stream(client, simple_chunks())
    await gemini.generate("", "p")
    assert call_kwargs(client)["config"].system_instruction is None


async def test_thinking_config_includes_thoughts(sdk, gemini):
    _, client = sdk
    set_stream(client, simple_chunks())
    await gemini.generate("s", "p")
    assert call_kwargs(client)["config"].thinking_config.include_thoughts is True


async def test_constructor_budget_and_temperature_reach_config(sdk):
    _, client = sdk
    set_stream(client, simple_chunks())
    await GeminiClient("m", "k", max_output_tokens=65536, temperature=0.3).generate("s", "p")
    config = call_kwargs(client)["config"]
    assert config.max_output_tokens == 65536
    assert config.temperature == 0.3


async def test_success_logs_exactly_one_matching_record(sdk, gemini, caplog):
    _, client = sdk
    set_stream(
        client, [make_chunk("ok", finish=types.FinishReason.STOP, candidates=8, thoughts=4, usage=True)]
    )
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        await gemini.generate("s", "p")
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP output_tokens=12 reasoning_tokens=4",
        records[0].getMessage(),
    )


async def test_failure_logs_one_record_and_reraises(sdk, gemini, caplog):
    _, client = sdk
    error = httpx.RemoteProtocolError("boom")
    set_stream(client, [make_chunk("partial")], error=error)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.RemoteProtocolError) as excinfo:
            await gemini.generate("s", "p")
    assert excinfo.value is error
    records = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(records) == 1
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError",
        records[0].getMessage(),
    )


async def test_failure_when_call_itself_raises(sdk, gemini, caplog):
    _, client = sdk
    client.aio.models.generate_content_stream.side_effect = httpx.ConnectError("no")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.ConnectError):
            await gemini.generate("s", "p")
    messages = [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME]
    assert len(messages) == 1
    assert messages[0].endswith("error=ConnectError")


@pytest.fixture
def restore_logger():
    lg = logging.getLogger(LOGGER_NAME)
    handlers, level = list(lg.handlers), lg.level
    root_handlers = list(logging.getLogger().handlers)
    yield lg
    lg.handlers[:] = handlers
    lg.setLevel(level)
    assert logging.getLogger().handlers == root_handlers


def test_log_calls_to_stderr_is_idempotent(restore_logger):
    lg = restore_logger
    before = len(lg.handlers)
    llm_factory.log_calls_to_stderr()
    llm_factory.log_calls_to_stderr()
    added = lg.handlers[before:]
    assert len(added) == 1
    handler = added[0]
    assert type(handler) is logging.StreamHandler
    assert handler.stream is sys.stderr
    assert handler.formatter._fmt == "%(message)s"
    assert lg.level == logging.INFO


@pytest.mark.parametrize("name", ["anthropic", "Anthropic", "ANTHROPIC"])
def test_anthropic_rejected_in_any_casing(sdk, monkeypatch, name):
    client_cls, _ = sdk
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    with pytest.raises(ValueError) as excinfo:
        create_llm_client(name, "m")
    assert str(excinfo.value) == f"Unknown provider {name!r}. Supported providers: 'google', 'gemini'."
    client_cls.assert_not_called()


@pytest.mark.parametrize("name", ["google", "GOOGLE", "gemini", "Gemini"])
def test_provider_matching_is_case_insensitive(sdk, monkeypatch, name):
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    assert isinstance(create_llm_client(name, "m"), GeminiClient)


def test_factory_forwards_kwargs_without_injecting_defaults(sdk, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    client = create_llm_client("google", "m", max_output_tokens=10, temperature=0.5)
    assert (client._max_output_tokens, client._temperature) == (10, 0.5)
    bare = create_llm_client("google", "m")
    assert (bare._max_output_tokens, bare._temperature) == (None, None)


@pytest.mark.parametrize("value", [None, ""])
def test_missing_api_key_raises_value_error(sdk, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)
    with pytest.raises(ValueError, match="GOOGLE_API_KEY") as excinfo:
        create_llm_client("google", "m")
    assert not isinstance(excinfo.value, KeyError)


def _imported_top_level_names(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_core_package_imports_no_forbidden_packages():
    files = sorted(CORE_DIR.rglob("*.py"))
    assert CORE_DIR / "llm_factory.py" in files
    for path in files:
        forbidden = _imported_top_level_names(path) & {"langchain", "langgraph", "anthropic"}
        assert not forbidden, f"{path} imports {forbidden}"


def test_forbidden_import_scan_detects_violations(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import anthropic\nfrom langchain.llms import X\nfrom langgraph import y\n")
    assert _imported_top_level_names(bad) == {"anthropic", "langchain", "langgraph"}


def test_import_in_clean_interpreter_instantiates_no_client(tmp_path):
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        "from unittest import mock\n"
        "import google.genai as genai\n"
        "with mock.patch.object(genai, 'Client') as client_cls:\n"
        "    import app.core.llm_factory\n"
        "    assert app.core.llm_factory.genai is genai\n"
        "    assert not client_cls.called\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("GOOGLE_API_KEY", "PYTHONPATH")}
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10
    )
    assert proc.returncode == 0, proc.stderr
