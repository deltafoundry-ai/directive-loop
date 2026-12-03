# Directive Loop

Spec-driven development with an outer loop. Directives generate the specs, AI agents build the code, and each build's findings refine the directives.

<p align="center">
  <img src="assets/directive-spec-code.svg" alt="Directives, Specs, Code Loop" width="640" />
</p>

## Quickstart

**Prerequisites**

- Docker with Docker Compose
- Python 3.13 and [Poetry](https://python-poetry.org/) 2.0 or later, on the machine that will run builds
- A Google API key. The planner always uses Google Gemini to write the milestones.
- The Claude Code command-line tool, signed in to your Claude subscription (run `claude` once and log in), on the same machine. The coding agent uses that subscription, so usage and limits are the subscription's.

**Set up and check the install**

```bash
poetry install
cp .env.example .env        # then set GOOGLE_API_KEY and HOST_PROJECT_ROOT
mkdir -p data               # the container mounts it; create it as yourself first
docker compose up -d --build
docker compose exec -T delta pytest /app/modules --timeout=20 < /dev/null
```

`HOST_PROJECT_ROOT` is the absolute path of this checkout on your machine. Set it in `.env`, not by exporting it in your shell, and before `docker compose up`: nothing checks it, and if it is empty the container mounts the wrong paths. A healthy install ends with every test passing. The three scripts below run on your machine, from this directory. Tests run in the container.

**Run your first build**

1. Create a target project. It is a new Git repository under `data/`. Always pass `--no-runtime`; the next step starts its container.

   ```bash
   poetry run python3 modules/orchestrator/scripts/init.py --name my-app --no-runtime
   ```

2. Start the target's container. Set `HOST_PROJECT_ROOT` in `data/my-app/.env` to the absolute path of `data/my-app` on your machine, then:

   ```bash
   (cd data/my-app && docker compose up -d --build)
   ```

3. Write a directive to `data/my-directive.md`, then plan. A directive is a Markdown file. The planner requires no particular headings, but it needs enough to build from: a goal, a scope, exact requirements and acceptance criteria. This one is small enough to try:

   ```markdown
   # Directive: Slugify

   ## Goal
   Add a function that turns a title into a URL-safe slug.

   ## Scope
   Backend only: `modules/core/` of the target. No new dependencies.

   ## Requirements
   - `slugify(title: str) -> str` in `modules/core/src/app/core/slugify.py`.
   - Lowercase the text. Treat only the ASCII letters and digits as alphanumeric. Replace each run of other characters with one hyphen, and strip leading and trailing hyphens.
   - Raise `ValueError` when the result would be empty.
   - Standard library only, with full type hints.
   - Unit tests in `modules/core/tests/test_slugify.py` cover ordinary titles, repeated punctuation and the error case.

   ## Acceptance criteria
   1. `from app.core.slugify import slugify` succeeds.
   2. `slugify("Hello, World!")` returns `"hello-world"`.
   3. The tests pass in the target's container.
   ```

   The planner prints a thread ID and writes milestone files to `data/my-app/.ai/milestones/`:

   ```bash
   poetry run python3 modules/orchestrator/scripts/plan.py --directive data/my-directive.md --build my-app
   ```

4. Review the milestones before you build them. Read any warnings the planner printed (for a directive like this one, each names the milestone it concerns), then read each `data/my-app/.ai/milestones/MILESTONE_<N>.md` against your directive. Look for a requirement that is missing, a test the directive asked for that the milestone dropped, or a value the directive never stated. Fix a loss by editing the milestone file: the build hands the coding agent the file as it is on disk. If the same loss keeps coming back, add the missing detail to the directive so the next plan carries it.

   For a directive written as one file, like this one, the planner works from an outline of the milestones, either one embedded in the directive or one it drafts, and generates each milestone from that outline, not from the directive's full text. It can check only the milestone text, so your review is the main check. The framework's own directives are each split into a contract and a milestone outline, which also lets the planner warn about dropped tests and requirements that reach no milestone (see [Architecture](#architecture)); the one-file form has been tested far less. To see why a milestone came out as it did, `data/my-app/.ai/synthesis/` holds the prompt it was generated from: `MILESTONE_<N>.prompt.md`, with the system prompt every milestone shares in `SYSTEM.md`.

5. Build the milestones, using the thread ID from step 3. Add `--dry-run` to preview the order without building anything:

   ```bash
   poetry run python3 modules/orchestrator/scripts/foreman.py --thread <thread-id> --build my-app
   ```

Each finished milestone appears as a commit in `data/my-app` with the subject `feat: MILESTONE_<N> - <title>`.

> **Safety.** The build runner starts Claude Code with permission prompts turned off (`--dangerously-skip-permissions`), inside the target project's directory on your machine. Run it only where you are comfortable giving an AI agent write access.

## Key Concepts

| Term | Meaning |
|---|---|
| **Directive** | The outer layer: the structured document you maintain and the source of truth. It pins down exact interfaces, literals and forbidden approaches, and leaves the rest open on purpose. The milestones are generated from it. |
| **Milestone** | One in an ordered series, each built, tested and committed in turn. It is a file (`MILESTONE_<N>.md`), the unit of work, and the commit that finishes it. |
| **Bounding box** | What a milestone draws for the coding agent: what it requires, what it forbids, and the tests that must pass. Inside it, the agent is free to choose, and every choice that could change behavior is recorded. |
| **Generation** | A kept version of Directive Loop, built from the one before: the code that one complete rebuild from an empty foundation produces, once it is kept. Choices that should have been specified go back into the directives before the next generation. |
| **Target project** | The software being built: a Git repository under `data/<name>/` with its own container. |
| **Planner** | The step that turns a directive into milestone files. It uses a Gemini model. |
| **Foreman** | The build runner. It sends each milestone to Claude Code in two passes, commits the result and keeps a checkpoint. |
| **Thread** | A UUID, stored in `data/threads.db`, that ties a planning run to the build runs that follow it. |
| **Retrospective** | The entry each milestone adds to the target's `.ai/RETROSPECTIVE.md`, including the places where the agent had to infer something the milestone did not say. |
| **Operator review** | A pause the agent can request after a milestone, in one of three cases: the milestone contradicts itself or the code on a point that matters, an inference a later milestone will build on, or tests that pass for a reason the milestone did not intend. The milestone is committed, the Foreman exits with code `2`, and re-running it continues. |

## Architecture

```mermaid
flowchart TB
    subgraph OuterRing ["OUTER LAYER: Intent & Looping Directives"]
        direction TB
        Operator["Human Operator<br/>(Director / Governance)"]
        PA["Framework Architect<br/>(Claude Code — edits directives)"]
        Directive["Directives (.md)<br/>Source of Truth"]

        Operator -->|"directs"| PA
        PA -->|"maintains"| Directive

        subgraph MiddleRing ["MIDDLE LAYER: The Bounding Box"]
            direction TB
            LSE["Lead Systems Engineer<br/>(Stateless Gemini — plans specs)"]
            Spec["The Spec / Milestones<br/>(Prescriptions & Proscriptions)"]

            LSE -->|"synthesizes"| Spec

            subgraph InnerCore ["INNER CORE: Isolated Execution"]
                direction TB
                CodingAgent["Coding Agent<br/>(Claude Code — isolated)"]
                Code["Code & Tests<br/>(Containerized Target App)"]

                CodingAgent -->|"builds inside box"| Code
            end

            Spec -->|"bounds"| InnerCore
        end

        Directive -->|"input"| LSE
    end

    Code -.->|"evidence & discoveries refine"| Directive
```

```
directive ──► plan.py ──► .ai/milestones/MILESTONE_<N>.md ──► foreman.py ──► commits + retrospective
              (Gemini)                                          (Claude Code, two passes per milestone)
```

The system separates construction into two distinct loops:
- **The Inner Loop:** The Foreman and planner automate milestone generation and containerized implementation. Claude Code edits the target on the host and runs its tests inside the target's container, and the engine commits clean checkpoints.
- **The Outer Loop:** The human operator and the Framework Architect maintain the directives and read each build's retrospective. What a build had to infer, and the edge cases it met, are written back into the directives, so the next generation is built from a more complete source.

| Path | Role |
|---|---|
| `modules/core/src/app/core/` | Planner agent (`agents/engineering.py`), Gemini client (`llm_factory.py`, on the `google-genai` SDK), settings reader (`config_loader.py`), SQLite thread store (`persistence.py`), subprocess helpers for Claude Code and `docker exec` (`tools.py`). |
| `modules/orchestrator/src/app/orchestrator/` | Target bootstrap (`bootstrap.py`), build runner (`foreman.py`), event log (`observability.py`). |
| `modules/orchestrator/scripts/` | The command-line entry points: `init.py`, `plan.py`, `foreman.py`, and `check_carry.py`, which checks that a directive's `*Carry:*` references resolve against its contract. |
| `blueprints/personas/` | The agents' instructions as Markdown, plus `workflow.yaml` for runtime settings. |
| `scaffold/` | The template a new target project is copied from. |

**Planning.** A directive can have two files beside it: `<directive-name>.golden.md`, which gives the structure of the milestones, and `<directive-name>.contract.md`, which gives the exact requirements. `plan.py` gives every milestone the whole `.golden.md`. When the golden maps contract sections to milestones and names the sections every milestone shares, each milestone also receives the sections it covers plus the shared ones. The shared sections are required: a golden with coverage maps but no `**Global sections:**` line stops planning with an error. Without that map, no milestone prompt receives a contract excerpt, and the planner logs a warning; contract items that a golden routes with a `*Carry:*` line are still appended to their milestone files. Without a `.golden.md` file, the planner uses an outline embedded in the directive or drafts one itself.

**Reading the framework's own directives.** The directives in `.ai/_directives/` are the ones this repository is rebuilt from, and they are written for the agents that build from it rather than for a human reader. The planner reads them, and the coding agent receives parts of them inside each milestone. How long and dense they are is set by what measurably helps those agents carry each requirement into the milestones, not by what reads easily, so they hold the whole architecture as a working specification, not as documentation. They also carry markers from the project's development record: build names such as `cde-42-8`, amendment numbers such as `#251`, and `@incident:` tags point to builds, reviews and notes that are not published. Some of these markers do work for the planner. Its instructions treat an `@incident:` passage as one to keep word for word, and an `@produces:` tag marks a requirement whose arrival in the milestones is measured by the operator console's `deltactl eval anchors` (a separate tool, not in this repository); the planner removes `@produces:` tags before the model writes each milestone. The rest stay until a measured comparison shows that removing them doesn't make planning worse.

Milestones are written in parallel, with up to three attempts at each. A response cut off at the output limit is not retried. Planning is all-or-nothing: if any milestone fails, none of the milestone files are kept (the plan file and the archived prompts stay). New milestones are numbered after any that already exist.

The planner logs a warning for each loss it can detect, some before the milestones are written and the rest after:
- **Universal checks:** It scans every milestone the run writes for fragile assertions: a test that pins a placeholder method to `NotImplementedError`, which breaks as soon as a later milestone implements the real method; a test that asserts a name is absent, which breaks when a later milestone adds it; and a scoped absence checked by searching the source rather than by behavior, which breaks when a later milestone uses the name for something else.
- **Golden and contract checks:** When a `.golden.md` is provided, it warns if a milestone drops a test its golden entry names, and if a milestone refers the coding agent to directive text that the milestone file does not include, since the coding agent reads only its milestone. When the golden also maps the contract's sections to milestones, it warns about any `.contract.md` section that no milestone receives, except the sections the golden lists under `**Gate sections:**`. Before any milestone is written, it warns when removing the `@produces:` tags would change a regex literal or a code span in the text the planner reads.

**Building.** For each unprocessed milestone, `foreman.py`:

1. **Implements.** Phase 1 runs Claude Code in the target directory with the coding-agent persona. It writes the code and tests, runs them in the target's container, and stops without committing.
2. **Finalizes.** Phase 2 is a separate Claude Code invocation that writes the retrospective entry.
3. **Commits.** The engine itself writes the single `feat: MILESTONE_<N> - <title>` commit and checks that it is at `HEAD`. The title comes from the milestone's heading, cut to 60 characters; without a heading the subject is `feat: MILESTONE_<N>`. Neither phase commits.
4. **Checkpoints.** The engine records the milestone in `.ai/foreman_state.json` and amends the commit to include it, so a re-run starts after it.

Transient API errors are retried up to three times, waiting 10, 30 and 90 seconds by default. The Foreman waits out a usage limit only when Claude Code states a relative reset time, such as "resets in 20 minutes", that falls within 60 minutes by default (`usage_limit_wait_cap_minutes` in `workflow.yaml`), and at most twice for each Claude Code call. Any other usage limit, including a clock time like "resets at 3pm", pauses the build with the checkpoint untouched. Each milestone's start and end are appended to `.claude/<thread-id>.jsonl` in the target.

**Where things run.** The three scripts run on your machine. The Foreman has to, because it launches Claude Code, which the container does not have. The framework's own tests run in the framework container. The coding agent runs the target's tests inside the target's container.

**Model providers.** The planner is tied to Google Gemini in code; `gemini_model` in `workflow.yaml` chooses the model, not the provider. Supporting another planner provider means changing `agents/engineering.py`, which names the provider, and adding a branch to `llm_factory.py`, which raises `Unknown provider` for anything but `google` and `gemini`. The coding agent is always Claude Code.

## API Reference

All three scripts live in `modules/orchestrator/scripts/`. Run them from the repository root on your machine, with `poetry run python3`.

### `init.py` — create a target project

```
init.py --name NAME [--template TEMPLATE] [--source PATH] [--no-runtime]
```

Copies the template to `data/<name>/`, fills in the project name, copies in `blueprints/` and `scaffold/`, creates an empty `.env`, and runs `git init` without committing. Always pass `--no-runtime`. Without it, `init.py` tries to start the target's container, and on a new project that exits `1` because the `.env` it just created is empty. Set `HOST_PROJECT_ROOT` in the target's `.env`, then start the container yourself. The default template is `epoch-framework`. `--source` takes the template, `blueprints/` and `scaffold/` from another repository's root instead of this one, and records that root in the target's `.ai/source_root`.

```bash
poetry run python3 modules/orchestrator/scripts/init.py --name my-app --no-runtime
```

### `plan.py` — turn a directive into milestones

```
plan.py --directive PATH --build NAME [--dry-run]
```

Writes `MILESTONE_<N>.md` files and `MILESTONE_PLAN_<directive>.md` to `data/<name>/.ai/milestones/`, archives the prompts it used under `.ai/synthesis/`, and prints `Thread: <uuid>`. `--dry-run` validates the inputs and creates the milestones directory without calling any model. A directive whose file name starts with `SD_` and a number must have a `.golden.md` file beside it. Both `plan.py` and `foreman.py` refuse `--project`, the flag before version 2.0.0: it exits `2` with `did you mean --build <name>?`.

```bash
poetry run python3 modules/orchestrator/scripts/plan.py --directive data/my-directive.md --build my-app
```

### `foreman.py` — build the milestones

```
foreman.py --thread UUID --build NAME [options]
```

Runs every milestone after the checkpoint, in order, and stops at the first problem.

| Option | Default | Meaning |
|---|---|---|
| `--thread`, `--thread-id` | required | Thread UUID. An unknown UUID is added to the thread store. |
| `--build` | required | The target project's name: its directory under `data/`. |
| `--container` | `<build>-delta-1` | Container name recorded in the event log. It does not choose where tests run. |
| `--model` | `claude_model` in `workflow.yaml` | Claude model for both phases. |
| `--phase1-model` | the `--model` value | Model for Phase 1 only. |
| `--phase1-model-map` | none | JSON file mapping milestone numbers (or `"default"`) to Phase 1 models. |
| `--effort` | `claude_effort` in `workflow.yaml` | One of `low`, `medium`, `high`, `xhigh`, `max`. |
| `--phase1-effort` | the `--effort` value | Effort level for Phase 1 only. |
| `--timeout` | `foreman_timeout` in `workflow.yaml` | Seconds allowed for each Claude Code invocation. |
| `--dry-run` | off | Print the milestones that would run and exit. |

| Exit code | Meaning |
|---|---|
| `0` | All milestones are complete, or none were left to run. |
| `1` | A phase failed, the commit check failed, or an invocation timed out. The checkpoint stays on the last good milestone. An invalid thread UUID, a build directory that does not exist, an invalid build name or a bad `--phase1-model-map` also exits `1`, before anything runs. |
| `2` | Paused, not failed: a usage limit, or an operator review the agent requested. Re-run the same command to resume. An option the parser rejects, such as `--project` or a missing `--build`, also exits `2`, before anything runs. |

```bash
poetry run python3 modules/orchestrator/scripts/foreman.py --thread 123e4567-e89b-12d3-a456-426614174000 --build my-app
```

Add `--dry-run` to list the milestones that would run.

## Configuration

The framework reads its keys from `.env` at the repository root, and its models, timeouts and retry policy from `blueprints/personas/workflow.yaml`. Only `GOOGLE_API_KEY` and `HOST_PROJECT_ROOT` are required; Claude needs no key. `workflow.yaml` holds the current values. A missing `GOOGLE_API_KEY` or required `workflow.yaml` key raises an error instead of falling back. `HOST_PROJECT_ROOT` is not checked: set it before `docker compose up`.

## Development

The framework's tests run in the container. The three scripts run on your machine, because the Foreman needs your Claude Code login.

```bash
docker compose exec -T delta pytest /app/modules --timeout=20 < /dev/null                        # full suite
docker compose exec -T delta pytest /app/modules/core/tests/test_persistence.py --timeout=20 < /dev/null   # one file
```

Always pass `-T` and `< /dev/null`, or non-interactive shells can hang. Inside the container, address services at `127.0.0.1`, not `localhost`. The `modules/` directory is mounted into the container, so source edits take effect immediately. After changing `modules/core/pyproject.toml` or `modules/orchestrator/pyproject.toml`, or their lock files, rebuild with `docker compose up -d --build`. After changing the root `pyproject.toml`, re-run `poetry install`.

Tests never call a live model or start a real build.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
