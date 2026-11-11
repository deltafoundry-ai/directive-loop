# SD-90 Contract: Gate Fixture

## 1. Project Goal

Two pure functions in one module, each with its unit tests. Every section below carries one
marker token, and the gate checks which milestone prompt each marker reaches.

## 2. Shared Conventions

Marker: `GATE_MARK_GLOBAL`. Standard library only, full type hints, and a one-line docstring
per function. Module: `modules/core/src/app/core/gate_pair.py`. Tests:
`modules/core/tests/test_gate_pair.py`.

## 4. Requirements

### 4.1 Alpha

Marker: `GATE_MARK_ALPHA`. `double(value: int) -> int` returns `value * 2`.

### 4.2 Beta

Marker: `GATE_MARK_BETA`. `negate(value: int) -> int` returns `-value`.

### 4.3 Unmapped

Marker: `GATE_MARK_UNMAPPED`. No milestone covers this section.
