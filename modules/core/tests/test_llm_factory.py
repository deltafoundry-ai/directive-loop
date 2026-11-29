import ast
import logging
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from google.genai import types

import app.core
from app.core.llm_factory import GeminiClient, LLMResult, create_llm_client, log_calls_to_stderr

LOGGER_NAME = "app.core.llm_factory"
BANNED_PACKAGES = {"langchain", "langgraph", "anthropic"}


# --------------------------------------------------------------------------- helpers


def _chunk(
    parts: list[types.Part] | None = None,
    finish_reason: types.FinishReason | None = None,
    candidates_tokens: int | None = None,
    thoughts_tokens: int | None = None,
    usage: bool = False,
) -> types.GenerateContentResponse:
    """Build one real ``google.genai.types`` stream chunk."""
    candidate = types.Candidate(
        content=types.Content(role="model", parts=parts) if parts is not None else None,
        finish_reason=finish_reason,
    )
    usage_metadata = (
        types.GenerateContentResponseUsageMetadata(
            candidates_token_count=candidates_tokens, thoughts_token_count=thoughts_tokens
        )
        if usage
        else None
    )
    return types.GenerateContentResponse(candidates=[candidate], usage_metadata=usage_metadata)


async def _stream(chunks: Iterable[types.GenerateContentResponse], error: Exception | None = None) -> AsyncIterator:
    for chunk in chunks:
        yield chunk
    if error is not None:
        raise error


def _fake_sdk(chunks: list[types.GenerateContentResponse], error: Exception | None = None) -> MagicMock:
    """A fake ``genai.Client`` instance whose async stream yields ``chunks``."""
    sdk = MagicMock()
    sdk.aio.models.generate_content_stream = AsyncMock(return_value=_stream(chunks, error))
    return sdk


@pytest.fixture
def api_key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    return "test-key"


@pytest.fixture
def client_cls():
    with patch("app.core.llm_factory.genai.Client") as mocked:
        yield mocked


def _client_with(client_cls: MagicMock, chunks, error: Exception | None = None, **kwargs) -> tuple[GeminiClient, MagicMock]:
    sdk = _fake_sdk(chunks, error)
    client_cls.return_value = sdk
    return GeminiClient(model="m", api_key="k", **kwargs), sdk


def _call_config(sdk: MagicMock) -> types.GenerateContentConfig:
    return sdk.aio.models.generate_content_stream.await_args.kwargs["config"]


def _banned_imports(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        else:
            continue
        found |= {name.split(".")[0] for name in names} & BANNED_PACKAGES
    return found


# --------------------------------------------------------------------------- provider dispatch


@pytest.mark.parametrize("provider", ["google", "gemini", "GOOGLE", "Gemini"])
def test_google_providers_dispatch_case_insensitively(provider: str, api_key: str, client_cls: MagicMock) -> None:
    client = create_llm_client(provider, "gemini-model")
    assert isinstance(client, GeminiClient)
    assert client_cls.call_count == 1
    assert client_cls.call_args.kwargs["api_key"] == api_key


@pytest.mark.parametrize("value", [None, ""])
def test_missing_google_api_key_raises_value_error(value: str | None, monkeypatch: pytest.MonkeyPatch, client_cls: MagicMock) -> None:
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)
    with pytest.raises(ValueError) as excinfo:
        create_llm_client("google", "m")
    assert str(excinfo.value) == "Missing GOOGLE_API_KEY environment variable for provider 'google'"
    assert not isinstance(excinfo.value, KeyError)
    client_cls.assert_not_called()


@pytest.mark.parametrize("provider", ["anthropic", "Anthropic", "ANTHROPIC"])
def test_anthropic_is_an_unknown_provider(provider: str, api_key: str, monkeypatch: pytest.MonkeyPatch, client_cls: MagicMock) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    with pytest.raises(ValueError) as excinfo:
        create_llm_client(provider, "claude-model")
    assert str(excinfo.value) == f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    client_cls.assert_not_called()


async def test_kwargs_are_forwarded_to_the_client(api_key: str, client_cls: MagicMock) -> None:
    sdk = _fake_sdk([_chunk([types.Part(text="ok")], types.FinishReason.STOP)])
    client_cls.return_value = sdk
    client = create_llm_client("gemini", "m", max_output_tokens=65536, temperature=0.2, timeout=30)
    await client.generate("s", "p")
    config = _call_config(sdk)
    assert config.max_output_tokens == 65536
    assert config.temperature == 0.2
    assert client_cls.call_args.kwargs["http_options"].timeout == 30000


async def test_factory_adds_no_default_max_output_tokens(api_key: str, client_cls: MagicMock) -> None:
    sdk = _fake_sdk([_chunk([types.Part(text="ok")])])
    client_cls.return_value = sdk
    await create_llm_client("google", "m").generate("s", "p")
    assert _call_config(sdk).max_output_tokens is None
    assert client_cls.call_args.kwargs["http_options"].timeout is None


# --------------------------------------------------------------------------- SDK construction


def test_timeout_seconds_reach_http_options_as_milliseconds(api_key: str, client_cls: MagicMock) -> None:
    create_llm_client("google", "m", timeout=30)
    http_options = client_cls.call_args.kwargs["http_options"]
    assert isinstance(http_options, types.HttpOptions)
    assert http_options.timeout == 30000


def test_sdk_client_retries_six_attempts(api_key: str, client_cls: MagicMock) -> None:
    create_llm_client("google", "m")
    assert client_cls.call_count == 1
    assert client_cls.call_args.kwargs["http_options"].retry_options.attempts == 6


# --------------------------------------------------------------------------- streaming


async def test_generate_streams_and_never_calls_generate_content(client_cls: MagicMock) -> None:
    client, sdk = _client_with(client_cls, [_chunk([types.Part(text="hi")], types.FinishReason.STOP)])
    result = await client.generate("s", "p")
    assert isinstance(result, LLMResult)
    sdk.aio.models.generate_content_stream.assert_awaited_once()
    assert sdk.aio.models.generate_content_stream.await_args.kwargs["model"] == "m"
    sdk.aio.models.generate_content.assert_not_called()
    sdk.models.generate_content.assert_not_called()


async def test_thought_text_is_excluded_and_split_text_is_joined(client_cls: MagicMock) -> None:
    chunks = [
        _chunk([types.Part(text="SECRET THOUGHT", thought=True)]),
        _chunk([types.Part(text="Hello, ")]),
        _chunk([types.Part(text="world.")], types.FinishReason.STOP),
    ]
    client, _ = _client_with(client_cls, chunks)
    result = await client.generate("s", "p")
    assert result.text == "Hello, world."
    assert "SECRET" not in result.text


async def test_finish_reason_is_last_set_value_name(client_cls: MagicMock) -> None:
    chunks = [
        _chunk([types.Part(text="a")], types.FinishReason.STOP),
        _chunk([types.Part(text="b")], types.FinishReason.MAX_TOKENS),
        _chunk([types.Part(text="c")], None),
    ]
    client, _ = _client_with(client_cls, chunks)
    assert (await client.generate("s", "p")).finish_reason == "MAX_TOKENS"


async def test_finish_reason_empty_when_never_set(client_cls: MagicMock) -> None:
    client, _ = _client_with(client_cls, [_chunk([types.Part(text="a")])])
    result = await client.generate("s", "p")
    assert result.finish_reason == ""
    assert (result.output_tokens, result.reasoning_tokens) == (0, 0)


@pytest.mark.parametrize(
    ("candidates", "thoughts", "output", "reasoning"),
    [(8, 4, 12, 4), (8, None, 8, 0), (None, 4, 4, 4), (None, None, 0, 0)],
)
async def test_token_counts_sum_candidates_and_thoughts(
    client_cls: MagicMock, candidates: int | None, thoughts: int | None, output: int, reasoning: int
) -> None:
    chunks = [_chunk([types.Part(text="a")], types.FinishReason.STOP, candidates, thoughts, usage=True)]
    client, _ = _client_with(client_cls, chunks)
    result = await client.generate("s", "p")
    assert result.output_tokens == output
    assert result.reasoning_tokens == reasoning


async def test_token_counts_come_from_last_usage_chunk(client_cls: MagicMock) -> None:
    chunks = [
        _chunk([types.Part(text="a")], None, 1, 1, usage=True),
        _chunk([types.Part(text="b")], types.FinishReason.STOP, 1500, 900, usage=True),
    ]
    client, _ = _client_with(client_cls, chunks)
    result = await client.generate("s", "p")
    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


async def test_call_config_disables_automatic_function_calling(client_cls: MagicMock) -> None:
    client, sdk = _client_with(client_cls, [_chunk([types.Part(text="a")])])
    await client.generate("s", "p")
    assert _call_config(sdk).automatic_function_calling.disable is True


async def test_call_config_requests_thought_summaries(client_cls: MagicMock) -> None:
    client, sdk = _client_with(client_cls, [_chunk([types.Part(text="a")])])
    await client.generate("s", "p")
    assert _call_config(sdk).thinking_config.include_thoughts is True


async def test_system_and_prompt_reach_the_stream_call(client_cls: MagicMock) -> None:
    client, sdk = _client_with(client_cls, [_chunk([types.Part(text="a")])], max_output_tokens=65536, temperature=0.5)
    await client.generate("persona", "the prompt")
    kwargs = sdk.aio.models.generate_content_stream.await_args.kwargs
    assert kwargs["contents"] == "the prompt"
    assert kwargs["config"].system_instruction == "persona"
    assert kwargs["config"].max_output_tokens == 65536
    assert kwargs["config"].temperature == 0.5


async def test_empty_system_passes_none_system_instruction(client_cls: MagicMock) -> None:
    client, sdk = _client_with(client_cls, [_chunk([types.Part(text="a")])])
    await client.generate("", "p")
    assert _call_config(sdk).system_instruction is None


# --------------------------------------------------------------------------- logging


def _factory_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == LOGGER_NAME]


async def test_success_logs_one_info_line(client_cls: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    chunks = [_chunk([types.Part(text="a")], types.FinishReason.STOP, 8, 4, usage=True)]
    client, _ = _client_with(client_cls, chunks)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        await client.generate("s", "p")
    records = _factory_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP output_tokens=12 reasoning_tokens=4",
        records[0].getMessage(),
    )


async def test_stream_failure_logs_one_line_and_propagates(client_cls: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    error = httpx.RemoteProtocolError("peer closed connection")
    client, _ = _client_with(client_cls, [_chunk([types.Part(text="a")])], error=error)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.RemoteProtocolError) as excinfo:
            await client.generate("s", "p")
    assert excinfo.value is error
    records = _factory_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError", records[0].getMessage())


async def test_call_failure_logs_one_line_and_propagates(client_cls: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    sdk = MagicMock()
    sdk.aio.models.generate_content_stream = AsyncMock(side_effect=httpx.ConnectTimeout("slow"))
    client_cls.return_value = sdk
    client = GeminiClient(model="m", api_key="k")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(httpx.ConnectTimeout):
            await client.generate("s", "p")
    records = _factory_records(caplog)
    assert len(records) == 1
    assert re.fullmatch(r"LLM call failed: model=m duration=\d+\.\ds error=ConnectTimeout", records[0].getMessage())


def test_log_calls_to_stderr_attaches_one_handler_idempotently() -> None:
    module_logger = logging.getLogger(LOGGER_NAME)
    root = logging.getLogger()
    saved_handlers, saved_level = list(module_logger.handlers), module_logger.level
    root_handlers, root_level = list(root.handlers), root.level
    module_logger.handlers = []
    try:
        log_calls_to_stderr()
        log_calls_to_stderr()
        assert len(module_logger.handlers) == 1
        handler = module_logger.handlers[0]
        assert type(handler) is logging.StreamHandler
        assert handler.stream is sys.stderr
        assert handler.formatter is not None and handler.formatter._fmt == "%(message)s"
        assert module_logger.level == logging.INFO
        assert root.handlers == root_handlers and root.level == root_level
    finally:
        module_logger.handlers = saved_handlers
        module_logger.setLevel(saved_level)


# --------------------------------------------------------------------------- import hygiene


def test_banned_import_scanner_detects_banned_packages() -> None:
    source = "import langchain.chat\nfrom anthropic import Anthropic\nfrom langgraph.graph import X\nimport os\n"
    assert _banned_imports(source) == BANNED_PACKAGES
    assert _banned_imports("import langchainish\nfrom .anthropic import x\n") == set()


def test_no_core_file_imports_langchain_langgraph_or_anthropic() -> None:
    files = [path for root in app.core.__path__ for path in Path(root).rglob("*.py")]
    assert any(path.name == "llm_factory.py" for path in files)
    offenders = {str(path): found for path in files if (found := _banned_imports(path.read_text(encoding="utf-8")))}
    assert offenders == {}


def test_import_in_fresh_interpreter_needs_no_key_and_builds_no_client(tmp_path: Path) -> None:
    script = (
        "import sys\n"
        "from unittest.mock import MagicMock, patch\n"
        "import google.genai\n"
        "with patch('google.genai.Client', MagicMock()) as client:\n"
        "    import app.core.llm_factory\n"
        "    assert app.core.llm_factory.genai.Client is client\n"
        "    sys.exit(0 if client.call_count == 0 else 3)\n"
    )
    env = {key: value for key, value in os.environ.items() if key != "GOOGLE_API_KEY"}
    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10
    )
    assert completed.returncode == 0, completed.stderr
