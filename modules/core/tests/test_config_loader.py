"""Tests for the workflow configuration loader and its accessors."""

import builtins
import logging
import re
from pathlib import Path

import pytest
import yaml

import app.core
from app.core import config_loader, utils

NOT_A_MAPPING = "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."
RECOVERY_KEYS = (
    "api_retry_max",
    "api_retry_base_delay_seconds",
    "usage_limit_wait_cap_minutes",
)
MISSING = object()


@pytest.fixture(autouse=True)
def blueprints(tmp_path, monkeypatch) -> Path:
    """Point the loader at an isolated blueprints directory with no workflow.yaml."""
    directory = tmp_path / "blueprints"
    (directory / "personas").mkdir(parents=True)
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(directory))
    return directory


def _write(blueprints_dir: Path, text: str) -> Path:
    path = blueprints_dir / "personas" / "workflow.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_defaults(blueprints_dir: Path, **defaults) -> None:
    _write(blueprints_dir, yaml.safe_dump({"defaults": defaults}))


def test_imports_the_shared_blueprints_resolver():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_yaml_is_not_a_module_attribute():
    assert not hasattr(config_loader, "yaml")


def test_recovery_names_are_not_exported():
    exported = getattr(app.core, "__all__", ())

    assert "RecoveryConfig" not in exported
    assert "get_recovery_config" not in exported


def test_yaml_import_failure_returns_empty_before_resolving_a_path(blueprints, monkeypatch):
    _write_defaults(blueprints, claude_model="abc")
    assert config_loader.load_workflow_config() == {"defaults": {"claude_model": "abc"}}
    real_import = builtins.__import__

    def fail_yaml(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml")
        return real_import(name, *args, **kwargs)

    def unexpected_resolve():
        raise AssertionError("path resolved before the yaml import")

    with monkeypatch.context() as patch:
        patch.setattr(config_loader, "resolve_blueprints_dir", unexpected_resolve)
        patch.setattr(builtins, "__import__", fail_yaml)
        result = config_loader.load_workflow_config()

    assert result == {}


def test_returns_the_whole_mapping_without_logging(blueprints, caplog):
    caplog.set_level(logging.DEBUG)
    _write(blueprints, "defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")

    result = config_loader.load_workflow_config()

    assert result == {"defaults": {"claude_model": "abc", "foreman_timeout": 5}, "other": 1}
    assert caplog.records == []


@pytest.mark.parametrize("text", [None, "", "null\n", "# only a comment\n"])
def test_missing_or_empty_file_returns_empty_without_logging(blueprints, caplog, text):
    caplog.set_level(logging.DEBUG)
    if text is not None:
        _write(blueprints, text)

    assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


@pytest.mark.parametrize(
    ("text", "type_name"),
    [("- item\n", "list"), ("a string\n", "str"), ("7\n", "int"), ("[]\n", "list")],
)
def test_non_mapping_returns_empty_and_warns_once(blueprints, caplog, text, type_name):
    caplog.set_level(logging.DEBUG)
    path = _write(blueprints, text)

    assert config_loader.load_workflow_config() == {}

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "app.core.config_loader"
    assert record.levelno == logging.WARNING
    assert record.msg == NOT_A_MAPPING
    assert record.getMessage() == (
        f"workflow.yaml at {path} parsed to {type_name}, not a mapping; treating it as empty."
    )


def test_non_mapping_file_makes_accessors_raise_value_error(blueprints):
    _write(blueprints, "- item\n")

    with pytest.raises(ValueError, match=r"defaults\.claude_model"):
        config_loader.get_default_claude_model()
    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize(
    "accessor",
    [
        "load_workflow_config",
        "get_default_claude_model",
        "get_default_gemini_model",
        "get_default_claude_effort",
        "get_foreman_timeout",
        "get_recovery_config",
    ],
)
def test_unparseable_yaml_propagates(blueprints, accessor):
    _write(blueprints, "defaults: {a: 1\nbroken")

    with pytest.raises(yaml.YAMLError):
        getattr(config_loader, accessor)()


def test_python_tags_are_rejected(blueprints):
    _write(blueprints, "defaults: !!python/tuple [1, 2]\n")

    with pytest.raises(yaml.YAMLError):
        config_loader.load_workflow_config()


def test_unset_blueprints_dir_with_empty_project_root(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(empty))

    assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_unset_blueprints_dir_reads_under_project_root(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    root = tmp_path / "root"
    _write_defaults(root / "blueprints", claude_model="from-root", foreman_timeout=7)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(root))

    assert config_loader.get_default_claude_model() == "from-root"
    assert config_loader.get_foreman_timeout() == 7
    assert config_loader.get_default_claude_effort() is None
    assert caplog.records == []


def test_model_accessors_ignore_env_vars(blueprints, monkeypatch):
    monkeypatch.setenv("DELTA_DEFAULT_MODEL", "env-default")
    monkeypatch.setenv("DELTA_GEMINI_MODEL", "env-gemini")
    monkeypatch.setenv("DELTA_CLAUDE_MODEL", "env-claude")
    _write_defaults(blueprints, claude_model="yaml-claude", gemini_model="yaml-gemini")

    assert config_loader.get_default_claude_model() == "yaml-claude"
    assert config_loader.get_default_gemini_model() == "yaml-gemini"

    _write_defaults(blueprints, foreman_timeout=5)

    with pytest.raises(ValueError, match=r"defaults\.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        config_loader.get_default_gemini_model()


def test_accessors_raise_when_no_workflow_file(tmp_path, monkeypatch):
    # A decoy in the working directory catches a second, cwd-relative search path.
    decoy = tmp_path / "decoy"
    _write_defaults(
        decoy / "blueprints",
        claude_model="decoy",
        gemini_model="decoy",
        foreman_timeout=1,
    )
    monkeypatch.chdir(decoy)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(decoy))

    assert config_loader.load_workflow_config() == {}
    with pytest.raises(ValueError, match=r"defaults\.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        config_loader.get_default_gemini_model()
    with pytest.raises(ValueError, match=r"defaults\.foreman_timeout"):
        config_loader.get_foreman_timeout()


def test_empty_model_names_raise_naming_the_key(blueprints):
    _write_defaults(blueprints, claude_model="", gemini_model="")

    with pytest.raises(ValueError, match=r"defaults\.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        config_loader.get_default_gemini_model()


@pytest.mark.parametrize("text", ["defaults:\n  gemini_model: null\n", "defaults:\n"])
def test_null_gemini_model_or_null_defaults_raises(blueprints, text):
    _write(blueprints, text)

    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        config_loader.get_default_gemini_model()


def test_missing_key_message(blueprints):
    with pytest.raises(ValueError) as raised:
        config_loader.get_default_claude_model()

    assert str(raised.value) == (
        "workflow.yaml is missing required key 'defaults.claude_model'. "
        "Edit blueprints/personas/workflow.yaml to set 'defaults.claude_model'."
    )


def test_claude_effort_levels():
    assert config_loader.CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")


def test_get_default_claude_effort_no_defaults(blueprints):
    _write(blueprints, "defaults:\n")

    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("defaults", [{}, {"claude_effort": None}, {"claude_effort": ""}])
def test_unset_claude_effort_is_none(blueprints, defaults):
    _write_defaults(blueprints, **defaults)

    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_valid_claude_effort(blueprints, level):
    _write_defaults(blueprints, claude_effort=level)

    assert config_loader.get_default_claude_effort() == level


def test_invalid_claude_effort_raises(blueprints):
    _write_defaults(blueprints, claude_effort="extreme")

    with pytest.raises(ValueError, match=r"defaults\.claude_effort") as raised:
        config_loader.get_default_claude_effort()

    assert str(raised.value) == (
        "Invalid defaults.claude_effort 'extreme'. "
        "Allowed levels: ('low', 'medium', 'high', 'xhigh', 'max')"
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [("600", 600), ("900", 900), ("1200", 1200), (900, 900)],
)
def test_foreman_timeout_coerces_without_logging(blueprints, caplog, value, expected):
    caplog.set_level(logging.DEBUG)
    _write_defaults(blueprints, foreman_timeout=value)

    result = config_loader.get_foreman_timeout()

    assert result == expected
    assert type(result) is int
    assert caplog.records == []


@pytest.mark.parametrize("value", [MISSING, "", None, True, False, "not-a-number", [1, 2]])
def test_foreman_timeout_rejects_bad_values(blueprints, value):
    _write_defaults(blueprints, **({} if value is MISSING else {"foreman_timeout": value}))

    with pytest.raises(ValueError, match=r"foreman_timeout"):
        config_loader.get_foreman_timeout()


def test_recovery_config_reads_each_value_by_attribute(blueprints):
    _write_defaults(
        blueprints,
        api_retry_max=4,
        api_retry_base_delay_seconds="11",
        usage_limit_wait_cap_minutes=61,
    )

    recovery = config_loader.get_recovery_config()

    assert isinstance(recovery, config_loader.RecoveryConfig)
    assert recovery.api_retry_max == 4
    assert recovery.api_retry_base_delay_seconds == 11
    assert recovery.usage_limit_wait_cap_minutes == 61
    assert config_loader.RecoveryConfig._fields == RECOVERY_KEYS


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize("value", [MISSING, "", None, True, False, "abc", [1, 2]])
def test_recovery_config_rejects_bad_values(blueprints, key, value):
    defaults = dict.fromkeys(RECOVERY_KEYS, 1)
    if value is MISSING:
        del defaults[key]
    else:
        defaults[key] = value
    _write_defaults(blueprints, **defaults)

    with pytest.raises(ValueError, match=re.escape(f"defaults.{key}")):
        config_loader.get_recovery_config()


def test_shipped_workflow_yaml_satisfies_every_accessor(monkeypatch):
    shipped = Path(__file__).resolve().parents[3] / "blueprints"
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(shipped))

    assert config_loader.get_default_claude_model()
    assert config_loader.get_default_gemini_model()
    assert config_loader.get_default_claude_effort() in (
        None,
        *config_loader.CLAUDE_EFFORT_LEVELS,
    )
    assert config_loader.get_foreman_timeout() > 0
    assert all(isinstance(value, int) for value in config_loader.get_recovery_config())
