import logging
import sys
from collections import namedtuple

import pytest
import yaml

from app.core import config_loader, utils

MODEL_ENV_VARS = ("DELTA_DEFAULT_MODEL", "DELTA_GEMINI_MODEL", "DELTA_CLAUDE_MODEL")
RECOVERY_KEYS = (
    "api_retry_max",
    "api_retry_base_delay_seconds",
    "usage_limit_wait_cap_minutes",
)
NON_MAPPING_WARNING = "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."


@pytest.fixture
def bp(tmp_path, monkeypatch):
    """Blueprints dir with an empty personas/ directory, wired via the env var."""
    (tmp_path / "personas").mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    return tmp_path


def write_yaml(bp, text):
    (bp / "personas" / "workflow.yaml").write_text(text, encoding="utf-8")


def test_resolve_blueprints_dir_is_single_sourced():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_module_has_no_yaml_attribute():
    assert not hasattr(config_loader, "yaml")


def test_whole_mapping_preserved_without_log(bp, caplog):
    write_yaml(bp, "defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")
    with caplog.at_level(logging.DEBUG):
        result = config_loader.load_workflow_config()
    assert result == {"defaults": {"claude_model": "abc", "foreman_timeout": 5}, "other": 1}
    assert caplog.records == []


def test_import_error_returns_empty(bp, monkeypatch):
    write_yaml(bp, "defaults:\n  claude_model: abc\n")
    monkeypatch.setitem(sys.modules, "yaml", None)  # `import yaml` raises ImportError
    assert config_loader.load_workflow_config() == {}


def test_accessors_raise_when_no_workflow_file(bp):
    assert not (bp / "personas" / "workflow.yaml").exists()
    assert config_loader.load_workflow_config() == {}
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


def test_single_path_ignores_cwd_blueprints(bp, tmp_path_factory, monkeypatch):
    cwd = tmp_path_factory.mktemp("cwd")
    (cwd / "blueprints" / "personas").mkdir(parents=True)
    (cwd / "blueprints" / "personas" / "workflow.yaml").write_text(
        "defaults:\n  claude_model: wrong\n", encoding="utf-8"
    )
    monkeypatch.chdir(cwd)
    assert config_loader.load_workflow_config() == {}


def test_env_var_absence_is_silent(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_yaml_error_propagates(bp):
    write_yaml(bp, "defaults: {a: 1\nbroken")
    with pytest.raises(yaml.YAMLError):
        config_loader.load_workflow_config()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_default_claude_model()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_default_gemini_model()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_default_claude_effort()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_foreman_timeout()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_recovery_config()


@pytest.mark.parametrize("text,type_name", [("- a\n- b\n", "list"), ("just a string\n", "str"), ("42\n", "int")])
def test_non_mapping_logs_exact_warning(bp, caplog, text, type_name):
    write_yaml(bp, text)
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.WARNING
    assert record.name == "app.core.config_loader"
    assert record.msg == NON_MAPPING_WARNING
    assert record.args == (bp / "personas" / "workflow.yaml", type_name)
    assert record.getMessage() == (
        f"workflow.yaml at {bp / 'personas' / 'workflow.yaml'} parsed to {type_name}, "
        "not a mapping; treating it as empty."
    )


@pytest.mark.parametrize("text", ["", "\n", "# only a comment\n", "null\n"])
def test_empty_and_none_file_no_warning(bp, caplog, text):
    write_yaml(bp, text)
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_non_mapping_file_makes_accessors_raise_value_error(bp):
    write_yaml(bp, "- a\n- b\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()


def test_model_accessors_ignore_env_vars(bp, monkeypatch):
    for name in MODEL_ENV_VARS:
        monkeypatch.setenv(name, "from-env")
    write_yaml(bp, "defaults:\n  claude_model: yaml-claude\n  gemini_model: yaml-gemini\n")
    assert config_loader.get_default_claude_model() == "yaml-claude"
    assert config_loader.get_default_gemini_model() == "yaml-gemini"
    write_yaml(bp, "defaults:\n  other: 1\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_empty_string_models_raise(bp):
    write_yaml(bp, 'defaults:\n  claude_model: ""\n  gemini_model: ""\n')
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_null_gemini_model_raises(bp):
    write_yaml(bp, "defaults:\n  gemini_model: null\n")
    assert config_loader.load_workflow_config() == {"defaults": {"gemini_model": None}}
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_defaults_with_no_value_raises(bp):
    write_yaml(bp, "defaults:\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_missing_key_error_message_is_exact(bp):
    write_yaml(bp, "defaults:\n  other: 1\n")
    with pytest.raises(ValueError) as exc:
        config_loader.get_default_gemini_model()
    assert str(exc.value) == (
        "workflow.yaml is missing required key 'defaults.gemini_model'. "
        "Edit blueprints/personas/workflow.yaml to set 'defaults.gemini_model'."
    )


def test_model_names_not_validated(bp):
    write_yaml(bp, "defaults:\n  claude_model: not-a-real-model\n  gemini_model: 123\n")
    assert config_loader.get_default_claude_model() == "not-a-real-model"
    assert config_loader.get_default_gemini_model() == 123


# --- claude effort ---

def test_effort_absent_returns_none(bp):
    write_yaml(bp, "defaults:\n  claude_model: abc\n")
    assert config_loader.get_default_claude_effort() is None


def test_get_default_claude_effort_no_defaults(bp):
    write_yaml(bp, "defaults:\n")
    assert config_loader.get_default_claude_effort() is None


def test_effort_no_file_and_empty_values(bp):
    assert config_loader.get_default_claude_effort() is None
    write_yaml(bp, 'defaults:\n  claude_effort: ""\n')
    assert config_loader.get_default_claude_effort() is None
    write_yaml(bp, "defaults:\n  claude_effort: null\n")
    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_effort_valid_levels(bp, level):
    write_yaml(bp, f"defaults:\n  claude_effort: {level}\n")
    assert config_loader.get_default_claude_effort() == level


def test_effort_levels_constant():
    assert config_loader.CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")


def test_effort_invalid_level_raises(bp):
    write_yaml(bp, "defaults:\n  claude_effort: extreme\n")
    with pytest.raises(ValueError, match="defaults.claude_effort") as exc:
        config_loader.get_default_claude_effort()
    assert str(exc.value) == (
        f"Invalid defaults.claude_effort 'extreme'. Allowed levels: {config_loader.CLAUDE_EFFORT_LEVELS}"
    )


# --- foreman timeout ---

def test_foreman_timeout_missing_and_empty_raise(bp):
    write_yaml(bp, "defaults:\n  claude_model: abc\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()
    write_yaml(bp, 'defaults:\n  foreman_timeout: ""\n')
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


@pytest.mark.parametrize("raw,expected", [('"600"', 600), ("900", 900), ('"1200"', 1200)])
def test_foreman_timeout_coerces(bp, caplog, raw, expected):
    write_yaml(bp, f"defaults:\n  foreman_timeout: {raw}\n")
    with caplog.at_level(logging.DEBUG):
        result = config_loader.get_foreman_timeout()
    assert result == expected and type(result) is int
    assert caplog.records == []


@pytest.mark.parametrize("raw", ["true", "false"])
def test_foreman_timeout_bool_raises(bp, raw):
    write_yaml(bp, f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="foreman_timeout"):
        config_loader.get_foreman_timeout()


@pytest.mark.parametrize("raw", ["not-a-number", "null", "[1, 2]"])
def test_foreman_timeout_malformed_raises(bp, raw):
    write_yaml(bp, f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="foreman_timeout"):
        config_loader.get_foreman_timeout()


# --- recovery config ---

def _recovery_yaml(**overrides):
    values = {"api_retry_max": "3", "api_retry_base_delay_seconds": '"5"', "usage_limit_wait_cap_minutes": "60"}
    values.update(overrides)
    lines = ["defaults:"]
    lines += [f"  {k}: {v}" for k, v in values.items() if v is not _MISSING]
    return "\n".join(lines) + "\n"


_MISSING = object()


def test_recovery_config_values(bp):
    write_yaml(bp, _recovery_yaml())
    rc = config_loader.get_recovery_config()
    assert isinstance(rc, config_loader.RecoveryConfig)
    assert isinstance(rc, tuple) and not isinstance(rc, dict)
    assert rc._fields == RECOVERY_KEYS
    assert rc.api_retry_max == 3
    assert rc.api_retry_base_delay_seconds == 5
    assert rc.usage_limit_wait_cap_minutes == 60


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize(
    "raw",
    ['""', "null", "true", "false", "abc", "[1, 2]", _MISSING],
    ids=["empty", "none", "true", "false", "abc", "list", "missing"],
)
def test_recovery_config_invalid_raises(bp, key, raw):
    write_yaml(bp, _recovery_yaml(**{key: raw}))
    with pytest.raises(ValueError, match=key):
        config_loader.get_recovery_config()


def test_recovery_config_not_exported_from_package():
    import app.core as core

    assert "RecoveryConfig" not in getattr(core, "__all__", ())
    assert "get_recovery_config" not in getattr(core, "__all__", ())
