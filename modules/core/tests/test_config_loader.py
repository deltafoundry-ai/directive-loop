import builtins
import logging
from pathlib import Path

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

SHIPPED_BLUEPRINTS = Path(__file__).resolve().parents[3] / "blueprints"
RECOVERY_KEYS = ("api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes")
VALID_RECOVERY = {
    "api_retry_max": 3,
    "api_retry_base_delay_seconds": 10,
    "usage_limit_wait_cap_minutes": 60,
}
WARNING_FORMAT = "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."


@pytest.fixture
def blueprints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point DELTA_BLUEPRINTS_DIR at an isolated tree with an empty ``personas/`` directory."""
    (tmp_path / "personas").mkdir()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    return tmp_path


def _write(blueprints: Path, text: str) -> Path:
    path = blueprints / "personas" / "workflow.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _write_defaults(blueprints: Path, defaults: dict) -> Path:
    return _write(blueprints, yaml.safe_dump({"defaults": defaults}))


# --- Single source and lazy import -------------------------------------------------------------


def test_resolve_blueprints_dir_is_imported_from_utils() -> None:
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_module_has_no_yaml_attribute() -> None:
    assert hasattr(config_loader, "yaml") is False


def test_yaml_import_error_returns_empty_dict(
    blueprints: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_defaults(blueprints, {"claude_model": "abc"})
    assert load_workflow_config() == {"defaults": {"claude_model": "abc"}}

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("No module named 'yaml'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert load_workflow_config() == {}


# --- load_workflow_config return shape ---------------------------------------------------------


def test_mapping_is_returned_whole(blueprints: Path, caplog: pytest.LogCaptureFixture) -> None:
    _write(blueprints, "defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n")
    with caplog.at_level(logging.DEBUG):
        result = load_workflow_config()
    assert result == {"defaults": {"claude_model": "abc", "foreman_timeout": 5}, "other": 1}
    assert caplog.records == []


def test_missing_file_returns_empty_dict(blueprints: Path) -> None:
    assert load_workflow_config() == {}


def test_empty_file_returns_empty_dict(blueprints: Path, caplog: pytest.LogCaptureFixture) -> None:
    _write(blueprints, "")
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


def test_comment_only_file_returns_empty_dict_without_warning(
    blueprints: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write(blueprints, "# nothing configured yet\n")
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


def test_malformed_yaml_raises(blueprints: Path) -> None:
    _write(blueprints, "defaults: {a: 1\nbroken")
    with pytest.raises(yaml.YAMLError):
        load_workflow_config()


def test_malformed_yaml_propagates_through_accessors(blueprints: Path) -> None:
    _write(blueprints, "defaults: {a: 1\nbroken")
    with pytest.raises(yaml.YAMLError):
        get_default_claude_model()
    with pytest.raises(yaml.YAMLError):
        get_default_claude_effort()


def test_list_file_returns_empty_dict_and_warns(
    blueprints: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _write(blueprints, "- item1\n- item2\n")
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "app.core.config_loader"
    assert record.levelno == logging.WARNING
    assert record.msg == WARNING_FORMAT
    assert record.args == (str(path), "list")
    assert record.getMessage() == (
        f"workflow.yaml at {path} parsed to list, not a mapping; treating it as empty."
    )


def test_scalar_file_returns_empty_dict_and_warns(
    blueprints: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _write(blueprints, "just a string\n")
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert [r.getMessage() for r in caplog.records] == [
        f"workflow.yaml at {path} parsed to str, not a mapping; treating it as empty."
    ]


def test_non_mapping_file_makes_accessors_raise_value_error(blueprints: Path) -> None:
    _write(blueprints, "- item1\n- item2\n")
    with pytest.raises(ValueError, match=r"defaults\.claude_model"):
        get_default_claude_model()


def test_unset_blueprints_env_var_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    with caplog.at_level(logging.DEBUG):
        assert load_workflow_config() == {}
    assert caplog.records == []


def test_unset_blueprints_env_var_reads_project_root_blueprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    (tmp_path / "blueprints" / "personas").mkdir(parents=True)
    _write_defaults(tmp_path / "blueprints", {"claude_model": "from-root"})
    assert get_default_claude_model() == "from-root"


# --- Model accessors ---------------------------------------------------------------------------


def test_model_accessors_ignore_env_vars(blueprints: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DELTA_DEFAULT_MODEL", "env-default")
    monkeypatch.setenv("DELTA_GEMINI_MODEL", "env-gemini")
    monkeypatch.setenv("DELTA_CLAUDE_MODEL", "env-claude")

    _write_defaults(blueprints, {"claude_model": "yaml-claude", "gemini_model": "yaml-gemini"})
    assert get_default_claude_model() == "yaml-claude"
    assert get_default_gemini_model() == "yaml-gemini"

    _write_defaults(blueprints, {"foreman_timeout": 600})
    with pytest.raises(ValueError, match=r"defaults\.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        get_default_gemini_model()


def test_accessors_raise_when_no_workflow_file(blueprints: Path) -> None:
    assert not (blueprints / "personas" / "workflow.yaml").exists()
    assert load_workflow_config() == {}
    with pytest.raises(ValueError, match=r"defaults\.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        get_default_gemini_model()
    with pytest.raises(ValueError, match=r"defaults\.foreman_timeout"):
        get_foreman_timeout()
    with pytest.raises(ValueError, match=r"defaults\.api_retry_max"):
        get_recovery_config()


def test_missing_key_error_message_is_exact(blueprints: Path) -> None:
    _write_defaults(blueprints, {"gemini_model": "g"})
    with pytest.raises(ValueError) as excinfo:
        get_default_claude_model()
    assert str(excinfo.value) == (
        "workflow.yaml is missing required key 'defaults.claude_model'. "
        "Edit blueprints/personas/workflow.yaml to set 'defaults.claude_model'."
    )


def test_empty_string_model_values_raise(blueprints: Path) -> None:
    _write_defaults(blueprints, {"claude_model": "", "gemini_model": ""})
    with pytest.raises(ValueError, match=r"defaults\.claude_model"):
        get_default_claude_model()
    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        get_default_gemini_model()


def test_empty_defaults_block_raises_for_gemini_model(blueprints: Path) -> None:
    _write(blueprints, "defaults:\n")
    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        get_default_gemini_model()


def test_null_gemini_model_raises(blueprints: Path) -> None:
    _write(blueprints, "defaults:\n  gemini_model: null\n")
    assert load_workflow_config() == {"defaults": {"gemini_model": None}}
    with pytest.raises(ValueError, match=r"defaults\.gemini_model"):
        get_default_gemini_model()


def test_model_names_are_not_pre_validated(blueprints: Path) -> None:
    _write_defaults(blueprints, {"claude_model": "not a real model", "gemini_model": "x"})
    assert get_default_claude_model() == "not a real model"
    assert get_default_gemini_model() == "x"


# --- Foreman timeout coercion ladder -----------------------------------------------------------


@pytest.mark.parametrize("text", ["defaults:\n  gemini_model: g\n", 'defaults:\n  foreman_timeout: ""\n'])
def test_foreman_timeout_missing_or_empty_raises(blueprints: Path, text: str) -> None:
    _write(blueprints, text)
    with pytest.raises(ValueError, match=r"defaults\.foreman_timeout"):
        get_foreman_timeout()


@pytest.mark.parametrize(("value", "expected"), [("600", 600), ("900", 900), (1200, 1200)])
def test_foreman_timeout_coerces_silently(
    blueprints: Path, caplog: pytest.LogCaptureFixture, value: object, expected: int
) -> None:
    _write_defaults(blueprints, {"foreman_timeout": value})
    with caplog.at_level(logging.DEBUG):
        result = get_foreman_timeout()
    assert result == expected
    assert type(result) is int
    assert caplog.records == []


@pytest.mark.parametrize("value", [True, False])
def test_foreman_timeout_rejects_bool(blueprints: Path, value: bool) -> None:
    _write_defaults(blueprints, {"foreman_timeout": value})
    with pytest.raises(ValueError, match=r"defaults\.foreman_timeout"):
        get_foreman_timeout()


@pytest.mark.parametrize("value", ["not-a-number", None, [1, 2]])
def test_foreman_timeout_rejects_malformed(blueprints: Path, value: object) -> None:
    _write_defaults(blueprints, {"foreman_timeout": value})
    with pytest.raises(ValueError, match=r"defaults\.foreman_timeout"):
        get_foreman_timeout()


# --- Claude effort -----------------------------------------------------------------------------


def test_get_default_claude_effort_no_defaults(blueprints: Path) -> None:
    _write(blueprints, "defaults:\n")
    assert get_default_claude_effort() is None


def test_claude_effort_levels_constant() -> None:
    assert CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")


@pytest.mark.parametrize(
    "text",
    [
        "defaults:\n  claude_model: c\n",
        "defaults:\n  claude_effort: null\n",
        'defaults:\n  claude_effort: ""\n',
    ],
)
def test_claude_effort_unset_returns_none(blueprints: Path, text: str) -> None:
    _write(blueprints, text)
    assert get_default_claude_effort() is None


def test_claude_effort_no_file_returns_none(blueprints: Path) -> None:
    assert get_default_claude_effort() is None


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_claude_effort_valid_levels(blueprints: Path, level: str) -> None:
    _write_defaults(blueprints, {"claude_effort": level})
    assert get_default_claude_effort() == level


def test_claude_effort_unknown_level_raises(blueprints: Path) -> None:
    _write_defaults(blueprints, {"claude_effort": "extreme"})
    with pytest.raises(ValueError, match=r"defaults\.claude_effort") as excinfo:
        get_default_claude_effort()
    assert str(excinfo.value) == (
        f"Invalid defaults.claude_effort 'extreme'. Allowed levels: {CLAUDE_EFFORT_LEVELS}"
    )


# --- Recovery config ---------------------------------------------------------------------------


def test_recovery_config_values(blueprints: Path) -> None:
    _write_defaults(blueprints, {"api_retry_max": 5, "api_retry_base_delay_seconds": "7",
                                 "usage_limit_wait_cap_minutes": 45})
    recovery = get_recovery_config()
    assert isinstance(recovery, RecoveryConfig)
    assert recovery.api_retry_max == 5
    assert recovery.api_retry_base_delay_seconds == 7
    assert recovery.usage_limit_wait_cap_minutes == 45


_MISSING = object()


@pytest.mark.parametrize("key", RECOVERY_KEYS)
@pytest.mark.parametrize("bad", [_MISSING, "", None, True, False, "abc", [1, 2]])
def test_recovery_config_rejects_bad_values(blueprints: Path, key: str, bad: object) -> None:
    defaults = dict(VALID_RECOVERY)
    if bad is _MISSING:
        del defaults[key]
    else:
        defaults[key] = bad
    _write_defaults(blueprints, defaults)
    with pytest.raises(ValueError, match=key) as excinfo:
        get_recovery_config()
    assert f"defaults.{key}" in str(excinfo.value)


# --- Shipped workflow.yaml ---------------------------------------------------------------------


def test_shipped_workflow_yaml_satisfies_every_accessor(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (SHIPPED_BLUEPRINTS / "personas" / "workflow.yaml").is_file()
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(SHIPPED_BLUEPRINTS))
    config = load_workflow_config()
    assert isinstance(config.get("defaults"), dict)
    assert isinstance(get_default_claude_model(), str)
    assert isinstance(get_default_gemini_model(), str)
    assert isinstance(get_foreman_timeout(), int)
    assert get_default_claude_effort() in (*CLAUDE_EFFORT_LEVELS, None)
    recovery = get_recovery_config()
    assert all(isinstance(v, int) for v in recovery)
