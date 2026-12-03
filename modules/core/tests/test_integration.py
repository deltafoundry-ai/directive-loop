from unittest.mock import patch

import pytest

import app.core
from app.core import GraphState, ThreadRepository, create_llm_client, llm_factory

EXPECTED_ALL = [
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


def test_public_exports_match_ordered_all():
    assert app.core.__all__ == EXPECTED_ALL


def test_every_exported_name_resolves():
    for name in app.core.__all__:
        assert getattr(app.core, name) is not None, name


def test_public_symbols_importable_via_from_import():
    from app.core import (  # noqa: F401
        GraphState,
        Thread,
        ThreadRepository,
        create_llm_client,
        get_default_claude_model,
        get_default_gemini_model,
        get_foreman_timeout,
        load_workflow_config,
        strip_markdown_fences,
    )


def test_recovery_accessors_not_exported():
    for name in ("get_recovery_config", "_require_workflow_int", "RecoveryConfig"):
        assert name not in app.core.__all__
        assert not hasattr(app.core, name)


def test_no_lazy_import_shim():
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


def test_factory_wiring_forwards_caller_kwargs(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    with patch.object(llm_factory.genai, "Client") as client_cls:
        client = create_llm_client(
            provider="google", model="gemini-2.5-flash", timeout=30, temperature=0.7
        )
    assert client._temperature == 0.7
    assert client._model == "gemini-2.5-flash"
    client_cls.assert_called_once()
    kwargs = client_cls.call_args.kwargs
    assert kwargs["api_key"] == "test-key"
    assert kwargs["http_options"].timeout == 30000


async def test_conversation_state_persists_through_thread_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        assert thread.status == "pending"

        thread.status = "completed"
        await repo.update(thread)

        state: GraphState = {"agent_name": "tester", "metadata": {}}
        state["metadata"]["thread_uuid"] = thread.UUID

        read_back = await repo.read(state["metadata"]["thread_uuid"])
        assert read_back is not None
        assert read_back.UUID == thread.UUID
        assert read_back.status == "completed"
    finally:
        await repo.close()
    assert repo._connection is None
