# Quickstart: build the to-do app

The example is [`deltafoundry-ai/todo-cli`](https://github.com/deltafoundry-ai/todo-cli): a small
command-line to-do list in Python, kept with its directive and its own Project Architect. You make
your own copy, then take one build through [the whole cycle](../README.md), from the plan to a tagged release.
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

## 1. Install Directive Loop and its console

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

## 2. Make your copy of the to-do app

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

## 3. Meet the architect

```bash
deltactl session architect --project ../todo-cli
```

This opens a Claude Code session with your copy's Project Architect. Ask it what the directive
prescribes, or ask for a change: it drafts the amendment, you decide, and it commits it. A first
run can leave the directive as it is: the build then rebuilds the app from the directive alone.

If you intend to release your build, ask the architect to raise the version now. A build keeps the
version it starts with.

## 4. Create a build and plan it

```bash
deltactl init todo-1 --source ../todo-cli
deltactl plan --build todo-1 --directive ../todo-cli/.ai/_directives/SD_01_Todo_CLI.md
```

`init` creates the build, a new Git repository at `data/todo-1`, from your copy's template. `plan`
has the planner turn the directive into milestones, in `data/todo-1/.ai/milestones/`. Read them:
they are what the coding agent will work from.

## 5. Let `next` lead

```bash
deltactl next --build todo-1
```

`next` reads what the build has left behind and prints each stage, which ones are done, whose step
comes next, and the command that starts it. Run it after every step below. A role's session started
out of turn is refused.

Each session below is one step. When the role says its step is done, leave the session (`/exit`):
you are back in the same terminal, where you run `next` again.

## 6. Review the plan

```bash
deltactl session architect --build todo-1    # it records the planner's warnings and writes the reviewer's brief
deltactl session reviewer --plan todo-1      # the Adversarial Reviewer reads the milestones against the directive
deltactl session architect --build todo-1    # it answers each finding with you
```

The reviewer's report lands in your copy's `.ai/reports/` as `AR_MODE1_PREREVIEW_todo-1.md`. A
finding can mean fixing a milestone, or amending the directive and planning again.

## 7. Build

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

## 8. Check and review the build

```bash
deltactl session architect --build todo-1    # it writes and runs the gate, and prepares the review
deltactl session reviewer --build todo-1     # the build review
```

The gate runs the built app against the directive's own checks, and its report is
`GATE_SD_01_Todo_CLI_todo-1.md`. The build review reads the code and tests the tests, by planting
small bugs and checking that a test fails. This is the longest step.

## 9. Close the build, then release it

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

**Your own project.** Directive Loop has no tool yet that sets up a project like this one, with its
own directive and Project Architect.
