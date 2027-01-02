# Command reference

This page is for looking up the framework's three scripts: their usage, options, exit codes and warnings. The README's [Architecture](../README.md#architecture) explains how the scripts fit into a build, and [Scripts: plan and build one directive](scripts.md) runs them in order.

The scripts are in `modules/orchestrator/scripts/`. Run them on your machine with `poetry run python3`, from the root of your `directive-loop` checkout. If `DELTA_FRAMEWORK_ROOT` is set, they use the checkout it names instead, whatever the current directory (see [Configuration](../README.md#configuration)).

## `init.py`: create a target project

```
init.py --name NAME [--template TEMPLATE] [--source PATH] [--no-runtime]
```

Creates a target project in `data/<name>/`: a copy of the template with the project name filled in, the `blueprints/` and `scaffold/` directories, and an empty `.env`. It then runs `git init` and makes no commit.

- **Always pass `--no-runtime`.** Without it, `init.py` also tries to start the target's container, and fails with exit `1` because the new `.env` doesn't set `HOST_PROJECT_ROOT` yet. Set it in the target's `.env`, then start the container yourself.
- **`--template`** names the template, a directory under `scaffold/`. The default is `epoch-framework`.
- **`--source PATH`** takes the template, `blueprints/` and `scaffold/` from another repository's checkout, such as a project that keeps its own, instead of this one. It records that path in the target's `.ai/source_root`.

```bash
poetry run python3 modules/orchestrator/scripts/init.py --name my-app --no-runtime
```

## `plan.py`: turn a directive into milestones

```
plan.py --directive PATH --build NAME [--dry-run]
```

Writes one `MILESTONE_<N>.md` per milestone to `data/<name>/.ai/milestones/`, with an overview of the plan, `MILESTONE_PLAN_<directive>.md`, beside them. It also keeps the prompt each milestone was written from, under `.ai/synthesis/`. When it finishes, it prints `Thread: <uuid>`, the ID you pass to `foreman.py`. It exits `0` once the milestones are written, and `1` if planning fails.

- **`--dry-run`** checks the inputs and creates the milestones directory, without calling a model.
- **A directive whose file name starts with `SD_` and a number,** the framework's own naming, must have a `.golden.md` file beside it.
- **`--project`** is the old name for `--build`. Both `plan.py` and `foreman.py` refuse it with exit `2` and the hint `did you mean --build <name>?`.

```bash
poetry run python3 modules/orchestrator/scripts/plan.py --directive data/my-directive.md --build my-app
```

**How a plan runs.** The planner writes the milestones in parallel and makes up to three attempts at each one. It doesn't retry a response that was cut off at the model's output limit. If any milestone fails, the planner keeps none of the run's milestone files; the overview and the prompts stay. New milestones are numbered after any that already exist. To see why a milestone came out as it did, open the prompt it was written from, `.ai/synthesis/MILESTONE_<N>.prompt.md`. The planner's instructions, which every milestone shares, are in `SYSTEM.md` beside it.

### Planner warnings

The planner can't tell whether a milestone is correct, but it can detect some common problems, and it logs a warning for each one it finds.

Three checks run in every plan. Before any milestone is written, the planner warns when removing the `@produces:` tags (see [Its directives](../README.md#its-directives)) would change a regex literal or a code span in the text it reads. After the milestones are written, it looks for two things. The first is the heading `## Carried from the directive` in the planner's own text. Only the framework writes that heading, so the planner's copy is dropped with everything after it, and the warning gives the line and how many lines were dropped. The second is tests that a later milestone is likely to break:

- a test that expects a placeholder method to raise `NotImplementedError`, which breaks once a later milestone implements the method;
- a test that asserts a name doesn't exist, which breaks once a later milestone adds it;
- a test that checks that a name is unused in part of the code by searching the source text, not by testing behavior, which breaks once a later milestone uses the name for something else.

The other checks need a `.golden.md`. The planner appends to each milestone its golden entry and the contract text that entry names, and the first two checks compare that appended text with what the model wrote. The checks look for anything lost or changed between the directive and the milestones:

- a milestone line states a phrase plainly where the appended text states that phrase only after NOT, NEVER or "(not". The line may have lost the directive's negation;
- a milestone gives a function a return type other than every one that the contract or the appended text states for that function. The warning lists the types they do state. Only the outer type is compared, so `list[str]` against `list[int]` is not flagged;
- a `.contract.md` section reaches no milestone. This check runs only when the golden maps sections to milestones, and it skips the sections the golden lists under `**Gate sections:**`.

**Where the warnings are kept.** Besides the terminal, each plan run writes every warning to `.ai/synthesis/WARNINGS.md` in the build, as it is given. Each directive gets its own section there, headed with the directive's file name and closed with the number of warnings, or with the error that stopped the run. A later plan run adds its sections after the earlier ones.

## `foreman.py`: build the milestones

```
foreman.py --thread UUID --build NAME [options]
```

Runs the milestones in order, starting after the last one recorded in the target's checkpoint, `.ai/foreman_state.json`, and stops at the first problem.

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
| `1` | A phase failed, the commit check failed, or an invocation timed out. The checkpoint stays on the last good milestone. An invalid thread UUID, a build directory that does not exist, an invalid build name or a bad `--phase1-model-map` also exits `1`, before anything runs. A second Foreman started on a build that one is already running also exits `1`, and leaves the running one alone. |
| `2` | Paused, not failed: a usage limit, or an operator review the agent requested. Re-run the same command to resume. An option the parser rejects, such as `--project` or a missing `--build`, also exits `2`, before anything runs. |

```bash
poetry run python3 modules/orchestrator/scripts/foreman.py --thread 123e4567-e89b-12d3-a456-426614174000 --build my-app
```

**Retries and usage limits.**

- **A temporary API error** is retried up to three times. By default, the retries wait 10, 30 and 90 seconds.
- **A usage limit that resets within 60 minutes.** When Claude Code gives the reset as a relative time, such as "resets in 20 minutes", the Foreman waits for it and tries again, at most twice for each Claude Code call. The 60 minutes is `usage_limit_wait_cap_minutes` in `workflow.yaml`.
- **Any other usage limit,** including one given as a clock time, such as "resets at 3pm", pauses the build and leaves the checkpoint where it was (exit `2`).

The Foreman appends each milestone's start and end to the target's event log, `.claude/<thread-id>.jsonl`.
