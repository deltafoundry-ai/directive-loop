import importlib
from unittest.mock import patch

import pytest

import app.core
from app.core import (
    GraphState,
    Thread,
    ThreadRepository,
    create_llm_client,
    get_default_claude_model,
    get_default_gemini_model,
    get_foreman_timeout,
    LSEAgent,
    llm_factory,
    load_workflow_config,
    strip_markdown_fences,
    execute_command_in_container,
    invoke_claude_cli,
)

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

ORIGINS = {
    "Thread": "persistence",
    "ThreadRepository": "persistence",
    "GraphState": "state",
    "create_llm_client": "llm_factory",
    "load_workflow_config": "config_loader",
    "get_default_claude_model": "config_loader",
    "get_default_gemini_model": "config_loader",
    "get_foreman_timeout": "config_loader",
    "LSEAgent": "agents.engineering",
    "strip_markdown_fences": "utils",
    "execute_command_in_container": "tools",
    "invoke_claude_cli": "tools",
}


def test_package_exports_all_list():
    assert app.core.__all__ == EXPECTED_ALL


@pytest.mark.parametrize("name", EXPECTED_ALL)
def test_exported_symbol_matches_origin_submodule(name):
    exported = getattr(app.core, name)
    assert exported is not None
    origin = importlib.import_module(f"app.core.{ORIGINS[name]}")
    assert exported is getattr(origin, name)


def test_public_symbols_importable_from_package_root():
    assert all(
        s is not None
        for s in (
            Thread,
            ThreadRepository,
            GraphState,
            create_llm_client,
            load_workflow_config,
            get_default_claude_model,
            get_default_gemini_model,
            get_foreman_timeout,
            LSEAgent,
            strip_markdown_fences,
            execute_command_in_container,
            invoke_claude_cli,
        )
    )


def test_missing_export_raises_import_error():
    with pytest.raises(ImportError):
        exec("from app.core import no_such_symbol_xyz")


def test_recovery_symbols_not_exported():
    for name in ("get_recovery_config", "RecoveryConfig"):
        assert name not in app.core.__all__
        assert not hasattr(app.core, name)
    config_loader = importlib.import_module("app.core.config_loader")
    assert callable(config_loader.get_recovery_config)


def test_no_lazy_shims():
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


def test_factory_wiring_forwards_caller_kwargs(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    with patch.object(llm_factory.genai, "Client") as client_cls:
        client = create_llm_client(
            provider="google", model="gemini-2.5-flash", temperature=0.7, timeout=30
        )
    assert isinstance(client, llm_factory.GeminiClient)
    assert client._client is client_cls.return_value
    _, kwargs = client_cls.call_args
    assert kwargs["api_key"] == "test-key"
    assert kwargs["http_options"].timeout == 30000
    assert client._temperature == 0.7
    assert client._model == "gemini-2.5-flash"


async def test_conversation_state_persists_through_thread_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        assert thread.status == "pending"

        thread.status = "completed"
        updated_thread = await repo.update(thread)
        assert updated_thread.status == "completed"

        read_thread = await repo.read(thread.UUID)
        assert read_thread is not None
        assert read_thread.status == "completed"

        state: GraphState = {"agent_name": "lead_systems_engineer", "metadata": {}}
        state["metadata"]["thread_uuid"] = thread.UUID
        assert state["metadata"]["thread_uuid"] == thread.UUID
    finally:
        await repo.close()


def test_lse_agent_follows_get_foreman_timeout_in_all():
    names = app.core.__all__
    assert names[names.index("get_foreman_timeout") + 1] == "LSEAgent"


def test_no_prior_export_removed():
    prior = {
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
    }
    assert prior <= set(app.core.__all__)
