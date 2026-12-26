# Project Instructions — __PROJECT__ (a build)

This file is read by **every** Claude Code session started in this directory. It gives shared
facts only and assigns **no role**. This directory is a **build** of `__PROJECT__`: __DESCRIPTION__
The build is written from the project's directives, one milestone at a time, starting from an
empty package.

## Roles are given explicitly, never by this file

The one role that works in a build is the **Coding Agent**. The Foreman starts it for each
milestone's Phase 1 and Phase 2, with `blueprints/personas/CLAUDE_CODING_AGENT.md` appended as its
system prompt. When a prompt refers to "your persona", it means that file.

**If no persona was given, you have no role.** Act as a general assistant in this directory. Do
not take on the Coding Agent's duties, such as writing a milestone or a retrospective, unless the
operator asks.

## Execution rules for every session

- **Host-direct.** There is no container. The package is installed editable in `.venv/` with its
  `dev` extra. Run Python as `.venv/bin/python` and the suite as `.venv/bin/pytest`, never the
  system `python` or `python3`, which lacks the package's dependencies.
- **Run them from the directory that holds this file**, the build root. A command run from
  another root returns plausible green output for the wrong tree.
- **Give every command that reads standard input its input:** a file, a pipe, a heredoc, or
  `< /dev/null`. A command left waiting on standard input hangs until the tool times out.
- **Always set explicit timeouts** on anything that can wait: a subprocess, a network call, a
  server started by hand. The suite runs under pytest's `--timeout=20`.
- **Use `127.0.0.1`, never `localhost`.** A test serves no port unless its milestone says so.
- **This build's `.claude/` holds its own live event streams.** Nothing reads them as test data.
- **Scratch files go in `$TMPDIR`**, the build's own temporary directory, never in a fixed `/tmp`
  path.
- **The build fence.** `.claude/fence.py` blocks a coding agent's tool call that reaches outside
  this build, and a temporary path that is not the build's own. It is on in the coding sessions
  the Foreman starts, which it marks with `DELTA_FOREMAN_SESSION=1`.

## Where things are

- `__PACKAGE__/`: the application, as the milestones write it. `tests/`: its suite.
- `pyproject.toml`: the package, its dependencies, its `dev` extra and the pytest configuration.
- `.ai/milestones/MILESTONE_<N>.md`: each milestone's specification. `.ai/RETROSPECTIVE.md`: the
  build's log, one entry per milestone.
- `blueprints/personas/`: the personas, copied from the project at the build's start.
- `README.md` is a placeholder that `pyproject.toml` needs; the build does not edit it.
