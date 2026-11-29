# Strategic Directive: Execution Engine (SD-03b)

This file is the directive's front door. `plan.py` loads it, and its filename stem locates the two
files that hold the directive:

| File | Holds |
|---|---|
| `SD_03b_Execution_Engine.contract.md` | The prescription: interfaces, requirements, proscriptions and acceptance criteria, including the operator gate (§7.2). The planner slices it by section for each milestone. |
| `SD_03b_Execution_Engine.golden.md` | The milestone structure: the milestone list and the coverage maps that assign contract sections to milestones. The planner injects it into every milestone prompt. |

## Goal

Implement the **Foreman Execution Engine** (Milestone Discovery → Claude CLI Invocation → Observability Logging) — the execution half of the Delta autonomous build system. The Foreman reads the milestone plan produced by the SD-03a Planning Engine and executes each milestone sequentially via the Claude CLI, with per-milestone observability logging and cursor-tracked progress.

**Epoch 3b** — Turn milestones into a built, committed, self-recovering target.

## Reading this directive

The contract and golden files are written for the agents that build from them: the planner reads them, and the coding agent receives parts of them in each milestone. They are dense by design. Build names such as `cde-42-8`, amendment numbers such as `#251`, and `@incident:` tags refer to the project's development record, which is not published. The planner's instructions tell it to keep `@incident:` passages word for word, so those markers stay.
