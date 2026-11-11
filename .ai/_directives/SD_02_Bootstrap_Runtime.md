# Strategic Directive: Bootstrap Runtime (SD-02)

This file is the directive's front door. `plan.py` loads it, and its filename stem locates the two
files that hold the directive:

| File | Holds |
|---|---|
| `SD_02_Bootstrap_Runtime.contract.md` | The prescription: interfaces, requirements, proscriptions and acceptance criteria, including the operator gate (§7.2). The planner slices it by section for each milestone. |
| `SD_02_Bootstrap_Runtime.golden.md` | The milestone structure: the milestone list and the coverage maps that assign contract sections to milestones. The planner injects it into every milestone prompt. |

## Goal

Implement the **Bootstrap System** that enables new Target projects to be spawned from predefined blueprint templates. This transforms the Delta Framework from a standalone intelligence stack into a project factory — capable of initializing, configuring, and launching isolated target environments via Docker Socket.

**Epoch 2** — Give the brain hands: spawn a Target project and bring its runtime up.
