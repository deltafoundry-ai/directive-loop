"""Integration smoke tests and the export-surface detector for ``app.core``."""

from unittest.mock import patch

import app.core
from app.core import (
    GraphState,
    ThreadRepository,
    create_llm_client,
    get_default_gemini_model,
    llm_factory,
)

PUBLIC_API = [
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


def test_public_api_all_is_exact_ordered_and_eager():
    assert app.core.__all__ == PUBLIC_API

    for name in app.core.__all__:
        assert hasattr(app.core, name), name

    namespace = {}
    exec(f"from app.core import {', '.join(PUBLIC_API)}", namespace)
    for name in PUBLIC_API:
        assert namespace[name] is getattr(app.core, name)

    for name in ("get_recovery_config", "RecoveryConfig", "_require_workflow_int"):
        assert name not in app.core.__all__
        assert not hasattr(app.core, name)

    assert not hasattr(app.core, "__getattr__")
    assert not hasattr(app.core, "_LAZY_IMPORTS")


def test_factory_forwards_caller_kwargs_to_the_sdk_client(tmp_path, monkeypatch):
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "workflow.yaml").write_text(
        "defaults:\n  gemini_model: model-from-config\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    with patch.object(llm_factory.genai, "Client") as sdk_client:
        client = create_llm_client(
            "google", get_default_gemini_model(), temperature=0.2, timeout=30
        )

        sdk_client.assert_called_once()
        assert sdk_client.call_args.kwargs["api_key"] == "test-key"
        assert sdk_client.call_args.kwargs["http_options"].timeout == 30000
        assert client._model == "model-from-config"
        assert client._temperature == 0.2
        assert client._max_output_tokens is None

        # With nothing supplied, the factory adds no default of its own.
        bare = create_llm_client("google", get_default_gemini_model())

        assert sdk_client.call_args.kwargs["http_options"].timeout is None
        assert bare._temperature is None
        assert bare._max_output_tokens is None


async def test_conversation_state_persists_through_thread_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        state = GraphState(agent_name="agent", metadata={"thread_uuid": thread.UUID})

        created = await repo.read(state["metadata"]["thread_uuid"])
        assert created.status == "pending"

        thread.status = "completed"
        await repo.update(thread)

        stored = await repo.read(state["metadata"]["thread_uuid"])
        assert stored.UUID == thread.UUID
        assert stored.status == "completed"
        # The thread is a lifecycle record; it carries no conversation payload.
        assert set(type(stored).model_fields) == {
            "UUID",
            "status",
            "created_at",
            "updated_at",
        }
    finally:
        await repo.close()
