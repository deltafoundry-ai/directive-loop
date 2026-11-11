# Strategic Directive: Gate Fixture — Planning-Pipeline Probe (SD-GATE)

**Target Scope:** **[Backend Only]**

> **This is a GATE FIXTURE, not a real directive.** It is the fixed input for SD-03a §7.2
> and SD-03b §7.2. Copy it to `data/test-directive.md` in Pre-Gate Setup; `data/` is
> git-ignored, which is why the fixture is tracked here instead. Do NOT extend it to
> exercise more surface — the gate measures the pipeline, and a fixture that varies between
> operators makes the measurement vary with it.

## 1. Project Goal

Verify that the planning pipeline turns a directive into milestone files, persists a thread,
and writes a plan overlay. One small module with unit tests is the whole deliverable.

## 2. Target Scope

**[Backend Only]** — `modules/core/` only. No CLI, no orchestrator surface, no Docker changes.

## 3. Implementation Strategy

One milestone. Ship the implementation and its unit tests together.

## 4. Core Requirements

### 4.1 Probe Module (`gate_probe.py`)

*   **Location:** `modules/core/src/app/core/gate_probe.py`
*   **Function:** `clamp(value: float, low: float, high: float) -> float` — returns `low` when
    `value < low`, `high` when `value > high`, and `value` otherwise. Raises `ValueError`
    when `low > high`.
*   Pure function: standard library only, no I/O, no module-level state, no imports from
    other `app.*` modules. Full type hints and a one-line docstring.

### 4.2 Unit Tests

*   **Location:** `modules/core/tests/test_gate_probe.py`
*   Cover the nominal path, both clamp branches, the pass-through case, and the `ValueError`
    path. No `subprocess`, no filesystem, no network.

## 5. Acceptance Criteria

1.  `from app.core.gate_probe import clamp` succeeds.
2.  `docker compose exec -T delta pytest /app/modules/core/tests/test_gate_probe.py --timeout=20 < /dev/null` passes.
3.  The full suite remains green.
