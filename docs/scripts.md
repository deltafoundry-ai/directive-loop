# Scripts: plan and build one directive

The [Quickstart](quickstart.md) takes one build through the whole cycle with the console, a Project Architect and both reviews. This run is smaller. You plan and build one directive, in one file, with the framework's own scripts. With no architect or reviewer, you write the directive and read the milestones yourself, and you see what the console does for you at each step. It needs only the install in the [Quickstart's step 1](quickstart.md#1-install-directive-loop-and-its-console).

Run every command from the root of your `directive-loop` checkout. If `DELTA_FRAMEWORK_ROOT` is set, as the Quickstart's step 1 sets it for the console, the scripts use the checkout it names instead, whatever the current directory.

1. Create a target project: a new Git repository under `data/`. Always pass `--no-runtime`, because the next step starts its container.

   ```bash
   poetry run python3 modules/orchestrator/scripts/init.py --name my-app --no-runtime
   ```

2. Start the target's container. The target has its own `.env`, which `init.py` leaves empty. Set `HOST_PROJECT_ROOT` in it to the full path of `data/my-app`, for example `HOST_PROJECT_ROOT=/Users/you/directive-loop/data/my-app`, then:

   ```bash
   (cd data/my-app && docker compose up -d --build)
   ```

3. Write a directive, then plan. A directive is a Markdown file. The planner requires no particular headings, but it needs enough to build from: a goal, a scope, exact requirements and acceptance criteria. This one is small enough to try. Save it as `data/my-directive.md`:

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

   Then plan. The planner writes the milestone files to `data/my-app/.ai/milestones/`:

   ```bash
   poetry run python3 modules/orchestrator/scripts/plan.py --directive data/my-directive.md --build my-app
   ```

   The last line the planner prints is the thread ID, which ties this plan to the build:

   ```
   Thread: <thread-id>
   ```

   Keep the ID for step 5. No file in the target records it, so copy it before you close the terminal.

4. Review the milestones before you build them. Read any warnings the planner printed, and check each `MILESTONE_<N>.md` against your directive for anything missing or invented. The build uses each file as it is on disk, so you can fix a milestone by editing it. A Claude Code session can also do the review for you. In the full cycle, the Adversarial Reviewer does it, and its instructions are in `blueprints/personas/ADVERSARIAL_REVIEWER.md`.

> [!CAUTION]
> The build runner starts Claude Code with permission prompts turned off (`--dangerously-skip-permissions`), inside the target project's directory on your machine. Run it only where you are comfortable giving an AI agent write access.

5. Build the milestones, using the thread ID from step 3. Add `--dry-run` to see the order without building anything.

   ```bash
   poetry run python3 modules/orchestrator/scripts/foreman.py --thread <thread-id> --build my-app
   ```

   Each finished milestone appears as a commit in `data/my-app`, with the subject `feat: MILESTONE_<N> - <title>`.

6. Check the result against the directive's acceptance criteria. The target's tests run inside its container, not on your machine:

   ```bash
   (cd data/my-app && docker compose exec delta pytest /app/modules)
   (cd data/my-app && docker compose exec delta python -c 'from app.core.slugify import slugify; print(slugify("Hello, World!"))')
   ```

   The first runs the target's tests, which should pass. The second imports `slugify` and should print `hello-world`.

   For each milestone, `data/my-app/.ai/RETROSPECTIVE.md` lists what the coding agent had to assume. In the full cycle, you and the architect weigh that list when you amend the directive.
