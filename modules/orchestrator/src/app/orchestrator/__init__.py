"""Delta Orchestrator - Workflow Management"""

import importlib
from typing import Any

# Public name -> absolute path of the module that defines it. Entries accumulate.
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


def __dir__() -> list[str]:
    """List the module's names together with the lazy exports."""
    return sorted(set(globals()) | set(_LAZY_IMPORTS))


def __getattr__(name: str) -> Any:
    """Resolve a lazy export from its source module on every access.

    The result is not cached, so a patch at the definition site is seen here.
    """
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(target), name)
