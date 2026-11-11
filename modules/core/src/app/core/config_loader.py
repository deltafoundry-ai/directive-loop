"""Workflow configuration loader and accessors for ``blueprints/personas/workflow.yaml``."""
import logging
from collections import namedtuple
from typing import Any

from app.core.utils import resolve_blueprints_dir

logger = logging.getLogger(__name__)

CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

RecoveryConfig = namedtuple(
    "RecoveryConfig",
    ["api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes"],
)


def load_workflow_config() -> dict:
    """Return the parsed workflow.yaml mapping, or {} when absent, empty or not a mapping.

    A ``yaml.YAMLError`` from a malformed file propagates to the caller.
    """
    try:
        import yaml
    except ImportError:
        return {}

    blueprints_dir = resolve_blueprints_dir()
    workflow_path = blueprints_dir / "personas" / "workflow.yaml"
    if not workflow_path.is_file():
        return {}

    parsed = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        logger.warning(
            "workflow.yaml at %s parsed to %s, not a mapping; treating it as empty.",
            workflow_path,
            type(parsed).__name__,
        )
        return {}
    return parsed


def _require_workflow_key(key: str) -> Any:
    """Read `defaults.<key>` from workflow.yaml; raise ValueError if missing or empty.

    Mirrors `_require_env` (§4.6) — fail-loud-by-default; zero silent-false-PASS
    exposure on workflow configuration. Per cde-38-12 SD-01 PA-1-SD01 (fourth-
    generation cde-31-10 SD-01 incident class).
    """
    defaults = load_workflow_config().get("defaults") or {}
    if key not in defaults or defaults[key] is None or defaults[key] == "":
        raise ValueError(
            f"workflow.yaml is missing required key 'defaults.{key}'. "
            f"Edit blueprints/personas/workflow.yaml to set 'defaults.{key}'."
        )
    return defaults[key]


def get_default_claude_model() -> str:
    """Return defaults.claude_model; raises ValueError when missing or empty."""
    return _require_workflow_key("claude_model")


def get_default_gemini_model() -> str:
    """Return defaults.gemini_model; raises ValueError when missing or empty."""
    return _require_workflow_key("gemini_model")


def get_default_claude_effort() -> str | None:
    """Return defaults.claude_effort, or None when unset; raises ValueError on an unknown level."""
    defaults = load_workflow_config().get("defaults") or {}
    value = defaults.get("claude_effort")
    if value is None or value == "":
        return None
    if value not in CLAUDE_EFFORT_LEVELS:
        raise ValueError(
            f"Invalid defaults.claude_effort {value!r}. Allowed levels: {CLAUDE_EFFORT_LEVELS}"
        )
    return value


def get_foreman_timeout() -> int:
    """Return defaults.foreman_timeout as an int; raises ValueError when missing or malformed."""
    value = _require_workflow_key("foreman_timeout")
    if isinstance(value, bool):
        raise ValueError(f"Expected int for defaults.foreman_timeout, got bool: {value}")
    try:
        return int(value)
    except (ValueError, TypeError):
        raise ValueError(f"Invalid integer for defaults.foreman_timeout: {value}")


def _require_workflow_int(key: str) -> int:
    """Return defaults.<key> as an int; raises ValueError naming the key when missing or malformed."""
    value = _require_workflow_key(key)
    if isinstance(value, bool):
        raise ValueError(f"Expected int for defaults.{key}, got bool: {value}")
    try:
        return int(value)
    except (ValueError, TypeError):
        raise ValueError(f"Invalid integer for defaults.{key}: {value}")


def get_recovery_config() -> RecoveryConfig:
    """Return the build-recovery settings from workflow.yaml as a RecoveryConfig namedtuple."""
    return RecoveryConfig(
        api_retry_max=_require_workflow_int("api_retry_max"),
        api_retry_base_delay_seconds=_require_workflow_int("api_retry_base_delay_seconds"),
        usage_limit_wait_cap_minutes=_require_workflow_int("usage_limit_wait_cap_minutes"),
    )
