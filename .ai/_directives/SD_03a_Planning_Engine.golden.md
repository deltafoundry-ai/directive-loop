# Plan: SD-03a Planning Engine

**Source:** SD-03a Contract `.contract.md` — source of truth for all prescriptions
(signatures, literals, amendment blocks, routing tiers,
persona-load mechanism + proscriptions). This overlay carries milestone structure
only; **when this overlay and the Contract disagree on any prescriptive detail,
follow the Contract.**

**Starting Number:** 9

**Global sections:** §1 + §2 + §3 + §5 + §6 + §7.1 + §8
**Gate sections:** §7.2

**Planning Phase:**

9. **M9 - GraphState Extension (Covers Contract §4.1).**
   Extend `GraphState` in `modules/core/src/app/core/state.py` per §4.1 — the
   three planning-phase fields (`project_context`, `directive`,
   `milestones_content`) with their §4.1 types, and the required-base +
   `total=False` subclass split (Amendment #2). Update
   `modules/core/src/app/core/__init__.py` exports. Unit tests per §4.1.
    *Must-carry (amendment #250 — cde-42-8 AR Mode-1 F-5; amendment #251 — cde-42-8 M9 note):* the base fields keep SD-01's annotations verbatim — `agent_name: str`, `metadata: dict` (bare, NOT `dict[str, Any]`; cde-42-8 shipped the latter). M9 may WIDEN M1's `test_graph_state_field_annotations` and never weakens it: if M1 asserted the exact key set, change `==` to `<=` and declare it; the two per-key hint assertions stay (amendment #254 — cde-42-9 AR Mode-2 B-3, replacing #251's "is not edited", which contradicted what M1's agent was free to write). The five-field set is the parent's `test_graph_state_declares_all_five_fields`.
   **Budget:** ~250 lines, ~200s.

10. **M10 - LSEAgent Class, LLM Config & Plan Methods (Covers Contract §4.3.2 + §4.3.5).**
   Create the `LSEAgent` class in `modules/core/src/app/core/agents/engineering.py`
   per §4.3.2. **Declare the module-level `logger = logging.getLogger(__name__)` here
   (`@incident: cde-41-6 R-2`)** — every `logger.warning` this directive prescribes,
   including M18's `contract sections in no milestone slice: …` coverage sweep, binds to
   it. It was a free name: the parent declares it, no contract ever did, and no milestone
   bound it. Do NOT make it `self.logger`, a hand-picked `getLogger("lse")`, or a
   constructor parameter — a `__name__`-derived module logger is what a CLI's
   `setup_logging()` can raise by package prefix.
   Then: constructor + the model via `get_default_gemini_model()` (from `workflow.yaml`), `max_output_tokens=65536` (a module constant). `__init__` binds
   `self._model = get_default_gemini_model()` once and passes `model=self._model` to the factory
   (M18's synthesis index reads `self._model`; §4.3.2).
   *Must-carry (amendment #327):* the factory call passes exactly `provider`, `model` and
   `max_output_tokens`; the client streams by construction (SD-01), so there is no streaming
   flag. REQUIRED test, by property: `LSEAgent()` calls the factory once with exactly those
   three kwargs.
   **Persona loading is M10's, and the LOAD mechanism is pinned in §4.3.2 — read it there
   (`@incident: cde-41-7 T-1`).** `__init__` sets `self._persona = _load_lse_persona()` ONCE;
   that module-level helper resolves `resolve_blueprints_dir() / "personas" /
   "LEAD_SYSTEMS_ENGINEER.md"` and, when the file is ABSENT, **RAISES `RuntimeError` naming
   the resolved path — there is NO fallback.** The persona is a protected runtime asset the
   scaffold commit tracks, so its absence is a broken install; a stub would let the run
   synthesize every milestone from ~0.6% of a persona at exit 0. Three negations, all shipped
   defects across two generations: do NOT resolve it through `workflow.yaml` /
   `detailed_persona_file` (no such key on this path — retired by
   amendment #42); do NOT invent ANY fallback — not a stub string, not a second filesystem
   path, not a `try/except` that continues (two generations read "fallback" as "another path
   to try", which is why the concept is retired rather than fenced); do NOT hardcode
   `blueprints/personas/` (bypasses the `DELTA_BLUEPRINTS_DIR` override tier that SD-01
   §4.9's `resolve_blueprints_dir()` owns). REQUIRED test `test_missing_persona_raises_naming_path`: construct `LSEAgent` with
   `resolve_blueprints_dir` pointed at a persona-less `tmp_path` — it MUST raise
   `RuntimeError` whose message starts `LSE persona file not found: <resolved path>`. **Structural companion (U-3):**
   assert via `ast` over `inspect.getsource(_load_lse_persona)` that the function has exactly
   ONE `return` and ONE `raise` — one exit means no degraded path. A PROPERTY, deliberately,
   not the absence of a named constant: naming a retired symbol to forbid it is the vector.
   Update `modules/core/src/app/core/__init__.py` exports.
   **Do NOT declare `execute()`** — not even as a stub (inspection-only — no test asserts absence; amendment #244 — cde-42-7 AR Mode-1 F-2). §3 forbids the
   skeleton-then-logic split; M18 authors that method whole. *Must-carry (amendment #254 — cde-42-9 AR Mode-2 B-1):* the one check of this rule is its PERMANENT form — REQUIRED test `test_no_placeholder_function_bodies`: no function or method body in `engineering.py` is a placeholder (a whole body of `raise NotImplementedError`, `...` or `pass`, found with an `ast` scan over `FunctionDef`/`AsyncFunctionDef` nodes only — a class body is not a function body; amendment #255 — cde-42-10 AR Mode-1 F-4). It holds at M10, at M18 and after. The same applies to the sibling methods M11–M18 author: none is declared here, and none is named in a test here. A class with
   `__init__`, LLM config and persona loading, fully tested, IS an atomic milestone.
   Then add §4.3.5: `_generate_plan`, the one `LSEAgent` method, and two MODULE-LEVEL
   functions that later milestones call bare, `_extract_golden_path` and `_parse_plan` (the
   leading-marker strip, the ordinal match via `_PLAN_ORDINAL_RE` — the parent's name,
   NOT `_ORDINAL_RE` (cde-42-4 AR F-3) — the title-scope separator regex, and
   bold-stripping via `_BOLD_RE`, applied to the text after the ordinal BEFORE the
   title/scope split). REQUIRED test: `12. **M12 - Derive: Sidecars and routing.**`
   parses to `(12, "M12 - Derive", "Sidecars and routing.")`.
   **Every one of those regexes is a load-bearing literal — reproduce verbatim.**
   **`_generate_plan`'s Human body carries THREE `# H1` sections per §3 amendment #9, and the
   third is load-bearing (`@incident: cde-41-6 S-4`):** `# Directive Content` (the directive —
   the literal is `Directive Content`, NOT `Directive`), then `# Supplementary Context` (the
   module constant `_PLANNING_FORMAT_OVERRIDE` = *"For this planning step ONLY, output a brief
   numbered list. Do NOT generate full milestone specifications."*), then `# Output
   Instructions` carrying the PARSE FORMAT literal **`List each milestone as: N. **MN -
   Title**: Brief description of scope.`** — the exact shape `_parse_plan` regexes. Do NOT
   collapse to two sections by merging the format override into Output Instructions and
   dropping the parse-format line: that leaves the planner with no statement of the shape its
   own parser requires, so the plan parses only insofar as the persona emits it unprompted —
   and an empty parse is the sanctioned no-Golden-Path signal, so the failure is SILENT.
   REQUIRED test `test_prompt_assembly_three_sections_in_order`: assert all three headers in canonical order AND the literal
   `List each milestone as:` (asserting `# Output Instructions` alone passes the two-section
   form).
   Unit tests per §4.3.2 + §4.3.5.
   **Budget:** ~370 lines, ~310s.
    *Must-carry — log-line register (amendment #235; contract §4.3 register, ★ rows):* `_generate_plan` logs `Generating milestone plan in planning mode.` before `self._llm.generate`. REQUIRED test `test_logs_planning_mode_at_info`: the `caplog` record.

    *Must-carry (amendment #258):* every clause that forbids a declaration ends with `(inspection-only — no test asserts absence)`. M10 owns the §4.3.2 shared helpers `_directive_path(self, state) -> Path` (`Path(state["metadata"]["directive_path"])`) and `_sidecar(self, directive_path, suffix) -> Path` (`directive_path.parent / (directive_path.stem + suffix)`); `execute()` and the archive side call them rather than re-deriving the paths inline; `_derive_stage65_sidecars` (M12) keeps its inline `with_suffix`, which raises on an empty path (contract §4.3.3, amendment #232; amendment #259). REQUIRED tests, the parent's by name: `TestSharedHelpers::test_directive_path`, `test_sidecar`.
    *Must-carry (amendment #307 — a guard cde-46-1 did not write):* REQUIRED test, the parent's by name: `TestParsePlan::test_em_dash` — `1. Title — Scope`, with no `: ` in the line, splits on the em dash alone (§4.3.5).
    *Must-carry (amendment #311):* REQUIRED tests, the parent's by name (§4.3.5): `TestExtractGoldenPath::test_missing_wisdom` — a directive with a `### Golden Path` but no `## Distilled Wisdom` section yields `None`; `TestExtractGoldenPath::test_next_section_immediately_after_wisdom` — a `## ` heading on the line right after the Wisdom heading ends the section. M12 does not redeclare `TestExtractGoldenPath`.
    *Must-carry (amendment #436):* `_parse_plan` splits a line at its FIRST separator only. REQUIRED test, by value (name not prescribed): `_parse_plan("1. A: b: c — d") == [(1, "A", "b: c — d")]` — a second `: ` and the em dash stay in the scope.
    *Must-carry (amendment #550):* the leading list-marker strip is `re.sub(r"^[-*]\s+", "", line)`, a single marker and at least one space. REQUIRED test, by value (name not prescribed): `_parse_plan("-1. A — a\n**2. B** — b\n- 3. C — c") == [(3, "C", "c")]`; the greedy `^[-*]+\s*` also returns the first two.
    *Must-carry:* two REQUIRED values (names not prescribed): `_normalize_section_id(" § 4.7.1 ") == "4.7.1"` (§4.3.2), and `_extract_golden_path("## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n") == "body"` — an H1 ends the Golden Path body (§4.3.5).
    *Must-carry (amendment #560):* the Golden Path body ends only at a heading of rank 1–3 (`\n#{1,3} `), so an H4 stays inside it. REQUIRED value (name not prescribed): `"## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n"` → `"body\n#### Sub\nmore"`. `_parse_plan` never joins a non-entry line to the previous entry's scope, indented or not. REQUIRED value (name not prescribed): `_parse_plan("Here is the plan:\n\n1. **M1 - A**: a\n\nThat is all.\n") == [(1, "M1 - A", "a")]`.
    *Must-carry (amendment #574):* two REQUIRED tests (names not prescribed): by value, a single `*` marker and a space is stripped like `-`, `_parse_plan("* 5. E — e") == [(5, "E", "e")]`; by property, a missing model fails loud: with `get_default_gemini_model` patched to raise `ValueError`, `LSEAgent()` raises `ValueError`, and no fallback model is set.

11. **M11 - `_render_milestone_prompt` + Its Prompt Contract (Covers Contract §4.3.1 + §4.3.6).**
    Add the **pure prompt renderer** `_render_milestone_prompt` to the class M10 created —
    **additive; do NOT re-author the class or its methods, and do NOT declare or stub a downstream method (inspection-only — no test asserts absence; amendment #245 — #244's F-2 literal missed this bullet, and cde-42-7's M11 shipped the forbidden test).** §4.3.6: the signature
    `def _render_milestone_prompt(self, milestone_num, title, description, plan_text,
    contract_excerpt="") -> Tuple[str, str]`, returning `(self._persona, human_content)` — **pure**:
    no LLM call, no write (the call/retry is M16's `_generate_with_retry`; the composer
    that returns `(milestone_num, content)` is M18). The `contract_excerpt` parameter,
    the `Contract` block, and the Contract-wins precedence rule live in this prompt.
    **The precedence rule is a VERBATIM prompt literal, not a paraphrase
    (`@incident: cde-41-6 promotion-gap sweep)`:** a module-level constant carrying exactly
    `"Precedence Rule: When Plan Context and Contract disagree on a prescription, follow the
    Contract."` — the `Precedence Rule: ` label included. It ships in every per-milestone
    Human body whenever `contract_excerpt` is non-empty, and it is the tie-breaker that makes
    Stage-6.5 scoping safe: without it a milestone can follow stale plan prose over the scoped
    contract and nothing detects the inversion. It reached the LSE as ONE unanchored prose
    mention in §4.3.6 with no golden bullet — the anchor-density profile that protects presence
    but not literals — so it is pinned here.
    **§4.3.1 — the prompt contract, which THIS milestone owns because it authors the
    method that embeds it. This milestone exists to get these four blocks into the
    shipped prompt; nothing else competes for its attention.** `_render_milestone_prompt`'s `human_content` MUST contain the
    FOUR CRITICAL blocks VERBATIM, each header carrying the `(CRITICAL)` marker
    uniformly and NO build-provenance (C-011): `VERBATIM FIDELITY (CRITICAL)`,
    `AMENDMENT-BLOCK PRESERVATION (CRITICAL)`, `BINARY PROHIBITION SURFACES (CRITICAL)`,
    and `ENUMERATION-ARITY PRESERVATION (CRITICAL)`.
    **Each block's BODY is load-bearing, not just its header (`@incident: cde-41-5 build-review round4 O-2`).** The framework measured that a block's NAME survives synthesis while its body drops ~1/5 rolls, and had protected only `ENUMERATION-ARITY`; the other three carried the same risk with none of the counter-measure. In a self-rebuilding framework these blocks are the mechanism that carries verbatim fidelity into the NEXT generation's planning runs — a header-only prescription lets the implementer invent the body, the header test passes green, and the fidelity mechanism degrades a little each generation. So ALL FOUR bodies MUST be carried, and their text is not free: `_PROMPT_CONTRACT` is the literal contract §4.3.1 gives, copied byte for byte — do NOT reword, reflow, reorder or shorten it. Its substance, with the AC's **load-bearing body substring per block**:
    -   **VERBATIM FIDELITY** — reproduce EVERY prescriptive token exactly (function/method signatures, string/numeric literals, regex patterns, filenames, table cells, **and `exception class names`**); do NOT paraphrase, re-name, re-format, or "improve" a token. **[body substring: `exception class names`]** — this makes an invented or header-only block body self-detecting.
    -   **AMENDMENT-BLOCK PRESERVATION** — preserve EVERY surface carrying **amendment provenance** (any `(cde-NN-N amendment #M)` marker) verbatim, together with the provenance marker itself; dropping/merging/summarizing one silently re-opens the defect it was written to close. **[body substring: `amendment provenance`]**
    -   **BINARY PROHIBITION SURFACES** — reproduce EVERY **rejected alternative** verbatim (the Form-9 pattern); where the source states both what to do AND what NOT to do, carry BOTH halves — the proscription is the load-bearing half, without which the reader cannot tell which reading was already ruled out. **[body substring: `rejected alternative`]**
    **The `ENUMERATION-ARITY PRESERVATION` block is itself an enumeration and MUST be
    carried at full arity — naming the block is NOT enough (measured: the block name
    survives synthesis but its content drops ~1/5 rolls).** The block MUST spell out,
    as an explicit list, EVERY arity surface below with its negation (the a-d
    enumeration is the authority — do NOT gate on a leading count a future amendment
    can leave stale; matches the Contract, which carries no count):
    a. **Acceptance-criteria lists** — carry the contract's ACs; do NOT rewrite them into new per-milestone criteria.
    b. **Numbered case-ladders** — render every path; do NOT merge branches whose outcomes coincide.
    c. **Test-coverage enumerations** — an N-case "Tests must cover" list reaches the milestone as N cases; do NOT compress to a sentence.
    d. **Tables and file inventories** — a markdown TABLE is an enumeration; reproduce EVERY ROW, even when only VERIFYING the listed items.
    **AC: a unit test (pure — no LLM) calls `_render_milestone_prompt` directly and asserts
    all four `<HEADER> (CRITICAL)` substrings (the full marked form, NOT the bare header)
    appear in the `human_content` it ACTUALLY CONSTRUCTS** — not
    in a helper it may never call. **AND (round4 O-2) the SAME test MUST assert one
    load-bearing BODY substring per block — `exception class names`, `amendment provenance`,
    `rejected alternative`, and the four arity surfaces below — so a header-only prompt
    whose bodies the implementer invented fails; the header assertion alone is blind to a
    missing body (the F-4 lesson, one level down from marker to body). These four blocks are the runtime mechanism that
    closes the Form-9 and arity-drop patterns; if they do not reach the shipped
    renderer, the target's LSE is born without them and every synthesis-fidelity
    amendment dies silently at the generation boundary.
    **Persona loading — LSE-alone post-LPE retirement (amendment #42):** the persona is the
    `system` element `_render_milestone_prompt` returns, which is `self._persona` — the string
    M10's `__init__` loaded once from `LEAD_SYSTEMS_ENGINEER.md`; the renderer reads no file; do NOT concatenate `LEAD_PRODUCT_ENGINEER.md` (LPE retired).
    **Pinned Interface (type-2 pinned call seam):** `_render_milestone_prompt(...) -> (system, human_content)`
    is consumed by the M18 `_generate_milestone` composer, which MOCKS it in its tests.
    Unit tests per §4.3.1 + §4.3.6.
    *Must-carry (amendment #244 — cde-42-7 AR Mode-1 F-10):* `_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")` — the single-line tail is `[^\s`]+`, NOT the wrapped pattern's `[A-Za-z0-9_./-]+` (drifted in cde-42-4, -6 and -7's plan), and the whitespace class is `\s*`, NOT `[ \t]*` (cde-42-8's plan). REQUIRED test, by property (name not prescribed): `.pattern` equals the parent's, and `_PRODUCES_TAG_RE.sub("", "x @" "produces: SD-03/x[1] y") == "x y"`.
    *Must-carry (amendment #250 — cde-42-8 AR Mode-1 F-1):* the literal above is written as two adjacent string literals ON PURPOSE. Written joined, the `@produces` strip cut it before the planner saw it, in every build from cde-42-4 to cde-42-8, so this must-carry never carried. The strip-survival sweep (`_strip_casualties`, `_warn_strip_casualties`) is M17's — §4.3.4.6, called at §4.3.4.5 step 6c — and M11 does NOT author it (amendment #252).
    *Must-carry (amendment #436):* a list item the strip leaves holding nothing but its marker is dropped whole, for a dash bullet AND for a numbered item. REQUIRED test, by value (name not prescribed): `_strip_produces_tags("keep\n- @" "produces: SD-01/a\n1. @" "produces: SD-02/b\nend") == "keep\nend"` — no orphan `-` and no bare `1.` survives.
    *Must-carry (amendment #585):* on a tagged line the strip first removes each parenthesised group holding nothing but tags, with the spaces and tabs before it: `_PARENTHESIZED_TAGS_RE = re.compile(r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)")`, then `_PRODUCES_TAG_RE`. A group holding other text keeps its parentheses, and so does `f()`. REQUIRED values (names not prescribed), §4.3.6's seven: `_strip_produces_tags("a guard (@" "produces: SD-01/x). A default\n") == "a guard. A default\n"`; `_strip_produces_tags("call (@" "produces: A/b @" "produces: C/d), then\n") == "call, then\n"`; `_strip_produces_tags("x (@" "produces: A/b and more)\n") == "x (and more)\n"`; `_strip_produces_tags("f() (see 4) @" "produces: A/b\n") == "f() (see 4)\n"`; `_strip_produces_tags("keep\n   (@" "produces: A/b)\nend\n") == "keep\nend\n"`; and, with a space before the closing parenthesis (amendment #593), `_strip_produces_tags("a guard (@" "produces: SD-01/x ). End\n") == "a guard. End\n"`; and, with tags in backticks and a comma between them (`\x60` is the backtick, amendment #598), `_strip_produces_tags("a guard (\x60@" "produces: A/b\x60, \x60@" "produces: C/d\x60). End\n") == "a guard. End\n"`.
    *Must-carry (amendment #247 — cde-42-7 M11 declaration):* `human_content` is §4.3.6's assembled literal, reproduced WHOLE — the `context` block, the excerpt label line, the joins, including the `\n` after `{context}` that puts a blank line before `# Output Instructions` (amendment #256 — cde-42-10 shipped `f"{context}"` and its pinned-literal test locked the missing line in) — not re-derived from `_generate_plan`'s layout. REQUIRED tests, each specified by the PROPERTY it asserts (names are not prescribed), the test file holding its own copy of the literal: (1) with a non-empty excerpt, `human_content` equals the whole assembled literal; (2) with an empty excerpt, `human_content` equals the whole assembled literal of that form, with no `## Contract` heading, excerpt label, fence or Precedence Rule. The excerpt fence is THREE backticks: `f"```markdown\n{contract_excerpt}\n```\n\n"` (amendment #267; a four-backtick fence is a misread of a Markdown escape).
    *Must-carry:* `_PROMPT_CONTRACT` is the module-level literal of contract §4.3.1, byte for byte; the test file holds its own copy of that literal. REQUIRED tests, each specified by the PROPERTY it asserts (names are not prescribed): (1) `_PROMPT_CONTRACT` equals the literal; (2) for EACH of the four arity surfaces (parametrized), exactly one `- ` line names the surface and that line carries its second half — `Acceptance-criteria lists (§7.1)` / `do NOT rewrite them into new per-milestone criteria`; `Numbered case-ladders` / `do NOT merge branches whose outcomes coincide`; `Test-coverage enumerations` / `do NOT compress it to a sentence`; `Tables and file inventories` / `reproduce EVERY ROW, even when only VERIFYING the listed items`; (3) the rendered `human_content` ends with `_PROMPT_CONTRACT`. Do NOT drop a surface's "do NOT …" half; do NOT build the text from fragments at runtime.
    *Must-carry (§4.3.6):* REQUIRED test, by property: a `plan_text` holding `## VERBATIM FIDELITY (CRITICAL)` leaves exactly one occurrence in the plan section, `content[:content.index("# Supplementary Context")]`. The whole message holds two (the plan's and `_PROMPT_CONTRACT`'s); do NOT count over the whole content, and do NOT dedupe.
    **Budget:** ~400 lines, ~300s.
    *Must-carry (amendment #560):* `_render_milestone_prompt` reads and writes no file and calls no LLM, and the tag strip touches only lines that held a tag. Two REQUIRED properties (names not prescribed): with `Path.read_text`, `Path.write_text` and `open` patched to fail, `_render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")` returns a 2-tuple and the client's `generate` is not called; and over a `plan_text` holding a prose line with a tag and a fenced block whose lines end in trailing spaces and tabs, the tagged line loses its tag and every untagged line comes back byte for byte.
    *Must-carry (amendment #605):* four REQUIRED values for tags at a line break (names not prescribed; §4.3.6). A wrapped tag alone on its line leaves two blank lines: `_strip_produces_tags("text\n@" "produces:\nSD-03/x.y\nmore") == "text\n\n\nmore"`. A list marker it leaves survives: `_strip_produces_tags("- @" "produces:\nSD-03/x.y\nnext\n") == "-\n\nnext\n"`. After text, neither the marker nor the bare identifier survives, and the prescription and the next line do: `_strip_produces_tags("Keep the rule. @" "produces:\nSD-03/x.y\nnext\n") == "Keep the rule.\n\nnext\n"`. A mention that ends its line, the marker followed by a closing backtick (`\x60`), is no tag, and the next line keeps its first word: `_strip_produces_tags("ends in \x60@" "produces:\x60\nNext words stay.\n")` returns its input unchanged.
    *Must-carry (amendment #574):* in at least one fixture-A line the `@incident:` tag follows the `@produces:` tag on the SAME line, after prescription text. REQUIRED property (name not prescribed): that line keeps its prescription text and its `@incident:` tag with its identifier.

12. **M12 - `_derive_stage65_sidecars`: Routing, Sidecar Derivation & D3 Fail-Loud (Covers Contract §4.3.3).**
    Build the routing/derivation METHOD `async def _derive_stage65_sidecars(self, state) ->
    (contract_text, golden_text, plan_text)` — **additive; do NOT re-author the class
    or its methods, and do NOT declare or touch `execute()`** (the thin `execute()`
    single-owner is M18's, §4.3.4.5). §4.3.3 owns tier-3/4/5 routing, sidecar
    derivation, D3 fail-loud, the content-shape contract (M10 loads the persona), and the
    non-SD agile fallthrough — returning the resolved `(contract_text, golden_text,
    plan_text)` triple that M13/M18 consume. Build:
    (a) **Three-tier routing precedence, numbered 3/4/5** (Golden Path Sidecar (3) →
    Embedded Golden Path (4) → Agile LLM (5)); `_derive_stage65_sidecars` owns the whole
    ladder. Numbering starts at 3 because tiers 1 and 2 are retired and the survivors keep
    their identities. First matching tier short-circuits; do NOT merge tiers, do NOT raise
    on collision, do NOT prefer a lower tier. **Negation:** do NOT add a `.frozen.md` tier,
    a frozen writer, or an `execute()` early return ahead of the ladder.
    (b) **Sidecar derivation (Steps 1-3):** derive `golden_path_file` /
    `contract_path = directive_path.with_suffix(".contract.md")` off
    `Path(state.get("metadata", {}).get("directive_path", ""))` (do NOT scan `.ai/directives/`);
    the `## Distilled Wisdom[^\n]*` regex fallback (NOT `## Distilled Wisdom\s*\n`);
    Step-3 agile mode invokes `await self._generate_plan(state)`.
    (c) **7a D3 fail-loud:** `_SD_CLASS_RE = re.compile(r"^SD_\d+")` matches
    `directive_path.stem` AND no `.golden.md` exists → raise
    `RuntimeError` whose message names the missing `<stem>.golden.md` and contains
    `Framework Architect close packet` (REQUIRED test, by property; the full wording is
    not prescribed) — do NOT descend to Tier 4/5, do NOT log-and-continue; hyphenated
    one-offs (`SD-DOCS`) are NOT SD-class and retain the agile path.
    (d) **Content-shape contract (GF1, amendment #44):** consume `state["directive"]`
    as `str` content directly — do NOT `Path(...)`/`.read_text()` it; derive the path
    ONLY from `state["metadata"]["directive_path"]`.
    **Opt-out retirement:** do NOT re-add `_OPT_OUT_RE`, `lse_opt_out`, or
    `NO_MILESTONES_REQUIRED`. **Amendment #142 — do NOT stub (inspection-only — no test asserts absence; amendment #244 — cde-42-7 AR Mode-1 F-2):** M12 MUST NOT build
    `execute()`, `_compute_scope_map`, `_slice_to_excerpts`, `_finalize_plan`, or any
    generation method — those are sibling milestones', added whole.
    **Pinned Interface (type-2 pinned call seam):** `async def _derive_stage65_sidecars(self, state)
    -> (contract_text, golden_text, plan_text)` is consumed by the thin `execute()`
    (M18), which MOCKS it in its own tests — keep this signature EXACTLY.
    Unit tests per §4.3.3 (call the method **DIRECTLY**, not through `execute()`) — the
    **D3 fail-loud** (SD-class + no sidecar → `RuntimeError`) and **non-SD-class
    fallthrough** (a hyphenated/one-off stem retains the Tier-4/5 agile path; name
    Tier-4/5 fixtures with a non-SD-class stem).
    **Budget:** ~350 lines, ~300s.
    *Must-carry — log-line register (amendment #235; contract §4.3 register, ★ rows):* `Stage 6.5: loaded contract sidecar %s.` when the contract exists, and one `Stage 6.5 Tier N:` line per tier taken (Tier 3 golden sidecar, Tier 4 embedded Golden Path, Tier 5 generating a plan) — the parent's literals. REQUIRED tests, each specified by the PROPERTY it asserts (names not prescribed): one `caplog` test per tier, plus the sidecar line present with a contract and absent without one; the Tier-3 record's `getMessage()` EQUALS `f"Stage 6.5 Tier 3: routing on golden path sidecar {golden_path}."` and the contract record's EQUALS `f"Stage 6.5: loaded contract sidecar {contract_path}."` — by equality, never by a message prefix, which passes with the two paths swapped.
    *Must-carry (amendment #307):* REQUIRED test, the parent's by name (§4.3.3): `TestDeriveStage65Sidecars::test_missing_metadata_key_raises_value_error` — a state with no `metadata` key raises `ValueError` (the absent-`directive_path` rule), not `KeyError`.
    *Must-carry (amendment #560):* two REQUIRED tests (names not prescribed): by value, Tier 4 keeps the contract too: a non-SD directive with a `.contract.md` sidecar, no golden, and a `state["directive"]` that embeds a Golden Path returns `(contract_text, "", <the embedded Golden Path body>)` with no LLM call; by property, `state["directive"]` is content, never a path: when that string is the path of an existing file holding a Golden Path, routing reads the string itself (Tier 5), and no `Path` is built from the string.
    *Must-carry (amendment #574):* the file `state["metadata"]["directive_path"]` names is never read for the directive text. REQUIRED property (name not prescribed): with that path naming an existing file that holds no Golden Path, and `state["directive"]` a non-SD directive that embeds a Golden Path, with no sidecars, the return is `("", "", <the embedded Golden Path body>)` and no LLM is called.

13. **M13 - `_compute_scope_map`: Scoping & Partition (Covers Contract §4.3.4.1).**
    Add ONE complete `LSEAgent` method — **additive; do NOT re-author the class or its
    methods, and do NOT touch `execute()`** (the thin `execute()` is M18's, §4.3.4.5).
    §4.3.4.1 is the scoping/partition surface that produces the per-milestone **scope
    map** (`Dict[int, List[str]]` keyed by golden bullet ordinal). **`_derive_stage65_sidecars`
    MOVED to §4.3.3 / M12 — M13 does NOT re-author it; it CALLS/consumes its output**
    (`contract_text` / `golden_text` / `plan_text`). Build:
    **`_compute_scope_map(self, plan_entries, contract_text, golden_text) ->
    Dict[int, List[str]]`** —
    (a) **Two-condition activation predicate:** Stage 6.5 fires iff `contract_text` is
    non-empty AND the golden carries coverage maps (`\(Covers Contract\s+([^)]+)\)`
    matches ≥1 bullet outside code); a contract present WITHOUT maps → `logger.warning` + fall back
    to the pre-Stage-6.5 shape (do NOT inject an unscoped whole-contract blob).
    (b) **Per-milestone scoping:** in-scope set = `global_sections + coverage_maps[bullet_ordinal]`,
    globals from the `**Global sections:**` header; the **ordinal-vs-file-number**
    distinction (the bullet ordinal is the golden's OWN numbering, NOT the
    `starting_number + i` file number); **range expansion** `§4.7.1-4.7.3` →
    `["4.7.1","4.7.2","4.7.3"]`, extracted from **golden lines** read through `_mask_code` (the plan separator
    splits on en/em-dash and would truncate the range token); the dash class is the module
    constant `_RANGE_DASH_RE = re.compile(r"[-–—]")`, which M17 reuses. REQUIRED test case, with the
    literal character (contract §4.3.4.1): the EN-DASH map `§4.7.1–4.7.3` expands to the same
    three tokens as the hyphen form — `test_range_expansion`.
    (c) **Scoping-side fail-loud (`RuntimeError`):** coverage maps present but no
    `**Global sections:**` header — may NOT be warn-and-continue.
    **Seam pin (to M14/M18 — keep signature EXACTLY):** the thin `execute()` computes
    `scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)`
    (**value seam, type-1**) and passes it into M14's `_slice_to_excerpts`.
    **Amendment #142 — do NOT stub (inspection-only — no test asserts absence; amendment #244 — cde-42-7 AR Mode-1 F-2):** M13 MUST NOT declare `execute()`,
    `_slice_to_excerpts`, or any slicing method — those are
    sibling milestones', added whole.
    Unit tests per §4.3.4.1 (call `_compute_scope_map` **DIRECTLY**, not through
    `execute()`) — **per-milestone scope-set isolation** (two-milestone golden with
    disjoint coverage maps → each ordinal's section-ID set holds only its own sections
    plus shared globals, NOT the other's exclusives), and the missing-`**Global sections:**`
    fail-loud.
    **Budget:** ~200 lines, ~200s. **A dense surface: build the scoping method only —
    slicing is M14's and `execute()` is M18's. M14, M17 and M18 call this milestone's
    `_mask_code`, so each builds after it.**
    *Must-carry — log-line register (amendment #235; contract §4.3 register, ★ rows):* the no-coverage-map fallback warning and the uncovered-ordinal debug line, in the parent's full text. REQUIRED test `test_no_coverage_maps_falls_back_with_verbatim_warning`, `test_logs_uncovered_plan_ordinals_in_plan_order`: `caplog` asserts both. The debug line is logged only when an entry is uncovered: REQUIRED, by property (name not prescribed), a plan whose every entry has a coverage map logs no record containing `carry no coverage map`.
    *Must-carry (amendment #236 — the HIGH cde-42-5 defect):* section lists split on `[+,]` (`+` is what every golden writes, this one included); globals and coverage maps share the tokenizer and range rules. The tokenizer is module-level, and M18's gate-sections sweep calls it too (amendment #518). REQUIRED tests `test_globals_plus_separator_leads_every_list`, `test_coverage_map_plus_and_comma_separators` with `+` fixtures: `**Global sections:** §1 + §2` → `["1", "2"]` leading every list; a coverage-map payload `§4.8.1 + §4.8.2, §4.10` → exactly `4.8.1`, `4.8.2`, `4.10` after the globals, each three-level id whole, never cut to `4.8` (amendment #448). (Write example maps in this golden as bare payloads, never inside the parenthesised marker: the parser attributes every marker to the bullet above it — amendment #238.)
    *Must-carry (amendment #593):* an empty chunk between or after separators yields no section id. REQUIRED value (name not prescribed): `_compute_scope_map([], "c", "**Global sections:** §1 ++ , §2 ,\n1. B (Covers Contract §4.3 ++ ,)") == {1: ["1", "2", "4.3"]}`.
    *Must-carry (amendment #239):* ranges vary only the LAST component and an end without a head inherits the start's — payload `§1-§3` → `1, 2, 3`; `§4–6` → `4, 5, 6`; `§4.7.1-3` → `4.7.1, 4.7.2, 4.7.3`; malformed only when the END carries a head different from the start's (`§4.7-§5.2`, and `§4-5.2` → `4, 5.2` — amendment #241), a tail is non-integer, or end < start (`§4.7.3-4.7.1`) → both endpoints; the head is the start's WHOLE head, so `§4.3.1-4.4` → `4.3.1, 4.4` (the one input that tells the whole-head rule from a partial-prefix comparison). "Shared prefix" is NOT a shared dotted parent. REQUIRED tests `test_range_expansion`, `test_malformed_and_non_id_dash_chunks_yield_both_parts`: those seven inputs.
    *Must-carry (amendment #256 — cde-42-10 M13 declaration):* a dash chunk splits on EVERY dash, and empty parts drop; only a chunk of exactly two parts is a candidate range — `§4.1-4.2-4.3` → `4.1, 4.2, 4.3`, `§4-` → `4` (cde-42-10 split at the first dash, which left `4.2-4.3` for the slicer to raise on). REQUIRED: both cases in `test_malformed_and_non_id_dash_chunks_yield_both_parts`.
    *Must-carry:* a section id is a WHOLE match of `_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")` with `fullmatch`; a range endpoint that is not one (`§4.1 re-run` → `4.1 re`, `run`) yields both parts, each normalised by `_normalize_section_id` (surrounding whitespace and a leading `§` stripped), never raw and never raising.
    *Must-carry (amendment #555):* a dash chunk where either part is not a section id yields both parts, normalised. REQUIRED values (names not prescribed): `§2 — always in scope` → `["2", "always in scope"]`, `see note — later` → `["see note", "later"]`, `§4.1 re-run` → `["4.1 re", "run"]`. `plan_entries` is read tolerantly: REQUIRED property (name not prescribed), `plan_entries=None`, and a list holding an entry that is not a sequence and an entry whose first element is not an int, each return the normal scope map.
    *Must-carry (amendment #252 — cde-42-9 AR Mode-1 L-3):* a coverage map wrapped across a line break contributes no sections, yet the activation search still sees it. REQUIRED test, the parent's `test_a_coverage_map_wrapped_across_lines_contributes_no_sections`, with BOTH assertions: `_COVERAGE_MAP_RE.search(golden) is not None` and `_compute_scope_map([], "contract", golden) == {}` (the wrapped map contributes nothing to the scope map).
    *Must-carry (amendment #244 — cde-42-7 AR Mode-1 F-1):* the present-but-empty test uses the parent's fixture — a marker whose payload is the words `see note` → `{1: ["1"]}`: a chunk with no `_SECTION_TOKEN_RE` match contributes NO ids, because the ids come from `findall` (amendment #267); a marker with no payload does not match `_COVERAGE_MAP_RE` and is NOT an empty map; never loosen the regex. REQUIRED property: a golden whose only marker is `(Covers Contract )`, with no globals header, gives `{}` and the no-coverage-map fallback warning.

    *Must-carry (amendment #258):* the range tokenizer has one fixture per dash form — en-dash, bare numbers (`§4–6` → `4, 5, 6`); em-dash, dotted (`§4.7.1—4.7.3`); ASCII hyphen, dotted (`§4.7.1-4.7.3`) — and a global re-covered by a bullet appears once. The wrapped-map fixture carries a `**Global sections:**` header and runs `_compute_scope_map`. REQUIRED tests, the parent's by name: `test_range_expansion`, `test_en_dash_separator`, `test_em_dash_separator`, `test_globals_first_then_declaration_order_deduplicated_never_sorted`, `test_a_coverage_map_wrapped_across_lines_contributes_no_sections`, `test_logs_scope_map_summary`.

    *Must-carry (amendment #283):* every part of a range token is kept. Only parts blank BEFORE normalising are dropped, so the bare `§` of `§4.1–§` normalises to `""` and stays. REQUIRED test: for a coverage map whose range token is `§4.1–§`, the bullet's scope list holds `""`, which M14's slice then raises on.

    *Must-carry:* two REQUIRED tests, each specified by the PROPERTY it asserts (names are not prescribed): (1) the coverage-map payload `§4.6 + §4.7.1-4.7.3`, a `+` joining a plain id and a dash range, gives exactly `["4.6", "4.7.1", "4.7.2", "4.7.3"]` — the `+` fixtures above hold no dash, so they cannot tell `[+,]` from a separator that lost its `+`; (2) the ranged globals header `**Global sections:** §1-§3 + §6` leads every bullet's list with exactly `["1", "2", "3", "6"]`.
    *Must-carry (amendment #307):* the activation predicate strips: a whitespace-only contract is absent. REQUIRED test, the parent's by name: `test_empty_contract_returns_empty_without_warning`, parametrized over `""` AND a whitespace-only contract (`"  \n"`) — `_compute_scope_map` returns `{}` and logs nothing for both (§4.3.4.1).
    *Must-carry (amendment #560):* three REQUIRED values (names not prescribed): an INDENTED numbered line inside a bullet is a continuation, never an owner (under `1. **M1**`, the lines `   continuation (Covers Contract §4.1)` and `   2. indented (Covers Contract §4.2)` both attribute their sections to bullet 1, and no key `2` comes from the indented line); `contract_text = ""` with a golden holding a coverage map and no globals header returns `{}` and does not raise; and the scope-map count line is asserted with UNEQUAL counts: a golden with `**Global sections:** §1-§3`, two mapped bullets and one unmapped bullet logs exactly `Stage 6.5: computed a scope map for 2 milestone(s) over 3 global section(s).`
    *Must-carry (amendment #574):* the fence line itself is blanked. REQUIRED value (name not prescribed): `_mask_code("## 1 A\n```\n## 2 B\n```\n") == "## 1 A\n   \n      \n   \n"`.
    *Must-carry (amendment #574):* two REQUIRED values (names not prescribed): only a bullet line changes the owning ordinal, `_compute_scope_map([], "c", "**Global sections:** §1\n(Covers Contract §9)\n1. First\n   continued (Covers Contract §2)\n## Heading\n   more (Covers Contract §3)\n2. No marker here\n3. Third (Covers Contract §4)\n") == {1: ["1", "2", "3"], 3: ["1", "4"]}`; and only the first globals header is read, `_compute_scope_map([], "c", "**Global sections:** §1\n**Global sections:** §9\n1. B (Covers Contract §2)") == {1: ["1", "2"]}`.
    *Must-carry (amendment #597):* `_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)`. The payload is on the header's own line and outside code (amendment #597): a header whose line is empty, or whose payload is in backticks, is no header, so the missing-header `RuntimeError` is raised and the next line is never read as the payload. REQUIRED values (names not prescribed): over each of a bare `**Global sections:**`, the same with two trailing spaces, and the same with §1 written in backticks after it, followed by the line `1. A (Covers Contract §2)`, `_compute_scope_map` raises it.
    *Must-carry (amendment #571):* after the empty-contract check, `_compute_scope_map` masks the golden once, `golden = _mask_code(golden_text)`, and runs the activation search, the globals search and the per-line bullet and coverage-map matches over `golden`, never over `golden_text`: a coverage map, a globals header or a numbered line inside inline code or a fenced block is an example, not structure. Five REQUIRED properties (names not prescribed): (1) a bullet with its own map `(Covers Contract §4.3)` whose text also quotes `   2. indented (Covers Contract §4.2)` in backticks scopes to the globals and `4.3` only (the slice half is M14's); (2) a golden whose only coverage map is in backticks, with no globals header, gives `{}` and the no-coverage-map fallback warning, not the missing-header `RuntimeError`; (3) inside a fenced block under bullet 1, the line `2. example (Covers Contract §4.2)` opens no bullet and adds no section, and a map on an indented line after the fence attributes to bullet 1; (4) a `**Global sections:** §9` line inside a fenced block before the real header `**Global sections:** §1` is not the header: every list leads with `1`; (5) masking pairs backticks within a line only: a bullet line that holds one unpaired backtick, followed by a bullet line that holds a code span, leaves the second bullet's ordinal and coverage map intact.
    *Must-carry (amendment #572):* `_mask_code` is owned HERE. Build the module-level helper `def _mask_code(text: str) -> str` once: a length-/offset-preserving copy of the text with every fenced block and inline code span blanked. Its grammar, by value: line-wise, a line matching `_FENCE_RE = re.compile(r"^\s*`{3,}")` toggles fence state and is blanked; lines inside a fence are blanked; an UNTERMINATED fence masks to end-of-text; `~~~` is not a fence; outside fences, inline spans `_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")` are blanked per line. REQUIRED test: `"## 1 A\n```\n## 2 B\n"` masks `## 2 B` and keeps `## 1 A`. M14's `_slice_to_excerpts`, M17's readers and M18's coverage sweep and index call this function; none of them defines another.

14. **M14 - `_slice_to_excerpts`: Slicing/Masking (Covers Contract §4.3.4.2).**
    Add ONE complete `LSEAgent` method — **additive; do NOT re-author the class, its
    methods, or M13's `_compute_scope_map` (§4.3.4.1) / M12's `_derive_stage65_sidecars`
    (§4.3.3), and do NOT touch `execute()`** — the sole `execute()` owner is M18
    (§4.3.4.5), which CALLS this method with the scope map M13 produced. **The former
    `execute()`-wiring block moved to M18.** Build:
    **`_slice_to_excerpts(self, scope_map, contract_text) -> Dict[int, str]`** —
    **Scoped-excerpt guarantee:** the returned excerpt is a SCOPED slice — out-of-scope
    sections are **physically absent**, so section-scope is enforced by *construction*
    (not by instruction) before `execute()` ever injects it into `_generate_milestone`.
    (a) **Fence-aware heading slicing** (canonical **bare-number** regex
    `^(#{2,4})\s+(\d+(?:\.\d+)*)`; a `#` inside a fence is NOT a heading; `§` in
    coverage tokens is stripped before matching — headings carry no `§`). A section id that
    appears on two headings contributes BOTH runs — the index holds a list per id; REQUIRED
    test: two `## 1` headings both reach the excerpt (amendment #254 — cde-42-9 M14).
    Fence-awareness comes from **M13's module-level `_mask_code` (§4.3.4.1)**:
    `_slice_to_excerpts` calls the real function over the contract and its tests do not
    mock it, so a `#` inside code is never counted; do NOT re-implement it, define a
    second `_mask_code` or invent a parallel fence-scanner here. Also: parent
    **intro-span preservation** (keeps §7.2 / the Operator Gate out of agent context).
    (b) **Slicing-side fail-loud (`RuntimeError`):** any scope-map token resolving
    to NO contract heading (e.g. `§4.99`) — MUST NOT be warn-and-continue. A token that is
    empty after normalising (`""`, `" "`, the bare `§` of `§4.1–§`) is unresolvable too and
    raises; do NOT skip it. REQUIRED test: the raise parametrized over `["4.99"]`, `[" "]`,
    `[""]` and `["1", "§"]`.
    **Seam pin (to M18 — keep signature EXACTLY):** the thin `execute()` calls
    `excerpts = self._slice_to_excerpts(scope_map, contract_text)` and passes each
    entry's excerpt as `contract_excerpt` into `_generate_milestone` (**value seam,
    type-1** into M18's gather); `contract_excerpt == ""` when Stage 6.5 is inactive.
    **Amendment #142 — do NOT stub (inspection-only — no test asserts absence; amendment #244 — cde-42-7 AR Mode-1 F-2):** M14 MUST NOT declare `execute()`,
    `_compute_scope_map`, or any generation/finalization
    method; M18's `execute()` tests **MOCK** `_slice_to_excerpts`, except the offset-golden
    test, which runs it real.
    *Must-carry (amendment #250 — cde-42-8 AR Mode-1 F-6):* `_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)` — the parent's, flag included (cde-42-8's plan dropped `re.MULTILINE`, which leaves M18's coverage sweep seeing one heading). REQUIRED test: `.pattern` equals that literal and the flags include `re.MULTILINE`. Any "no stubs of `execute()` / `_finalize_plan`" line in this milestone is marked inspection-only: no test asserts absence.
    *Must-carry (amendment #244):* an unnumbered heading (`## Appendix`) is not a span boundary — REQUIRED test named after the parent's `test_an_unnumbered_heading_is_not_a_span_boundary`.
    *Must-carry (amendment #572):* the slice half of M13's masked-golden case (1). REQUIRED property (name not prescribed): `_slice_to_excerpts({1: ["4.3"]}, contract)` over a contract that holds a `4.3` heading and no `4.2` heading does not raise, and its excerpt for key `1` holds the `4.3` heading.
     *Must-carry (amendment #257):* the `Stage 6.5: sliced %d scoped contract excerpt(s) from a %d-heading contract.` INFO line is logged on EVERY call — an empty scope map logs `sliced 0`; do NOT return early before it. REQUIRED test: `test_an_empty_scope_map_still_logs_the_slice_count`. The heading count is every matched heading, a repeated id counted each time: REQUIRED value (name not prescribed, amendment #593), slicing `1` over `"## 1 A\n## 1 B\n## 2 C\n"` logs `from a 3-heading contract.`
    Unit tests per §4.3.4.2 (call `_slice_to_excerpts` **DIRECTLY**) — **per-milestone section
    isolation** (disjoint coverage maps → each `contract_excerpt` holds its own section
    marker and NOT the other's; "the test that would have caught the cde-40-1 defect"),
    the slicing fail-loud (unresolvable token raises), and no-coverage-map backward compat (`contract_excerpt == ""`).
    *(The coverage-completeness warning test is now M18's, §4.3.4.5.)*
    **Budget:** ~200 lines, ~200s.

    *Must-carry (amendment #258):* both slice-count tests use an EIGHT-heading contract: `test_an_empty_scope_map_still_logs_the_slice_count` logs `… sliced 0 scoped contract excerpt(s) from a 8-heading contract.` and `test_logs_slice_summary` (`{1: ["1"], 2: ["2"], 3: []}`) logs `sliced 3 …` — a zero-heading fixture cannot tell the early return from the count. `_normalize_section_id` is M10's: import it, never redeclare it.
    *Must-carry (amendment #307):* REQUIRED test, the parent's by name: `test_ancestor_intro_included_without_unlisted_siblings` — a listed section three levels deep carries the intro of EVERY unlisted ancestor (`4`, `4.3` and `4.3.4` for a listed `4.3.4.2`) and no unlisted sibling, with all three ancestor levels present in the fixture (§4.3.4.2). The `4.3.4` intro holds an unnumbered `### Notes` with its own body line before the first numbered child, and the test asserts the WHOLE excerpt by equality, so an intro that stops at the `### Notes` fails it; a membership assert cannot see that. The fixture's headings stay within `_CONTRACT_HEADING_RE`'s levels 2–4: the leaf and its siblings are `#### 4.3.4.1` / `#### 4.3.4.2`, since a section id's depth is not its heading's level.
    *Must-carry:* a same-level child ends a span. REQUIRED value (name not prescribed): listing `4.3.4` over `"#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"` gives the excerpt `"#### 4.3.4 A\na"`, without `4.3.4.1`.
    *Must-carry (amendment #560):* two REQUIRED values (names not prescribed): a chunk loses only the newlines at its ends, so listing `1` over `"## 1 A\n    indented line\n\n\n## 2 B\nb\n"` gives exactly `"## 1 A\n    indented line"`; and overlapping spans merge to the LARGER end, so listing `["4.3", "4.3.4.2"]` over `"## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl\n## 7 G\ng\n"` gives the one chunk `"## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl"`.

15. **M15 - `_finalize_plan`: Plan Finalization Method (Covers Contract §4.3.4.3).**
    Build the finalization METHOD `_finalize_plan(self, plan_entries, plan_text,
    project_context, directive_path) -> int` (returns `starting_number`) — **additive;
    do NOT re-author the class, its methods, the scoping method (§4.3.4.1), the slicing
    method (§4.3.4.2), the derivation method (§4.3.3), or `execute()` (§4.3.4.5, which
    CALLS this).** It consumes the `plan_entries` the thin `execute()` parsed via
    `_parse_plan()`, finalizes the planning phase before Phase-2 generation, and returns
    a BARE `int` (`starting_number`) — the defensive renumbering is applied IN PLACE to
    `plan_entries`; it does NOT return a tuple (`@incident: cde-41-3 build-review
    declared-drift M15`). Build:
    (a) **Empty-plan guard (CRITICAL):** zero entries → `RuntimeError` naming the raw
    `plan_text` head.
    (b) **Defensive renumbering — APPLIED, not just computed:** `starting_number =
    max(existing_nums) + 1` when prior `MILESTONE_{N}.md` files exist (else `1`) — NOT
    `count + 1`, which gap-collides on `{1,2,4}`. The `i`-th entry's number becomes
    `starting_number + i`, **REPLACING** the golden's literal bullet number as the
    SINGLE source of truth for BOTH filename and heading (cde-40-6 shipped it
    computed-but-dead).
    (c) **Plan-file naming + content:** write to `MILESTONE_PLAN_{Path(directive_path).stem}.md`
    (directive-stem-indexed, NOT the legacy `M{start}_M{end}` form); the file MUST hold
    the ORIGINAL un-renumbered `plan_text` (amendment #3). The plan-file test passes the
    front-door path `path/to/SD_03a_Planning_Engine.md` and expects
    `MILESTONE_PLAN_SD_03a_Planning_Engine.md` (amendment #259).
    **Seam pin (to M18 — keep signature EXACTLY):** `_finalize_plan(...) -> int` returns a
    BARE `int` (`starting_number`) to the thin `execute()`, which does a SINGLE assignment
    `starting_number = self._finalize_plan(...)` — **do NOT return a 2-tuple or have M18
    unpack one** (declared-drift M15: a `-> int` annotation with a 2-tuple-unpacking M18
    crashes on the unpack; parent ground truth = bare int + positional gen). The renumbered
    entries reach M18's gather via the in-place-mutated `plan_entries` (**value seam,
    type-1**); Phase-2 reads title/description from the entries and computes each number as
    `starting_number + index`. M18's `execute()` tests **MOCK** `_finalize_plan` (amendment
    #142 — NOT a stub; ships complete here), except the offset-golden test, which runs it real.
    Unit tests per §4.3.4.3 (call `_finalize_plan` **DIRECTLY**) — the empty-plan guard,
    the **`.ai/milestones/` scan** that builds `existing_nums` (canonical LSE→Foreman
    output dir; feeds `max+1`), defensive renumbering (the `{1,2,4}→5` gap case), and
    plan-file naming/content.
    **Budget:** ~150 lines, ~150s.
    *Must-carry (amendment #257):* the `existing_nums` scan matches names only — no `is_file()` filter, so a directory named `MILESTONE_7.md` still moves the window to 8. REQUIRED test: `test_a_directory_named_like_a_milestone_still_moves_the_window`.
    *Must-carry:* the `existing_nums` scan keeps only names matching the C-012 literal `^MILESTONE_(\d+)\.md$` and reads the number from group 1. REQUIRED test, specified by the PROPERTY it asserts: beside `MILESTONE_1.md`, the near-misses `MILESTONE_3_old.md`, `MILESTONE_3x.md` and `MILESTONE_3.md.bak` leave `starting_number` at 2.
    *Must-carry (amendment #307):* REQUIRED test, the parent's by name: `TestLSEAgent_finalize_plan::test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window` — a dangling `MILESTONE_7.md` symlink counts when choosing the starting number (§4.3.4.3: match on the name only).
    *Must-carry (amendment #560):* three REQUIRED tests (names not prescribed): the number is the whole digit run (`MILESTONE_42.md` matches with group 1 `42`; `MILESTONE_12.md` beside `MILESTONE_1.md` makes `starting_number` 13); a real milestone beside its own near-miss still counts (`MILESTONE_1.md`, `MILESTONE_3_old.md` and `MILESTONE_3.md` make it 4); and only `<project_context>/.ai/milestones/` is scanned (the decoys `<project_context>/.ai/MILESTONE_9.md` and `<project_context>/milestones/MILESTONE_9.md`, with an empty canonical directory, make it 1). And `_finalize_plan` makes no LLM call. REQUIRED property (name not prescribed): after it returns, the client's `generate` was never called.

16. **M16 - Reliable-Generation Primitive `_generate_with_retry` (Covers Contract §4.3.4.4).**
    Build the SELF-CONTAINED reliable-generation primitive — **additive; do NOT re-author
    the class, its methods, the scoping methods (§4.3.4.1), the slicing/wiring half
    (§4.3.4.2), or `execute()`.** §4.3.4.4 owns `_generate_with_retry(self, prompt,
    milestone_num) -> str`: the LLM call loop + ALL per-generation guards, returning
    the validated `content`. It does NOT render prompts (M11's `_render_milestone_prompt`)
    or write files (M18's gather). Build ALL of:
    (0) **Response text:** `result = await self._llm.generate(*prompt)`, then exactly
    `content = strip_markdown_fences(result.text)`, importing `strip_markdown_fences` from
    `app.core.utils` (SD-01 §4.9); `app.core.llm_factory` neither defines nor re-exports it.
    `result` is SD-01's `LLMResult`, whose
    `.text` is already one `str`; do NOT add a coercion step.
    (a) **Structural completeness guard (8a):** before returning content, raise
    `RuntimeError` (naming the milestone + every problem) if it lacks an **Acceptance
    Criteria** section, lacks a **Verification** section, its last non-empty line
    ends mid-line (a legitimate trailing table row MUST pass), or **its whole non-empty
    body is ONE line** (a container `repr` passes the other three by construction);
    the message names the
    remedy — re-roll; if it truncates again the section is over-capacity and must be split.
    (b) **`finish_reason=MAX_TOKENS` truncation detector (8a-bis, amendment #146):**
    a METHOD `self._raise_if_output_budget_exhausted(milestone_num, result)` (NOT a
    module-function; no "or helper on the agent" hedge — N-2) — run **BEFORE** the
    8a heuristic inside the retry loop (REQUIRED, by value, amendment #449: a `MAX_TOKENS`
    response whose content is ALSO structurally incomplete, e.g. `cut off`, raises `_NoRetryError`
    with ONE `generate` call; complete content cannot tell the check order); no-op unless `finish_reason` upper-cased is
    `MAX_TOKENS`/`LENGTH`; on a hit raise **`_NoRetryError`** (see (c)) naming, VERBATIM
    (no "or equivalent" hedge — N-2), the `{out} output tokens = {reasoning}
    reasoning + {content} content, against max_output_tokens={_MAX_OUTPUT_TOKENS}` split. It reads
    `result.finish_reason`, `result.output_tokens` and `result.reasoning_tokens` directly (no
    `getattr`, no `or 0`: the client counts a missing field as `0`); REQUIRED test: a `MAX_TOKENS`
    result with both counts `0` raises `_NoRetryError` naming
    `0 output tokens = 0 reasoning + 0 content`.
    (c) **Retry — fail-fast on the ceiling (8b, retry half):**
    `_MILESTONE_GEN_ATTEMPTS = 3`; detector (b) MUST raise **`_NoRetryError(RuntimeError)`**
    that the loop EXCLUDES (`except _NoRetryError: raise` before the retry `except`) — retry
    ONLY the `finish_reason=STOP` short-document flake and a transport failure (`httpx.TransportError`, `ConnectionError`, `TimeoutError`; amendment #278), NEVER the MAX_TOKENS/LENGTH ceiling
    nor any other exception, each retry logged. REQUIRED (amendment #278, tightened by #279): parametrized over `httpx.RemoteProtocolError`, `httpx.ReadTimeout`, `httpx.ConnectError`, `ConnectionError` and `TimeoutError`, a transport error on attempt 1, then a valid response, returns it (two `generate` calls, one warning); `httpx.RemoteProtocolError("Server disconnected without sending a response.")` on all three attempts raises `Last error: <its message>` after three warnings; a `KeyError` propagates with `generate` called once; a transport error followed by a `finish_reason=MAX_TOKENS` response still raises `_NoRetryError` (two `generate` calls: the transport retry does not reopen the ceiling). *(Run-level atomic cleanup + count check is
    M18's, not here.)*
    **Pinned Interface (type-2 pinned call seam):** takes `prompt`, the `(system, human_content)` pair (from M11's
    `_render_milestone_prompt`), returns validated `content`; M18's composer MOCKS this.
    Unit tests per §4.3.4.4 (call `_generate_with_retry` **DIRECTLY**, mocking
    `self._llm.generate`) — the `finish_reason=MAX_TOKENS` detector (asserts
    `pytest.raises(_NoRetryError)` — NOT `RuntimeError`, which is subclass-blind, N-2 —
    **with `generate` called exactly once — not retried**, no-op on STOP), the
    structural-completeness guard (all FOUR conditions incl. the legitimate-trailing-
    table-row negation and the one-line-`repr` rejection), and STOP-flake retry-to-3 recovery.
    **Budget:** ~200 lines, ~200s.
    *Must-carry (amendment #250 — cde-42-8 AR Mode-1 F-9 / Mode-2 B-3):* inside each attempt the order is the parent's — `generate` → `content = strip_markdown_fences(result.text)` → `_raise_if_output_budget_exhausted` → `_raise_if_milestone_incomplete`. STRIP FIRST: a failure in the fence strip is an ordinary retried attempt, even on a `MAX_TOKENS` result. REQUIRED test, specified by the PROPERTY it asserts (name not prescribed): attempt 1 is a `MAX_TOKENS` result whose fence strip raises `ValueError` (the test patches `strip_markdown_fences` for that text only), attempt 2 is a `STOP` result with valid text, the budget guard is NOT patched, and the result is attempt 2's text after exactly 2 calls.
    *Must-carry (amendment #235):* every failed attempt logs `Milestone %d generation attempt %d of %d failed: %s` (the word `of`); after the last attempt raise `Milestone {n} generation failed on all 3 attempts. Last error: {last_error}` — never a message naming truncation as the cause. Every fixture a test expects to PASS the guard ends its last non-empty line in a `_COMPLETE_LINE_ENDINGS` character. REQUIRED tests `test_terminal_failure_and_warning_arithmetic`, `test_general_runtime_error_is_preserved`: `attempt 1 of 3 failed:` in `caplog`; exhaustion message carries the remedy text; three provider `RuntimeError("boom")` → `Last error: boom`.
    *Must-carry (amendment #241):* the two raise literals are the parent's, whole — `Milestone {n} generation exhausted the output budget (finish_reason={fr}): {split}` and `Milestone {n} generation is structurally incomplete ({problems}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}.` with the four pinned problem labels. REQUIRED tests, equality for both, each specified by the PROPERTY it asserts (names not prescribed; amendment #432): a milestone text holding `Acceptance Criteria` but no `Verification` raises a `RuntimeError` whose `str()` EQUALS `Milestone 14 generation is structurally incomplete (no 'Verification' section). Remedy: {_MILESTONE_TRUNCATION_REMEDY}.` rendered for milestone 14; and a `MAX_TOKENS` response raises `_NoRetryError` whose `str()` EQUALS the whole output-budget literal rendered with its split.
    *Must-carry (amendment #307):* REQUIRED test, the parent's by name: `TestGenerateWithRetry::test_no_retry_error_is_a_module_level_runtime_error` — `_NoRetryError` is defined at module scope and is a `RuntimeError` subclass (§4.3.4.4).
    *Must-carry (amendment #560):* the 8a equality test spells the remedy `re-roll; if it truncates again the section is over-capacity and must be split` itself, never through `_MILESTONE_TRUNCATION_REMEDY`, and that constant EQUALS it. REQUIRED values (names not prescribed): `_raise_if_milestone_incomplete(4, "cut off")` raises `RuntimeError` whose message EQUALS `Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' section; no 'Verification' section; last line ends mid-line: 'cut off'; entire body is a single line (a container repr?)). Remedy: re-roll; if it truncates again the section is over-capacity and must be split.`; a valid milestone whose last line is the table row `| a.py | engi` raises naming `last line ends mid-line`, a line that starts with `|` not being exempt; and a successful `_generate_with_retry`, run with the working directory set to an empty temporary directory, leaves it empty.
    *Must-carry (amendment #574):* four REQUIRED values for `_raise_if_milestone_incomplete` (names not prescribed): (1) the section checks are exact-case: for `"# T\nacceptance criteria\nverification.\n"` the message EQUALS `Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' section; no 'Verification' section). Remedy: re-roll; if it truncates again the section is over-capacity and must be split.`; (2) the two-line `"Acceptance Criteria\nVerification.\n"` does not raise; (3) for `""` and for `"  \n\t\n"` the message EQUALS `Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' section; no 'Verification' section; last line ends mid-line: ''). Remedy: re-roll; if it truncates again the section is over-capacity and must be split.`, with no single-line label; (4) with `tail = "x" * 70 + " and then"`, the message for `f"Acceptance Criteria\nVerification\n{tail}  \n\n"` holds `f"last line ends mid-line: {tail[-60:]!r}"`.
    *Must-carry (amendment #567):* `_raise_if_output_budget_exhausted` returns before upper-casing when `finish_reason` is `None`; otherwise it binds `finish_reason = result.finish_reason.upper()`, and that upper-cased value is the one it tests and the one the message prints. REQUIRED value (amendment #605; name not prescribed): a result with `finish_reason="max_tokens"` raises `_NoRetryError` whose message holds `(finish_reason=MAX_TOKENS)`. REQUIRED value (name not prescribed): a result with `finish_reason=None`, `output_tokens=1` and `reasoning_tokens=0` makes `_raise_if_output_budget_exhausted(12, result)` return `None`.

17. **M17 - Run-Level Warning Sweeps + the Carried Text (Covers Contract §4.3.4.6 + §4.3.4.7).**
    Build the three warning sweeps that `execute()` will call, and the window projection they
    read — **additive; do NOT declare or touch `execute()`** (it is M18's, §4.3.4.5;
    inspection-only — no test asserts absence). Each sweep only reads and logs: it never edits,
    regenerates or removes a milestone file, and never raises. Test each one directly on files
    written under `tmp_path`; the tests that drive a warning through `execute()` are M18's.
    Use `_strip_produces_tags` (M11) and `_GOLDEN_BULLET_RE` (M13) as declared; do NOT
    re-implement them. Build ALL of:
    (a) `_run_milestone_paths(self, plan_entries, starting_number, project_context) -> List[Path]`,
    the ONE window projection (§4.3.4.6), unresolved; the sweeps read each of its paths that exists.
    (b) The strip-survival sweep (step 6c): `_REGEX_LITERAL_RE`, `_strip_casualties`, `_CODE_SPAN_RE`, `_span_casualties`, `_warn_strip_casualties`.
    (c) The absence detectors (step 9a): R1–R4, the guard, `_scan_absence_prescriptions`,
    `_scan_placeholder_pins`, `_scan_scoped_absences`, `_warn_absence_prescriptions`.
    (d) *(Retired by amendment #584: step 9b's must-carry check. Build nothing here.)*
    (e) The carried text (§4.3.4.7, steps 6d and 9c): the ten constants, `_synthesized_part`,
    `_golden_bullets`, `_contract_section`, `_contract_group`, `_parse_carry_items`, `_carry_items`,
    `_resolve_carry_ref`, `_carry_resolutions`, `_carry_appendices` and `_append_carries`. Use `_mask_code`,
    `_CONTRACT_HEADING_RE` and `_RANGE_DASH_RE` as declared. `_append_carries` is the one writer
    here; the sweeps read each file through `_synthesized_part`.
    (f) The carried-citation check (step 9d, amendments #530, #603): `_CARRY_CLAIM_RE`,
    `_CITED_SECTION_RE`, `_COVERS_HEADER_RE`, `_CONTRACT_CITE_RE`,
    `_CARRY_VALUE_REF_RE`, `_EXACT_VALUE_RE`, `_VALUE_FOLLOWS_RE`, `_VALUE_LEAD_RE`,
    `_SENTENCE_BREAK_RE`, `_LIST_ITEM_RE`, `_HANDOFF_ITEM_RE`, `_HANDOFF_REF_ITEM_RE`,
    `_HANDOFF_LIST_RE`, `_HANDOFF_LIST_WINDOW`, `_HANDOFF_VALUE_RE`, `_read_whole_for_sweep`,
    `_introduces_value`, `_value_follows`, `_citation_group`, `_false_carried_citations`,
    `_warn_false_carried_citations`.
    (g) The negated-phrase check (step 9e, amendment #586): `_NEGATION_MARK_RE`, `_PHRASE_END_RE`,
    `_NEGATED_BEFORE_RE`, `_NEGATED_PHRASE_WORDS`, `_negated_phrases`, `_phrase_re`,
    `_unnegated_lines`, `_unnegated_phrases`, `_warn_negated_phrases`.
    (h) The signature check (step 9f, amendment #587): `_SIGNATURE_NAME_RE`, `_ARROW_RE`,
    `_UNION_BAR_RE`, `_SIGNATURE_SPAN`, `_TYPING_ALIASES`, `_BUILTIN_TYPES`, `_close_paren`,
    `_return_type`, `_signatures`, `_split_top`, `_type_origins`, `_contradicted_signatures`,
    `_warn_contradicted_signatures`.
    **Budget:** ~460 lines, ~380s.
    *Must-carry (amendment #250 — cde-42-8 AR Mode-1 F-1; owner and literals by amendment #252 — cde-42-9 AR Mode-1 F-1/F-2):* M17 AUTHORS the strip-survival sweep: module-level `_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")` and `_strip_casualties(text) -> List[str]` (`[]` without a tag; else every `_REGEX_LITERAL_RE` match absent from `_strip_produces_tags(text)`), and the method `_warn_strip_casualties(plan_text, contract_text)` that step 6c calls after the coverage sweep — WARNING only, once per distinct literal. REQUIRED tests, the parent's by name: `test_strip_casualties_names_a_regex_literal_the_strip_would_cut`, `test_a_real_tag_after_a_literal_is_not_a_casualty`, `test_the_split_literal_compiles_to_the_parents_pattern`, `test_each_strip_casualty_is_warned_once`. Do NOT write the shipped-sidecar test (`/app/.ai/_directives` exists only in the parent).
    *Must-carry (amendment #466):* M17 also AUTHORS the code-span check: module-level `` _CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)") `` and `_span_casualties(text) -> List[str]` (`[]` without the marker; else each line holding the marker, `.strip()`ped, once, when some `_CODE_SPAN_RE` match on it is not itself a whole tag and its content holds one). A single-backtick span that is exactly a tag is a declaration, never a casualty. `_warn_strip_casualties(plan_text, contract_text)` walks both texts and, after each text's literal warnings, logs each distinct span-casualty line once: `The @produces strip alters a code span before the planner sees it (keep the tag outside the span, or split the marker into two adjacent literals): %s`. REQUIRED tests, by property (names not prescribed; build the tag marker by concatenation): (1) a tag wrapped in a longer backtick span is a casualty, named by its stripped line, while single-backtick tag declarations, at a line's end and in parentheses, are not; (2) a span holding words beside a tag is a casualty; (3) a line with two altered spans is named once; (4) the marker with no tag after it, and a line without the marker, are not casualties; (5) a casualty line present in both texts is warned once, asserted by its full rendered message. Do NOT write the shipped-sidecar test for it either.
    *Must-carry (amendment #246 — the no-stub detector):* `_warn_absence_prescriptions(plan_entries, starting_number, project_context)` logs a WARNING per flagged line, never a raise, built on `_scan_absence_prescriptions`, `_scan_placeholder_pins` and the FOUR regexes §4.3.4.6 step 9a quotes — copy them; do NOT write your own (cde-42-8 did, and its R1 missed all three real absence ACs). REQUIRED tests, the parent's by name (amendment #250 — cde-42-8 AR Mode-1 F-3 / Mode-2 B-1): `test_absence_prescriptions_are_flagged`, `test_guarded_or_ordinary_prohibitions_are_not_flagged`, `test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged`, `test_prescribing_a_placeholder_is_not_a_pin`, and `test_no_stub_clause_flags_the_first_line_only_without_a_guard` (two unguarded no-stub lines → exactly ONE hit, the first; amendment #260). The helpers are `_scan_absence_prescriptions(text) -> List[str]`, `_scan_placeholder_pins(text) -> List[str]` and `_scan_scoped_absences(text) -> List[str]`, by those names. `_scan_absence_prescriptions` returns every R1 line without the guard, THEN — only when the guard appears NOWHERE in the whole text — the FIRST R2 line, and stops (amendment #266): one guarded line anywhere suppresses R2 for the file.
    *Must-carry (amendment #256):* step 9a gains R3's guard and R4 — the literals, helpers and warning lines are §4.3.4.6 step 9a's, copied. REQUIRED tests, the parent's by name: `test_the_permanent_no_placeholder_scan_is_not_a_pin`, `test_a_scoped_absence_phrased_as_a_verification_is_flagged`, `test_a_scoped_absence_already_verified_behaviourally_is_not_flagged`.
    *Must-carry (amendment #258):* R3's guard also matches `no_placeholder`; the absence guard accepts "verified by review inspection". REQUIRED tests, the parent's by name: `test_an_absence_verified_by_review_inspection_is_guarded`; and one specified by the PROPERTY it asserts (name not prescribed; amendment #432): a line that cites, in backticks, the test named test_no_placeholder_function_bodies and says it asserts none raises NotImplementedError is not a pin — `_scan_placeholder_pins` returns `[]` for it.
    *Must-carry (amendment #283):* each of the three step-9a warnings (absence, placeholder, scoped absence) is asserted by its FULL rendered message, the parenthesised reason included, not by its opening words.
    *Must-carry:* `_scan_absence_prescriptions` APPENDS the first R2 line to the R1 hits, never in place of them, and only when the guard matches nowhere in the whole text. REQUIRED test, specified by the PROPERTY it asserts: an unguarded text holding one R1 line and, later, one R2 line returns both lines, the R1 line first. R2 matches a WHOLE backticked name only: its literal ends `` ?`") `` — the backtick before the quote is part of the pattern. REQUIRED test, specified by the PROPERTY it asserts: a prohibition on declaring `` `_finalize_plan` `` is an R2 hit, and one naming `` `execute_command_in_container` `` or `` `_finalize_plan(self, plan_entries)` `` is not.
    *Must-carry (amendments #431, #584):* `_golden_bullets` (item (e)) opens a bullet only on an UNINDENTED `_GOLDEN_BULLET_RE` line, and runs it over EVERY following line, indented or not, until the next opening or a raw line starting `#` or `**[`. Do NOT skip indented lines: every shipped golden indents its bullet bodies. REQUIRED values (names not prescribed; the exact inputs are §4.3.4.7 function 2's): `_golden_bullets("1. One\n   continues\n") == {1: "1. One\n   continues"}`; `_golden_bullets("1. One\n  2. nested\n") == {1: "1. One\n  2. nested"}`, an indented numbered line opening no bullet; `_golden_bullets("1. One\n**[G]** g\n") == {1: "1. One"}`, the `**[` line arriving while bullet 1 is open, with no heading before it; and `_golden_bullets("") == {}`.
    *Must-carry (§4.3.4.6):* the 9a sweep reads each existing path through one guarded read (9d through its whole-file twin, `_read_whole_for_sweep`, the same guard) that catches `OSError` and `ValueError`, logs `Could not read %s for the warning sweep: %s`, and skips to the next path; a sweep never raises. REQUIRED tests, by property, one per sweep: a four-file window whose first file is not valid UTF-8, whose second is a directory and whose fourth does not exist logs that line for the first two, nothing for the fourth, and still reports the third file. A missing or unreadable file is skipped.
    *Must-carry (amendment #530):* step 9d, the carried-citation check, §4.3.4.6's constants, rule and warning copied. `_warn_false_carried_citations(plan_entries, starting_number, project_context)` reads each existing path WHOLE through `_read_whole_for_sweep` (`_read_for_sweep`'s guard, the carried section kept), and logs `Milestone %d cites the carried section for text it does not hold (the coding agent never sees it): line %d: %s` per line `_false_carried_citations` returns. A line is flagged when it claims the carried section (`_CARRY_CLAIM_RE`, the synthesized part read through M13's `_mask_code`, so fenced blocks and code spans are masked) and cites a section the carried text does not hold; when it cites a section WITH a group that is not held, claim or not; or when it hands a value off to the contract (`_CONTRACT_CITE_RE`: a verb with `in`, `from`, `per`, or `the` and a noun with `in`, an optional coordination such as `the carried golden bullet and`, or up to four words such as `the carried`, before `Contract §N`), a word naming a value (`_HANDOFF_VALUE_RE`) stands in the match or in the `_HANDOFF_LIST_WINDOW` characters before it, and no `_CARRIED_FROM_PREFIX` block of that section or an ancestor holds it, a mention not counting, unless its value follows the match; a hand-off naming no value is never flagged (amendment #603: `All required property tests from Contract §7.1` points to a list); a match that begins with `from` or `per` inside a parenthesis the line opened before it and has not closed is provenance and never flagged; a block carries numbered items only, so it holds a hand-off only when the line names an item it carries (`_HANDOFF_ITEM_RE` anywhere on the line, or `_HANDOFF_REF_ITEM_RE` at the match's end: `§4.1 (2)`, `§7.1 [Group] 3`, `§4.4 Test 1`; the block's items parsed by `_parse_carry_items`, a list that does not parse carrying none and never raising) or the `_HANDOFF_LIST_WINDOW` = 40 characters before the match name the list (`_HANDOFF_LIST_RE`, acceptance criteria included); or when it claims the carried section (`the carried log-line register` is a claim) and names a value by kind (`_CARRY_VALUE_REF_RE`, `warning line` a kind too) whose value does not follow the match, whether or not it cites a section; or when, claim or not, it promises an exact value (`_EXACT_VALUE_RE`: `with` an exact wording, message, text or string) whose value does not follow the match, up to two words (`_VALUE_LEAD_RE`) allowed before the value. No other claim is flagged: amendment #603 retired the prescriptive-phrase rule, which compared a claim's code spans with the carried text. `_value_follows(lines, index, masked, end, lead_words=False)` decides whether a value follows a match, `masked` the line read through `_mask_code`, `lead_words` set for the exact-value promise alone: when `_VALUE_FOLLOWS_RE` matches at its end (a code span directly after, an optional `:` or `(` and one word with a colon allowed between, as in `(fields: ` then a span), or, with `lead_words`, at the end of the `_VALUE_LEAD_RE` match there (`with the exact message template ` then a span gives its value; `with the exact message template, then returns ` then a span does not), or when `_introduces_value(lines, index, masked, end)` finds that the masked line after `end`, right-stripped, ends with a colon and holds no `_SENTENCE_BREAK_RE` match, and that the next non-blank line is indented deeper than the line, a `_FENCE_RE` line, or a list item (`_LIST_ITEM_RE`) while the line itself is not one; words may stand before the colon (`exactly as defined in Contract §4.2 and M2:`), but a sentence break (`. ` or `; `) ends the clause, and a colon after it introduces nothing. The literals, by value: `_HANDOFF_ITEM_RE = re.compile(r"(?i)\b(?:REQUIRED|cases?|items?)\s+\(?(\d+)\)?")` (amendment #552); and (amendment #569) `_CARRY_CLAIM_RE = re.compile(r"(?i)\bcarried section\b|\bcarried\s+§|\bas carried\b|\bcarried from the directive\b|\bcarried\s+log[- ]line\s+register\b")`; `` _VALUE_FOLLOWS_RE = re.compile(r"\s*[:(]?\s*(?:\w+:\s*)?`") ``; `_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.|\(\d+\))[ \t]")`; `_HANDOFF_REF_ITEM_RE = re.compile(r"(?i)[ \t]*(?:\[[^\]\n]+\][ \t]*)?(?:(?:tests?|items?|cases?)[ \t]+)?\(?(\d+)\)?")`; `_HANDOFF_LIST_RE = re.compile(r"(?i)\b(?:tests?|propert(?:y|ies)|behaviou?rs?|REQUIRED|cases?|criteri(?:on|a))\b")`; and (amendment #603) `_CONTRACT_CITE_RE = re.compile(r"(?i)\b(?:(?:prescribed|specified|cited|defined|given|listed|stated|pinned|quoted|written)\s+in|from|per|the\s+(?:exact\s+)?(?:literal|text|values?|list|register|string)\s+in)\s+(?:[^\n.;:§]{1,60}?\s(?:and|or)\s+|(?:[\w'-]+\s+){1,4}?)?Contract\s+§(\d+(?:\.\d+)*)")`; `_CARRY_VALUE_REF_RE = re.compile(r"(?i)\b(?:literal|regex(?:es)?|pattern|warning|log[- ]line|message|string)s?(?:\s+lines?)?\s+(?:(?:prescribed|specified|stated|given|listed|quoted|written|defined)\s+)?(?:in|from)\s+the\s+(?:(?:log[- ]line\s+register\s+in\s+the\s+)?carried section|carried\s+log[- ]line\s+register)\b")`; `_EXACT_VALUE_RE = re.compile(r"(?i)\bwith\s+(?:the\s+)?exact\s+(?:wording|messages?|text|strings?)\b")`; `_VALUE_LEAD_RE = re.compile(r"(?:[ \t]+[\w-]+){0,2}")`; `_SENTENCE_BREAK_RE = re.compile(r"[.;](?=\s)")`; `_HANDOFF_VALUE_RE = re.compile(r"(?i)\b(?:exact(?:ly)?|byte[- ]for[- ]byte|verbatim|literal|template|format\w*|message|wording|string|text|signature|DDL|commands?|actions?)\b")`. The carried text holds each `_CARRIED_FROM_PREFIX` block and each citation in it outside the bullet's `(Covers Contract …)` header; a group-less block of a section holds its groups, and a bare citation `§N` outside a block's heading holds none of them. REQUIRED values (names not prescribed): A block's heading that names no items is not a block: `as carried §4.3 [G]` is flagged over a carried text whose only §4.3 is the line `*From the contract: §4.3*`. A citation in backticks in the carried text counts: `as carried §4.3` is not flagged over ``text `§4.3` here`` (amendment #593). `_open_fence_line(synthesized) -> int | None` gives the line of the last `_FENCE_RE` line when the synthesized part holds an odd number of them, else `None`; when it gives a number, `Milestone %d has an unterminated code fence at line %d: the carried-citation check reads nothing after it` is logged once for that file, besides the per-line warnings, and the return map is unchanged. Twenty-one REQUIRED tests, each specified by the PROPERTY it asserts and NOT by a test name (amendments #531, #547, #552, #557, #560, #569, #603; (10) is M18's; (11) and (16) are retired): (1) a claim citing a held and an unheld section is flagged, with its line number, and a claim citing only held blocks is not; (2) a section named only in the bullet's Covers header is not held, and one the bullet's own text cites is; (3) a group citation is held by its block, with backticks removed, whitespace collapsed and case folded in the group (``§4.3 [`tier   1`]`` is held by a `*From the contract: §4.3 [Tier 1] 1*` block, `§4.3 [Tier1]` is not; amendment #593), or by a group-less block of its section, and not by a block of another group nor by a bare citation: `see §4.3 [Tier 1].` is flagged over carried text whose only §4.3 is a bare `§4.3` in a sentence, and not over carried text holding a `*From the contract: §4.3 (1)*` block; (4) code spans and fenced blocks are neither claims nor citations: a claim inside a span beside an unheld citation outside it is not flagged, and a claim citing an unheld section inside a closed ```` ``` ```` fence is not flagged; (5) a claim that cites no section and names no value by kind is not flagged, whatever code spans it holds: over carried text holding the spans `alpha` and `beta` only, `` Names as given in the carried section: `gamma`. ``, `The carried section mentions ` followed by a code span it lacks, and `Define the regexes specified in the carried section: `, `The carried section lists ` and `Use the name as given in the carried section: `, each followed by a code span it lacks, are none of them flagged; (6) a file with no carried section gives `[]`; (7) the warning renders in full with `starting_number + i` and the line number, and the return maps plan positions to line numbers; (8) an unreadable file logs the `Could not read` line once and is skipped; (9) `_resolve_carry_ref`'s block begins with `_CARRIED_FROM_PREFIX`, the ref and `*`; (11) *(retired by amendment #603; build nothing for it)*; (12) `matching the literal in Contract §4.3.1.` is flagged over carried text that only mentions §4.3.1 and over carried text holding a `*From the contract: §4.3 (1)*` block; `matching the literal in Contract §4.3.1, item (1).` is flagged over the mention and not over the block; neither line is flagged when a code span follows (`as specified in Contract §4.3.1: ` then a code span), and `per Contract §4.3.1` names no value and is not flagged; (13) `emit the warning from the log-line register in the carried section` and `logs the exact fallback warning from the carried section` are each flagged, while `the project-name regex in the carried section (` followed by a code span, and `the literal equality test cited in the carried section`, are not; (14) over carried text holding a `*From the contract: §4.1 1–3*` block, `Report the missing items in the exact format prescribed in Contract §4.1.` is flagged; `the exact text specified in Contract §4.1 item 2.` is not and `… item 7.` is; `Write the 3 REQUIRED tests in the exact text defined in Contract §4.1.` is not; and a list noun after the phrase (`the exact text as specified in Contract §4.1 for the tests.`) or more than 40 characters before it (`The tests are many and various and long, so: the literal from Contract §4.1.`) is flagged; over a block whose item list does not parse (`*From the contract: §4.1 one to three*`), the `item 2` line is flagged too and nothing raises; (15) over a synthesized part holding an unheld carried-section claim on line 2, a ```` ``` ```` line on line 4 that nothing closes, and an unheld claim on line 6, the per-line warning is logged for line 2 only, the unterminated-fence warning is logged in full with `starting_number + i` and `4`, and the position maps to `[2]`; with a closing fence on line 5 no unterminated-fence warning is logged; `_open_fence_line` gives `None` for a part with no fence; and with three fence lines the open fence is the LAST: `_open_fence_line("a\n```\nb\n```\nc\n```\nd\n") == 6`, never `2`; (16) *(retired by amendment #603; build nothing for it)*; (17) a code span holds a value only directly after the match: `It logs the exact fallback warning from the carried section and returns ` followed by a code span is flagged, and so is `matching the literal in Contract §4.3.1 and returns ` followed by a code span over carried text holding no `§4.3.1` block, while `as specified in Contract §4.3.1: ` followed by a code span is not; over carried text holding a `*From the contract: §4.1 1–3*` block and nothing else: (18) a hand-off naming no value is not flagged: `All required property tests from Contract §7.1 are implemented.`, `verify the properties specified in the carried golden bullet and Contract §4.3.4.1.` and `Report missing items as prescribed in Contract §4.1.` are not; `(From Contract §7.1 AC #17, #18 and Section 4 constraints)` and `(the exact text from Contract §7.1)` are not, as provenance; and `Rule (2) (see above) takes its exact text from Contract §7.1.` is, its parentheses closed before the `from`; (19) `Run the exact check from Contract §4.1 (2) across every command.`, `Literal rendering from Contract §4.1 [Any group] 3 passes.`, `It passes the exact binding assertion from Contract §4.1 Test 1.` and `Author tests of all 30 acceptance criteria verbatim from Contract §4.1.` are not flagged, and `Run the exact check from Contract §4.1 (7) across every command.` is; (20) `Emit the coverage warning from the carried log-line register.` is flagged, and the same line ending `: ` then a code span is not; (21) `` `f` raises `RuntimeError` with exact wording on missing sections. `` and `It fails with the exact message on a bad spec.` are flagged; `It fails with the exact message ` followed by a code span, `Each level returns the exact string.`, and `` - It raises `ValueError` with exact wording: `` followed by a deeper-indented line holding a code span are not; `Verify the exact wording anchors.` is not flagged, having no `with`, and `It logs it with the exact message template ` followed by a code span is not, two words standing between; `It logs it with the exact message template, then returns ` and `It logs it with the exact message in this form `, each followed by a code span, are flagged; (22) a list item ending `the exact text specified in Contract §4.3:` is not flagged when the next line is indented deeper or is a fence line, and is flagged when the next line is a list item at its own indent or when no line follows; `Carried verbatim from Contract §4.3 and §5.4:` followed by a blank line and an unindented numbered item is not flagged; `exactly as specified in Contract §4.3 (fields: ` followed by a code span is not flagged; and `Match the literal in Contract §4.3. It has four parts:` followed by a deeper-indented item is flagged; `exactly as defined in Contract §4.2 and M2:` followed by a deeper-indented item is not flagged, and `the literal in Contract §4.3; four parts:` followed by one is; over the same carried text: (23) a hand-off reads `per`, up to four words before `Contract §`, and a word naming a value within 40 characters: `as prescribed in Contract §5.` is not flagged and `the exact format prescribed in Contract §5.` is; `The format is long and has many parts, each one as prescribed in Contract §5.` is not, its value word more than 40 characters before the match; `` raises `ValueError` formatted per Contract §5. `` is flagged and `(the exact text per Contract §5)` is not; `uses the exact help string from the carried Contract §5.` is flagged and `uses the exact help string from the carried Contract §4.1 (2).` is not; (24) a value named by kind is read on a line that cites a section, and a warning line is a kind: `As carried §4.1, emit the warning from the carried section.` is flagged and the same line ending `: ` then a code span is not; `Emit the warning line from the carried log-line register.` is flagged and the same line ending `: ` then a code span is not.
    *Must-carry (amendment #464):* the carried text, §4.3.4.7's literals copied: `_CARRY_HEADING = "## Carried from the directive"`; `_CARRY_PREAMBLE` is exactly "The text below is the directive's own, copied verbatim. Where it and the specification above differ, the text below governs. Each numbered case below is a test of every clause it states; a line above that names a case by number points to it and does not restate it." (amendment #570), and a REQUIRED test reads it by value in a file `_append_carries` wrote; `_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")`; `_CARRY_REF_RE = re.compile(r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")`; `_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")`; `_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")`; `_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")`; `_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")`. A group label matches at the start of the bold lead, followed by neither a word character nor `-`, and exactly one group may match. An item runs over the blank lines and the lines indented deeper than its marker. An unresolvable reference raises `RuntimeError(f"Golden bullet {ordinal} carries an unresolvable reference {ref!r}: {exc}.")`, never an empty append. `_append_carries` writes `f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}\n\n{carried[i]}\n"`, where `content` is the file's text with trailing newlines stripped, `.rstrip("\n")` (other trailing whitespace and leading whitespace are kept), to each existing path with non-empty text, unlinks the whole window on any exception and re-raises (an unlink's `OSError` passed silently and the next path still unlinked, so the original exception is the one re-raised; amendment #559), and logs `Appended the directive's own text to %d milestone file(s) under '%s'.` when it appended. `_resolve_carry_ref` joins the requested items, each once and in the order written, by a single `\n`, and joins its three parts (the `*From the contract: {ref}*` line, the lead, the items) by a blank line. REQUIRED properties, each its own test, tested directly on the functions (names not prescribed): (a) a bullet with `*Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)` over a contract whose Executor group has a lead, items 1 to 3 and lettered sub-items under item 2 (one after a blank line) appends, byte for byte: the bullet, the `From the contract` line, the lead, items 3, 1 and 2 in that order with their sub-items, item 3 once, then the second ref's line and its two items, and no other item; (b) a section item keeps its indented continuation and stops at a following unindented paragraph, and the section's intro is not copied; (c) `_carry_appendices` raises `Golden bullet 1 carries an unresolvable reference {ref!r}: {exc}.`, `{exc}` the resolver's own message, for each of: a missing section, a missing group, an ambiguous group (`[Tier]` over `Tier 1 …` and `Tier 1b …`), a missing item, mixed styles, a backwards range, a word for a number, and a ref without `§`; (d) `[Tier 1]` copies the `Tier 1 extraction` group and nothing of `Tier 1b extraction`, and two groups led by `Executor` raise; (e) with `MILESTONE_1.md` reading `keep` and the write of the window's second file raising, once `OSError` and once `KeyboardInterrupt`, `_append_carries` re-raises, both window files are gone and `MILESTONE_1.md` still reads `keep`; (f) with three window files, the append to the third raising `KeyboardInterrupt` and the unlink of the first raising `OSError`, `_append_carries` raises `KeyboardInterrupt`, the second and third files are gone, and no WARNING is logged.
    *Must-carry:* `_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")`. `_carry_items` also returns the set of lazy items: an item whose ending line comes right after a non-blank item line and does not match `_LIST_BREAK_RE`. `_resolve_carry_ref` returns `(text, [(number, line count, lazy), …])`. `_carry_resolutions(golden_text, contract_text)` is the one resolver: it maps every bullet ordinal to its `(ref, text, items)` list, empty when the bullet routes nothing, and raises the `Golden bullet …` `RuntimeError`; `_carry_appendices` builds each appendix from it, and parses no `*Carry:*` line itself. REQUIRED property, tested directly (name not prescribed): over a section whose item `(2)` is followed directly by an unindented line and whose item `(3)` is followed by a blank line and a paragraph, `_carry_resolutions` gives `(2, 1, True)` and `(3, 1, False)`, and an item followed directly by the next marker is not lazy.
    *Must-carry:* a ref naming items a group lacks raises `ValueError` with the missing numbers joined by `, `: items 3, 8 and 9 of a group holding 1–3 → `"no item 8, 9 there"`, never `"no item [8, 9] there"`. REQUIRED value (name not prescribed).
    *Must-carry (amendment #555):* the resolvers' other `ValueError` messages, by value (`str(exc)` EQUALS the message): `_parse_carry_items` raises `"{part!r} is not an item number or range"` for a part that is not a number or range, `"{part!r} runs backwards"` for a range that runs backwards, and `"it mixes (n) and n items"` for a spec that mixes the two styles; `_resolve_carry_ref` raises `"it is not of the form §<section> [<group>] <items>"` when the ref does not parse and `"the contract has no §{section}"` when the section is missing; `_contract_group` raises `f"{count} groups led by [{label}], not one"` unless exactly one line matches. `_carry_resolutions` wraps each message unchanged as `{exc}` in its `Golden bullet …` `RuntimeError`.
    *Must-carry:* an item's line count is its text's `\n` count plus one, so a blank line inside the item counts. REQUIRED value (name not prescribed): an Executor group whose item 2 is its marker line, one lettered sub-item, a blank line and a second lettered sub-item gives `_resolve_carry_ref("§7.1 [Executor] 2", contract)` the triples `[(2, 4, False)]`; a count of non-blank lines (3) fails.
    *Must-carry:* `_contract_section` ends a section at the start of the next NUMBERED heading (`_CONTRACT_HEADING_RE`) of the same or a higher level; an unnumbered heading at any level stays inside. REQUIRED value (name not prescribed): `_contract_section("## 4 A\nx\n## Notes\ny\n## 5 B\nz\n", "4") == "x\n## Notes\ny\n"`; an end search over every heading returns `"x\n"`.
    *Must-carry (amendment #512):* `_carry_items` makes each item its lines joined by `\n`, trailing whitespace stripped; the first item with a number wins. REQUIRED value (name not prescribed): over the contract `"## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"`, `_resolve_carry_ref("§4.3 (1)", contract)` returns `("*From the contract: §4.3 (1)*\n\n(1) alpha\n    more", [(1, 2, False)])`; dropping only blank edge lines keeps the trailing spaces and tab, and fails.
    *Must-carry (amendment #542):* `_contract_group`'s group is its lead line and every following line that is blank or indented; the first unindented non-blank line ends it. `_carry_items`' depth is the smallest indent among the requested markers, and only markers at that depth open items. `_carry_appendices` joins the bullet and each resolution by a blank line. Step 9d holds a citation without a group when any block or citation names its section. Three REQUIRED values (names not prescribed; the first is amendment #558's): `_contract_group("- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n", "Executor")` raises nothing and its first two lines are `["- **Executor** two.", "  1. b"]`, since a label followed by `-` is not a match; `_contract_group("Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\nUnindented paragraph\n- **Other** x\n", "Executor") == ["- **Executor** lead line", "  (1) alpha", "  (2) beta"]`; `_carry_items("lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n", True) == (["lead", "  (1) deep one"], {2: "(2) shallow two", 3: "(3) shallow three"}, set())`.
    *Must-carry (amendment #560):* step 6c warns, per text, its regex-literal casualties before its span casualties. REQUIRED property (name not prescribed): for a plan text whose FIRST line is a span casualty and whose LATER line holds a regex-literal casualty (contract text `""`), the literal warning is logged first and the span warning second, each asserted by its full rendered message.
    *Must-carry (amendment #574):* in step 9d a `§` inside a code span is no citation. REQUIRED value (name not prescribed): the synthesized line `` `§9.9 [G]` as carried §4.1 ``, over carried text holding a `*From the contract: §4.1 1–3*` block, is not flagged.
    *Must-carry (amendment #586):* step 9e, the negated-phrase check, with §4.3.4.6's constants, functions and warning copied: `_NEGATION_MARK_RE = re.compile(r"(?:\bNOT\b|\bNEVER\b|\(not\b)[ \t]+")`; `_PHRASE_END_RE = re.compile(r"[.,;:()\[\]—–!?]|\s-\s|$")`; `_NEGATED_BEFORE_RE = re.compile(r"(?i)(?:\bnot\b|\bnever\b|\bno\b|n't\b|\bwithout\b|\brather than\b|\binstead of\b|\bnor\b)[^.;:!?]*$")`; `_NEGATED_PHRASE_WORDS = 3`. A phrase is the first three words after a mark, from a run of at least three, case-folded duplicates dropped. `_phrase_re(phrase)` escapes each word with `re.escape` and joins them by `\s+`, case-insensitive, with neither a word character nor a backtick right before or right after: `rf"(?i)(?<![\w`]){words}(?![\w`])"`. It is skipped when the carried part or the position's contract excerpt states it un-negated, and otherwise every synthesized line stating it un-negated is a hit, sorted by line. `_warn_negated_phrases(plan_entries, starting_number, project_context, excerpts)` reads each file whole through `_read_whole_for_sweep`, logs `Milestone %d states un-negated a phrase its directive text states only after NOT, NEVER or (not (check the line keeps the directive's polarity): line %d: %s` per hit, and returns the positions mapped to their lines. REQUIRED values (names not prescribed), each its own test, tested directly on the functions; §4.3.4.6 step 9e's (9), through `execute()`, is M18's:
    (1) `_negated_phrases("a NOT the earliest of the three) b\nc NEVER by file order. d (not two) e (not its earliest prompt)\nNOT The Earliest of x; not the lower case one; NOTHING here at all\nNOT one two - three four\n") == ["the earliest of", "by file order", "its earliest prompt"]`.
    (2) `_phrase_re("the earliest of")` finds `to The  earliest\tof: x`, and nothing in `x the earliest ofy`, in ``x `the earliest of` y`` or in `xthe earliest of y`.
    (3) Over `"runs to the earliest of: a\nNOT the earliest of\nit is not by design the earliest of\nnot here. Then the earliest of y\nnever mind; the earliest of z\nwithout it, the earliest of w\n"`, `_unnegated_lines` with that pattern gives `[1, 4, 5]`.
    (4) A file whose synthesized part is `Intro.\nIts interval runs to the earliest of: a, b.\n` and whose carried part holds `NOT the earliest of the three.` gives `[(2, "the earliest of")]`. A synthesized part `Its interval ends at the first, NOT the earliest of them.\n` gives `[]`.
    (5) A carried part that also holds `Take the earliest of a and b.` gives `[]`. So does an excerpt holding `Use the earliest of x.`, while an excerpt holding only `NOT the earliest of x.` keeps the hit.
    (6) A text without the heading gives `[]`.
    (7) Hits come in line order: synthesized `by file order here\nthe earliest of a\n` over carried `NOT the earliest of x.\nNEVER by file order.\n` gives `[(1, "by file order"), (2, "the earliest of")]`.
    (8) The sweep, with `starting_number` 6 over a clean file and a flagged one, returns `{1: [2]}` and logs the warning in full with `Milestone 7` and `line 2`. With the excerpt map `{0: "the earliest of b"}` over two flagged files, it returns `{1: [1]}`. In a four-file window whose first file is not valid UTF-8, whose second is a directory and whose fourth does not exist, it logs `Could not read` twice and still reports the third file.
    (10) `_negated_phrases("NOT one two, three four\nNOT the\nearliest of x.\n") == []`: a comma ends a run, and so does the end of its line (amendment #593).
    *Must-carry (amendment #587):* step 9f, the signature check, with §4.3.4.6's constants, functions and warning copied: `_SIGNATURE_NAME_RE = re.compile(r"(?<![\w.])(?:def\s+)?([A-Za-z_]\w*)\(")`; `_ARROW_RE = re.compile(r"\s*->\s*")`; `_UNION_BAR_RE = re.compile(r"\s*\|\s*(?=[A-Za-z_])")`; `_SIGNATURE_SPAN = 600`; `_TYPING_ALIASES` mapping `Dict`, `List`, `Tuple`, `Set`, `FrozenSet` and `Type` to their lower-case builtins; `_BUILTIN_TYPES`, the fifteen builtin names. A signature is `name(...) -> T` with or without `def`; only the outer type is compared (the head before `[`, its last dotted part, aliased; `Optional` and `Union` and `|` give a set of members). A builtin head is a type. Any other head is read after its leading underscores (amendment #599): with one character left (`T`, `_T`), or a first letter that is not upper-case (`grade_fn`, `gradeFn`), it makes the annotation no type, neither stated nor flagged; `_CliFailureClass` is a type. The stated types are the WHOLE contract's and the carried part's: the contract's signatures first, then the carried part's, and for each name each distinct origin set keeps the first annotation stating it. A hit is `(line, name, annotation, the stated annotations sorted)`, in line order. `_warn_contradicted_signatures(plan_entries, starting_number, project_context, contract_text)` reads each file whole through `_read_whole_for_sweep`, logs `Milestone %d gives %s a return type the directive text never states for it (it states %s): line %d: -> %s` per hit, with `starting_number + i`, the name, the stated annotations joined by ` or `, the line and the synthesized annotation, and returns the positions mapped to their lines. REQUIRED values (names not prescribed), each its own test, tested directly on the functions; §4.3.4.6 step 9f's (10), through `execute()`, is M18's:
    (1) `_close_paren("f(a, (b)) -> T", 1) == 8`; `-1` for `f(a`b) -> T` and for `f(a, b -> T`; with 598 characters between the parentheses the close is at 600, with 599 it is `-1`.
    (2) `_return_type(text, 1)` over: `) -> Dict[str, Any]: x` gives `Dict[str, Any]`; `)->str | None.` gives `str | None`; `) -> logging.Logger and` gives `logging.Logger`; ``) -> Tuple[int, str] | None` `` gives `Tuple[int, str] | None`; `) -> str |` gives `str`; `) -> None. Then` gives `None`; and `) x`, ``) -> ` ``, `) -> ...`, `) -> list[\nstr]`, `) -> list[str` and ``) -> list[`str`]`` each give `None`.
    (3) Over ``"Call `def f(x) -> int` and\ng(a,\n b) -> str | None, self.h(y) -> T, obj.m() -> X, k(`v`) -> int, n(x) no\n"``, `_signatures` gives `[(1, "f", "int"), (2, "g", "str | None")]`.
    (4) `_type_origins`: `Dict[str, Any]` → `{"dict"}`; `typing.List[int]` → `{"list"}`; `logging.Logger` → `{"Logger"}`; `Optional[Path]` and `typing.Optional[Path]` → `{"Path", "None"}`; `Union[int, str]` → `{"int", "str"}`; `str | None` → `{"str", "None"}`; `Optional[Union[int, str]]` → `{"int", "str", "None"}`; `_CliFailureClass` → `{"_CliFailureClass"}` (amendment #599); and `None` for `grade_fn`, `gradeFn`, `T`, `_T`, `_graded`, `int | grade_fn` and `Optional[x_y]`.
    (5) A synthesized ``Add `async def f(self, state: GraphState) -> Dict[str, Any]`.`` on line 2, against a contract stating `` `async def f(self, state: GraphState) -> GraphState` ``, gives `[(2, "f", "Dict[str, Any]", ["GraphState"])]`.
    (6) No hit for each pair, the synthesized signature first and the contract's second: `` `def f() -> dict[str, str]` `` against `` `def f() -> dict` ``; `` `def f() -> logging.Logger` `` against `` `def f() -> Logger` ``; `` `def f() -> Path | None` `` against `` `def f() -> Optional[Path]` ``; `` `def f() -> str` `` against a contract stating `` `def f() -> int` `` in one class and `` `def f() -> str` `` in another; `` `def f() -> str` `` against a contract stating only `` `def other() -> int` ``; `` `def f() -> Callable[[Path], Graded]` `` against `` `f(root) -> grade_fn` ``; `` `def f() -> plan_entries` `` against `` `def f() -> list[str]` ``; `` `def f() -> R` `` against `` `def f() -> T` ``.
    (7) With an empty contract, a carried `` `def f() -> int` `` against a synthesized `` `def f() -> str` `` gives `[(1, "f", "str", ["int"])]`; a text without the heading gives `[]`.
    (8) A synthesized `` `def f() -> bytes` `` against a contract stating `-> str`, `-> Dict[str, int]`, `-> dict` and `-> int` for the name gives the stated list `["Dict[str, int]", "int", "str"]`.
    (9) The sweep, with `starting_number` 6 over a clean file and a file flagged on line 2 against a contract stating `-> int` and `-> str`, returns `{1: [2]}` and logs the warning in full with `Milestone 7` and `int or str`. In a four-file window whose first file is not valid UTF-8, whose second is a directory and whose fourth does not exist, it logs `Could not read` twice and still reports the third file.

18. **M18 - execute() Single-Owner + Generation Orchestration (Covers Contract §4.3.4.5).**
    Build the **thin `execute()` single-owner** PLUS the `_generate_milestone` composer,
    the Phase-2 gather (`_run_phase2_generation`), and the run-level check
    (`_check_phase2_results`) — **additive; do NOT re-author the sibling methods it
    CALLS** (`_derive_stage65_sidecars` §4.3.3/M12, `_compute_scope_map` §4.3.4.1/M13,
    `_slice_to_excerpts` §4.3.4.2/M14, `_finalize_plan` §4.3.4.3/M15,
    `_render_milestone_prompt` §4.3.6/M11, `_generate_with_retry` §4.3.4.4/M16, and the M17 sweeps with `_run_milestone_paths` and `_append_carries`
    §4.3.4.6–§4.3.4.7/M17). The
    thin `execute()` holds NO routing/scope/slice/finalize logic of its own. Build ALL of:
    (a) **Thin `execute()` flow:** input validation → `contract_text,
    golden_text, plan_text = await self._derive_stage65_sidecars(state)` → `_parse_plan()` →
    **assert ordinal uniqueness on the parsed `plan_entries` HERE — in `execute()`, in the
    line immediately after `_parse_plan()` and BEFORE `_compute_scope_map`/`_finalize_plan`**
    (fail-loud `RuntimeError` on duplicate ordinals — a duplicate hands two entries the same
    `coverage_maps.get(ordinal)` excerpt at the re-key step below).
    **REACHABILITY PIN (`@incident: cde-40-9 F-2` — the check shipped DEAD): the assert MUST
    run on the PRE-`_finalize_plan` `plan_entries`, whose ordinals are the GOLDEN's own numbers
    and CAN duplicate. Do NOT relocate this assert into `_run_phase2_generation` (or any method
    downstream of `_finalize_plan`) "because it's still before the gather" — `_finalize_plan`
    REWRITES every ordinal to `starting_number + index`, which is unique BY CONSTRUCTION, so an
    assert placed after it can NEVER fire. cde-40-9 put `_assert_unique_ordinals` at the head of
    `_run_phase2_generation` (post-finalize); it satisfied the milestone's "before generation"
    wording yet was structurally dead. Whether inline or a named `_assert_unique_ordinals(...)`
    helper, the CALL SITE is in `execute()` on the parsed entries.** →
    `scope_map = self._compute_scope_map(...)` → `excerpts = self._slice_to_excerpts(...)`
    → **RE-KEY `excerpts` from golden ordinal to plan POSITION, BEFORE `_finalize_plan`:**
    `excerpts = {index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)}`
    → `starting_number = self._finalize_plan(...)` →
    **`_run_phase2_generation` archives the LSE inputs FIRST (amendment #212):** its first
    statement is `self._archive_lse_inputs(plan_entries, plan_text, excerpts, starting_number,
    project_context)`, writing `.ai/synthesis/SYSTEM.md` (persona, once), one
    `MILESTONE_{N}.prompt.md` per milestone (the Human message as the model receives it, post-strip)
    and `INDEX.md` (N / title / model / prompt bytes / excerpt bytes / sections in slice). BEFORE the
    gather, and NOT swept by the atomic cleanup — both REQUIRED, both tested (`test_archive_runs_before_any_generation` — the call is POSITIONAL, `self._archive_lse_inputs(plan_entries, plan_text, excerpts, starting_number, project_context)`, amendment #267;
    `test_gather_cancellation_removes_the_window_and_keeps_synthesis`): the failed run is the
    one whose inputs matter. Manifest sections use a letter-suffix-preserving pattern, NOT
    `_CONTRACT_HEADING_RE` (which renders `5.3b` as a duplicate `5.3`). REQUIRED tests, the parent's by name (amendment #251 — cde-42-8 M17 declaration): `test_synthesis_index_keeps_a_letter_suffixed_section_distinct` and `test_synthesis_index_reports_the_sections_in_each_slice` (a slice whose headings repeat a section id lists it once, in order — `1, 1.1`, never `1, 1, 1.1` — amendment #307; an unsliced row shows `—`). `INDEX.md` accumulates across the per-directive plan runs, merged by `N` and sorted, under the header `| N | title | model | prompt bytes | excerpt bytes | sections in slice |` and the separator row `|---|---|---|---|---|---|` (amendment #264, #266; the model column by amendment #322: `__init__` binds `self._model = get_default_gemini_model()` and builds the client with it, and each row's third cell is `self._model`). REQUIRED tests, each specified by the PROPERTY it asserts and not by a test name:
    - a later plan appends to the index: archive N = 4, 5 (Alpha, Beta), then N = 6 (Gamma); `lines[0]` is the header, `lines[1]` the separator, and the titles of `lines[2:]` are exactly `["Alpha", "Beta", "Gamma"]`.
    - a replanned milestone replaces its row: archive 4 and 5, then re-archive 5 as "Beta again"; the rows are exactly 4 Alpha and 5 Beta again.
    - by PROPERTY, not name: with `gemini_model` set to a test value in `workflow.yaml`, an archived row's third cell is that value (amendment #322).
    `@produces: SD-03a/LSEAgent.archive_lse_inputs`

    `results = await self._run_phase2_generation(plan_entries, plan_text, excerpts, starting_number, project_context)`
    → `self._check_phase2_results(results, plan_entries, starting_number, project_context)`
    → Return Contract. **Signature pin (`@incident: cde-41-4 build-review K-5`): pin BOTH call
    argument lists — `_run_phase2_generation` is 5-arg and `_check_phase2_results` is 4-arg
    (`starting_number` REQUIRED so its re-glob can compute `{starting_number + i}`); do NOT elide
    to `(...)`, soften with "(or equivalent parameters)", or ship a 3-arg `_check_phase2_results`.**
    **Per amendment #142, `execute()`'s tests MOCK every sibling method it calls — NOT stubs —
    EXCEPT the offset-golden renumbering test, which mocks only the sidecar derivation and the
    composer so the real `_compute_scope_map`, `_slice_to_excerpts` and `_finalize_plan` run,
    and the execute-driven warning tests of step 9a, which run the real sweeps; a
    REQUIRED test below that says it runs a real method runs that method (amendment #516).**
    **The excerpt re-key bridge (`@incident: cde-41-3 AR Mode-2 J-1`).** `_compute_scope_map`
    / `_slice_to_excerpts` key `excerpts` by the **golden bullet ordinal** (`entry[0]` on the
    PRE-finalize `plan_entries`); Phase-2 (step (c)) passes each milestone its excerpt by **plan
    POSITION** (`contract_excerpt = excerpts.get(index, "")`). The re-key bridges the two while
    both keys are in hand, and MUST run BEFORE `_finalize_plan` — which REWRITES every `entry[0]`
    to `starting_number + index`, destroying the golden ordinal. **Negation — do NOT reconstruct
    the ordinal from position as `excerpts.get(index + 1, "")` in Phase-2.** `index + 1` equals the
    golden ordinal ONLY for a golden numbered `1, 2, 3…` from 1; the framework's goldens run
    CONTINUOUSLY across the directive span (SD-01 → 1–5, SD-02 → 6–8, SD-03a → 9–19, SD-03b →
    20–24), so for every directive after the first `index + 1` MISSES, `contract_excerpt` becomes
    `""` (the sanctioned no-`## Contract` Tier-4/5 fallback), and the milestone is authored with
    its entire prescription surface SILENTLY absent — no exception, no warning, green suite.
    `@produces: SD-03/LSEAgent.execute.excerpt_rekey_to_position`
    **MOCK, do NOT RE-IMPLEMENT (cde-40-8 full-wave):** `execute()` CALLS
    `_derive_stage65_sidecars` (M12), `_compute_scope_map` (M13), `_slice_to_excerpts`
    (M14), `_finalize_plan` (M15) — do NOT re-implement them here, and do NOT invent
    private helpers that duplicate their internals (regexes, masking, path utils) "to
    make execute() runnable alone." Use the **pinned** `_directive_path` / `_sidecar`
    (§4.3.2) verbatim; mock the rest (the offset-golden test excepted, as above). Over-implementing siblings' privates collides at
    integration (a same-name/different-arity `_directive_path` broke the 7-way merge).
    **`_mask_code` (S-1):** M18's coverage-completeness warning (owned here) and its synthesis
    index read headings on code-masked text via `_mask_code` — **owned and built by M13
    (§4.3.4.1)**; CALL the real function and do not mock it (only the real masking keeps a
    heading inside a fenced block out of the index's sections column); do NOT re-implement it or
    invent a parallel fence-scanner. (Stated in M18's bullet because §4.3.4.1, where M13 owns it,
    is not sliced into M18's excerpt.)
    (b) **`_generate_milestone` thin composer** `(self, milestone_num, title, description,
    plan_text, contract_excerpt="") -> Tuple[int, str]`: `prompt =
    self._render_milestone_prompt(milestone_num, title, description, plan_text, contract_excerpt=contract_excerpt)` (the excerpt by keyword) → `content = await self._generate_with_retry(
    prompt, milestone_num)` → `return (milestone_num, content)`. No guards/retry of its
    own (those are M16's).
    (c) **Step 8 — Phase-2 gather:** `asyncio.gather(*tasks, return_exceptions=True)` over
    the composer; if ANY generation fails, raise the Phase-2 completeness `RuntimeError`.
    Write each result to `MILESTONE_{N}.md` where `N = starting_number + i`
    (the §4.3.4.3-renumbered number), and **normalize/stamp** the first `### Milestone {N}`
    heading line to that same `N` (heading↔filename identity — ONE source).
    *Must-carry (amendment #458):* after a substituting stamp, `_strip_local_label` rewrites that
    heading line's title only: `_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")`
    → one space, then `_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")` → nothing,
    each `count=1`. `### Milestone 10: M1 - Timing` → `### Milestone 10: Timing`; `… Report (M6)` →
    `… Report`. Kept: `M2M Bridge`, `M2-Bridge`, bare `M2`, bare `(M6)`, `M1 - `, `Retry M2 - later`; the body
    and any later `### Milestone` line. REQUIRED tests, by property (names not prescribed): (1) each
    leading form (` - `, ` – `, ` — `, `:`) and the trailing form give the value above, the body and a
    later heading byte-identical; (2) each kept title is written unchanged after the stamp.
    *Must-carry (amendment #514):* when the title left after both substitutions is blank,
    `_strip_local_label` returns the content unchanged. REQUIRED value (name not prescribed): with
    `_LOCAL_LABEL_LEAD_RE` patched to `re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+")` (no
    lookahead), `_strip_local_label("### Milestone 10: M1 - \nbody\n")` returns its input unchanged.
    **Proscriptions (cde-42-4 AR Mode-1 F-1 — the §6 line that reached no milestone):** one LLM
    response IS one complete milestone spec. No `with_structured_output()`, no delimiter
    splitting (`<<<MILESTONE_BOUNDARY>>>`), no JSON extraction from markdown, no parsing
    recovery, no fallback chains. **REQUIRED test:** N plan entries, the primitive mocked to
    return per call a body whose first line is `### Milestone {n}: …` and which also carries a
    decoy `### Milestone 99:` line lower down — assert exactly N primitive calls AND each
    `MILESTONE_{N}.md` equals its call's returned string byte-for-byte, decoy intact. (`test_one_response_per_milestone_is_written_byte_for_byte`, amendment #257.) A batching
    strategy fails the count; any splitter or recovery pass fails the equality.
    **Step 9** — the returned `"milestones_content"`, a `List[str]` of absolute paths, ascending.
    (d) **The Return Contract**, partitioned by routing tier (tiers 3/4/5): `execute()` returns a new two-key dict and writes nothing into `state`.
    (e) **Atomic all-or-nothing (`_run_phase2_generation`) + realized-file count check
    (`_check_phase2_results`):** in `_run_phase2_generation` the write loop and the gather-failure
    raise sit in ONE `try`; on ANY exception — a failed generation OR a milestone write that raises
    (`OSError`) — `except BaseException:` unlinks every path in `_run_milestone_paths(...)` and
    re-raises. Each unlink's `OSError` is caught and passed silently, and removal goes on to the next path, so the exception re-raised is always the original; REQUIRED by property (amendment #559): over a three-entry plan, with the write of the window's third file raising `KeyboardInterrupt` and the unlink of its first file raising `OSError`, `execute()` raises `KeyboardInterrupt`, the window's second file is gone, and no WARNING is logged. The completeness raise comes before the write loop: REQUIRED by property (amendment #544), when one of two generations raises, the `Incomplete milestone generation` `RuntimeError` propagates and a spy on `_write_milestone` records no call. **REQUIRED test, by property:** with an earlier run's `MILESTONE_1.md` on disk and a
    three-entry plan, the write of the window's second file raises, parametrized over `OSError` and `KeyboardInterrupt` (an `except Exception` passes the first and not the second); `execute()` raises that exception, no `MILESTONE_{N}.md` of the window remains, and `MILESTONE_1.md` is untouched. After a
    successful gather, `_check_phase2_results` **re-globs** `{project_context}/.ai/milestones/MILESTONE_*.md` and asserts
    the realized file set equals `{starting_number + i for i in range(len(plan_entries))}`,
    raising and naming any missing numbers — this catches a write that landed outside the window (a
    writer whose path disagrees with `_run_milestone_paths`). **`@incident: cde-40-9 F-2` — do NOT rely on `len(set(written)) == len(plan_entries)`
    as a duplicate detector: filenames derive from POSITION (`N = starting_number + i`, distinct
    BY CONSTRUCTION per (c) above), so on the success path `set(written)` never collapses and the
    equality is a TAUTOLOGY that adds nothing over `len(written)`. A duplicate GOLDEN ordinal does
    NOT cause file loss under positional numbering (the old "writes N−1 files" rationale was
    wrong); its real hazard is the shared-excerpt re-key, which the PRE-`_finalize_plan`
    ordinal-uniqueness assert (step (a) above) is what defends. The re-glob-vs-expected-set form
    is the reachable check; the bare `len(set(...))` list-vs-set form is not.**
    (Ordinal-uniqueness is asserted earlier, in the `execute()` pipeline right after
    `_parse_plan()` and BEFORE `_finalize_plan` — NOT here in the post-gen check.)
    (f) **Coverage-completeness warning (run-level, execute()-owned):** `logger.warning`
    the contract `§`-headings that are DARK — warning, NOT fail-loud. **Covering rule
    (`@incident: cde-41-1 B-3`): a heading is COVERED if the scope map contains it OR any
    ANCESTOR of it OR any DESCENDANT of it** (dotted-id prefix) — compute darkness against
    that closure, NOT literal token-set membership. Both expansions are load-bearing and both
    shipped missing → ~90% false positives (a listed `§5` must not report `§5.1`–`§5.5`; a
    listed `§4.3.4.2` must not report `§4`/`§4.3`). Model the warning example on a genuinely
    uncovered LEAF (e.g. `['4.7.4']`), NOT an all-global payload.
    **Pinned Interfaces (type-2, callees mocked in `execute()`/composer tests, the offset-golden test excepted):**
    `execute()` → each sibling method above; composer → `_render_milestone_prompt` (M11)
    and → `_generate_with_retry` (M16).
    Unit tests per §4.3.4.5 — the composer wires render→primitive (both mocked; assert the
    rendered prompt reaches the primitive and `contract_excerpt` reaches
    `_render_milestone_prompt`), the return contract per routing tier, atomic cleanup
    (7th-of-7 fails → 6 removed), and the
    **coverage-completeness warning** (a golden leaving a prescriptive section unsliced
    emits the warning naming that section id) — the fixture MUST be **NESTED ≥3 levels**
    (`§4`/`§4.1`/`§4.1.1`; a flat `§1`/`§2`/`§3` fixture cannot exercise the covering rule
    and lets exact-token-diff pass — the B-3 gap): assert a scope map with `§4.1` reports
    neither `§4` (ancestor) nor `§4.1.1` (descendant), and a truly-uncovered sibling leaf IS
    reported.
    **Excerpt re-key OFFSET-GOLDEN test (REQUIRED — `@incident: cde-41-3 AR Mode-2 J-1`):** drive
    `execute()` end-to-end (composer mocked, recording each `contract_excerpt`) with a golden whose
    bullets are numbered NON-1-based AND an offset starting number — the fixture MUST make
    `golden ordinal ≠ position + 1 ≠ file number`, all three distinct (e.g. golden bullets `20, 21`
    covering contract sections that carry the markers `ALPHA-MARK` and `BETA-MARK`, an existing
    `MILESTONE_5` so files land at `6, 7`). Assert file 6 (position 0, ordinal 20) receives
    `ALPHA-MARK` and file 7 (position 1, ordinal 21) receives `BETA-MARK`. A 1-based fixture (ordinals `1, 2`) CANNOT fail on the `index + 1` bug —
    there `index + 1` == the ordinal — which is exactly why the cde-41-3 guard test was vacuous.
    **The three MUST be distinct AT THE STEP-8 CALL SITE, not just in the fixture's declaration
    (`@incident: cde-41-6 S-3`) — two mechanics are REQUIRED, both from the shipped parent.**
    (a) **Do NOT mock `_finalize_plan`** — mock ONLY the sidecar derivation and the composer, and
    let the real `execute()` run the real renumbering. A `MagicMock(return_value=6)` skips the in-place mutation, so `entry[0]`
    holds the GOLDEN ordinal in the test where production holds the FILE number — and the J-1
    defect itself (`excerpts.get(entry[0], "")`) then reads 20/21 against a dict keyed 20/21 and
    **every assertion passes**. The fixture cannot tell J-1 from its fix. Do NOT patch around this
    with a `side_effect` re-implementing the renumbering: that copies production logic into the
    test where it drifts. (b) **Assert with PAIRED positive/negative markers** over REAL sliced
    contract text — ITS marker present AND its sibling's absent for each milestone, a global
    marker reaching both, an un-mapped marker reaching neither. The pairing replaces decoy keys:
    a wrong lookup fails the negative assertion and an EMPTY excerpt — the silent `""` no-Contract
    fallback — fails the positive one. cde-41-6 mocked the method AND dropped the markers while
    still satisfying the "three distinct values" sentence.
    `@produces: SD-03/LSEAgent.execute.excerpt_rekey_offset_golden_test`
    **Duplicate-ordinal reachability test (REQUIRED — `@incident: cde-40-9 F-2`):** drive
    `execute()` end-to-end with a mocked `_parse_plan` returning a duplicate-GOLDEN-ordinal
    `plan_entries` (e.g. two "Milestone 1" entries) and assert `execute()` raises `RuntimeError`
    with **ZERO composer calls** (`_run_phase2_generation` / `_generate_milestone` mock
    `call_count == 0`) — proving the ordinal assert fires on the PRE-`_finalize_plan` entries,
    inside the pipeline, before any generation. Do NOT test this by calling `_check_phase2_results`
    (or `_run_phase2_generation`) DIRECTLY with hand-built duplicate `results` — that bypasses
    `_finalize_plan` and the `execute()` call site, so it proves the guard works *if reached* but
    NOT that it *is* reached (the cde-40-9 gap: both shipped tests reached the guard only by
    bypassing the pipeline, and the guard was dead on the real path).
    **Budget:** ~200 lines, ~200s.
    *Must-carry — log-line register (amendment #235; contract §4.3 register, ★ rows):* a generated milestone with no `### Milestone` heading logs `No '### Milestone' heading found to normalize in milestone {number}` — the rendered message carries the number, never a literal `{number}` (amendment #250 — F-8). REQUIRED test `test_missing_heading_warns_and_keeps_content`: the `caplog` record, with the number.
    *Must-carry (amendment #241):* `execute()` raises `ValueError` for a missing OR empty `directive`/`project_context`; a gather result is a success only when `isinstance(result, tuple) and len(result) == 2`, a failed one's error entry is `f"{type(result).__name__}: {result}"` for any `BaseException` and `f"invalid result shape: {result!r}"` otherwise, and cleanup unlinks every file in the run's window. REQUIRED tests: both keys empty and absent; `test_gather_cancellation_removes_the_window_and_keeps_synthesis`, a `CancelledError` composer — `CancelledError` ONLY, which is not an `Exception` subclass; no alternative (a `RuntimeError` variant passes an `isinstance(r, Exception)` filter, the bug this test exists to catch; amendment #244 — cde-42-7 AR Mode-1 F-7) → `RuntimeError` naming the milestone, no window file left.
    *Must-carry (amendment #244 — cde-42-7 AR Mode-1 F-6):* `LSE wrote %d milestone file(s) starting at MILESTONE_%d.md.` is logged in `execute()` after step 9f, the last sweep, so AFTER `_check_phase2_results` returns and AFTER step 9c's `_append_carries` — never in `_run_phase2_generation`. Four REQUIRED tests, each specified by the PROPERTY it asserts (names not prescribed): (1) a failed gather logs no such line; (2) when the REAL `_check_phase2_results` raises — the gather returns but a planned `MILESTONE_N.md` is missing on disk; do not mock the check — `execute()` raises and logs no such line; (3) when `_append_carries` raises, `execute()` raises and logs no such line; (4) a clean two-milestone run logs it, asserted by its rendered message: `LSE wrote 2 milestone file(s) starting at MILESTONE_1.md.` (amendment #517).
    *Must-carry (amendment #252 — cde-42-9 AR Mode-1 L-6):* the offset-golden test `test_execute_renumbering_really_ran_on_the_offset_golden` runs the REAL `_finalize_plan`.
    *Must-carry (amendment #250 — cde-42-8 AR Mode-1 F-7):* the gather-failure test's composer raises `asyncio.CancelledError` and nothing else. Keep this milestone's REQUIRED tests as their own section; do not fold them into acceptance criteria that say "including `CancelledError`" (cde-42-8's plan did, which admits a `RuntimeError` fixture).

    *Must-carry (amendment #258) — the REQUIRED tests above that every de-43 plan dropped, the parent's by name:* `test_duplicate_ordinal_raises_before_generation` (ZERO composer calls); `test_execute_renumbering_really_ran_on_the_offset_golden` (the REAL `_finalize_plan` — never mocked in this test — and the step-9 list `[str(p.resolve()) …]`); `test_missing_or_empty_required_key_raises` (each key, `None` and `""`); `test_gather_cancellation_removes_the_window_and_keeps_synthesis` (`execute()` raises `RuntimeError` naming the missing milestone; `.ai/synthesis/` survives); `test_heading_is_stamped_with_the_file_number`; `test_generate_milestone_is_a_thin_composer`; and the coverage-completeness trio driven through `execute()`: `test_uncovered_sections_use_ancestor_and_descendant_closure`, `test_uncovered_sections_skipped_when_nothing_was_sliced`, `test_a_fully_covered_contract_logs_no_uncovered_sections`.
    *Must-carry (amendment #397):* step 6b re-keys `excerpts` with exactly `{index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)}`; NEVER `enumerate(excerpts.values())`, which shifts every excerpt after a bullet with no coverage map. REQUIRED test, by property: a three-bullet golden whose middle bullet carries no coverage map, through `execute()` with the real scoping and slicing and a mocked composer: milestone 2 receives `contract_excerpt == ""`, and milestone 3 receives bullet 3's section and not bullet 1's.
    *Must-carry (amendment #283):* three REQUIRED assertions, each specified by the PROPERTY it asserts. (1) The gather-cancellation test asserts the error entry exactly as the f-string renders it for a bare `CancelledError`: `CancelledError: `, the type name, a colon and a space. (2) Each of the three step-9a warnings (absence, placeholder, scoped absence) is asserted by its FULL rendered message, the parenthesised reason included, not by its opening words. (3) The offset-golden test's un-mapped section marker reaches NEITHER milestone's excerpt (§4.3.4.5 mechanic (b)).
    *Must-carry:* `_check_phase2_results`' re-glob keeps only names matching the C-012 literal `^MILESTONE_(\d+)\.md$` (compiled once at module scope) and reads each number from group 1 — never a digit search over the name: `MILESTONE_PLAN_SD_03a_Planning_Engine.md` sits in the same directory and a digit search reads it as 3. REQUIRED test, specified by the PROPERTY it asserts: with the window `{3}` and only the near-misses `MILESTONE_3_old.md`, `MILESTONE_3x.md`, `MILESTONE_3.md.bak` and `MILESTONE_PLAN_SD_03a_Planning_Engine.md` on disk, `_check_phase2_results` raises `Missing expected milestone files: {3}`.
    *Must-carry (step 9):* `execute()` CALLS `self._check_phase2_results(results, plan_entries, starting_number, project_context)` after the gather. REQUIRED test, specified by the PROPERTY it asserts: a successful `execute()` with the siblings mocked calls it exactly once, with the gather's return value, the list the gather received, `_finalize_plan`'s return value (a value other than `1`, so a literal `1` cannot pass) and the state's `project_context`, each asserted by value — an argument count alone does not check the values.

    *Must-carry (amendments #246, #250, #256, #328, #466):* `execute()` calls the M17 sweeps at their steps: step 6c `self._warn_strip_casualties(plan_text, contract_text)` after the coverage sweep, passing the WHOLE contract, not the excerpts; step 9a `self._warn_absence_prescriptions(plan_entries, starting_number, project_context)` after step 9c's append; then step 9d `self._warn_false_carried_citations(plan_entries, starting_number, project_context)` (amendment #530); then step 9e `self._warn_negated_phrases(plan_entries, starting_number, project_context, excerpts)`, with step 6b's position-keyed `excerpts` (amendment #586); then step 9f `self._warn_contradicted_signatures(plan_entries, starting_number, project_context, contract_text)`, with the whole contract (amendment #587). Call them; do NOT re-implement them. REQUIRED tests through `execute()`, by property (names not prescribed): for each of step 9a's three scans (a written absence prescription, a placeholder pin, a scoped absence), a generated milestone file holding a line that scan flags makes `execute()` log that scan's warning, asserted by its FULL rendered message. And a contract section no slice lists, holding a line with a code span the strip would alter, makes `execute()` log that line's code-span warning once, in full (amendment #466). `execute()` never regenerates a milestone; the one write after generation is step 9c's append. And the sweep order, REQUIRED by property (§4.3.4.6 step 9d (10); amendment #531): a clean `execute()` with the four post-step-9 sweeps spied on, each spy calling the real method, records EXACTLY `["_append_carries", "_warn_absence_prescriptions", "_warn_false_carried_citations", "_warn_negated_phrases", "_warn_contradicted_signatures"]` (step 9b is retired, amendment #584; steps 9e and 9f are amendments #586 and #587), and the `LSE wrote` line is logged after the last of them. REQUIRED values through `execute()` (names not prescribed), §4.3.4.6 step 9e (9) and step 9f (10): a golden bullet holding `NOT the earliest of the three.` over a generation holding `It runs to the earliest of: a.` logs the step-9e warning in full for that line; and a contract stating `` `def run_it(x) -> int` `` over a generation holding ``Write `def run_it(x) -> str`.`` logs the step-9f warning in full for that line, and the sweep receives the whole contract.
    *Must-carry (amendment #434):* three REQUIRED values (names not prescribed). (1) With `get_default_gemini_model` patched to return `"gemini-test"`, the archived INDEX row's third cell is exactly `gemini-test` (amendment #322). (2) The write-failure test: `MILESTONE_1.md` holds `keep`, the golden has three bullets, and the write of `MILESTONE_3.md` raises (the window's second file), once with `OSError` and once with `KeyboardInterrupt`; afterwards none of `MILESTONE_2.md`, `MILESTONE_3.md`, `MILESTONE_4.md` exists and `MILESTONE_1.md` still reads `keep` (amendment #398). (3) When `_check_phase2_results` raises because a window file is missing (window 2–3, only `MILESTONE_2.md` written), `MILESTONE_2.md` is removed and `MILESTONE_1.md` remains: none of the window's files survives a failed re-glob.
    *Must-carry (amendment #435):* a REQUIRED test through `execute()`, by value (name not prescribed; its two must-carry-map values were retired with step 9b, amendment #584): a contract that holds a regex literal the strip would cut, under a plan text that does not, logs that strip warning exactly once: step 6c's sweep reads the whole contract.
    *Must-carry (amendment #463):* the coverage sweep skips gate sections. `_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)`. The gate line is searched in the masked golden, `_GATE_SECTIONS_RE.search(_mask_code(golden_text))`, and its payload is on its own line (amendment #597): a gate line in a fenced block, one whose payload is in backticks and one with no payload name no gate. REQUIRED values (names not prescribed): over a contract with §1, §4, §4.1, §4.1.1 and §4.2 and a golden with `**Global sections:** §1` and one bullet covering §1, each of these gate texts before the globals header warns `contract sections in no milestone slice: ['4', '4.1', '4.1.1', '4.2'] — prescription the LSE will never see`: `**Gate sections:**` with the next line `4 and 4.1 are described below`; `**Gate sections:** §4` inside a fence; `**Gate sections:**` with §4 written in backticks after it. With a gate line, a heading `H` is not reported when a gate id `g` from the golden's `**Gate sections:**` line (read with M13's module-level section tokenizer, then `_normalize_section_id`) (amendment #518) has `H == g` or `H.startswith(g + ".")`. Do NOT exempt an ancestor or a sibling of a gate, and do NOT add gate ids to any slice. REQUIRED properties, not test names: (1) over a contract with §1, §4, §4.1, §4.1.1 and §4.2, `**Global sections:** §1`, `**Gate sections:** §4.1` and one bullet covering §1 warn exactly `contract sections in no milestone slice: ['4', '4.2'] — prescription the LSE will never see`; (2) with `**Gate sections:** §7.2` and one bullet covering §7.1, no coverage warning, and the milestone's `contract_excerpt` holds §7.1's text and neither §7.2's nor §7.2.1's; (3) over a contract with §1, §7, §7.1, §7.2, §7.3 and §7.4, `**Global sections:** §1`, `**Gate sections:** §7.1–7.3` and one bullet covering §1 warn exactly `contract sections in no milestone slice: ['7', '7.4'] — prescription the LSE will never see` (amendment #543).
    *Must-carry (amendment #464):* `execute()` resolves the carried text at step 6d, before `_finalize_plan` and any LLM call, with exactly `appendices = _carry_appendices(golden_text, contract_text)` and `carried = {i: appendices.get(entry[0], "") for i, entry in enumerate(plan_entries)}`, and appends it at step 9c, `self._append_carries(carried, plan_entries, starting_number, project_context)`, right after `_check_phase2_results` and before step 9a. Call the M17 functions; do NOT re-implement them. REQUIRED properties through `execute()`, each its own test (names not prescribed): (a) with `MILESTONE_1.md` to `MILESTONE_5.md` on disk and a two-bullet golden whose first bullet holds a `*Must-carry (…):*` label naming an amendment number before the words `keep`, and a `@produces` tag, `MILESTONE_6.md` EQUALS its generation, a blank line, `## Carried from the directive`, a blank line, the preamble, a blank line, and the first bullet with the label and the tag stripped; `MILESTONE_7.md` likewise ends with the second bullet; `MILESTONE_5.md` is untouched; (b) a plan with no golden appends nothing: the file EQUALS its generation; (c) a `*Carry:*` reference that names no item raises `RuntimeError`, with the LSE never called and no milestone directory created; (d) a golden holding `The module contains no stubs.`, over a generation that does not, logs no absence warning, while the appended text holds that line; (e) the archived synthesis prompt does not contain the heading and the milestone file does; (f) a clean three-bullet run logs `Appended the directive's own text to 3 milestone file(s) under '## Carried from the directive'.` by its full rendered message.
    *Must-carry (amendment #560):* two REQUIRED values (names not prescribed): `_generate_milestone(1, "T", "D", "P")`, called without an excerpt, passes `contract_excerpt=""` by keyword to `_render_milestone_prompt`, never `None`; and archiving N = 10 and then N = 9 leaves the INDEX rows in the order 9, 10: they sort by `N` as a number.
    *Must-carry (amendment #573):* `async def execute(self, state: GraphState) -> Dict[str, Any]` returns `{"agent_name": "lead_systems_engineer", "milestones_content": [str(p.resolve()) for p in self._run_milestone_paths(plan_entries, starting_number, project_context)]}` and writes nothing into `state`. REQUIRED property (name not prescribed): through `execute()` with a two-entry plan and `starting_number` 6, the return EQUALS that dict with the resolved paths of `MILESTONE_6.md` and `MILESTONE_7.md`, and a `state` passed with no `"milestones_content"` key still holds none after the call.
    *Must-carry (amendment #605):* the INDEX row pattern is the contract's literal, `_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")`: one literal space on each side of the number, never `\s*`.
    *Must-carry (amendment #574):* both INDEX counts are grouped. REQUIRED value (name not prescribed): with a human message of 1234 characters and an excerpt of 1500 characters, the row's fourth and fifth cells are `1,234` and `1,500`.
    *Must-carry (amendment #583):* step 1b, the run's warnings record, with §4.3.4.5 step 1b's values copied. Module level: `_WARNINGS_FILENAME = "WARNINGS.md"` and `class _WarningsRecord(logging.Filter)`, writing `Path(project_context) / ".ai" / "synthesis" / _WARNINGS_FILENAME` in append mode. After step 1, `execute()` makes `record = _WarningsRecord(project_context, directive_path.name)` and calls `logger.addFilter(record)`. Steps 3 to 9f and the `LSE wrote` line run in a `try`: `except BaseException as exc:` calls `record.close(exc)` and re-raises; `finally:` calls `logger.removeFilter(record)`; after the `try`, `record.close(None)`. The heading is `## <directive file name>` and a blank line. Each record of level WARNING or above is one line `- <rendered message>`, each newline in it followed by two spaces; an unrenderable message is written as its `msg`. `filter` returns `True` for every record. The closing line is `<n> warning(s).` or `Stopped by <exception type name> after <n> warning(s).`, after a blank line when n is above 0, and followed by one. A write passes over an `OSError` or a `ValueError`. Every write creates `.ai/synthesis/` when it is absent. A filter, not a handler: a handler would end the last-resort output, the terminal's only copy. REQUIRED values (names not prescribed), each its own test. The directive file is named `SD_01_X.md`.
    (1) A run whose step-6c sweep logs `quiet` at INFO (the module logger set to INFO), `first %s` with `one` at WARNING and `second\nline` at ERROR leaves the file exactly `## SD_01_X.md\n\n- first one\n- second\n  line\n\n2 warning(s).\n\n`, and all three records still reach `caplog`.
    (2) A warning is in the file before the run ends: a composer that reads the file after a step-6c warning `early` reads exactly `## SD_01_X.md\n\n- early\n`.
    (3) A clean run leaves `## SD_01_X.md\n\n0 warning(s).\n\n`.
    (4) A run stopped at step 7 by a `RuntimeError` after one warning `w` leaves `## SD_01_X.md\n\n- w\n\nStopped by RuntimeError after 1 warning(s).\n\n`. One stopped by `asyncio.CancelledError` with no warning leaves `## SD_01_X.md\n\nStopped by CancelledError after 0 warning(s).\n\n`. One stopped at step 3 by a `RuntimeError` leaves `## SD_01_X.md\n\nStopped by RuntimeError after 0 warning(s).\n\n`. Each exception is re-raised as the same object.
    (5) A second run, of `SD_02_Y.md`, appends its own section after the first's, which it keeps.
    (6) After a run returns, and after one raises, a warning logged on the module logger is not written, and no `_WarningsRecord` remains in `logger.filters`.
    (7) With `WARNINGS.md` a directory, the run returns its usual result and its warning still reaches `caplog`.
    (8) A WARNING record whose message `x %d` has the argument `"not a number"` is written as `- x %d`, and `filter` returns `True`.
    (9) A run refused at step 1, by a missing `directive_path` or an empty `directive`, creates no `.ai` directory.
    (10) With `.ai/synthesis/` removed after the record is constructed, `close(None)` makes the directory again and leaves the file exactly `0 warning(s).\n\n` (amendment #593): every write creates it, not only the first.

19. **M19 - Plan CLI + Carry Check CLI (Covers Contract §4.5 + §4.6).**
    **(A) Plan CLI (§4.5).**
    Implement `plan.py` in `modules/orchestrator/scripts/plan.py` per §4.5 —
    `parse_arguments` / `validate_inputs` / `bootstrap_project_directory` /
    `load_context` / `initialize_graph_state` (the SOLE full-state-init
    constructor, Amendment #61) / `run_dry_run` / `run_planning_workflow` / `main`.
    `run_planning_workflow` imports `LSEAgent` and `log_calls_to_stderr` (from `app.core.llm_factory`) INSIDE its body,
    calls `log_calls_to_stderr()` before the repository opens (the dry run never does), and
    awaits `LSEAgent().execute(state)` after the thread is created; there is no graph.
    REQUIRED test (by property): with `app.core.agents.engineering.LSEAgent` patched, a
    successful `run_planning_workflow` constructs the patched class once, with no arguments,
    and awaits its `execute` once with the state whose `metadata["thread"]` is the created thread.
    REQUIRED test (amendment #472, by property): with the switch patched by an autouse fixture,
    the dry run leaves it uncalled and the real run calls it exactly once.
    §4.5 carries the load-bearing literals — the full-state-init dict, the
    `directive`-content producer half of the GF1 pair, the `thread_uuid` metadata
    pin, the no-`ThreadRepository`-in-init proscription, **the thread create+persist
    pin (amendment #77): `run_planning_workflow` does `thread = await repo.create()`
    (persists) and passes it into `initialize_graph_state(context, thread)` — do NOT
    create `Thread()` inline (unpersisted UUID → SD-03b `repo.read` thread-not-found);
    **the enforcing detector — REQUIRED test `test_emitted_uuid_roundtrips_against_persisted_value`:
    assert `repo.read(emitted_uuid) is not None` with an inline-`Thread()` negative control.
    A same-value `str(thread.UUID)`-vs-itself comparison with no DB read-back does NOT enforce
    persistence and is insufficient (it passes for an inline thread too)**,
    **the canonical thread-DB filename `threads.db` — the three-tier `_resolve_db_path()`
    resolver MUST resolve to `{root}/data/threads.db` at ALL THREE tiers (env
    `DELTA_FRAMEWORK_ROOT` → `/app` → `cwd`); do NOT emit a per-project
    `data/{project_name}/threads.db` nor any path under the target project. The SD-01 §4.4
    `ThreadRepository` constructor default is this SAME literal `threads.db`, deliberately:
    filling an elided filename from the nearest visible literal then yields the RIGHT answer,
    so the cde-40-9 F-1 trap is closed BY CONSTRUCTION rather than by a proscription.
    This DB path is the cross-directive
    shared fact C-009 (`blueprints/contracts/INTERFACE_CONTRACTS.md`) that SD-03b's Foreman
    reads back via `repo.read({emitted_uuid})`; an elided filename here ships a Plan CLI that
    persists the thread row into a DB the Foreman never opens → the emitted UUID misses on
    `repo.read` and EVERY thread-status write across the Foreman run is silently discarded
    (`@incident: cde-40-9 F-1` — MILESTONE_19.md elided the filename; the implementer filled
    the silence with the constructor default from the nearest visible literal)**,
    `load_dotenv()` at module top, the check-order pin,
    **the project-name regex `^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z` which MUST
    ACTUALLY reject `.`/`..`/`...`/leading-dot (`@incident: cde-41-3 build-review J-2` —
    the old `^[A-Za-z0-9._-]+$` listed `..` disallowed but admitted it; `--build ..`
    resolved via `.absolute()` to the framework root; byte-identical to foreman.py per
    C-013; REQUIRED negative test enumerates `..`/`.`/`...`/`.hidden`/`a..b`/**`"name\n"`
    (the trailing-newline case — the ONLY input distinguishing `\Z` from `$`, so an
    enumeration without it fails to detect a `$`-anchored regression; `@incident: cde-41-5
    build-review L-6`)** + a canonical-form assertion pinning the exact pattern string)** —
    follow §4.5 verbatim.
    Unit tests per §4.5. `@produces: SD-03/db_path.three_tier_resolution` (filename literal `threads.db`).
    *Must-carry (amendment #241):* `run_planning_workflow` calls `validate_inputs` BEFORE `bootstrap_project_directory`; `validate_inputs` uses `is_file()` (a directory is a missing directive). REQUIRED test, by property (name not prescribed): through `main`, a missing directive returns `1`, its stderr EQUALS `f"Error: Directive file not found: {path}\n"` (by equality: a traceback ends with the same text, so a substring check passes when the `FileNotFoundError` handler is lost), and `data/<project>/` is not created.
    *Must-carry:* the dry run is a coroutine function, written exactly `async def run_dry_run(directive_path, project_name) -> int`, beside `async def run_planning_workflow(directive_path, project_name) -> int`; `main` awaits whichever it calls. Do NOT make `run_dry_run` a sync `def` because its body awaits nothing. REQUIRED test, specified by the PROPERTY it asserts: `inspect.iscoroutinefunction` is true for `run_dry_run`, `run_planning_workflow` and `main`.
    *Must-carry (amendment #283):* four REQUIRED properties. (1) The dry-run test asserts that none of the three is reached: the agent, the LLM client (`create_llm_client` is never called) and `ThreadRepository`. (2) The two `sys.path.insert` calls are unconditional TOP-LEVEL statements of `plan.py`, before the first `app.*` import; neither sits inside an `if`. (3) By `ast` over the top-level statements, `load_dotenv()` comes after the last `sys.path.insert`. (4) `plan.py ... --dry-run` run as a bare file in a subprocess (`cwd` and `DELTA_FRAMEWORK_ROOT` a temporary root) exits 0, prints `[DRY RUN] Project: demo`, and creates `data/demo/.ai/milestones/` there.
    **Budget:** ~600 lines, ~520s.

    *Must-carry (amendment #258):* `plan.py` binds `import app.core.persistence as persistence` and constructs `persistence.ThreadRepository(db_path=…)` — never a `from`-imported `ThreadRepository` — so tests patch `plan_cli.persistence.ThreadRepository`. REQUIRED test, the parent's by name: `test_does_not_construct_thread_repository`.
    *Must-carry (amendment #433):* REQUIRED tests, by value (names not prescribed). (1) An autouse fixture sets `DELTA_FRAMEWORK_ROOT` to `tmp_path` for every plan-CLI test. (2) With `DELTA_FRAMEWORK_ROOT` unset, and again set to `""`, and `plan._app_root_exists` patched to `lambda: True`: `_resolve_db_path() == Path("/app/data/threads.db")` and `_resolve_project_path() == Path("/app/data")`, run from a directory other than `/app` (for example after `monkeypatch.chdir(tmp_path)`; amendment #545). (3) The same two cases with `lambda: False`, after `monkeypatch.chdir(tmp_path)`, resolve under that directory: `tmp_path / "data" / "threads.db"` and `tmp_path / "data"`. The `chdir` is required: the suite runs from `/app`, where `Path.cwd() / "data"` is also the `/app` tier's value. (4) `run_planning_workflow`'s `ThreadRepository.close()` is called exactly once, asserted as a list of calls EQUAL to one entry, both when the run succeeds and when the agent raises; a call counts when `close()` is CALLED, not when it is awaited, so `assert_awaited_once()` is not this test (amendment #457). (5) The bare-file dry run (`plan.py` run as a file in a subprocess) builds its child environment WITHOUT `PYTHONPATH`, because the container's `PYTHONPATH` already holds both `src` trees and would hide a broken `sys.path` insert; it exits `0` and prints `[DRY RUN] Project: demo`. Its subprocess `timeout` is below pytest's `--timeout=20` (amendment #454).
    *Must-carry (amendment #307):* REQUIRED test, by property (name not prescribed): a RELATIVE directive path comes back from `load_context` as an absolute path (§4.5). `load_context`'s `project_root` is the `Path` `(_resolve_project_path() / project_name).absolute()`, never a `str`. REQUIRED value: with `DELTA_FRAMEWORK_ROOT` set to `tmp_path`, `load_context("demo", directive)["project_root"] == tmp_path / "data" / "demo"` (a `str` is not equal to a `Path`).
    *Must-carry (amendment #515):* `initialize_graph_state` returns exactly the five-key dict of §4.5, `project_context` a `str` and no `messages` key. REQUIRED value (name not prescribed): with `context = {"project_name": "demo", "project_root": tmp_path / "data" / "demo", "directive": "the directive", "directive_path": "/x/d.md"}` and `thread = Thread(UUID="AbCdEf-Mixed-Case")`, `initialize_graph_state(context, thread) == {"agent_name": "lead_systems_engineer", "directive": "the directive", "project_context": str(tmp_path / "data" / "demo"), "milestones_content": [], "metadata": {"thread": thread, "directive_path": "/x/d.md", "thread_uuid": "AbCdEf-Mixed-Case"}}`.
    *Must-carry (amendments #507, #519, #605):* `--build` names the build; `--project` is refused at parse, whether or not `--build` is given too, before any input is validated. Two REQUIRED argvs, each raising `SystemExit` with code `2`: `parse_arguments(["--directive", <file>, "--project", "demo"])`, whose error message ends `did you mean --build demo?` and not with argparse's missing-`--build` error; and `parse_arguments(["--directive", <file>, "--build", "a", "--project", "b"])`, whose message ends `did you mean --build b?`; `--help` lists `--build` as a visible option row, a line matching `^  (?:-\w, )?--build(?![\w-])`, never `argparse.SUPPRESS` (amendment #508) (both REQUIRED, by property).
    *Must-carry (amendment #566):* `run_planning_workflow` constructs the `ThreadRepository` BEFORE the `try` whose `finally` closes it. REQUIRED property (name not prescribed): with `persistence.ThreadRepository` patched to raise `RuntimeError("boom")`, `run_planning_workflow` raises that `RuntimeError`, never an `UnboundLocalError` from the `finally`, and `LSEAgent` is never constructed.
    **(B) Carry check CLI (§4.6).**
    Implement `modules/orchestrator/scripts/check_carry.py` per §4.6: `parse_arguments`
    (`--directive`, required), `check_carry(directive_path) -> int` and a sync
    `main(argv=None) -> int`, with `plan.py`'s two module-top `sys.path.insert` statements.
    It calls M17's `_carry_resolutions` and parses no `*Carry:*` line itself.
    *Must-carry:* stderr messages, each followed by `return 1`: `f"Error: Directive file not found: {directive_path}"`, `f"Error: Golden sidecar not found: {golden}"` and `f"Error: {exc}"` for the resolver's `RuntimeError`, with nothing on stdout. Stdout lines: `f"Golden bullet {ordinal}: {ref}"`; `f"  item {number}: {lines} line"`, `lines` when the count is not 1; `f"  WARNING: item {number} is followed directly by an unindented line, which is not carried"` after a lazy item; last, `f"{references} reference(s) resolved, {warnings} warning(s)."`. A warning does NOT change the exit code `0`. Seven REQUIRED properties, each its own test, specified by the property and NOT by a test name:
    (1) A golden whose SECOND bullet holds `*Carry:* §4.3 (1), (3)`, over a contract whose item `(1)` has one indented continuation line: exit `0`, stdout EQUALS `Golden bullet 2: §4.3 (1), (3)`, `  item 1: 2 lines`, `  item 3: 1 line` and `1 reference(s) resolved, 0 warning(s).`, one per line, and stderr is empty.
    (2) An item followed directly by an unindented line prints `1 line`, then its WARNING line, and the summary counts `1 warning(s)`; the exit is `0`.
    (3) An unresolvable reference exits `1`; stderr EQUALS `Error: ` followed by the engine's `Golden bullet …` message and a newline, and stdout is empty.
    (4) A golden with no `*Carry:*` line and no contract file exits `0`, and stdout EQUALS `0 reference(s) resolved, 0 warning(s).\n`.
    (5) A missing directive, then a directive without a golden: each exits `1`, and stderr EQUALS its message.
    (6) The script run as a bare file in a subprocess whose environment has NO `PYTHONPATH` exits `0`. Its `subprocess.run` `timeout` is below pytest's `--timeout=20`.
    (7) Both sidecars are read as UTF-8 (amendment #593): a golden whose bullet holds `*Carry:* §4.3 [Prüfung] 1`, over a contract whose §4.3 holds the group `- **Prüfung** lead` with the item `  1. a`, exits `0`, and stdout holds `Golden bullet 1: §4.3 [Prüfung] 1`.
    *Must-carry (amendment #560):* two REQUIRED values (names not prescribed): in the container, where `/app` is a real directory, `plan.py`'s `_app_root_exists()` is `Path("/app").exists()`, both `True`; and `load_context` keeps the directive as read: a file holding `"# Directive\n\nBuild the thing.\n"` gives `context["directive"]` EQUAL to that string, its trailing newline included.
    *Must-carry (amendment #574):* two REQUIRED properties (names not prescribed): `run_planning_workflow` calls `log_calls_to_stderr()` BEFORE the repository is built, so when it is called no `ThreadRepository` has been constructed; and `bootstrap_project_directory` called twice for the same project returns the same existing directory both times, without raising.

**[END-OF-DIRECTIVE OPERATOR GATE — §7.2 of `SD_03a_Planning_Engine.contract.md`.]**
