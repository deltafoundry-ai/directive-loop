"""Tests for the ``workflow.yaml`` readers in ``app.core.config_loader``."""

import logging
import re
import sys

import pytest
import yaml

from app.core import config_loader, utils

RECOVERY_KEYS = (
    "api_retry_max",
    "api_retry_base_delay_seconds",
    "usage_limit_wait_cap_minutes",
)
MISSING = object()


@pytest.fixture(autouse=True)
def blueprints_dir(tmp_path, monkeypatch):
    """Point every test at an empty blueprints tree, never the repository's."""
    (tmp_path / "personas").mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def workflow_path(blueprints_dir):
    return blueprints_dir / "personas" / "workflow.yaml"


@pytest.fixture
def write_workflow(workflow_path):
    def write(text):
        workflow_path.write_text(text, encoding="utf-8")

    return write


@pytest.fixture
def write_defaults(write_workflow):
    def write(**defaults):
        write_workflow(yaml.safe_dump({"defaults": defaults}))

    return write


@pytest.fixture(autouse=True)
def capture_all_levels(caplog):
    caplog.set_level(logging.DEBUG)


def missing_key_message(key):
    return (
        f"workflow.yaml is missing required key 'defaults.{key}'. "
        f"Edit blueprints/personas/workflow.yaml to set 'defaults.{key}'."
    )


def assert_required_accessors_raise():
    for accessor in (
        config_loader.get_default_claude_model,
        config_loader.get_default_gemini_model,
        config_loader.get_foreman_timeout,
        config_loader.get_recovery_config,
    ):
        with pytest.raises(ValueError, match=re.escape("defaults.")):
            accessor()


def test_resolve_blueprints_dir_is_the_utils_helper():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_whole_mapping_is_returned(write_workflow, caplog):
    write_workflow("defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")

    assert config_loader.load_workflow_config() == {
        "defaults": {"claude_model": "abc", "foreman_timeout": 5},
        "other": 1,
    }
    assert caplog.records == []


def test_yaml_import_error_returns_empty_before_resolving_a_path(
    write_defaults, monkeypatch
):
    write_defaults(claude_model="abc")
    assert config_loader.load_workflow_config() != {}

    def fail():
        raise AssertionError("path resolved before the yaml import")

    monkeypatch.setitem(sys.modules, "yaml", None)
    monkeypatch.setattr(config_loader, "resolve_blueprints_dir", fail)

    assert config_loader.load_workflow_config() == {}


def test_module_has_no_yaml_attribute():
    assert not hasattr(config_loader, "yaml")


def test_unset_blueprints_dir_with_empty_project_root(tmp_path, monkeypatch, caplog):
    root = tmp_path / "empty_root"
    root.mkdir()
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(root))

    assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_both_env_vars_unset_reads_under_the_working_directory(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    personas = tmp_path / "blueprints" / "personas"
    personas.mkdir(parents=True)
    (personas / "workflow.yaml").write_text(
        "defaults:\n  claude_model: from-cwd\n", encoding="utf-8"
    )

    assert config_loader.get_default_claude_model() == "from-cwd"
    assert caplog.records == []


def test_accessors_raise_when_no_workflow_file(workflow_path, caplog):
    assert workflow_path.parent.is_dir()
    assert not workflow_path.exists()

    assert config_loader.load_workflow_config() == {}
    assert_required_accessors_raise()
    assert config_loader.get_default_claude_effort() is None
    assert caplog.records == []


@pytest.mark.parametrize("text", ["", "null\n", "# only a comment\n"])
def test_empty_file_returns_empty_without_a_warning(write_workflow, caplog, text):
    write_workflow(text)

    assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


@pytest.mark.parametrize(
    ("text", "type_name"),
    [
        ("- a\n- b\n", "list"),
        ("[]\n", "list"),
        ("just a string\n", "str"),
        ("0\n", "int"),
    ],
)
def test_non_mapping_file_warns_and_returns_empty(
    write_workflow, workflow_path, caplog, text, type_name
):
    write_workflow(text)

    assert config_loader.load_workflow_config() == {}
    assert caplog.record_tuples == [
        (
            "app.core.config_loader",
            logging.WARNING,
            f"workflow.yaml at {workflow_path} parsed to {type_name}, "
            "not a mapping; treating it as empty.",
        )
    ]
    assert caplog.records[0].msg == (
        "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."
    )
    assert_required_accessors_raise()
    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize(
    "reader",
    [
        "load_workflow_config",
        "get_default_claude_model",
        "get_default_claude_effort",
        "get_default_gemini_model",
        "get_foreman_timeout",
        "get_recovery_config",
    ],
)
def test_unparseable_yaml_propagates(write_workflow, reader):
    write_workflow("defaults: {a: 1\nbroken")

    with pytest.raises(yaml.YAMLError):
        getattr(config_loader, reader)()


def test_python_tags_are_refused(write_workflow):
    write_workflow("defaults: !!python/tuple [1, 2]\n")

    with pytest.raises(yaml.YAMLError):
        config_loader.load_workflow_config()


def test_model_accessors_ignore_env_vars(write_defaults, monkeypatch):
    for name in ("DELTA_DEFAULT_MODEL", "DELTA_GEMINI_MODEL", "DELTA_CLAUDE_MODEL"):
        monkeypatch.setenv(name, "from-env")
    write_defaults(claude_model="claude-from-yaml", gemini_model="gemini-from-yaml")

    assert config_loader.get_default_claude_model() == "claude-from-yaml"
    assert config_loader.get_default_gemini_model() == "gemini-from-yaml"

    write_defaults(other="x")

    with pytest.raises(ValueError) as claude_error:
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError) as gemini_error:
        config_loader.get_default_gemini_model()
    assert str(claude_error.value) == missing_key_message("claude_model")
    assert str(gemini_error.value) == missing_key_message("gemini_model")


def test_empty_string_model_values_raise(write_defaults):
    write_defaults(claude_model="", gemini_model="")

    with pytest.raises(ValueError, match=re.escape("defaults.claude_model")):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match=re.escape("defaults.gemini_model")):
        config_loader.get_default_gemini_model()


@pytest.mark.parametrize(
    "text",
    ["defaults:\n  gemini_model: null\n", "defaults:\n"],
    ids=["null_value", "bare_defaults"],
)
def test_null_model_or_bare_defaults_raises(write_workflow, text):
    write_workflow(text)

    with pytest.raises(ValueError) as error:
        config_loader.get_default_gemini_model()
    assert str(error.value) == missing_key_message("gemini_model")


def test_get_default_claude_effort_no_defaults(write_workflow):
    write_workflow("defaults:\n")

    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("value", [MISSING, None, ""], ids=["absent", "null", "empty"])
def test_unset_effort_is_none(write_defaults, caplog, value):
    write_defaults(**({} if value is MISSING else {"claude_effort": value}))

    assert config_loader.get_default_claude_effort() is None
    assert caplog.records == []


def test_effort_levels_are_the_cli_levels_in_order():
    assert config_loader.CLAUDE_EFFORT_LEVELS == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_each_effort_level_is_returned(write_defaults, level):
    write_defaults(claude_effort=level)

    assert config_loader.get_default_claude_effort() == level


def test_unknown_effort_level_raises(write_defaults):
    write_defaults(claude_effort="extreme")

    with pytest.raises(ValueError, match=re.escape("defaults.claude_effort")) as error:
        config_loader.get_default_claude_effort()
    assert str(error.value) == (
        "Invalid defaults.claude_effort 'extreme'. "
        "Allowed levels: ('low', 'medium', 'high', 'xhigh', 'max')"
    )


@pytest.mark.parametrize("value", [MISSING, ""], ids=["absent", "empty"])
def test_foreman_timeout_missing_or_empty_raises(write_defaults, value):
    write_defaults(**({} if value is MISSING else {"foreman_timeout": value}))

    with pytest.raises(ValueError) as error:
        config_loader.get_foreman_timeout()
    assert str(error.value) == missing_key_message("foreman_timeout")


@pytest.mark.parametrize(
    ("value", "expected"),
    [("600", 600), ("900", 900), ("1200", 1200), (600, 600), (2700, 2700)],
)
def test_foreman_timeout_coerces_silently(write_defaults, caplog, value, expected):
    write_defaults(foreman_timeout=value)

    result = config_loader.get_foreman_timeout()

    assert result == expected
    assert type(result) is int
    assert caplog.records == []


@pytest.mark.parametrize("value", [True, False, "not-a-number", [1, 2]])
def test_foreman_timeout_bad_value_raises(write_defaults, value):
    write_defaults(foreman_timeout=value)

    with pytest.raises(ValueError):
        config_loader.get_foreman_timeout()


def test_foreman_timeout_null_is_stopped_by_the_required_key_guard(write_defaults):
    write_defaults(foreman_timeout=None)

    with pytest.raises(ValueError) as error:
        config_loader.get_foreman_timeout()
    assert str(error.value) == missing_key_message("foreman_timeout")


def test_recovery_config_holds_the_yaml_values(write_defaults, caplog):
    write_defaults(
        api_retry_max=3,
        api_retry_base_delay_seconds="10",
        usage_limit_wait_cap_minutes=60,
    )

    recovery = config_loader.get_recovery_config()

    assert isinstance(recovery, config_loader.RecoveryConfig)
    assert config_loader.RecoveryConfig._fields == RECOVERY_KEYS
    assert recovery.api_retry_max == 3
    assert recovery.api_retry_base_delay_seconds == 10
    assert recovery.usage_limit_wait_cap_minutes == 60
    assert caplog.records == []


@pytest.mark.parametrize(
    "value",
    [MISSING, "", None, True, False, "abc", [1, 2]],
    ids=["missing", "empty", "null", "true", "false", "abc", "list"],
)
@pytest.mark.parametrize("key", RECOVERY_KEYS)
def test_recovery_config_bad_value_names_the_key(write_defaults, key, value):
    defaults = dict.fromkeys(RECOVERY_KEYS, 1)
    if value is MISSING:
        del defaults[key]
    else:
        defaults[key] = value
    write_defaults(**defaults)

    with pytest.raises(ValueError, match=re.escape(f"defaults.{key}")):
        config_loader.get_recovery_config()
