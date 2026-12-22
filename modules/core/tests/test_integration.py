"""Integration tests for ``app.core``: exports, factory wiring, thread lifecycle.

No test builds a real SDK client.
"""
from unittest.mock import AsyncMock, patch

from google.genai import types

import app.core
from app.core import GraphState, ThreadRepository, create_llm_client, llm_factory


def test_package_all_ordered():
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


def test_every_exported_symbol_resolves():
    for name in app.core.__all__:
        assert hasattr(app.core, name) and getattr(app.core, name) is not None


def test_recovery_accessors_are_not_exported():
    assert not hasattr(app.core, "get_recovery_config")
    assert not hasattr(app.core, "RecoveryConfig")
    assert not hasattr(app.core, "_require_workflow_int")


def test_package_has_no_lazy_import_shim():
    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


async def _empty_stream():
    return
    yield


async def test_factory_forwards_caller_kwargs_to_the_sdk(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    with patch.object(llm_factory.genai, "Client") as sdk_client:
        stream = AsyncMock(return_value=_empty_stream())
        sdk_client.return_value.aio.models.generate_content_stream = stream

        client = create_llm_client(
            provider="google", model="test-model", temperature=0.7, timeout=30
        )
        # The temperature reaches the SDK with the request, not the constructor.
        await client.generate("system", "prompt")

    sdk_client.assert_called_once()
    assert sdk_client.call_args.kwargs["api_key"] == "test-key"
    http_options = sdk_client.call_args.kwargs["http_options"]
    assert isinstance(http_options, types.HttpOptions)
    assert http_options.timeout == 30000
    assert stream.await_args.kwargs["model"] == "test-model"
    assert stream.await_args.kwargs["config"].temperature == 0.7


async def test_factory_adds_no_default_temperature_or_timeout(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    with patch.object(llm_factory.genai, "Client") as sdk_client:
        stream = AsyncMock(return_value=_empty_stream())
        sdk_client.return_value.aio.models.generate_content_stream = stream

        client = create_llm_client(provider="google", model="test-model")
        await client.generate("system", "prompt")

    assert sdk_client.call_args.kwargs["http_options"].timeout is None
    assert stream.await_args.kwargs["config"].temperature is None


async def test_conversation_state_persists_through_thread_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        assert thread.status == "pending"
        state: GraphState = {"agent_name": "tester", "metadata": {}}
        state["metadata"]["thread_uuid"] = thread.UUID

        thread.status = "completed"
        await repo.update(thread)
        stored = await repo.read(state["metadata"]["thread_uuid"])

        assert stored is not None
        assert stored.UUID == thread.UUID
        assert stored.status == "completed"
    finally:
        await repo.close()
