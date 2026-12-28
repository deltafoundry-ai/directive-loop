from unittest.mock import MagicMock, patch

from app.core import validate_llm


def test_model_resolved_from_workflow_yaml(tmp_path, monkeypatch):
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "workflow.yaml").write_text(
        "defaults:\n  gemini_model: m-from-yaml\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))

    async def fake_generate(system, prompt):
        return MagicMock(text="ok")

    for argv in ([], ["--google-model", ""]):
        client = MagicMock()
        client.generate = fake_generate
        with patch(
            "app.core.llm_factory.create_llm_client", return_value=client
        ) as create:
            assert validate_llm.main(argv) == 0
        create.assert_called_once_with(provider="google", model="m-from-yaml", timeout=30)
