"""Tests for app.core.llm_factory. No real client or network is ever used."""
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

FR = types.FinishReason


def chunk(texts=(), thought=False, finish=None, usage=None):
    parts = [types.Part(text=t, thought=thought or None) for t in texts]
    candidate = types.Candidate(
        content=types.Content(role="model", parts=parts) if parts else None,
        finish_reason=finish,
    )
    return types.GenerateContentResponse(candidates=[candidate], usage_metadata=usage)


def usage(candidates=None, thoughts=None):
    return types.GenerateContentResponseUsageMetadata(
        candidates_token_count=candidates, thoughts_token_count=thoughts
    )


def make_stream(chunks, raises=None):
    async def gen():
        for c in chunks:
            yield c
        if raises is not None:
            raise raises

    return gen()


@pytest.fixture
def sdk(monkeypatch):
    """Patch genai.Client; return the fake client instance (and the class on .cls)."""
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    with patch.object(llm_factory.genai, "Client") as cls:
        inst = cls.return_value
        inst.aio.models.generate_content_stream = AsyncMock()
        inst.models.generate_content = MagicMock()
        inst.aio.models.generate_content = AsyncMock()
        inst.cls = cls
        yield inst


def set_stream(sdk, chunks, raises=None):
    sdk.aio.models.generate_content_stream.return_value = make_stream(chunks, raises)


def client(**kw):
    return GeminiClient(model="m", api_key="k", **kw)


def stream_call(sdk):
    return sdk.aio.models.generate_content_stream.await_args


async def test_generate_streams_only(sdk):
    set_stream(sdk, [chunk(["hi"], finish=FR.STOP)])
    result = await client().generate("s", "p")
    assert isinstance(result, LLMResult)
    sdk.aio.models.generate_content_stream.assert_awaited_once()
    sdk.aio.models.generate_content.assert_not_called()
    sdk.models.generate_content.assert_not_called()
    assert stream_call(sdk).kwargs["model"] == "m"


def test_timeout_converted_to_milliseconds(sdk):
    create_llm_client("google", "m", timeout=30)
    opts = sdk.cls.call_args.kwargs["http_options"]
    assert opts.timeout == 30000
    assert sdk.cls.call_args.kwargs["api_key"] == "key"
    sdk.cls.reset_mock()
    create_llm_client("google", "m")
    assert sdk.cls.call_args.kwargs["http_options"].timeout is None


def test_retry_options(sdk):
    client()
    opts = sdk.cls.call_args.kwargs["http_options"]
    assert llm_factory._HTTP_ATTEMPTS == 6
    assert opts.retry_options.attempts == 6
    sdk.cls.assert_called_once()


async def test_thoughts_stripped_and_chunks_joined(sdk):
    set_stream(
        sdk,
        [
            chunk(["thinking..."], thought=True),
            chunk(["Hel"]),
            chunk(["secret thought"], thought=True),
            chunk(["lo", " world"], finish=FR.STOP),
        ],
    )
    result = await client().generate("s", "p")
    assert result.text == "Hello world"
    assert "thought" not in result.text and "thinking" not in result.text


async def test_finish_reason_is_last_set(sdk):
    set_stream(sdk, [chunk(["a"], finish=FR.STOP), chunk(["b"], finish=FR.MAX_TOKENS), chunk(["c"])])
    result = await client().generate("s", "p")
    assert result.finish_reason == "MAX_TOKENS"


async def test_finish_reason_defaults_to_empty(sdk):
    set_stream(sdk, [chunk(["a"])])
    assert (await client().generate("s", "p")).finish_reason == ""


@pytest.mark.parametrize(
    "cand,thought,expected",
    [(8, 4, (12, 4)), (None, 5, (5, 5)), (7, None, (7, 0)), (None, None, (0, 0))],
)
async def test_token_counts(sdk, cand, thought, expected):
    set_stream(sdk, [chunk(["a"], finish=FR.STOP, usage=usage(cand, thought))])
    result = await client().generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == expected


async def test_no_usage_metadata_counts_zero(sdk):
    set_stream(sdk, [chunk(["a"], finish=FR.STOP)])
    result = await client().generate("s", "p")
    assert (result.output_tokens, result.reasoning_tokens) == (0, 0)


async def test_token_counts_from_last_usage_chunk(sdk):
    set_stream(
        sdk,
        [
            chunk(["a"], usage=usage(1, 1)),
            chunk(["b"], usage=usage(1500, 900)),
            chunk(["c"], finish=FR.STOP),
        ],
    )
    result = await client().generate("s", "p")
    assert result.output_tokens == 2400
    assert result.reasoning_tokens == 900


async def test_automatic_function_calling_disabled(sdk):
    set_stream(sdk, [chunk(["a"])])
    await client().generate("s", "p")
    assert stream_call(sdk).kwargs["config"].automatic_function_calling.disable is True


async def test_thinking_config_includes_thoughts(sdk):
    set_stream(sdk, [chunk(["a"])])
    await client().generate("s", "p")
    assert stream_call(sdk).kwargs["config"].thinking_config.include_thoughts is True


async def test_prompt_and_system_wiring(sdk):
    set_stream(sdk, [chunk(["a"])])
    await client(max_output_tokens=77, temperature=0.5).generate("persona", "the prompt")
    kwargs = stream_call(sdk).kwargs
    assert kwargs["contents"] == "the prompt"
    assert kwargs["config"].system_instruction == "persona"
    assert kwargs["config"].max_output_tokens == 77
    assert kwargs["config"].temperature == 0.5


async def test_empty_system_passes_none(sdk):
    set_stream(sdk, [chunk(["a"])])
    await client().generate("", "p")
    assert stream_call(sdk).kwargs["config"].system_instruction is None


@pytest.mark.parametrize("provider", ["google", "GOOGLE", "gemini", "Gemini"])
def test_provider_dispatch(sdk, provider):
    result = create_llm_client(provider, "m", max_output_tokens=10, temperature=0.2)
    assert isinstance(result, GeminiClient)
    assert sdk.cls.call_args.kwargs["api_key"] == "key"
    assert result._model == "m"
    assert result._max_output_tokens == 10
    assert result._temperature == 0.2


def test_factory_adds_no_default_kwargs(sdk):
    result = create_llm_client("google", "m")
    assert result._max_output_tokens is None
    assert result._temperature is None


@pytest.mark.parametrize("provider", ["anthropic", "Anthropic", "ANTHROPIC"])
def test_anthropic_rejected(sdk, monkeypatch, provider):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    with pytest.raises(ValueError) as info:
        create_llm_client(provider, "claude-3")
    assert str(info.value) == f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'."
    sdk.cls.assert_not_called()


@pytest.mark.parametrize("value", [None, ""])
def test_missing_api_key_raises_value_error(sdk, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_API_KEY", value)
    with pytest.raises(ValueError) as info:
        create_llm_client("google", "m")
    assert not isinstance(info.value, KeyError)
    assert str(info.value) == "Missing GOOGLE_API_KEY environment variable for provider 'google'"


async def test_success_log_line(sdk, caplog):
    set_stream(sdk, [chunk(["a"], finish=FR.STOP, usage=usage(8, 4))])
    with caplog.at_level(logging.INFO, logger="app.core.llm_factory"):
        await client().generate("s", "p")
    records = [r for r in caplog.records if r.name == "app.core.llm_factory"]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call: model=m duration=\d+\.\ds finish_reason=STOP output_tokens=12 reasoning_tokens=4",
        records[0].getMessage(),
    )


async def test_failure_log_line_and_reraise(sdk, caplog):
    err = httpx.RemoteProtocolError("boom")
    set_stream(sdk, [chunk(["a"])], raises=err)
    with caplog.at_level(logging.INFO, logger="app.core.llm_factory"):
        with pytest.raises(httpx.RemoteProtocolError) as info:
            await client().generate("s", "p")
    assert info.value is err
    records = [r for r in caplog.records if r.name == "app.core.llm_factory"]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(
        r"LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError",
        records[0].getMessage(),
    )


async def test_failure_when_call_itself_raises(sdk, caplog):
    sdk.aio.models.generate_content_stream.side_effect = RuntimeError("x")
    with caplog.at_level(logging.INFO, logger="app.core.llm_factory"):
        with pytest.raises(RuntimeError):
            await client().generate("s", "p")
    records = [r for r in caplog.records if r.name == "app.core.llm_factory"]
    assert len(records) == 1
    assert records[0].getMessage().endswith("error=RuntimeError")


def test_log_calls_to_stderr_is_idempotent():
    lg = logging.getLogger("app.core.llm_factory")
    saved_handlers, saved_level = list(lg.handlers), lg.level
    lg.handlers = []
    try:
        llm_factory.log_calls_to_stderr()
        llm_factory.log_calls_to_stderr()
        assert len(lg.handlers) == 1
        handler = lg.handlers[0]
        assert type(handler) is logging.StreamHandler
        assert handler.stream is sys.stderr
        assert handler.formatter._fmt == "%(message)s"
        assert lg.level == logging.INFO
    finally:
        lg.handlers = saved_handlers
        lg.setLevel(saved_level)


def test_log_calls_to_stderr_leaves_root_alone():
    lg = logging.getLogger("app.core.llm_factory")
    saved_handlers, saved_level = list(lg.handlers), lg.level
    root = logging.getLogger()
    root_handlers, root_level = list(root.handlers), root.level
    lg.handlers = []
    try:
        llm_factory.log_calls_to_stderr()
        assert root.handlers == root_handlers
        assert root.level == root_level
    finally:
        lg.handlers = saved_handlers
        lg.setLevel(saved_level)


BANNED = {"langchain", "langgraph", "anthropic"}


def find_banned_imports(root: Path) -> list[str]:
    hits = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            hits += [f"{path.name}: {n}" for n in names if n.split(".")[0] in BANNED]
    return hits


def test_no_banned_imports_under_app_core():
    core_dir = Path(llm_factory.__file__).parent
    assert core_dir / "llm_factory.py" in set(core_dir.rglob("*.py"))
    assert find_banned_imports(core_dir) == []


def test_ast_scan_detects_banned_imports(tmp_path):
    (tmp_path / "a.py").write_text("from anthropic import Anthropic\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.py").write_text("import langchain.llms\nimport os\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("import langgraph\n", encoding="utf-8")
    assert len(find_banned_imports(tmp_path)) == 3


def test_import_without_env_vars_has_no_side_effects(tmp_path):
    code = (
        "from unittest.mock import patch\n"
        "import google.genai as g\n"
        "with patch.object(g, 'Client') as c:\n"
        "    import app.core.llm_factory\n"
        "    assert not c.called\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("GOOGLE_API_KEY", "ANTHROPIC_API_KEY")}
    src = str(Path(llm_factory.__file__).parents[2])
    env["PYTHONPATH"] = src
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10
    )
    assert proc.returncode == 0, proc.stderr
