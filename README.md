# Directive Loop

Spec-driven development with an outer loop. Directives generate the specs, AI agents build the code, and each build's findings refine the directives.

<p align="center">
  <img src="assets/directive-spec-code.svg" alt="Directives, Specs, Code Loop" width="640" />
</p>

Directive Loop builds your project's code from its directives. A directive is the source of truth for the project. It is a Markdown document that an AI agent writes and maintains, and every change to it is yours to decide. It pins down the exact interfaces, values and forbidden approaches, and leaves the rest open on purpose. From there, AI agents do the work. A planner turns the directives into milestones, an ordered series of specifications, and a coding agent writes and tests the code for each milestone in turn. When the code has to change, the change goes into the directive, and the milestones are planned again from it.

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

## Quickstart

The real project is a to-do app, [`deltafoundry-ai/todo-cli`](https://github.com/deltafoundry-ai/todo-cli): a small command-line to-do list in Python, kept with its directive and its own Project Architect. You make your own copy, start every step yourself and finish with a tagged release; in our run, the build took about 1 hour 20 minutes from its creation to its close. [Quickstart: build the to-do app](docs/quickstart.md) has every step, and lists what you need first, including a Google API key for the planner and Claude Code signed in to a Claude subscription.

The to-do app began as a one-shot: Claude Code wrote it from a single prompt in 76 seconds, with the same model and effort as the builds, and its 22 tests pass. Seven plans and five builds later, its latest release has none of the eight problems a user could hit in the one-shot. The cycles took about 7 hours 15 minutes from plan to close, and the coding agent spent about 8 minutes of that writing the code and tests. The [replay report](https://github.com/deltafoundry-ai/todo-cli/blob/main/.ai/reports/REPORT_todo-replay.md) gives each finding and its cost, for you to weigh.

For a smaller run, [Scripts: plan and build one directive](docs/scripts.md) takes one directive through the framework's scripts by hand, with no console, architect or reviewer.

## Key Concepts

| Term | Meaning |
|---|---|
| **Directive** | The project's source of truth. The Project Architect writes and maintains it, and you decide every change. |
| **Milestone** | One specification in the plan's ordered series, in its own file (`MILESTONE_<N>.md`). The coding agent builds and tests each in turn. |
| **Bounding box** | What a milestone requires, forbids and tests. Inside it, the coding agent is free to choose. |
| **Generation** | One complete rebuild of a project's code from its directives, kept as the project's next version. Each generation is planned from the directives as amended after the one before. The to-do app has had five since its one-shot. |
| **Target project** | Another name for a build: a new Git repository under `data/<name>/`, with its own container, where the code is written and tested. In the Quickstart, `data/todo-1`. |
| **Planner** | Turns the directives into milestones (`plan.py`). It uses a Gemini model. |
| **Foreman** | The build runner (`foreman.py`). It gives each milestone to the coding agent in two passes, commits the result and records a checkpoint. |
| **Thread** | A UUID, kept in `data/threads.db`, that ties a planning run to the build runs after it. The console passes it for you; you need it only when you run the scripts yourself. |
| **Retrospective** | Each milestone's entry in the build's `.ai/RETROSPECTIVE.md`, where the coding agent declares its choices. |
| **Operator review** | A pause the coding agent can request after a milestone. The milestone is committed, the build stops with exit code `2`, and running it again continues from the next milestone. |

## Architecture

In each build, the console runs two of the framework's scripts in turn:

```
directive
   │  deltactl plan → plan.py (a Gemini model)
   ▼
.ai/milestones/MILESTONE_<N>.md
   │  deltactl run → foreman.py (Claude Code, two passes)
   ▼
a commit and a .ai/RETROSPECTIVE.md entry per milestone
```

The pipeline above is the **inner loop**: one build, the part the framework runs for you. In the tagline's words, directives generate the specs and AI agents build the code. The Foreman takes the milestones in order, and for each one the coding agent writes the code and its tests, runs them in the build's container and writes its retrospective entry. The Foreman then commits the milestone.

```mermaid
flowchart TD
    DIR[("Directive")]
    MS["Milestones"]
    BLD["Built code, tests<br/>and retrospective entries"]
    FND["Findings and<br/>declared choices"]
    NEXT(["Promoted: the project's next generation"])

    DIR -->|"inner loop: plan"| MS
    MS -->|"Adversarial Reviewer: plan review<br/>you and the architect: fix the milestones<br/>inner loop: build"| BLD
    MS -.->|"or amend the directive and plan again"| DIR
    BLD -->|"Project Architect: the gate, with you<br/>Adversarial Reviewer: build review"| FND
    FND -->|"close packet: you decide each amendment,<br/>the architect commits it"| DIR
    FND -->|"the architect promotes the build"| NEXT
```

The diagram above is the **outer loop**, the tagline's last clause: each build's findings refine the directives. The directive changes at two points. After the plan review, you and the architect can amend it and plan again (the dashed path). After the build review, the close packet answers each finding and each declared choice, and you decide each amendment. The next build is planned from the directive as amended, and a build that the architect promotes is kept as the project's next generation. The to-do app was planned seven times: two plans took the dashed path, and the other five were built and promoted, so the app has five generations.

| Path | Role |
|---|---|
| `modules/core/src/app/core/` | Planner agent (`agents/engineering.py`), Gemini client (`llm_factory.py`, on the `google-genai` SDK), settings reader (`config_loader.py`), SQLite thread store (`persistence.py`), subprocess helpers for Claude Code and `docker exec` (`tools.py`). |
| `modules/orchestrator/src/app/orchestrator/` | Target bootstrap (`bootstrap.py`), build runner (`foreman.py`), event log (`observability.py`). |
| `modules/orchestrator/scripts/` | The command-line entry points: `init.py`, `plan.py`, `foreman.py`, and `check_carry.py`, which checks that a directive's `*Carry:*` references resolve against its contract. |
| `blueprints/personas/` | The agents' instructions as Markdown, plus `workflow.yaml` for runtime settings. |
| `scaffold/` | The template a new target project is copied from. |

### Planning

`plan.py` turns a directive into milestones. A directive takes one of two forms.

- **One file**, like the one in the [scripts walkthrough](docs/scripts.md). The planner outlines the milestones, or takes the outline the directive includes, and writes each milestone from that outline, not from the directive's full text. This form has been tested far less than the split form, so your review of the milestones is the main check.
- **Split into three files**, as the framework's own directives and the Quickstart's to-do app are: the directive, a `<name>.golden.md` that outlines the milestones, and a `<name>.contract.md` that holds the exact requirements. Every milestone receives the whole golden. When the golden maps contract sections to milestones, each milestone also receives the sections it covers, plus the sections every milestone shares. The golden lists those on a `**Global sections:**` line, and planning stops with an error if the golden maps sections but has no such line. Without a map, no milestone receives contract text, and the planner logs a warning. Even then, a contract item that the golden names on a `*Carry:*` line is copied into its milestone. The split form also lets the planner detect more losses (see [warnings](docs/commands.md#planner-warnings)).

### Building

For each milestone not yet built, `foreman.py` takes four steps:

1. **Implements.** The first pass, Phase 1, runs Claude Code in the target project with the coding agent's instructions. It writes the code and tests, runs them in the target's container, and stops without committing.
2. **Finalizes.** The second pass, Phase 2, is a separate Claude Code invocation that writes the retrospective entry.
3. **Commits.** The Foreman itself writes the milestone's single commit, `feat: MILESTONE_<N> - <title>`, and checks that it is at `HEAD`. The title comes from the milestone's heading, cut to 60 characters; without a heading, the subject is `feat: MILESTONE_<N>`. Neither pass commits.
4. **Checkpoints.** The Foreman records the milestone in `.ai/foreman_state.json` and amends the commit to include that file, so a re-run starts after the milestone.

### Where things run

The three scripts run on your machine. The Foreman has to, because it launches Claude Code, which the framework's container doesn't have. The framework's own tests run in that container, and the coding agent runs the target's tests in the target's container.

## Command Reference

The [command reference](docs/commands.md) gives the usage, options and exit codes of `init.py`, `plan.py` and `foreman.py`, with the planner's warnings and the Foreman's retries.

## Configuration

The framework reads its keys from `.env` at the root of your checkout, and its models, timeouts and retry policy from `blueprints/personas/workflow.yaml`, which holds their current values. `.env` needs two keys:

- `GOOGLE_API_KEY`, for the planner. A missing key raises an error, and `GEMINI_API_KEY` alone isn't enough.
- `HOST_PROJECT_ROOT`, the full path of your checkout, which the framework's container uses to mount it. Nothing checks this one (see the [Quickstart's step 1](docs/quickstart.md#1-install-directive-loop-and-its-console)).

Claude needs no key: the coding agent is Claude Code, signed in to your Claude subscription. A required setting missing from `workflow.yaml` also raises an error, instead of falling back to a default.

**A target's own `.env`.** Each target project has its own `.env`, which `init.py` creates empty. Before you start the target's container, set `HOST_PROJECT_ROOT` there to the target's own full path.

**Which checkout.** When `DELTA_FRAMEWORK_ROOT` is set, the three scripts create and find target projects in the checkout it names, whatever the current directory. The console reads the same variable, which is why the [Quickstart's step 1](docs/quickstart.md#1-install-directive-loop-and-its-console) sets it.

**Model providers.** The planner always uses Google Gemini: `gemini_model` in `workflow.yaml` chooses which Gemini model, not the provider. Supporting another provider would take code changes in `agents/engineering.py`, which names the provider, and in `llm_factory.py`, which rejects any other with `Unknown provider`. The coding agent is always Claude Code.

## Working on the framework itself

Directive Loop is built by its own loop. Its code in `modules/` is built from the directives in `.ai/_directives/`, and each rebuild that is kept becomes a new generation.

### Its directives

The framework's directives are written for the agents that build from them, not for a human reader. The planner reads them, and the coding agent receives parts of them in each milestone. Their length and density are set by what measurably helps those agents carry each requirement into the milestones, so they read as a working specification of the whole system, not as documentation.

They also carry markers from the project's development record. The markers point to builds, reviews and notes that are not published:

- build names such as `cde-42-8`, and amendment numbers such as `#251`;
- `@incident:` tags, which also tell the planner to keep the passage word for word;
- `@produces:` tags, which mark a requirement whose arrival in the milestones is measured by `deltactl eval anchors`. That command belongs to the console, [deltactl](https://github.com/deltafoundry-ai/deltactl), which has its own repository. The planner removes these tags before the model writes each milestone.

The markers stay until a measured comparison shows that removing them doesn't make planning worse.

### Its tests

The framework's tests run in its container, not on your machine:

```bash
docker compose exec -T delta pytest /app/modules --timeout=20 < /dev/null                        # full suite
docker compose exec -T delta pytest /app/modules/core/tests/test_persistence.py --timeout=20 < /dev/null   # one file
```

- **Always pass `-T` and `< /dev/null`,** or the command can hang in a non-interactive shell.
- **Inside the container,** address services at `127.0.0.1`, not `localhost`.
- **Source edits take effect at once,** because `modules/` is mounted into the container. After changing `modules/core/pyproject.toml`, `modules/orchestrator/pyproject.toml` or their lock files, rebuild with `docker compose up -d --build`. After changing the root `pyproject.toml`, re-run `poetry install`, which installs the scripts' dependencies on your machine.

No test calls a live model or starts a real build.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
