# Interface Contracts

Cross-component facts that the directive layer does not own.

Each entry describes a single contract — a string, method name, schema
shape, or other fact that one component writes and another reads. These
facts are not owned by any single directive because they span multiple
components. This file is their canonical home.

Entries are added on **two triggers only**: a gate incident whose root cause is
two components disagreeing on a fact neither owns, or a cross-directive
reference the Phoenix Architect has actually **authored** in a directive. A
declared cross-reference is a concrete fact, not a prediction. Do not
speculatively enumerate contracts — a failure *imagined* rather than a
reference *written* does not qualify. The admission test is ownership, not
importance: if any single directive owns the fact, it belongs there, not here.
See `README.md` in this directory for the workflow.

---

## Entry Schema

Each contract has the fields below. Use them verbatim so the file can be
parsed or grepped reliably.

```
### C-NNN - <Short Name>
- **Fact:** <the exact, verbatim thing the contract requires>
- **Producer:** <file path>::<symbol>
- **Consumer(s):** <file path>::<symbol> (one per line, or comma-separated if short)
```

**Three fields, and no fourth.** The incident that motivated a contract, its rationale
and any drift narrative never go here. This file is read at face value by the coding
agent, so a historical note beside a `Fact` is indistinguishable from a requirement.

The `Fact` field must be precise enough that a coding agent writing either
side of the contract from scratch cannot accidentally violate it.

---

## Contracts

> **Reading rule.** Every field in this file is **live and
> face-value**: a `Fact` is a current requirement, a `Producer`/`Consumer` names code
> that exists in the parent right now. A retired entry is a numbered stub that carries
> **NO prescription**; its number is not reused.

---

### C-001 — Foreman No-Milestones Termination Signal

- **Fact:** When `run_foreman()` finds no unprocessed milestones, it MUST
  print the exact string `No unprocessed milestones found. Exiting.`
  (followed by a trailing newline from `print()`) to **stdout**. The string
  must be printed regardless of whether a session log is also written.
- **Producer:** `modules/orchestrator/src/app/orchestrator/foreman.py::run_foreman` (no-milestones branch)
- **Consumer(s):** the SD-03b §7.2 gate script the Integration Engineer writes in each build,
  which reads the resume run's stdout for this exact substring, and
  `modules/orchestrator/tests/test_foreman.py`.

### C-002 — ThreadRepository CRUD Method Names

- **Fact:** `ThreadRepository` exposes the async methods `create`, `read`,
  `update`, and `delete`. It does **NOT** expose `get`, `save`, `fetch`, or
  `put`. All call sites that interact with a thread by id use `read()` and
  `update()` — never `get()` or `save()`.
- **Producer:** `modules/core/src/app/core/persistence.py::ThreadRepository`
- **Consumer(s):** `modules/orchestrator/src/app/orchestrator/foreman.py`
  (any function that loads or persists a thread), plus tests that exercise
  repository methods directly.

### C-004 — RETIRED

> **Retired — carries NO live prescription.** Its producer and consumer no longer exist.

### C-005 — RETIRED

> **Retired — carries NO live prescription.** Its producer and consumer no longer exist.

### C-006 — Lazy-Export Cumulative-Enumeration Spec Authoring

- **Fact:** When a milestone spec prescribes additions to a list-shaped surface that is shared across multiple directives (the canonical case is `modules/orchestrator/src/app/orchestrator/__init__.py::_LAZY_IMPORTS` — a dict accumulating exports from every directive that contributes to the orchestrator package), the spec MUST enumerate the cumulative *set* the surface must contain — not just the new entries, and **not** a final count. Required template form: *"This is **additive**; the N new keys below are appended to the existing `_LAZY_IMPORTS` dict. Existing keys preserved verbatim — listed below — additive only; no prior key is removed. The dict MUST contain at least the following keys: [explicit list of M prior + N new entries]."* The template generalizes to any list-shaped additive surface (CLI flag sets, env-var schemas, registered handlers, file/path manifests) where new entries from later directives must coexist with prior-directive entries. **The contract is set-shaped, not count-shaped:** "MUST contain at least" is the assertion; a literal "final dict size: M+N" arithmetic is fragile because upstream additions made within the same directive between plan-authoring and Phase 1 execution can move the floor (cycle-6 vindication, see Incident below).
- **Producer:** Lead Systems Engineer persona during milestone authoring (`blueprints/personas/LEAD_SYSTEMS_ENGINEER.md` §"The Law of Cumulative Enumeration"). The synthesizer that produces `MILESTONE_NN.md` files from directive §4.x text is the load-bearing surface.
- **Consumer(s):** Claude Coding Agent (`blueprints/personas/CLAUDE_CODING_AGENT.md`) reading milestone specs at Phase 1 implementation time. The Adversarial Reviewer's pre-review (`blueprints/personas/ADVERSARIAL_REVIEWER.md` Mode 1 — arity drops), which catches cases where the producer omits the cumulative enumeration.

### C-007 — LSE→Foreman Milestone Output Directory

- **Fact:** LSEAgent writes milestone files (`MILESTONE_{N}.md`) to the
  literal subpath `<project_context>/.ai/milestones/` (NOT
  `<project_context>/.ai/`, NOT `<project_context>/milestones/`, NOT any
  other subdirectory). The Foreman's `discover_milestones()` reads from
  the same literal subpath. Both sides MUST use `.ai/milestones/`
  verbatim. The `milestones_dir = project_path / ".ai" / "milestones"`
  computation in `run_foreman` (SD-03 §4.8 step 2) and the LSE-side glob
  scan + write target (SD-03 §4.3 step 6 + §4.3 Phase 2 final write loop)
  resolve to byte-identical paths. The plan-file (`MILESTONE_PLAN_{stem}.md`, `{stem}` = the directive file's stem — the form C-012 names and `engineering.py::_finalize_plan` writes)
  ALSO lands under the same `.ai/milestones/` directory, but the contract
  in this entry is specifically about the `MILESTONE_{N}.md` files
  consumed by the Foreman discovery loop.
- **Producer:** `modules/core/src/app/core/agents/engineering.py::LSEAgent.execute`
  (write target in `_generate_milestone` Phase 2 final write loop).
- **Consumer(s):** `modules/orchestrator/src/app/orchestrator/foreman.py::run_foreman`
  (computes `milestones_dir`, passes to `discover_milestones`);
  `modules/orchestrator/src/app/orchestrator/foreman.py::discover_milestones`
  (globs `MILESTONE_*.md` under the directory).

### C-003 — Observability Event Flat Schema

- **Fact:** `log_event()` constructs each JSONL entry by spreading the
  `payload` dict into the top level of the entry (via `**payload`). As a
  result, fields passed in `payload` (for example `milestone_index`,
  `track`, `tool_name`) are accessed on each event at the **top level** —
  there is **no** `payload` key in the emitted events. Readers must use
  `event["milestone_index"]`, **NOT** `event["payload"]["milestone_index"]`.
- **Producer:** `modules/orchestrator/src/app/orchestrator/observability.py::log_event`
- **Consumer(s):** the operator console, outside the framework tree —
  `delta_console/follow.py` rebuilds per-milestone windows from
  `MILESTONE_START` / `MILESTONE_END` pairs and reads `record.get("milestone_index")`
  top-level. No reader lives inside the framework: `observability.py` defines
  only `MILESTONE_START`, `MILESTONE_END` and `async def log_event`. **Any reader,
  wherever it is built, MUST read `event["milestone_index"]` (top-level), never
  `event["payload"]["milestone_index"]`.**
  Live readers today are gate harnesses that glob the `event_type` literals and
  observability test fixtures.

### C-008 — RETIRED

> **Retired — carries NO live prescription.** Its producers were `run_X_workflow` dispatchers that
> no directive in this parent defines. If a workflow-dispatcher directive returns, reinstate the
> dispatcher's execute-vs-synthesize mode together with a test assertion for it.

### C-009 — Thread-DB Filename (`threads.db`)

- **Fact:** The Plan CLI (producer) and the Foreman (consumer) MUST open the
  SAME on-disk SQLite database for the workflow thread. Its filename is the
  literal `threads.db`, always at `<root>/data/threads.db` (never under a
  per-project subdir, never at the target-project root). The Plan CLI resolves
  `<root>` via the three-tier `_resolve_db_path()` (env `DELTA_FRAMEWORK_ROOT` →
  `/app` → `cwd`); it `repo.create()`s the thread row there and prints
  `Thread: {uuid}`. The Foreman opens `<root>/data/threads.db` and does
  `repo.read(uuid)`. **The filenames `delta.db`, `delta_core.db` and `app.db` are all
  FORBIDDEN on both sides** — every one is a legacy name.
  **The `ThreadRepository` constructor default (SD-01 §4.4, the "Constructor signature" bullet) is this SAME literal**,
  so an implementer who fills an elided filename from the nearest visible literal gets the correct name.

  **The filename carries no namespace token.** Never name it with `delta` or `app`; `threads.db` names what the file holds.
- **Producer:** `modules/orchestrator/scripts/plan.py::_resolve_db_path` /
  `run_planning_workflow` (seeds the row via `repo.create()`, emits `Thread: {uuid}`).
- **Consumer(s):** `modules/orchestrator/src/app/orchestrator/foreman.py::run_foreman`
  (`db_path = <root>/data/threads.db`, `repo.read(thread_uuid)`, where `thread_uuid = str(uuid.UUID(thread_id))`).

### C-010 — `ThreadRepository.create` Supplied-UUID INSERT Semantics

- **Fact:** `ThreadRepository.create` has the signature
  `async def create(self, uuid: str | None = None, ...) -> Thread`. When `uuid`
  is `None`, the row's UUID is the model's `Field(default_factory=…)` value;
  when a `uuid` string is **supplied**, `create` **INSERTs a new row keyed to
  that exact UUID**. `create(uuid=<x>)` is the ONLY interface path that inserts
  a row under an externally-chosen UUID. `update()` **cannot** insert: it issues
  `UPDATE … WHERE uuid = ?`, which on zero matched rows is a **silent no-op**
  (there is no rowcount check, so a missing row is indistinguishable from a
  successful write). Therefore a get-or-create that reads a UUID, misses, and
  must persist under that same UUID MUST call `create(uuid=<x>)` — NOT fabricate
  an in-memory `Thread` and call `update()`.
- **Producer:** `modules/core/src/app/core/persistence.py::ThreadRepository.create` (SD-01 §4.4)
- **Consumer(s):** `modules/orchestrator/src/app/orchestrator/foreman.py::run_foreman`
  §4.8 step 7 get-or-create (SD-03b §4.8 step 7) — on a `repo.read(uuid)` miss it
  calls `repo.create(uuid=thread_uuid)` + `logger.warning`, never an in-memory
  fabrication.

### C-011 — `_render_milestone_prompt` CRITICAL Block Set (four blocks)

- **Fact:** The `human_content` f-string that `_render_milestone_prompt`
  constructs MUST contain **all FOUR** CRITICAL-marked block headers, verbatim as
  substrings, each carrying the `(CRITICAL)` marker **uniformly**:
  `VERBATIM FIDELITY (CRITICAL)`, `AMENDMENT-BLOCK PRESERVATION (CRITICAL)`,
  `BINARY PROHIBITION SURFACES (CRITICAL)`, and
  `ENUMERATION-ARITY PRESERVATION (CRITICAL)`. The authoritative arity of this set
  is **four** — not one, not "several". **The header string is `<NAME> (CRITICAL)`
  and NO more** — do NOT append framework build-provenance (`— cde-NN hardening`,
  `— amendment #M`, a `Form-9 …` descriptor) to any header. Provenance is meaningless to the milestone-generating LLM that reads this prompt at runtime. Block *bodies* still explain what each
  block targets; the *headers* are uniform. **The M11 unit test MUST assert the full
  `<HEADER> (CRITICAL)` string, not the bare header** (a pure method — called
  directly, no LLM); asserting the marker is what makes a dropped `(CRITICAL)`
  fail the build.
- **Producer:** `modules/core/src/app/core/agents/engineering.py::LSEAgent._render_milestone_prompt` (renders the headers).
- **Consumer(s):** the milestone-generating LLM that reads the prompt, and the unit test of
  `_render_milestone_prompt` (SD-03a §4.3.1), which asserts the four-block substrings.

### C-012 — Milestone Filename Schema (`^MILESTONE_(\d+)\.md$`)

- **Fact:** The per-milestone spec filename is `MILESTONE_{N}.md` where `{N}` is a
  bare positive integer, matched/enumerated by the regex `^MILESTONE_(\d+)\.md$`.
  The `\d+`-immediately-after-`MILESTONE_` anchor is **load-bearing**: it excludes
  the LSE's own plan-index file `MILESTONE_PLAN_{stem}.md` from the milestone set.
  Any producer that writes these files and any consumer that discovers/counts them
  MUST use this exact schema.
- **Producer:** SD-03a — `LSEAgent._finalize_plan` / `_run_phase2_generation`
  (`engineering.py`) writes `MILESTONE_{N}.md` and globs the directory for
  `existing_nums` with a compiled `^MILESTONE_(\d+)\.md$`; the `max(existing_nums) + 1`
  renumbering depends on `MILESTONE_PLAN_*.md` NOT matching.
- **Consumer(s):** SD-03b — `foreman.discover_milestones` (`foreman.py`) discovers
  the set with the same compiled `^MILESTONE_(\d+)\.md$`. SD-03a — `_check_phase2_results`
  (`engineering.py`) reads each milestone number from group 1 of the same pattern.
- **Tested on every side with near-miss decoys:** `MILESTONE_3_old.md`, `MILESTONE_3x.md`,
  `MILESTONE_3.md.bak` and a `MILESTONE_PLAN_<stem>.md` file are not milestones. A pattern
  without the `$` anchor, or with `\S*` or `.*` before `\.md`, fails these tests.
- **What is NOT a shared fact here — the constant's name.** Each module names its compiled
  pattern as it likes. The **pattern string** is the fact and must stay byte-identical on both sides.

### C-013 — Project-Name Validation Regex (`^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z`)

- **Fact:** The `--project` bare-name validation regex is
  `^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z`, held in each CLI as
  a module constant (`foreman.py` names it `_PROJECT_NAME_RE`; the name in `plan.py` is not part of the contract). It admits letters, digits, dot, underscore, hyphen and
  **rejects** path separators, whitespace (including a **trailing newline**),
  colons, `.`, `..`, `...`, any name containing a `..` segment, and any
  leading-dot name. The name is joined to
  `data/` with `.absolute()` (NOT `.resolve()`, which would collapse `..`), so the
  regex is the ONLY containment guard: a value it admits becomes a directory under
  `data/` verbatim. Both CLIs MUST hold this pattern **byte-identical**.
  **Anchor with `\Z`, NOT `$`: Python's
  `$` matches at end-of-string OR immediately before a trailing newline, so a
  `$`-anchored form ADMITS `"name\n"`. `\Z`
  matches only the true end of string. A regex pinned as a literal needs its
  ANCHOR semantics pinned too — `$` vs `\Z` is invisible to a canonical-form
  assertion that only compares pattern strings, so it must be caught by a negative
  test, not the pattern-literal check.**
- **Producer/Consumer:** two co-equal validators, no single owner —
  SD-03a `modules/orchestrator/scripts/plan.py::validate_inputs` (raises `ValueError`) and
  SD-03b `modules/orchestrator/scripts/foreman.py` — a `ValueError` raised in `main()` (only there;
  `run_dry_run` does not re-validate) against the module constant `_PROJECT_NAME_RE`, AFTER the
  target-existence check (SD-03b §4.9 check-order pin); NOT an argparse `type=`
  hook, which would fire before any path is resolved. Each MUST ship a REQUIRED negative
  test enumerating `..`, `.`, `...`, a leading-dot name, a `..`-segment name, and a
  **trailing-newline name (`"name\n"`)** alongside the existing `/`, `\`,
  whitespace, `:` cases, plus a canonical-form assertion pinning the pattern literal.
