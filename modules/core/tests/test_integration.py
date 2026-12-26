"""End-to-end integration smoke tests for the app.core public surface."""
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


def test_all_exports_match_expected():
    assert app.core.__all__ == EXPECTED_ALL


@pytest.mark.parametrize("name", EXPECTED_ALL)
def test_every_export_resolves(name):
    assert hasattr(app.core, name)
    assert getattr(app.core, name) is not None


def test_every_name_in_all_resolves():
    for name in app.core.__all__:
        assert hasattr(app.core, name)
        assert getattr(app.core, name) is not None


@pytest.mark.parametrize("name", ["get_recovery_config", "RecoveryConfig", "_require_workflow_int"])
def test_recovery_accessors_not_exported(name):
    assert not hasattr(app.core, name)


def test_no_lazy_import_shim():
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


def test_factory_forwards_caller_kwargs_to_sdk(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    with patch.object(llm_factory.genai, "Client") as client_cls:
        client = create_llm_client("google", "gemini-test", temperature=0.2, timeout=30)
        assert client._temperature == 0.2
        http_options = client_cls.call_args.kwargs["http_options"]
        assert http_options.timeout == 30000
        assert client_cls.call_args.kwargs["api_key"] == "key"


def test_factory_adds_no_default_temperature(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "key")
    with patch.object(llm_factory.genai, "Client"):
        client = create_llm_client("google", "gemini-test", timeout=30)
        assert client._temperature is None


async def test_conversation_state_persists_through_thread_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        thread.status = "completed"
        await repo.update(thread)
        read_back = await repo.read(thread.UUID)
        assert read_back is not None
        assert read_back.UUID == thread.UUID
        assert read_back.status == "completed"

        state: GraphState = {"agent_name": "integration", "metadata": {}}
        state["metadata"]["thread_uuid"] = thread.UUID
        assert state["metadata"]["thread_uuid"] == read_back.UUID
    finally:
        await repo.close()
