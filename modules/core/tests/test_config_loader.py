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

RECOVERY_KEYS = ["api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes"]
WARNING_TEMPLATE = "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."


@pytest.fixture
def blueprints(tmp_path, monkeypatch):
    """Point DELTA_BLUEPRINTS_DIR at a tmp tree and return a writer for workflow.yaml."""
    personas = tmp_path / "personas"
    personas.mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    for var in ("DELTA_DEFAULT_MODEL", "DELTA_GEMINI_MODEL", "DELTA_CLAUDE_MODEL"):
        monkeypatch.delenv(var, raising=False)

    def write(text: str):
        path = personas / "workflow.yaml"
        path.write_text(text, encoding="utf-8")
        return path

    return write


def _defaults(**kv) -> str:
    return yaml.safe_dump({"defaults": kv})


# ---- module / import properties -------------------------------------------------------------


def test_module_has_no_yaml_attribute():
    assert not hasattr(config_loader, "yaml")


def test_resolve_blueprints_dir_is_imported_from_utils():
    from app.core import utils

    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_yaml_import_error_returns_empty_dict(blueprints, monkeypatch):
    blueprints(_defaults(claude_model="m"))
    monkeypatch.setitem(sys.modules, "yaml", None)  # `import yaml` now raises ImportError
    assert load_workflow_config() == {}


def test_unset_blueprints_dir_empty_project_root_is_silent(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


def test_unset_blueprints_dir_reads_project_root_blueprints(tmp_path, monkeypatch):
    (tmp_path / "blueprints" / "personas").mkdir(parents=True)
    (tmp_path / "blueprints" / "personas" / "workflow.yaml").write_text(
        _defaults(claude_model="from-root"), encoding="utf-8"
    )
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    assert get_default_claude_model() == "from-root"


# ---- load_workflow_config -------------------------------------------------------------------


def test_load_valid_mapping(blueprints, caplog):
    blueprints("defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")
    with caplog.at_level(logging.DEBUG):
        result = load_workflow_config()
    assert result == {"defaults": {"claude_model": "abc", "foreman_timeout": 5}, "other": 1}
    assert caplog.records == []


def test_load_missing_file_returns_empty_without_warning(blueprints, caplog):
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


@pytest.mark.parametrize("content", ["", "# only a comment\n", "null\n"])
def test_load_empty_or_none_returns_empty_without_warning(blueprints, caplog, content):
    path = blueprints(content)
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []
    assert path.exists()


@pytest.mark.parametrize(
    "content, type_name",
    [("- item1\n- item2", "list"), ("just a string", "str"), ("42", "int")],
)
def test_load_non_mapping_warns_and_returns_empty(blueprints, caplog, content, type_name):
    path = blueprints(content)
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "app.core.config_loader"
    assert record.levelno == logging.WARNING
    assert record.msg == WARNING_TEMPLATE
    assert record.args == (path, type_name)
    assert record.getMessage() == (
        f"workflow.yaml at {path} parsed to {type_name}, not a mapping; treating it as empty."
    )


def test_non_mapping_file_makes_accessors_raise_value_error(blueprints):
    blueprints("- a\n- b\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()


def test_malformed_yaml_propagates(blueprints):
    blueprints("defaults: {a: 1\nbroken")
    with pytest.raises(yaml.YAMLError):
        load_workflow_config()
    with pytest.raises(yaml.YAMLError):
        get_default_claude_model()
    with pytest.raises(yaml.YAMLError):
        get_default_claude_effort()
    with pytest.raises(yaml.YAMLError):
        get_foreman_timeout()
    with pytest.raises(yaml.YAMLError):
        get_recovery_config()


def test_workflow_path_is_only_the_blueprints_dir_candidate(tmp_path, monkeypatch):
    """A workflow.yaml under cwd/blueprints must not be found when DELTA_BLUEPRINTS_DIR is set."""
    cwd = tmp_path / "cwd"
    (cwd / "blueprints" / "personas").mkdir(parents=True)
    (cwd / "blueprints" / "personas" / "workflow.yaml").write_text(
        _defaults(claude_model="decoy"), encoding="utf-8"
    )
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "personas").mkdir(parents=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(elsewhere))
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
    assert load_workflow_config() == {}


# ---- model accessors ------------------------------------------------------------------------


def test_model_accessors_ignore_env_vars(blueprints, monkeypatch):
    monkeypatch.setenv("DELTA_DEFAULT_MODEL", "env-default")
    monkeypatch.setenv("DELTA_GEMINI_MODEL", "env-gemini")
    monkeypatch.setenv("DELTA_CLAUDE_MODEL", "env-claude")

    blueprints(_defaults(claude_model="file-claude", gemini_model="file-gemini"))
    assert get_default_claude_model() == "file-claude"
    assert get_default_gemini_model() == "file-gemini"

    blueprints(_defaults(foreman_timeout=10))
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_accessors_raise_when_no_workflow_file(blueprints):
    # `blueprints` leaves an empty personas/ directory and no workflow.yaml.
    assert load_workflow_config() == {}
    with pytest.raises(ValueError):
        get_default_claude_model()
    with pytest.raises(ValueError):
        get_default_gemini_model()
    with pytest.raises(ValueError):
        get_foreman_timeout()


def test_empty_string_models_raise_naming_key(blueprints):
    blueprints('defaults:\n  claude_model: ""\n  gemini_model: ""\n')
    with pytest.raises(ValueError, match="defaults.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_defaults_only_key_raises_for_gemini(blueprints):
    blueprints("defaults:\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_gemini_model_null_raises(blueprints):
    blueprints("defaults:\n  gemini_model: null\n")
    assert load_workflow_config() == {"defaults": {"gemini_model": None}}
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        get_default_gemini_model()


def test_models_are_not_validated(blueprints):
    blueprints(_defaults(claude_model="not-a-real-model", gemini_model="???"))
    assert get_default_claude_model() == "not-a-real-model"
    assert get_default_gemini_model() == "???"


# ---- claude effort --------------------------------------------------------------------------


def test_get_default_claude_effort_no_defaults(blueprints):
    blueprints("defaults:\n")
    assert load_workflow_config() == {"defaults": None}
    assert get_default_claude_effort() is None


def test_effort_levels_constant():
    assert CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")


@pytest.mark.parametrize(
    "content", ["defaults:\n  claude_model: m\n", "defaults:\n  claude_effort: null\n",
                'defaults:\n  claude_effort: ""\n', ""]
)
def test_effort_unset_returns_none(blueprints, content):
    blueprints(content)
    assert get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_effort_valid_levels(blueprints, level):
    blueprints(_defaults(claude_effort=level))
    assert get_default_claude_effort() == level


def test_effort_unknown_level_raises_exact_message(blueprints):
    blueprints(_defaults(claude_effort="extreme"))
    with pytest.raises(ValueError, match="defaults.claude_effort") as excinfo:
        get_default_claude_effort()
    assert str(excinfo.value) == (
        "Invalid defaults.claude_effort 'extreme'. "
        "Allowed levels: ('low', 'medium', 'high', 'xhigh', 'max')"
    )


# ---- foreman timeout ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [("900", 900), ('"600"', 600), ('"900"', 900), ('"1200"', 1200), ("2700", 2700)],
)
def test_foreman_timeout_coerces(blueprints, caplog, raw, expected):
    blueprints(f"defaults:\n  foreman_timeout: {raw}\n")
    with caplog.at_level(logging.DEBUG):
        result = get_foreman_timeout()
    assert result == expected
    assert type(result) is int
    assert caplog.records == []


@pytest.mark.parametrize("raw", ["true", "false"])
def test_foreman_timeout_rejects_bool(blueprints, raw):
    blueprints(f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


@pytest.mark.parametrize("raw", ['"not-a-number"', "null", "[1, 2]"])
def test_foreman_timeout_rejects_malformed(blueprints, raw):
    blueprints(f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


@pytest.mark.parametrize("content", ["defaults:\n  claude_model: m\n", 'defaults:\n  foreman_timeout: ""\n'])
def test_foreman_timeout_missing_or_empty_raises(blueprints, content):
    blueprints(content)
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        get_foreman_timeout()


# ---- recovery config ------------------------------------------------------------------------


def _recovery_values(**override) -> dict:
    values = {"api_retry_max": 3, "api_retry_base_delay_seconds": 10, "usage_limit_wait_cap_minutes": 60}
    values.update(override)
    return values


def test_recovery_config_is_namedtuple_with_values(blueprints):
    blueprints(_defaults(**_recovery_values()))
    result = get_recovery_config()
    assert isinstance(result, RecoveryConfig)
    assert isinstance(result, tuple)
    assert not isinstance(result, dict)
    assert RecoveryConfig._fields == tuple(RECOVERY_KEYS)
    assert result.api_retry_max == 3
    assert result.api_retry_base_delay_seconds == 10
    assert result.usage_limit_wait_cap_minutes == 60


def test_recovery_config_coerces_numeric_strings(blueprints):
    blueprints(_defaults(**_recovery_values(api_retry_max="5")))
    assert get_recovery_config().api_retry_max == 5


def test_recovery_config_not_in_package_all():
    import app.core as core

    exported = getattr(core, "__all__", [])
    assert "RecoveryConfig" not in exported
    assert "get_recovery_config" not in exported


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize("bad", ["MISSING", "", None, True, False, "abc", [1, 2]])
def test_recovery_config_bad_values_raise(blueprints, key, bad):
    values = _recovery_values()
    if bad == "MISSING" and isinstance(bad, str):
        del values[key]
    else:
        values[key] = bad
    blueprints(_defaults(**values))
    with pytest.raises(ValueError, match=key):
        get_recovery_config()


def test_recovery_config_missing_defaults_raises(blueprints):
    with pytest.raises(ValueError, match="api_retry_max"):
        get_recovery_config()


def test_shipped_workflow_yaml_satisfies_all_accessors(monkeypatch):
    """Parse the framework's shipped workflow.yaml when it is mounted in the container."""
    from pathlib import Path

    shipped = None
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "blueprints" / "personas" / "workflow.yaml"
        if candidate.is_file():
            shipped = candidate.parents[1]
            break
    if shipped is None:
        pytest.skip("blueprints/ is not reachable from the test location")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(shipped))
    assert isinstance(get_default_claude_model(), str)
    assert isinstance(get_default_gemini_model(), str)
    assert isinstance(get_foreman_timeout(), int)
    assert get_default_claude_effort() in (None, *CLAUDE_EFFORT_LEVELS)
    assert isinstance(get_recovery_config(), RecoveryConfig)
