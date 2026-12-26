"""Tests for app.core.config_loader."""
import ast
import logging
import sys
from pathlib import Path

import pytest
import yaml

from app.core import config_loader, utils

WARN_FMT = "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."
RECOVERY_KEYS = ("api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes")


@pytest.fixture
def bp(tmp_path, monkeypatch):
    """Blueprints dir with an empty personas/ directory, wired via DELTA_BLUEPRINTS_DIR."""
    (tmp_path / "personas").mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    for var in ("DELTA_DEFAULT_MODEL", "DELTA_GEMINI_MODEL", "DELTA_CLAUDE_MODEL"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def write_wf(bp: Path, text: str) -> Path:
    path = bp / "personas" / "workflow.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def recovery_yaml(**overrides) -> str:
    values = {"api_retry_max": 3, "api_retry_base_delay_seconds": 10, "usage_limit_wait_cap_minutes": 60}
    values.update(overrides)
    lines = ["defaults:"]
    for k, v in values.items():
        if v is not ...:
            lines.append(f"  {k}: {v}")
    return "\n".join(lines) + "\n"


# --- structure ---------------------------------------------------------------

def test_single_source_resolve_blueprints_dir():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_no_yaml_attribute_at_module_scope():
    assert not hasattr(config_loader, "yaml")
    tree = ast.parse(Path(config_loader.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            assert all(a.name != "yaml" for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert node.module != "yaml"


def test_import_error_returns_empty(bp, monkeypatch):
    write_wf(bp, "defaults:\n  claude_model: abc\n")
    assert config_loader.load_workflow_config() == {"defaults": {"claude_model": "abc"}}
    monkeypatch.setitem(sys.modules, "yaml", None)  # makes `import yaml` raise ImportError
    assert config_loader.load_workflow_config() == {}


def test_recovery_config_is_namedtuple_type():
    assert issubclass(config_loader.RecoveryConfig, tuple)
    assert config_loader.RecoveryConfig._fields == RECOVERY_KEYS


# --- load_workflow_config ----------------------------------------------------

def test_returns_mapping_whole_no_logs(bp, caplog):
    write_wf(bp, "defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")
    with caplog.at_level(logging.DEBUG):
        result = config_loader.load_workflow_config()
    assert result == {"defaults": {"claude_model": "abc", "foreman_timeout": 5}, "other": 1}
    assert caplog.records == []


def test_missing_file_returns_empty_no_logs(bp, caplog):
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_empty_file_returns_empty_no_logs(bp, caplog):
    write_wf(bp, "")
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_none_parse_returns_empty_no_logs(bp, caplog):
    write_wf(bp, "# only a comment\n~\n")
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


@pytest.mark.parametrize("text,typename", [("- item1\n- item2\n", "list"), ("just a string\n", "str"), ("42\n", "int")])
def test_non_mapping_warns_and_returns_empty(bp, caplog, text, typename):
    path = write_wf(bp, text)
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "app.core.config_loader"
    assert record.levelno == logging.WARNING
    assert record.msg == WARN_FMT
    assert record.args == (path, typename)
    assert record.getMessage() == WARN_FMT % (path, typename)


def test_non_mapping_accessors_raise_value_error(bp):
    write_wf(bp, "- item1\n- item2\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    assert config_loader.get_default_claude_effort() is None


def test_malformed_yaml_propagates(bp):
    write_wf(bp, "defaults: {a: 1\nbroken")
    with pytest.raises(yaml.YAMLError):
        config_loader.load_workflow_config()
    for accessor in (
        config_loader.get_default_claude_model,
        config_loader.get_default_gemini_model,
        config_loader.get_default_claude_effort,
        config_loader.get_foreman_timeout,
        config_loader.get_recovery_config,
    ):
        with pytest.raises(yaml.YAMLError):
            accessor()


def test_env_var_absence_is_silent(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    with caplog.at_level(logging.DEBUG):
        assert config_loader.load_workflow_config() == {}
    assert caplog.records == []


def test_env_var_absence_reads_project_root_blueprints(tmp_path, monkeypatch):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    (tmp_path / "blueprints" / "personas").mkdir(parents=True)
    (tmp_path / "blueprints" / "personas" / "workflow.yaml").write_text("defaults:\n  claude_model: m\n")
    assert config_loader.get_default_claude_model() == "m"


def test_cwd_blueprints_is_not_a_second_candidate(bp, tmp_path_factory, monkeypatch):
    cwd = tmp_path_factory.mktemp("cwd")
    (cwd / "blueprints" / "personas").mkdir(parents=True)
    (cwd / "blueprints" / "personas" / "workflow.yaml").write_text("defaults:\n  claude_model: other\n")
    monkeypatch.chdir(cwd)
    assert config_loader.load_workflow_config() == {}


# --- named parent tests ------------------------------------------------------

def test_accessors_raise_when_no_workflow_file(bp):
    assert not (bp / "personas" / "workflow.yaml").exists()
    assert config_loader.load_workflow_config() == {}
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


def test_model_accessors_ignore_env_vars(bp, monkeypatch):
    monkeypatch.setenv("DELTA_DEFAULT_MODEL", "env-default")
    monkeypatch.setenv("DELTA_GEMINI_MODEL", "env-gemini")
    monkeypatch.setenv("DELTA_CLAUDE_MODEL", "env-claude")
    write_wf(bp, "defaults:\n  claude_model: yaml-claude\n  gemini_model: yaml-gemini\n")
    assert config_loader.get_default_claude_model() == "yaml-claude"
    assert config_loader.get_default_gemini_model() == "yaml-gemini"
    write_wf(bp, "defaults:\n  foreman_timeout: 5\n")
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


# --- empty / null keys -------------------------------------------------------

def test_empty_string_models_raise_naming_key(bp):
    write_wf(bp, 'defaults:\n  claude_model: ""\n  gemini_model: ""\n')
    with pytest.raises(ValueError, match="defaults.claude_model"):
        config_loader.get_default_claude_model()
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


def test_null_gemini_model_raises(bp):
    write_wf(bp, "defaults:\n  claude_model: abc\n  gemini_model: null\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()
    assert config_loader.get_default_claude_model() == "abc"


def test_only_defaults_key_raises(bp):
    write_wf(bp, "defaults:\n")
    with pytest.raises(ValueError, match="defaults.gemini_model"):
        config_loader.get_default_gemini_model()


# --- claude effort -----------------------------------------------------------

def test_get_default_claude_effort_no_defaults(bp):
    write_wf(bp, "defaults:\n")
    assert config_loader.get_default_claude_effort() is None


def test_effort_no_file(bp):
    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("text", ["defaults:\n  claude_model: abc\n", "defaults:\n  claude_effort: null\n", 'defaults:\n  claude_effort: ""\n'])
def test_effort_unset_returns_none(bp, text):
    write_wf(bp, text)
    assert config_loader.get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_effort_valid_levels(bp, level):
    write_wf(bp, f"defaults:\n  claude_effort: {level}\n")
    assert config_loader.get_default_claude_effort() == level


def test_effort_levels_constant():
    assert config_loader.CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")


def test_effort_invalid_raises_exact_message(bp):
    write_wf(bp, "defaults:\n  claude_effort: extreme\n")
    with pytest.raises(ValueError, match="defaults.claude_effort") as exc:
        config_loader.get_default_claude_effort()
    assert str(exc.value) == (
        "Invalid defaults.claude_effort 'extreme'. Allowed levels: ('low', 'medium', 'high', 'xhigh', 'max')"
    )


# --- foreman timeout ---------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [("900", 900), ('"600"', 600), ("5", 5)])
def test_foreman_timeout_coerces(bp, caplog, raw, expected):
    write_wf(bp, f"defaults:\n  foreman_timeout: {raw}\n")
    with caplog.at_level(logging.DEBUG):
        result = config_loader.get_foreman_timeout()
    assert result == expected and type(result) is int
    assert caplog.records == []


@pytest.mark.parametrize("raw", ["true", "false"])
def test_foreman_timeout_bool_raises(bp, raw):
    write_wf(bp, f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


@pytest.mark.parametrize("text", ["defaults:\n  claude_model: x\n", 'defaults:\n  foreman_timeout: ""\n', "defaults:\n  foreman_timeout: null\n"])
def test_foreman_timeout_missing_or_empty_raises(bp, text):
    write_wf(bp, text)
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


@pytest.mark.parametrize("raw", ["not-a-number", "[1, 2]"])
def test_foreman_timeout_malformed_raises_value_error(bp, raw):
    write_wf(bp, f"defaults:\n  foreman_timeout: {raw}\n")
    with pytest.raises(ValueError, match="defaults.foreman_timeout"):
        config_loader.get_foreman_timeout()


# --- recovery config ---------------------------------------------------------

def test_recovery_config_values(bp):
    write_wf(bp, recovery_yaml())
    recovery = config_loader.get_recovery_config()
    assert isinstance(recovery, tuple) and not isinstance(recovery, dict)
    assert type(recovery) is config_loader.RecoveryConfig
    assert recovery.api_retry_max == 3
    assert recovery.api_retry_base_delay_seconds == 10
    assert recovery.usage_limit_wait_cap_minutes == 60


def test_recovery_config_coerces_numeric_strings(bp):
    write_wf(bp, recovery_yaml(api_retry_max='"4"'))
    assert config_loader.get_recovery_config().api_retry_max == 4


def test_recovery_config_reads_shipped_workflow_yaml(monkeypatch):
    shipped = Path(__file__).resolve()
    while shipped != shipped.parent and not (shipped / "blueprints" / "personas" / "workflow.yaml").is_file():
        shipped = shipped.parent
    if not (shipped / "blueprints" / "personas" / "workflow.yaml").is_file():
        pytest.skip("blueprints not reachable from the test file")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(shipped / "blueprints"))
    recovery = config_loader.get_recovery_config()
    assert all(isinstance(v, int) for v in recovery)
    assert isinstance(config_loader.get_foreman_timeout(), int)
    assert config_loader.get_default_claude_model()
    assert config_loader.get_default_gemini_model()


INVALID = {
    "missing": ...,
    "empty": '""',
    "none": "null",
    "true": "true",
    "false": "false",
    "abc": '"abc"',
    "list": "[1, 2]",
}


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize("label", list(INVALID))
def test_recovery_config_invalid_values_name_key(bp, key, label):
    write_wf(bp, recovery_yaml(**{key: INVALID[label]}))
    with pytest.raises(ValueError, match=key):
        config_loader.get_recovery_config()


@pytest.mark.parametrize("key", RECOVERY_KEYS)
def test_require_workflow_int_messages(bp, key):
    write_wf(bp, f"defaults:\n  {key}: true\n")
    with pytest.raises(ValueError) as exc:
        config_loader._require_workflow_int(key)
    assert str(exc.value) == f"Expected int for defaults.{key}, got bool: True"
    write_wf(bp, f"defaults:\n  {key}: abc\n")
    with pytest.raises(ValueError) as exc:
        config_loader._require_workflow_int(key)
    assert str(exc.value) == f"Invalid integer for defaults.{key}: abc"


def test_get_recovery_config_is_module_attribute():
    # Consumed as config_loader.get_recovery_config(); M2 says nothing about __all__.
    assert callable(config_loader.get_recovery_config)
