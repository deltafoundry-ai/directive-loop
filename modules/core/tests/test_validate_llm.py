"""The one unit test of the Google validation script; no real client is built."""

from unittest.mock import AsyncMock, MagicMock, call

from app.core import llm_factory, validate_llm


def test_main_probes_the_yaml_model_when_no_model_is_given(tmp_path, monkeypatch):
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "workflow.yaml").write_text(
        "defaults:\n  gemini_model: m-from-yaml\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    create = MagicMock()
    create.return_value.generate = AsyncMock(
        return_value=llm_factory.LLMResult("ok", "STOP", 1, 0)
    )
    monkeypatch.setattr(llm_factory, "create_llm_client", create)

    for argv in ([], ["--google-model", ""]):
        create.reset_mock()

        assert validate_llm.main(argv) == 0
        assert create.call_args_list == [
            call(provider="google", model="m-from-yaml", timeout=30)
        ]
