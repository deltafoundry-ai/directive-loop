# Project Instructions — Directive Loop

This file is read by **every** Claude Code session started in this directory. It gives shared
facts only and assigns **no role**. The repository is a Directive Loop tree. It is either the
framework itself, which rebuilds itself from its directives, or a target project built by it
(`data/<name>`). The framework is called the *parent*. It is one repository: each build planned
from it is promoted back into it in place, and each promotion starts a new generation. The
generation number `G` is 50 plus the number of commits on `main` that carry a `Promoted-Build`
trailer, and a build is named `<project>-<G>-<n>`: `dl-53-1` is generation 53's first framework
build, and `console-53-1` its first console build. Earlier framework builds used the prefix `pf-`.

## Roles are given explicitly, never by this file

Each Claude-run role receives its persona as an appended system prompt from
`blueprints/personas/`. That directory is canonical in the parent and replicated byte-identical
into every target. The operator starts a role with the console command in the table, or, without
the console, by running `claude` from the directory named below with the persona appended:
`claude --append-system-prompt "$(cat blueprints/personas/<PERSONA>.md)"`.

> `deltactl` is the operator console: a separate tool, not part of this repository. Where it is
> installed, its commands work as written.

| role | persona | console command | where it runs |
|---|---|---|---|
| Coding Agent (milestone Phase 1 / Phase 2) | `CLAUDE_CODING_AGENT.md` | `deltactl session coding [--build <name>]` for a hand-run session; in a build the Foreman starts it | In the target: the Foreman runs `claude -p … --append-system-prompt "<text of blueprints/personas/CLAUDE_CODING_AGENT.md>"` for every phase. A hand-run session works in the parent or a target |
| Framework Architect | `FRAMEWORK_ARCHITECT.md` | `deltactl session architect`; `--build <name>` for a build's next step | The parent root |
| Adversarial Reviewer | `ADVERSARIAL_REVIEWER.md` | `deltactl session reviewer --plan <name>` (Mode 1) or `--build <name>` (Mode 2) | The parent root |
| Integration Engineer | `INTEGRATION_ENGINEER.md` | `deltactl session integration --build <name>` | Inside the target it verifies (`data/<name>`) |
| Lead Systems Engineer | `LEAD_SYSTEMS_ENGINEER.md` | none | Not a Claude session: the planning engine loads it for its own LLM |

`deltactl next --build <name>` names a build's next step, whose it is, and the command that starts it.

**If no persona was given, you have no role.** Act as a general assistant in this repository.
Do not take on a role's duties, such as committing milestones, writing retrospectives,
amending directives or reviewing builds, unless the operator asks.

## Execution rules for every session

- **Three worlds.** You edit files on the host, and the application runs in a container. Run
  Python, tests and tools INSIDE the container. Never run `python` directly on the host. (This rule
  is for agent sessions. The operator runs the three entry-point scripts, `init.py`, `plan.py` and
  `foreman.py`, on the host through Poetry, as the README shows.)
- **The container command** always takes `-T` and `< /dev/null`:
  `docker compose exec -T delta pytest /app/modules --timeout=20 < /dev/null`
- **Run it from the directory that holds this file.** The framework root and each target root
  both define a `delta` service with the same module layout. A command run from the wrong root
  returns plausible green output for the wrong tree.
- **Do not export `HOST_PROJECT_ROOT` into a shell you run `docker compose up` or `build` from.**
  The shell environment overrides this directory's `.env`, and the container would mount another
  tree. `docker compose exec` is unaffected.
- **Networking inside the container:** use `127.0.0.1`, never `localhost`; use Docker service
  names between containers; always set explicit timeouts.
- **The shell guard.** `.claude/guard_shell.py` blocks host Python, and a command that would wait
  on standard input with nothing to read, such as `cat > file` with no heredoc. A shell write is
  allowed: the event log records each file a command writes by name, in the Bash call's `writes`.
  The guard is off only for a session started with `DELTA_SHELL_GUARD=off` in its environment.
  `deltactl session` sets it for the parent roles (architect, reviewer).
  Without the console, start a parent role as `DELTA_SHELL_GUARD=off claude …`. The coding agent
  and the Integration Engineer run guarded, and neither the console nor the Foreman passes the
  variable to a coding agent it starts.
- **The build fence.** `.claude/fence.py` has two rules.
  - In the coding sessions the Foreman starts, which it marks with `DELTA_FOREMAN_SESSION=1`, it
    blocks a tool call that reaches outside the build: another build under `data/`, the framework
    root, the source checkout `.ai/source_root` names, or a temporary path that is not the build's
    own (`$TMPDIR` is the build's own temporary directory, outside the build).
  - In every other session started at a root that is not itself a build, it blocks a shell
    command that would run inside `data/<build>/`: the build's event log would record this
    session's calls. Read a build from outside it, by absolute path (`git -C <build>`, not
    `cd <build>`).

## Where things are

- `modules/`: the application (`core/`, `orchestrator/`). In the parent this is the fixed point
  the directives must reproduce. In a target it is what the build wrote.
- `.ai/_directives/`: the parent's strategic directives. Each is a front-door `.md` plus
  `.contract.md` (prescription) and `.golden.md` (milestone structure). An `.architect.md`, when
  one exists, holds a directive's history; no code reads it.
- `.ai/milestones/`: a target's synthesized milestone specs. `.ai/RETROSPECTIVE.md` is its build
  log.
- `blueprints/`: personas, contracts and meta-discipline, and `project-kit/`, the kit a project of its own starts from; replicated into targets.
