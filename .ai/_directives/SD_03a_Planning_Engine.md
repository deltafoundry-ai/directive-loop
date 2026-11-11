# Strategic Directive: Planning Engine (SD-03a)

This file is the directive's front door. `plan.py` loads it, and its filename stem locates the two
files that hold the directive:

| File | Holds |
|---|---|
| `SD_03a_Planning_Engine.contract.md` | The prescription: interfaces, requirements, proscriptions and acceptance criteria, including the operator gate (§7.2). The planner slices it by section for each milestone. |
| `SD_03a_Planning_Engine.golden.md` | The milestone structure: the milestone list and the coverage maps that assign contract sections to milestones. The planner injects it into every milestone prompt. |

## Goal

Implement the **Planning Pipeline** (Strategic Directive → Lead Systems Engineer → Milestone Files): the Plan CLI and the planning agent that turn a strategic directive into milestone specifications, which the SD-03b Foreman executes.

**Epoch 3a** — Turn a directive into milestones.
