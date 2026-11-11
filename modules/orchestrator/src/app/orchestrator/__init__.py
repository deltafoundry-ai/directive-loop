"""Delta Orchestrator - Workflow Management"""

import importlib
from typing import Any

_LAZY_IMPORTS: dict[str, str] = {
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


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        target = _LAZY_IMPORTS[name]
        return getattr(importlib.import_module(target), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = sorted(_LAZY_IMPORTS)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_IMPORTS))
