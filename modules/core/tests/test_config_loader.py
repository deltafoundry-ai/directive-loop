"""Tests for the fail-loud ``workflow.yaml`` loader and its accessors."""
import logging
import sys
from pathlib import Path

import pytest
import yaml

from app.core import config_loader, utils

NON_MAPPING_WARNING = (
    "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."
)
RECOVERY_KEYS = (
    "api_retry_max",
    "api_retry_base_delay_seconds",
    "usage_limit_wait_cap_minutes",
)
MISSING = object()


@pytest.fixture(autouse=True)
def blueprints(tmp_path, monkeypatch):
    """Point the loader at a ``tmp_path`` blueprints dir with no workflow.yaml."""
    (tmp_path / "personas").mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def workflow_path(blueprints):
    return blueprints / "personas" / "workflow.yaml"


@pytest.fixture
def write_text(workflow_path):
    def _write(text: str) -> None:
        workflow_path.write_text(text, encoding="utf-8")

    return _write


@pytest.fixture
def write_defaults(write_text):
    def _write(**defaults) -> None:
        write_text(yaml.safe_dump({"defaults": defaults}))

    return _write


def test_resolve_blueprints_dir_is_the_shared_utility():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_module_has_no_yaml_attribute():
    assert hasattr(config_loader, "yaml") is False


def test_load_returns_empty_when_yaml_cannot_be_imported(write_defaults, monkeypatch):
    write_defaults(claude_model="abc")
    assert config_loader.load_workflow_config() == {"defaults": {"claude_model": "abc"}}

    monkeypatch.setitem(sys.modules, "yaml", None)

    assert config_loader.load_workflow_config() == {}


def test_load_returns_empty_without_logging_when_file_is_absent(caplog):
    caplog.set_level(logging.DEBUG)

    assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


@pytest.mark.parametrize("text", ["", "# only a comment\n", "null\n", "~\n"])
def test_load_returns_empty_without_logging_for_empty_file(text, write_text, caplog):
    write_text(text)
    caplog.set_level(logging.DEBUG)

    assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


@pytest.mark.parametrize(
    ("text", "type_name"),
    [
        ("- item\n", "list"),
        ('"string"\n', "str"),
        ("42\n", "int"),
        ("[]\n", "list"),
        ("false\n", "bool"),
    ],
)
def test_load_warns_and_returns_empty_for_non_mapping(
    text, type_name, write_text, workflow_path, caplog
):
    write_text(text)
    caplog.set_level(logging.DEBUG)

    assert config_loader.load_workflow_config() == {}

    [record] = caplog.records
    assert record.name == "app.core.config_loader"
    assert record.levelno == logging.WARNING
    assert record.msg == NON_MAPPING_WARNING
    assert record.getMessage() == NON_MAPPING_WARNING % (workflow_path, type_name)


def test_load_returns_whole_mapping_without_logging(write_text, caplog):
    write_text("defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")
    caplog.set_level(logging.DEBUG)

    assert config_loader.load_workflow_config() == {
        "defaults": {"claude_model": "abc", "foreman_timeout": 5},
        "other": 1,
    }
    assert caplog.records == []


def test_load_propagates_yaml_error(write_text):
    write_text("defaults: {a: 1\nbroken")

    with pytest.raises(yaml.YAMLError):
        config_loader.load_workflow_config()


def test_load_is_silent_with_blueprints_dir_unset(tmp_path, monkeypatch, caplog):
    root = tmp_path / "empty-root"
    root.mkdir()
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(root))
    caplog.set_level(logging.DEBUG)

    assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_load_reads_project_root_blueprints_when_dir_unset(tmp_path, monkeypatch):
    personas = tmp_path / "root" / "blueprints" / "personas"
    personas.mkdir(parents=True)
    (personas / "workflow.yaml").write_text("marker: 1\n", encoding="utf-8")
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path / "root"))

    assert config_loader.load_workflow_config() == {"marker": 1}


def test_accessors_raise_when_no_workflow_file(blueprints):
    # A decoy at the cwd-relative path, which a second candidate would reach.
    decoy = blueprints / "blueprints" / "personas"
    decoy.mkdir(parents=True)
    (decoy / "workflow.yaml").write_text(
        "defaults:\n  claude_model: decoy\n  gemini_model: decoy\n"
        "  foreman_timeout: 1\n",
        encoding="utf-8",
    )

    assert config_loader.load_workflow_config() == {}
    for accessor, key in (
        (config_loader.get_default_claude_model, "claude_model"),
        (config_loader.get_default_gemini_model, "gemini_model"),
        (config_loader.get_foreman_timeout, "foreman_timeout"),
        (config_loader.get_recovery_config, "api_retry_max"),
    ):
        with pytest.raises(ValueError, match=f"defaults.{key}"):
            accessor()
    assert config_loader.get_default_claude_effort() is None


def test_model_accessors_return_configured_values(write_defaults):
    write_defaults(claude_model="claude-x", gemini_model="gemini-y")

    assert config_loader.get_default_claude_model() == "claude-x"
    assert config_loader.get_default_gemini_model() == "gemini-y"


def test_model_accessors_ignore_env_vars(write_defaults, monkeypatch):
    monkeypatch.setenv("DELTA_DEFAULT_MODEL", "env-default")
    monkeypatch.setenv("DELTA_GEMINI_MODEL", "env-gemini")
    monkeypatch.setenv("DELTA_CLAUDE_MODEL", "env-claude")

    write_defaults(claude_model="claude-x", gemini_model="gemini-y")
    assert config_loader.get_default_claude_model() == "claude-x"
    assert config_loader.get_default_gemini_model() == "gemini-y"

    write_defaults(foreman_timeout=5)
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_missing_key_error_message_is_exact(write_defaults):
    write_defaults(claude_model="claude-x")

    with pytest.raises(ValueError) as excinfo:
        config_loader.get_default_gemini_model()

    assert str(excinfo.value) == (
        "workflow.yaml is missing required key 'defaults.gemini_model'. "
        "Edit blueprints/personas/workflow.yaml to set 'defaults.gemini_model'."
    )


def test_model_accessors_raise_on_empty_string(write_defaults):
    write_defaults(claude_model="", gemini_model="")

    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_gemini_model_raises_on_null(write_text):
    write_text("defaults:\n  gemini_model: null\n")

    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_gemini_model_raises_when_defaults_has_no_value(write_text):
    write_text("defaults:\n")

    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_non_mapping_file_surfaces_as_missing_key(write_text):
    write_text("- item\n")

    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()


def test_claude_effort_levels_constant():
    assert config_loader.CLAUDE_EFFORT_LEVELS == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )


@pytest.mark.parametrize(
    "text",
    [
        "defaults:\n  claude_model: abc\n",
        "defaults:\n  claude_effort: null\n",
        'defaults:\n  claude_effort: ""\n',
    ],
)
def test_claude_effort_is_none_when_unset(text, write_text):
    write_text(text)

    assert config_loader.get_default_claude_effort() is None


def test_get_default_claude_effort_no_defaults(write_text):
    write_text("defaults:\n")

    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_claude_effort_returns_each_valid_level(level, write_defaults):
    write_defaults(claude_effort=level)

    assert config_loader.get_default_claude_effort() == level


def test_claude_effort_rejects_unknown_level(write_defaults):
    write_defaults(claude_effort="extreme")

    with pytest.raises(ValueError, match="defaults.claude_effort") as excinfo:
        config_loader.get_default_claude_effort()

    assert str(excinfo.value) == (
        "Invalid defaults.claude_effort 'extreme'. "
        "Allowed levels: ('low', 'medium', 'high', 'xhigh', 'max')"
    )


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(900, 900), ("600", 600), ("900", 900), ("1200", 1200)],
)
def test_foreman_timeout_coerces_silently(
    configured, expected, write_defaults, caplog
):
    write_defaults(foreman_timeout=configured)
    caplog.set_level(logging.DEBUG)

    result = config_loader.get_foreman_timeout()

    assert type(result) is int
    assert result == expected
    assert caplog.records == []


@pytest.mark.parametrize(
    "configured", [True, False, "", None, "not-a-number", [1, 2]]
)
def test_foreman_timeout_rejects_bad_values(configured, write_defaults):
    write_defaults(foreman_timeout=configured)

    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


def test_foreman_timeout_raises_when_key_is_missing(write_defaults):
    write_defaults(claude_model="abc")

    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


def test_recovery_config_returns_namedtuple_of_configured_values(write_defaults):
    write_defaults(
        api_retry_max=4,
        api_retry_base_delay_seconds="11",
        usage_limit_wait_cap_minutes=62,
    )

    recovery = config_loader.get_recovery_config()

    assert isinstance(recovery, config_loader.RecoveryConfig)
    assert recovery.api_retry_max == 4
    assert recovery.api_retry_base_delay_seconds == 11
    assert recovery.usage_limit_wait_cap_minutes == 62


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize(
    "bad",
    [MISSING, "", None, True, False, "abc", [1, 2]],
    ids=["missing", "empty", "null", "true", "false", "abc", "list"],
)
def test_recovery_config_rejects_bad_value(key, bad, write_defaults):
    defaults = dict.fromkeys(RECOVERY_KEYS, 5)
    if bad is MISSING:
        del defaults[key]
    else:
        defaults[key] = bad
    write_defaults(**defaults)

    with pytest.raises(ValueError, match=key) as excinfo:
        config_loader.get_recovery_config()

    assert f"defaults.{key}" in str(excinfo.value)


def test_shipped_workflow_yaml_satisfies_every_accessor(monkeypatch):
    shipped = Path(__file__).resolve().parents[3] / "blueprints"
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(shipped))

    assert config_loader.get_default_claude_model()
    assert config_loader.get_default_gemini_model()
    assert config_loader.get_foreman_timeout() > 0
    assert config_loader.get_default_claude_effort() in (
        None,
        *config_loader.CLAUDE_EFFORT_LEVELS,
    )
    assert all(type(v) is int for v in config_loader.get_recovery_config())
