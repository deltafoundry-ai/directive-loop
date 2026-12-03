import logging
import sys

import pytest
import yaml

from app.core import config_loader, utils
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

FULL_YAML = (
    "defaults:\n"
    "  claude_model: claude-x\n"
    "  gemini_model: gemini-y\n"
    "  foreman_timeout: 900\n"
    "  api_retry_max: 3\n"
    "  api_retry_base_delay_seconds: 10\n"
    "  usage_limit_wait_cap_minutes: 60\n"
)
RECOVERY_KEYS = ["api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes"]


@pytest.fixture
def bp(tmp_path, monkeypatch):
    """Point DELTA_BLUEPRINTS_DIR at a tmp dir with an empty personas/ directory."""
    personas = tmp_path / "personas"
    personas.mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    return personas


def write_yaml(bp, text):
    (bp / "workflow.yaml").write_text(text, encoding="utf-8")


def defaults_yaml(**kw):
    return yaml.safe_dump({"defaults": kw})


# ---------------------------------------------------------------- module shape


def test_single_source_resolve_blueprints_dir():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_module_has_no_yaml_attribute():
    assert not hasattr(config_loader, "yaml")


def test_recovery_symbols_not_exported():
    exported = getattr(config_loader, "__all__", [])
    assert "RecoveryConfig" not in exported
    assert "get_recovery_config" not in exported


def test_effort_levels_constant():
    assert CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")


# ---------------------------------------------------------------- load_workflow_config


def test_yaml_missing_returns_empty_dict(bp, monkeypatch):
    write_yaml(bp, FULL_YAML)
    monkeypatch.setitem(sys.modules, "yaml", None)  # `import yaml` raises ImportError
    assert load_workflow_config() == {}


def test_nonexistent_file_returns_empty(bp):
    assert load_workflow_config() == {}


def test_unset_blueprints_dir_empty_project_root(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


@pytest.mark.parametrize("text", ["", "# only a comment\n", "null\n", "~\n"])
def test_empty_or_null_file_returns_empty_no_warning(bp, caplog, text):
    write_yaml(bp, text)
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


@pytest.mark.parametrize("text, typename", [("- a\n- b\n", "list"), ('"string"\n', "str"), ("5\n", "int")])
def test_non_mapping_warns_once_verbatim(bp, caplog, text, typename):
    write_yaml(bp, text)
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "app.core.config_loader"
    assert record.levelno == logging.WARNING
    assert record.msg == "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."
    assert record.args == (bp / "workflow.yaml", typename)
    assert record.getMessage() == (
        f"workflow.yaml at {bp / 'workflow.yaml'} parsed to {typename}, not a mapping; "
        "treating it as empty."
    )


def test_malformed_yaml_propagates(bp):
    write_yaml(bp, "defaults: {a: 1\nbroken")
    with pytest.raises(yaml.YAMLError):
        load_workflow_config()
    with pytest.raises(yaml.YAMLError):
        get_default_claude_model()


def test_valid_file_returned_whole(bp, caplog):
    write_yaml(bp, "defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")
    with caplog.at_level(logging.DEBUG):
        result = load_workflow_config()
    assert result == {"defaults": {"claude_model": "abc", "foreman_timeout": 5}, "other": 1}
    assert caplog.records == []


# ---------------------------------------------------------------- model accessors


def test_model_accessors_ignore_env_vars(bp, monkeypatch):
    monkeypatch.setenv("DELTA_DEFAULT_MODEL", "env-default")
    monkeypatch.setenv("DELTA_GEMINI_MODEL", "env-gemini")
    monkeypatch.setenv("DELTA_CLAUDE_MODEL", "env-claude")
    write_yaml(bp, defaults_yaml(claude_model="file-claude", gemini_model="file-gemini"))
    assert get_default_claude_model() == "file-claude"
    assert get_default_gemini_model() == "file-gemini"

    write_yaml(bp, defaults_yaml(other="x"))
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_accessors_raise_when_no_workflow_file(bp):
    assert not (bp / "workflow.yaml").exists()
    assert load_workflow_config() == {}
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


def test_defaults_with_no_value_raises(bp):
    write_yaml(bp, "defaults:\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_non_mapping_file_raises_value_error_not_attribute_error(bp):
    write_yaml(bp, "- a\n- b\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_empty_string_models_raise(bp):
    write_yaml(bp, 'defaults:\n  claude_model: ""\n  gemini_model: ""\n')
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_null_gemini_model_raises(bp):
    write_yaml(bp, "defaults:\n  gemini_model: null\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_missing_key_message_has_remediation(bp):
    write_yaml(bp, "defaults:\n  x: 1\n")
    with pytest.raises(ValueError) as exc:
        get_default_claude_model()
    assert str(exc.value) == (
        "workflow.yaml is missing required key 'defaults.claude_model'. "
        "Edit blueprints/personas/workflow.yaml to set 'defaults.claude_model'."
    )


# ---------------------------------------------------------------- effort


def test_get_default_claude_effort_no_defaults(bp):
    write_yaml(bp, "defaults:\n")
    assert get_default_claude_effort() is None


def test_effort_no_file_is_none(bp):
    assert get_default_claude_effort() is None


def test_effort_missing_or_empty_is_none(bp):
    write_yaml(bp, defaults_yaml(claude_model="m"))
    assert get_default_claude_effort() is None
    write_yaml(bp, 'defaults:\n  claude_effort: ""\n')
    assert get_default_claude_effort() is None
    write_yaml(bp, "defaults:\n  claude_effort: null\n")
    assert get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_effort_valid_levels(bp, level):
    write_yaml(bp, defaults_yaml(claude_effort=level))
    assert get_default_claude_effort() == level


def test_effort_invalid_level_raises(bp):
    write_yaml(bp, defaults_yaml(claude_effort="extreme"))
    with pytest.raises(ValueError, match="defaults.claude_effort") as exc:
        get_default_claude_effort()
    assert str(exc.value) == (
        f"Invalid defaults.claude_effort 'extreme'. Allowed levels: {CLAUDE_EFFORT_LEVELS}"
    )


# ---------------------------------------------------------------- foreman timeout


def test_foreman_timeout_missing_or_empty_raises(bp):
    write_yaml(bp, defaults_yaml(claude_model="m"))
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()
    write_yaml(bp, 'defaults:\n  foreman_timeout: ""\n')
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()
    write_yaml(bp, "defaults:\n  foreman_timeout: null\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


def test_foreman_timeout_integer_literal(bp, caplog):
    write_yaml(bp, "defaults:\n  foreman_timeout: 900\n")
    with caplog.at_level(logging.DEBUG):
        value = get_foreman_timeout()
    assert value == 900 and type(value) is int
    assert caplog.records == []


@pytest.mark.parametrize("raw", ["600", "900", "1200"])
def test_foreman_timeout_numeric_string(bp, caplog, raw):
    write_yaml(bp, f'defaults:\n  foreman_timeout: "{raw}"\n')
    with caplog.at_level(logging.DEBUG):
        value = get_foreman_timeout()
    assert value == int(raw) and type(value) is int
    assert caplog.records == []


@pytest.mark.parametrize("raw", ["true", "false"])
def test_foreman_timeout_bool_raises(bp, raw):
    write_yaml(bp, f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


@pytest.mark.parametrize("raw", ['"not-a-number"', "[1, 2]"])
def test_foreman_timeout_malformed_raises(bp, raw):
    write_yaml(bp, f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


# ---------------------------------------------------------------- recovery


def test_recovery_config_is_namedtuple_with_attributes(bp):
    write_yaml(bp, FULL_YAML)
    recovery = get_recovery_config()
    assert isinstance(recovery, RecoveryConfig)
    assert isinstance(recovery, tuple)
    assert RecoveryConfig._fields == tuple(RECOVERY_KEYS)
    assert recovery.api_retry_max == 3
    assert recovery.api_retry_base_delay_seconds == 10
    assert recovery.usage_limit_wait_cap_minutes == 60


def test_recovery_config_coerces_numeric_strings(bp):
    write_yaml(
        bp,
        'defaults:\n  api_retry_max: "4"\n  api_retry_base_delay_seconds: 5\n'
        '  usage_limit_wait_cap_minutes: "30"\n',
    )
    assert get_recovery_config() == (4, 5, 30)


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize(
    "bad", [None, '""', "null", "true", "false", '"abc"', "[1, 2]"], ids=lambda b: str(b)
)
def test_recovery_config_invalid_values_name_key(bp, key, bad):
    values = {k: "1" for k in RECOVERY_KEYS}
    if bad is None:  # missing key
        del values[key]
    else:
        values[key] = bad
    write_yaml(bp, "defaults:\n" + "".join(f"  {k}: {v}\n" for k, v in values.items()))
    with pytest.raises(ValueError, match=key):
        get_recovery_config()
    with pytest.raises(ValueError, match=f"defaults.{key}"):
        get_recovery_config()


def test_recovery_config_no_file_raises(bp):
    with pytest.raises(ValueError, match="defaults.api_retry_max"):
        get_recovery_config()
