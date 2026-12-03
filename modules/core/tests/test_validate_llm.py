from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import validate_llm


@pytest.mark.parametrize("argv", [[], ["--google-model", ""]])
def test_model_from_workflow_yaml_and_constructor_args(tmp_path, monkeypatch, argv):
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "workflow.yaml").write_text(
        "defaults:\n  gemini_model: m-from-yaml\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))

    client = MagicMock()
    client.generate = AsyncMock(return_value=SimpleNamespace(text="ok"))
    with patch("app.core.llm_factory.create_llm_client", return_value=client) as factory:
        assert validate_llm.main(argv) == 0

    factory.assert_called_once_with(provider="google", model="m-from-yaml", timeout=30)
