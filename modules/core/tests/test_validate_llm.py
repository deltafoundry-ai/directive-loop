"""The one unit test of ``app.core.validate_llm``; live calls are the gate's."""

from types import SimpleNamespace
from unittest.mock import patch

from app.core import validate_llm


def test_yaml_model_and_constructor_arguments_reach_the_factory(tmp_path, monkeypatch):
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "workflow.yaml").write_text(
        "defaults:\n  gemini_model: m-from-yaml\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))

    class FakeClient:
        async def generate(self, system, prompt):
            return SimpleNamespace(text="ok")

    # An empty override must behave like no override at all.
    for argv in ([], ["--google-model", ""]):
        with patch(
            "app.core.llm_factory.create_llm_client", return_value=FakeClient()
        ) as create:
            assert validate_llm.main(argv) == 0

        create.assert_called_once_with(
            provider="google", model="m-from-yaml", timeout=30
        )
