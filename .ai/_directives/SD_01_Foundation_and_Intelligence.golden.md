# Plan: SD-01 Foundation & Intelligence

**Source:** SD-01 Contract `.contract.md` — source of truth for all prescriptions
(signatures, literals, amendment blocks). This overlay
carries milestone structure only; **when this overlay and the Contract disagree
on any prescriptive detail, follow the Contract.**

**Starting Number:** 1

**Global sections:** §1 + §2 + §3 + §5 + §6 + §7.1 + §8
**Gate sections:** §7.2

**Foundation Phase:**

1. **M1 - Core Infrastructure (Covers Contract §4.1 + §4.2 + §4.3 + §4.4 + §4.9).**
   Module-level `modules/core/pytest.ini`, `app` namespace init (§4.2 —
   `pkgutil.extend_path` mechanism, load-bearing per Contract), `state.py`,
   `persistence.py`, `utils.py` (the two `resolve_*` functions, COMPLETE here — cross-milestone, see
   below), `agents/__init__.py`. **`config_loader.py` is NOT built here — §4.5 is
   its own milestone (M2).** Unit tests co-located per Contract §4.
   *Cross-milestone (complete here / tests in M4 §4.9 — amendment #252, cde-42-9 AR Mode-1 L-1: this line said "stub", and three builds' plans copied the word):* `utils.py` ships the COMPLETE
   `resolve_project_root` + `resolve_blueprints_dir` — NOT stubs (env-var-honoring;
   `resolve_blueprints_dir` unset-fallback returns `resolve_project_root() / "blueprints"`
   preemptively per §4.9); M4 adds no code to them: it owns their tests (`test_utils.py`) and the resolution semantics those tests pin.
   *Built elsewhere:* `strip_markdown_fences` (§4.9) — built in M4, not here;
   `config_loader.py` (§4.5) — built in M2.
   **`ThreadRepository.create` signature is `async def create(uuid: str | None = None) -> Thread` (§4.4):** `None` → fresh `default_factory` UUID (zero-arg `create()` MUST still work); a supplied `uuid` INSERTS a row keyed to that UUID. The optional-`uuid` INSERT path is the cross-directive surface SD-03b §4.8 step 7 calls for get-or-create on a caller-supplied UUID (`@incident: cde-41-1 B-1` — without it, a read-miss can only fabricate an in-memory Thread whose `update()` silently no-ops). Do NOT ship a zero-arg-only `create()`.
   *Must-carry (amendment #269):* `_get_connection` caches the connection only after `CREATE TABLE` + `commit` succeed; on any exception it closes the new connection and re-raises. REQUIRED test, the parent's by name: `test_a_failed_schema_step_caches_nothing_and_closes` (wrap `persistence.aiosqlite.connect` so the FIRST connection's `execute`, `executescript` and `commit` raise `sqlite3.OperationalError`: `create()` raises it, that connection is closed (`await type(conn).execute(conn, "SELECT 1")` raises `ValueError` — call through the class; the instance's `execute` is the patched one and fails whether or not the connection was closed), and a second `create()` and a `read()` succeed; close every connection the test opened). REQUIRED also, by property (the name is not prescribed): a schema step that raises `asyncio.CancelledError` propagates it out of `create()`, `_connection` stays `None`, and that connection is closed (checked through the class as above) — the `except BaseException` arm. Do NOT patch a module constant for the DDL: the schema statement is inline and no constant name is part of the contract.
   *Must-carry (amendment #244 — cde-42-7 AR Mode-1 F-9):* a TypedDict does not validate at runtime, so the annotation needs a test — the parent's `test_graph_state_field_annotations`, with both hints (amendment #252 — cde-42-9 AR Mode-1 L-2; M9 refers to this test by name and must find it): `hints["agent_name"] is str`, `hints["metadata"] is dict`, where `hints = typing.get_type_hints(GraphState)`; "instantiates" is not a test of it. Assert each hint by key and NOTHING about the full key set — no `set(hints) == {...}`: M9 adds three fields, and the exact five-field set is M9's own test (amendment #254 — cde-42-9 AR Mode-2 B-3; cde-42-9 M1 added the exact-set assertion and M9 paused on it).
   *Must-carry (amendment #305 — a guard cde-46-1 did not write):* REQUIRED test, the parent's by name: `test_update_changes_status_and_updated_at` — `update()` returns the new status and an `updated_at` strictly LATER than the `updated_at` that `create()` returned, captured before `update()` (`>`, never `>=`, which an update that skips the refresh also passes; never compared with `created_at`), and `read()` returns what was written (§4.4).
   **Budget:** ~120 lines, ~160s.

2. **M2 - Configuration Loader (Covers Contract §4.5).**
   `config_loader.py` — `load_workflow_config`, the
   `_require_workflow_key` module-scope fail-loud helper (Amendment #92), and the
   three `get_default_claude_model` / `get_default_gemini_model` /
   `get_foreman_timeout` accessors, plus the OPTIONAL `get_default_claude_effort() -> str | None`
   and `CLAUDE_EFFORT_LEVELS` (amendment #237 — unset → `None`, NOT a raise; an unknown level →
   `ValueError`). Unit tests co-located (`test_config_loader.py`).
   **Single-source per §4.9:** `config_loader` IMPORTS `resolve_blueprints_dir`
   from `app.core.utils` (built complete in M1) — do NOT define a local copy in
   `config_loader.py`.
   *Build-recovery config accessor (§4.5 — consumed by SD-03b §4.8, OWNED here; `@incident: cde-41-3 SD-01 AR Mode-1 F-1`):* `_require_workflow_int(key) -> int` (fail-loud, bool-before-`int` guard, mirrors `get_foreman_timeout`); `RecoveryConfig = namedtuple("RecoveryConfig", ["api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes"])` — a **namedtuple**, NOT a dict (SD-03b reads `recovery.api_retry_max` by ATTRIBUTE; a dict breaks every call site); `get_recovery_config() -> RecoveryConfig` (per-key `_require_workflow_int`). **NOT exported** — consumed as `config_loader.get_recovery_config()` module-attribute; §4.11's `__all__` does not gain it (9 symbols in SD-01, 12 once SD-03a and SD-03b add theirs; the parent ships it unexported, so exporting breaks the fixed point). Tests: field values equal `workflow.yaml` defaults; per key, missing/`""`/`None`/`True`/`False`/`"abc"`/`[1, 2]` → a `ValueError` whose message names the key as `defaults.<key>` (asserted with `match=key`) (`@produces: SD-01/get_recovery_config`, `@produces: SD-01/config_loader.recovery_config_shape`).
   *Must-carry §4.5 surfaces (k=3 replay: these dropped while M1 was over-scoped at six §-sections — isolating §4.5 in its own milestone gives them synthesis budget to carry):*
   Workflow accessors — model-name correctness is validated at the consumer (the LLM endpoint); the accessors carry ONLY the `_require_workflow_key` empty-string check and add NO model-name pre-validation of their own (`@produces: SD-01/workflow_accessors.no_pre_validation`).
   Workflow accessors — single-source (§4.5): `_require_workflow_key` reads `defaults = load_workflow_config().get("defaults") or {}`, routing THROUGH the guarded `load_workflow_config()` (which returns `{}` on a missing/empty/non-mapping `workflow.yaml`) so a non-mapping file surfaces the fail-loud `ValueError`, NOT an opaque `AttributeError`. Do NOT introduce a separate `_load_defaults()` module cache that opens/parses `workflow.yaml` directly — that bypasses the `return_dict_invariant` guard (`@produces: SD-01/workflow_accessors.single_source_routing`). A `defaults:` key with no value is a missing key: `or {}` turns its `None` into `{}` (REQUIRED test: a file holding only `defaults:` makes `get_default_gemini_model()` raise `ValueError` naming `defaults.gemini_model`).
   `load_workflow_config` env-var absence — unset `DELTA_BLUEPRINTS_DIR` is the supported container default (`resolve_blueprints_dir()` → `resolve_project_root()/"blueprints"`); it is a valid configuration, so no accessor logs, warns, or raises on the unset case (`@produces: SD-01/load_workflow_config.env_var_absence_supported`).
   **Budget:** ~150 lines, ~200s.
   *Must-carry (amendment #240):* `config_loader.py` logs exactly one line, `workflow.yaml at %s parsed to %s, not a mapping; treating it as empty.` — a REQUIRED `caplog` test asserts it in full. There is no persona loader in `config_loader.py`.
   *Must-carry (amendment #258):* `load_workflow_config` opens with `try: import yaml` / `except ImportError: return {}` before resolving any path (REQUIRED, by property: with a `workflow.yaml` present and the `yaml` import made to raise `ImportError`, `load_workflow_config() == {}`). REQUIRED test, the parent's by name: `test_model_accessors_ignore_env_vars` (with `DELTA_DEFAULT_MODEL`, `DELTA_GEMINI_MODEL`, `DELTA_CLAUDE_MODEL` set, both accessors return the `workflow.yaml` values; with those keys absent, both raise `ValueError`).
   *Must-carry (amendment #280):* the single-path rule is tested with NO `workflow.yaml` at all: `DELTA_BLUEPRINTS_DIR` points at a `tmp_path` holding an empty `personas/` directory, `load_workflow_config() == {}`, and the `defaults.*` accessors raise `ValueError`. A present file with the key missing never reaches a second candidate path, so it cannot detect one. REQUIRED test, the parent's by name: `test_accessors_raise_when_no_workflow_file`.
   *Must-carry:* four REQUIRED tests, each specified by the PROPERTY it asserts (names are not prescribed): (1) the `config_loader` module has no `yaml` attribute — `import yaml` lives inside `load_workflow_config`; (2) with `DELTA_BLUEPRINTS_DIR` unset and `DELTA_PROJECT_ROOT` at an empty directory, `load_workflow_config() == {}` and no log record is emitted at any level; (3) with `defaults.claude_model` and `defaults.gemini_model` both `""`, `get_default_claude_model()` and `get_default_gemini_model()` each raise a `ValueError` naming its key; (4) with `defaults.gemini_model: null` (YAML `null`, so the key is present with value `None`), `get_default_gemini_model()` raises a `ValueError` naming `defaults.gemini_model` — the `defaults[key] is None` arm of `_require_workflow_key`, which no other test reaches.
   *Must-carry:* an unknown effort level raises exactly `ValueError(f"Invalid defaults.claude_effort {value!r}. Allowed levels: {CLAUDE_EFFORT_LEVELS}")` (contract §4.5); the REQUIRED `"extreme"` test matches `defaults.claude_effort`.
   *Must-carry (amendment #305):* REQUIRED test, the parent's by name: `test_get_default_claude_effort_no_defaults` — a `workflow.yaml` whose `defaults:` key has no value makes `get_default_claude_effort()` return `None`, not raise (§4.5, the `or {}` rule).

3. **M3 - LLM Factory (Covers Contract §4.6 + §4.7).**
   `llm_factory.py`. Unit tests co-located.
   *Must-carry (amendment #266):* tests patch `llm_factory.genai.Client` and never build a real client.
   *Must-carry (amendment #467):* `GeminiClient.generate(system, prompt) -> LLMResult` always streams (`generate_content_stream`, never `generate_content`); `timeout` in seconds reaches `HttpOptions.timeout` in milliseconds; `retry_options=types.HttpRetryOptions(attempts=_HTTP_ATTEMPTS)` with `_HTTP_ATTEMPTS = 6`; `.text` joins the non-thought parts across chunks; `finish_reason` is the last set value's `.name`; `output_tokens = candidates + thoughts`, `reasoning_tokens = thoughts`, a `None` count read as `0`; automatic function calling disabled (`types.AutomaticFunctionCallingConfig(disable=True)`); thought summaries requested (`thinking_config=types.ThinkingConfig(include_thoughts=True)`), so the stream sends bytes while the model reasons — do NOT omit it. REQUIRED tests, each specified by the PROPERTY it asserts (names not prescribed), one per clause of that list, over a fake stream of real `google.genai.types` chunks, and two more: the token counts come from the LAST chunk carrying `usage_metadata` (candidates `1`, thoughts `1`, then `1500`, `900` → `output_tokens == 2400`, `reasoning_tokens == 900`), and `generate("persona", "the prompt")` passes `contents == "the prompt"` and `config.system_instruction == "persona"`.
   *Must-carry (amendment #472):* `generate` logs exactly one `info` line per call on the module logger: `"LLM call: model=%s duration=%.1fs finish_reason=%s output_tokens=%d reasoning_tokens=%d"`, or on a raise `"LLM call failed: model=%s duration=%.1fs error=%s"` (`type(exc).__name__`) before re-raising. `log_calls_to_stderr()` adds one `StreamHandler(sys.stderr)` with `"%(message)s"` to that logger and sets it to `INFO`, once. REQUIRED tests (names not prescribed): the success line by full regex, the failure line by full regex with the error propagating, and the switch's single handler, stream, format and level.
   *Must-carry (amendment #273):* the factory's vocabulary is `google` / `gemini` only; `llm_factory.py` imports no Anthropic client class and the project declares no Anthropic dependency. `"anthropic"` in any casing raises exactly `ValueError(f"Unknown provider {provider!r}. Supported providers: 'google', 'gemini'.")` even with `ANTHROPIC_API_KEY` set — a REQUIRED test over three casings (the proscription is carried by that test, not by prose).
   *Built elsewhere:* Contract §4.7 (the `_render_milestone_prompt` human content) — OWNED by
   SD-01, BUILT in SD-03a; document-only, do NOT build `engineering.py` in this milestone.
   **Budget:** ~200 lines, ~200s.

4. **M4 - Utilities & Validation (Covers Contract §4.9 + §4.10).**
   `utils.py`, `validate_llm.py` at `src/app/core/validate_llm.py`.
   *Full `utils.py` surface per §4.9:* `resolve_project_root` + `resolve_blueprints_dir`
   full semantics and `strip_markdown_fences`.
   Unit tests for utils co-located. **No `test_validate_llm.py`** per
   Contract §4.10 (exercised exclusively by operator gate step 2).
   *Must-carry (amendment #273):* `validate_llm.py` probes Google only: the helper is `validate_google(google_model)`, the only flag is `--google-model`, and `main` returns `0` iff that probe succeeds. There is no `validate_anthropic` and no `--claude-model`.
   *Must-carry validate_llm surface:* `validate_llm.py` signals pass/fail through the process **exit code** (the sole machine contract); stdout is operator-facing legibility only, so downstream tooling (`scripts/verify.py`, future dashboards, SD-05+ orchestration) reads the exit code and MUST NOT parse stdout — a structured need adds a `--json` flag or sibling script (`@produces: SD-01/validate_llm.stdout_no_programmatic_consumer`).
   *Must-carry:* the unset-fallback tests remove the variable — REQUIRED, by property: with `DELTA_PROJECT_ROOT` deleted (`monkeypatch.delenv`), `resolve_project_root() == Path(os.getcwd())`; with `DELTA_BLUEPRINTS_DIR` deleted and `DELTA_PROJECT_ROOT=/root`, `resolve_blueprints_dir() == Path("/root/blueprints")`. The runtime container sets `DELTA_BLUEPRINTS_DIR=/app/blueprints` and runs from `/app`, so a test that only assumes unset passes without exercising the fallback.
   *Must-carry:* REQUIRED test, by property (§4.9): an opening fence of another language is not stripped. `strip_markdown_fences("```python\nprint(1)\n```")` and `strip_markdown_fences("```markdown hello\nworld\n```")` each return the input unchanged: the opening fence is ``` or ```markdown followed directly by `\n`. And a fenced body with whitespace inside the fences, `strip_markdown_fences("```markdown\n  # Title\nbody\n\n```")`, returns exactly `# Title\nbody`. And a closing fence followed by a newline, `strip_markdown_fences("```\nbody\n```\n")`, returns exactly `body`.
   **Budget:** ~200 lines, ~200s.

5. **M5 - Package Exports & Integration (Covers Contract §4.11).**
   `modules/core/src/app/core/__init__.py` with eager exports + 9-symbol
   `__all__` enumeration per Contract §4.11 (the ordered-`__all__` test's NAME carries no count — M10 and M20 extend the list and update the assertion in place, never the name; amendment #255 — cde-42-10 M20 declaration). End-to-end integration smoke test at
   `modules/core/tests/test_integration.py`.
   *Integration scenarios:* the export surface; the factory wiring; the thread lifecycle. **The factory-wiring scenario (amendment #244 — cde-42-7 AR Mode-1 F-11)** tests the factory itself, so it runs the REAL `create_llm_client` and patches only the SDK client at its `llm_factory` binding (`patch.object(llm_factory.genai, "Client")`); stubbing the factory there removes the thing under test. **Scenario wording, as the parent tests it (amendment #251 — cde-42-8 M5 declarations):** its `temperature` and `timeout=30` are CALLER-supplied kwargs that the factory forwards; it adds no defaults, and `timeout=30` reaches the SDK as `30000` ms (Contract §4.6). The thread-lifecycle scenario persists the thread lifecycle (create → update status → read → close) and links it to the state through `state["metadata"]["thread_uuid"]`. `Thread` carries no conversation payload (the parent's `test_conversation_state_persists_through_thread_repository`). **Budget:** ~100 lines, ~100s.
   *Must-carry (amendment #266):* `ThreadRepository.update(self, thread: Thread) -> Thread` takes the Thread: a test updates status as `thread.status = "completed"; await repo.update(thread)`, never `repo.update(uuid, status=…)`.
   *Must-carry (amendment #258):* the thread's field is `thread.UUID` (§4.4), never `thread.uuid`: the thread-lifecycle scenario links `state["metadata"]["thread_uuid"] = thread.UUID` (`test_conversation_state_persists_through_thread_repository`).


**[END-OF-DIRECTIVE OPERATOR GATE — §7.2 of `SD_01_Foundation_and_Intelligence.contract.md`.]**
