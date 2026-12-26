"""Test for app.core.validate_llm (the one unit test; the operator gate covers the rest)."""
from unittest.mock import AsyncMock, MagicMock, patch

from app.core import validate_llm


def test_main_resolves_model_from_workflow_yaml(tmp_path, monkeypatch):
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "workflow.yaml").write_text(
        "defaults:\n  gemini_model: m-from-yaml\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))

    for argv in ([], ["--google-model", ""]):
        client = MagicMock()
        client.generate = AsyncMock(return_value=MagicMock(text="ok"))
        with patch("app.core.llm_factory.create_llm_client", return_value=client) as factory:
            assert validate_llm.main(argv) == 0
        factory.assert_called_once_with(provider="google", model="m-from-yaml", timeout=30)
