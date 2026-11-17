"""End-to-end integration tests for the app.core public surface."""

from unittest.mock import patch

import app.core
from app.core import GraphState, Thread, ThreadRepository, llm_factory
from app.core.llm_factory import create_llm_client


def test_core_package_exports_all_order():
    assert app.core.__all__ == [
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
    assert len(app.core.__all__) == 12
    for name in app.core.__all__:
        assert getattr(app.core, name) is not None
    assert "get_recovery_config" not in app.core.__all__
    assert "RecoveryConfig" not in app.core.__all__
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


def test_factory_forwards_caller_kwargs_to_sdk(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    with patch.object(llm_factory.genai, "Client") as sdk:
        client = create_llm_client(
            provider="google", model="gemini-test", timeout=30, temperature=0.7
        )
    sdk.assert_called_once()
    assert sdk.call_args.kwargs["api_key"] == "test-key"
    assert sdk.call_args.kwargs["http_options"].timeout == 30000
    assert client._temperature == 0.7
    assert client._model == "gemini-test"


def test_factory_adds_no_defaults_when_caller_omits(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    with patch.object(llm_factory.genai, "Client") as sdk:
        client = create_llm_client(provider="google", model="gemini-test")
    assert sdk.call_args.kwargs["http_options"].timeout is None
    assert client._temperature is None


async def test_conversation_state_persists_through_thread_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        state = GraphState(agent_name="integration", metadata={})
        state["metadata"]["thread_uuid"] = thread.UUID
        created_updated_at = thread.updated_at

        thread.status = "completed"
        await repo.update(thread)
        persisted = await repo.read(thread.UUID)

        assert persisted is not None
        assert persisted.status == "completed"
        assert persisted.updated_at > created_updated_at
        assert state["metadata"]["thread_uuid"] == persisted.UUID
        assert "messages" not in Thread.model_fields
        assert set(Thread.model_fields) == {"UUID", "status", "created_at", "updated_at"}
    finally:
        await repo.close()
