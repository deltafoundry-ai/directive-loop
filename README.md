# Directive Loop

Spec-driven development with an outer loop. Directives generate the specs, AI agents build the code, and each build's findings refine the directives.

<p align="center">
  <img src="assets/directive-spec-code.svg" alt="Directives, Specs, Code Loop" width="640" />
</p>

Directive Loop builds your project's code from its directives. A directive is a Markdown document that you write and maintain, and it is the source of truth for the project. It pins down the exact interfaces, values and forbidden approaches, and leaves the rest open on purpose. From there, AI agents do the work. A planner turns the directives into milestones, an ordered series of specifications, and a coding agent writes and tests the code for each milestone in turn. When the code has to change, the change goes into the directive, and the milestones are planned again from it.

Coding agents are now fast enough that writing the code for a milestone is a bounded, mechanical step. Like a continuous-integration job, it runs within set limits, and it can be run again whenever its input changes. The hard work moves to either side of that step: deciding exactly what to build, and checking that what was built is what was decided. Both depend on the directive. The coding agent works only from its milestone, so the directive the milestones come from has to say precisely what is wanted. And the planner never sees the code, so a fix made only in the code is missing from the next plan.

> [!NOTE]
> When the code and the directive disagree, the code is wrong, even if it runs. The fix goes into the directive.

You take each build through six steps, on a project that has its own repository and a Project Architect: a Claude Code session, with instructions written for your project, that maintains the directives with you.

1. **Plan.** The planner turns the directives into milestones. Each draws a bounding box for the coding agent: what it requires, what it forbids, and the tests that must pass. Inside the box, the agent is free to choose.
2. **Review the plan.** Turning directives into milestones is not exact, so a separate agent, the Adversarial Reviewer, reads the milestones against the directives. You and the architect then fix the milestones, or amend the directives and plan again.
3. **Build.** The build runner hands each milestone to the coding agent in two passes. The first writes the code and its tests, with stand-ins for anything outside the code, and runs them. The second writes a retrospective entry that declares every choice the agent made beyond the milestone's text. The build runner then commits the milestone, and the agent can pause the build for your review.
4. **Verify.** The directive's gate runs the same code against the real thing: an AI model, other programs, the machine's own settings. The architect runs what it can from its terminal, and you run the rest by hand.
5. **Review the build.** The reviewer reads the built code and tests the tests, breaking copies of the code on purpose to see whether the tests notice.
6. **Amend.** You and the architect amend the directives from the findings, and the next build is planned from them. Not every declared choice becomes an amendment: the bounding box leaves some free on purpose.

```mermaid
sequenceDiagram
    actor O as Operator
    participant A as Project Architect
    participant P as Planner
    participant R as Adversarial Reviewer
    participant B as Coding agent

    O->>P: plan the directives
    P-->>A: milestones
    A->>R: brief
    R-->>A: plan review
    Note over O,A: fix the milestones, or amend the directives and plan again
    O->>B: run the build
    B-->>A: code, tests, retrospectives
    Note over O,A: verification gates
    A->>R: brief
    R-->>A: build review, with mutation testing
    Note over O,A: amend the directives
```

Five roles share the work, as the table below shows. The framework starts the planner and the coding agent when you plan and build. You start the architect and the reviewer yourself, each in its own Claude Code session, and you carry the work between them. The agents never start each other, and they hand work on only as files. The reviewer works from the architect's written brief. At both reviews, the decisions are yours.

| Role | Its job | Started by | Its instructions |
|---|---|---|---|
| You, the operator | Decide what is built, and what changes after each review | — | — |
| Project Architect | Maintains the directives with you, writes the reviewer's brief, runs the gate | You, in Claude Code | Written for your project |
| Planner (a Gemini model) | Turns the directives into milestones | The framework, when you plan | Supplied by the framework |
| Coding agent (Claude Code) | Builds and tests each milestone | The build runner, when you build | Supplied by the framework |
| Adversarial Reviewer | Reviews the plan and the build | You, in Claude Code | Supplied by the framework |

No person reviews the code line by line. Your attention goes to the directives, and to the evidence each build produces: the two reviews, the gate, and the choices the coding agent declared. Where the evidence shows a gap, you and the architect close it in the directives, and the next build is checked the same way.

In the Quickstart below, you take one build of a real project through all six steps, and see that evidence for yourself.

## Quickstart: build the to-do app

The example is [`deltafoundry-ai/todo-cli`](https://github.com/deltafoundry-ai/todo-cli): a small
command-line to-do list in Python, kept with its directive and its own Project Architect. You make
your own copy, then take one build through the whole cycle, from the plan to a tagged release.
Each build rebuilds the app's code and tests from the directive, and the two reviews and the gate
check what was built.

You start every step yourself. After each step, the console names the next one and whose it is: yours, the architect's or the reviewer's. The architect and the reviewer each take their step in a Claude Code session, which you leave when the step is done. In our run, the build took about 1 hour 20 minutes from its creation to its close. The coding agent spent about two minutes of that writing the code and tests for both milestones. The longest step was the build review, at about 21 minutes.

**Prerequisites**

- Docker with Docker Compose
- Python 3.13 and [Poetry](https://python-poetry.org/) 2.0 or later
- Git, and a GitHub account for your copy of the to-do app
- A Google API key. The planner always uses a Gemini model to write the milestones.
- The Claude Code command-line tool, signed in to your Claude subscription (run `claude` once and
  log in). The coding agent, the architect and the reviewer all run in Claude Code, so usage and
  limits are the subscription's.

### 1. Install Directive Loop and its console

```bash
git clone https://github.com/deltafoundry-ai/directive-loop.git
cd directive-loop
poetry install
cp .env.example .env        # then set GOOGLE_API_KEY and HOST_PROJECT_ROOT
mkdir -p data               # the container mounts it; create it as yourself first
docker compose up -d --build
docker compose exec -T delta pytest /app/modules --timeout=20 < /dev/null
```

`HOST_PROJECT_ROOT` is the full path of this checkout (run `pwd` here to see it). In `.env`:

```
HOST_PROJECT_ROOT=/Users/you/directive-loop
```

> [!WARNING]
> Set `HOST_PROJECT_ROOT` in `.env` before `docker compose up`, and don't `export` it in your shell,
> where it would override `.env`. Nothing checks the value: if it is empty or wrong, the container
> quietly mounts the wrong folders.

A healthy install ends with every test passing. Then install `deltactl`, the console that runs each
step of the cycle, and point it at this checkout:

```bash
cd ..
git clone https://github.com/deltafoundry-ai/deltactl.git
cd deltactl && python3 -m venv .venv && .venv/bin/pip install -e . && cd ..
export PATH="$PWD/deltactl/.venv/bin:$PATH"
export DELTA_FRAMEWORK_ROOT="$PWD/directive-loop"
deltactl --help              # its last lines name the framework root it will use
```

### 2. Make your copy of the to-do app

On GitHub, open [`deltafoundry-ai/todo-cli`](https://github.com/deltafoundry-ai/todo-cli) and
choose **Use this template**, then clone your new repository beside the other two:

```bash
git clone https://github.com/<you>/todo-cli.git
cd todo-cli
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' && .venv/bin/pytest
cd ..
```

The copy holds the app, its directive in `.ai/_directives/`, its Project Architect in
`blueprints/personas/`, and in `.ai/reports/` the records of every build that made it. Those
records are worked examples of what your own build will produce.

From here on, run every `deltactl` command from the `directive-loop` folder:

```bash
cd directive-loop
```

### 3. Meet the architect

```bash
deltactl session architect --project ../todo-cli
```

This opens a Claude Code session with your copy's Project Architect. Ask it what the directive
prescribes, or ask for a change: it drafts the amendment, you decide, and it commits it. A first
run can leave the directive as it is: the build then rebuilds the app from the directive alone.

If you intend to release your build, ask the architect to raise the version now. A build keeps the
version it starts with.

### 4. Create a build and plan it

```bash
deltactl init todo-1 --source ../todo-cli
deltactl plan --build todo-1 --directive ../todo-cli/.ai/_directives/SD_01_Todo_CLI.md
```

`init` creates the build, a new Git repository at `data/todo-1`, from your copy's template. `plan`
has the planner turn the directive into milestones, in `data/todo-1/.ai/milestones/`. Read them:
they are what the coding agent will work from.

### 5. Let `next` lead

```bash
deltactl next --build todo-1
```

`next` reads what the build has left behind and prints each stage, which ones are done, whose step
comes next, and the command that starts it. Run it after every step below. A role's session started
out of turn is refused.

Each session below is one step. When the role says its step is done, leave the session (`/exit`):
you are back in the same terminal, where you run `next` again.

### 6. Review the plan

```bash
deltactl session architect --build todo-1    # it records the planner's warnings and writes the reviewer's brief
deltactl session reviewer --plan todo-1      # the Adversarial Reviewer reads the milestones against the directive
deltactl session architect --build todo-1    # it answers each finding with you
```

The reviewer's report lands in your copy's `.ai/reports/` as `AR_MODE1_PREREVIEW_todo-1.md`. A
finding can mean fixing a milestone, or amending the directive and planning again.

### 7. Build

```bash
deltactl run --build todo-1 --model <model> --effort high
```

Each milestone is coded, tested and committed in `data/todo-1`, with the subject
`feat: MILESTONE_<N> - <title>`. For this app, writing the code takes about two minutes. Watch it from another
terminal with `deltactl follow todo-1`. A new terminal doesn't have step 1's settings: in it, go to
the folder that holds the three checkouts and run the two `export` lines again, then
`cd directive-loop`.

> [!CAUTION]
> The build runner starts Claude Code with permission prompts turned off
> (`--dangerously-skip-permissions`), inside the build's directory on your machine. Run it only
> where you are comfortable giving an AI agent write access.

### 8. Check and review the build

```bash
deltactl session architect --build todo-1    # it writes and runs the gate, and prepares the review
deltactl session reviewer --build todo-1     # the build review
```

The gate runs the built app against the directive's own checks, and its report is
`GATE_SD_01_Todo_CLI_todo-1.md`. The build review reads the code and tests the tests, by planting
small bugs and checking that a test fails. This is the longest step.

### 9. Close the build, then release it

```bash
deltactl session architect --build todo-1    # the close packet, then promotion and the release
```

The close packet answers each review finding and each choice the coding agent declared: amended,
declined, or deferred. You decide each amendment. Then, in the same session, the architect promotes
the build into your copy with `deltactl promote satellite`, checks the promoted tree, and releases
it with `deltactl promote release`, each command with its dry run first. If `next` still names the
architect afterwards, start its session again.

Promotion commits the build's code to your copy's `main`, and the release commits the published
files to a `release` branch, tagged (here `v0.2.0`, the version from step 3). The architect never
pushes. Publishing is yours:

```bash
deltactl promote publish --tag v0.2.0 --remote origin --repo ../todo-cli --dry-run
deltactl promote publish --tag v0.2.0 --remote origin --repo ../todo-cli
git -C ../todo-cli push origin main
```

`publish` pushes the release branch and its tag together. It doesn't push `main`, so on GitHub your
copy's default branch shows the template until you push `main` yourself.

The next build starts from the amended directive.

The to-do app began as a one-shot: Claude Code wrote it from a single prompt in 76 seconds, with the same model and effort as the builds, and its 22 tests pass. Seven plans and five builds later, its latest release has none of the eight problems a user could hit in the one-shot. The cycles took about 7 hours 15 minutes from plan to close, and the coding agent spent about 8 minutes of that writing the code and tests. The [replay report](https://github.com/deltafoundry-ai/todo-cli/blob/main/.ai/reports/REPORT_todo-replay.md) gives each finding and its cost, for you to weigh.

**Your own project.** Directive Loop has no tool yet that sets up a project like this one, with its
own directive and Project Architect.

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
