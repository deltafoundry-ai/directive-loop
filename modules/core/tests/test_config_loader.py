import logging
import sys

import pytest
import yaml

from app.core import config_loader, utils

RECOVERY_KEYS = ("api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes")
ENV_VARS = ("DELTA_DEFAULT_MODEL", "DELTA_GEMINI_MODEL", "DELTA_CLAUDE_MODEL")


@pytest.fixture
def write_workflow(tmp_path, monkeypatch):
    """Return a writer that places workflow.yaml under a tmp blueprints dir and points the env at it."""
    personas = tmp_path / "personas"
    personas.mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))

    def _write(text: str):
        (personas / "workflow.yaml").write_text(text, encoding="utf-8")

    return _write


def _recovery_yaml(**overrides) -> str:
    values = {"api_retry_max": "3", "api_retry_base_delay_seconds": "10", "usage_limit_wait_cap_minutes": "60"}
    values.update(overrides)
    lines = [f"  {k}: {v}" for k, v in values.items() if v is not None]
    return "defaults:\n" + "\n".join(lines) + "\n"


# --- Single source, lazy import, path rules ---------------------------------------------------


def test_resolve_blueprints_dir_is_single_source():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_module_has_no_yaml_attribute():
    assert not hasattr(config_loader, "yaml")


def test_yaml_import_error_returns_empty(write_workflow, monkeypatch):
    write_workflow("defaults:\n  claude_model: abc\n")
    assert config_loader.load_workflow_config() == {"defaults": {"claude_model": "abc"}}
    monkeypatch.setitem(sys.modules, "yaml", None)  # makes `import yaml` raise ImportError
    assert config_loader.load_workflow_config() == {}


def test_accessors_raise_when_no_workflow_file(tmp_path, monkeypatch):
    (tmp_path / "personas").mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    assert config_loader.load_workflow_config() == {}
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()
    with pytest.raises(ValueError, match="defaults.api_retry_max"):
        config_loader.get_recovery_config()
    assert config_loader.get_default_claude_effort() is None


def test_unset_blueprints_env_is_silent(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_unset_blueprints_env_reads_project_root_blueprints(tmp_path, monkeypatch):
    (tmp_path / "blueprints" / "personas").mkdir(parents=True)
    (tmp_path / "blueprints" / "personas" / "workflow.yaml").write_text("defaults:\n  claude_model: abc\n")
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    assert config_loader.get_default_claude_model() == "abc"


# --- load_workflow_config return invariant ----------------------------------------------------


def test_empty_file_returns_empty_without_warning(write_workflow, caplog):
    write_workflow("")
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_comment_only_file_returns_empty_without_warning(write_workflow, caplog):
    write_workflow("# nothing here\n")
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_malformed_yaml_propagates(write_workflow):
    write_workflow("defaults: {a: 1\nbroken")
    with pytest.raises(yaml.YAMLError):
        config_loader.load_workflow_config()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_default_claude_model()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_default_claude_effort()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_foreman_timeout()
    with pytest.raises(yaml.YAMLError):
        config_loader.get_recovery_config()


def test_whole_mapping_returned_without_log(write_workflow, caplog):
    write_workflow("defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")
    with caplog.at_level(logging.DEBUG):
        result = config_loader.load_workflow_config()
    assert result == {"defaults": {"claude_model": "abc", "foreman_timeout": 5}, "other": 1}
    assert caplog.records == []


@pytest.mark.parametrize("text,type_name", [("- item\n", "list"), ("just a scalar\n", "str"), ("42\n", "int")])
def test_non_mapping_warns_and_returns_empty(write_workflow, tmp_path, caplog, text, type_name):
    write_workflow(text)
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "app.core.config_loader"
    assert record.levelno == logging.WARNING
    assert record.msg == "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."
    assert record.args == (str(tmp_path / "personas" / "workflow.yaml"), type_name)
    assert record.getMessage() == (
        f"workflow.yaml at {tmp_path / 'personas' / 'workflow.yaml'} parsed to {type_name}, "
        "not a mapping; treating it as empty."
    )


def test_non_mapping_accessor_raises_value_error_not_attribute_error(write_workflow):
    write_workflow("- item\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()


# --- Model accessors --------------------------------------------------------------------------


def test_model_accessors_return_values(write_workflow):
    write_workflow("defaults:\n  claude_model: c-model\n  gemini_model: g-model\n")
    assert config_loader.get_default_claude_model() == "c-model"
    assert config_loader.get_default_gemini_model() == "g-model"


def test_model_accessors_ignore_env_vars(write_workflow, monkeypatch):
    for name in ENV_VARS:
        monkeypatch.setenv(name, "env-model")
    write_workflow("defaults:\n  claude_model: c-model\n  gemini_model: g-model\n")
    assert config_loader.get_default_claude_model() == "c-model"
    assert config_loader.get_default_gemini_model() == "g-model"

    write_workflow("defaults:\n  foreman_timeout: 5\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_empty_string_models_raise(write_workflow):
    write_workflow('defaults:\n  claude_model: ""\n  gemini_model: ""\n')
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_null_model_raises(write_workflow):
    write_workflow("defaults:\n  gemini_model: null\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_bare_defaults_key_raises(write_workflow):
    write_workflow("defaults:\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


# --- Claude effort ----------------------------------------------------------------------------


def test_get_default_claude_effort_no_defaults(write_workflow):
    write_workflow("defaults:\n")
    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("text", ["defaults:\n  claude_model: abc\n", "defaults:\n  claude_effort: null\n", 'defaults:\n  claude_effort: ""\n'])
def test_get_default_claude_effort_unset_none_or_empty(write_workflow, text):
    write_workflow(text)
    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_get_default_claude_effort_valid_levels(write_workflow, level):
    write_workflow(f"defaults:\n  claude_effort: {level}\n")
    assert config_loader.get_default_claude_effort() == level


def test_get_default_claude_effort_unknown_level_raises(write_workflow):
    write_workflow("defaults:\n  claude_effort: extreme\n")
    with pytest.raises(ValueError, match="defaults.claude_effort") as excinfo:
        config_loader.get_default_claude_effort()
    assert str(excinfo.value) == (
        f"Invalid defaults.claude_effort 'extreme'. Allowed levels: {config_loader.CLAUDE_EFFORT_LEVELS}"
    )
    assert config_loader.CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")


# --- Foreman timeout --------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["defaults:\n  claude_model: abc\n", 'defaults:\n  foreman_timeout: ""\n', "defaults:\n  foreman_timeout: null\n"])
def test_foreman_timeout_missing_or_empty_raises(write_workflow, text):
    write_workflow(text)
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


@pytest.mark.parametrize("raw,expected", [('"600"', 600), ("900", 900)])
def test_foreman_timeout_valid(write_workflow, caplog, raw, expected):
    write_workflow(f"defaults:\n  foreman_timeout: {raw}\n")
    with caplog.at_level(logging.DEBUG):
        result = config_loader.get_foreman_timeout()
    assert result == expected
    assert type(result) is int
    assert caplog.records == []


@pytest.mark.parametrize("raw", ["true", "false", "True", "False"])
def test_foreman_timeout_bool_raises(write_workflow, raw):
    write_workflow(f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


@pytest.mark.parametrize("raw", ["not-a-number", "[1, 2]"])
def test_foreman_timeout_malformed_raises_value_error(write_workflow, raw):
    write_workflow(f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


# --- Recovery config --------------------------------------------------------------------------


def test_recovery_config_is_namedtuple_with_values(write_workflow):
    write_workflow(_recovery_yaml(api_retry_max="4", api_retry_base_delay_seconds='"15"', usage_limit_wait_cap_minutes="90"))
    recovery = config_loader.get_recovery_config()
    assert isinstance(recovery, config_loader.RecoveryConfig)
    assert isinstance(recovery, tuple)
    assert not isinstance(recovery, dict)
    assert recovery._fields == RECOVERY_KEYS
    assert recovery.api_retry_max == 4
    assert recovery.api_retry_base_delay_seconds == 15
    assert recovery.usage_limit_wait_cap_minutes == 90


def test_recovery_config_reads_shipped_defaults(monkeypatch):
    """The framework's own workflow.yaml (a shipped file of this format) parses through every accessor."""
    from pathlib import Path

    shipped = Path(__file__).resolve()
    for parent in shipped.parents:
        if (parent / "blueprints" / "personas" / "workflow.yaml").is_file():
            monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(parent / "blueprints"))
            break
    else:
        pytest.skip("blueprints/personas/workflow.yaml is not reachable from the test file")
    recovery = config_loader.get_recovery_config()
    assert all(type(v) is int for v in recovery)
    assert isinstance(config_loader.get_foreman_timeout(), int)
    assert config_loader.get_default_claude_model()
    assert config_loader.get_default_gemini_model()
    config_loader.get_default_claude_effort()


_INVALID = {
    "missing": None,
    "empty": '""',
    "null": "null",
    "true": "true",
    "false": "false",
    "abc": '"abc"',
    "list": "[1, 2]",
}


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize("label", list(_INVALID))
def test_recovery_config_invalid_value_names_key(write_workflow, key, label):
    write_workflow(_recovery_yaml(**{key: _INVALID[label]}))
    with pytest.raises(ValueError, match=key):
        config_loader.get_recovery_config()


@pytest.mark.parametrize("key", RECOVERY_KEYS)
def test_require_workflow_int_messages_name_defaults_key(write_workflow, key):
    write_workflow(_recovery_yaml(**{key: "true"}))
    with pytest.raises(ValueError, match=f"defaults.{key}"):
        config_loader._require_workflow_int(key)
    write_workflow(_recovery_yaml(**{key: '"abc"'}))
    with pytest.raises(ValueError, match=f"defaults.{key}"):
        config_loader._require_workflow_int(key)


def test_recovery_symbols_not_exported():
    import app.core as core

    assert "RecoveryConfig" not in getattr(core, "__all__", [])
    assert "get_recovery_config" not in getattr(core, "__all__", [])
