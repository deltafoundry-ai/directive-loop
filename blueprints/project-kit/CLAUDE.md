# Project Instructions — __PROJECT__

This file is read by **every** Claude Code session started in this directory. It gives shared
facts only and assigns **no role**. The repository is `__PROJECT__`: __DESCRIPTION__ It is a
Directive Loop project with its own directives, ledger and architect, built from its directives by
Directive Loop (`deltactl init <build> --source <checkout> --template __TEMPLATE__`). A build is
made in a Directive Loop checkout, under its `data/`, never here. A finished build is promoted back
into this repository as one commit.

## Roles are given explicitly, never by this file

Each Claude-run role receives its persona as an appended system prompt from
`blueprints/personas/`. The operator starts a role with the console command in the table, or,
without the console, by running `claude` from the directory named below with the persona appended:
`claude --append-system-prompt "$(cat blueprints/personas/<PERSONA>.md)"`.

> `deltactl` is the operator console: a separate tool, not part of this repository. Where it is
> installed, its commands work as written.

| role | persona | console command | where it runs |
|---|---|---|---|
| Project Architect | `PROJECT_ARCHITECT.md` | `deltactl session architect --project <checkout>`; `--build <build>` for a build's next step | This repository's root |
| Coding Agent (milestone Phase 1 / Phase 2) | `CLAUDE_CODING_AGENT.md` | none: the Foreman starts it in a build | In the build: the Foreman runs `claude -p … --append-system-prompt "<text of the build's blueprints/personas/CLAUDE_CODING_AGENT.md>"` for every phase. `init --source` copies `blueprints/` from this repository into the build |

The planner and the Adversarial Reviewer for a build are Directive Loop's. `deltactl next --build
<build>` names a build's next step, whose it is, and the command that starts it.

**If no persona was given, you have no role.** Act as a general assistant in this repository.
Do not take on a role's duties, such as amending the directive, editing the ledger, writing a
retrospective or reviewing a build, unless the operator asks.

## Execution rules for every session

- **Host-direct.** There is no container. The package is installed editable in `.venv/` with its
  `dev` extra. Run Python as `.venv/bin/python` and the suite as `.venv/bin/pytest`, never the
  system `python` or `python3`, which lacks the package's dependencies.
  Setup: `python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'`.
- **Run them from the directory that holds this file.** A build has the same layout and its own
  `.venv/`. A command run from the wrong root returns plausible green output for the wrong tree.
- **Give every command that reads standard input its input:** a file, a pipe, a heredoc, or
  `< /dev/null`. A command left waiting on standard input hangs until the tool times out.
- **Always set explicit timeouts** on anything that can wait: a subprocess, a network call, a
  server started by hand.
- **Other repositories are not edited from here.** A change another repository must make is a
  request file left uncommitted in that repository's `.ai/reports/` (`REQUEST___PREFIX___<topic>.md`).
- **Read a build from outside it,** by absolute path (`git -C <build>`, never `cd <build>`): a
  shell inside a build writes this session's tool calls into the build's event log. This
  repository's `.claude/fence.py` refuses a shell command that would run inside one of this
  project's builds: a `data/<name>/` whose `.ai/source_root` names this repository. Its hook runs
  `.venv/bin/python`, so it is on once setup has made `.venv/`.
- **The build fence.** In a build, `.claude/fence.py` blocks a coding agent's tool call that
  reaches outside its build, this repository included, and a temporary path that is not the
  build's own (`$TMPDIR`). It is on in the coding sessions the Foreman starts, which it marks with
  `DELTA_FOREMAN_SESSION=1`.

## Where things are

- `__PACKAGE__/`: the application. `tests/`: its suite. Both are what the last promoted build
  wrote; until the first promotion, `tests/` holds `test_parent_only.py` and whatever the
  repository held before.
- `pyproject.toml`: the package, its dependencies, its `dev` extra and the pytest configuration.
- `.ai/_directives/`: the project's directives. Each is a front-door `.md` plus `.contract.md`
  (prescription, with the gate in §7.2 and the interface in §9) and `.golden.md` (milestone
  structure). An `.architect.md`, when one exists, holds a directive's history; no code reads it.
- `.ai/AGILE_LEAF_LEDGER.md` and `.ai/DECLARATION_BACKLOG.md` (the backlog is created by the first
  `deltactl harvest`).
- `.ai/reports/`: the architect's and the reviewer's reports, and requests from other repositories
  (`REQUEST_<sender>_<topic>.md`).
- `scaffold/__TEMPLATE__/`: the template a build starts from.
- `blueprints/personas/`: this project's personas, replicated into every build.
- `hard-assets.toml`: how promotion and release treat each tracked path.
