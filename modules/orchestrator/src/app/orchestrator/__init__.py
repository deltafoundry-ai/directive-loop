"""Delta Orchestrator - Workflow Management

Bootstrap symbols are exported lazily. This module imports only the standard
library at module scope; ``__getattr__`` resolves every access afresh and never
caches the result, so patches at ``app.orchestrator.bootstrap.<name>`` take effect.
"""
import importlib
from typing import Any

_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
    "log_event": "app.orchestrator.observability",
    "MILESTONE_START": "app.orchestrator.observability",
    "MILESTONE_END": "app.orchestrator.observability",
    "run_foreman": "app.orchestrator.foreman",
    "discover_milestones": "app.orchestrator.foreman",
}

__all__ = sorted(_LAZY_IMPORTS)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_IMPORTS))


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        return getattr(importlib.import_module(_LAZY_IMPORTS[name]), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
