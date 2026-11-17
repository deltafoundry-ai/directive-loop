import logging
import sys

import pytest
import yaml

from app.core import config_loader
from app.core.config_loader import (
    CLAUDE_EFFORT_LEVELS,
    RecoveryConfig,
    get_default_claude_effort,
    get_default_claude_model,
    get_default_gemini_model,
    get_foreman_timeout,
    get_recovery_config,
    load_workflow_config,
)

RECOVERY_KEYS = [
    "api_retry_max",
    "api_retry_base_delay_seconds",
    "usage_limit_wait_cap_minutes",
]


@pytest.fixture
def blueprints(tmp_path, monkeypatch):
    """Point DELTA_BLUEPRINTS_DIR at tmp_path; return a writer for workflow.yaml."""
    personas = tmp_path / "personas"
    personas.mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))

    def write(text: str):
        (personas / "workflow.yaml").write_text(text, encoding="utf-8")

    return write


def test_model_accessors_ignore_env_vars(blueprints, monkeypatch):
    monkeypatch.setenv("DELTA_DEFAULT_MODEL", "env-claude")
    monkeypatch.setenv("DELTA_CLAUDE_MODEL", "env-claude-2")
    monkeypatch.setenv("DELTA_GEMINI_MODEL", "env-gemini")
    blueprints("defaults:\n  claude_model: yaml-claude\n  gemini_model: yaml-gemini\n")
    assert get_default_claude_model() == "yaml-claude"
    assert get_default_gemini_model() == "yaml-gemini"

    blueprints("defaults:\n  foreman_timeout: 900\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_accessors_raise_when_no_workflow_file(blueprints):
    # blueprints fixture creates an empty personas/ dir and no workflow.yaml
    assert load_workflow_config() == {}
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


def test_get_default_claude_effort_no_defaults(blueprints):
    blueprints("defaults:\n")
    assert get_default_claude_effort() is None


def test_module_has_no_yaml_attribute():
    assert not hasattr(config_loader, "yaml")


def test_import_error_returns_empty_dict(blueprints, monkeypatch):
    blueprints("defaults:\n  claude_model: x\n")
    monkeypatch.setitem(sys.modules, "yaml", None)  # `import yaml` raises ImportError
    assert load_workflow_config() == {}


def test_non_mapping_logs_warning(blueprints, tmp_path, caplog):
    blueprints("- a\n- b\n")
    path = tmp_path / "personas" / "workflow.yaml"
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert [r.getMessage() for r in caplog.records] == [
        f"workflow.yaml at {path} parsed to list, not a mapping; treating it as empty."
    ]
    assert caplog.records[0].levelno == logging.WARNING
    assert caplog.records[0].name == "app.core.config_loader"


def test_scalar_non_mapping_logs_type_name(blueprints, caplog):
    blueprints("just a string\n")
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert "parsed to str, not a mapping" in caplog.text


@pytest.mark.parametrize("text", ["", "# only a comment\n", "null\n"])
def test_empty_and_null_files_are_empty_without_warning(blueprints, caplog, text):
    blueprints(text)
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


def test_yaml_error_propagates(blueprints):
    blueprints("defaults: {a: 1\nbroken")
    with pytest.raises(yaml.YAMLError):
        load_workflow_config()
    with pytest.raises(yaml.YAMLError):
        get_default_claude_model()


def test_unset_blueprints_dir_is_silent(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


def test_unset_blueprints_dir_reads_project_root_blueprints(tmp_path, monkeypatch):
    (tmp_path / "blueprints" / "personas").mkdir(parents=True)
    (tmp_path / "blueprints" / "personas" / "workflow.yaml").write_text(
        "defaults:\n  claude_model: from-root\n", encoding="utf-8"
    )
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    assert get_default_claude_model() == "from-root"


def test_no_second_candidate_path_from_cwd(blueprints, tmp_path, monkeypatch):
    other = tmp_path / "cwd"
    (other / "blueprints" / "personas").mkdir(parents=True)
    (other / "blueprints" / "personas" / "workflow.yaml").write_text(
        "defaults:\n  claude_model: decoy\n", encoding="utf-8"
    )
    monkeypatch.chdir(other)
    assert load_workflow_config() == {}


def test_empty_string_rejected(blueprints):
    blueprints('defaults:\n  claude_model: ""\n  gemini_model: ""\n')
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_null_value_rejected(blueprints):
    blueprints("defaults:\n  gemini_model: null\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_empty_defaults_mapping(blueprints):
    blueprints("defaults:\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_non_mapping_file_surfaces_value_error(blueprints):
    blueprints("- a\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()


def test_claude_effort_levels():
    assert CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")


def test_claude_effort_unset_variants(blueprints):
    blueprints("defaults:\n  claude_model: x\n")
    assert get_default_claude_effort() is None
    blueprints("defaults:\n  claude_effort: null\n")
    assert get_default_claude_effort() is None
    blueprints('defaults:\n  claude_effort: ""\n')
    assert get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_claude_effort_valid_levels(blueprints, level):
    blueprints(f"defaults:\n  claude_effort: {level}\n")
    assert get_default_claude_effort() == level


def test_claude_effort_invalid_level(blueprints):
    blueprints("defaults:\n  claude_effort: extreme\n")
    with pytest.raises(ValueError, match="defaults.claude_effort") as exc:
        get_default_claude_effort()
    assert str(exc.value) == (
        f"Invalid defaults.claude_effort 'extreme'. Allowed levels: {CLAUDE_EFFORT_LEVELS}"
    )


@pytest.mark.parametrize("value", ["900", 900])
def test_foreman_timeout_success(blueprints, caplog, value):
    blueprints(f"defaults:\n  foreman_timeout: {value!r}\n".replace("'", '"'))
    with caplog.at_level(logging.DEBUG):
        assert get_foreman_timeout() == 900
    assert caplog.records == []


def test_foreman_timeout_numeric_strings(blueprints):
    blueprints('defaults:\n  foreman_timeout: "600"\n')
    assert get_foreman_timeout() == 600
    blueprints('defaults:\n  foreman_timeout: "1200"\n')
    assert get_foreman_timeout() == 1200


@pytest.mark.parametrize(
    "literal", ["", '""', "null", "true", "false", '"not-a-number"', "[1, 2]"]
)
def test_foreman_timeout_invalid(blueprints, literal):
    blueprints(f"defaults:\n  foreman_timeout: {literal}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


def test_foreman_timeout_missing(blueprints):
    blueprints("defaults:\n  claude_model: x\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


def test_foreman_timeout_does_not_delegate_to_require_workflow_int(blueprints, monkeypatch):
    def boom(key):
        raise AssertionError("delegated")

    monkeypatch.setattr(config_loader, "_require_workflow_int", boom)
    blueprints("defaults:\n  foreman_timeout: 5\n")
    assert get_foreman_timeout() == 5


def test_recovery_config_values(blueprints):
    blueprints(
        "defaults:\n  api_retry_max: 3\n  api_retry_base_delay_seconds: 10\n"
        '  usage_limit_wait_cap_minutes: "60"\n'
    )
    cfg = get_recovery_config()
    assert isinstance(cfg, RecoveryConfig)
    assert isinstance(cfg, tuple)
    assert RecoveryConfig._fields == tuple(RECOVERY_KEYS)
    assert cfg.api_retry_max == 3
    assert cfg.api_retry_base_delay_seconds == 10
    assert cfg.usage_limit_wait_cap_minutes == 60


def test_recovery_config_matches_shipped_workflow_yaml(monkeypatch):
    from pathlib import Path

    # Shipped file: the repo's blueprints/ is mounted at /app/blueprints in the container.
    candidates = [Path("/app/blueprints"), Path(__file__).resolve().parents[3] / "blueprints"]
    root = next((c for c in candidates if (c / "personas" / "workflow.yaml").is_file()), None)
    if root is None:
        pytest.skip("shipped blueprints/personas/workflow.yaml not reachable")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(root))
    shipped = yaml.safe_load((root / "personas" / "workflow.yaml").read_text(encoding="utf-8"))
    cfg = get_recovery_config()
    for key in RECOVERY_KEYS:
        assert getattr(cfg, key) == shipped["defaults"][key]
    assert get_foreman_timeout() == int(shipped["defaults"]["foreman_timeout"])
    assert get_default_claude_model() == shipped["defaults"]["claude_model"]


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize(
    "literal", [None, '""', "null", "true", "false", '"abc"', "[1, 2]"]
)
def test_recovery_config_invalid_values(blueprints, key, literal):
    lines = {k: f"  {k}: 1" for k in RECOVERY_KEYS}
    if literal is None:
        del lines[key]
    else:
        lines[key] = f"  {key}: {literal}"
    blueprints("defaults:\n" + "\n".join(lines.values()) + "\n")
    with pytest.raises(ValueError, match=key) as exc:
        get_recovery_config()
    assert f"defaults.{key}" in str(exc.value)


def test_recovery_symbols_not_exported():
    exported = getattr(config_loader, "__all__", [])
    assert "RecoveryConfig" not in exported
    assert "get_recovery_config" not in exported
