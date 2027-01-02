# Strategic Directive: Foundation & Intelligence (SD-01) — Contract

> **Contract file for `SD_01_Foundation_and_Intelligence.md`.** It holds the directive's prescriptive surfaces: file inventories, function signatures, phase-by-phase semantics, file-path templates, anti-patterns, acceptance criteria, and `@produces`/`@incident` traceability tags adjacent to each surface. The planner locates it from the front door's filename stem and slices it by section for each milestone.

---

## 1. Project Goal

Initialize the **`delta-core`** module and implement the full intelligence stack: persistence, state management, LLM instantiation, configuration loading (Claude + Gemini model functions + Foreman timeout), the agent execution loop, workflow graph, package exports, and integration wiring. This transforms the scaffold into a functioning intelligence engine capable of LLM-powered agent orchestration.

---

## 2. Target Scope

*   **Target Scope:** **[Backend Only]**
*   **Module:** `modules/core`
*   **Namespace:** `src/app/core`

**New files to create:**

*   `src/app/core/persistence.py` — Thread model + async SQLite repository
*   `src/app/core/state.py` — GraphState TypedDict
*   `src/app/core/llm_factory.py` — Provider-based LLM instantiation
*   `src/app/core/config_loader.py` — Persona Markdown loader + workflow config reader (Claude + Gemini model functions)
*   `src/app/core/utils.py` — Shared utilities (path resolution + Markdown fence stripping)
*   `src/app/core/agents/engineering.py` — LSEAgent (Lead Systems Engineer) milestone-generation agent (built by SD-03a; its milestone human-content literals are `INTERFACE_CONTRACTS.md` C-011, built in SD-03a §4.3.6 — §4.7 below holds no prescription)
*   `src/app/core/validate_llm.py` — Google LLM connectivity validation script (operator gate). Invoke via `python3 -m app.core.validate_llm`.

**Existing files to extend:**

*   `modules/core/src/app/__init__.py` — Namespace package init
*   `modules/core/src/app/core/__init__.py` — Core package exports (eager imports — §4.11)

**New test files to create:**

*   `modules/core/tests/test_persistence.py`
*   `modules/core/tests/test_state.py`
*   `modules/core/tests/test_llm_factory.py`
*   `modules/core/tests/test_config_loader.py`
*   `modules/core/tests/test_integration.py`
*   `modules/core/tests/test_utils.py` — Covers `strip_markdown_fences` (line-anchored fence stripping per §4.9) + `resolve_project_root` / `resolve_blueprints_dir` (per §4.9) edge cases enumerated in §7.1 AC #18. `@produces: SD-01/test_utils.coverage`  `@incident: cde-38-8 SD-01 M3 Cat-D Form-8 A11 (canonicalize-on-empirical-settlement — file shipped + tests green)`

---

## 3. Implementation Strategy

*   **Atomic Delivery:** Each milestone delivers working code with tests. No skeleton-then-logic split.
*   **Test Locality:** Unit tests for a component MUST be written in the **same milestone** as the component itself.
*   **No module-level class instantiation.** Never instantiate classes at import time (e.g., `repo = ThreadRepository()` at module scope). Use factory functions or deferred instantiation.
*   **SD-00 Complete.** Foundation setup (docker-compose, .env, pytest.ini, personas, root pyproject.toml, Dockerfile, workflow.yaml, scripts/verify.py) was completed in SD-00. Do NOT recreate or modify these files.
*   **Why this Contract sidecar carries the engineering.py human-content prescription (architect's framing — cde-38-7 lift):** SD-01 is greenfield — it builds the target's `app.core.agents.engineering.py` from scratch with no scaffolding template fall-back. The cde-38-7 build surfaced that the LSE's `_generate_milestone` human-content Output Instructions block, as built into the target's `engineering.py`, was structurally too minimal — the LLM had no foreground prescription on WHAT to preserve verbatim from the directive. The parent codebase has hardened this block over cycles, but SD-01's frozen prescription did not inherit that hardening, so amendment-block-marked surfaces dropped at milestone synthesis time (N=3 confirmed: cde-38-5 SD-02, cde-38-6 SD-02, cde-38-7 SD-02 + cde-38-7 SD-03 A1+A3). This sidecar carries the structural fix as part of `engineering.py`'s required shape (C-011; built in SD-03a §4.3.6). `@produces: SD-01/lift_rationale.engineering_humanmessage_hardening`  `@incident: cde-38-7 SD-02 N=3 + SD-03 A1+A3`

---

## 4. Bounding Box Constraints

### 4.1 Module Test Configuration

**Location:** `modules/core/pytest.ini`

```ini
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = function
filterwarnings = error
pythonpath = src
testpaths = tests
addopts = --import-mode=importlib --timeout=20
```

**Dependency floor — `pytest-asyncio >= 0.24` (amendment #137, D-1).** `asyncio_default_fixture_loop_scope` **was introduced in pytest-asyncio 0.24.** Under any earlier pin it is an **unknown config option**: pytest emits `PytestConfigWarning: Unknown config option: asyncio_default_fixture_loop_scope` on every run, and — the part that matters — **the function-scoped fixture-loop guarantee the key exists to provide is silently NOT IN EFFECT.** The key and the pin MUST move together: any `pyproject.toml` in scope (root + both modules + the SD-02 scaffolding template's three) MUST pin `pytest-asyncio` with a floor of at least 0.24 (the current pin is `^1.4`; a test reads the floor from `[tool.poetry.group.dev.dependencies]` and compares it as `(major, minor)`, never as a literal; amendment #265. That test is SD-02 M6's, over the template's `pyproject.toml`; SD-01 writes none; amendment #456). **Negation:** do NOT "fix" the warning by deleting the key (that abandons the guarantee); do NOT pin `^0.23` while prescribing the key (that is the four-generation defect this amendment closes). `@produces: SD-01/pytest.ini.asyncio_version_floor`  `@incident: cde-38-14 cycle-1 (deferred); cde-38-15 cycle-1 (recurred); cde-40-1 SD-01 D-1 (survived the de-39→de-40 promotion); cde-40-1 SD-02 D-1 (N=4 — and by then SHIPPING in the scaffolding template, so every generated target inherited a key its own pinned dependency could not parse)`

**No raw U+FFFD in the sources (amendment #561).** No `*.py` file under `modules/` holds the character U+FFFD. A test that needs it spells it `\N{REPLACEMENT CHARACTER}`, never as a hex escape and never as the raw character. REQUIRED tests, each specified by the PROPERTY it asserts and NOT by a test name, written in M1 under `modules/core/tests/`: (1) the scan finds the `modules/` directory by walking up from `Path(__file__)` to the first ancestor named `modules` (never `parents[N]`, never the current directory), reads every `*.py` file under it as UTF-8, reads at least one file, and fails naming each file and 1-based line that holds `"\N{REPLACEMENT CHARACTER}"`; (2) the same scan over a `tmp_path` tree reports `modules/x/tests/t.py` and line `2` when that file holds the character on its second line, and reports nothing when the file holds only the text `\N{REPLACEMENT CHARACTER}`. The test file spells the character only as `\N{REPLACEMENT CHARACTER}`.

**No name defined twice in one scope (amendment #621).** No `*.py` file under `modules/` defines a function or class name twice in one scope. A scope is the module body or one class body; a nested class body is its own scope. A second definition replaces the first without a warning, so a test defined twice never runs and the suite stays green. The suite is the build's linter here: a milestone that defines a name a second time fails its own run, and its coder renames one. Not compared: a definition inside a branch (`if`, `try`, `for`, `while`, `with`, `match`) or a function body; a definition decorated `@overload` or `@typing.overload`, or with a decorator whose dotted name ends in `.setter`, `.getter`, `.deleter` or `.register`; and the name `_`. An `async def` is a function definition. REQUIRED tests, each specified by the PROPERTY it asserts and NOT by a test name, written in M1 under `modules/core/tests/`: (1) the scan finds `modules/` as the U+FFFD scan does, parses every `*.py` file under it with `ast`, parses at least one file, and fails naming each file, the 1-based line of the second definition, the name, the line of the first, and the scope; a file that does not parse is named too; (2) over a `tmp_path` tree, it reports a module whose `def f` is at lines 1 and 3 (line 3, first at line 1), a class body that defines one method twice, a class defined twice at module level, and a nested class body that defines one method twice; (3) over a `tmp_path` tree, it reports nothing for: the same name at module level and in a class body, a property and its `@x.setter`, two `@overload` stubs followed by the implementation, a name defined in both arms of an `if`, a name defined twice inside one function body, and two `def _`.

`@produces: SD-01/pytest.ini`

### 4.2 Namespace Structure

*   `modules/core/src/app/__init__.py` — **Namespace package implemented via `pkgutil.extend_path`** (cde-38-13 cycle-26 close amendment — load-bearing for `app.*` multi-package cohabitation):

    ```python
    from pkgutil import extend_path
    __path__ = extend_path(__path__, __name__)
    ```

    **Mechanism rationale (cde-38-13 cycle-26 close on-demand §3.5 consolidation):** the `app` namespace must accept additional module-packages from sibling directives — `app.core` from this directive, `app.orchestrator` from SD-02, and any future `app.*` from later directives. `pkgutil.extend_path` extends `__path__` to include all directories on `sys.path` containing the `app` namespace, enabling multi-package cohabitation under a single namespace root. Alternatives REJECTED: (a) empty `__init__.py` makes `app` a regular package — sibling packages cannot share the namespace (`app.orchestrator` from a different module-package would shadow / not load); (b) PEP-420 implicit namespace package (omit `__init__.py` entirely) is the modern alternative but is rejected here for cross-platform packaging-tool consistency (some tools still infer single-package semantics on omission); (c) `pkg_resources` (the older mechanism) is deprecated and adds setuptools as a runtime dependency.

    **Cross-directive applicability:** SD-02 MUST use the identical `pkgutil.extend_path` mechanism at `modules/orchestrator/src/app/__init__.py`. The mechanism is consistent across `app.*` packages; inconsistency at any one __init__.py breaks the namespace cohabitation. `@produces: SD-01/namespace_structure.mechanism` `@incident: cde-38-13 cycle-26 SD-01 M1 declaration (LSE inferred mechanism on §4.2 silence; declared `pkgutil.extend_path`; MR Cat-1 recommended amendment encoding before SD-02 cohabits the namespace)`

*   `modules/core/src/app/core/__init__.py` — Core package (eager imports per §4.11; NOT a namespace package; see §4.11's 9-symbol `__all__` enumeration)
*   `modules/core/src/app/core/agents/__init__.py` — Agents subpackage (REQUIRED — empty file; ordinary subpackage marker, not a namespace package)

`@produces: SD-01/namespace_structure`

### 4.3 State Management (`state.py`)

*   **Location:** `src/app/core/state.py`
*   **Type:** `GraphState` (TypedDict) with two required fields: `agent_name: str`, `metadata: dict` (bare `dict`). `state.py` imports nothing from an LLM library. SD-03a adds three optional planning fields. `@produces: SD-01/GraphState`

### 4.4 Persistence Layer (`persistence.py`)

*   **Location:** `src/app/core/persistence.py`
*   **Model:** `Thread` (Pydantic BaseModel) — `UUID`, `status`, `created_at`, `updated_at`.
*   **Thread field types:** `Thread.UUID: str` with `default_factory=lambda: str(uuid.uuid4())` (persisted as `TEXT PRIMARY KEY`, NOT Python `uuid.UUID`). REQUIRED value, by property (the name is not prescribed): a zero-argument `create()` returns a `Thread` whose `status` is `"pending"` and whose UUID is the canonical string form, `str(uuid.UUID(t.UUID)) == t.UUID` (amendment #532). `status: str = "pending"` — the default lives on the Pydantic model, NOT as a `create()` parameter, to avoid call-site divergence between a zero-arg `create()` and a parameterized `create(status=...)`. `created_at: datetime` and `updated_at: datetime` with `default_factory=lambda: datetime.now(timezone.utc)`. `@produces: SD-01/Thread.fields`  `@incident: cde-37-3 amendment #14; cde-37-3 rebuild R#1`
*   **SQLite schema:** Table `threads(uuid TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)`. Timestamps are serialized via `datetime.isoformat()` on write and round-tripped via `datetime.fromisoformat()` on read. `@produces: SD-01/persistence.sqlite_schema`  `@incident: cde-37-3 amendment #15`
*   **Repository:** `ThreadRepository` — async SQLite CRUD with `_get_connection()` caching.
*   **Lazy schema initialization — canonical method name pinned:** On the first async operation (`create`, `read`, `update`, or `delete`), the repository MUST ensure both that the aiosqlite connection is open AND that the `threads` table has been created. This logic is encapsulated in the private method `_get_connection()` — the canonical name (not "e.g., `_get_connection()`"). Its signature is `async def _get_connection(self) -> aiosqlite.Connection` (amendment #236 — cde-42-5 M1 note). `_get_connection()` is responsible for both opening the connection and issuing the `CREATE TABLE IF NOT EXISTS threads (...)` statement; every CRUD path calls `_get_connection()` first. **It caches the connection only after the schema step succeeds (amendment #269):** if `execute`/`commit` raises, including on cancellation (`except BaseException`), it closes the new connection and re-raises, so nothing schema-less is cached and the next call retries from scratch. An unclosed aiosqlite connection also keeps its background thread alive and blocks process exit. REQUIRED tests, each specified by the property it asserts (names are not prescribed): (1) a failing schema step (the first connection's `execute`, `executescript` and `commit` raise `sqlite3.OperationalError`) raises it, that connection is closed, and a later call succeeds; (2) a schema step that raises `asyncio.CancelledError` propagates it, `_connection` stays `None`, and that connection is closed. Both check "closed" by calling through the class, `await type(conn).execute(conn, "SELECT 1")` raising `ValueError`: the instance's `execute` is the patched one and fails whether or not the connection was closed. The tests need no patchable schema constant, and none is prescribed. Do NOT require callers to invoke a separate `initialize()` step — that creates a class of bugs where a test or caller forgets to initialize and gets an opaque "no such table" error on the first operation. The parent ships NO `initialize()` method — do not add one: `_get_connection()` is the only entry, and a test that wants the schema in place calls any CRUD method (amendment #246 — cde-42-7 AR Mode-2 B-3; the former "Tests MAY still call `repo.initialize()`" sentence invited a method two of six builds then added). The contract is "safe-on-first-use." `@produces: SD-01/ThreadRepository._get_connection`  `@incident: cde-37-3 rebuild R#2; cde-37-3 Round 3 amendment E`
*   **CRUD semantics:**
    *   `async def create(uuid: str | None = None) -> Thread` — constructs a new `Thread` and **INSERTS the row**, returning it. When `uuid is None`, the model's `default_factory` supplies a fresh UUID (the zero-arg form — `create()` — MUST still work and MUST produce a `"pending"`-status thread); when a `uuid` string is supplied, the row is inserted **with that UUID** (`Thread(UUID=uuid)` then INSERT). Timestamps use `default_factory`; status is the `"pending"` model default. **The `uuid` parameter is load-bearing for get-or-create on a caller-supplied UUID (SD-03b §4.8 step 7): it is the ONLY interface path that inserts a row keyed to an externally-chosen UUID.** Without it, a consumer facing a `repo.read(uuid)` miss can only fabricate an in-memory `Thread(UUID=uuid)` whose subsequent `update()` — an `UPDATE ... WHERE uuid = ?` matching zero rows — is a **silent no-op** (no rowcount check, no exception), so every status write is discarded while the calls look total. That is the cde-40-9 F-1 / cde-41-1 B-1 incident. This signature + INSERT-semantics fact is the cross-directive shared fact **C-010** (`blueprints/contracts/INTERFACE_CONTRACTS.md`) — its canonical home, so a future SD-01 regeneration cannot silently drop the `uuid` param back to zero-arg (C-002 pins the method NAMES; C-010 pins this signature). **Negation:** do NOT drop the `uuid` param back to zero-arg-only; do NOT implement the supplied-UUID path as `update()` (update cannot insert); the supplied-UUID path MUST INSERT. **A supplied UUID that already exists raises `sqlite3.IntegrityError` (`uuid` is the PRIMARY KEY) — it does NOT upsert, ignore, or return the existing row, as the parent ships it; get-or-create callers (SD-03b §4.8 step 7) MUST `read()` first (amendment #241 — cde-42-6 M1 declaration).** REQUIRED test: two `create(uuid=X)` on one `:memory:` repository → the second raises `sqlite3.IntegrityError`. **An insert that raises is rolled back before the error propagates (amendment #607):** the open transaction holds the write lock, so another connection's write waits and then fails with `database is locked`. REQUIRED test, by property: over one file-backed database, after a repository's duplicate `create(uuid=X)` has raised and with that repository still open, a second repository's `create()` returns its thread. `@produces: SD-01/ThreadRepository.create_optional_uuid`  `@incident: cde-41-1 SD-03b AR Mode-2 B-1 (get-or-create unexpressible: create() was zero-arg, so read-miss fabricated in-memory + update() silently no-op'd every status write)`
    *   `async def read(uuid: str) -> Thread | None` — returns the `Thread` or `None` if absent.
    *   `async def update(thread: Thread) -> Thread` — MUST refresh `thread.updated_at = datetime.now(timezone.utc)` before writing, and returns the refreshed `Thread`. **Column set (amendment #236 — cde-42-5 M1 declaration):** the statement is exactly `UPDATE threads SET status = ?, updated_at = ? WHERE uuid = ?` — `created_at` is immutable after `create()` and MUST NOT be written; an `update()` whose UUID has no row is a silent no-op (no `rowcount` check, no raise), as the parent ships it. REQUIRED test: mutate `thread.created_at` in memory, `update()`, `read()` — the stored `created_at` is the original. REQUIRED test, by property: the `updated_at` that `update()` returns is strictly greater (`>`) than the `updated_at` that `create()` returned, captured before `update()` is called. Do NOT compare it with `created_at`: one `Thread()`'s two `default_factory` timestamps can differ, so that comparison passes some runs of an `update()` that skips the refresh.
    *   `async def delete(uuid: str) -> None` — deletes the row and commits. REQUIRED test, by property (name not prescribed; amendment #616): over one file-backed database, after `delete(X)` has returned and with that repository still open, a second repository's `read(X)` returns `None`; an uncommitted delete passes a read through the same repository.
    *   `@produces: SD-01/ThreadRepository.crud`  `@incident: cde-37-3 amendment #16 + rebuild R#1`
*   **Constructor signature:** `__init__` MUST accept a `db_path` argument (default: `"threads.db"`).
*   **CRITICAL — Process Safety (Incident #1/#5):** `ThreadRepository` MUST implement `async def close()` that calls `await self._connection.close()` and sets `self._connection = None` — **guarded on `if self._connection is not None:`, so `close()` is idempotent and a no-op on a repository whose lazy connection never opened** (amendment #228 — cde-42-3 M1 declaration; a literal unconditional dereference raises `AttributeError` on a never-used repository). REQUIRED value (name not prescribed; amendment #628): on a repository that `create()` has opened, `close()` awaited twice returns both times, and `_connection` is `None` after the first. Without this, the aiosqlite background writer thread prevents Python process exit, hanging `docker exec` indefinitely. Has caused build failures in de-30, cde-32-5, and cde-32-6 — third-generation persistence. `@produces: SD-01/ThreadRepository.close`  `@incident: de-30 SD-01; cde-32-5 SD-01; cde-32-6 SD-01`
*   **Test Constraint (CRITICAL):** Persistence tests use `db_path=":memory:"` **by default**. File-based DBs cause async deadlocks *on the shared volume-mounted DB*. **Narrow exception — a test that needs two connections (`@incident: cde-41-2 AR Mode-1 Q-1`):** a test of what a **second, independent** repository instance reads or may write (the `create(uuid=...)` INSERT path, AC #23; the rollback of a failed insert, amendment #607; a committed `delete`, amendment #616) MUST use a file-backed `tmp_path / "threads.db"` with `try/finally: await repo.close()` on **each** instance — because two separate `:memory:` connections are two different empty databases, so `:memory:` cannot express cross-connection persistence *at all*. This is NOT the deadlock case the default guards against (that is lock contention on the shared `threads.db`; a test-local `tmp_path` file that no other process opens, with cleanup, is safe). `@produces: SD-01/persistence.test_in_memory`
*   **Test Constraint (CRITICAL):** Every test that creates a `ThreadRepository` MUST call `await repo.close()` in a `finally` block or use a fixture that handles cleanup. Unclosed connections hang the pytest process after tests pass. `@produces: SD-01/persistence.test_close_in_finally`  `@incident: de-30 SD-01; cde-32-5 SD-01; cde-32-6 SD-01`

### 4.5 Configuration Loader (`config_loader.py`)

*   **Location:** `src/app/core/config_loader.py`

*   **Log lines — `config_loader.py`'s complete set, verbatim:** `warning` `"workflow.yaml at %s parsed to %s, not a mapping; treating it as empty."` (the path, `type(parsed).__name__` — `load_workflow_config`'s non-mapping branch), on the module `logger`. REQUIRED test: `caplog` asserts the full message.
*   **No persona loader.** `config_loader.py` holds the workflow accessors only; the planner loads its own persona (SD-03a §4.3.2).

**Workflow Configuration (M24.20 + cde-31-10 fix):**

*   **Function:** `load_workflow_config() -> dict`
*   **Logic:** Load and parse `workflow.yaml` from `blueprints/personas/`. Compute the search path from a **single variable:** `blueprints_dir = resolve_blueprints_dir()` (per §4.9). The workflow.yaml path is `blueprints_dir / "personas" / "workflow.yaml"`.
*   **CRITICAL (DE-34 CB-13):** Do NOT add a second hardcoded candidate path (e.g., `Path("blueprints") / "personas" / "workflow.yaml"`). A second path bypasses `monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", ...)`, so a test that points the env var at a directory holding NO `workflow.yaml` silently reads the real one through the second candidate instead. **Two branches then test green against the wrong file and prove nothing** (`@incident: cde-41-8 tier-1 sweep`): `load_workflow_config()`'s missing-file → `{}` branch, and the fail-loud branch of every `defaults.*` accessor (`_require_workflow_key` raising on an absent key). Both are REQUIRED coverage below; neither can be satisfied while a second path exists. Single-path, env-var-controlled only. Use lazy `import yaml` inside the function body to avoid host-side import failures when PyYAML is not installed: `try: import yaml` / `except ImportError: return {}` (§5.4). REQUIRED test: with a `workflow.yaml` present and the `yaml` import made to raise `ImportError`, `load_workflow_config() == {}`. REQUIRED test, by property: the `config_loader` module has no `yaml` attribute. `@produces: SD-01/load_workflow_config.single_path`  `@incident: DE-34 CB-13`
*   **Parser — `yaml.safe_load` (amendment #251 — cde-42-8 M2 note):** the file is parsed with `yaml.safe_load(workflow_path.read_text(encoding="utf-8"))`, the parent's call. Never `yaml.load` or a full loader.
*   **Return-shape invariant — always a dict:** `load_workflow_config()` MUST return a `dict` in every branch: normal case (parsed mapping), missing file (empty dict), empty file (empty dict), file parsing to `None` (empty dict, **NO warning** — an empty file is a normal state), and file parsing to a non-mapping top-level type such as a list or scalar (empty dict, with `logger.warning()` logged). **Unparseable YAML is NOT a branch of this invariant (amendment #228 — cde-42-3 M2 declarations):** a `yaml.YAMLError` PROPAGATES out of `load_workflow_config()` and every accessor — a malformed operator file fails loud, it does not degrade to `{}`. REQUIRED test: a file containing `defaults: {a: 1\nbroken` raises through `load_workflow_config()`. **The normal case returns the parsed mapping whole (amendment #509):** every top-level key is kept, not only `defaults`. REQUIRED value, by property: a `workflow.yaml` reading `defaults:\n  claude_model: abc\n  foreman_timeout: 5\nother: 1\n` makes `load_workflow_config()` return exactly `{"defaults": {"claude_model": "abc", "foreman_timeout": 5}, "other": 1}`, and no log record is emitted. Do NOT group `None` with the warning cases in any test description. The three surviving downstream accessors (`get_default_claude_model`, `get_default_gemini_model`, `get_foreman_timeout`) call `.get("defaults")` on the return value and would raise `AttributeError` on `None` or a list. The dict invariant is the load-bearing contract with every accessor. `@produces: SD-01/load_workflow_config.return_dict_invariant`  `@incident: cde-37-4 cycle-2 declaration #2`
*   **Env-var-absence is a supported configuration:** When `DELTA_BLUEPRINTS_DIR` is unset, `resolve_blueprints_dir()` returns `resolve_project_root() / "blueprints"` (which, when `DELTA_PROJECT_ROOT` is also unset, resolves to `Path(os.getcwd()) / "blueprints"`). Absence of the env var is NOT an error — it is the expected default configuration for container execution. Neither `load_workflow_config()` nor any accessor should log, warn, or raise when the env var is unset. REQUIRED test, by property: with `DELTA_BLUEPRINTS_DIR` unset and `DELTA_PROJECT_ROOT` at an empty directory, `load_workflow_config() == {}` and no log record is emitted at any level. `@produces: SD-01/load_workflow_config.env_var_absence_supported`  `@incident: cde-37-4 cycle-2 declaration #1`

**`_require_workflow_key(key: str) -> Any` — module-level fail-loud helper (Amendment #92 — cde-38-12 SD-01 close PA-1-SD01 settlement):**

The three model/timeout accessors below resolve their values through a single fail-loud helper that mirrors `_require_env` (§4.6). It reads `defaults.<key>` from `load_workflow_config()` and raises `ValueError` with a clear remediation message when the key is missing, `None`, or empty-string. There is **NO fallback string and NO env-var override path**. This closes the cde-31-10 SD-01 incident class *structurally* — there is no longer a "valid but wrong" fallback for silent-false-PASS to hide behind. The architecture mirrors Amendment #55's `_require_env` (cde-38-10 SD-01 D-M2-1 settlement): fail-loud-by-default, zero silent-false-PASS exposure. **Single-source routing (load-bearing):** the accessors read `defaults` *through* the guarded `load_workflow_config()` (`defaults = load_workflow_config().get("defaults") or {}`, per the code block below) — NOT through a separate helper that opens/parses `workflow.yaml` directly. Routing through the guarded loader is what makes a non-mapping `workflow.yaml` surface the fail-loud `ValueError` rather than an opaque `AttributeError`; a private `_load_defaults()`-style module cache that calls `.get()` on a truthy non-mapping bypasses the `return_dict_invariant` guard and reintroduces the cde-37-4 incident class. `@produces: SD-01/workflow_accessors.single_source_routing`  `@incident: cde-40-2 SEGMENT M1-M7 F-1 (MILESTONE_1 dropped the "reads through load_workflow_config()" requirement — untagged prose — and the agent invented a _load_defaults cache → AttributeError on non-mapping yaml)`

```python
def _require_workflow_key(key: str) -> Any:
    """Read `defaults.<key>` from workflow.yaml; raise ValueError if missing or empty.

    Mirrors `_require_env` (§4.6) — fail-loud-by-default; zero silent-false-PASS
    exposure on workflow configuration. Per cde-38-12 SD-01 PA-1-SD01 (fourth-
    generation cde-31-10 SD-01 incident class).
    """
    defaults = load_workflow_config().get("defaults") or {}
    if key not in defaults or defaults[key] is None or defaults[key] == "":
        raise ValueError(
            f"workflow.yaml is missing required key 'defaults.{key}'. "
            f"Edit blueprints/personas/workflow.yaml to set 'defaults.{key}'."
        )
    return defaults[key]
```

**A `defaults:` key with no value counts as missing.** It parses to `None`, and `or {}` turns it into an empty mapping, so `_require_workflow_key` raises its key-naming `ValueError` and `get_default_claude_effort` returns `None` (a `.get("defaults", {})` would hand `None` on and raise `TypeError` or `AttributeError`). REQUIRED test: a `workflow.yaml` holding only `defaults:` makes `get_default_gemini_model()` raise `ValueError` naming `defaults.gemini_model`.

`@produces: SD-01/config_loader.fail_loud_on_missing_workflow_key`  `@incident: cde-31-10 SD-01; cde-38-12 SD-01 cycle-19 PA-1-SD01`

**Model & Timeout Accessors (fail-loud — Amendment #92):**

*   `get_default_claude_model() -> str` — `return _require_workflow_key("claude_model")`. Missing/empty → `ValueError`. **No fallback. No env-var path.** Used by the Foreman (SD-03) for main coding agent invocations. `@produces: SD-01/get_default_claude_model`  `@incident: cde-38-12 SD-01 cycle-19 PA-1-SD01`
*   `get_default_claude_effort() -> str | None` — the Claude CLI `--effort` level (amendment #237). Module constant `CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")` — the CLI's levels, in its order. Reads `defaults.claude_effort` with `(load_workflow_config().get("defaults") or {}).get("claude_effort")`: **absent, `None` or `""` → return `None`** (NOT `_require_workflow_key` — an unset effort is a legitimate configuration meaning "pass no `--effort`, the CLI's own default for the model", which is how every build before #237 ran and the baseline an effort comparison is measured against); a value not in `CLAUDE_EFFORT_LEVELS` → exactly `ValueError(f"Invalid defaults.claude_effort {value!r}. Allowed levels: {CLAUDE_EFFORT_LEVELS}")`, which names `defaults.claude_effort` and the allowed levels. This is the ONE optional workflow key besides `provider`. REQUIRED tests: unset → `None`; each of the five levels returned; `"extreme"` → a `ValueError` matching `defaults.claude_effort`. `@produces: SD-01/get_default_claude_effort`
*   `get_default_gemini_model() -> str` — `return _require_workflow_key("gemini_model")`. Missing/empty → `ValueError`. **No fallback. No env-var path.** Used by every Gemini-powered agent — **which is now exactly one: `LSEAgent` (SD-03)**. The accessor stays mandatory on that one consumer. **CRITICAL (cde-31-10 fix):** Without this function, downstream code hardcodes Gemini model names which stale when Google deprecates models — caused a 404 in cde-31-10's operator gate when `validate_llm.py` hardcoded `"gemini-1.5-flash"`; the fail-loud architecture (Amendment #92) closes the recurrence class. `@produces: SD-01/get_default_gemini_model`  `@incident: cde-31-10 SD-01; cde-38-12 SD-01 cycle-19 PA-1-SD01`
*   `get_foreman_timeout() -> int` — Read `defaults.foreman_timeout` via `_require_workflow_key("foreman_timeout")` (missing/empty → `ValueError`); bool-isinstance guard FIRST (`isinstance(value, bool)` → `ValueError`); coerce via `int(value)` with `TypeError`/`ValueError` → `ValueError`. **No 900 fallback.** Used by SD-03's `run_foreman()` and Foreman CLI to set the `invoke_claude_cli()` timeout. **CRITICAL (cde-32-5 M30 fix):** The original hardcoded 600s timeout caused 3 timeout incidents on milestones >1,200 lines; the 900s value now lives in `workflow.yaml` `defaults.foreman_timeout` (operator-editable), not as an accessor fallback. `@produces: SD-01/get_foreman_timeout`  `@incident: cde-32-5 M30; cde-38-12 SD-01 cycle-19 PA-1-SD01`

*   **`get_foreman_timeout()` — four paths, all fail-loud (Amendment #92 supersedes the prior log-and-fallback ladder):**
    1.  **Missing/empty key → `ValueError`:** `_require_workflow_key("foreman_timeout")` raises. (Was: silent fallback to 900.)
    2.  **Numeric-string or integer coercion (success, NOT fallback):** `int(value)` for a numeric string (e.g., `"600"`, `"900"`, `"1200"`) or an integer literal returns the integer. YAML may emit an integer or a string depending on how the operator quoted the value; both are legitimate success paths — do NOT log.
    3.  **Boolean values → `ValueError`, NOT `int(True) == 1`:** `isinstance(value, bool)` MUST precede any `int()` call (because `isinstance(True, int)` is also `True`); a `bool` value raises `ValueError`. Rationale: Python's `bool` subclasses `int`, so an unguarded `int(True)` returns `1`, silently producing a 1-second timeout. (Was: silent fallback to 900.)
    4.  **Malformed value → `ValueError`:** if `int(value)` raises `ValueError`/`TypeError`, re-raise as `ValueError`. The example list carries **three distinct raise-paths, each with its reason so none can drop as a bare list-position** (amendment — cde-41-2 AR Mode-1 R-4/N-6, `null` repeatedly dropped from this list at synthesis): `"not-a-number"` → `int(...)` raises **`ValueError`**; `null` (i.e. `None`) → `_require_workflow_key`'s `is None` guard raises **`ValueError`** before `int()` is reached (amendment #232 — cde-42-4 M2: the `int(None)` path is unreachable); `[1, 2]` → `int([1, 2])` raises **`TypeError`**. The `[1, 2]` `TypeError` case is why the `except` catches `(ValueError, TypeError)` and not `ValueError` alone. (Was: logged fallback to 900.)

    The cde-37-9 SD-01 Amendment #1 4-path bool-intercept ladder retains the bool-isinstance guard but converts all four paths from log-and-fallback to raise-on-invalid. `@produces: SD-01/get_foreman_timeout.disambiguation`  `@incident: cde-37-3 third-run amendment G; cde-37-6 declaration #8; cde-37-9 declaration #1; cde-38-12 SD-01 cycle-19 PA-1-SD01`

*   **Removed surfaces (binary proscription — Amendment #92):**
    -   `os.environ.get("DELTA_DEFAULT_MODEL", ...)` / `os.environ.get("DELTA_GEMINI_MODEL", ...)` env-var override paths — DELETED from all accessors. Binary prohibition: do NOT reintroduce an env-var override path on ANY accessor. These were the unauthorized escape valve that hid the cde-38-12 cycle-19 PA-1-SD01 fourth-generation regression (operator-edited `gemini_model` silently ignored because the accessor returned the hardcoded fallback string). If env-var overrides are wanted later, encode them as an explicit additive feature with explicit precedence semantics, not as undocumented accessor side-channels.
    -   Hardcoded fallback strings (`"claude-sonnet-4-6"` / `"gemini-2.5-flash"` / `900`) — DELETED from accessor bodies. Binary prohibition: do NOT inline ANY fallback string into an accessor body.

*   **YAML value validation:** The three workflow-config accessors do NOT validate model-name *correctness* beyond the empty-string check in `_require_workflow_key` (empty string is treated as missing → `ValueError`). REQUIRED test, by property: with `defaults.claude_model` and `defaults.gemini_model` both `""`, `get_default_claude_model()` and `get_default_gemini_model()` each raise a `ValueError` naming its key. Validation of model-name correctness happens implicitly at the consumer (the LLM endpoint rejects an empty or unknown model name). Do NOT add model-name pre-validation inside the accessors. The ONE exception is `get_foreman_timeout()`'s numeric-coercion branch above. `@produces: SD-01/workflow_accessors.no_pre_validation`  `@incident: cde-37-3 third-run amendment F`

**Build-recovery config accessor (`get_recovery_config`) — consumed by SD-03's Foreman, OWNED and built here (`@incident: cde-41-3 SD-01 AR Mode-1 F-1`).** SD-03b §4.8's build-recovery layer loads its config via `config_loader.get_recovery_config()`. That accessor, its return type, and its integer-coercion helper are `config_loader.py` surfaces and MUST be built in this section (M2) — SD-03b references them by name and does NOT define them. A prior generation shipped this accessor into the parent without ever prescribing it here, so a target that reaches the SD-03b call site finds no accessor in `config_loader.py` and improvises (local re-definition, a cross-milestone edit, or a hardcoded `3/10/60`), all green and undetectable.

*   **`_require_workflow_int(key: str) -> int` — module-level fail-loud int helper.** Mirrors `get_foreman_timeout()`'s coercion exactly: call `_require_workflow_key(key)` (missing/empty → `ValueError`); intercept `isinstance(value, bool)` FIRST → `ValueError` (a `bool` is an `int` subclass and would silently coerce to 0/1); then `int(value)` with `(ValueError, TypeError)` → `ValueError`. **Every `ValueError` it raises names the key as `defaults.<key>`** (`_require_workflow_key`'s message already does; the parent's two are `f"Expected int for defaults.{key}, got bool: {value}"` and `f"Invalid integer for defaults.{key}: {value}"`): the tests match on the key. It is a NEW helper used only by `get_recovery_config` below. **`get_foreman_timeout()` KEEPS its existing inline coercion — do NOT refactor it to delegate to `_require_workflow_int` (`@incident: cde-41-3 R2 G-3`).** Two inline copies of the bool-before-`int` guard is the fixed-point-correct state (the parent ships both): sanctioning a mid-flight refactor of the cde-38-15-scarred `get_foreman_timeout` ladder — the very function amendment #135 was motivated by, whose four paths a single merged AC verifies — would reintroduce a functionally-equivalent cross-build divergence on exactly the surface that class exists to protect. `@produces: SD-01/config_loader.require_workflow_int`

*   **`RecoveryConfig` — a `namedtuple` (NOT a dict).** `RecoveryConfig = namedtuple("RecoveryConfig", ["api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes"])`, module-level. **Attribute access is the load-bearing contract:** SD-03b's `_invoke_with_recovery` reads `recovery.api_retry_max` / `.api_retry_base_delay_seconds` / `.usage_limit_wait_cap_minutes`. A `dict` return would satisfy loose prose but break every SD-03b call site (`AttributeError`) — pin the `namedtuple`. `@produces: SD-01/config_loader.recovery_config_shape`

*   **`get_recovery_config() -> RecoveryConfig`** — `return RecoveryConfig(api_retry_max=_require_workflow_int("api_retry_max"), api_retry_base_delay_seconds=_require_workflow_int("api_retry_base_delay_seconds"), usage_limit_wait_cap_minutes=_require_workflow_int("usage_limit_wait_cap_minutes"))`. Fail-loud per key (Amendment #92 discipline — no silent defaults). The three keys live under `workflow.yaml` `defaults` (operator-editable): `api_retry_max`, `api_retry_base_delay_seconds`, `usage_limit_wait_cap_minutes`. `@produces: SD-01/get_recovery_config`  `@incident: cde-41-3 SD-01 AR Mode-1 F-1`

*   **Export decision — NOT added to `__all__` (§4.11 stays at 9 symbols).** `get_recovery_config` and `RecoveryConfig` are consumed by SD-03b as **module attributes** (`config_loader.get_recovery_config()`, `config_loader.RecoveryConfig`), never via `from app.core import get_recovery_config`, so no `__init__.py` eager-import/`__all__` entry is required — and the parent ships them unexported, so exporting them would break the strict fixed point. Do NOT add either symbol to §4.11's `__all__`. `@produces: SD-01/get_recovery_config.not_exported` **Timing (amendment #232 — cde-42-4 M2):** at M2 time `app/core/__init__.py` carries no `__all__` yet — §4.11's enumeration is authored by the export milestone (M5); the clause means "when `__all__` is authored, neither symbol is in it", and M2 asserts nothing about a list that does not exist yet.

*   **Tests (`test_config_loader.py`, M2):** `get_recovery_config()` returns a `RecoveryConfig` whose three fields equal the `workflow.yaml` `defaults` values (attribute access). For each of the three keys and each bad value (the key missing, `""`, `None`, `True`, `False`, `"abc"`, `[1, 2]`), `get_recovery_config()` raises a `ValueError` whose message contains the key (`pytest.raises(ValueError, match=key)`): the missing/empty path, the bool-before-`int` guard and the coercion path each name it.

### 4.6 LLM Factory (`llm_factory.py`)

*   **Location:** `src/app/core/llm_factory.py`
*   **Function:** `create_llm_client(provider: str, model: str, **kwargs) -> GeminiClient`
*   **Provider matching:** Case-insensitive. The factory dispatches on `provider.lower()` against the fixed vocabulary `{"google", "gemini"}`. Inputs like `"GOOGLE"` or `"Gemini"` MUST resolve to the Google client; only lowercase-normalized mismatch counts as an unknown provider, and `"anthropic"` in any case is one. `@produces: SD-01/create_llm_client.case_insensitive`  `@incident: cde-37-3 amendment #3`
*   **API key resolution — explicit `ValueError`, NOT `KeyError` (Amendment #55 — cde-38-10 SD-01 close D-M2-1 settlement):** Provider constructors MUST resolve the env var via a `ValueError`-raising helper (`os.environ.get(...)` + conditional raise), NOT via direct `os.environ["KEY"]` subscript form (which raises `KeyError`). The Validation prescription below requires `ValueError`; the constructor snippet MUST agree with the prescription. Suggested form: a module-level `_require_env(key: str, provider: str) -> str` helper that calls `os.environ.get(key)` and raises `ValueError(f"Missing {key} environment variable for provider {provider!r}")` on missing/empty value. Tests asserting `ValueError` on missing key are the contract surface — tests asserting `KeyError` (or asserting any exception type) would fail-loud on the corrected form. **Why this amendment exists:** cde-38-10 SD-01 M2 declaration D-M2-1 identified an internal-consistency drift between this section's Validation rule ("Missing API key → raise `ValueError`") and the illustrative Logic snippet (a direct `os.environ["KEY"]` subscript). The implementer chose the Validation prescription (`os.environ.get(...) or raise ValueError(...)` form) over the literal snippet; cde-38-9 SD-01 implementer had hidden the same drift (likely followed the snippet literally, producing `KeyError`, with tests not asserting exception type). The corrected snippets MUST use the helper form to eliminate the drift surface. `@produces: SD-01/create_llm_client.value_error_on_missing_key`  `@incident: cde-38-10 SD-01 close D-M2-1`
*   **Logic:**
    *   `"google"` or `"gemini"` → `GeminiClient(model=model, api_key=_require_env("GOOGLE_API_KEY", "google"), **kwargs)`.
    *   Missing API key → `_require_env` raises `ValueError` with clear message (NOT `KeyError`).
    *   Unknown provider (after lowercase normalization) → raise exactly `ValueError(f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'.")` — the parent's literal (amendment #236 — cde-42-5 M3 declaration; the build shipped `Unknown LLM provider: …`).
    *   **REQUIRED test — Anthropic is not a provider:** `create_llm_client("anthropic", …)` in each of three casings raises exactly that `ValueError`, with `ANTHROPIC_API_KEY` set. `llm_factory.py` imports no Anthropic client class and the project declares no Anthropic dependency.
*   **The client — `GeminiClient` on the `google-genai` SDK.** `llm_factory.py` imports `from google import genai` and `from google.genai import types`, and no LangChain package. `GeminiClient(model: str, api_key: str, timeout: float | None = None, max_output_tokens: int | None = None, temperature: float | None = None)` builds ONE `genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=<ms>, retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS)))` and keeps `max_output_tokens` and `temperature` for every call. Tests patch `llm_factory.genai.Client` and never build a real client. `@produces: SD-01/GeminiClient`
    *   **`timeout` is seconds at the factory and milliseconds at the SDK:** `HttpOptions(timeout=int(timeout * 1000))`, and `None` stays `None`. Passing the seconds value through unconverted makes every live call time out after 30 ms. `@produces: SD-01/GeminiClient.timeout_ms`
    *   **SDK retries:** the module constant `_HTTP_ATTEMPTS = 6`, passed as `retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS)`. The count includes the first request, and the SDK retries 408, 429, 500, 502, 503 and 504. These retries run inside each of SD-03a's three generation attempts. `@produces: SD-01/GeminiClient.http_attempts`
    *   **One method, `async def generate(self, system: str, prompt: str) -> LLMResult`:**
        *   It always streams: `stream = await self._client.aio.models.generate_content_stream(model=self._model, contents=prompt, config=types.GenerateContentConfig(system_instruction=system or None, max_output_tokens=self._max_output_tokens, temperature=self._temperature, automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True), thinking_config=types.ThinkingConfig(include_thoughts=True)))`, then `async for chunk in stream`. The planner passes no tools, so automatic function calling, which the SDK enables by default, is disabled: the call is one plain stream. There is no non-streaming path and no flag: a Gemini call that sends no bytes for 60 s is dropped on the Operator's network path, and a large milestone takes longer than that. **Thought summaries are requested so that bytes flow while the model reasons:** without `include_thoughts=True` the stream sends nothing, not even the response headers, until reasoning ends, and a call that reasons for 60 s is dropped however it streams. The thought parts are discarded by the text rule below. **Negation:** do NOT call `generate_content`; do NOT omit `thinking_config` or set `include_thoughts` false. `@produces: SD-01/GeminiClient.generate.streams`
        *   **Text:** for the first candidate of each chunk, append the `text` of every part whose `text` is set and whose `thought` is not true; `.text` is their join. Thought text never reaches a milestone. `@produces: SD-01/GeminiClient.generate.text`
        *   **Finish reason:** the `.name` of the last `candidate.finish_reason` that is set; `""` when none is.
        *   **Tokens:** from the last chunk carrying `usage_metadata`, `output_tokens = candidates_token_count + thoughts_token_count` and `reasoning_tokens = thoughts_token_count`, a missing or `None` count read as `0`; with no usage at all, both are `0`. `@produces: SD-01/GeminiClient.generate.usage`
    *   **The per-call log line.** `generate` times the call with `time.monotonic()` and logs exactly one `info` line on the module `logger` (`logging.getLogger(__name__)`). After the stream: `"LLM call: model=%s duration=%.1fs finish_reason=%s output_tokens=%d reasoning_tokens=%d"`, with the model, the seconds elapsed and the result's three fields. When the call or the stream raises, a cancellation (`asyncio.CancelledError`) included (amendment #607): `"LLM call failed: model=%s duration=%.1fs error=%s"`, with `type(exc).__name__`, and the exception re-raised unchanged. These two are `llm_factory.py`'s complete set of log lines. `@produces: SD-01/GeminiClient.generate.call_log`
    *   **`log_calls_to_stderr() -> None`**, a module function: on its first call it adds ONE `logging.StreamHandler(sys.stderr)` with the formatter `"%(message)s"` to the module `logger` and sets that logger to `INFO`; a second call adds nothing. The first call is this function's own first call: a handler something else attached to that logger does not count (amendment #607). It touches no other logger, and the root logger stays unconfigured. A CLI that wants the per-call lines calls it (SD-03a §4.5). `@produces: SD-01/log_calls_to_stderr`
    *   **REQUIRED tests for the log, each specified by the PROPERTY it asserts:** (1) one successful call logs exactly one record on `app.core.llm_factory`, at `INFO`, matching `^LLM call: model=m duration=\d+\.\ds finish_reason=STOP output_tokens=12 reasoning_tokens=4$` for a stream reporting 8 candidate and 4 thought tokens; (2) a stream that raises `httpx.RemoteProtocolError` logs exactly one record matching `^LLM call failed: model=m duration=\d+\.\ds error=RemoteProtocolError$` and the error propagates, and the logged seconds are the time elapsed in both lines: with the module's `time` replaced by a stand-in whose `monotonic()` returns `10.0` and then `12.5` (never `time.monotonic` itself, which the event loop reads), each line holds `duration=2.5s` (amendment #628); (3) two calls of `log_calls_to_stderr()` leave exactly one handler on the module logger, writing to `sys.stderr` with the format `%(message)s`, and the logger at `INFO` (the test restores the logger's handlers and level); (4) a `generate` cancelled while it reads the stream logs exactly one record matching `^LLM call failed: model=m duration=\d+\.\ds error=CancelledError$`, and `asyncio.CancelledError` propagates; (5) with another handler already on the module logger, the first call of `log_calls_to_stderr()` adds its one handler and sets `INFO`, and the second adds nothing (amendment #607).
    *   **`LLMResult`** — a frozen dataclass in `llm_factory.py`: `LLMResult(text: str, finish_reason: str, output_tokens: int, reasoning_tokens: int)`. `@produces: SD-01/LLMResult`
    *   **REQUIRED tests, each specified by the PROPERTY it asserts and NOT by a test name**, with `genai.Client` patched and a fake stream of real `google.genai.types` chunks: (1) `generate` awaits `generate_content_stream` and never calls `generate_content`; (2) `timeout=30` reaches `HttpOptions.timeout == 30000`; (3) `retry_options.attempts == 6`; (4) a thought part's text is absent from `.text`, and a text part split across two chunks is joined; (5) `finish_reason` is the last set value's `.name` (a `STOP` chunk, then a `MAX_TOKENS` chunk, then one with none, gives `MAX_TOKENS`); (6) `output_tokens == candidates + thoughts` and `reasoning_tokens == thoughts`, a `None` count read as `0`; (7) the call's config has `automatic_function_calling.disable is True`; (8) with two chunks each carrying `usage_metadata`, the first with candidates `1` and thoughts `1` and the last with candidates `1500` and thoughts `900`, `output_tokens == 2400` and `reasoning_tokens == 900`: the LAST chunk's usage, never the first or a sum; (9) `generate("persona", "the prompt")` calls `generate_content_stream` with `contents == "the prompt"` and `config.system_instruction == "persona"`, and `generate("", "p")` passes `config.system_instruction is None` (amendment #509); (10) the call's config has `thinking_config.include_thoughts is True`; (11) a chunk with two candidates, the first with the text `a` and the second with `b`, gives `.text == "a"` (amendment #616).
*   **`**kwargs` forwarding (DE-32 M26.1 fix):** Additional keyword arguments (`max_output_tokens=65536`, `temperature`, `timeout`) MUST be forwarded to `GeminiClient`. **The factory adds NO default `max_output_tokens` (or any other provider kwarg) — the caller owns the budget: SD-03a's `LSEAgent` passes `max_output_tokens=_MAX_OUTPUT_TOKENS` (`65536`); a call without it gets the provider's default (amendment #241 — cde-42-6 M3 declaration); the parent's form).** SD-03's LSEAgent requires `max_output_tokens` to prevent Gemini from truncating milestone content in long responses. Without `**kwargs`, downstream agents cannot configure provider-specific parameters through the factory. `@produces: SD-01/create_llm_client.kwargs_forwarding`  `@incident: DE-32 M26.1`
*   **`max_output_tokens` is shared by REASONING and CONTENT — set it to `65536`, NOT `16384` (amendment #145 — cde-40-1 SD-03a).** `gemini-3-flash-preview` is a **thinking** model, and its reasoning tokens are drawn from the SAME `max_output_tokens` budget as the document it writes. Healthy LSE calls spend 1.3–2.1k tokens reasoning and 1–2k on content — **17–24% of a 16,384 cap**. But the reasoning occasionally **spirals**: a failing `MILESTONE_14` generation ran **71 seconds** and consumed **16,419 output tokens against the 16,384 cap** — it exhausted the budget *while thinking* and the milestone was cut off mid-sentence (`finish_reason=MAX_TOKENS`). **The truncation was never a content-length problem.** A 16k cap looks generous against a 2k document and is not, because the document is not what consumes it. **Negation:** do NOT diagnose truncation by document length (the content was *small*); do NOT lower the cap to "save tokens" (unused budget costs nothing — only tokens actually emitted are billed); do NOT treat `finish_reason=MAX_TOKENS` as a capacity signal about the SECTION — it is a signal about the model's thinking. `@produces: SD-01/create_llm_client.max_output_tokens_shared_with_reasoning`  `@incident: cde-40-1 SD-03a (MILESTONE_14 truncated at exactly the 16,384 cap after a 71s reasoning spiral)`

### 4.7 `_render_milestone_prompt` `human_content` — surface owner of record

*   **No prescription here.** The authoritative literals are `INTERFACE_CONTRACTS.md`
    **C-011**; the builder is SD-03a §4.3.6 (M11). SD-01 is retained as surface owner of
    record so C-011's `Producer:` field keeps a referent.

### 4.9 Shared Utilities (`utils.py`)

*   **Location:** `src/app/core/utils.py`
*   **Functions:** `resolve_project_root()`, `resolve_blueprints_dir()`, `strip_markdown_fences()`.

**Path resolution:**

*   `resolve_project_root() -> Path`: Honors `DELTA_PROJECT_ROOT` environment variable; fallback is `os.getcwd()`. **Presence is truthiness (`if override:`): a variable set to the empty string is treated as unset and takes the fallback** — `Path("")` is a relative current-directory path that would poison the blueprints join (amendment #228 — cde-42-3 M1 declaration). Same rule for `DELTA_BLUEPRINTS_DIR`. The env var MUST be read on every call (not cached at module scope) because tests use `monkeypatch.setenv` / `monkeypatch.delenv` to exercise both branches, and caching would freeze the first-seen value across tests. `@produces: SD-01/resolve_project_root`  `@incident: cde-37-3 amendment #6`
*   `resolve_blueprints_dir() -> Path`: Honors `DELTA_BLUEPRINTS_DIR` environment variable; fallback is `resolve_project_root() / "blueprints"`. Also read on every call. **The unset-fallback tests remove the variable (REQUIRED, by property):** with `DELTA_PROJECT_ROOT` deleted (`monkeypatch.delenv(..., raising=False)`), `resolve_project_root() == Path(os.getcwd())`; with `DELTA_BLUEPRINTS_DIR` deleted and `DELTA_PROJECT_ROOT=/root`, `resolve_blueprints_dir() == Path("/root/blueprints")`. The runtime container sets `DELTA_BLUEPRINTS_DIR=/app/blueprints` and runs from `/app`, so a test that only assumes the variable is unset passes without exercising the fallback. **Single definition — lives ONLY in `utils.py`.** `config_loader` (which reads the same env var) MUST `from app.core.utils import resolve_blueprints_dir` and call it; it MUST NOT define a local copy. REQUIRED value, by property (amendment #509): `config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir`. The two "call sites" that must agree are `utils` (definition + own use) and `config_loader` (import + use) — they agree by construction because there is exactly one definition. A second definition in `config_loader` — even one that "agrees" on precedence and fallback shape — is a DE-34 CB-13-class violation (the contract prohibits a second candidate path; a second *definition* is strictly worse). `@produces: SD-01/resolve_blueprints_dir`  `@incident: cde-37-3 amendment #6; DE-34 CB-13; cde-39-2 SD-01 v4 F-RBD`
*   **Cross-milestone authoring split:** **M1 ships the complete function** — env var, else `resolve_project_root() / "blueprints"` (below) — and **M4 adds no code to it: M4 owns its tests and** the full resolution semantics they pin (amendment #247 — cde-42-7 M4 note: the old wording read as if M4 did new work): the unset-env-var fallback, the interaction with `DELTA_PROJECT_ROOT`, and the cross-site coherence rule. **M1 unset-branch body — return the M4 fallback value preemptively, do NOT raise:** When `DELTA_BLUEPRINTS_DIR` is unset, M1's `resolve_blueprints_dir()` MUST return `resolve_project_root() / "blueprints"` — the same value M4 owns as the canonical fallback. Do NOT raise `NotImplementedError`, do NOT return `None`, do NOT return an empty `Path()`. `@produces: SD-01/resolve_blueprints_dir.cross_milestone_split`  `@incident: cde-37-6 declaration #7; cde-37-7 declaration #1`

**Markdown fence stripping:**

*   `strip_markdown_fences(text: str) -> str`: Strip leading ` ```markdown ` (or plain ` ``` `) opening fence line and trailing ` ``` ` closing fence from LLM response text. Only removes the outermost fences — interior fences within the content are left untouched. Returns the content stripped of surrounding fences and leading/trailing whitespace.
*   **Anchoring and no-op semantics:** Strip ONLY when the input begins with an opening fence AND ends with a closing fence. If EITHER anchor is absent, return the input unchanged. **Return shape (amendment #228 — cde-42-3 M4 declarations):** the extracted body is `.strip()`-ed — surrounding whitespace, including a trailing newline INSIDE the fences, does not survive; an UNFENCED input returns byte-identical, trailing newline intact; the closing-fence search begins at the END of the opening match, so an EMPTY fenced block (`` ```\n``` ``) finds no closing fence and returns the input UNCHANGED (amendment #236 — cde-42-5 M4 declaration: the #228 wording said `""`, contradicting #232's pin and the parent; see Line-boundary anchoring below). Do NOT describe any test as "trailing newline preservation" of the stripped body. Interior fences inside the content are preserved.
*   **Line-boundary anchoring:** Fence markers MUST be anchored on line boundaries — opening fence is followed by `\n` (`^```(?:markdown)?\n`); closing fence is preceded by `\n` (`\n```\s*\Z`, whose `\s*` absorbs trailing whitespace; no separate trim precedes the search). Inline fence markers (e.g., `"```markdown hello```"` on a single line with no newline between the markers and the content) are treated as content and NOT stripped. `@produces: SD-01/strip_markdown_fences`  `@incident: cde-37-4 cycle-3 M3 declaration #2` **Both literals are exact (amendment #232 — cde-42-4 M4):** do NOT add an `\A` alternative to the closing pattern for the empty fenced block — on "```\n```" the opening match consumes the only newline, the closing search from `opening.end()` finds no `\n```, and the input is returned UNCHANGED; that is the parent's behaviour and the pinned one.
*   **Tests must cover:** no-fence pass-through, ` ```markdown ` fence, plain ` ``` ` fence, a fenced body with whitespace INSIDE the fences — ` ```markdown\n  # Title\nbody\n\n``` ` returns exactly `# Title\nbody` (the body's `.strip()`; a body without surrounding whitespace gives the same output with or without it), an unfenced input ending in a newline returned byte-identical, multi-line content with interior fences preserved, mismatched fence cases (only opening / only closing — both return input unchanged), and an opening fence that is not ` ``` ` or ` ```markdown ` followed directly by `\n`: ` ```python\nprint(1)\n``` ` and ` ```markdown hello\nworld\n``` ` each return the input unchanged (REQUIRED; without it, an opening-fence regex whose `\n` is optional passes every other case), and a closing fence followed by a trailing newline: ` ```\nbody\n```\n ` returns exactly `body` (REQUIRED; without it, a closing pattern that drops its `\s*` passes every other case).

### 4.10 Validation Script (Operator Gate)

*   **Location:** `src/app/core/validate_llm.py`. Invoke via `python3 -m app.core.validate_llm`. Do NOT place at `modules/core/validate_llm.py` (top-level) — the top-level location requires a container `PYTHONPATH` extension which violates SD-01's "SD-00 handled infrastructure" constraint. `@produces: SD-01/validate_llm.location`  `@incident: cde-37-4 cycle-2 declaration #4`
*   **Helper:** `validate_google(google_model: str | None = None) -> bool`. It returns `True` on success, `False` on failure, and prints a clear status line to stdout. There is no Anthropic helper and no `--claude-model` flag. **"Success" is a non-empty `result.text`, and model resolution, client construction and the `generate` call sit inside `try` blocks whose `except Exception` prints the provider's FAIL line and returns `False` — the helper never raises, as the parent ships them (amendment #241 — cde-42-6 M4 declaration).**
*   **Canonical helper names — no change (Amendment #93 vindication note — cde-38-12 SD-01 cycle-19):** The helper name `validate_google` and its parameter name `google_model` are the canonical contract bytes. The cde-38-12 cycle-19 M3 implementation drifted to `validate_claude(model=...)`; the gate-time IE harness (self-authored at gate) caught the drift (IE-on-the-Fly N=21 catch-of-record). Operator chose **Path α** — bring the *source* into conformance with this contract (one-line rename in `validate_llm.py`), landed at the cycle-19 fix-forward (target commit `434b391`). No silent-false-PASS risk existed (no consumer imports by name; the operator gate reads exit code only per the stdout proscription below). This bullet records the vindication: the contract was correct; the source conformed. `@produces: SD-01/validate_llm.canonical_helper_names`  `@incident: cde-38-12 SD-01 cycle-19 M3 (validate_claude→validate_google naming)`
*   **Connectivity probe — a real call, NOT construction-only:** The helper MUST run `result = asyncio.run(client.generate("", "Respond with the single word: ok"))` and treat a non-empty `result.text` as success. Do NOT treat successful `create_llm_client(...)` construction as a passing check — the factory only constructs the client; it does NOT exercise the API key, the endpoint, or the network path. `@produces: SD-01/validate_llm.invoke_probe`  `@incident: cde-37-4 cycle-2 declaration #5`
*   **`validate_google()` provider token — pass `"google"`, NOT `"gemini"`:** `validate_google()` MUST call `create_llm_client(provider="google", ...)` — the canonical token — even though the factory accepts `"gemini"` as an alias (§4.6). The operator-gate should demonstrate the canonical path, not the alias. `@produces: SD-01/validate_llm.canonical_token`  `@incident: cde-37-6 declaration #2`
*   **Model name resolution (CRITICAL — cde-31-10 fix):** The Google model name MUST be sourced from a config function at runtime, not hardcoded as argparse defaults or function parameter defaults:
    *   `--google-model` argparse default MUST be `None`; resolve via `get_default_gemini_model()` inside the function body. **Presence is truthiness:** `model = google_model or config_loader.get_default_gemini_model()`, so an empty-string override falls back to the config default, as the parent ships it (amendment #247 — cde-42-7 M4 declaration).
    *   `@produces: SD-01/validate_llm.runtime_model_resolution`  `@incident: cde-31-10 SD-01`
*   **Factory binding — the module alias, as the parent ships it (amendment #236 — cde-42-5 M4/M5 notes):** `validate_llm.py` binds `import app.core.llm_factory as llm_factory` and calls `llm_factory.create_llm_client(...)` — NOT `from app.core.llm_factory import create_llm_client` (the coding persona's lazy-imports footgun: a name binding defeats `patch("app.core.llm_factory.create_llm_client")`).
*   **Timeout binding location — constructor, NOT the call:** Pass `timeout=30` (seconds) to `create_llm_client(provider=..., model=..., timeout=30)` at client-construction time; `generate` takes no timeout. The factory converts it to the SDK's milliseconds (§4.6). `@produces: SD-01/validate_llm.timeout_at_constructor`  `@incident: cde-37-3 rebuild R#6`
*   **One unit test, of what the live call cannot show (amendment #548):** `validate_llm.py` is exercised end to end by §7.2 Gate Step 2's real-API round-trip, and has exactly one unit test, in `test_validate_llm.py`, of the model name and constructor arguments that reach the factory. A live call cannot show them: step 2 passes no `--google-model`, so its exit `0` is the same whatever model is called. REQUIRED property, not a test name: with `llm_factory.create_llm_client` patched and `workflow.yaml` setting `defaults.gemini_model: m-from-yaml`, both `main([])` and `main(["--google-model", ""])` return `0` and call `create_llm_client(provider="google", model="m-from-yaml", timeout=30)` exactly once. Write no other unit test of `validate_llm.py`: the success branch (exit `0` on the `workflow.yaml` model) and the failure branch (an unserved `--google-model` override reaches the provider and exits `1` with no traceback, so the override is used, every provider error is caught, and failure returns `1`) are §7.2 step 2's. One property no live call can provoke is verified by inspection (the reviewer reads the code): that an empty response is a failure, not a success. `@produces: SD-01/validate_llm.unit_test_scope`
*   **Stdout format — operator-facing only; no programmatic consumers (proscription encoding):** The exact stdout format (line wording, the bracketed prefix `[google]`, trailing punctuation, ordering) is the implementation author's choice. The operator is the only consumer; the format's job is human legibility, not machine parsing. **Downstream tooling (the framework-repo `scripts/verify.py` harness, any future dashboard or log-scraper, any SD-05+ orchestration code) MUST NOT parse `validate_llm.py` stdout.** Pass/fail signaling is carried by the process exit code (next bullet). If a future tool needs structured output, add a new `--json` flag or a sibling script. `@produces: SD-01/validate_llm.stdout_no_programmatic_consumer`  `@incident: cde-37-6 declaration #6`
*   **Exit codes:** `main(argv: list[str] | None = None) -> int` parses argv through `parse_arguments(argv: list[str] | None = None) -> argparse.Namespace`, invokes `validate_google` and returns `0` iff it succeeds; otherwise returns `1`. The script's `if __name__ == "__main__"` block MUST call `sys.exit(main())` so the exit code propagates to the operator gate shell. `@produces: SD-01/validate_llm.exit_codes`  `@incident: cde-37-3 amendment #5`

### 4.11 Package Exports (`__init__.py`)

**Export-surface detector — home and form (amendment #228 — cde-42-3 M5 declarations).** The standing automated detector for this section lives in `modules/core/tests/test_integration.py`: an ordered-equality assertion against the exact `__all__` list, a resolution assertion that every exported name resolves on the package, and a negative assertion that the SD-03b recovery accessors are NOT exported. It is not a separate file and not the manual `python -c` import check alone. **When a later directive APPENDS to this surface (SD-03b §4.10 adds two eager exports), that milestone updates the count and the list in place, keeping the ordered-equality form. **Insertion points are the parent's, not append-order (amendment #236 — cde-42-5 M10 declaration):** the final 12-symbol `__all__` is `Thread, ThreadRepository, GraphState, create_llm_client, load_workflow_config, get_default_claude_model, get_default_gemini_model, get_foreman_timeout, LSEAgent, strip_markdown_fences, execute_command_in_container, invoke_claude_cli` — SD-03a inserts `LSEAgent` after `get_foreman_timeout`; SD-03b appends its two last.** AC3's import-time `ImportError` property is satisfied by the eager `from … import …` form itself and by the resolution assertion; a synthetic broken-module demonstration is permitted, not required. **Form (amendment #232 — cde-42-4 M5):** the lazy-shim detector asserts ABSENCE — `assert not hasattr(app.core, "__getattr__")` and `assert not hasattr(app.core, "_LAZY_IMPORTS")` — NOT set-equality over the module's top-level `ast.Assign` targets (a stricter form that breaks on any innocent module constant).

**`modules/core/src/app/core/__init__.py`** — Eager imports of public API:

*   `Thread`, `ThreadRepository` from `persistence`
*   `GraphState` from `state`
*   `create_llm_client` from `llm_factory`
*   `load_workflow_config`, `get_default_claude_model`, `get_default_gemini_model`, `get_foreman_timeout` from `config_loader`
*   `strip_markdown_fences` from `utils`

*   **Re-export mechanics — eager, NOT lazy:** `app.core/__init__.py` MUST use **eager** direct `from .module import Name` statements, NOT the `__getattr__` + `_LAZY_IMPORTS` shim used in `app.orchestrator/__init__.py`. A missing or misnamed export MUST raise `ImportError` at import time (fail fast), not `AttributeError` on first use (fail later, harder to diagnose). Rationale: `app.orchestrator` uses the lazy shim specifically to defer container-only imports (PyYAML via `bootstrap.py`) so host-side Poetry environments can import the package; `app.core` has no host/container dep split — `load_workflow_config()` handles PyYAML with a function-local lazy import. `@produces: SD-01/core_init.eager_imports`  `@incident: cde-37-3 amendment #9`

---

## 5. Core Requirements (Detail)

### 5.1 The `:memory:` Database Pattern

```python
# CORRECT — In-memory DB for all persistence tests
@pytest.mark.asyncio
async def test_create_thread():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        assert thread.status == "pending"
    finally:
        await repo.close()

# WRONG — File-based DB on the SHARED volume DB causes async deadlocks
async def test_create_thread():
    repo = ThreadRepository(db_path="threads.db")  # WILL HANG (shared-file lock contention)

# CORRECT (the one kind of exception) — a test that needs two connections needs a file-backed tmp DB;
# ':memory:' cannot express it (two :memory: connections are two different empty DBs).
async def test_cross_connection_persistence(tmp_path):
    db = str(tmp_path / "threads.db")
    repo1 = ThreadRepository(db_path=db)
    try:
        t = await repo1.create(uuid="fixed-uuid")   # INSERT keyed to supplied UUID
    finally:
        await repo1.close()
    repo2 = ThreadRepository(db_path=db)              # second, independent instance
    try:
        assert await repo2.read("fixed-uuid") is not None   # row persisted across connections
    finally:
        await repo2.close()
```

### 5.2 The Deferred Instantiation Pattern

```python
# CORRECT — construct the client inside the function that uses it
def make_client():
    return create_llm_client(provider="google", model=get_default_gemini_model())

# WRONG — module-level construction reads GOOGLE_API_KEY at import time
client = create_llm_client(provider="google", model=get_default_gemini_model())  # BREAKS TESTING
```

### 5.3 The Lazy Import Pattern (Workflow Config)

```python
# CORRECT — Lazy import inside function body
def load_workflow_config() -> dict:
    try:
        import yaml
    except ImportError:
        return {}
    # ... load and parse workflow.yaml ...

# WRONG — Module-level import fails on host without PyYAML
import yaml  # CRASHES on host-side Poetry import
```

### 5.4 The Runtime Config Resolution Pattern

```python
# CORRECT — Resolve model name at runtime via config function
def validate_google(model: str | None = None):
    if model is None:
        model = get_default_gemini_model()
    llm = create_llm_client(provider="google", model=model, timeout=30)
    result = asyncio.run(llm.generate("", "Respond with the single word: ok"))
    return bool(result.text)

# WRONG — Hardcoded default stales when Google deprecates the model
def validate_google(model: str = "gemini-1.5-flash"):  # 404!
    ...
```

---

## 6. Anti-Patterns (binary proscriptions)

*   **File-based databases in tests.** Always `:memory:` — **except a test that needs two connections** (§4.4 / §5.1 / AC #23), which requires a file-backed `tmp_path` DB because two `:memory:` connections are two different databases. Otherwise always `:memory:`.
*   **Unclosed `ThreadRepository` connections.** `await repo.close()` MUST be in a `finally` block or a fixture; otherwise pytest hangs.
*   **Module-level LLM clients.** `create_llm_client()` at module scope crashes on import if API keys are missing. REQUIRED test, by property (amendment #509): in a fresh interpreter, with `GOOGLE_API_KEY` removed from its environment and `google.genai.Client` patched, `import app.core.llm_factory` exits `0` and the patched `Client` is never called.
*   **Hardcoded persona paths.** Use `DELTA_BLUEPRINTS_DIR` environment variable, not absolute paths.
*   **Real API calls in automated tests.** All LLM tests use mocks. Real calls are operator-gate only (`validate_llm.py`).
*   **Hardcoded model names anywhere** (function defaults, argparse defaults, module constants, **env-var fallbacks**). The three surviving `workflow.yaml` accessors (`get_default_claude_model` / `get_default_gemini_model` / `get_foreman_timeout`) are **fail-loud-on-missing-key** per the `_require_workflow_key` discipline (Amendment #92); the framework treats `workflow.yaml` as authoritative and raises `ValueError` on any missing required `defaults.<key>`. Env-var override side-channels (`DELTA_*_MODEL` patterns) are **binary-prohibited in accessor bodies** — they were the unauthorized escape valve that hid the cde-38-12 cycle-19 PA-1-SD01 fourth-generation regression. `@produces: SD-01/config_loader.fail_loud_on_missing_workflow_key`  `@incident: cde-31-10 SD-01; cde-38-12 SD-01 cycle-19 PA-1-SD01`
*   **`int(True)` / `int(False)` in `get_foreman_timeout()`.** Bool MUST be intercepted BEFORE `int()` (because `isinstance(True, int)` is also `True`) — **raises `ValueError`** (Amendment #92; was silent fallback to 900).
*   **Caching env var reads at module scope** in `resolve_project_root` / `resolve_blueprints_dir`. Must read on every call.
*   **Module-level `import yaml`** in `config_loader.py`. Belongs inside `load_workflow_config()` body.
*   **A LangChain, LangGraph or Anthropic import anywhere in `app.core`.** The client is `google-genai` (§4.6); the planner calls the agent directly, with no graph. REQUIRED test, by property (amendment #509): every `.py` file under the `app.core` package is parsed, and no `import` or `from … import` names a top-level package `langchain`, `langgraph` or `anthropic`. The scan covers the whole package, not only `llm_factory.py`.
*   **A second hardcoded `Path("blueprints") / "personas" / "workflow.yaml"` fallback in `load_workflow_config`.** Bypasses `monkeypatch.setenv` in tests.
*   **Pre-validation of YAML values** in the three workflow accessors (other than the `get_foreman_timeout()` numeric-coercion branch). Validation happens at the consumer.
*   **Lazy `__getattr__` shim in `app.core/__init__.py`.** Eager imports only — that pattern is for `app.orchestrator` (container-only dep split).
*   **`validate_llm.py` at `modules/core/validate_llm.py` (top-level).** Must live at `src/app/core/validate_llm.py`.
*   **Construction-only connectivity check in `validate_llm.py`.** Must call `client.generate(...)` and inspect `result.text`.
*   **A timeout passed to the `generate` call.** Pass `timeout=30` to `create_llm_client(...)` at construction.
*   **A second unit test of `validate_llm.py`.** Its one test covers the model and constructor arguments (§4.10, amendment #548); every other branch is the real-API operator gate's.
*   **Parsing `validate_llm.py` stdout from downstream tooling.** Exit code is the machine-readable contract.
*   **Dropping amendment-block markers in the `_generate_milestone` human content.** C-011 / SD-03a §4.3.6 — amendment markers signal prior hardening; dropping them regresses the directive bytes.
*   **Summarizing Form-9 wrong-alternative enumerations to positive-only prescriptions.** C-011 / SD-03a §4.3.6 — the rejection list is what makes the prescription unambiguous and greppable.

---

## 7. Acceptance Criteria

### 7.1 Automated Verification

1.  `GraphState` requires exactly `agent_name: str` and `metadata: dict`, and `state.py` imports nothing from an LLM library.
2.  `ThreadRepository` successfully creates, reads, updates, and deletes threads in an `:memory:` database.
3.  `ThreadRepository.close()` is implemented and successfully terminates the database connection; every persistence test calls it in a `finally` block.
4.  `GeminiClient.generate` awaits `generate_content_stream`, never `generate_content`, and returns an `LLMResult`.
5.  `get_foreman_timeout()` raises `ValueError` when the configuration value is `True` or `False` (bool intercepted before `int()`) and when the `defaults.foreman_timeout` key is missing/empty — no 900 fallback (Amendment #92). The three `workflow.yaml` accessors raise `ValueError` on missing/empty `defaults.<key>` and ignore any `DELTA_*_MODEL` env var (no override path).
6.  `get_foreman_timeout()` coerces numeric strings (`"600"`, `"900"`) and integer literals silently and returns the integer (the sole success branch).
7.  `get_foreman_timeout()` raises `ValueError` for malformed values — no 900 fallback (Amendment #92; was logged fallback). All **three** example paths carry their reason so the list cannot silently shorten (cde-41-2 AR R-4/N-6): `"not-a-number"` (raises `ValueError`), `null`/`None` (the `is None` guard raises `ValueError` first — amendment #232), `[1, 2]` (`int([1, 2])` raises `TypeError`) — the `[1, 2]` `TypeError` path is why §4.5 catches `(ValueError, TypeError)`.
8.  `load_workflow_config` returns an empty dictionary (not `None`) when the YAML file is missing, empty, or non-mapping.
9.  `create_llm_client` successfully dispatches to Google (including "gemini" alias), and rejects "anthropic" as an unknown provider, with case-insensitive provider matching, correct API key mapping, and `**kwargs` forwarding.
10. `create_llm_client(..., timeout=30)` reaches the SDK as `HttpOptions.timeout == 30000`.
11. The SDK client is built with `HttpRetryOptions(attempts=6)`.
12. A thought part's text never reaches `LLMResult.text`, and a text part split across chunks is joined.
13. `LLMResult.finish_reason` is the `.name` of the last finish reason set in the stream.
14. `LLMResult.output_tokens == candidates + thoughts` and `reasoning_tokens == thoughts`, a `None` count read as `0`.
15. Every `generate` call disables automatic function calling.
16. `config_loader.py`'s one log line, the `workflow.yaml` non-mapping warning, is asserted in full by `caplog`.
17. `resolve_blueprints_dir()` correctly prioritizes the `DELTA_BLUEPRINTS_DIR` env var and falls back to `resolve_project_root() / "blueprints"`.
18. `strip_markdown_fences()` correctly strips outermost fences with line-anchoring while preserving interior code blocks; returns input unchanged on mismatched / single-anchor cases.
19. `validate_llm.py` correctly resolves model names from `workflow.yaml` at runtime when no CLI arguments are provided.
20. `validate_llm.py` returns exit code `1` if the API call fails and `0` if the provider responds successfully.
21. All specified public-API symbols are importable via `from app.core import ...`; missing exports raise `ImportError` at import time.
22. **(Superseded — cde-38-9 SD-01 close amendment #50, Option (a) per MR recommendation):** The `engineering.py _generate_milestone` substring assertions on `human_content` are NOT an SD-01 acceptance criterion — SD-01 owns the *contract surface* (C-011) but SD-03 builds the file. Move this AC to **SD-03's verification surface** (assertion of C-011 substring presence in the SD-03a-built `engineering.py`). Until SD-03 adopts the criterion, the contract surface is enforced via C-011's literals (built in SD-03a §4.3.6), not via a runtime substring test in SD-01. `@incident: cde-38-9 SD-01 close R1 empirical settlement (SD-01 closed 4/4 gate without engineering.py; plan correctly sided with §2)`
23. `ThreadRepository.create(uuid=<supplied>)` INSERTS a row keyed to the supplied UUID (NOT the `default_factory` UUID); a subsequent `read(<supplied>)` on a **second, independent repository instance** (against a **file-backed `tmp_path` DB**, per the §4.4/§5.1 carve-out — NOT `:memory:`, which cannot express cross-connection persistence) returns it. The zero-arg `create()` still produces a `"pending"` thread with a `default_factory` UUID. `@produces: SD-01/ThreadRepository.create_optional_uuid`  `@incident: cde-41-1 B-1; cde-41-2 AR Mode-1 P-3 (no §7.1 AC anchored the supplied-UUID INSERT path); cde-41-2 Q-1 (AC #23 demanded cross-connection persistence against four :memory: mandates with no carve-out)`

### 7.2 End-of-Directive Operator Gate (BLOCKING — MUST pass before SD-02 begins)

> **This gate MUST pass before SD-02 begins.** This section is the single maintained source for the SD-01 operator gate (D2 gate reconciliation — this section is the single maintained gate source — operational scaffolding merged in from the canonical §6.2, symbol list authoritative here). The Integration Engineer reads the gate from this contract section, not from the canonical directive.

**Pre-Gate Setup (Operator):**
1.  Ensure `.env` contains a real `GOOGLE_API_KEY`.
2.  Rebuild container: `docker compose down && docker compose up -d --build`
3.  Install host-side dependencies: `poetry install` at project root (required for Gate Verification step 3; on a fresh host venv the import will fail with `ModuleNotFoundError: aiosqlite` without this step). `@incident: cde-38-9 SD-01 close GF1`

**Gate Verification:**

1.  All tests pass:
    ```bash
    docker compose exec -T delta pytest /app/modules/core/tests --timeout=20 -v < /dev/null
    ```
    Returns exit code 0 with all tests passing, judged by the gate template's `pytest_all_passed(output)`: at least one passed and zero failed, errors, skipped, xfailed and xpassed — a REQUIRED test that skips in the container is not a pass (amendment #325).
2.  Real LLM connectivity (Google reachable; real API call succeeds against `workflow.yaml`-configured models — model names resolved from `workflow.yaml`, not hardcoded; invoke via the installed package, not a file path — cde-37-4 cycle-2 amendment):
    ```bash
    docker compose exec -T delta python3 -m app.core.validate_llm < /dev/null
    ```
    Returns exit code 0. Then the failure branch, live, with an override no provider serves:
    ```bash
    docker compose exec -T delta python3 -m app.core.validate_llm --google-model gate-nonexistent-model < /dev/null
    ```
    Returns exit code `1`, and its stderr holds no `Traceback`. Record the two commands as two arms. Only the exit codes and the absence of `Traceback` are read; stdout is not parsed (§4.10).
3.  Host-side import verification (9 symbols, core-only — outputs `Import Success`):
    ```bash
    PYTHONPATH=modules/core/src python3 -c "import sys; from app.core import Thread, ThreadRepository, GraphState, create_llm_client, load_workflow_config, get_default_claude_model, get_default_gemini_model, get_foreman_timeout, strip_markdown_fences; assert 'app.orchestrator' not in sys.modules, 'app.orchestrator was loaded'; stray = [n for n, m in sys.modules.items() if n.startswith('app.core') and getattr(m, '__file__', None) and '/modules/core/src/' not in m.__file__]; assert not stray, stray; print('Import Success')"
    ```
    (9 symbols total.) **Core-only is asserted, not assumed (amendment #325):** a host venv whose `.pth` lists both `src` directories imports the 9 symbols either way, so the command also asserts that `app.orchestrator` was never loaded and that every `app.core*` module's `__file__` lies under `modules/core/src`. Record the import, the `app.orchestrator` check and the `__file__` check as three arms.
    **Note (cde-31-10 fix, corrected to the current core-only form):** Host-side `import app.core` requires `PYTHONPATH` to include `modules/core/src` relative to the project root. `app.core` has no host/container dependency split (§4.11), so `modules/core/src` alone is sufficient — the earlier `modules/core/src:modules/orchestrator/src` two-path form was the stale canonical variant (it also carried a stale 4-symbol import list); the orchestrator path is not required for the `app.core` import surface. The container's `pytest.ini` handles the path automatically via its `pythonpath = src` setting, but host-side execution requires explicit path configuration. The gate harness (`scripts/verify_sd01_*.py`) invokes this via `poetry run python3` so the host virtualenv (aiosqlite and the Gemini SDK) is on path; bare host `python3` fails with `ModuleNotFoundError: aiosqlite` on a fresh venv (see Pre-Gate Setup step 3). `@incident: cde-38-9 SD-01 close GF1`
4.  Config-resolution chain: `workflow.yaml` model names resolve end-to-end through `get_default_claude_model()` / `get_default_gemini_model()` and the Gemini name reaches the live API endpoint in step 2:
    ```bash
    docker compose exec -T delta python3 -c "
    from app.core.config_loader import get_default_claude_model, get_default_gemini_model, get_foreman_timeout
    print(f'Claude model: {get_default_claude_model()}')
    print(f'Gemini model: {get_default_gemini_model()}')
    print(f'Foreman timeout: {get_foreman_timeout()}')
    " < /dev/null
    ```
    **Success:** each accessor resolves a non-empty, non-`None` value from `workflow.yaml` (the Amendment #92 accessors are fail-loud with no fallback, so a resolved value proves it came from `workflow.yaml`). "The Gemini name reaches the live API endpoint in step 2" is read from step 2's exit 0 together with this accessor's value: step 2 passes no `--google-model`, so its 0 means the accessor's model answered. Do NOT parse `validate_llm` stdout for the model; its wording is the author's choice and no tool may parse it (§4.10). This catches silent config failures where a fallback would otherwise mask a missing or malformed `workflow.yaml`. (`@incident: cde-38-9 SD-01 close GF2`.)

**Success:** All tests green, a real API response from Google (with the model name sourced from `workflow.yaml`), host-side imports work with the correct core-only `PYTHONPATH`, config resolution chain confirms `workflow.yaml` is parsed correctly.

---

## 8. Structure

Total: **5 milestones**. **The milestone count is a CAPACITY decision, not a stylistic one (amendment #141).** A milestone whose excerpt compresses far harder than its peers is a split candidate; the golden's coverage map is the partition function. Verify any split with a k=3 synthesis replay.

Dependency chain:
*   **M1 — Core Infrastructure** (Covers §4.1 + §4.2 + §4.3 + §4.4 + §4.9)**:** `pytest.ini`, namespace packages, `state.py` (GraphState), `persistence.py` (Thread + ThreadRepository with `close()`), `utils.py` (M1's first half — `resolve_project_root`, `resolve_blueprints_dir` env-var honoring + M4 fallback value preemptively returned on unset branch), `agents/__init__.py`. **`config_loader.py` is NOT built here — §4.5 is its own milestone (M2).** Tests: `test_persistence.py`, `test_state.py`.
*   **M2 — Configuration Loader** (Covers §4.5)**:** `config_loader.py` (workflow-config accessors + `get_foreman_timeout` with bool guard + the `_require_workflow_key` module-scope fail-loud helper + the build-recovery accessor `get_recovery_config() -> RecoveryConfig` (namedtuple) with its `_require_workflow_int` helper — consumed by SD-03b §4.8, NOT exported to `__all__`). **Single-source per §4.9:** imports `resolve_blueprints_dir` from `app.core.utils` (M1 writes it) — do NOT define a local copy. Tests: `test_config_loader.py`.
*   **M3 — LLM Factory** (Covers §4.6 + §4.7)**:** `llm_factory.py` (`create_llm_client` with case-insensitive dispatch, `**kwargs` forwarding; `GeminiClient.generate` streaming, its text, finish-reason and token reads, automatic function calling disabled; `LLMResult`). Tests: `test_llm_factory.py`.
*   **M4 — Utilities & Validation** (Covers §4.9 + §4.10)**:** full `utils.py` semantics (`resolve_blueprints_dir` unset-branch coherence with §4.5, `strip_markdown_fences` with line-anchoring), `validate_llm.py` (located at `src/app/core/validate_llm.py`, a real `generate` probe, `"google"` token, runtime model resolution, `timeout=30` at constructor, exit codes). Tests: `test_utils.py`, and `test_validate_llm.py` with exactly its one REQUIRED test (§4.10, amendment #548); the operator gate covers the rest.
*   **M5 — Package Exports & Integration** (Covers §4.11)**:** `app.core/__init__.py` (eager imports of all 9 public symbols), `test_integration.py` (the export surface, workflow config & factory wiring, thread persistence).

**Extracted to sidecar file:** `SD_01_Foundation_and_Intelligence.golden.md` — the per-milestone Golden Path plan list.

`@produces: SD-01/structure.five_milestones`
