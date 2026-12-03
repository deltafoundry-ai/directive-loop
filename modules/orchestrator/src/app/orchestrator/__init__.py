"""Delta Orchestrator - Workflow Management

Public engine symbols resolve lazily so importing the package pulls in no
container-only dependency. Resolution is never cached in the package namespace.
"""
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

__all__ = sorted(_LAZY_IMPORTS)


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        module = importlib.import_module(_LAZY_IMPORTS[name])
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_IMPORTS))
