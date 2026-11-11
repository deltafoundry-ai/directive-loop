from unittest.mock import patch

import app.core
from app.core import GraphState, Thread, ThreadRepository, create_llm_client, llm_factory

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

PRE_M20_ALL = EXPECTED_ALL[:-2]


def test_all_is_ordered_exact_list():
    assert app.core.__all__ == EXPECTED_ALL
    assert len(app.core.__all__) == 12


def test_no_prior_export_removed():
    for name in PRE_M20_ALL:
        assert name in app.core.__all__, name


def test_execution_tools_importable_from_core():
    from app.core import execute_command_in_container, invoke_claude_cli

    assert callable(execute_command_in_container)
    assert callable(invoke_claude_cli)


def test_every_exported_name_resolves():
    for name in app.core.__all__:
        assert hasattr(app.core, name), name
        assert getattr(app.core, name) is not None


def test_no_lazy_shim():
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


def test_internal_and_recovery_helpers_not_exported():
    assert hasattr(app.core, "get_recovery_config") is False
    assert hasattr(app.core, "RecoveryConfig") is False
    assert hasattr(app.core, "_require_workflow_key") is False
    assert hasattr(app.core, "_require_workflow_int") is False
    for name in ("get_recovery_config", "RecoveryConfig"):
        assert name not in app.core.__all__


def test_factory_wiring_forwards_caller_kwargs_to_sdk(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    with patch.object(llm_factory.genai, "Client") as sdk_client:
        client = create_llm_client(
            provider="google", model="gemini-2.5-pro", temperature=0.7, timeout=30
        )
    sdk_client.assert_called_once()
    kwargs = sdk_client.call_args.kwargs
    assert kwargs["api_key"] == "test-key"
    assert kwargs["http_options"].timeout == 30000
    assert client._temperature == 0.7
    assert client._model == "gemini-2.5-pro"
    assert client._client is sdk_client.return_value


async def test_conversation_state_persists_through_thread_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        state: GraphState = {"agent_name": "integration", "metadata": {}}
        state["metadata"]["thread_uuid"] = thread.UUID

        thread.status = "completed"
        updated = await repo.update(thread)
        assert updated.status == "completed"

        read = await repo.read(state["metadata"]["thread_uuid"])
        assert isinstance(read, Thread)
        assert read.UUID == thread.UUID
        assert read.status == "completed"
    finally:
        await repo.close()
