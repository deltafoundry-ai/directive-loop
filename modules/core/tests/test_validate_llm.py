"""The one unit test of ``validate_llm``: what reaches the client factory."""
from unittest.mock import AsyncMock, patch

from app.core import validate_llm
from app.core.llm_factory import LLMResult


def test_configured_model_and_timeout_reach_the_factory(tmp_path, monkeypatch):
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "workflow.yaml").write_text(
        "defaults:\n  gemini_model: m-from-yaml\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    answer = LLMResult(text="ok", finish_reason="STOP", output_tokens=1, reasoning_tokens=0)

    for argv in ([], ["--google-model", ""]):
        with patch("app.core.llm_factory.create_llm_client") as create:
            create.return_value.generate = AsyncMock(return_value=answer)

            assert validate_llm.main(argv) == 0

        create.assert_called_once_with(provider="google", model="m-from-yaml", timeout=30)
