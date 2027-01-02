# Plan: SD-03b Execution Engine

**Source:** SD-03b Contract `.contract.md` — source of truth for all prescriptions
(signatures, literals, amendment blocks, cross-directive
shared literals). This overlay carries milestone structure only; **when this
overlay and the Contract disagree on any prescriptive detail, follow the Contract.**

**Starting Number:** 20

**Global sections:** §1 + §2 + §3 + §5 + §6 + §7.1 + §8
**Gate sections:** §7.2

**Execution Phase:**

20. **M20 - Execution Tools (Covers Contract §4.6 + §4.10).**
    Implement `modules/core/src/app/core/tools.py` per §4.6 — the two async
    subprocess wrappers: `execute_command_in_container` (`asyncio.create_subprocess_exec`,
    `stdin=DEVNULL`, returns `(exit_code, stdout, stderr)`) and `invoke_claude_cli`
    (mandatory `--dangerously-skip-permissions` + `--model` flags, the optional trailing
    `effort: str | None = None` → `["--effort", effort]` after the model pair and omitted when
    `None` (amendment #237), `get_foreman_timeout()`
    default, `ANTHROPIC_API_KEY` strip, the `COMPOSE_*` strip (amendment #581), the tracing-var scrub +
    OTel negative-regression guards). §4.6 carries the load-bearing literals — follow it
    verbatim. **APPEND** the two tools as eager exports to `core/__init__.py` (§4.10).
    Unit tests co-located per §4.6.
    **Budget:** ~400 lines, ~300s.
    *Must-carry (amendment #249):* `invoke_claude_cli` gains a trailing `persona_file: str | None = None`. When set, it appends `["--append-system-prompt", <the file's text>]` after the model and effort flags, and raises `FileNotFoundError` BEFORE the spawn if the path is not a file. When `None`, no flag is added. REQUIRED tests (`test_persona_file_appends_content`, `test_missing_persona_raises_before_spawn`, `test_directory_persona_raises_before_spawn`, `test_persona_none_omits_flag`): all three cases.
    *Must-carry (amendment #340):* after the dead-OTel scrub, `invoke_claude_cli` pops every name for which `_is_calling_session_var(name)` holds: `_SHELL_GUARD_VAR = "DELTA_SHELL_GUARD"`, a name in `_CLAUDE_SESSION_VARS = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")`, or a name starting with `_CLAUDE_SESSION_PREFIX = "CLAUDE_CODE_"` that is not in `_CLAUDE_LOGIN_VARS = ("CLAUDE_CODE_OAUTH_TOKEN",)` (amendment #601). Do NOT strip by a broader prefix. REQUIRED property, not a test name: with `DELTA_SHELL_GUARD`, `CLAUDECODE`, `CLAUDE_PID`, `CLAUDE_EFFORT`, four `CLAUDE_CODE_*` names, `CLAUDE_CODE_SESSION_ID`, one ending `_TOKEN` and `CLAUDE_CODE_SESSION_TOKEN` among them (amendments #610, #638), and `CLAUDE_CODE_OAUTH_TOKEN` exported, none of the first eight reaches the child `env`, while `CLAUDE_API_KEY`, `CLAUDE_CONFIG_DIR` and `CLAUDE_CODE_OAUTH_TOKEN` do, and `os.environ` is untouched.
    *Must-carry (amendment #258):* both wrappers spawn with `start_new_session=True` and read output through `_communicate_or_kill_group`, which on timeout OR cancellation kills the process GROUP (`os.killpg(process.pid, signal.SIGKILL)`, `ProcessLookupError` caught) and reaps within `_REAP_TIMEOUT_SECONDS = 2` before re-raising — never a bare `process.kill()` + unbounded `process.wait()`. REQUIRED tests (`TestProcessGroupDiscipline`), three with a REAL subprocess whose background grandchild holds the pipes: `test_a_cli_hang_held_by_a_grandchild_is_bounded`, `test_a_container_command_hang_held_by_a_grandchild_is_bounded`, `test_cancelling_the_cli_kills_its_process_group`; and one, `test_both_wrappers_start_the_child_in_its_own_session`, which reads `start_new_session=True` from each wrapper's spawn call and needs no real process (amendment #631). The cancelling test cancels only after the call to `asyncio.create_subprocess_exec` has returned, never on a file the child writes, which can appear before that; a cancellation while the child is still being started is accepted, so do NOT add a guard for it (amendment #632). The first three count a zombie as dead, so they cannot see a missing reap: two more REQUIRED tests, mocked, on `_communicate_or_kill_group` directly, by property — with `communicate` timing out and `killpg` raising `ProcessLookupError`, the `asyncio.TimeoutError` re-raises, `killpg` was called once with `(pid, SIGKILL)` and `process.wait()` was awaited exactly once; and with a `process.wait()` that never returns and `_REAP_TIMEOUT_SECONDS` patched small, the error still re-raises promptly.
    *Must-carry (amendment #619):* REQUIRED test, mocked, on `_communicate_or_kill_group` directly (name not prescribed): with `communicate` raising `asyncio.CancelledError`, a `process.wait()` that never returns and `_REAP_TIMEOUT_SECONDS` patched small, `asyncio.CancelledError` propagates, never the reap's own timeout.
    *Must-carry (amendment #635):* a process that finishes in time is never killed. REQUIRED value, mocked, on `_communicate_or_kill_group` directly (name not prescribed): over a fake process whose `communicate` returns `(b"out", b"err")` within the timeout, the call returns exactly `(b"out", b"err")` and `os.killpg` is never called. Only a timeout or a cancellation kills the group.
    *Must-carry (amendment #428):* two REQUIRED tests, by value (names not prescribed): `_REAP_TIMEOUT_SECONDS == 2`, and `inspect.signature(execute_command_in_container).parameters["timeout"].default == 300`.
    *Must-carry (amendment #450):* REQUIRED, by value: `invoke_claude_cli` over a fake process exiting `1` with stdout `b"o"` and stderr `b"e"` returns exactly `(1, "o", "e")`; fakes that always exit `0` cannot see a dropped exit code.
    *Must-carry (amendment #461):* after the calling-session scrub, `invoke_claude_cli` pops every name in `_TRACING_VARS = ("TRACE_TO_LANGSMITH", "CC_LANGSMITH_API_KEY", "CC_LANGSMITH_PROJECT")`. Do NOT inject any tracing variable; `tools.py` has no logger. REQUIRED property, not a test name: with `PASSTHROUGH_PROBE` and the three `_TRACING_VARS` exported, none of the three reaches the child `env`, `PASSTHROUGH_PROBE` does with its value, and `os.environ` is untouched; and `_TRACING_VARS` equals that three-name tuple, by value (amendment #536).
    *Must-carry (amendment #640):* right after the `ANTHROPIC_API_KEY` pop, `invoke_claude_cli` pops every name in `_SECRET_VARS = ("GOOGLE_API_KEY",)`, by exact name, never by a prefix. REQUIRED property, not a test name: with `GOOGLE_API_KEY`, `GOOGLE_CLOUD_PROJECT` and `GOOGLE_API_KEY_X` exported, `GOOGLE_API_KEY` does not reach the child `env`, the other two do with their values, and `os.environ` still holds the key; and `_SECRET_VARS` equals that one-name tuple, by value.
    *Must-carry (amendment #462):* after the tracing scrub, `invoke_claude_cli` sets `env[_FOREMAN_SESSION_VAR] = "1"`, with `_FOREMAN_SESSION_VAR = "DELTA_FOREMAN_SESSION"`, whatever the copied environment held. REQUIRED property, not a test name: with the variable unset, and again exported as `"0"`, the child `env` holds `"1"` and `os.environ` keeps its value.
    *Must-carry (amendments #578, #579, #582):* after the Foreman-session mark, `invoke_claude_cli` sets `env["TMPDIR"]` to `_coder_tmpdir(project_path)`: `Path(_CODER_TMPDIR_ROOT) / f"{_CODER_TMPDIR_PREFIX}{slug}"`, with `_CODER_TMPDIR_ROOT = "/tmp"`, `_CODER_TMPDIR_PREFIX = "dl"` (never the old namespace name: a string holding it as a path segment stops `promote framework`, amendment #582), and `slug` the resolved project path with each character matching `[^A-Za-z0-9]` written as `-`; when the project directory exists it first makes that directory (`exist_ok=True`, never emptied). The directory is outside the project, never inside it: inside, a test's plain `tmp_path` directory would find the build's git repository. REQUIRED property, not a test name: `_coder_tmpdir("/Users/a b/my_proj.v2/data/x-56-1")` is `Path("/tmp/dl-Users-a-b-my-proj-v2-data-x-56-1")`; with the root pointed at a test directory and `TMPDIR` exported as `/tmp`, the child's `TMPDIR` EQUALS that root joined with `dl` and the slug of the resolved project path, that directory exists, `git rev-parse` in it fails as not a git repository, a second call keeps a file written there, another project gets another directory, and `os.environ` keeps `/tmp`; a relative `project_path` gives the slug of the resolved path; a missing project gets no directory made.
    *Must-carry (amendment #581):* right after the `HOST_PROJECT_ROOT` pop, `invoke_claude_cli` pops every key of the copied environment that starts with `_COMPOSE_PREFIX = "COMPOSE_"` (case-sensitive); `os.environ` is untouched. REQUIRED property, not a test name: `COMPOSE_PROJECT_NAME`, `COMPOSE_FILE`, `COMPOSE_PROFILES`, `COMPOSE_ENV_FILES` and `COMPOSE_X` exported are absent from the child `env` and unchanged in `os.environ`; `COMPOSEX`, `DOCKER_COMPOSE_X`, `MY_COMPOSE_PROJECT_NAME` and `compose_project_name` pass through.
    *Must-carry (amendment #521):* three REQUIRED values (names not prescribed). (1) Strict decoding on BOTH streams of BOTH wrappers: a fake process with stdout `b"ok"` and stderr `b"\xff"`, and one with stdout `b"\xff\xfe"`, each make `invoke_claude_cli` and `execute_command_in_container` raise `UnicodeDecodeError`. (2) Both wrappers call `_communicate_or_kill_group(process, timeout=timeout)`: with it patched, `execute_command_in_container("box", "x", timeout=7)` passes the keyword argument `timeout == 7`. (3) `_DEAD_OTEL_VARS` EQUALS `("CLAUDE_CODE_ENABLE_TELEMETRY", "OTEL_LOGS_EXPORTER", "OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_LOGS_EXPORT_INTERVAL", "OTEL_LOG_USER_PROMPTS")`, in that order.
    *Settled (amendment #622):* a live `invoke_claude_cli` run with an effort and a persona file is the gate's (§7.2 steps 10 and 16d), not a unit test's. The unit tests use real subprocesses and stubs and stay offline, so no live test is asked for or declared.

21. **M21 - Observability Event Logger (Covers Contract §4.7 + §4.10).**
    Implement `modules/orchestrator/src/app/orchestrator/observability.py` per §4.7 —
    `async def log_event(project_path, thread_id, event_type, payload) -> None` (FOUR parameters — no `logger`)
    (JSONL append to `{project_path}/.claude/{thread_id}.jsonl`). §4.7 carries the
    load-bearing literals: the **flat `**payload` spread schema** (NOT nested under
    `"payload"`), the UTC-ISO-8601 `Z`-suffix timestamp literal, the `MILESTONE_START` /
    `MILESTONE_END` event types, append-mode + failure-suppression. **APPEND** `log_event`
    to the orchestrator `_LAZY_IMPORTS` (absolute path) per §4.10 additive-enumeration.
    Unit tests co-located per §4.7 (incl. the flat-payload REQUIRED CLOSE TEST).
    **Budget:** ~250 lines, ~250s.
    *Must-carry (amendment #521):* `.claude/` is created with `mkdir(parents=True, exist_ok=True)`. REQUIRED value (name not prescribed): with `project_path = <tmp>/a/b`, neither directory existing, `log_event(project_path, <thread>, "E", {})` creates `<tmp>/a/b/.claude/<thread>.jsonl`.
    *Must-carry (amendment #635):* the timestamp separates date and time with `T` (§4.7). REQUIRED value (name not prescribed): a logged entry's `timestamp` fullmatches `\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z`. `datetime.fromisoformat` reads a space there too, so a parse cannot be this test.
    *Settled (amendment #622):* the parent's lazy-export test pins `_LAZY_IMPORTS`'s keys as a subset (`<=`), so an append here does not break it. If a build's earlier test pins them as a closed set, widen it to a subset in the same step, keeping its other checks; the append is prescribed, so the widening needs no declaration. M22 appends too.

22. **M22 - Foreman Engine Core (Covers Contract §4.8.1 + §4.8.2 + §4.8.4 + §4.8.5 + §4.8.7 + §4.10).**
    Implement the **structure and discovery machinery** of
    `modules/orchestrator/src/app/orchestrator/foreman.py` per §4.8 — **library-only**
    (no `__main__`/CLI). This milestone builds the engine scaffold and everything
    exercisable **without** a live Phase 1/2 invocation; the live execution body is the
    pinned module-level **`_run_milestone(...)`** seam built by M26 (M22 declares + CALLS it
    from the loop, does NOT implement it — §4.8.3 is M26's, Method decomposition, amendment #210).
    **Test-ownership proscription (`@incident: cde-41-2 P-6`): M22 MUST NOT write the
    `run_foreman` integration tests** (the B-1 read-miss persistence test, the B-2
    timeout-propagation test) — those drive a FULL `run_foreman` end-to-end, which requires
    M26's `_run_milestone` execution body, so they live in **M27**'s `test_foreman.py` surface
    (the B-5 cross-CLI resolver-agreement test is M28's). M22 tests cover only its own scaffold
    (discovery, cursor state, `resolve_phase1_model`, the empty-list signal). Duplicating the
    integration tests here collides at the M22/M27 `test_foreman.py` seam.
    **Module-level logger (`@incident: cde-41-6 R-2`) — declare it here, it is M22's; its
    identity TEST is M27's, in `test_foreman.py` (`@incident: cde-41-8 AE-4`) — M22 MUST NOT
    write one, and the oracle is `foreman.logger.name == foreman.__name__`, never a
    hardcoded package string:**
    `logger = logging.getLogger(__name__)` at `foreman.py` module scope. Every
    `logger.info` / `logger.warning` / `logger.error` in M22, M23, M24 and M26 binds to this
    name, and M28's `setup_logging()` raises it by PACKAGE prefix, so a different name
    (`self.logger`, a hand-picked `getLogger("foreman")`, any other way of OBTAINING a logger)
    silently drops the whole engine off the operator's stream while every `caplog` test still
    passes. `run_foreman` takes NO `logger` parameter; the `logger` it hands to `_run_milestone` /
    `_run_git_amend` IS this module logger, and those two seams log through the `logger` they
    RECEIVE (amendment #446), never through one they obtain.
    Load-bearing literals for THIS milestone:
    the `async def run_foreman(...)` signature **including the Amendment #147
    `phase1_model` / `phase1_model_map` params** and the Amendment #237 `effort` / `phase1_effort`
    params (step 4a resolves `effort` via `config_loader.get_default_claude_effort()`, and `None`
    SURVIVES — it means the CLI default; the loop passes both to `_run_milestone` by keyword;
    `MILESTONE_START` gains `model`, `phase1_model`, `effort`, `phase1_effort`), the module-level
    `resolve_phase1_effort(phase1_effort, effort)` helper, and the module-level
    **`resolve_phase1_model` 4-tier precedence helper** (`map[n] > map["default"] >
    phase1_model > model`; Phase 1 ONLY); the `try/finally await repo.close()` lifecycle
    with `repo.read()` / `repo.update()` (NOT `get`/`save`); **get-or-create that INSERTS on a
    read-miss** (`@incident: cde-41-1 B-1`): `thread = await repo.read(thread_uuid)`; if `None`,
    `logger.warning(... not found in {db_path} ...)` then `thread = await repo.create(uuid=thread_uuid)`
    (SD-01 §4.4 optional-uuid INSERT) — do NOT fabricate `persistence.Thread(UUID=thread_uuid)`
    in-memory (its `update()` silently no-ops, discarding every status write); the path computation
    via **`_resolve_project_root()` — three-tier, SYMMETRIC with plan.py** (`@incident: cde-41-1 B-5`):
    `project_root = _resolve_project_root()` (env `DELTA_FRAMEWORK_ROOT` → `/app` via the shared
    `_app_root_exists()` helper → `Path.cwd()`), NOT bare `Path.cwd()` (tier-3 only → opens a
    DIFFERENT `threads.db` than plan.py under env/container, read-miss, silent status-write loss);
    `project_path = project_root / "data" / project_name`,
    `db_path = project_root / "data" / "threads.db"` — the cross-directive shared
    thread-DB name the plan.py seeds (C-009 in `blueprints/contracts/INTERFACE_CONTRACTS.md`;
    the Foreman is the `@consumes` side — `repo.read(thread_uuid)` (the canonical UUID, never the raw `thread_id`) MUST open the SAME
    `threads.db` the Plan CLI wrote via the SAME resolver — NOT bare-cwd),
    `milestones_dir = project_path / ".ai" /
    "milestones"`); `discover_milestones(milestones_dir, project_path=project_path) ->
    List[Tuple[int, Path]]` (the **cursor-filtered form** — keyword `project_path`
    load-bearing) and the `discover_milestones` function itself; the
    `last_processed_milestone` cursor key in `foreman_state.json` (read-modify-write — the
    `operator_review` entry survives it); the `MilestoneStatus`
    **5-value** enum (the fifth value is **`PAUSED_USAGE_LIMIT = "paused_usage_limit"`** —
    build-recovery, §4.8 Failure Semantics; NOT a failure — resumable; there is NO sixth
    member — `PHASE3_PENDING` was retired with Phase 3 by amendment #233, do NOT add it); **the
    empty-milestone-list signal (§4.8.2 step 9): print the literal
    `No unprocessed milestones found. Exiting.` to stdout, then `return 0`**; the internal
    milestone-iteration loop (amendment #133 — process ALL unprocessed milestones in
    ascending order), whose per-milestone body CALLS the pinned `_run_milestone(...)` (M26)
    and logs `MILESTONE_END` from the `MilestoneStatus` it returns — M22 owns the loop +
    `MILESTONE_START`/`MILESTONE_END` + step-16a commit-amend call + cursor + thread
    persistence. **The `MILESTONE_END` payload carries discriminators ONLY via `**detail`
    (written by the body); the loop hardcodes NO `phase`/`returncode`/`reason` of its own
    (round2 M-1 — hardcoding `phase: 1, returncode: -1` mislabeled every Phase-2 pause).**
    **`duration_seconds` timer (round2 M-4):** `round(time.monotonic() - started_at, 2)` where
    `started_at = time.monotonic()` is taken INSIDE the loop, after `MILESTONE_START` and before
    the dispatch — PER-milestone, NOT run-scoped (a timer outside the `for` loop makes
    `duration_seconds` cumulative, corrupting the §4.7 Timing Accountant). **Build-recovery loop branch (§4.8 build-recovery, cde-41-2/41-3):** on
    `_run_milestone` returning **`PAUSED_USAGE_LIMIT`**, persist (the pause banner is `_invoke_with_recovery`'s; no line of its own)
    `Thread.status`, and **`return 2`** (NOT 1) WITHOUT advancing the cursor. M22 does NOT
    load `get_recovery_config()` — the recovery config is loaded INSIDE `_run_milestone`
    (M26), not in the loop (`@incident: cde-41-3 R2 G-1`). **Operator-review pause branch (§4.8 steps 7a / 18a, amendment #227):** on a `COMPLETE`
    whose `detail["operator_review"]` is set, the
    loop still amends, advances the cursor and persists `complete` — THEN writes
    `foreman_state.json["operator_review"] = {"milestone": N, "summary": …}`, logs the
    `FOREMAN PAUSED (operator review) — milestone N` banner, and **`return 2`** before the next
    milestone starts. At run start, an entry whose milestone ≤ cursor is acknowledged: log
    `Resuming past operator review requested at milestone N` and delete it — BEFORE discovery
    and the empty-list exit, so a review acknowledged at the last milestone is cleared too
    (`test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume`, amendment #257). Five-member enum
    untouched — this is run-level state, not a status. **There is no Phase-3 branch (amendment
    #233):** the loop dispatches `_run_milestone` for every milestone and nothing after the
    step-15a gate; a legacy `phase3_pending` key in the state file is preserved by the
    read-modify-write cursor write and otherwise ignored. Follow
    §4.8 verbatim. **APPEND** `run_foreman`,
    `discover_milestones` to the orchestrator `_LAZY_IMPORTS` (§4.10). Unit tests per §4.8:
    discovery return-shape + cursor filtering, the **5-member** enum (and the ABSENCE of
    `PHASE3_PENDING`), repo lifecycle, `resolve_phase1_model` precedence, empty-list signal,
    **`run_foreman` returns `2` with the cursor frozen + `Thread.status == "paused_usage_limit"`
    on a pause** — all **non-execution**.
    **Budget:** ~470 lines, ~360s.
    *Must-carry — log-line register (amendment #235; contract §4.8 register, ★ rows):* A phase failure's `detail` is EXACTLY `{"phase": p, "returncode": rc}`, and a timeout's `{"phase": p, "returncode": None, "timed_out": True}` — no `reason` key (`test_phase1_failure`, `test_phase2_failure`, `test_timeout_line_records_the_limit` assert the dict by equality; amendment #258). the operator-review pause banner (step 18a) is logged at **`logger.error`**. REQUIRED test: the banner record's level is `ERROR`.
    *Must-carry (amendment #240):* the loop writes the cursor (step 17) BEFORE the step-16a amend, so each milestone commit carries its own `last_processed_milestone`. REQUIRED test `test_cursor_written_before_amend`: a fake `_run_git_amend` reads `foreman_state.json` and sees N.
    *Must-carry (amendment #313):* the step-16a amend never stops the loop. REQUIRED tests, the parent's by name: `TestFailingAmendmentIsNonFatal::test_nonzero_warns_and_continues` — a fake `_run_git_amend` returning `7` on milestones 1 and 2 → `run_foreman` returns `0`, both milestones run, and the WARNING `commit amendment for milestone 2 exited 7 — continuing` is logged; `TestFailingAmendmentIsNonFatal::test_exception_warns_and_continues` — the fake raises → the same, with the `raised {exc!r} — continuing` WARNING.
    *Must-carry (amendment #244 — cde-42-7 AR Mode-1 F-3):* M22 DECLARES the two later seams with their pinned signatures and placeholder bodies — `raise NotImplementedError("Seam implemented by M26")` for `_run_milestone`, `raise NotImplementedError("Seam implemented by M24")` for `_run_git_amend` — `_run_milestone` (eleven positional + keyword-only `effort`/`phase1_effort`) and `_run_git_amend(project_path, logger) -> int` — so the step-16a call resolves, and M24 REPLACES `_run_git_amend`'s body and M26 `_run_milestone`'s, each IN PLACE under the same module-global name — the loop's call sites and the tests' `monkeypatch.setattr(foreman, "_run_milestone", …)` bind to them (amendment #247 — cde-42-7 M22 future improvement) (an undefined name is swallowed by 16a's `except Exception` and the amend tests pass without an amend). The two placeholder bodies are PRESCRIBED, so M22 and M23 write NO no-placeholder-body scan over `foreman.py` (the persona's declared-seam exception); such a scan applies to `foreman.py` from M26 on — M24 and M25 leave `_run_milestone`'s placeholder in place (amendment #255 — cde-42-10 AR Mode-1 F-2). M22's loop tests replace both seams with fakes (`monkeypatch.setattr(foreman, "_run_milestone", …)` and `monkeypatch.setattr(foreman, "_run_git_amend", …)`); NO test calls the two placeholder bodies: M24 and M26 replace them in place, so a test pinned to `NotImplementedError` goes red when they do (amendment #250 — cde-42-8 AR Mode-1 F-2; cde-42-8's plan wrote one, and the planner's placeholder-pin detector now flags it). REQUIRED loop tests, the parent's by name: `TestRunForemanFailurePaths` parametrized over `PHASE1_FAILED`, `PHASE2_FAILED`, `TIMEOUT` (returns `1`, stops after the failing milestone, cursor file not written, status persisted, NO amend call); `TestFailingAmendmentIsNonFatal::test_exception_warns_and_continues`; and the usage pause asserts NO amend call (`TestRunForemanPausePath::test_status_persisted_and_no_amendment`).
    *Must-carry (amendment #251 — cde-42-8 M22 future improvement):* `ThreadRepository` opens `str((project_root / "data" / "threads.db").absolute())`. REQUIRED test, the parent's by name: `TestRunForemanValidationAndPaths::test_database_sits_at_framework_root`.
    *Must-carry (amendment #258):* both `log_event` calls pass `thread_id=thread_uuid` — the thread row's canonical UUID (§4.7), never the raw `--thread` argument, so an upper-case UUID the CLI accepts still writes `.claude/<canonical>.jsonl`. REQUIRED test, by property (name not prescribed; amendment #619): `run_foreman` called with the upper-case form of a UUID that has letters writes both events to `.claude/<canonical>.jsonl`, and no file under the upper-case name exists.
    *Must-carry (amendment #283):* the thread row is READ by the canonical UUID too. REQUIRED test: with a row seeded under the canonical UUID, as the Plan CLI writes it, a run given the upper-case form of that UUID reads the row: no `not found` warning, no second row, no `IntegrityError`.
    *Must-carry (amendment #540):* the loop passes `thread_uuid` to the `_run_milestone` seam (its parameter is still named `thread_id`). REQUIRED property: with the seam spied on, `run_foreman` given the upper-case form of a UUID passes the seam `str(uuid.UUID(x))`.
    *Must-carry:* the test thread id of every canonical-UUID test above is a UUID WITH hex letters (e.g. `aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee`), and each asserts its upper-case form differs from it. A digits-only UUID upper-cases to itself, so the raw id and the canonical one coincide and each such test passes with the raw `--thread` value.
    *Must-carry (amendment #285):* `discover_milestones` matches the WHOLE file name, `^MILESTONE_(\d+)\.md$` (C-012). REQUIRED test, by property: `MILESTONE_3.md` beside the decoys `MILESTONE_3_old.md`, `MILESTONE_3x.md`, `MILESTONE_3.md.bak` and `MILESTONE_PLAN_SD_03b.md` → exactly `[(3, milestones_dir / "MILESTONE_3.md")]`. Do NOT drop the `$` or admit characters between the number and `.md`. The match is `fullmatch`: `match` with `$` also accepts a name that ends in a newline, so `MILESTONE_4.md\n` is a decoy too (REQUIRED value, amendment #610).

    *Must-carry (amendment #270):* every `foreman_state.json` write goes through `_write_state(project_path, state)`: create `{project_path}/.ai/` when absent (`mkdir(parents=True, exist_ok=True)`), write `foreman_state.json.tmp` there, then `os.replace` it onto the file. `_read_cursor` and `_read_operator_review` reject a `bool` (`isinstance(v, int) and not isinstance(v, bool)`). REQUIRED tests, the parent's by name: `TestStateFileWrites::test_a_failed_replace_leaves_the_previous_state_intact` (`os.replace` patched to raise `OSError`: the old state is still read, and after the patch is removed a write succeeds and only `foreman_state.json` remains) and `TestStateFileWrites::test_a_bool_is_never_a_cursor_or_a_review_milestone`.
    *Must-carry (amendment #522):* invalid JSON in `foreman_state.json` PROPAGATES; it is never read as `{}`. REQUIRED value (name not prescribed): a state file holding `{not json` makes `_read_state(project_path)` raise `json.JSONDecodeError`, and `_read_cursor(project_path)` raises it too.
    *Must-carry (amendment #258):* a review acknowledged at a NON-last milestone is cleared on resume too — REQUIRED test, the parent's by name: `TestOperatorReviewAcknowledgedResume::test_operator_review_acknowledged_resume`.
    *Settled (amendment #622):* the class that holds the acknowledged-resume test is the builder's: the parent-only guard reads the test's function name, not its class. The class named above or another test class is accepted without a declaration.
    *Must-carry (amendment #614):* two REQUIRED values (names not prescribed). A review entry is malformed only when it is not a dict or its `milestone` is not an `int`; `summary` is not checked, so with cursor `3` the entry `{"milestone": 3}` is cleared on resume (§4.8.2 step 7a). Neither `MILESTONE_START` nor `MILESTONE_END` carries a `milestone_number` key (§4.7).
    *Must-carry (amendment #631) — the loop's guards.* Eleven REQUIRED properties, each a test of its own or a clause of one (names not prescribed; §4.8.2, §4.8.4, §4.8.5):
    (1) for each of the three failing statuses and for `PAUSED_USAGE_LIMIT`, the amend is never called. The fake amend records its call as its FIRST act, before it reads any file: one that reads the state file first raises on the missing file, the loop's `except` swallows that, and the test cannot fail;
    (2) over one completing milestone, the statuses persisted are exactly `["complete"]`: no intermediate status is written;
    (3) over one completing milestone with no row seeded, the WARNING records are EXACTLY the one line `thread {thread_uuid} not found in {db_path} — seeding a new row (no Plan CLI seed for this UUID)`, so a clean amend warns of nothing;
    (4) `container_name=""` reaches the `_run_milestone` seam as `""`; only `None` gets the default;
    (5) with cursor `1`, the review entry `{"milestone": 3, "summary": "s"}` and milestone 2 failing, the state file is unchanged at the end: a review beyond the cursor is kept;
    (6) a state file holding `{"operator_review": "nope"}` makes `_read_operator_review` return `None`;
    (7) `_app_root_exists()` asks about `/app`: with `Path.exists` patched to be true for `/app` alone it is `True`, and for `/other` alone `False`;
    (8) clearing an acknowledged review removes that one key: a `custom_key` in the state file survives;
    (9) writing a review keeps every other key: a `custom_key` survives beside the cursor and the entry;
    (10) a review on the project's only milestone returns `2` and writes the entry, as one on an earlier milestone does;
    (11) when the amend is called, the event log already holds that milestone's `MILESTONE_END`.
    *Must-carry (amendment #280):* the step-17 cursor write is READ-MODIFY-WRITE (contract steps 17 and the `PHASE3_PENDING` note). REQUIRED test, the parent's by name: `test_state_file_preserves_unrelated_keys` — seed `{"custom_key": "preserved", "phase3_pending": 1}`, run three completing milestones THROUGH `run_foreman` (never by calling `_write_state` in the test, which skips the step-17 write); both keys survive and `last_processed_milestone == 3`.
    *Must-carry (amendment #280):* the repository is closed on every exit (step 6's `try/finally`). The loop tests patch `foreman.persistence.ThreadRepository` with a subclass over `":memory:"` that records the `db_path` it was given and whether `close` ran. REQUIRED tests, the parent's by name, in `TestRunForemanValidationAndPaths`: the database-path test above also asserts the repository was closed, and `test_repo_closed_when_milestone_raises` — `_run_milestone` raising `RuntimeError` makes `run_foreman` raise, and the repository was still closed.
    *Must-carry (amendment #280):* M22 owns the step-18a pause test, the parent's `TestOperatorReview::test_operator_review_pause_at_complete`: `_run_milestone` faked to return `COMPLETE` after setting `detail["operator_review"]`, on milestone `1` of a two-milestone project so that the only milestone run is the reviewed one (amendment #521) → `run_foreman` returns `2`, the cursor IS advanced, `_run_git_amend` IS run, the next milestone is NOT run, the state file carries `{"milestone": N, "summary": <text>}`, the last persisted status is `complete`, and EXACTLY one ERROR record, equal to the step-18a banner.
    *Must-carry (amendment #308 — guards cde-46-1 did not write):* REQUIRED tests, the parent's by name: `TestResolveProjectRoot::test_empty_env_is_ignored` — `DELTA_FRAMEWORK_ROOT=""` falls through to the next tier (§4.8.2: "set and non-empty"); `test_milestone_status_members` — the `MilestoneStatus` members and values by literal, `TIMEOUT == "timeout"` included (§4.8); `TestOperatorReview::test_unacknowledged_review_is_not_cleared` — an operator-review entry with NO recorded cursor is left in place at run start (§4.8.2 step 7a): the state file holds only `{"operator_review": {"milestone": 1, "summary": "s"}}`, the project's one milestone runs through a fake returning `PHASE1_FAILED` so nothing writes a cursor, the run returns `1`, and the state file is unchanged; the fixture has no cursor at all, because one below the entry's milestone also passes when step 7a's `cursor is not None` check is dropped; `TestRunForemanValidationAndPaths::test_start_and_end_payloads_are_flat` — `milestone_index` EQUALS the milestone's number in both `MILESTONE_START` and `MILESTONE_END`, asserted by value, not only as a key, on a project whose only milestone is `MILESTONE_7.md` (`milestone_index == 7`, `milestone_name == "MILESTONE_7"`; a milestone-1 fixture cannot tell the number from the loop position) (§4.7).
    *Must-carry (amendment #539):* each `_resolve_project_root` tier is tested, and a test of a tier above `Path.cwd()` runs from a directory other than that tier: the `/app` tier, with `_app_root_exists` patched to `True`, returns `Path("/app")` while the cwd is elsewhere.
    *Must-carry (amendment #633) — one Foreman per build.* Before step 5, `run_foreman` opens the build directory itself, `os.open(project_path, os.O_RDONLY)`, and takes `fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)` on it; the helper's name is not prescribed. Nothing is written to disk. The lock is held until `run_foreman` returns, and it is released in step 6's `finally`, after `repo.close()`. A held lock closes the descriptor, logs the ERROR `a Foreman is already running {project_name}` and returns `1`, never `2`. Three REQUIRED properties (names not prescribed; §4.8.2 step 4b):
    (1) with the build directory locked by another open descriptor, `run_foreman` over one milestone returns `1`, logs exactly that ERROR line, never calls `_run_milestone`, constructs no repository, and leaves no `.claude/` event log and no `foreman_state.json`;
    (2) while the milestone runs, a non-blocking `flock` on a fresh descriptor of the build directory raises `BlockingIOError`; once `run_foreman` has returned, the same call succeeds;
    (3) a lock whose holder process was killed with `SIGKILL` does not refuse: `run_foreman` runs the milestone and returns `0`.

23. **M23 - Foreman Build-Recovery Mechanism (Covers Contract §4.8.6 + §4.10).**
    Implement the module-level **build-recovery helpers** in `foreman.py` — the CLI-failure
    classifier and the retry/pause wrapper every phase call routes through. **Built BEFORE M26
    deliberately: M26's `_run_milestone` tests mock `invoke_claude_cli`, which sits INSIDE
    `_invoke_with_recovery`, so the wrapper must be real by the time M26's test surface runs.** These
    are leaf helpers — they depend only on `invoke_claude_cli` (SD-01) and
    `config_loader.get_recovery_config()` (SD-01 §4.5 / M2 — reference by name, do NOT define); they
    do NOT depend on `_run_milestone`, `run_foreman`, or anything M22/M26 build.
    **`_invoke_with_recovery` is PINNED too (`@incident: cde-41-6 R-3`) — SEVEN params plus
    the keyword-only `effort` (amendment #237):**
    `async def _invoke_with_recovery(prompt: str, *, project_path: Path, milestone_number: int,
    phase: int, model: str | None, timeout: int | None, recovery: config_loader.RecoveryConfig,
    effort: str | None = None) -> Tuple[int, str, str, bool]`, forwarding `effort=effort` to
    `invoke_claude_cli`. `prompt` positional, everything else KEYWORD-ONLY,
    `project_path` typed `Path` (the `str()` happens at the `invoke_claude_cli` boundary in the
    body), `recovery` typed `RecoveryConfig` NOT `Any`, and **NO `logger` parameter** — the body
    uses M22's module logger. Two consecutive cde-41-6 rolls each invented an eight-parameter
    shape with a `logger`, disagreeing on order and on `project_path`'s type; nothing caught it
    because this milestone both defines AND calls the function, so it is internally consistent
    and every value-level mock passes. REQUIRED test: `inspect.signature` asserts the parameter
    names and kinds, including that `logger` is ABSENT — **owned by M27 in `test_foreman.py`,
    NOT written here (`@incident: cde-41-8 AE-4`); an ownership rule filed only in M27's
    slice cannot reach M23, and the last build duplicated this detector into both;**
    **(i) Build-recovery mechanism (§4.8 build-recovery, M23-owned — module-level helpers on
    `_run_milestone`'s Phase-1/2 path; hybrid usage-limit policy C, cde-41-2/41-3):**
    `_run_milestone` loads `recovery = config_loader.get_recovery_config()` in its own body
    (accessor built in SD-01 §4.5 / M2 — reference by name, do NOT define; NOT a
    `_run_milestone` parameter) and passes it to `_invoke_with_recovery`; the loop (M22) does
    NOT load or forward it (`@incident: cde-41-3 R2 G-1; cde-41-5 build-review L-2`).
    `_CliFailureClass(str, Enum)` with **lowercase** values `"transient_api"` / `"usage_limit"` /
    `"fatal"` (NOT a bare `-> str` returning uppercase); the two **VERBATIM** signature tuples
    **`_CLI_USAGE_LIMIT_SIGNATURES`** (12 literals — includes `"session limit"`, the literal the CLI really emits; `@incident: cde-41-7 Z-1`) + **`_CLI_TRANSIENT_API_SIGNATURES`**
    (14 literals) — carry every literal from §4.8, a prose paraphrase ships a decorative
    classifier that misses real CLI output and kills the build green (`@incident: cde-41-3 F-2`).
    **REQUIRED test `test_observed_messages_classify_as_usage_limit` — the observed-message corpus (`@incident: cde-41-7 Z-1`):** a module-level
    `_OBSERVED_USAGE_LIMIT_MESSAGES` list of REAL CLI messages transcribed verbatim (seed both
    `"You've hit your session limit · resets 11:20am (America/Merida)"` and
    `"You've hit your session limit · resets 2pm (America/Merida)"`), each asserted to classify
    `USAGE_LIMIT`. **Each entry MUST be preceded by a provenance comment naming build, ISO date and
    THE FILE PATH THE TEXT WAS READ FROM, plus where in it** — a category such as "build
    transcript" is NOT provenance, because no one can go back and re-read it
    (`@incident: cde-41-8 AB-6`). The parent's two entries ARE the worked example, verbatim:
    `# cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout` and
    `# cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message` (`@incident: cde-41-8 AA-2`) — provenance is what
    makes an entry EVIDENCE rather than a plausible-sounding invention, and it is the whole reason
    the corpus answers Z-1 at all; without it the list silently degrades back into the guess. PLUS an
    assertion that the corpus shares no element with `_CLI_USAGE_LIMIT_SIGNATURES` — a WEAK guard
    that catches literal copy-paste of a signature fragment and nothing else (it compares whole
    sentences against fragments, so an invented full message passes it cleanly); the provenance
    comment, not this assertion, is what keeps the corpus honest. **Do NOT parametrize a classifier test over the signature
    tuple itself** — that oracle is true by construction and can never find a MISSING string,
    which is how eleven literals agreed across five layers and missed the real message twice.
    Carrying an enumeration about an EXTERNAL system faithfully proves only that the layers
    agree. **Do NOT loosen `"resets at"`/`"reset at"` to bare `"reset"`** — USAGE is matched
    before TRANSIENT, so it swallows `"connection reset by peer"` and ordinary `git reset` prose;
    assert both classify NOT `USAGE_LIMIT`.
    *Must-carry (amendment #610; §4.8.6):* REQUIRED values (names not prescribed) for `_parse_usage_reset_seconds`: `"resets in 1 hour"` gives `None`, since the table holds no singular unit; and `"try again in 2 <unit>"` gives twice the unit's seconds for each of the twelve units: `s`, `sec`, `secs`, `seconds` 1; `m`, `min`, `mins`, `minutes` 60; `h`, `hr`, `hrs`, `hours` 3600.
    **`_parse_usage_reset_seconds` is TRIGGER-ANCHORED (`@incident: cde-41-8 AA-1`):** module-level
    `_USAGE_RESET_PATTERNS` (compiled, IGNORECASE, each capturing `(amount, unit)`) + `_UNIT_SECONDS`
    (s/sec/secs/seconds, m/min/mins/minutes, h/hr/hrs/hours). A duration counts ONLY when preceded by
    `retry[- ]after[:\s]+` or `(?:try again|resets?|available|reset)\s+in` — **both transcribed from
    the parent's `_USAGE_RESET_PATTERNS`, NOT paraphrased (`@incident: cde-41-8 AE-3`): hyphen OR space,
    colon OR whitespace, so `"Retry-After 120"` and `"retry-after 45"` match too. The retry-after arm's
    unit token is `(s|sec|secs|seconds)?` — NOT `_UNIT_ALTERNATION`, which the relative form takes:
    `Retry-After` is an HTTP header defined in seconds, so `"retry-after: 5 minutes"` is 5, not 300.
    The relative form is `\s+in\s+`, NOT `\s+in\s*` — with `\s*`, `"try again in0s"` is a ZERO-second
    window that routes to wait-and-retry where `None` routes to checkpoint-and-exit. Alternation
    ORDER is free (the trailing `\b` makes it inert).** The last build
    rendered the first as `retry-after:` and shipped a matcher strictly narrower than the parent's;
    a clause that declines to canonize a literal still has to SHOW that literal, and the rendering is
    what gets built. **Do NOT ship a bare
    `(\d+)\s*(unit)` pattern** — the last build did, and it reads `"1094 passed in 2.38s"` as 38s
    (tail-bounding does not help: a pytest summary IS the tail) while missing `"retry-after: 120"`
    entirely. The trigger phrases are UNVALIDATED against this CLI (zero instances in 794
    transcripts) — carry them as defence, never record them as canonical, never extend by invention.
    **REQUIRED tests, each specified by the values it asserts (names not prescribed; amendment #576):** `None` for both pytest-summary strings placed INSIDE the tail, `120` for
    `"retry-after: 120"`, **`120` for `"Retry-After 120"`, `90` for `"retry after: 90"`, `45` for
    `"retry-after 45"`, and `5` — NOT 300 — for `"retry-after: 5 minutes"` (`@incident: cde-41-8 AE-3`:
    a suite that only feeds the colon-and-hyphen form certifies a narrowing, since its input comes from
    the same abbreviation as the code; the minutes case is the detector for a re-widened unit class), and `None` for `"try again in0s"`**, `300`
    for `"try again in 5 minutes"`, `None` for the corpus clock-time message.
    **Absolute clock times return `None` by SCOPE, not impossibility (`@incident: cde-41-8 AB-5`):**
    the observed message NAMES a zone (`resets 2pm (America/Merida)`) and a structured
    `quotaLimits.resetsAt` epoch exists, so **do NOT record "the CLI gives no timezone" as the
    reason** — that is the intuitive-but-false rationale a fresh generation re-derives, and it turns
    a deferred decision into a closed door. `None` is chosen because it routes to a safe resumable
    pause; prefer the `resetsAt` epoch, bounded by `usage_limit_wait_cap_minutes`, if revisited.
    Also:
    `classify_cli_failure(rc, stdout, stderr) -> _CliFailureClass` (USAGE matched BEFORE
    TRANSIENT, unrecognized non-zero → FATAL, `rc==0` → FATAL); `_parse_usage_reset_seconds`;
    `_invoke_with_recovery(...) -> (rc, stdout, stderr, paused)` wrapping Phase 1/2 —
    TRANSIENT → exp backoff `api_retry_base_delay_seconds * 3**attempt` (= `10/30/90`); USAGE
    with `reset_seconds <= cap_seconds` (the buffer is NOT in this comparison; a 3600 s reset
    under a 60-minute cap waits) → `sleep(reset + _USAGE_WAIT_BUFFER_SECONDS)` (buffer **15**) bounded to
    **`_USAGE_WAIT_MAX_CYCLES = 2`**, else `paused=True` + loud `logger.error` banner and **NO
    observability event** (`FOREMAN_PAUSED` retired cde-41-3 F-4). **The banner is the whole
    pause signal → its content is pinned (`@incident: cde-41-3 build-review J-4`):
    `_invoke_with_recovery` takes `milestone_number`+`phase` (keyword-only), and the banner +
    the transient warnings NAME both, and the reset field renders `reset=unknown` when the window is
    unparseable — NOT `reset=Nones` (`@incident: cde-41-7 gate step 16`; None is the COMMON case, absolute
    clock times are deliberately not parsed) (`FOREMAN PAUSED (usage limit) — milestone {n} Phase {p}
    … resume from milestone {n}`); a bare milestone-agnostic banner leaves "this milestone"
    anaphoric.** FATAL → immediate;
    `asyncio.TimeoutError` NOT caught. Recovery unit tests (mock `invoke_claude_cli` +
    `asyncio.sleep`): classify per class (usage/transient/fatal/`rc==0`/usage-beats-transient),
    reset-parse per unit + `None`, `_invoke_with_recovery` success-first-try / FATAL-no-retry /
    TRANSIENT-then-success / TRANSIENT-exhausted with `[10,30,90]` / USAGE-within-cap waits
    `reset+15` / USAGE unknown-reset|beyond-cap|cycles-exhausted → `paused=True` (assert **no**
    event emitted).
    **Budget:** ~180 lines, ~150s.
    *Must-carry (§4.8.6, the cycles bound):* REQUIRED test, by property: three CLI results `(1, "", "usage limit. retry-after: 5")` in a row → `paused=True`, `asyncio.sleep` awaited exactly twice with `[20, 20]`, and the banner logged.
    *Must-carry — log-line register (amendment #235; contract §4.8 register, ★ rows):* the waitable arm logs `MILESTONE {n} Phase {p} usage limit detected. Waiting {wait_seconds}s (cycle {k}/{_USAGE_WAIT_MAX_CYCLES})...` via `logger.warning` BEFORE the sleep. REQUIRED test (the parent's `test_waitable_usage_limit_logs_before_sleep_then_retries`): the CLI returning `(1, "", "usage limit. retry-after: 30")` then `(0, "ok", "")` logs `Waiting 45s (cycle 1/2)`, and one ordered record of the log and the sleep reads `[log, sleep:45]` (a membership check passes with the log after the sleep). Every waitable fixture in this milestone holds a usage-limit phrase as well as the reset: `"retry-after: 30"` alone is `FATAL` and never waits (amendment #614).
    *Must-carry (amendment #249):* `_invoke_with_recovery` passes `persona_file=str(Path(project_path) / _CODING_PERSONA_RELPATH)` (`blueprints/personas/CLAUDE_CODING_AGENT.md`) to EVERY `invoke_claude_cli` call, with no new parameter. The constant is a `Path` — `_CODING_PERSONA_RELPATH = Path("blueprints") / "personas" / "CLAUDE_CODING_AGENT.md"`, NOT a `str` (amendment #250 — cde-42-8 AR Mode-1 L-7; cde-42-8 shipped a `str`). REQUIRED test (M26's surface, the parent's by name): `test_both_phases_receive_the_target_persona_path`.
    *Settled (amendment #622):* the by-name test that both phases receive the persona path is M26's (golden M26), because only `_run_milestone` has two phases. M23 tests the property on `_invoke_with_recovery`'s own calls, and writes no by-name test for it.
    *Must-carry (amendment #279 — cde-44-1 AR Mode-1):* a missing persona is not a CLI failure. REQUIRED test, by property: `tools.invoke_claude_cli` raising `FileNotFoundError("coding-agent persona not found: …")` propagates out of `_invoke_with_recovery` uncaught, with the CLI called once and `asyncio.sleep` never called (not retried, not classified, not a status).
    *Must-carry (amendment #285) — the waitability boundary, with values (contract §4.8.6):* three REQUIRED tests, by property. (1) At the cap: the CLI returning `(1, "", "usage limit reached. retry-after: 3600")` then `(0, "ok", "")` under a 60-minute cap → the sleeps are exactly `[3615]`, the result `(0, "ok", "", False)`, two CLI calls. (2) Over the cap: `"usage limit reached. retry-after: 3601"` under the same cap → `paused=True`, no sleep, the banner carrying `reset=3601s cap=3600s`. (3) No event on a pause: with `observability.log_event` replaced by a recorder, a pause returns `paused=True` and the recorder holds no call. A banner test that drives a KNOWN reset uses one ABOVE the cap — `3600` under a 60-minute cap waits, it does not pause. Do NOT add `_USAGE_WAIT_BUFFER_SECONDS` to the comparison.
    *Must-carry:* `rc==0` classifies `FATAL` before the haystack is read. REQUIRED property: `classify_cli_failure(0, "usage limit", "overloaded")` is `FATAL`; an rc-0 fixture with empty output cannot tell the guard from the fall-through.
    *Must-carry (amendment #308):* REQUIRED tests, the parent's by name (§4.8.6): `TestClassification::test_signature_arity` — `_CLI_USAGE_LIMIT_SIGNATURES` holds exactly 12 members and `_CLI_TRANSIENT_API_SIGNATURES` exactly 14; `TestClassification::test_connection_reset_is_transient_not_usage` — `connection reset` classifies `TRANSIENT_API`, not only "not `USAGE_LIMIT`"; `TestClassification::test_transient_signature` — `API Error: 503` classifies `TRANSIENT_API`; `TestClassification::test_git_reset_prose_is_fatal` — prose that says `git reset` classifies `FATAL`.
    *Must-carry (amendment #404):* the P-3 tail-bounding test pins the bound by value: `classify_cli_failure(1, "usage limit" + "x" * 600, "")` is `FATAL`, with the padding a LITERAL 600, never a length computed from `_CLI_CLASSIFY_STDOUT_TAIL_CHARS` (which passes for any bound); the same signature after the padding, or in `stderr`, is `USAGE_LIMIT`. REQUIRED, by value (amendment #452): `_CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500`; the padding fixtures bound it from above only.
    *Must-carry (amendment #619):* REQUIRED values (names not prescribed), one message per signature, each matching that signature alone, written out as literals and never built from the tuples, each with exit code 1: `USAGE_LIMIT` for `"the usage limit applies"`, `"error: usage_limit"`, `"your session limit applies"`, `"rate limit hit"`, `"error: rate_limit_error"`, `"Too many requests"`, `"quota exceeded"`, `"limit reached"`, `"the window resets at 2pm"`, `"it will reset at 2pm"` and `"try again later"`; `TRANSIENT_API` for `"model overloaded"`, `"Internal Server Error"`, `"HTTP 504"`, `"Bad Gateway"`, `"Service Unavailable"`, `"Gateway Timeout"`, `"connection reset by peer"`, `"connection error"`, `"ECONNRESET"`, `"temporarily unavailable"` and `"API Error"`.
    *Must-carry (amendment #405):* the classifier lowercases its haystack. REQUIRED test, by property: `classify_cli_failure(1, "", "Usage Limit Reached")` is `USAGE_LIMIT` and `classify_cli_failure(1, "", "API Overloaded")` is `TRANSIENT_API`.
    *Must-carry (amendment #429):* one REQUIRED test, by value (name not prescribed): `_parse_usage_reset_seconds` returns `7200` for `"resets in 2 h"` and for `"resets in 2 hours"`.
    *Must-carry (amendment #619):* a unit's multiplier is `_UNIT_SECONDS[unit.lower()]`; do NOT write `.get` with a default there. A retry-after with no unit counts seconds.
    *Must-carry (amendments #596, #606; contract §4.8.6):* **A numeric signature (`"429"`, `"500 "`, `"502"`, `"503"`, `"504"`) matches only as a status code by itself (amendments #596, #606); a phrase signature matches as a substring.** The number is a whole number: no letter, digit, underscore or `.` directly before it, and no letter, digit, underscore or decimal part directly after it; a letter is any letter, `é` included. Directly before means on the same line: a code that starts a line has nothing before it, whatever the line above ends with, and so has a code that starts `stdout` when `stderr` is not empty (amendment #606). It is not a test count: spaces or tabs and then `passed`, `failed`, `skipped` or `deselected` do not follow it on its line. It is not a source line: neither the word `line` or `lines` and one space (a word by itself, with no letter, digit or underscore before it, so `deadline 504` is a status code; amendment #631) nor `<name>.<extension>:` (with or without a further `<number>:`) comes directly before it. There `<name>` is one or more letters, digits, `_`, `-` or `/`, and `<extension>` one or more ASCII letters or digits and nothing else (amendment #619), so `error.status_code:429` is a status code and `a/.env:429` a source line. An occurrence that fails is passed over and the next one is read. **Negation:** do NOT test a numeric signature with a bare `in`, which reads a green test summary as a usage limit and pauses the build on it. Do NOT end a pattern over the text before the number with `$`, which also matches before a final newline and so reads the line above; end it with `\Z`. REQUIRED values (names not prescribed), each with exit code 1: `FATAL` for `"1429 passed"`, `"1503 passed"`, `"1500 passed"`, `"429 passed"`, `"2 failed, 503 skipped"`, `"504 failed in 9s"`, `"502 deselected"`, `"test_x.py:429: AssertionError"`, `"foreman.py:12:503: E501"`, `"line 503"`, `"0.503s"`, `"ratio 0.503"`, `"1429 tokens"`, `"4290 tokens"`, `"503.5 MB"`, `"a4290fe"`, `"used 5000 tokens"`, `"é429"`, `"429é"`, `"a/.env:429"` and `"HTTP 500"` (the signature is `"500 "`, its trailing space part of it); `USAGE_LIMIT` for `"HTTP 429"`, `"error.status_code:429"`, `"HTTP 429."`, `'{"status":429}'`, `"HTTP 429\nfailed to respond"`, `"1429 passed, then HTTP 429"`, `"x.py:429: raised on HTTP 429"`, `"done.\n429"`, `"see foo.py:\n429"`, and `stdout` `"429"` with `stderr` `"some warning"`; `TRANSIENT_API` for `"API Error: 503"`, `"upstream (503)"`, `"HTTP 500 from upstream"`, `"x.py:429: raised on HTTP 502"`, `"done\n503 upstream"`, `"on line \n503 y"`, `"deadline 504"` and `"pipeline 503"`.
    *Must-carry (amendment #442):* two REQUIRED values for `_parse_usage_reset_seconds` (names not prescribed). (1) The tail bound, as a pair on one fixture shape: `"try again in 5 minutes "` returns `300`, and `"try again in 5 minutes " + "x" * 600` (a space before a LITERAL 600 padding) returns `None`. Do NOT glue the padding to the unit: `minutesxxx…` cannot match the trailing `\b`, so that test passes without the bound. (2) `"Resets in 2 Hours"` returns `7200`: the trigger and the unit match whatever their case.
    *Must-carry:* the signature is `_parse_usage_reset_seconds(stdout: str, stderr: str = "") -> int | None`: `stderr` defaults to `""`, so a one-argument call parses `stdout` alone.
    *Must-carry (§4.8.6):* `_invoke_with_recovery` calls the CLI with EVERY argument by keyword, `await tools.invoke_claude_cli(prompt=…, project_path=str(project_path), model=…, timeout=…, …)`, never with `prompt` positional: tests read the recorded call's `kwargs["prompt"]`, and their fakes accept keyword arguments only.
    *Must-carry (amendment #521):* the usage-limit banner is pinned whole. REQUIRED value (name not prescribed): with `milestone_number=7`, `phase=2` and the one CLI result `(1, "", "usage limit reached. retry-after: 3601")` under a 60-minute cap, the ERROR records EQUAL exactly `["===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== reset=3601s cap=3600s. Cursor NOT advanced; re-run the Foreman to resume from milestone 7. ======"]`; substring checks do not pin it. REQUIRED value (name not prescribed; amendment #626): with the one CLI result `(1, "", "usage limit reached")`, whose reset window cannot be parsed, the one ERROR record holds `reset=unknown` and does not hold `reset=None`.
    *Must-carry (amendment #523; contract §4.8.6, the independent budgets):* three REQUIRED tests, by property; (1) and (2) with `api_retry_max=1` and a waitable usage limit (the CLI result `(1, "", "usage limit. retry-after: 5")`, a 20 s wait): (1) transient, usage, transient → exactly three calls, sleeps `[10, 20]`, then a non-zero return with `paused=False`; (2) usage, transient, usage, transient → exactly four calls, sleeps `[20, 10, 20]`, then the transient's non-zero return with `paused=False`. (3), amendment #538: with `api_retry_max=3` and the same usage limit, usage, transient, usage, transient, usage → exactly five calls, sleeps `[20, 10, 20, 30]`, then `paused=True`.

24. **M24 - Engine Git Helpers (Covers Contract §4.8.8 + §4.10).**
    Implement §4.8.8 in `foreman.py`: `_run_git_commit`, `_run_git_amend` (replacing M22's
    placeholder body IN PLACE under the same name), `_verify_canonical_commit`, `_milestone_title`
    and the git module constants, plus `_tail(text, limit)` and `_PHASE_LOG_TAIL_CHARS = 500`: the git
    helpers are their first callers, and M25 and M26 call them without re-defining them. M26's `_run_milestone` calls `_run_git_commit` (step 14b) and
    `_verify_canonical_commit` (step 15a); M22's loop calls `_run_git_amend` at step 16a. Do NOT
    touch `_run_milestone`: its placeholder stays until M26, so this milestone writes no
    no-placeholder scan over `foreman.py`. Tests go in `modules/orchestrator/tests/test_foreman_git.py`,
    NOT `test_foreman.py` (M22, M26 and M27 share that file).
    **`_run_git_amend(project_path: Path, logger: logging.Logger) -> int` is PINNED (round2 M-2)** —
    the mutually-pinned M22↔M24 call: `logger` IS a seam parameter (log through it, never the
    module global) and the return is `int`, NOT `bool`/`None`.
    `_verify_canonical_commit(project_path, milestone_number)` matches
    `head_subject == prefix or head_subject.startswith(prefix + " ")` with
    `prefix = f"feat: MILESTONE_{milestone_number}"` (end-of-string or one space; no colon form — amendment #235).
    `_run_git_amend` runs the §16a Phase-2 commit-amend as **two `create_subprocess_exec` calls**
    (`("git","add",".")` then `("git","commit","--amend","--no-edit")`, each
    `stdin=DEVNULL`) — **NEVER `create_subprocess_shell`** (§4.6/§4.8/Form-9 categorical
    ban; Amendment #148; the `&&` in the contract's descriptive literal is prose for
    "then," not shell syntax) — matching parent ground truth.
    **Budget:** ~250 lines, ~200s.
    *Must-carry §4.8 step-14b surface (amendment #220):* the ENGINE writes the milestone commit, not an agent. `_run_git_commit(project_path, milestone_number, milestone_path, logger) -> (rc, subject)` runs after Phase 2 returns green and before the §15a gate: `git add .` then `git commit -m "feat: MILESTONE_<N>[ - <title>]"`, two `create_subprocess_exec` calls, never a shell. The engine is the SOLE constructor of the subject, so the canonical prefix can never be displaced by a title; `_milestone_title` returns `None` rather than guessing and the subject falls back to the bare prefix. A non-zero rc is `PHASE2_FAILED` with `reason="commit_failed"` and nothing runs after it — NO `--allow-empty`. The Phase 2 prompt drops its commit clause entirely (four required clauses, not five), carries `do NOT commit`, and (amendment #221) names the work as uncommitted under `git status` / `git diff`. Both git writers (`_run_git_commit`, `_run_git_amend`) kill the process GROUP on a hang (`start_new_session=True` + `os.killpg`, a bounded reap — amendment #257; `test_a_git_hang_held_by_a_grandchild_is_bounded`) and log a line NAMING the call (`git add` / `git commit` / `git commit --amend`), and run `communicate()` under `_GIT_SUBPROCESS_TIMEOUT_SECONDS` and return `_GIT_TIMEOUT_RETURNCODE` (`124`) on a hang (amendment #221). §15a is unchanged but now verifies the engine's own write. REQUIRED tests assert the PROPERTY (every subject starts with the canonical prefix across heading shapes, including no heading), and that a failed `git add` or `git commit` returns git's own code. The seam ORDER (commit → gate) and a failed commit ending the milestone are M26's tests. `@produces: SD-03/run_foreman.engine_owned_commit`  `@produces: SD-03/Foreman.phase2_prompt.no_commit_clause`
    *Must-carry (amendment #240):* `_verify_canonical_commit`'s error strings are the parent's — `git log exited {rc}: {stderr}`, `git log timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path}`, `git log could not be started: {exc!r}`; a git timeout in the commit/amend helpers logs ONLY the register line.
    *Must-carry (amendment #258) — the engine git helpers' REQUIRED tests, the parent's by name:* `TestRunGitCommit::test_git_commit_subject_property` (every heading form, a titleless heading and a missing file → the gate property holds), `TestRunGitCommit::test_two_exec_calls_and_no_allow_empty` (argv exactly `("git", "add", ".")` then `("git", "commit", "-m", subject)`, no `--allow-empty`, `start_new_session=True`), `TestRunGitCommit::test_git_add_failure_skips_commit` (returns `(128, "feat: MILESTONE_2")` — the subject, never `""` — with one exec call and the `no commit written` ERROR line; amendment #259), `test_bounded_timeout_kills_and_returns_124` in BOTH `TestRunGitCommit` and `TestRunGitAmend`, each over BOTH of its calls — four cases: the commit's `git add` hung (one exec call) and its `git commit` hung (two); the amend's `git add` hung (one exec call, no amend; the ERROR records EQUAL to `git add timed out after 10s in … — killed.`) and its `git commit --amend` hung (two) — each → `124`, killed, the one `timed out … — killed.` line, no later call, `TestVerifyCanonicalCommit::test_timeout` (the `timed out` message, NOT `could not be started`) and `TestVerifyCanonicalCommit::test_oserror`. `test_a_git_hang_held_by_a_grandchild_is_bounded` also asserts the backgrounded grandchild is DEAD afterwards, not only the elapsed time, and `TestMilestoneTitle::test_a_cut_at_a_space_leaves_no_trailing_space` (59 characters, a space, more text → the 59 characters) pins the strip after truncation (amendment #260).
    *Must-carry (amendment #285):* `_milestone_title` reads with `read_text(encoding="utf-8")` and catches `except (OSError, UnicodeDecodeError)`, returning `None` — `UnicodeDecodeError` is a `ValueError`, so `OSError` alone lets a non-UTF-8 spec raise out of `_run_git_commit`. Do NOT decode with `errors="replace"`. REQUIRED test, by property: a spec whose bytes are `b"### Milestone 3: Title \xff\n"` → `None`, and the subject is the bare `feat: MILESTONE_3`.
    *Must-carry (amendment #250, #255, #418, #595):* `_COMMIT_TITLE_HEADING_RE` matches `##`, `###` and `####` only (`^#{2,4}`), each with `:`, `-` or `—` after the number. The pattern is the contract's literal, `r"^#{2,4}[ \t]+Milestone[ \t]+\d+[ \t]*[:\-—][ \t]*([^\n]+)$"`, with the em dash written raw, never as `\N{EM DASH}` or an escape. Three REQUIRED tests, each specified by the PROPERTY it asserts (names not prescribed): (1) `## Milestone 1: Title`, `### Milestone 1 - Title` and `#### Milestone 1 — Title` each yield the title `"Title"`, asserted by EQUALITY, not by prefix; (2) `# Milestone 7: X` and `##### Milestone 7: X` each yield `None` — a single `#` is not a heading form; (3) a titleless heading yields `None`, never the next line, over `"### Milestone 13: \n**Objective:** do x\n"` and `"### Milestone 13:\n\n## Next\n"`.
    *Must-carry (amendment #235):* the step-15a match is `head_subject == prefix or head_subject.startswith(prefix + " ")` — no regex, no colon form; `head_subject` is `stdout.strip()`, and `_milestone_title` removes EVERY backtick (`` .replace("`", "") ``); `TestVerifyCanonicalCommit::test_canonical_commit_gate_match` REJECTS `feat: MILESTONE_1: Add scope` and `feat: MILESTONE_1\tx` when verifying 1, and ACCEPTS `feat: MILESTONE_1 - Foundation\n`, given WITH git's trailing newline: that row is the one that detects a dropped `.strip()`.
    *Must-carry:* the git writers' timeout tests assert by value — REQUIRED, by property: `os.killpg` called exactly once with `(pid, signal.SIGKILL)` for the hung process, that process reaped (its `wait()` awaited), and the ERROR records equal to exactly the one `timed out … — killed.` line; two more, mocked, on `_run_git_commit` with a hung `communicate()`: with `os.killpg` raising `ProcessLookupError` it still returns `124`, `killpg` called once with `(pid, signal.SIGKILL)` and `wait()` awaited once; and with a `wait()` that never returns and `_GIT_REAP_TIMEOUT_SECONDS` patched small it still returns `124` promptly — the reap is `asyncio.wait_for(proc.wait(), timeout=_GIT_REAP_TIMEOUT_SECONDS)`, which suppresses `asyncio.TimeoutError` and nothing wider: a `wait()` that raises `RuntimeError("x")` raises it out of `_run_git_commit` (amendment #610); and a spawn `OSError` from `asyncio.create_subprocess_exec` propagates out of `_run_git_commit` and `_run_git_amend` (only `_verify_canonical_commit` catches it).
    *Must-carry (amendment #308):* a failed amend returns git's own exit code. REQUIRED test, the parent's by name: `TestRunGitAmend::test_amend_failure_returns_rc` — with `git commit --amend` exiting a code other than `1` (the parent's uses `3`), `_run_git_amend` returns that code and logs its register line (§4.8.8).
    *Must-carry (amendment #430):* git's stdout decodes with replacement on EVERY call, not only in `_verify_canonical_commit`. REQUIRED test, by value (name not prescribed): a `git commit` that exits 1 with stdout `b"out \xff"` returns `(1, subject)` and its register line carries `stdout_tail='out \N{REPLACEMENT CHARACTER}'` (`\N{REPLACEMENT CHARACTER}` written as that escape in the test source).
    *Must-carry (amendment #319):* every git helper kills and reaps its process group on `asyncio.CancelledError`, then re-raises (no register line, no return code), as §4.6's `_communicate_or_kill_group` does. REQUIRED test with a real subprocess, specified by the PROPERTY it asserts and not by a test name: cancelling a running `_run_git_amend` task and a running `_verify_canonical_commit` task while the hanging fake `git` runs each raises `asyncio.CancelledError`, and the backgrounded grandchild is dead afterwards. The test cancels only after the call to `asyncio.create_subprocess_exec` has returned, never on a file the child writes, which can appear before that (amendment #632). REQUIRED value, mocked (name not prescribed, amendment #614): a cancellation before the process exists has nothing to kill, so with `asyncio.create_subprocess_exec` raising `asyncio.CancelledError`, `_verify_canonical_commit` raises `asyncio.CancelledError`, never an `UnboundLocalError`, and `os.killpg` is not called. REQUIRED values, mocked (names not prescribed, amendment #631): with a `communicate()` that raises `asyncio.CancelledError`, `_run_git_commit` and `_run_git_intent_to_add` each raise it too, after one `os.killpg` call with `(pid, signal.SIGKILL)`.
    *Must-carry (amendment #619):* a test that kills a real child lets the event loop run for a moment afterwards (for example `await asyncio.sleep(0.2)` before the loop ends), so that the child's pipe transports close inside it. Without that, `filterwarnings = error` fails whichever later test is running.
    *Must-carry (§4.8.8):* git's stdout and stderr decode as `.decode("utf-8", errors="replace")`, never a bare `.decode()`; only `_milestone_title`'s spec read refuses replacement. REQUIRED tests, by property: a `git add` exiting 128 with stderr `b"fatal: \xff"` returns `(128, subject)` and logs `stderr_tail='fatal: \N{REPLACEMENT CHARACTER}'`; a HEAD subject `b"feat: MILESTONE_1 - caf\xe9\n"` verifies as `(True, "feat: MILESTONE_1 - caf\N{REPLACEMENT CHARACTER}")` — `\N{REPLACEMENT CHARACTER}` is U+FFFD, the replacement character, written as that escape in the test source.
    *Must-carry (amendment #450):* REQUIRED, by value: `_GIT_SUBPROCESS_TIMEOUT_SECONDS == 10`, `_GIT_REAP_TIMEOUT_SECONDS == 2`, `_GIT_TIMEOUT_RETURNCODE == 124`, `_COMMIT_TITLE_MAX_CHARS == 60` and `_PHASE_LOG_TAIL_CHARS == 500`, each by equality.
    *Must-carry (amendment #521):* `_run_git_amend` logs through the `logger` passed to it. REQUIRED value (name not prescribed): with a `git add` exiting `128` and `logging.getLogger("some.other.logger")` passed, every ERROR record the call emits has `record.name == "some.other.logger"`.
    *Must-carry (amendment #524):* `_run_git_intent_to_add(project_path: Path, logger: logging.Logger) -> int`, ONE exec call `("git", "add", "--intent-to-add", ".")` under `_run_git_commit`'s bound, kill and reap; NEVER `git add .` here. A hang logs ONLY `git add --intent-to-add timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed.` and returns `124`; a non-zero exit logs `git add --intent-to-add exited {rc} in {project_path} — Phase 2 runs without it. stderr_tail={tail!r}` at WARNING through the passed logger and returns git's code; an `OSError` at spawn propagates. REQUIRED tests, by property (names not prescribed): (1) the one exec call's argv is exactly `("git", "add", "--intent-to-add", ".")`, with `start_new_session=True`, `stdin=DEVNULL` and `cwd=str(project_path)`, and a call that exits `0` logs nothing at any level (amendment #631); (2) an exit `128` with stderr `b"fatal \xff"` returns `128`, and the only record at WARNING or above is the register line with `stderr_tail='fatal \N{REPLACEMENT CHARACTER}'`, emitted through the passed logger; (3) a hung call returns `124`, `os.killpg` is called once with `(pid, signal.SIGKILL)`, and the ERROR records EQUAL the one timeout line; (4) in a real repository with one committed file, a `.gitignore` naming `ignored.txt`, an untracked `new.py` and an `ignored.txt`, the call returns `0`, `git ls-files` lists `new.py` and not `ignored.txt`, `git diff` shows `new.py`'s content as added, HEAD is unchanged, and a following `_run_git_commit` commits `new.py` with its full content and leaves a clean status.
    *Settled (amendment #631):* no test of this milestone runs a real milestone or a live Claude CLI. The gate does (§7.2 steps 10, 12 and 17), so neither needs a declaration.
    *Settled (amendment #622):* whether the git helpers share one private runner, and its name, is the builder's. The helpers' names, signatures and behaviour above are what is prescribed, so a review accepts either form without a declaration.

25. **M25 - Phase Prompts (Covers Contract §4.8.9 + §4.10).**
    Implement §4.8.9 in `foreman.py`: the pure builders `_build_phase1_prompt(milestone_number,
    milestone_path) -> str` and `_build_phase2_prompt(milestone_number, milestone_path,
    phase1_stdout, phase1_duration) -> str` and the constants
    `_PHASE1_CONTEXT_TAIL_CHARS = 4000` and `_PHASE1_PERF_FLAG_THRESHOLD = 300.0`. It calls M24's
    `_tail` and does NOT re-define it. M26's
    `_run_milestone` calls both builders (steps 12 and 14). Do NOT touch `_run_milestone`: its
    placeholder stays until M26. Tests go in `modules/orchestrator/tests/test_foreman_prompts.py`
    (`TestPhase1Prompt`, `TestPhase2Prompt`), NOT `test_foreman.py`.
    **Prompt assembly (§3 amendment #9) — the THREE `# H1` header literals are load-bearing and
    MUST be written exactly, not paraphrased into lowercase prose (`@incident: cde-41-7 AR round-5
    X-5`): `# Directive Content`, `# Supplementary Context`, `# Output Instructions`, in that order.
    The point of the amendment is that section-boundary expectations do not shift between
    generations, so the exact strings are the load-bearing part; contract §3 calls Foreman Phase 2
    the single most important application of the convention.**
    **(c) the Phase-2 prompt's FOUR required clauses (step 14; five before amendment #220 —
    the commit-prefix clause is RETIRED with the agent-side commit):** (i) milestone number
    (for `milestone_number=7` the prompt contains `Milestone 7`, asserted),
    (ii) the instruction to update **`RETROSPECTIVE.md`**, (iii) the Two-Phase Protocol in the
    coding-agent persona, naming **`Phase 2 (Finalize)`** verbatim — §3.14 kind 1, because the
    §7.2 step-17 gate stub finds the Phase-2 call by it (amendment #254 — cde-42-9 AR Mode-2 B-2;
    this sentence had ended at "Protocol" since de-41), and (iv) the fenced Phase 1 output tail
    with its duration. Contract step 14 lists the full required-clause set.
    The Phase-2 builder carries the Phase-1 stdout tail (≤4000 chars) with its `{N:.1f}s` duration where
    §4.8.9 says (amendment #541), and the Phase-1 prompt says to stop without committing and prescribes nothing else about commits.
    **Budget:** ~200 lines, ~180s.
    *Must-carry (amendment #249):* both phase prompts point the agent at "your coding-agent persona" for the Two-Phase Protocol, and at "your persona's Retrospective Format section"; they never send it to `CLAUDE.md`, which assigns no role. REQUIRED tests, the parent's by name, ONE PER PHASE (amendment #250 — cde-42-8 AR Mode-1 F-10; cde-42-8's plan tested Phase 1 only): `TestPhase1Prompt::test_references_the_two_phase_protocol_phase_1_subsection` and `TestPhase2Prompt::test_clause_c_two_phase_protocol_reference` — each asserts `coding-agent persona` in the prompt and `CLAUDE.md` not in it.
    *Must-carry (amendment #252 — cde-42-9 AR Mode-1 F-4/F-5/L-8/L-9):* both phase prompts carry the REQUIRED clauses listed in contract steps 12 and 14. The templates there are references, and the wording is free (§3.14 kind 2, amendment #253), except the phase sentence (amendment #505). The perf note is APPENDED after `# Output Instructions` as the prompt's last line. REQUIRED tests: one assertion per clause, per phase; the perf note is the final line, and it is absent at and below the threshold. `_CODING_PERSONA_RELPATH` is M23's: M26 uses it and does NOT redefine it.
    *Settled (amendment #631):* the test that both phases receive the target's persona path is M26's, because only `_run_milestone` makes both calls. This milestone does NOT write it. No test here runs a real milestone or a live Claude CLI: the gate does (§7.2 steps 10, 12 and 17). Neither needs a declaration.
    *Must-carry (amendment #250 — cde-42-8 AR Mode-2 B-2 / Mode-1 L-6):* `_build_phase2_prompt(milestone_number, milestone_path, phase1_stdout, phase1_duration)` carries `The milestone specification is the file at:` and the spec's absolute path (REQUIRED test: `TestPhase2Prompt::test_names_the_milestone_spec_path`). The Phase 2 prompt names the `OPERATOR REVIEW REQUESTED: <one line>` sentinel (REQUIRED test: `TestPhase2Prompt::test_names_the_operator_review_sentinel`; amendment #255).
    *Must-carry (amendment #258) — the prompts' REQUIRED tests, the parent's by name:* `test_three_h1_sections_in_order` in BOTH `TestPhase1Prompt` and `TestPhase2Prompt`; `TestPhase1Prompt::test_no_living_architecture_or_grounding_clause`; `TestPhase2Prompt::test_no_commit_instruction` (the fenced decoy tail survives, and the prompt minus that block contains neither `git commit` nor `feat: MILESTONE_`), `test_phase1_tail_is_bounded` (the last 4000 characters, fenced), `test_carries_the_parents_reconstruction_and_top_entry_clauses`;
    *Must-carry (§4.8.9):* the Phase-1 prompt tells the agent to write and run tests the way its coding-agent persona says to run them. REQUIRED test, one assertion per Phase-1 clause, against the build's own wording: the milestone number (for `milestone_number=7` the prompt contains `Milestone 7`); the spec's absolute path, read FIRST as the authoritative bounding box and NOT inlined; tests written and run the way the coding-agent persona says to run them; stop WITHOUT committing, because the engine writes the commit; the retrospective, by "your persona's Retrospective Format section", belongs to Phase 2 and is not to be written now (amendment #594); Phase 2 is a separate invocation. Removing any one clause from `_build_phase1_prompt` fails it. Neither phase prompt names an execution environment: no container, no Docker, no command, because the build's own persona says how tests run and a satellite build has no container. REQUIRED test, specified by the PROPERTY it asserts: neither builder's output contains `container`, `Docker` or `docker`.
    *Must-carry (amendment #443):* the Phase-2 twin of the Phase-1 clause test. REQUIRED test, one assertion per clause, against the build's own wording (name not prescribed): Phase 1 was a `separate invocation`; its work is `uncommitted` in the working tree; the agent inspects it with `git status` and `git diff`; and HEAD is the PREVIOUS milestone. Removing any one of those sentences from `_build_phase2_prompt` fails it. A test that checks only `uncommitted` and `git status` passes with the separate-invocation sentence deleted.
    *Must-carry (amendment #505):* each phase prompt contains the literal `This invocation is Phase <N>`, `<N>` its phase number in decimal digits; this sentence's wording is fixed, not free. In the Phase-2 prompt it comes before the embedded Phase-1 tail. REQUIRED property, not a test name: `_build_phase1_prompt`'s output contains `This invocation is Phase 1`; with a Phase-1 stdout that itself contains `This invocation is Phase 1`, the first match of `This invocation is Phase (\d+)` in `_build_phase2_prompt`'s output reads `2`.
    *Must-carry (amendment #525):* the perf note, appended as the Phase-2 prompt's last line only when `phase1_duration > _PHASE1_PERF_FLAG_THRESHOLD`, is exactly `NOTE: Phase 1 took {phase1_duration:.1f}s (over the 300s mark). In 'Phase 1 Execution Analysis', say where the time went. If an earlier entry of this retrospective already records the same cause, cite that milestone and say only whether this one differs; do not repeat its suggestions. A long Phase 1 is expected as the suite grows and is not by itself a fault.` REQUIRED test, by value: at `300.1` the prompt's last line EQUALS that text with `300.1s`; at `300.0` and `12.0` no `NOTE: Phase 1 took` appears.

26. **M26 - Foreman Execution Body (Covers Contract §4.8.3 + §4.10).**
    Implement the module-level **`_run_milestone(...)`** function — the per-milestone
    **Phase 1/2 execution body** (§4.8.3 = §4.8 steps 12–15a; 15b is a tombstone) that M22's `run_foreman` loop CALLS
    (same `foreman.py`; **depends on M22** for the pinned seam, `resolve_phase1_model` and
    `MilestoneStatus`, **on M24** for the git helpers and **on M25** for the prompt builders; §4.8.3, Method decomposition, amendment #210).
    **M26's tests call `_run_milestone` (or `_extract_operator_review`) DIRECTLY, with the CLI,
    git and prompt helpers mocked.** Every test that drives `run_foreman` with the real body —
    the B-1 read-miss persistence and canonical-UUID tests, the B-2 timeout propagation, the
    no-`model=None` run, the failure detail and gate failure reaching `MILESTONE_END`, the
    dispatch and event payloads, effort resolution through the loop — and the four
    signature-introspection detectors are **M27's: M26 does NOT write them.**
    **`_run_milestone`'s SEAM IS PINNED AT ELEVEN POSITIONAL PARAMETERS PLUS TWO KEYWORD-ONLY, IN THIS ORDER (`@incident: cde-41-7 AR
    round-3 V-1`). The pin lives in §4.8.2, which is M22's section — it is NOT in M26's excerpt, so
    this block is the only text carrying it to the side that DEFINES the function. Reproduce it
    exactly:**

    ```python
    async def _run_milestone(
        milestone_number: int,
        milestone_path: Path,
        thread_id: str,
        project_path: Path,
        model: str | None,
        phase1_model: str | None,
        phase1_model_map: dict | None,
        container_name: str | None,
        timeout: int | None,
        logger: logging.Logger,
        detail: dict,
        *,
        effort: str | None = None,
        phase1_effort: str | None = None,
    ) -> MilestoneStatus:
    ```

    The two effort parameters are keyword-only after `detail` (amendment #237): Phase 1 runs on
    `resolve_phase1_effort(phase1_effort, effort)` (M22's helper), Phase 2 on `effort`; both reach
    `_invoke_with_recovery(..., effort=...)`, and the dispatch line is
    `MILESTONE {n} Phase 1 model={resolved_model} effort={resolved_effort or 'default'}`.
    REQUIRED test `test_effort_parameter_threading`: `effort="high", phase1_effort="medium"` → Phase 1 `"medium"`, Phase 2 `"high"`, and the dispatch line reads `… effort=medium`. Two more REQUIRED cases, by property (§4.8.1): `effort="low"` alone → both calls `"low"`; no effort anywhere → both calls `None`.
    The dispatch line is logged BEFORE the Phase-1 call (amendment #320). REQUIRED test, specified by the PROPERTY it asserts and not by a test name: with Phase 1 raising `asyncio.TimeoutError`, the INFO record `MILESTONE 3 Phase 1 model=run-model effort=default` is still present.

    `thread_id` and `container_name` are part of the seam and are **NOT consumed by this body** — no
    phase shells into the container — but the loop passes both, by position, so dropping them is a
    `TypeError` on the first dispatch. Do NOT shed a parameter because the body has no use for it,
    and do NOT transpose `logger`/`detail`. Own `_run_milestone`; call M24's `_run_git_commit` (step 14b) and
    `_verify_canonical_commit` (step 15a) and M25's `_build_phase1_prompt` / `_build_phase2_prompt`
    (steps 12 and 14) by name and do NOT redefine them.
    **M24 DEFINES `_run_git_amend`; M22's loop CALLS it at step 16a — do NOT call it from
    `_run_milestone` (`@incident: cde-41-7 AR round-3 V-3`). The §15a→16→17→16a ordering (the cursor, then the amend; amendment #643) is pinned
    CRITICAL; an amend inside the body fires BEFORE `MILESTONE_END` and the loop then amends
    again — near-idempotent, so nothing goes red while the pinned order silently inverts;**
    **`_invoke_with_recovery` is built by M23 (§4.8.6) — reference it by its pinned eight-parameter (seven + the keyword-only `effort`, amendment #237)
    signature, do NOT re-implement it.** `_run_milestone` loads
    `recovery = config_loader.get_recovery_config()` in its own body and passes it to
    `_invoke_with_recovery`; the loop
    (M22) does NOT load or forward it (`@incident: cde-41-3 R2 G-1; cde-41-5
    build-review L-2`).
    do NOT
    re-implement M22's loop, `run_foreman`, `discover_milestones`, `resolve_phase1_model`, or
    `MilestoneStatus` — reference them by name. `_run_milestone` returns a `MilestoneStatus`
    (+ the failure discriminator payload the loop's `MILESTONE_END` carries). Follow §4.8
    **verbatim** on every one of these load-bearing mechanisms — each has bitten a prior
    generation and each is a synthesis-drop risk if collapsed:
    **(a)** `_run_milestone` RETURNS the `MilestoneStatus` (+ discriminator payload) the
    loop's `MILESTONE_START`/`MILESTONE_END` emission uses; the **`milestone_index` payload
    key** (NOT the local `milestone_number` variable name) binds on those events;
    the seam signature MUST include **`timeout: int | None`** (`@incident: cde-41-1 B-2`):
    `run_foreman`'s `timeout` is passed by the loop into `_run_milestone(..., timeout=timeout, ...)`
    and forwarded to steps 12/14's `invoke_claude_cli(..., timeout=timeout)`. Do NOT drop it
    from the seam — the pre-amendment nine-param form did, making the operator's `--timeout` a
    DEAD flag (falls back to `invoke_claude_cli`'s internal `get_foreman_timeout()`). M26 forwards
    `timeout` to both phase calls; the cross-layer propagation test through `run_foreman` is M27's;
    **(b)** Phase 1 (Implement) and Phase 2 (Finalize) via `invoke_claude_cli`, passing
    **`project_path=str(project_path)`** as the cwd argument for **BOTH** calls (NOT
    `project_root`, NOT `Path.cwd()`); the Phase-1 model is
    **`resolve_phase1_model(milestone_number, phase1_model, phase1_model_map, model)` — FOUR
    POSITIONAL ARGUMENTS IN EXACTLY THIS ORDER (`@incident: cde-41-7 AR round-3 W-1 / round-5 X-1,
    n=2 with two DIFFERENT wrong orders on byte-identical input).** The signature is pinned in
    §4.8.1, which is M22's section and NOT in this milestone's excerpt, so this line is the only
    text carrying it to the caller. All four are same-shaped nullables, so a transposition type-checks
    and runs: passing the map where `phase1_model` belongs makes the tier-1 guard fire on a `str`
    (`AttributeError: 'str' object has no attribute 'items'`), and the reverse returns the whole dict
    as the model string. Match the parent's call inside `_run_milestone` exactly.
    **REQUIRED test `test_phase1_model_resolution_in_milestone` — assert the resolved VALUE, not just the call (X-1 has never had a detector):**
    drive `_run_milestone` with a `phase1_model_map` of `{2: "sonnet"}` for milestone 2 and assert the
    Phase-1 dispatch line reads `MILESTONE 2 Phase 1 model=sonnet`; repeat with a uniform
    `phase1_model` override and with neither flag (falls through to `model`). With `model="run-model"`,
    also assert the `model` each of the two CLI calls received: `["sonnet", "run-model"]`,
    `["haiku", "run-model"]`, `["run-model", "run-model"]` — Phase 2 always receives `model`
    (contract §7.1: `run_foreman` routes ONLY Phase 1). M22's own
    helper-level precedence tests call the helper directly with the right order and pass while
    this seam is transposed — they are not a detector for this.
    **REQUIRED — the Phase-2 pin is load-bearing and the elision is a silent red gate
    (`@incident: cde-41-1 SD-03b AR Mode-1 F-8`): write the pin EXPLICITLY on the Phase-2
    invocation too — NOT `await invoke_claude_cli(..., model=model, timeout=timeout)` with the
    cwd elided. If Phase 2 runs in the framework root instead of `project_path`, the
    `feat: MILESTONE_<N>` commit lands in the wrong repository, `_verify_canonical_commit`
    (which correctly uses `cwd=project_path`) finds no such commit, and EVERY milestone returns
    `PHASE2_FAILED`. A unit test asserting only the Phase-1 call passes — so the AC MUST assert
    the cwd-pin symmetry across BOTH `invoke_claude_cli` calls (see the test list below).**
    `@produces: SD-03b/foreman.phase2_project_path_pin`;


   *Must-carry — amendment #233:* there is NO Phase 3. After the step-15a gate passes, `_run_milestone` returns `COMPLETE`. Do NOT build `_run_phase3`, `_build_phase3_prompt`, a `PHASE3_PENDING` status, a `phase3_pending` state key, a HEAD bracket, or any write of `LIVING_ARCHITECTURE.md`. REQUIRED test `test_no_phase3_executed`: a green milestone makes exactly TWO CLI calls, returns `COMPLETE`, and leaves no `phase_3_*` key in `detail` (the loop test that reads `MILESTONE_END` is M27's).

   *Must-carry §4.8 step-14c surface (amendment #227):* after a green Phase 2 and BEFORE the 14b commit, scan `phase2_stdout` for a line beginning `OPERATOR REVIEW REQUESTED:`; when present set `detail["operator_review"]` to the text after it (last matching line, stripped, ≤300 chars — or `(no summary given)` when nothing follows the sentinel: an empty summary must still pause), log at WARNING, and proceed EXACTLY as if absent — commit, gate, `MILESTONE_END`. The pause itself is the loop's (M22, step 18a), not this body's. REQUIRED tests, one per line (amendment #265):
    - `TestExtractOperatorReview::test_extract_operator_review_cases`: the pure parser `_extract_operator_review(stdout) -> str | None` matches `line.strip().startswith("OPERATOR REVIEW REQUESTED:")`, so `"  OPERATOR REVIEW REQUESTED: foo"` → `"foo"` and `"**OPERATOR REVIEW REQUESTED:**"` → `None`; the LAST of two sentinel lines wins; a 400-character summary → its first 300; a bare sentinel → `"(no summary given)"`; no sentinel and `""` → `None`.
    - `test_phase1_sentinel_is_ignored`: the sentinel in Phase 1's stdout only → `COMPLETE`, no `operator_review` key.
    - `test_operator_review_is_extracted_and_the_commit_still_runs`: the sentinel in Phase 2's stdout → `COMPLETE`, the key set, the commit and gate still run, and the WARNING record equals `MILESTONE 3 Phase 2 requested operator review: <summary>` (amendment #313).
    - By property, name not prescribed (amendment #594): the sentinel in Phase 2's stdout and a failing commit → `PHASE2_FAILED`, `reason="commit_failed"`, and `detail["operator_review"]` still holds the summary.
    **(d)** the canonical-commit gate (step 15a) — call M24's `_verify_canonical_commit(project_path, milestone_number)`, taking **`project_path`**;
    **(e)** the four `MilestoneStatus` failure-path invariants — including the three VERBATIM
    `logger` literals (`@incident: cde-41-1 SD-03b AR Mode-1 F-11`, reached 0 milestones; they go
    to `logger.error` / `logger.info`, NOT to a file — the session log is retired, §4.7):
    the failure line **`PHASE 2 COMPLETION CHECK: FAILED`** (WITH colon), the failure trailer **`Cursor not advanced.`**, and the success line
    **`PHASE 2 COMPLETION CHECK: PASSED (HEAD: {head_subject})`**; do NOT paraphrase — the
    parent's regression tests assert these; **on a usage-limit pause the body stamps
    `detail["phase"]` (the ACTUAL paused phase 1/2 — NOT a constant) + `detail["returncode"]`
    (the real CLI rc — NOT the `-1` gate sentinel and NOT the timeout shape) +
    `detail["reason"] = "usage_limit_pause"` before returning
    `PAUSED_USAGE_LIMIT` — the third `detail` write site (round2 M-1); REQUIRED test
    `test_phase2_pause_detail_attribution`: a Phase-2 pause yields `detail["phase"] == 2` AND
    `detail["reason"] == "usage_limit_pause"` (returncode NOT `-1`, no `timed_out` key) in the
    `detail` dict `_run_milestone` fills, NOT `phase: 1` (the loop test that reads it from
    `MILESTONE_END` is M27's)**; **(f)** there is NO Phase 3 (amendment #233) — see the must-carry above; nothing is invoked after the gate;**
    **(g)** a success returns `COMPLETE` and writes no state: the cursor advance is the loop's
    (M22, step 17), so M26 asserts none. **The `MILESTONE <n> Phase 1
    model=<resolved>` log line belongs at the Phase-1 DISPATCH (step 12) — before the call, not
    after the milestone (`@incident: cde-41-6 SD-03b AR Mode-1 Q-6`; contract §4.8 step 12);**
    Package exports were appended in M22 — do NOT re-declare.
    *Retired surfaces (do NOT build, do NOT restore):* the **retrospective-briefing
    JIT refresh** (retired cde-41-5 P-1) and the **`foreman_session.log` session log** with any
    `_append_session_log` / `_SESSION_LOG_FILENAME` helper (retired §4.7). Phase narration goes to
    `logger` only; `.claude/{thread_id}.jsonl` is the sole on-disk observability artifact.
    *Must-carry (amendment #551):* REQUIRED property, by value (name not prescribed): with the
    CLI and git faked, a `_run_milestone` that returns `COMPLETE` leaves the paths under
    `project_path` exactly as they were before the call, and `.ai/foreman_session.log` does not exist.
    **Positive complement — the FILE is retired, the ENTRIES are REQUIRED (Q-4):** after **Phase 1
    and Phase 2** return from `invoke_claude_cli`, emit ONE unconditional `logger.info`
    `MILESTONE {n} Phase {p} exit_code={rc} duration={d:.1f}s stdout_tail={t!r} stderr_tail={t!r}`
    (`duration` spans the whole `_invoke_with_recovery` call, recovery waits included — §4.8.9),
    both tails bounded by a NAMED module-level `_PHASE_LOG_TAIL_CHARS = 500` (M24's) — a THIRD tail
    constant, distinct from `_CLI_CLASSIFY_STDOUT_TAIL_CHARS = 500` and
    `_PHASE1_CONTEXT_TAIL_CHARS = 4000`; do NOT share one constant and do NOT inline `500`. On a
    FATAL exit this line is the operator's ONLY account of why the build died (`@produces: SD-03b/foreman.per_phase_result_line`).
    *Must-carry (amendment #610):* REQUIRED, by property: a failing exit whose `stdout` and `stderr`
    are each 400 `x` and then 500 `y` ends its result line with `stdout_tail=` and `stderr_tail=` of
    exactly the 500 `y`, both.
    **REQUIRED tests — FOUR more, not one (S-2b):**
    `test_phase_exit_code_and_duration_lines` drives a clean milestone whose phases each return
    `(0, "ok", "")` and matches each phase's one INFO result line WHOLE (`re.fullmatch`) against
    `MILESTONE {n} Phase {p} exit_code=0 duration=\d+\.\ds stdout_tail='ok' stderr_tail=''`, so the
    duration carries exactly one decimal (amendment #562);
    `test_timeout_line_records_the_limit` drives an `asyncio.TimeoutError` on each phase and
    asserts the `logger.error` names the elapsed time AND the `limit={timeout}s` value; AND a
    failing-exit test, by property, parametrized over BOTH phases: `rc=3` with stdout `out` and
    stderr `boom` (Phase 2's after a clean Phase 1) still emits exactly one
    `MILESTONE {n} Phase {p} exit_code=3` line carrying `stdout_tail='out'` and
    `stderr_tail='boom'`; AND a usage-limit pause test, by property, parametrized over BOTH
    phases (Phase 2's after a clean Phase 1): the run returns `PAUSED_USAGE_LIMIT` and still emits
    exactly one `MILESTONE {n} Phase {p} exit_code=1` line carrying the limit message as its
    `stdout_tail` — each phase logs its line BEFORE its pause check. A line emitted only when
    `rc == 0` passes the first two.
    **"Unconditional" means every EXIT CODE, not every BRANCH (S-7):** on a timeout
    `invoke_claude_cli` never returned, so there is no rc and no streams — the timeout branch
    emits its TIMEOUT `logger.error` and NOTHING else, matching the parent. Do NOT emit a
    synthetic `exit_code=None … stdout_tail='' stderr_tail=''` line there: empty tails assert
    the streams were EMPTY when they were UNAVAILABLE, and a false record on the post-mortem
    channel is worse than an absent one.
    **REQUIRED test `test_timeout_line_records_the_limit` — the S-7 negation needs its own detector (`@incident: cde-41-7 AR round-5 X-4`):** drive an
    `asyncio.TimeoutError` on Phase 1 and on Phase 2 and assert the emitted records contain the
    TIMEOUT `logger.error` AND **no record containing `exit_code=`** for that phase. This is also a
    §7.1 acceptance criterion, not only a golden line. Asserting the
    error line alone leaves the absence unchecked. **Timeout payload (Q-5):** an
    `asyncio.TimeoutError` on Phase 1 or 2 writes `detail["returncode"] = None` **and**
    `detail["timed_out"] = True` — NOT `-1`; REQUIRED test (`test_timeout_line_records_the_limit`, `test_phase2_timeout_payload`) asserts the whole dict by equality, `detail == {"phase": p, "returncode": None, "timed_out": True}`, so an extra key such as `reason` fails. Unit tests per §4.8: Phase 1/2 flow (mock `invoke_claude_cli`) — the step-18a operator-review pause test belongs to M22, which drives the loop with this seam faked, and M26 does not write it — the
    **cwd-pin symmetry — a NAMED test in the list, not an AC line only
    (`@incident: cde-41-7 SD-03b AR Mode-1 T-3`):
    drive a full `_run_milestone` with `invoke_claude_cli` mocked and assert, over EVERY
    recorded call (Phase 1 AND Phase 2 — both route through
    `_invoke_with_recovery`), that `call.kwargs["project_path"] == str(project_path)` and
    `isinstance(call.kwargs["project_path"], str)`. Assert on the MOCK's kwargs, which is the
    parent's own idiom (`test_every_phase_pins_project_path_as_cwd`) — the phase call sites
    pass a `Path` and the `str()` conversion happens inside at the `invoke_claude_cli`
    boundary, so a test grepping for the token `str(project_path)` at the call site finds
    nothing and a per-call assertion survives a future re-route**, the commit-gate, the
    failure invariants.
    **M26 owns every SEAM test — any test asserting what `_run_milestone` does with the RESULT
    of an M22-owned helper, including the resolved Phase-1 model value (`@incident: cde-41-7 AR
    round-6 Y-1`).** P-6 partitions test ownership by SYMBOL, but a seam defect lives in neither
    symbol — it lives in the CALL from one to the other, so a seam test's driver and its subject
    belong to different milestones and it is homeless by default. It is M26's: M26 drives it. Do NOT
    skip a REQUIRED test below because the symbol it asserts on is M22's; P-6 is about who WRITES
    into `test_foreman.py` for a given symbol, and this sentence settles that for seam tests.
    **P-6 partitions a FILE among its writers, so name the file each milestone owns — not only the
    symbol (`@incident: cde-41-8 AB-2`):** M22, M26 and M27 share `test_foreman.py`, partitioned
    by what each test drives: M22's tests run the loop with `_run_milestone` faked, M26's call
    `_run_milestone` directly, and M27's run `run_foreman` with the real body or inspect a
    signature; **M23's recovery
    surface goes in its own `test_foreman_recovery.py`**, **M24's git-helper tests in
    `test_foreman_git.py`** and **M25's prompt tests in `test_foreman_prompts.py`** — FOUR orchestrator test files (`@incident: cde-41-8 AC-2`).
    Do NOT fold the recovery tests into `test_foreman.py` — it would
    add a fourth writer the partition above does not name, so M23 would arrive at the
    symbol-merge collision surface with no owner.

    **Budget:** ~200 lines, ~220s.
    *Must-carry — log-line register (amendment #235; contract §4.8 register, ★ rows):* `Phase {1|2} FAILED with exit code {rc}. stderr_tail=…`, `Phase 2 requested operator review: {summary}`, `commit FAILED with exit code {rc} (subject …). Cursor not advanced.`, and on success `MILESTONE {n} committed: {subject}`. REQUIRED tests, one per line, each asserting its record with `caplog` (amendment #259):
    - `test_phase1_failure`: Phase 1 returns `(3, "", "boom")` → `PHASE1_FAILED`, `detail == {"phase": 1, "returncode": 3}` exactly, one CLI call, no commit, ERROR `MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'`.
    - `test_phase2_failure`: Phase 2 returns `(5, "", "bad")` → `PHASE2_FAILED`, `detail == {"phase": 2, "returncode": 5}` exactly, no commit, ERROR `MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'`.
    - `test_clean_run_commits_and_completes`: a green run → `COMPLETE`, `detail == {}`, one commit and one gate call, INFO `MILESTONE 3 committed: <the subject _run_git_commit returned>`, and INFO `PHASE 2 COMPLETION CHECK: PASSED (HEAD: <that subject>)` (amendment #313).
    - `test_phase2_timeout_payload`: Phase 2 raises `asyncio.TimeoutError` → `TIMEOUT`, and `detail == {"phase": 2, "returncode": None, "timed_out": True}` (the whole dict, so an extra key fails).
    - `test_git_commit_failure_ends_milestone`: `_run_git_commit` returns `(1, "feat: MILESTONE_3 - Example Title")` → `PHASE2_FAILED`, `detail == {"reason": "commit_failed", "phase": 2, "returncode": 1, "expected_subject": "feat: MILESTONE_3 - Example Title"}` exactly (the returned subject, never a placeholder; amendment #260), no gate call, ERROR `MILESTONE 3 commit FAILED with exit code 1 (subject 'feat: MILESTONE_3 - Example Title'). Cursor not advanced.`
    - `test_operator_review_is_extracted_and_the_commit_still_runs`: the review line.
    *Must-carry (amendment #244 — cde-42-7 AR Mode-1 F-4):* `detail["written_subject"]` is set ONLY in the step-15a failure branch (six keys: phase, returncode, reason, written_subject, expected_prefix, head_subject); step 14b's success path sets nothing in `detail`. REQUIRED tests `test_written_subject_absent_on_complete`, `test_canonical_commit_gate_failure_detail`: a COMPLETE milestone's `detail` has no `written_subject`; a gate failure's `detail` equals those six keys once the decoy is removed: Phase 2 stdout carries `OPERATOR REVIEW REQUESTED: look here`, and the test asserts `detail.pop("operator_review") == "look here"` before comparing, which proves `detail` was updated in place, not rebuilt (amendment #259).

    *Must-carry (amendment #258) — the execution body's REQUIRED tests, the parent's by name, one per line (amendment #266):*
    - `test_both_phases_receive_the_target_persona_path`: the LIST of both CLI calls' `persona_file` equals `[expected, expected]`, `expected = str(Path(project_path) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")`.
    - `TestRunMilestoneFlow::test_phase1_pause_detail_attribution`: a Phase-1 usage-limit pause → `detail == {"phase": 1, "returncode": 1, "reason": "usage_limit_pause"}`, one CLI call.
    *Must-carry (amendment #285) — a REQUIRED test the contract states and no bullet carried, by property:*
    - The tail bound (contract §4.8.3): a Phase-1 failure whose stderr is `"x" * 400 + "y" * 500` logs a FAILED line EQUAL to `f"MILESTONE {n} Phase 1 FAILED with exit code {rc}. stderr_tail={'y' * 500!r}"`. A stderr shorter than `_PHASE_LOG_TAIL_CHARS` cannot tell a bounded tail from the whole stream.
    *Must-carry (amendment #446):* `_run_milestone` logs through the `logger` it receives. REQUIRED, by property: the direct `_run_milestone` tests pass a caller-supplied logger (not the module logger) and read the milestone's lines from THAT logger, so a body that logs through `logging.getLogger(__name__)` fails them.
    *Must-carry (amendment #451):* step 14 passes Phase 1's STDOUT to `_build_phase2_prompt`. REQUIRED, by value: `_run_milestone` with a Phase-1 CLI result of `(0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK")` sends a Phase-2 prompt that contains `PHASE1-STDOUT-MARK` and not `PHASE1-STDERR-MARK`. Phase 1's measured duration reaches the prompt too. REQUIRED, by property: with a Phase-1 CLI call that takes 0.2 s and `_PHASE1_PERF_FLAG_THRESHOLD` patched to `0.01`, the Phase-2 prompt carries the `NOTE: Phase 1 took` line and does not say `Phase 1 completed in 0.0s`.
    *Must-carry (amendment #619):* each phase passes its own number to `_invoke_with_recovery`. REQUIRED test, by property (name not prescribed): through `_run_milestone`, with `invoke_claude_cli` patched, a usage limit with no parseable reset in Phase 1 logs a banner naming `milestone 7 Phase 1`, and one in Phase 2, after a green Phase 1, `milestone 7 Phase 2`.
    *Must-carry (amendment #524):* step 13b — after a Phase 1 that returned `0` and did not pause, and before step 14 builds the Phase-2 prompt, `_run_milestone` awaits M24's `_run_git_intent_to_add(project_path, logger)`; not after a failed, timed-out or paused Phase 1. Its return code is not read, and an `Exception` it raises is caught and logged at WARNING as `MILESTONE {n} intent-to-add raised {exc!r} — continuing`; the milestone goes on. REQUIRED tests, by property (names not prescribed): (1) both phases green → called exactly once with `(project_path, logger)`, after the first CLI call and before the second; (2) Phase 1 failed, timed out or paused → not called; (3) it raises `RuntimeError("x")` → Phase 2 and the commit still run, the status is `COMPLETE`, and the only WARNING is `MILESTONE 3 intent-to-add raised RuntimeError('x') — continuing`; (4) it raises `asyncio.CancelledError` → the cancellation leaves `_run_milestone` and Phase 2 is never called (amendment #610). Every direct `_run_milestone` test fakes the helper, so no test runs git in a directory that is not a repository.
    *Settled (amendment #631):* no test of this milestone runs a real milestone or a live Claude CLI, and none forces a live operator review. The gate does all three (§7.2 steps 10, 12 and 17), so none needs a declaration.
    These tests go into `test_foreman.py` beside M22's: M26 does NOT re-declare `TestRunForemanFailurePaths`, `TestFailingAmendmentIsNonFatal`, `TestRunForemanPausePath`, `TestRunForemanValidationAndPaths`, `TestOperatorReview` or any other test M22 wrote — a same-named class or function later in the file silently replaces M22's.

27. **M27 - Foreman Execution Through the Loop (Covers Contract §4.8.3).**
    Write the `test_foreman.py` tests that run M22's `run_foreman` loop with M26's REAL
    `_run_milestone` body, and the four signature-introspection detectors. **This milestone writes
    NO production code:** every symbol it tests is built by M22–M26 and specified there, so a test
    here that fails on code meeting those specifications is a test defect, not a reason to change
    `foreman.py`. Patch `invoke_claude_cli`, `config_loader.get_recovery_config` and the four git
    helpers `_run_git_commit`, `_verify_canonical_commit`, `_run_git_amend` and `_run_git_intent_to_add`
    (the loop calls `_run_git_amend` at step 16a; `_run_milestone` calls `_run_git_intent_to_add` at
    step 13b); do NOT fake `_run_milestone`. A test that asserts what
    `_run_milestone` RECEIVES (the seam-arguments test, the effort-resolution test, the
    events-payload test below) wraps the real function in a spy that records its arguments and
    then awaits the real `_run_milestone` with them, so its body still runs; never a replacement
    that returns a status of its own.
    **Test ownership — M27 owns ALL `test_foreman.py` integration tests over M22's symbols**
    (`run_foreman`, `_resolve_project_root`) (`@incident: cde-41-2 P-6`): M22 and M26 do NOT write
    the REQUIRED tests below (all three write `test_foreman.py`; duplicated ownership collides at
    symbol-merge). The B-5 cross-CLI resolver-agreement test imports `scripts/foreman.py` and is M28's.
    **FOUR signature-introspection detectors are REQUIRED, all M27-owned in `test_foreman.py`
    (`@incident: cde-41-8 AC-1`).** A value-level call test cannot see a SHAPE, and the LSE both
    defines and calls each symbol inside one milestone, so the milestone is internally consistent
    and every mock passes:
    1. `_invoke_with_recovery` — eight params in the order `prompt, project_path, milestone_number, phase, model, timeout, recovery, effort`; `prompt` is `POSITIONAL_OR_KEYWORD` and the other seven are `KEYWORD_ONLY` (amendment #237, #258); `effort` defaults to `None` (amendment #631); `logger` ABSENT (R-3) — the parent's `test_invoke_with_recovery_signature`;
    2. `_run_git_amend` — EXACTLY two params `(project_path, logger) -> int` (M-2); the existing
       behaviour tests (two `create_subprocess_exec`, zero `create_subprocess_shell`) are blind to
       arity, which is what M-2 was;
    3. `foreman.logger.name == <module __name__>` — a hand-picked `getLogger("foreman")` MUST fail
       (R-2); `caplog` cannot see this, it captures records not the logger's identity (R-1).
    4. `_run_milestone` — thirteen params in the order `milestone_number, milestone_path, thread_id,
       project_path, model, phase1_model, phase1_model_map, container_name, timeout, logger, detail,
       effort, phase1_effort`; `effort` and `phase1_effort` are `KEYWORD_ONLY`, default `None`
       (amendment #237) — the parent's `test_run_milestone_signature`.
    **REQUIRED — B-1 read-miss persistence test (`@incident: cde-41-1 B-1; cde-41-2 P-1`):** the
    property is **cross-connection persistence**, so `:memory:` is UNUSABLE (it dies with its
    connection — the step-6 `finally: repo.close()` destroys it before any read-back; `.absolute()`
    also mangles it; `run_foreman` has no repo-injection seam). Instead: (1) file-backed
    `db_path = tmp_path / "data" / "threads.db"` — an **explicit carve-out from the coding persona's
    `:memory:` rule** (that rule targets deadlock on the shared volume DB, NOT a test-local
    `tmp_path` file with `try/finally: close()`); (2) `monkeypatch.setattr(foreman,
    "_resolve_project_root", lambda: tmp_path)` so `run_foreman` builds its own repo against the tmp
    file (also exercises B-5); (3) after `run_foreman` returns on a read-miss thread_uuid, open a
    **second** `ThreadRepository` on the same path and `assert await repo2.read(thread_uuid) is not
    None` (own `try/finally: close()`). Do NOT revert to a mock (reinstates B-1's vacuity); do NOT
    downgrade to *"`repo.create` was invoked"* (a spy = a mock; tests presence, not persistence).
    *Must-carry (amendment #285):* the read-miss `repo.create(uuid=thread_uuid)` takes the canonical UUID, never the raw `--thread` value (contract §4.8.2 step 7). REQUIRED test, by property, on the same file-backed harness: a run given the UPPER-CASE form of a UUID with no row seeded inserts the row under the canonical form — the second repository reads it back by the canonical form — and a second run given the same upper-case form logs no `not found` warning and inserts no second row.
    **REQUIRED — B-2 timeout cross-layer propagation test (`@incident: cde-41-1 B-2; cde-41-2 P-4`):**
    call `run_foreman(timeout=<non-default>)` with `invoke_claude_cli` **mocked** and assert the mock
    received `timeout=<non-default>` (NOT `get_foreman_timeout()`'s default). This is the ONE test that
    spans the seam — per-layer tests each pass while the value is dropped between them (exactly how B-2
    survived cde-41-1); a per-layer suite is NOT a substitute.
    *Must-carry (amendment #236 — §4.8.2 step 4a's REQUIRED test, carried HERE because it needs M22's loop AND M26's body; cde-42-5 shipped without it):* drive `run_foreman` with NO `model` (patch `config_loader.get_default_claude_model`), let both phases run, and assert both `invoke_claude_cli` calls received the configured name — the parent's `TestRunWideModel::test_no_phase_reaches_the_cli_with_model_none`.
    *Must-carry (amendment #258) — the loop-level REQUIRED tests, the parent's by name, one per line (amendment #266):*
    - `TestRealFlowThroughRunForeman::test_failure_detail_reaches_milestone_end`: the REAL `_run_milestone` through `run_foreman` over milestones 1 and 2, milestone 2's Phase 1 returning `(9, "", "err")` → exit 1; the last `MILESTONE_END` in `.claude/<thread>.jsonl` has `status == "phase1_failed"`, `phase == 1`, `returncode == 9`; the thread row, read back afterwards from a SECOND `ThreadRepository` over the same file-backed `threads.db` (the B-1 harness), has `status == "phase1_failed"` — a fake repository that records the status passed to `update` does not satisfy it (amendment #576).
    - `TestDispatchAndEvents::test_defaults_and_seam_arguments`: `run_foreman(timeout=99, phase1_model="p1", phase1_model_map={1: "mapped"}, phase1_effort="low")` with configured model `"cfg-model"` and no configured effort passes `_run_milestone` exactly those values, `container_name=f"{project}-delta-1"`, the module logger and `effort=None`: eleven positional arguments in the pinned order, then `effort` and `phase1_effort` by keyword (amendment #313).
    - `TestDispatchAndEvents::test_milestone_events_payloads`: one milestone (4) whose Phase 1 CLI call returns `(0, "", "")` and Phase 2 returns `(7, "", "bad")`, through the REAL `_run_milestone` body behind the delegating spy (never a `_run_milestone` that returns the status or writes `detail` itself), makes `run_foreman` return `1` and write exactly two events; `MILESTONE_START` carries `milestone_index`, `milestone_name`, `container` (the payload key; its value is `container_name`), both models and both efforts and NO `milestone_number`; `MILESTONE_END` carries `status == "phase2_failed"`, `phase == 2`, `returncode == 7` and a float `duration_seconds`.
    *Must-carry (amendment #285) — REQUIRED tests the contract states and no bullet carried, each by property:*
    - Effort resolution through the loop (contract §4.8.1): `run_foreman` with `config_loader.get_default_claude_effort` patched to `"xhigh"` and `phase1_effort="low"` → `MILESTONE_START` carries `effort == "xhigh"` and `phase1_effort == "low"`, and `_run_milestone` receives `effort="xhigh"` and `phase1_effort="low"` by keyword.
    - The START payload's resolved values (contract §4.8.1, step 11): `run_foreman` with `get_default_claude_effort` patched to `"xhigh"` and NO `phase1_effort`, `phase1_model` or phase-1 map → `MILESTONE_START` carries `phase1_effort == "xhigh"` and `phase1_model` equal to the run `model`: the resolved values, never the raw `None` arguments.
    - A Phase-2 pause through the loop (contract §4.8.3, the `detail` pin; M26 asserts the same on `detail`): Phase 1 clean and Phase 2 a usage-limit line with no parseable reset → `run_foreman` returns `2`, and the last `MILESTONE_END` has `status == "paused_usage_limit"`, `phase == 2`, `reason == "usage_limit_pause"` and `returncode != -1`.
    - A green milestone through the loop (contract §4.8.3, no Phase 3): → `run_foreman` returns `0` after exactly two CLI calls, the last `MILESTONE_END` has `status == "complete"` and no key beginning `phase_3`, and the cursor reads `1`.
    - The step-15a gate failure through `run_foreman` (contract §4.8.3 step 15a): with `_verify_canonical_commit` overridden by a failing `AsyncMock` → `run_foreman` returns `1`; `foreman_state.json` is not written; `MILESTONE_END` carries `phase: 2`, `returncode: -1`, `reason`, `expected_prefix` and `head_subject`; and a `logger.error` record carries `PHASE 2 COMPLETION CHECK: FAILED` and `Cursor not advanced.`
    *Settled (amendment #631):* no test of this milestone breaks `foreman.py` on purpose to see a test fail, and none runs a live Claude CLI. The build review runs the mutants and the gate runs the real milestone (§7.2 steps 10, 12 and 17), so neither needs a declaration.
    *Must-carry (amendment #446) — by property:* a completed milestone through `run_foreman` makes exactly one `_run_git_amend` call, and the `logger` it receives `is foreman.logger`.
    **Budget:** ~180 lines, ~180s.
    These tests go into `test_foreman.py` beside M22's and M26's: M27 does NOT re-declare any test class or function M22 or M26 wrote — a same-named class or function later in the file silently replaces the earlier one.

28. **M28 - Foreman CLI (Covers Contract §4.9 + §4.10).**
    Implement `modules/orchestrator/scripts/foreman.py` per §4.9 — the **sole CLI surface**
    (wrapper-script; the engine is library-only). §4.9 carries the load-bearing literals:
    the **two-path `sys.path` bootstrap** (BOTH `orchestrator/src` + `core/src`) and
    **`load_dotenv()` at module top** (both ported into the contract this migration) — REQUIRED, by property: in the source, `sys.path.insert` precedes `load_dotenv()`, which precedes the first `import app.` (amendment #537), the
    argparse flags (`--thread` canonical + `--thread-id` alias per Amendment #134 /
    `--build` bare-name — regex `^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z` MUST
    reject `.`/`..`/`...`/leading-dot (`@incident: cde-41-3 build-review J-2`;
    byte-identical to plan.py per C-013; REQUIRED negative test enumerates
    `..`/`.`/`...`/`.hidden`/`a..b`/**`"name\n"` (trailing-newline — the ONLY input that
    distinguishes `\Z` from `$`; `@incident: cde-41-5 build-review L-6`)** + canonical-form
    assertion) / `--container` optional /
    `--model` default `get_default_claude_model()` / `--phase1-model` /
    `--phase1-model-map` + `load_phase1_model_map` (int-key coercion, `_`-comment keys; a directory or a non-UTF-8 file is a `ValueError` naming the path, two REQUIRED tests;
    fail-loud; Amendment #147) / `--effort` (default `get_default_claude_effort()`) and
    `--phase1-effort` (default `None`), both `choices=CLAUDE_EFFORT_LEVELS`, threaded through
    `run_execution`'s keyword-only `effort` / `phase1_effort` into `run_foreman` and named on the
    startup line (Amendment #237) / `--timeout` / `--dry-run`), the
    module-alias engine binding (§4.9, amendment #280: `import app.orchestrator.foreman as
    foreman_engine`, and EVERY engine call is `foreman_engine.<name>(…)` —
    `_resolve_project_root`, `discover_milestones`, `run_foreman` — never `from … import`, since
    the tests patch `foreman_engine.<name>`), and the `setup_logging` in-body rule.
    **`setup_logging()` carries two pins beyond the in-body rule.** (1) It MUST raise the
    ENGINE's package logger to INFO — `logging.getLogger(foreman_engine.__name__.rpartition(".")[0])
    .setLevel(logging.INFO)` — because `__name__` here is the CLI SCRIPT's module and the engine's
    own logger would otherwise inherit root's ERROR and emit NOTHING on a real run (R-1: ten
    suppressed sites, including the per-phase result line and the usage-limit pause banner).
    Derive the package, never write `"app.orchestrator"` as a literal. Keep root at ERROR so
    third-party chatter stays silent — records still emit, because a HANDLER's level gates
    emission, not an ancestor logger's. (2) **ONE STREAM:** the script's own handler is a bare
    `logging.StreamHandler()` (stderr), NOT `StreamHandler(sys.stdout)` — the engine's records
    reach the operator via ROOT's handler, which `basicConfig` puts on stderr, so an explicit
    stdout handler splits the two halves and a plain `> build.log` redirect silently drops every
    engine line. REQUIRED tests (`test_engine_logger_enabled_for_info_and_warning`, `test_engine_package_level_is_info`, `test_root_and_script_handlers_stream_to_stderr`, `test_live_subprocess_engine_info_reaches_stderr`, and one by property, not name: after `setup_logging()` the root logger's level is `ERROR` and `logging.getLogger("httpx").isEnabledFor(logging.INFO)` is false): `isEnabledFor(INFO)` on the production config (NOT `caplog`,
    which forces level 0 and would pass either way), package-level placement, third-party still
    quiet, both handlers on the same stream, and a live `subprocess.run` asserting an engine
    sentinel reaches the captured stream while a third-party sentinel does not (`@produces: SD-03b/foreman_cli.setup_logging.engine_package_level`).
    (3) **FORMAT (S-5) — the third and final pass over this function** (R-1 the level, D-1 the
    stream, S-5 the form). Declare `_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s -
    %(message)s"` and `_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"` as module constants and apply BOTH
    to BOTH sinks: `basicConfig(level=logging.ERROR, format=_LOG_FORMAT, datefmt=_LOG_DATEFMT)`
    for the engine's route through root, and `handler.setFormatter(logging.Formatter(
    _LOG_FORMAT, datefmt=_LOG_DATEFMT))` for the script's own handler. Omitting either is
    SILENT and both were omitted: root falls back to `BASIC_FORMAT`, the bare handler emits the
    raw message, the two halves D-1 just converged onto one stream render in two different
    shapes, and **neither carries a timestamp** — leaving `duration=` as the only temporal
    information in the whole channel, so the operator cannot place a failure in wall-clock time
    or align it with `.claude/{thread_id}.jsonl`. REQUIRED test `test_formatters_are_symmetric`: assert BOTH handlers' formatter
    `_fmt == _LOG_FORMAT` (one sink alone is blind to the split that caused this).
    (4) **ONE HANDLER (S-6):** guard the handler construction with `if not
    module_logger.handlers:`. Production calls `main()` once so an unguarded `addHandler` is
    invisible in a build run — but three `setup_logging()` calls in one process stack three
    handlers and print every line three times, which is any repeated-`main()` test surface. Do
    NOT instead clear `.handlers` on entry. REQUIRED test `test_repeated_calls_do_not_stack_handlers`: call `setup_logging()` three times,
    assert `len(module_logger.handlers) == 1`. The negation has its own REQUIRED value (amendment #521; name not
    prescribed): with a `logging.NullHandler()` added to `module_logger` (and no other handler) before the call,
    after `setup_logging()` `module_logger.handlers` EQUALS `[that handler]`.
    Follow §4.9 verbatim. Unit tests per §4.9.
    **Moved here from M24 by amendment #232 (cde-42-4 M24 D-1 / M25 F-1): the third leg imports `scripts/foreman.py`, which THIS milestone ships, so M24 could not run it.**
    **REQUIRED — B-5 cross-CLI resolver-agreement test (`@incident: cde-41-1 B-5; cde-41-2 Q-2` / C-009):** import
    `plan`, the Foreman engine, AND the CLI wrapper (`scripts/foreman.py`), and under a fixed env assert
    `plan._resolve_db_path()`, the engine's `_resolve_project_root() / "data" / "threads.db"`, **and the
    CLI's resolved root** (the parent's `TestCrossCliResolverAgreement`, which derives it inline and defines no helper; read back from a `milestones_dir` of `<root>/data/<project>/.ai/milestones`, the root is `milestones_dir.parents[3]` and the DB `milestones_dir.parents[2] / "threads.db"` — NOT `.parent.parent`, which is the project directory and can never equal the shared DB's parent; amendment #251 — cde-42-8 M25 D-1) all agree on the SAME absolute root —
    under `DELTA_FRAMEWORK_ROOT` set, under `/app` (mock `_app_root_exists`→True, run from a directory other than `/app`, amendment #539), and under the bare
    `cwd` fallback. THREE files, not two: the CLI dry-run (gate step 8) must resolve the same root the
    live engine does, or it enumerates from a different DB/dir than the run executes against. Each suite
    otherwise uses its own `tmp_path`, so none can see the divergence.
    *Must-carry (amendment #283):* the existence check precedes the name regex, and a REQUIRED case detects the order: `--build a..b` fails the regex AND names no directory, so `main()` exits `1` with `Project directory not found` and raises no `ValueError`. The `absent` and `..` cases give the same result in either order.
    *Must-carry (amendment #614; §7.1):* a `--build` that names no directory never reaches the engine. REQUIRED property (name not prescribed): `main` returns `1` and `run_foreman` is never awaited.
    *Must-carry (amendment #619):* the script exits with `main`'s return value. REQUIRED property (name not prescribed): `foreman.py` executed as `__main__` with a `--build` that names no directory ends in `SystemExit` with code `1`, the value `main` returned; a guard that drops the value exits 0 there.
    **Budget:** ~490 lines, ~380s.
    *Must-carry (amendment #240 — cde-42-6 AR Mode-2 B-1):* `run_execution` forwards `container_name` UNCHANGED — `None` reaches `run_foreman`, which alone builds `f"{project_name}-delta-1"` (§4.8 step 4); the CLI layer never constructs the default (cde-42-6's M25 both forbade and prescribed it, and shipped the CLI default). REQUIRED test, specified by the PROPERTY it asserts (name not prescribed): patch `run_foreman`, call `run_execution(container_name=None, …)`, assert `run_foreman` received `container_name=None` and `run_execution`'s source WITH ITS DOCSTRING STRIPPED (an AST strip of every docstring; amendment #541) has no `delta-1` — a raw `inspect.getsource` scan fires on prose that names the proscribed form (amendment #244 — cde-42-7 AR Mode-1 L-7). And, by value: `main([... "--container", "box"])` reaches `run_foreman` with `container_name == "box"` (a `run_execution` that always forwards `None` passes the `None` test alone).
    *Must-carry (amendment #244 — cde-42-7 AR Mode-1 F-5):* the dry-run lines are `  {milestone_number}. {milestone_path.name}` — the milestone number, not a position. REQUIRED tests: one by value (name not prescribed): milestones 2, 10 and 1 on disk print `  1.`, `  2.`, `  10.` in that order; one specified by the PROPERTY it asserts: a spy on `discover_milestones` receives `<target>/.ai/milestones` positionally and the target as `project_path=` by keyword; and, by property, with milestones 1–3 on disk and cursor `1`, the dry run prints exactly `  2. MILESTONE_2.md` and `  3. MILESTONE_3.md` after its header.

    *Must-carry (amendment #285) — the contract's other M28 MUSTs (§4.9, §4.10, §7.1), five REQUIRED tests, each by property:*
    - Forwarding through `main()`: `main([... "--effort", "high", "--phase1-effort", "medium"])` → `run_foreman` receives `effort="high"` and `phase1_effort="medium"`; `main([... "--phase1-model", "model-p1", "--phase1-model-map", <file holding {"1": "model-a", "_note": 1}>])` → `run_foreman` receives `phase1_model="model-p1"` and `phase1_model_map == {1: "model-a"}`, and `main` returns `run_foreman`'s exit code.
    - The dry-run dispatch: `main([... "--dry-run"])` on an existing target returns `0` and prints `Execution plan for project '<name>':`, with `run_foreman` never awaited.
    - Library-only (§7.1): an `ast` walk of the ENGINE module finds no `if __name__ == "__main__":` comparison and no top-level `main` or `parse_arguments`.
    - The five facade exports (§4.10): each of `run_foreman`, `discover_milestones`, `log_event`, `MILESTONE_START`, `MILESTONE_END` is a key of `_LAZY_IMPORTS` and resolves as an attribute of `app.orchestrator`, and the earlier keys (`init_project`, `start_target_runtime`, `BootstrapError`) are still present.
    - `inspect.iscoroutinefunction` holds for `main`, `run_dry_run` and `run_execution` — `run_dry_run` is `async` although it awaits nothing (§4.9).
    *Must-carry (§4.9) — the parse surface and the dry-run log line, REQUIRED tests, each by property:* given only `--thread` and `--build`, every other flag's default by value (`model`, `timeout`, `effort` from their `config_loader` accessors, tested with each accessor patched to a value the shipped `workflow.yaml` does not hold, amendment #610; `container`, `phase1_model`, `phase1_model_map`, `phase1_effort` `None`; `dry_run` `False`); a missing `--thread`, `--build` or both → `SystemExit` code `2`; `--effort extreme` and `--phase1-effort extreme` → `SystemExit`; every level of `CLAUDE_EFFORT_LEVELS` is accepted by `--phase1-effort`, by value (amendment #521): `--effort high --phase1-effort low` parses to `(args.effort, args.phase1_effort) == ("high", "low")`; `-m x` → `SystemExit` (no short alias); `main()` without `--container` → `run_foreman` receives `container_name=None`; and `run_dry_run(<uuid>, "demo", logger)` logs `Dry run for thread <uuid> against <target path>` at INFO on that logger.
    *Must-carry (amendment #635):* `--effort` takes the same levels as `--phase1-effort`. REQUIRED value (name not prescribed): every level of `CLAUDE_EFFORT_LEVELS`, `xhigh` included, is accepted by `--effort` and lands in `args.effort`. Do NOT write the choices as a literal tuple; they are `config_loader.CLAUDE_EFFORT_LEVELS`.
    *Must-carry:* `setup_logging()` returns the module-scope `logger`, at `INFO`, with `propagate is False` — REQUIRED, by property; with propagation on, every script line also reaches root's handler and prints twice.
    *Must-carry:* REQUIRED tests, by PROPERTY (names and classes are not prescribed) (§4.9): `main()` forwards `project_name`, `timeout` and `model` to `run_foreman` by value. The test passes `--timeout` and `--model` values other than their defaults, and asserts each kwarg EQUALS the value given and `project_name` EQUALS `--build`, beside the effort flags. The foreman CLI's `_PROJECT_NAME_RE.pattern` is byte-identical to `plan.py`'s.
    *Must-carry (amendment #441):* two REQUIRED tests through `main()`, by value (names not prescribed). (1) `main(["--thread", <uuid>, "--build", "demo", "--container", "box"])` → `run_foreman` receives `container_name == "box"`. (2) With `run_foreman` mocked to return `7` and no `--container`: `main(["--thread", <uuid>, "--build", "demo", "--phase1-model", "model-p1", "--phase1-model-map", <file holding {"1": "model-a", "_note": 1}>, "--model", "gate-model", "--timeout", "9"])` returns `7`, and `run_foreman` receives `project_name == "demo"`, `model == "gate-model"`, `timeout == 9`, `phase1_model == "model-p1"`, `phase1_model_map == {1: "model-a"}` and `container_name is None`.
    *Settled (amendment #631):* no test of this milestone runs a real milestone through the script. The gate does (§7.2 steps 10 and 12), so it needs no declaration.
    *Must-carry (amendment #507):* `--build` names the build; `--project demo` is refused at parse, exit `2`, the argparse error message ending `did you mean --build demo?` (amendment #541), before the thread id is checked: REQUIRED value (amendment #519), `main(["--thread", "notauuid", "--project", "demo"])` raises `SystemExit` code `2`, not `ValueError`, with that hint on stderr, and `run_foreman` is never awaited; `--project=demo` as one argument is refused the same way, exit `2` with the same hint (REQUIRED value, amendment #614), so do NOT find the flag by scanning `argv`; `--help` lists `--build` as a visible option row, a line matching `^  (?:-\w, )?--build(?![\w-])`, never `argparse.SUPPRESS` (amendment #508) (both REQUIRED, by property).

**[END-OF-DIRECTIVE OPERATOR GATE — §7.2 of `SD_03b_Execution_Engine.contract.md`.]**
