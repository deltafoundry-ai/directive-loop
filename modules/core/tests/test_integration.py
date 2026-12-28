"""Integration scenarios: the export surface, factory wiring and thread lifecycle."""

from unittest.mock import patch

import pytest

import app.core
from app.core import (
    GraphState,
    Thread,
    ThreadRepository,
    config_loader,
    create_llm_client,
    llm_factory,
    persistence,
    state,
    tools,
    utils,
)
from app.core.agents import engineering

# Each public symbol and the module that defines it, in `__all__` order.
EXPORT_SOURCES = {
    "Thread": persistence,
    "ThreadRepository": persistence,
    "GraphState": state,
    "create_llm_client": llm_factory,
    "load_workflow_config": config_loader,
    "get_default_claude_model": config_loader,
    "get_default_gemini_model": config_loader,
    "get_foreman_timeout": config_loader,
    "LSEAgent": engineering,
    "strip_markdown_fences": utils,
    "execute_command_in_container": tools,
    "invoke_claude_cli": tools,
}


def test_public_all_is_the_ordered_export_list():
    assert len(app.core.__all__) == 12
    assert app.core.__all__ == list(EXPORT_SOURCES)


def test_no_prior_export_was_removed():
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


def test_every_exported_symbol_resolves_eagerly_to_its_definition():
    for name in app.core.__all__:
        namespace: dict = {}
        exec(f"from app.core import {name}", namespace)

        # Bound in the package namespace at import time, not produced on access.
        assert name in vars(app.core)
        assert namespace[name] is getattr(EXPORT_SOURCES[name], name)


@pytest.mark.parametrize(
    "name", ["get_recovery_config", "_require_workflow_int", "RecoveryConfig"]
)
def test_recovery_symbols_stay_internal_to_config_loader(name):
    assert hasattr(config_loader, name)
    assert name not in app.core.__all__
    assert not hasattr(app.core, name)


def test_package_has_no_lazy_import_shim():
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


def test_factory_forwards_caller_kwargs_to_the_sdk_client(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    with patch.object(llm_factory.genai, "Client") as sdk_client:
        client = create_llm_client(
            provider="google", model="gemini-2.5-pro", temperature=0.2, timeout=30
        )

    sdk_client.assert_called_once()
    assert sdk_client.call_args.kwargs["api_key"] == "test-key"
    # The SDK counts milliseconds.
    assert sdk_client.call_args.kwargs["http_options"].timeout == 30000
    assert client._model == "gemini-2.5-pro"
    assert client._temperature == 0.2
    assert client._max_output_tokens is None


async def test_conversation_state_persists_through_thread_repository():
    # The record holds bookkeeping only; the conversation stays in GraphState.
    assert set(Thread.model_fields) == {"UUID", "status", "created_at", "updated_at"}

    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        graph_state: GraphState = {"agent_name": "tester", "metadata": {}}
        graph_state["metadata"]["thread_uuid"] = thread.UUID
        linked_uuid = graph_state["metadata"]["thread_uuid"]
        assert (await repo.read(linked_uuid)).status == "pending"

        thread.status = "completed"
        await repo.update(thread)

        stored = await repo.read(linked_uuid)
        assert stored.UUID == thread.UUID
        assert stored.status == "completed"
    finally:
        await repo.close()
