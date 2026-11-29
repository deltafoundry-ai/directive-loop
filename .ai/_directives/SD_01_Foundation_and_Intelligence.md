# Strategic Directive: Foundation & Intelligence (SD-01)

This file is the directive's front door. `plan.py` loads it, and its filename stem locates the two
files that hold the directive:

| File | Holds |
|---|---|
| `SD_01_Foundation_and_Intelligence.contract.md` | The prescription: interfaces, requirements, proscriptions and acceptance criteria, including the operator gate (§7.2). The planner slices it by section for each milestone. |
| `SD_01_Foundation_and_Intelligence.golden.md` | The milestone structure: the milestone list and the coverage maps that assign contract sections to milestones. The planner injects it into every milestone prompt. |

## Goal

Initialize the **`delta-core`** module and implement the full intelligence stack: persistence, state management, LLM instantiation, configuration loading (Claude + Gemini model selection), the agent execution loop, workflow graph, package exports, and integration wiring. This transforms the scaffold into a functioning intelligence engine capable of LLM-powered agent orchestration.

**Epoch 1** — Establish the brain (State) and the nervous system (LLM routing).

## Reading this directive

The contract and golden files are written for the agents that build from them: the planner reads them, and the coding agent receives parts of them in each milestone. They are dense by design. Build names such as `cde-42-8`, amendment numbers such as `#251`, and `@incident:` tags refer to the project's development record, which is not published. The planner's instructions tell it to keep `@incident:` passages word for word, so those markers stay.
