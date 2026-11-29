"""End-to-end integration tests for the ``app.core`` package surface."""

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest
from google.genai import types

import app.core
from app.core import GraphState, Thread, ThreadRepository, create_llm_client
from app.core import llm_factory

EXPECTED_EXPORTS = [
    "Thread",
    "ThreadRepository",
    "GraphState",
    "create_llm_client",
    "load_workflow_config",
    "get_default_claude_model",
    "get_default_gemini_model",
    "get_foreman_timeout",
    "LSEAgent",
    "strip_markdown_fences",
    "execute_command_in_container",
    "invoke_claude_cli",
]

# ``__all__`` as it stood before M20 added the execution tools; none of these may be removed.
PRE_M20_EXPORTS = [
    "Thread",
    "ThreadRepository",
    "GraphState",
    "create_llm_client",
    "load_workflow_config",
    "get_default_claude_model",
    "get_default_gemini_model",
    "get_foreman_timeout",
    "LSEAgent",
    "strip_markdown_fences",
]

# ``__all__`` as it stood before M10 added ``LSEAgent``; none of these may be removed.
PRE_M10_EXPORTS = [
    "Thread",
    "ThreadRepository",
    "GraphState",
    "create_llm_client",
    "load_workflow_config",
    "get_default_claude_model",
    "get_default_gemini_model",
    "get_foreman_timeout",
    "strip_markdown_fences",
]

RECOVERY_SYMBOLS = ["get_recovery_config", "RecoveryConfig", "_require_workflow_int"]


# --------------------------------------------------------------------------- export surface


def test_all_lists_public_symbols_in_order() -> None:
    assert list(app.core.__all__) == EXPECTED_EXPORTS
    assert len(app.core.__all__) == len(EXPECTED_EXPORTS) == 12


def test_lse_agent_follows_get_foreman_timeout() -> None:
    exports = list(app.core.__all__)
    assert exports[exports.index("get_foreman_timeout") + 1] == "LSEAgent"


def test_no_prior_export_removed() -> None:
    assert set(PRE_M10_EXPORTS) <= set(app.core.__all__)


def test_no_pre_m20_export_removed() -> None:
    assert set(PRE_M20_EXPORTS) <= set(app.core.__all__)


def test_execution_tools_import_from_package() -> None:
    from app.core import execute_command_in_container, invoke_claude_cli
    from app.core import tools

    assert execute_command_in_container is tools.execute_command_in_container
    assert invoke_claude_cli is tools.invoke_claude_cli


def test_execution_tool_internals_are_not_exported() -> None:
    for name in ("_DEAD_OTEL_VARS", "_communicate_or_kill_group", "_REAP_TIMEOUT_SECONDS"):
        assert name not in app.core.__all__


def test_lse_agent_imports_from_package() -> None:
    from app.core import LSEAgent
    from app.core.agents.engineering import LSEAgent as engineering_lse_agent

    assert LSEAgent is engineering_lse_agent


def test_every_exported_name_resolves() -> None:
    for name in app.core.__all__:
        assert getattr(app.core, name) is not None


def test_public_symbols_import_directly() -> None:
    from app.core import (  # noqa: F401
        GraphState,
        LSEAgent,
        Thread,
        ThreadRepository,
        create_llm_client,
        get_default_claude_model,
        get_default_gemini_model,
        get_foreman_timeout,
        load_workflow_config,
        strip_markdown_fences,
    )


def test_recovery_helpers_are_not_exported() -> None:
    for name in RECOVERY_SYMBOLS:
        assert name not in app.core.__all__
        assert not hasattr(app.core, name)


def test_package_has_no_lazy_import_shim() -> None:
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


# --------------------------------------------------------------------------- factory wiring


async def _empty_stream() -> AsyncIterator[types.GenerateContentResponse]:
    for _ in ():
        yield _


async def test_factory_forwards_caller_kwargs_to_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    with patch.object(llm_factory.genai, "Client") as client_cls:
        stream_call = AsyncMock(return_value=_empty_stream())
        client_cls.return_value.aio.models.generate_content_stream = stream_call

        client = create_llm_client(
            provider="google", model="gemini-2.5-flash", temperature=0.7, timeout=30
        )
        await client.generate("system", "prompt")

    client_cls.assert_called_once()
    http_options = client_cls.call_args.kwargs["http_options"]
    assert isinstance(http_options, types.HttpOptions)
    assert http_options.timeout == 30000
    assert client_cls.call_args.kwargs["api_key"] == "test-key"

    stream_call.assert_awaited_once()
    assert stream_call.call_args.kwargs["model"] == "gemini-2.5-flash"
    config = stream_call.call_args.kwargs["config"]
    assert isinstance(config, types.GenerateContentConfig)
    assert config.temperature == 0.7


# --------------------------------------------------------------------------- thread lifecycle


async def test_conversation_state_persists_through_thread_repository() -> None:
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        assert isinstance(thread, Thread)
        for payload_field in ("messages", "conversation", "history"):
            assert payload_field not in Thread.model_fields

        state: GraphState = {"agent_name": "test_agent", "metadata": {"thread_uuid": thread.UUID}}
        assert state["metadata"]["thread_uuid"] == thread.UUID

        thread.status = "completed"
        updated = await repo.update(thread)
        assert updated.status == "completed"

        stored = await repo.read(thread.UUID)
        assert stored is not None
        assert stored.UUID == thread.UUID
        assert stored.status == "completed"
    finally:
        await repo.close()
