"""End-to-end integration smoke tests for the app.core package."""
from unittest import mock

import app.core
from app.core import GraphState, ThreadRepository, create_llm_client, llm_factory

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


def test_ordered_all_exports():
    assert app.core.__all__ == EXPECTED_EXPORTS


def test_all_names_resolve_on_package():
    for name in app.core.__all__:
        assert getattr(app.core, name) is not None


def test_internal_surfaces_not_exported():
    for name in ("get_recovery_config", "_require_workflow_int", "RecoveryConfig"):
        assert name not in app.core.__all__


def test_no_lazy_import_shim():
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


def test_factory_wiring_forwards_caller_kwargs(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "secret")
    with mock.patch.object(llm_factory.genai, "Client") as client_cls:
        client = create_llm_client("google", "gemini-x", temperature=0.3, timeout=30)
    assert isinstance(client, llm_factory.GeminiClient)
    client_cls.assert_called_once()
    kwargs = client_cls.call_args.kwargs
    assert kwargs["api_key"] == "secret"
    assert kwargs["http_options"].timeout == 30000
    assert client._model == "gemini-x"
    assert client._temperature == 0.3
    assert client._max_output_tokens is None


async def test_conversation_state_persists_through_thread_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        thread.status = "completed"
        await repo.update(thread)
        loaded = await repo.read(thread.UUID)
        assert loaded is not None
        assert loaded.UUID == thread.UUID
        assert loaded.status == "completed"

        state: GraphState = {"agent_name": "tester", "metadata": {}}
        state["metadata"]["thread_uuid"] = thread.UUID
        assert state["metadata"]["thread_uuid"] == loaded.UUID

        assert set(type(loaded).model_fields) == {"UUID", "status", "created_at", "updated_at"}
    finally:
        await repo.close()
