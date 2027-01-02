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
    *Settled (amendment #622):* golden M1 tells M1 to assert each hint by key and nothing about the full key set (amendment #244), so M9 normally leaves M1's test as it is. The `if` above covers only an M1 that did otherwise: read M1's test to know which, and either form is accepted without a declaration.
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
    *Must-carry:* three REQUIRED values (names not prescribed): `_normalize_section_id(" § 4.7.1 ") == "4.7.1"` and `_normalize_section_id("§§4.1") == "4.1"`, every leading `§` stripped (§4.3.2, amendment #609), and `_extract_golden_path("## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n") == "body"` — an H1 ends the Golden Path body (§4.3.5).
    *Must-carry (amendment #560):* the Golden Path body ends only at a heading of rank 1–3 (`\n#{1,3} `), so an H4 stays inside it. REQUIRED value (name not prescribed): `"## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n"` → `"body\n#### Sub\nmore"`. `_parse_plan` never joins a non-entry line to the previous entry's scope, indented or not. REQUIRED value (name not prescribed): `_parse_plan("Here is the plan:\n\n1. **M1 - A**: a\n\nThat is all.\n") == [(1, "M1 - A", "a")]`.
    *Must-carry (amendment #613; §4.3.5):* a heading on the line right after `### Golden Path` ends its body. REQUIRED value (name not prescribed): `_extract_golden_path("## Distilled Wisdom\n### Golden Path\n### Pitfalls\nx\n") is None`.
    *Must-carry (amendment #637; §4.3.5):* a `### Golden Path` under a later `##` section is not read, whatever stands between. REQUIRED value (name not prescribed): `_extract_golden_path("## Distilled Wisdom\nintro\n## Other\n### Golden Path\nbody\n") is None`. A check for an H2 only right under the heading passes the case without `intro`.
    *Must-carry (amendment #574):* two REQUIRED tests (names not prescribed): by value, a single `*` marker and a space is stripped like `-`, `_parse_plan("* 5. E — e") == [(5, "E", "e")]`; by property, a missing model fails loud: with `get_default_gemini_model` patched to raise `ValueError`, `LSEAgent()` raises `ValueError`, and no fallback model is set.
    *Settled (amendment #630):* "top level" means unindented. `_parse_plan` reads an entry only on a line with no leading space or tab, so a plan whose every line is indented gives `[]`, and `execute()` then fails on the empty plan. A review accepts that, so it needs no declaration.
    *Settled (amendment #622):* the live planning call with the real persona, and the check that `_parse_plan` returns a non-empty list, are the gate's (§7.2 steps 4–6), not a unit test's. The unit tests stay offline, so no live test is asked for or declared.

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
    *Must-carry (amendment #436):* a list item the strip leaves holding nothing but its marker is dropped whole, for a dash bullet AND for a numbered item. REQUIRED test, by value (name not prescribed): `_strip_produces_tags("keep\n- @" "produces: SD-01/a\n1. @" "produces: SD-02/b\nend") == "keep\nend"` — no orphan `-` and no bare `1.` survives. A dropped line goes with its own line ending, and every kept line keeps its own. REQUIRED value (name not prescribed; amendment #624): `_strip_produces_tags("a\n- @" "produces: SD-01/a") == "a\n"`.
    *Must-carry (amendment #585):* on a tagged line the strip first removes each parenthesised group holding nothing but tags, with the spaces and tabs before it: `_PARENTHESIZED_TAGS_RE = re.compile(r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)")`, then `_PRODUCES_TAG_RE`. A group holding other text keeps its parentheses, and so does `f()`. REQUIRED values (names not prescribed), §4.3.6's seven: `_strip_produces_tags("a guard (@" "produces: SD-01/x). A default\n") == "a guard. A default\n"`; `_strip_produces_tags("call (@" "produces: A/b @" "produces: C/d), then\n") == "call, then\n"`; `_strip_produces_tags("x (@" "produces: A/b and more)\n") == "x (and more)\n"`; `_strip_produces_tags("f() (see 4) @" "produces: A/b\n") == "f() (see 4)\n"`; `_strip_produces_tags("keep\n   (@" "produces: A/b)\nend\n") == "keep\nend\n"`; and, with a space before the closing parenthesis (amendment #593), `_strip_produces_tags("a guard (@" "produces: SD-01/x ). End\n") == "a guard. End\n"`; and, with tags in backticks and a comma between them (`\x60` is the backtick, amendment #598), `_strip_produces_tags("a guard (\x60@" "produces: A/b\x60, \x60@" "produces: C/d\x60). End\n") == "a guard. End\n"`.
    *Must-carry (amendment #247 — cde-42-7 M11 declaration):* `human_content` is §4.3.6's assembled literal, reproduced WHOLE — the `context` block, the excerpt label line, the joins, including the `\n` after `{context}` that puts a blank line before `# Output Instructions` (amendment #256 — cde-42-10 shipped `f"{context}"` and its pinned-literal test locked the missing line in) — not re-derived from `_generate_plan`'s layout. REQUIRED tests, each specified by the PROPERTY it asserts (names are not prescribed), the test file holding its own copy of the literal: (1) with a non-empty excerpt, `human_content` equals the whole assembled literal; (2) with an empty excerpt, `human_content` equals the whole assembled literal of that form, with no `## Contract` heading, excerpt label, fence or Precedence Rule. The excerpt fence is THREE backticks: `f"```markdown\n{contract_excerpt}\n```\n\n"` (amendment #267; a four-backtick fence is a misread of a Markdown escape).
    *Must-carry:* `_PROMPT_CONTRACT` is the module-level literal of contract §4.3.1, byte for byte; the test file holds its own copy of that literal. REQUIRED tests, each specified by the PROPERTY it asserts (names are not prescribed): (1) `_PROMPT_CONTRACT` equals the literal; (2) for EACH of the four arity surfaces (parametrized), exactly one `- ` line names the surface and that line carries its second half — `Acceptance-criteria lists (§7.1)` / `do NOT rewrite them into new per-milestone criteria`; `Numbered case-ladders` / `do NOT merge branches whose outcomes coincide`; `Test-coverage enumerations` / `do NOT compress it to a sentence`; `Tables and file inventories` / `reproduce EVERY ROW, even when only VERIFYING the listed items`; (3) the rendered `human_content` ends with `_PROMPT_CONTRACT`. Do NOT drop a surface's "do NOT …" half; do NOT build the text from fragments at runtime.
    *Must-carry (§4.3.6):* REQUIRED test, by property: a `plan_text` holding `## VERBATIM FIDELITY (CRITICAL)` leaves exactly one occurrence in the plan section, `content[:content.index("# Supplementary Context")]`. The whole message holds two (the plan's and `_PROMPT_CONTRACT`'s); do NOT count over the whole content, and do NOT dedupe.
    **Budget:** ~400 lines, ~300s.
    *Must-carry (amendment #560):* `_render_milestone_prompt` reads and writes no file and calls no LLM, and the tag strip touches only lines that held a tag. Two REQUIRED properties (names not prescribed): with `Path.read_text`, `Path.write_text` and `open` patched to fail, `_render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")` returns a 2-tuple and the client's `generate` is not called; and over a `plan_text` holding a prose line with a tag and a fenced block whose lines end in trailing spaces and tabs, the tagged line loses its tag and every untagged line comes back byte for byte.
    *Must-carry (amendment #605):* four REQUIRED values for tags at a line break (names not prescribed; §4.3.6). A wrapped tag alone on its line leaves two blank lines: `_strip_produces_tags("text\n@" "produces:\nSD-03/x.y\nmore") == "text\n\n\nmore"`. A list marker it leaves survives: `_strip_produces_tags("- @" "produces:\nSD-03/x.y\nnext\n") == "-\n\nnext\n"`. After text, neither the marker nor the bare identifier survives, and the prescription and the next line do: `_strip_produces_tags("Keep the rule. @" "produces:\nSD-03/x.y\nnext\n") == "Keep the rule.\n\nnext\n"`. A mention that ends its line, the marker followed by a closing backtick (`\x60`), is no tag, and the next line keeps its first word: `_strip_produces_tags("ends in \x60@" "produces:\x60\nNext words stay.\n")` returns its input unchanged.
    *Must-carry (amendment #574):* in at least one fixture-A line the `@incident:` tag follows the `@produces:` tag on the SAME line, after prescription text. REQUIRED property (name not prescribed): that line keeps its prescription text and its `@incident:` tag with its identifier.
    *Must-carry (amendment #613; §4.3.6):* five REQUIRED test arms (names not prescribed) through `_render_milestone_prompt`, asserted on the returned human content, each fixture its own call. Fixture A is a `plan_text` AND a `contract_excerpt` that each hold an `@produces:` tag and an `@incident:` tag: (1) no `@produces:` tag of either input survives, identifier included; (2) every `@incident` substring of both does; (3) the prescription text on a stripped line is there verbatim. Fixture B is a `contract_excerpt` with a tag wrapped across a line break: (4) neither `@produces` nor the bare identifier survives, and the prescription does. Fixture C is a `contract_excerpt` with a line that ends in the marker followed by a closing backtick, then a line of prose: (5) that mention and the prose both survive.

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
    *Must-carry — log-line register (amendments #235, #623; contract §4.3 register, ★ rows):* four lines at INFO, copied word for word: `Stage 6.5: loaded contract sidecar %s.` (the contract path) when the contract exists, and one line for the tier taken: `Stage 6.5 Tier 3: routing on golden path sidecar %s.` (the golden path), `Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.` (`directive_path.name`), or `Stage 6.5 Tier 5: no golden path for %s; generating a plan.` (`directive_path.name`, logged before `_generate_plan`). REQUIRED tests, each specified by the PROPERTY it asserts (names not prescribed): one `caplog` test per tier, plus the sidecar line present with a contract and absent without one; the Tier-3 record's `getMessage()` EQUALS `f"Stage 6.5 Tier 3: routing on golden path sidecar {golden_path}."` and the contract record's EQUALS `f"Stage 6.5: loaded contract sidecar {contract_path}."` — by equality, never by a message prefix, which passes with the two paths swapped.
    *Must-carry (amendment #634):* D3 raises before any tier line is logged (§4.3.3 item 7a). REQUIRED value (name not prescribed): with `SD_01.contract.md` present and no `SD_01.golden.md`, the raise leaves exactly one INFO record on the module logger, `Stage 6.5: loaded contract sidecar <contract path>.`, and no `Stage 6.5 Tier` line.
    *Must-carry (amendment #637):* D3 raises for an SD-class directive with neither sidecar (§4.3.3 item 7a). REQUIRED value (name not prescribed): with no `SD_01.golden.md` and no `SD_01.contract.md`, `_derive_stage65_sidecars` raises `RuntimeError` naming `SD_01.golden.md`. A raise that waits on a loaded contract passes every test that writes one.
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
    *Must-carry — log-line register (amendments #235, #623; contract §4.3 register, ★ rows):* two lines, copied word for word. At WARNING, the no-coverage-map fallback: `Stage 6.5: a contract is present but the golden path carries no '(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape and injecting no contract excerpt. An unscoped whole-contract blob is not a substitute for a scoped one — add coverage maps to the golden path to enable scoping.` At DEBUG, the uncovered plan ordinals, as a list in plan order: `Stage 6.5: plan entries %s carry no coverage map and are generated from plan context alone.` REQUIRED test `test_no_coverage_maps_falls_back_with_verbatim_warning`, `test_logs_uncovered_plan_ordinals_in_plan_order`: `caplog` asserts both. The debug line is logged only when an entry is uncovered: REQUIRED, by property (name not prescribed), a plan whose every entry has a coverage map logs no record containing `carry no coverage map`.
    *Must-carry (amendment #236 — the HIGH cde-42-5 defect):* section lists split on `[+,]` (`+` is what every golden writes, this one included); globals and coverage maps share the tokenizer and range rules. The tokenizer is module-level, and M18's gate-sections sweep calls it too (amendment #518). REQUIRED tests `test_globals_plus_separator_leads_every_list`, `test_coverage_map_plus_and_comma_separators` with `+` fixtures: `**Global sections:** §1 + §2` → `["1", "2"]` leading every list; a coverage-map payload `§4.8.1 + §4.8.2, §4.10` → exactly `4.8.1`, `4.8.2`, `4.10` after the globals, each three-level id whole, never cut to `4.8` (amendment #448). (Write example maps in this golden as bare payloads, never inside the parenthesised marker: the parser attributes every marker to the bullet above it — amendment #238.)
    *Must-carry (amendment #623):* three module constants, exactly: `_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")`, which opens a bullet on an unindented line and which M17 calls; `_SECTION_TOKEN_RE = re.compile(r"§?\d+(?:\.\d+)*")`, which takes the ids of a chunk with no dash; and `_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")`.
    *Must-carry (amendment #593):* an empty chunk between or after separators yields no section id. REQUIRED value (name not prescribed): `_compute_scope_map([], "c", "**Global sections:** §1 ++ , §2 ,\n1. B (Covers Contract §4.3 ++ ,)") == {1: ["1", "2", "4.3"]}`.
    *Must-carry (amendment #239):* ranges vary only the LAST component and an end without a head inherits the start's — payload `§1-§3` → `1, 2, 3`; `§4–6` → `4, 5, 6`; `§4.7.1-3` → `4.7.1, 4.7.2, 4.7.3`; malformed only when the END carries a head different from the start's (`§4.7-§5.2`; `§4-5.2` → `4, 5.2`; and `§4-5.7` → `4, 5.7`, never `4, 5, 6, 7`: a start with no head counts as different — amendments #241, #624), a tail is non-integer, or end < start (`§4.7.3-4.7.1`) → both endpoints; the head is the start's WHOLE head, so `§4.3.1-4.4` → `4.3.1, 4.4` (the one input that tells the whole-head rule from a partial-prefix comparison). "Shared prefix" is NOT a shared dotted parent. REQUIRED tests `test_range_expansion`, `test_malformed_and_non_id_dash_chunks_yield_both_parts`: those eight inputs.
    *Must-carry (amendment #256 — cde-42-10 M13 declaration):* a dash chunk splits on EVERY dash, and empty parts drop; only a chunk of exactly two parts is a candidate range — `§4.1-4.2-4.3` → `4.1, 4.2, 4.3`, `§4-` → `4` (cde-42-10 split at the first dash, which left `4.2-4.3` for the slicer to raise on). REQUIRED: both cases in `test_malformed_and_non_id_dash_chunks_yield_both_parts`.
    *Must-carry:* a section id is a WHOLE match of `_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")` with `fullmatch`; a range endpoint that is not one (`§4.1 re-run` → `4.1 re`, `run`) yields both parts, each normalised by `_normalize_section_id` (surrounding whitespace and every leading `§` stripped), never raw and never raising.
    *Must-carry (amendment #555):* a dash chunk where either part is not a section id yields both parts, normalised. REQUIRED values (names not prescribed): `§2 — always in scope` → `["2", "always in scope"]`, `see note — later` → `["see note", "later"]`, `§4.1 re-run` → `["4.1 re", "run"]`. `plan_entries` is read tolerantly: REQUIRED property (name not prescribed), `plan_entries=None`, and a list holding an entry that is not a sequence and an entry whose first element is not an int, each return the normal scope map. Only an `int` counts: `"2"` and `2.0` are skipped, never converted (amendment #618). REQUIRED value (name not prescribed): with a golden that covers bullet 1 only, `plan_entries` of `[("2", "t", "d"), (2.0, "t", "d"), (3, "t", "d")]` logs the uncovered-ordinals line with the list `[3]`.
    *Must-carry (amendment #630):* `plan_entries` never filters the scope map; it only feeds the uncovered-ordinals line. REQUIRED value (name not prescribed): a golden with a globals header that covers bullets `1` and `4`, with `plan_entries` holding entry `1` only, gives a map with exactly the keys `1` and `4`.
    *Settled (amendment #630):* the name of the module-level section tokenizer is this milestone's to choose. M18 reads the name from the module. Its shape is fixed: the payload string in, the normalised ids out as a list, in declaration order, ranges expanded and repeats kept. The end of a range that expands to nothing is yielded normalised, with or without its start's head (`§4.7.3-1`). None of this needs a declaration or an operator review.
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
    *Must-carry (amendment #636):* a deeper child stays in the span at every level, a listed `##` section included (§4.3.4.2). REQUIRED value (name not prescribed): listing `4` over `"## 4 E\ne\n### 4.1 S\ns\n## 5 N\nn\n"` gives the excerpt `"## 4 E\ne\n### 4.1 S\ns"`, the numbered `###` child kept. A boundary that never goes above `###` passes every `###` and `####` test and drops it.
    *Must-carry (amendment #560):* two REQUIRED values (names not prescribed): a chunk loses only the newlines at its ends, so listing `1` over `"## 1 A\n    indented line\n\n\n## 2 B\nb\n"` gives exactly `"## 1 A\n    indented line"`; and overlapping spans merge to the LARGER end, so listing `["4.3", "4.3.4.2"]` over `"## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl\n## 7 G\ng\n"` gives the one chunk `"## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl"`.
    *Must-carry (amendment #613; §4.3.4.2):* an unlisted ancestor with no heading in the contract contributes nothing and does not raise. REQUIRED value (name not prescribed): listing `4.3.4.2` over `"## 4 E\ne\n#### 4.3.4.2 L\nl\n"` gives exactly that text without its final newline.
    *Settled (amendment #622):* the `%d-heading` count is the number of `_CONTRACT_HEADING_RE` matches over the masked text, the text the slicing matches; a call that raises logs nothing. Both points follow from the rules above, so they need no declaration.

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
    *Must-carry:* the `existing_nums` scan keeps only names matching the C-012 literal `^MILESTONE_(\d+)\.md$` and reads the number from group 1. The match is `fullmatch`: `match` with `$` also accepts a name that ends in a newline (amendment #618; REQUIRED value: beside `MILESTONE_1.md`, a file named `MILESTONE_4.md\n`, its name ending in a newline, leaves `starting_number` at 2). REQUIRED test, specified by the PROPERTY it asserts: beside `MILESTONE_1.md`, the near-misses `MILESTONE_3_old.md`, `MILESTONE_3x.md` and `MILESTONE_3.md.bak` leave `starting_number` at 2.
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
    *Must-carry (amendment #644):* a REQUIRED value (name not prescribed): through `_generate_with_retry`, a first result with the text `cut off`, `finish_reason="LENGTH"`, `output_tokens=5` and `reasoning_tokens=2`, followed by a valid `STOP` result, raises `_NoRetryError` whose message holds `(finish_reason=LENGTH)`, with `generate` called once and no warning logged: a `LENGTH` cut-off is never retried.
    *Settled (amendment #622):* the name of the transport-error tuple is the builder's. It is private, and the tests name the exception types, not the tuple, so a review accepts any name without a declaration.

17. **M17 - Run-Level Warning Sweeps + the Carried Text (Covers Contract §4.3.4.6 + §4.3.4.7).**
    Build the warning sweeps that `execute()` will call, and the window projection they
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
    (f) `_read_whole_for_sweep`, the whole-file guarded read that (g) and (h) use.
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
    *Must-carry (amendment #618):* the absence detectors' fixtures, by value, one case each; do NOT invent your own. `_scan_absence_prescriptions` returns exactly the line for each of, alone: `The module contains no stubs.`; `The module contains no method declarations.`; ``The class does not declare `foo`.``; ``The class does not define `foo`.``; `No later method is declared here.`; `The file does not contain any stubs.`; ``Do not declare `_one`.``; ``Do not stub `_one`.``; ``You must not declare `_one`.``; ``Do not declare `execute`.``; ``Do not declare `execute()`.``. It returns `[]` for `The module contains no stubs` followed by each of: ` (inspection-only).`; `; no test asserts absence.`; `; do not assert absence.`; `; do not assert the absence.`; `, verified by inspection.`; `, verified by code inspection.`; `, verified by review inspection.`; `: do NOT write tests asserting that they are absent.` And step 6c reads a single-quoted literal too: over a text holding a `re.compile` call whose single-quoted raw string has a tag in it (build the marker by concatenation), `_strip_casualties` returns that literal.
    *Must-carry (amendment #258):* R3's guard also matches `no_placeholder`; the absence guard accepts "verified by review inspection". REQUIRED tests, the parent's by name: `test_an_absence_verified_by_review_inspection_is_guarded`; and one specified by the PROPERTY it asserts (name not prescribed; amendment #432): a line that cites, in backticks, the test named test_no_placeholder_function_bodies and says it asserts none raises NotImplementedError is not a pin — `_scan_placeholder_pins` returns `[]` for it.
    *Must-carry (amendment #283):* each of the three step-9a warnings (absence, placeholder, scoped absence) is asserted by its FULL rendered message, the parenthesised reason included, not by its opening words.
    *Must-carry:* `_scan_absence_prescriptions` APPENDS the first R2 line to the R1 hits, never in place of them, and only when the guard matches nowhere in the whole text. REQUIRED test, specified by the PROPERTY it asserts: an unguarded text holding one R1 line and, later, one R2 line returns both lines, the R1 line first. R2 matches a WHOLE backticked name only: its literal ends `` ?`") `` — the backtick before the quote is part of the pattern. REQUIRED test, specified by the PROPERTY it asserts: a prohibition on declaring `` `_finalize_plan` `` is an R2 hit, and one naming `` `execute_command_in_container` `` or `` `_finalize_plan(self, plan_entries)` `` is not.
    *Must-carry (amendments #431, #584):* `_golden_bullets` (item (e)) opens a bullet only on an UNINDENTED `_GOLDEN_BULLET_RE` line, and runs it over EVERY following line, indented or not, until the next opening or a raw line starting `#` or `**[`. Do NOT skip indented lines: every shipped golden indents its bullet bodies. REQUIRED values (names not prescribed; the exact inputs are §4.3.4.7 function 2's): `_golden_bullets("1. One\n   continues\n") == {1: "1. One\n   continues"}`; `_golden_bullets("1. One\n  2. nested\n") == {1: "1. One\n  2. nested"}`, an indented numbered line opening no bullet; `_golden_bullets("1. One\n**[G]** g\n") == {1: "1. One"}`, the `**[` line arriving while bullet 1 is open, with no heading before it; and `_golden_bullets("") == {}`. Openings are matched line by line on `_mask_code(golden_text)`, and the text is copied from the golden itself, so a numbered line inside a code fence opens no bullet (amendment #630): REQUIRED value, `_golden_bullets("1. One\n```\n1. x\n2. y\n```\n   end\n") == {1: "1. One\n```\n1. x\n2. y\n```\n   end"}`.
    *Must-carry (§4.3.4.6):* the 9a sweep reads each existing path through one guarded read, and the 9e and 9f sweeps through its whole-file twin, `_read_whole_for_sweep`, the same guard, that catches `OSError` and `ValueError`, logs `Could not read %s for the warning sweep: %s`, and skips to the next path; a sweep never raises. REQUIRED tests, by property, one per sweep: a four-file window whose first file is not valid UTF-8, whose second is a directory and whose fourth does not exist logs that line for the first two, nothing for the fourth, and still reports the third file. A missing or unreadable file is skipped.
    *Must-carry (amendment #464):* the carried text, §4.3.4.7's literals copied: `_CARRY_HEADING = "## Carried from the directive"`; `_CARRY_PREAMBLE` is exactly "The text below is the directive's own, copied verbatim. Where it and the specification above differ, the text below governs. Each numbered case below is a test of every clause it states; a line above that names a case by number points to it and does not restate it." (amendment #570), and a REQUIRED test reads it by value in a file `_append_carries` wrote; `_CARRIED_FROM_PREFIX = "*From the contract: "`, the head of each resolved block; `_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")`; `_CARRY_REF_RE = re.compile(r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")`; `_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")`; `_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")`; `_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")`; `_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")`. A group label matches at the start of the bold lead, followed by neither a word character nor `-`, and exactly one group may match. An item runs over the blank lines and the lines indented deeper than its marker. An unresolvable reference raises `RuntimeError(f"Golden bullet {ordinal} carries an unresolvable reference {ref!r}: {exc}.")`, never an empty append. `_append_carries` writes `f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}\n\n{carried[i]}\n"`, where `content` is the file's text with trailing newlines stripped, `.rstrip("\n")` (other trailing whitespace and leading whitespace are kept), to each existing path with non-empty text, unlinks the whole window on any exception and re-raises (an unlink's `OSError` passed silently and the next path still unlinked, so the original exception is the one re-raised; amendment #559), and logs `Appended the directive's own text to %d milestone file(s) under '%s'.` when it appended. `_resolve_carry_ref` joins the requested items, each once and in the order written, by a single `\n`, and joins its three parts (the `*From the contract: {ref}*` line, the lead, the items) by a blank line. REQUIRED properties, each its own test, tested directly on the functions (names not prescribed): (a) a bullet with `*Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)` over a contract whose Executor group has a lead, items 1 to 3 and lettered sub-items under item 2 (one after a blank line) appends, byte for byte: the bullet, the `From the contract` line, the lead, items 3, 1 and 2 in that order with their sub-items, item 3 once, then the second ref's line and its two items, and no other item; (b) a section item keeps its indented continuation and stops at a following unindented paragraph, and the section's intro is not copied; (c) `_carry_appendices` raises `Golden bullet 1 carries an unresolvable reference {ref!r}: {exc}.`, `{exc}` the resolver's own message, for each of: a missing section, a missing group, an ambiguous group (`[Tier]` over `Tier 1 …` and `Tier 1b …`), a missing item, mixed styles, a backwards range, a word for a number, and a ref without `§`; (d) `[Tier 1]` copies the `Tier 1 extraction` group and nothing of `Tier 1b extraction`, and two groups led by `Executor` raise; (e) with `MILESTONE_1.md` reading `keep` and the write of the window's second file raising, once `OSError` and once `KeyboardInterrupt`, `_append_carries` re-raises, both window files are gone and `MILESTONE_1.md` still reads `keep`; (f) with three window files, the append to the third raising `KeyboardInterrupt` and the unlink of the first raising `OSError`, `_append_carries` raises `KeyboardInterrupt`, the second and third files are gone, and no WARNING is logged.
    *Must-carry (amendment #634):* the whole appendix is cleaned, the routed contract text as well as the bullet (§4.3.4.7 item 9). REQUIRED value (name not prescribed): over the contract `"## 4 S\n(1) rule (amendment" " #12: why) here @" "produces: x.py\n(2) other\n"` and the bullet `"1. Build it.\n   *Carry:* §4 (1)"`, the appendix EQUALS the bullet, a blank line, `*From the contract: §4 (1)*`, a blank line and `(1) rule here`. Do NOT clean the bullet alone before the join.
    *Must-carry:* `_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")`. `_carry_items` also returns the set of lazy items: an item whose ending line comes right after a non-blank item line and does not match `_LIST_BREAK_RE`. `_resolve_carry_ref` returns `(text, [(number, line count, lazy), …])`. `_carry_resolutions(golden_text, contract_text)` is the one resolver: it maps every bullet ordinal to its `(ref, text, items)` list, empty when the bullet routes nothing, and raises the `Golden bullet …` `RuntimeError`; `_carry_appendices` builds each appendix from it, and parses no `*Carry:*` line itself. It gives EVERY bullet ordinal an appendix, a bullet with no `*Carry:*` line included: that appendix is the bullet alone (amendment #615). REQUIRED value (name not prescribed; the expected text written out, not built by the function): `_carry_appendices("1. One\n   plain\n", "") == {1: "1. One\n   plain"}`. REQUIRED property, tested directly (name not prescribed): over a section whose item `(2)` is followed directly by an unindented line and whose item `(3)` is followed by a blank line and a paragraph, `_carry_resolutions` gives `(2, 1, True)` and `(3, 1, False)`, and an item followed directly by the next marker is not lazy.
    *Must-carry:* a ref naming items a group lacks raises `ValueError` with the missing numbers joined by `, `: items 3, 8 and 9 of a group holding 1–3 → `"no item 8, 9 there"`, never `"no item [8, 9] there"`. REQUIRED value (name not prescribed).
    *Must-carry (amendment #555):* the resolvers' other `ValueError` messages, by value (`str(exc)` EQUALS the message): `_parse_carry_items` raises `"{part!r} is not an item number or range"` for a part that is not a number or range, `"{part!r} runs backwards"` for a range that runs backwards, and `"it mixes (n) and n items"` for a spec that mixes the two styles; `_resolve_carry_ref` raises `"it is not of the form §<section> [<group>] <items>"` when the ref does not parse and `"the contract has no §{section}"` when the section is missing; `_contract_group` raises `f"{count} groups led by [{label}], not one"` unless exactly one line matches. `_carry_resolutions` wraps each message unchanged as `{exc}` in its `Golden bullet …` `RuntimeError`.
    *Must-carry (amendment #630):* a REQUIRED value (name not prescribed). A section id is compared whole: `_contract_section("## 10 B\nb\n", "1") is None`.
    *Settled (amendment #630):* the two sweeps' line lists hold one entry per hit, so a line with two phrases appears twice; no caller uses them. An item's lazy flag is set only when its ending line is part of the text the items are read from. A labelled group ends before the first unindented line, so its last item is not lazy, and the last item of a section read without a label can be; only `check_carry.py` reads the flag, for its warning. Both are as this directive wants them, so neither needs a declaration or an operator review.
    *Settled (amendment #622):* `_parse_carry_items` returns the items as written, a repeat included (`"3, 1–3"` gives the item list `[3, 1, 2, 3]`), and `_resolve_carry_ref` keeps each item once, in the order of its first appearance. Whether the scan helpers strip a line is the builder's, except where a rule above says `strip`.
    *Must-carry:* an item's line count is its text's `\n` count plus one, so a blank line inside the item counts. REQUIRED value (name not prescribed): an Executor group whose item 2 is its marker line, one lettered sub-item, a blank line and a second lettered sub-item gives `_resolve_carry_ref("§7.1 [Executor] 2", contract)` the triples `[(2, 4, False)]`; a count of non-blank lines (3) fails.
    *Must-carry:* `_contract_section` ends a section at the start of the next NUMBERED heading (`_CONTRACT_HEADING_RE`) of the same or a higher level; an unnumbered heading at any level stays inside. REQUIRED value (name not prescribed): `_contract_section("## 4 A\nx\n## Notes\ny\n## 5 B\nz\n", "4") == "x\n## Notes\ny\n"`; an end search over every heading returns `"x\n"`.
    *Must-carry (amendment #512):* `_carry_items` makes each item its lines joined by `\n`, trailing whitespace stripped; the first item with a number wins. REQUIRED value (name not prescribed): over the contract `"## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"`, `_resolve_carry_ref("§4.3 (1)", contract)` returns `("*From the contract: §4.3 (1)*\n\n(1) alpha\n    more", [(1, 2, False)])`; dropping only blank edge lines keeps the trailing spaces and tab, and fails.
    *Must-carry (amendment #618):* REQUIRED values (names not prescribed): over a contract section §4.3 with items `(1)` and `(2)`, a bullet with the lines `*Carry:* §4.3 (1); ; §4.3 (2)` and `*Carry:* §4.3 (2)` resolves to the refs `§4.3 (1)`, `§4.3 (2)`, `§4.3 (2)`: the empty reference is skipped, and every carry line counts; and the `RuntimeError` of an unresolvable reference has a `ValueError` as its `__cause__`; over a contract that first shows a fenced block holding the line `## 4 X`, and then the heading `## 4 A` with the body `z`, `_contract_section(contract, "4") == "z\n"`; `_signatures("def\nf() -> int\n") == [(2, "f", "int")]`, the NAME's line; and a sentence that names the carry heading is not the heading's line: `_unnegated_phrases("the earliest of a\nSee ## Carried from the directive below: NOT the earliest of x.\n", "") == []` (amendment #630), and `_contradicted_signatures("\x60f() -> str\x60, see ## Carried from the directive below: \x60f() -> int\x60\n", "") == []` (`\x60` is the backtick; amendment #624). Two items on adjacent lines stay two items, and the first is not lazy.
    *Must-carry (amendment #542):* `_contract_group`'s group is its lead line and every following line that is blank or indented; the first unindented non-blank line ends it. `_carry_items`' depth is the smallest indent among the requested markers, and only markers at that depth open items. `_carry_appendices` joins the bullet and each resolution by a blank line. Three REQUIRED values (names not prescribed; the first is amendment #558's): `_contract_group("- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n", "Executor")` raises nothing and its first two lines are `["- **Executor** two.", "  1. b"]`, since a label followed by `-` is not a match; `_contract_group("Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\nUnindented paragraph\n- **Other** x\n", "Executor") == ["- **Executor** lead line", "  (1) alpha", "  (2) beta"]`; `_carry_items("lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n", True) == (["lead", "  (1) deep one"], {2: "(2) shallow two", 3: "(3) shallow three"}, set())`.
    *Must-carry (amendment #637; §4.3.4.7 properties 16 and 17):* two REQUIRED values (names not prescribed). Over `"## 4 A\n1. a\n2. b\nplain\n3. c\n"`, a bullet carrying `§4 2` resolves to the triples `[(2, 1, True)]`: a plain-numbered item is lazy too. `_resolve_carry_ref("§4 (2)", "## 4 A\n(1) a\n\nparagraph\n(2) b\n")` returns `("*From the contract: §4 (2)*\n\n(2) b", [(2, 1, False)])`: an item after a paragraph is still found.
    *Must-carry (amendment #639; §4.3.4.7 item 10, properties 20 and 21):* `_append_carries` cuts a carried heading the planner wrote. For every window path that exists, with or without carried text, it reads the file, strips trailing newlines and splits it on `\n`; at the first line of `_mask_code(content)` that EQUALS `_CARRY_HEADING` (the whole line, so a heading inside a fence or a code span stays) it logs the WARNING `Milestone %d: the planner's output holds the heading '%s' at line %d; the %d line(s) from there on were dropped (only the engine writes that heading).` (`starting_number + i`, `_CARRY_HEADING`, the 1-based line, the count of lines from it to the end) and keeps the lines before it, trailing newlines stripped. A position without carried text gets that text and a newline written back; one with carried text gets the usual append after it. Two REQUIRED values (names not prescribed): with `starting_number` 6, `MILESTONE_6.md` reading `clean\n`, `MILESTONE_7.md` reading `one\n\n## Carried from the directive\ncopy\n\n` and the carried texts `A` and `B`, the count is `2`, each file EQUALS its first line, a blank line, the heading, a blank line, the preamble, a blank line, its carried text and a newline, and the one WARNING reads, in full, `Milestone 7: the planner's output holds the heading '## Carried from the directive' at line 3; the 2 line(s) from there on were dropped (only the engine writes that heading).`; with no carried text, `one\n## Carried from the directive\ncopy\n` becomes `one\n` with the warning for `Milestone 1` at line 2 and 2 lines, while a file holding `## Carried from the directive, in short`, the heading indented by two spaces, and the heading inside a fenced block is left byte for byte and logs nothing.
    *Must-carry (amendment #560):* step 6c warns, per text, its regex-literal casualties before its span casualties. REQUIRED property (name not prescribed): for a plan text whose FIRST line is a span casualty and whose LATER line holds a regex-literal casualty (contract text `""`), the literal warning is logged first and the span warning second, each asserted by its full rendered message.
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
    (2) `_return_type(text, 1)` over: `) -> Dict[str, Any]: x` gives `Dict[str, Any]`; `)->str | None.` gives `str | None`; `) -> logging.Logger and` gives `logging.Logger`; ``) -> Tuple[int, str] | None` `` gives `Tuple[int, str] | None`; `) -> str |` gives `str`; `) -> None. Then` gives `None`; and `) x`, ``) -> ` ``, `) -> ...`, `) -> list[\nstr]`, `) -> list[str`, `) -> str | list[int` and ``) -> list[`str`]`` each give `None`.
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
    (NEVER `enumerate(excerpts.values())`, which shifts every excerpt after a bullet with no coverage map; amendment #397)
    → `starting_number = self._finalize_plan(...)` →
    **`_run_phase2_generation` archives the LSE inputs FIRST (amendment #212):** its first
    statement is `self._archive_lse_inputs(plan_entries, plan_text, excerpts, starting_number,
    project_context)`, writing `.ai/synthesis/SYSTEM.md` (persona, once), one
    `MILESTONE_{N}.prompt.md` per milestone (the Human message as the model receives it, post-strip)
    and `INDEX.md` (N / title / model / prompt bytes / excerpt bytes / sections in slice). BEFORE the
    gather, and NOT swept by the atomic cleanup: the failed run is the one whose inputs matter. The
    five arguments are POSITIONAL, as written. Manifest sections use a letter-suffix-preserving pattern, NOT
    `_CONTRACT_HEADING_RE` (which renders `5.3b` as a duplicate `5.3`). A slice whose headings repeat a section id lists it once, in order (amendment #307); an unsliced row shows `—`. `INDEX.md` accumulates across the per-directive plan runs, merged by `N` and sorted, under the header `| N | title | model | prompt bytes | excerpt bytes | sections in slice |` and the separator row `|---|---|---|---|---|---|` (amendment #264, #266; the model column by amendment #322: `__init__` binds `self._model = get_default_gemini_model()` and builds the client with it, and each row's third cell is `self._model`).
    *Settled (amendment #622):* `INDEX.md`'s bytes beyond its header, separator and rows are the builder's: whether a line that is not a row is kept, and the final newline. The tests read the header, the separator and the rows, so a review accepts either form without a declaration.
    `@produces: SD-03a/LSEAgent.archive_lse_inputs`

    `results = await self._run_phase2_generation(plan_entries, plan_text, excerpts, starting_number, project_context)`
    → `self._check_phase2_results(results, plan_entries, starting_number, project_context)`
    → Return Contract. **Signature pin (`@incident: cde-41-4 build-review K-5`): pin BOTH call
    argument lists — `_run_phase2_generation` is 5-arg and `_check_phase2_results` is 4-arg
    (`starting_number` REQUIRED so its re-glob can compute `{starting_number + i}`); do NOT elide
    to `(...)`, soften with "(or equivalent parameters)", or ship a 3-arg `_check_phase2_results`.**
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
    (§4.3.2) verbatim; mock the rest (test (6) says what it leaves real). Over-implementing siblings' privates collides at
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
    *Must-carry (amendment #609):* the file and heading numbers come from `starting_number + i`, never from the entry's own number.
    *Must-carry (amendment #458):* after a substituting stamp, `_strip_local_label` rewrites that
    heading line's title only: `_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")`
    → one space, then `_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")` → nothing,
    each `count=1`. `### Milestone 10: M1 - Timing` → `### Milestone 10: Timing`; `… Report (M6)` →
    `… Report`. Kept: `M2M Bridge`, `M2-Bridge`, bare `M2`, bare `(M6)`, `M1 - `, `Retry M2 - later`; the body
    and any later `### Milestone` line.
    *Must-carry (amendment #514):* when the title left after both substitutions is blank,
    `_strip_local_label` returns the content unchanged.
    **Proscriptions (cde-42-4 AR Mode-1 F-1 — the §6 line that reached no milestone):** one LLM
    response IS one complete milestone spec. No `with_structured_output()`, no delimiter
    splitting (`<<<MILESTONE_BOUNDARY>>>`), no JSON extraction from markdown, no parsing
    recovery, no fallback chains.
    **Step 9** — the returned `"milestones_content"`, a `List[str]` of absolute paths, ascending.
    (d) **The Return Contract**, partitioned by routing tier (tiers 3/4/5): `execute()` returns a new two-key dict and writes nothing into `state`.
    (e) **Atomic all-or-nothing (`_run_phase2_generation`) + realized-file count check
    (`_check_phase2_results`):** in `_run_phase2_generation` the write loop and the gather-failure
    raise sit in ONE `try`; on ANY exception — a failed generation OR a milestone write that raises
    (`OSError`) — `except BaseException:` unlinks every path in `_run_milestone_paths(...)` and
    re-raises. Each unlink's `OSError` is caught and passed silently, and removal goes on to the next path, so the exception re-raised is always the original (amendment #559). The completeness raise comes before the write loop, so a failed generation writes nothing (amendment #544). After a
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
    The warning names each dark id once, also when the contract uses that id for two headings (amendment #609).
    **Pinned Interfaces (type-2):** `execute()` → each sibling method above; composer →
    `_render_milestone_prompt` (M11) and → `_generate_with_retry` (M16).
    **Budget:** ~200 lines of source, and every test in the numbered list below; ~300s.
    *Must-carry — log-line register (amendment #235; contract §4.3 register, ★ rows):* a generated milestone with no `### Milestone` heading logs `No '### Milestone' heading found to normalize in milestone {number}` — the rendered message carries the number, never a literal `{number}` (amendment #250 — F-8).
    *Must-carry (amendment #241):* `execute()` raises `ValueError` for a missing OR empty `directive`/`project_context`; a gather result is a success only when `isinstance(result, tuple) and len(result) == 2`, a failed one's error entry is `f"{type(result).__name__}: {result}"` for any `BaseException` and `f"invalid result shape: {result!r}"` otherwise, and cleanup unlinks every file in the run's window.
    *Must-carry (amendment #244 — cde-42-7 AR Mode-1 F-6):* `LSE wrote %d milestone file(s) starting at MILESTONE_%d.md.` is logged in `execute()` after step 9f, the last sweep, so AFTER `_check_phase2_results` returns and AFTER step 9c's `_append_carries` — never in `_run_phase2_generation`.
    *Must-carry:* `_check_phase2_results`' re-glob keeps only names matching (with `fullmatch`) the C-012 literal `^MILESTONE_(\d+)\.md$` (compiled once at module scope) and reads each number from group 1 — never a digit search over the name: `MILESTONE_PLAN_SD_03a_Planning_Engine.md` sits in the same directory and a digit search reads it as 3.
    *Must-carry (step 9):* `execute()` CALLS `self._check_phase2_results(results, plan_entries, starting_number, project_context)` after the gather.
    *Must-carry (amendments #246, #250, #256, #328, #466):* `execute()` calls the M17 sweeps at their steps: step 6c `self._warn_strip_casualties(plan_text, contract_text)` after the coverage sweep, passing the WHOLE contract, not the excerpts; step 9a `self._warn_absence_prescriptions(plan_entries, starting_number, project_context)` after step 9c's append; then step 9e `self._warn_negated_phrases(plan_entries, starting_number, project_context, excerpts)`, with step 6b's position-keyed `excerpts` (amendment #586); then step 9f `self._warn_contradicted_signatures(plan_entries, starting_number, project_context, contract_text)`, with the whole contract (amendment #587). Call them; do NOT re-implement them. `execute()` never regenerates a milestone; the one write after generation is step 9c's append.
    *Must-carry (amendment #463):* the coverage sweep skips gate sections. `_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)`. The gate line is searched in the masked golden, `_GATE_SECTIONS_RE.search(_mask_code(golden_text))`, and its payload is on its own line (amendment #597): a gate line in a fenced block, one whose payload is in backticks and one with no payload name no gate. With a gate line, a heading `H` is not reported when a gate id `g` from the golden's `**Gate sections:**` line (read with M13's module-level section tokenizer, then `_normalize_section_id`) (amendment #518) has `H == g` or `H.startswith(g + ".")`. Do NOT exempt an ancestor or a sibling of a gate, and do NOT add gate ids to any slice.
    *Must-carry (amendment #464):* `execute()` resolves the carried text at step 6d, before `_finalize_plan` and any LLM call, with exactly `appendices = _carry_appendices(golden_text, contract_text)` and `carried = {i: appendices.get(entry[0], "") for i, entry in enumerate(plan_entries)}`, and appends it at step 9c, `self._append_carries(carried, plan_entries, starting_number, project_context)`, right after `_check_phase2_results` and before step 9a. Call the M17 functions; do NOT re-implement them.
    *Must-carry (amendment #637):* two REQUIRED values (names not prescribed). The gate line is found on any line: over a contract with §1, §4, §4.1, §4.1.1 and §4.2, a golden whose `**Gate sections:** §4.1` line follows its `**Global sections:** §1` line, with one bullet covering §1, warns exactly `contract sections in no milestone slice: ['4', '4.2'] — prescription the LSE will never see`. The carry references resolve against the contract: with a plan that has no §4, the contract `"## 4 S\n(1) rule\n"` and the golden bullet `"1. **M1 - A**: a\n*Carry:* §4 (1)"`, `MILESTONE_1.md` ends with the bullet, a blank line, `*From the contract: §4 (1)*`, a blank line and `(1) rule`.
    *Must-carry (amendment #639; §4.3.4.7 property 22):* REQUIRED property (name not prescribed): through `execute()`, with the one-bullet golden `1. **M1 - A**: a` and a generation whose text holds the line `## Carried from the directive` followed by more lines, `MILESTONE_1.md` EQUALS the generation up to that line, trailing newlines stripped, followed by the engine's section, and `WARNINGS.md` holds the warning line for milestone 1.
    *Must-carry (amendment #560):* `_generate_milestone` passes the excerpt by keyword, `""` when it is given none and never `None`; INDEX rows sort by `N` as a number.
    *Must-carry (amendment #573):* `async def execute(self, state: GraphState) -> Dict[str, Any]` returns `{"agent_name": "lead_systems_engineer", "milestones_content": [str(p.resolve()) for p in self._run_milestone_paths(plan_entries, starting_number, project_context)]}` and writes nothing into `state`.
    *Must-carry (amendment #605):* the INDEX row pattern is the contract's literal, `_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")`: one literal space on each side of the number, never `\s*`.
    *Must-carry (amendment #574):* both INDEX counts are grouped.
    *Must-carry (amendment #583):* step 1b, the run's warnings record, with §4.3.4.5 step 1b's values copied. Module level: `_WARNINGS_FILENAME = "WARNINGS.md"` and `class _WarningsRecord(logging.Filter)`, writing `Path(project_context) / ".ai" / "synthesis" / _WARNINGS_FILENAME` in append mode. After step 1, `execute()` makes `record = _WarningsRecord(project_context, directive_path.name)` and calls `logger.addFilter(record)`. Steps 3 to 9f and the `LSE wrote` line run in a `try`: `except BaseException as exc:` calls `record.close(exc)` and re-raises; `finally:` calls `logger.removeFilter(record)`; after the `try`, `record.close(None)`. The heading is `## <directive file name>` and a blank line. Each record of level WARNING or above is one line `- <rendered message>`, each newline in it followed by two spaces; an unrenderable message is written as its `msg`. `filter` returns `True` for every record. The closing line is `<n> warning(s).` or `Stopped by <exception type name> after <n> warning(s).`, after a blank line when n is above 0, and followed by one. A write passes over an `OSError` or a `ValueError`. Every write creates `.ai/synthesis/` when it is absent. A filter, not a handler: a handler would end the last-resort output, the terminal's only copy.
    *Must-carry (amendments #630, #641):* a REQUIRED value (name not prescribed), on a `_WarningsRecord` directly: it passes over a `ValueError` as it does an `OSError`, so a WARNING whose message is `"x " + chr(0xD800)`, which UTF-8 cannot encode, raises nothing out of `filter`, which returns `True`.

    *Must-carry (amendment #612) — the REQUIRED tests, all of them.* Each number is a test of its own, or a parametrized one where it says "each", and tests every clause it states. The text above gives rules and names no test. The names are not prescribed. The budget counts source lines only: it is never a reason to leave out a number. `execute()`'s tests MOCK every sibling method it calls, except where a number says "real" (amendments #142, #516); none mocks `_mask_code`.

    The run's inputs and its result:
    (1) `execute()` raises `ValueError` for each of `directive` and `project_context`, for each of: the key absent, `None`, `""` (amendment #241).
    (2) With `directive` and `project_context` given and `metadata` holding no `directive_path`, `execute()` raises `KeyError`, and no sibling method is called (amendment #251).
    (3) A mocked `_parse_plan` returning two entries with the same ordinal makes `execute()` raise `RuntimeError` with ZERO composer calls. Drive it through `execute()`, never by calling `_check_phase2_results` or `_run_phase2_generation` directly: a guard reached only by a direct call can be dead on the real path (`@incident: cde-40-9 F-2`).
    (4) With a two-entry plan and `starting_number` 6, `execute()` returns EXACTLY `{"agent_name": "lead_systems_engineer", "milestones_content": [...]}`, the list holding the resolved paths of `MILESTONE_6.md` and `MILESTONE_7.md` as strings, and a `state` passed with no `"milestones_content"` key still holds none (amendment #573).
    (5) A successful `execute()` calls `_check_phase2_results` exactly once, with the gather's return value, the list the gather received, `_finalize_plan`'s return value (not `1`, so a literal `1` cannot pass) and the state's `project_context`, each asserted by value.

    The excerpt each milestone receives:
    (6) The offset golden (`@incident: cde-41-3 AR Mode-2 J-1`, `cde-41-6 S-3`). Mock ONLY the sidecar derivation and the composer, which records each `contract_excerpt`; the scoping, the slicing and `_finalize_plan` are real. Golden bullets `20` and `21` cover contract sections holding `ALPHA-MARK` and `BETA-MARK`, and `MILESTONE_5.md` exists, so ordinal, position + 1 and file number all differ. File 6 receives `ALPHA-MARK` and not `BETA-MARK`; file 7 receives `BETA-MARK` and not `ALPHA-MARK`; a global section's marker reaches both; an un-mapped section's marker reaches neither. NEVER mock `_finalize_plan` here, by a `return_value` or a `side_effect`: without its real renumbering the defect passes. `@produces: SD-03/LSEAgent.execute.excerpt_rekey_offset_golden_test`
    (7) A three-bullet golden whose middle bullet has no coverage map, with real scoping and slicing: milestone 2 receives `contract_excerpt == ""`, and milestone 3 receives bullet 3's section and not bullet 1's (amendment #397).
    (8) `_generate_milestone(7, "T", "D", "plan", contract_excerpt="X")` calls `_render_milestone_prompt` once with `(7, "T", "D", "plan", contract_excerpt="X")`, passes the rendered prompt and `7` to `_generate_with_retry`, and returns `(7, <its content>)`.
    (9) `_generate_milestone(1, "T", "D", "P")`, called without an excerpt, passes `contract_excerpt=""` by keyword to `_render_milestone_prompt`, never `None` (amendment #560).

    The archive:
    (10) The archive is written before any generation: with a composer that reads the disk, `SYSTEM.md`, `INDEX.md` and every `MILESTONE_{N}.prompt.md` exist when it is first called.
    (11) `_run_phase2_generation` calls `_archive_lse_inputs` with five POSITIONAL arguments, `(plan_entries, plan_text, excerpts, starting_number, project_context)` (amendment #267).
    (12) A later plan appends to the index: archive N = 4, 5 (Alpha, Beta), then N = 6 (Gamma); `lines[0]` is the header, `lines[1]` the separator, and the titles of `lines[2:]` are exactly `["Alpha", "Beta", "Gamma"]`.
    (13) A replanned milestone replaces its row: archive 4 and 5, then 5 again as "Beta again"; the rows are exactly 4 Alpha and 5 Beta again.
    (14) Rows sort by `N` as a number: archiving N = 10 and then N = 9 leaves the rows in the order 9, 10 (amendment #560).
    (15) With `get_default_gemini_model` patched to return `"gemini-test"`, the row's third cell is exactly `gemini-test` (amendments #322, #434).
    (16) With a human message of 1234 ASCII characters and an excerpt of 1500, the row's fourth and fifth cells are `1,234` and `1,500` (amendment #574). The sizes are UTF-8 bytes, `len(text.encode("utf-8"))`: with 1233 `x` and one `é`, and 1499 `y` and one `é`, the cells are `1,235` and `1,501` (amendment #630).
    (17) The sections cell: a slice holding `5.3` and `5.3b` lists both, as two ids; a slice whose headings repeat an id lists it once, in order, `1, 1.1` and never `1, 1, 1.1`; a heading inside a fenced block is not listed; an unsliced milestone shows `—` (amendments #251, #307).

    The files written:
    (18) One response is one milestone: over N plan entries, the primitive mocked to return for each call a body whose first line is `### Milestone {n}: …` and which carries a decoy `### Milestone 99:` line lower down, there are exactly N primitive calls, and each `MILESTONE_{N}.md` equals its call's string byte for byte, decoy intact (amendment #257).
    (19) `_run_phase2_generation` with entries numbered `20` and `21` and `starting_number` `6` writes `MILESTONE_6.md` and `MILESTONE_7.md`, whose first `### Milestone` headings carry `6` and `7` (amendment #609).
    (20) Each leading label form (` - `, ` – `, ` — `, `:`) and the trailing form gives the title stated above, with a body line holding `M1 - … (M6)` and a later `### Milestone 3: M3 - …` line byte-identical (amendment #458).
    (21) Each kept title above is written unchanged after the stamp (amendment #458).
    (22) With `_LOCAL_LABEL_LEAD_RE` patched to `re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+")` (no lookahead), `_strip_local_label("### Milestone 10: M1 - \nbody\n")` returns its input unchanged (amendment #514).
    (23) A generated milestone with no `### Milestone` heading is written unchanged and logs `No '### Milestone' heading found to normalize in milestone {number}`, the rendered message carrying the number (amendments #235, #250).

    A failed run:
    (24) A composer that raises `asyncio.CancelledError` for one milestone, and nothing else (a `RuntimeError` passes an `isinstance(r, Exception)` filter, the bug this test exists to catch): the run raises `RuntimeError` naming the milestone, its error entry exactly `CancelledError: ` (type name, colon, space); no window file is left; and `.ai/synthesis/` keeps every prompt file (amendments #241, #244, #250, #283).
    (25) A generation result that is not a two-item tuple makes the run raise with the entry `invalid result shape: {result!r}` (amendment #241): each of the string `"bad"`, the one-item tuple `(1,)` and the three-item tuple `(1, "x", "y")` (amendment #618).
    (26) When one of two generations raises, the `Incomplete milestone generation` `RuntimeError` propagates and a spy on `_write_milestone` records no call (amendment #544).
    (27) `MILESTONE_1.md` holds `keep`, the plan has three entries, and the write of `MILESTONE_3.md`, the window's second file, raises, each of `OSError` and `KeyboardInterrupt`: `execute()` raises that exception, none of `MILESTONE_2.md`, `MILESTONE_3.md`, `MILESTONE_4.md` exists, and `MILESTONE_1.md` still reads `keep` (amendments #398, #434).
    (28) Over a three-entry plan, the write of the window's third file raises `KeyboardInterrupt` and the unlink of its first file raises `OSError`: `execute()` raises `KeyboardInterrupt`, the window's second file is gone, and no WARNING is logged (amendment #559).
    (29) With window 2–3 and only `MILESTONE_2.md` written, the real `_check_phase2_results` raises naming `3`, `MILESTONE_2.md` is removed, and `MILESTONE_1.md` remains (amendment #434).
    (30) With the window `{3}` and only `MILESTONE_3_old.md`, `MILESTONE_3x.md`, `MILESTONE_3.md.bak` and `MILESTONE_PLAN_SD_03a_Planning_Engine.md` on disk, `_check_phase2_results` raises `Missing expected milestone files: {3}`.

    The coverage warning, each through `execute()` with real scoping:
    (31) Over a contract nested three levels deep, a scope map holding `§4.1` reports neither `§4` nor `§4.1.1`, and reports the uncovered sibling leaf `§4.2`. A flat fixture cannot test the covering rule (`@incident: cde-41-1 B-3`).
    (32) An empty scope map logs no coverage warning.
    (33) A fully covered contract logs no coverage warning.
    (34) An uncovered id that the contract uses for two headings is named once (amendment #609).
    (35) Over a contract with §1, §4, §4.1, §4.1.1 and §4.2, a golden with `**Global sections:** §1`, `**Gate sections:** §4.1` and one bullet covering §1 warns exactly `contract sections in no milestone slice: ['4', '4.2'] — prescription the LSE will never see` (amendment #463).
    (36) Over the same contract and bullet, each of these gate texts before the globals header names no gate and warns `contract sections in no milestone slice: ['4', '4.1', '4.1.1', '4.2'] — prescription the LSE will never see`: `**Gate sections:**` with the next line `4 and 4.1 are described below`; `**Gate sections:** §4` inside a fence; `**Gate sections:**` with §4 written in backticks after it (amendment #597).
    (37) With `**Gate sections:** §7.2` and one bullet covering §7.1, no coverage warning is logged, and the milestone's `contract_excerpt` holds §7.1's text and neither §7.2's nor §7.2.1's (amendment #463).
    (38) Over a contract with §1, §7, §7.1, §7.2, §7.3 and §7.4, `**Global sections:** §1`, `**Gate sections:** §7.1–7.3` and one bullet covering §1 warn exactly `contract sections in no milestone slice: ['7', '7.4'] — prescription the LSE will never see` (amendment #543).

    The sweeps, each through `execute()` with the real sweep, each warning asserted by its FULL rendered message:
    (39) A regex literal the strip would cut, in the contract and not in the plan text, is warned exactly once (amendment #435).
    (40) A contract section no slice lists, holding a line with a code span the strip would alter, warns that line once (amendment #466).
    (41) For each of step 9a's three scans (a written absence prescription, a placeholder pin, a scoped absence), a generated milestone holding a line that scan flags logs that scan's warning, its parenthesised reason included (amendments #246, #283).
    (42) A golden bullet holding `NOT the earliest of the three.` over a generation holding `It runs to the earliest of: a.` logs the step-9e warning for that line (amendment #586).
    (43) A contract stating `` `def run_it(x) -> int` `` over a generation holding ``Write `def run_it(x) -> str`.`` logs the step-9f warning for that line, and the sweep receives the whole contract (amendment #587).
    (44) A clean run with the four methods after step 9 spied on, each spy calling the real method, records EXACTLY `["_append_carries", "_warn_absence_prescriptions", "_warn_negated_phrases", "_warn_contradicted_signatures"]`, and the `LSE wrote` line is logged after the last of them (amendment #531).

    The `LSE wrote` line:
    (45) A clean two-milestone run logs `LSE wrote 2 milestone file(s) starting at MILESTONE_1.md.` (amendment #517).
    (46) No `LSE wrote` line is logged, and `execute()` raises, for each of: a failed gather; the real `_check_phase2_results` finding a planned file missing on disk; an `_append_carries` that raises (amendments #244, #484).

    The carried text, each through `execute()` with the real M17 functions (amendment #464):
    (47) With `MILESTONE_1.md` to `MILESTONE_5.md` on disk and a two-bullet golden whose first bullet holds a `*Must-carry (…):*` label naming an amendment number before the words `keep`, and a `@produces` tag, `MILESTONE_6.md` EQUALS its generation, a blank line, `## Carried from the directive`, a blank line, the preamble, a blank line, and the first bullet with the label and the tag stripped; `MILESTONE_7.md` likewise ends with the second bullet; `MILESTONE_5.md` is untouched.
    (48) A plan with no golden appends nothing: the file EQUALS its generation.
    (49) A `*Carry:*` reference that names no item raises `RuntimeError`, with the LSE never called and no milestone directory created.
    (50) A golden holding `The module contains no stubs.`, over a generation that does not, logs no absence warning, while the appended text holds that line.
    (51) The archived synthesis prompt does not contain the heading `## Carried from the directive`, and the milestone file does.
    (52) A clean three-bullet run logs `Appended the directive's own text to 3 milestone file(s) under '## Carried from the directive'.`

    The warnings record, over a directive file named `SD_01_X.md` (amendment #583):
    (53) A run whose step-6c sweep logs `quiet` at INFO (the module logger set to INFO), `first %s` with `one` at WARNING and `second\nline` at ERROR leaves the file exactly `## SD_01_X.md\n\n- first one\n- second\n  line\n\n2 warning(s).\n\n`, and all three records still reach `caplog`.
    (54) A warning is in the file before the run ends: a composer that reads the file after a step-6c warning `early` reads exactly `## SD_01_X.md\n\n- early\n`.
    (55) A clean run leaves `## SD_01_X.md\n\n0 warning(s).\n\n`.
    (56) A run stopped at step 7 by a `RuntimeError` after one warning `w` leaves `## SD_01_X.md\n\n- w\n\nStopped by RuntimeError after 1 warning(s).\n\n`. One stopped by `asyncio.CancelledError` with no warning leaves `## SD_01_X.md\n\nStopped by CancelledError after 0 warning(s).\n\n`. One stopped at step 3 by a `RuntimeError` leaves `## SD_01_X.md\n\nStopped by RuntimeError after 0 warning(s).\n\n`. Each exception is re-raised as the same object.
    (57) A second run, of `SD_02_Y.md`, appends its own section after the first's, which it keeps.
    (58) After a run returns, and after one raises, a warning logged on the module logger is not written, and no `_WarningsRecord` remains in `logger.filters`.
    (59) With `WARNINGS.md` a directory, the run returns its usual result, compared whole with the dict of (4), and its warning still reaches `caplog`.
    (60) A WARNING record whose message `x %d` has the argument `"not a number"` is written as `- x %d`, and `filter` returns `True`.
    (61) A run refused at step 1, by a missing `directive_path` or an empty `directive`, creates no `.ai` directory.
    (62) With `.ai/synthesis/` removed after the record is constructed, `close(None)` makes the directory again and leaves the file exactly `0 warning(s).\n\n` (amendment #593): every write creates it, not only the first.
    
    The carried text of an offset golden, and two shapes (amendment #618):
    (63) Over golden bullets `20` and `21`, with `MILESTONE_5.md` on disk, `_finalize_plan`, the carry functions and `_append_carries` real and the composer mocked, the carried section of `MILESTONE_6.md` holds bullet 20's text and not bullet 21's, and that of `MILESTONE_7.md` the reverse. A golden that starts at 1 cannot see a wrong key.
    (64) The heading stamp consumes the title of a heading without a colon: a generated `### Milestone 3 - Title` written as milestone 7 starts `### Milestone 7:`, with no title. Do NOT widen the pattern for it.
    (65) In the gather-failure message, `missing_list` holds the failed milestones' FILE numbers and `errors` is a list of strings in plan order: with `starting_number` 6 and the second of three entries raising `ValueError("x")`, the message EQUALS `Incomplete milestone generation: 2/3 succeeded. Missing milestones: [7]. Errors: ['ValueError: x']`.

    What the archive and the sweeps receive (amendment #630):
    (66) For two entries that keep their own ordinals `20` and `21`, with different descriptions and different excerpts, archived with `starting_number` 6, the prompt files are exactly `MILESTONE_6.prompt.md` and `MILESTONE_7.prompt.md`, the rows' first cells are `6` and `7`, and each file EQUALS the human message `_render_milestone_prompt` returns for that file number, title, description, plan text and that entry's own excerpt. An archive that uses the entry's ordinal, drops the description or gives every file one excerpt fails it.
    (67) A title `A | B` stands in the row as it is, the `|` not escaped.
    (68) The case of (42), with the milestone's contract excerpt holding the line `It runs to the earliest of: b.`, logs no step-9e warning: the sweep receives the excerpts.
    (69) With `_derive_stage65_sidecars` mocked to return three different texts, `_finalize_plan` receives the plan text and the string of `metadata["directive_path"]`, and the strip sweep receives the plan text and the contract text; neither receives the golden.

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
    *Must-carry (amendment #241):* `run_planning_workflow` calls `validate_inputs` BEFORE `bootstrap_project_directory`; `validate_inputs` uses `is_file()` (a directory is a missing directive). The negative enumeration holds `a/b`, `a\b`, `a b` and `a:b` as well. REQUIRED values (amendment #637), names not prescribed: `validate_inputs` raises `ValueError` for `a\b` and accepts `1.2.3`, since a digit may lead a name. REQUIRED test, by property (name not prescribed): through `main`, a missing directive returns `1`, its stderr EQUALS `f"Error: Directive file not found: {path}\n"` (by equality: a traceback ends with the same text, so a substring check passes when the `FileNotFoundError` handler is lost), and `data/<project>/` is not created.
    *Must-carry:* the dry run is a coroutine function, written exactly `async def run_dry_run(directive_path, project_name) -> int`, beside `async def run_planning_workflow(directive_path, project_name) -> int`; `main` awaits whichever it calls. Do NOT make `run_dry_run` a sync `def` because its body awaits nothing. REQUIRED test, specified by the PROPERTY it asserts: `inspect.iscoroutinefunction` is true for `run_dry_run`, `run_planning_workflow` and `main`.
    *Must-carry (amendment #283):* four REQUIRED properties. (1) The dry-run test asserts that none of the three is reached: the agent, the LLM client (`create_llm_client` is never called) and `ThreadRepository`. (2) The two `sys.path.insert` calls are unconditional TOP-LEVEL statements of `plan.py`, before the first `app.*` import; neither sits inside an `if`. (3) By `ast` over the top-level statements, `load_dotenv()` comes after the last `sys.path.insert`. (4) `plan.py ... --dry-run` run as a bare file in a subprocess (`cwd` and `DELTA_FRAMEWORK_ROOT` a temporary root) exits 0, prints `[DRY RUN] Project: demo`, and creates `data/demo/.ai/milestones/` there.
    **Budget:** ~600 lines, ~520s.

    *Must-carry (amendment #258):* `plan.py` binds `import app.core.persistence as persistence` and constructs `persistence.ThreadRepository(db_path=…)` — never a `from`-imported `ThreadRepository` — so tests patch `plan_cli.persistence.ThreadRepository`. REQUIRED test, the parent's by name: `test_does_not_construct_thread_repository`.
    *Must-carry (amendment #433):* REQUIRED tests, by value (names not prescribed). (1) An autouse fixture sets `DELTA_FRAMEWORK_ROOT` to `tmp_path` for every plan-CLI test. (2) With `DELTA_FRAMEWORK_ROOT` unset, and again set to `""`, and `plan._app_root_exists` patched to `lambda: True`: `_resolve_db_path() == Path("/app/data/threads.db")` and `_resolve_project_path() == Path("/app/data")`, run from a directory other than `/app` (for example after `monkeypatch.chdir(tmp_path)`; amendment #545). (3) The same two cases with `lambda: False`, after `monkeypatch.chdir(tmp_path)`, resolve under that directory: `tmp_path / "data" / "threads.db"` and `tmp_path / "data"`. The `chdir` is required: the suite runs from `/app`, where `Path.cwd() / "data"` is also the `/app` tier's value. (4) `run_planning_workflow`'s `ThreadRepository.close()` is called exactly once, asserted as a list of calls EQUAL to one entry, both when the run succeeds and when the agent raises; a call counts when `close()` is CALLED, not when it is awaited, so `assert_awaited_once()` is not this test (amendment #457). (5) The bare-file dry run (`plan.py` run as a file in a subprocess) builds its child environment WITHOUT `PYTHONPATH`, because the container's `PYTHONPATH` already holds both `src` trees and would hide a broken `sys.path` insert; it exits `0` and prints `[DRY RUN] Project: demo`. Its subprocess `timeout` is below pytest's `--timeout=20` (amendment #454).
    *Must-carry (amendment #307):* REQUIRED test, by property (name not prescribed): a RELATIVE directive path comes back from `load_context` as an absolute path (§4.5). `load_context`'s `project_root` is the `Path` `(_resolve_project_path() / project_name).absolute()`, never a `str`. REQUIRED value: with `DELTA_FRAMEWORK_ROOT` set to `tmp_path`, `load_context("demo", directive)["project_root"] == tmp_path / "data" / "demo"` (a `str` is not equal to a `Path`).
    *Must-carry (amendment #515):* `initialize_graph_state` returns exactly the five-key dict of §4.5, `project_context` a `str` and no `messages` key. REQUIRED value (name not prescribed): with `context = {"project_name": "demo", "project_root": tmp_path / "data" / "demo", "directive": "the directive", "directive_path": "/x/d.md"}` and `thread = Thread(UUID="AbCdEf-Mixed-Case")`, `initialize_graph_state(context, thread) == {"agent_name": "lead_systems_engineer", "directive": "the directive", "project_context": str(tmp_path / "data" / "demo"), "milestones_content": [], "metadata": {"thread": thread, "directive_path": "/x/d.md", "thread_uuid": "AbCdEf-Mixed-Case"}}`. REQUIRED value (amendment #609; name not prescribed): an empty `context` raises nothing and gives `""` for `directive`, `project_context` and `metadata["directive_path"]`.
    *Must-carry (amendments #507, #519, #605, #609, #613):* `--build` names the build; `--project` is refused at parse, whether or not `--build` is given too, before any input is validated or any other flag is found missing. Four REQUIRED argvs, each raising `SystemExit` with code `2`: `parse_arguments(["--directive", <file>, "--project", "demo"])`, whose error message ends `did you mean --build demo?` and not with argparse's missing-`--build` error; and `parse_arguments(["--directive", <file>, "--build", "a", "--project", "b"])`, whose message ends `did you mean --build b?`; and `parse_arguments(["--project", "demo"])`, whose message ends `did you mean --build demo?` and does not name the missing `--directive`; and `parse_arguments(["--directive", <file>, "--project=demo"])`, whose message ends `did you mean --build demo?`; `--help` lists `--build` as a visible option row, a line matching `^  (?:-\w, )?--build(?![\w-])`, never `argparse.SUPPRESS` (amendment #508) (both REQUIRED, by property).
    *Must-carry (amendment #566):* `run_planning_workflow` constructs the `ThreadRepository` BEFORE the `try` whose `finally` closes it. REQUIRED property (name not prescribed): with `persistence.ThreadRepository` patched to raise `RuntimeError("boom")`, `run_planning_workflow` raises that `RuntimeError`, never an `UnboundLocalError` from the `finally`, and `LSEAgent` is never constructed.
    *Must-carry (amendment #613):* two REQUIRED values (names not prescribed). `main`'s last handler is `except Exception:`, never `except BaseException:`: with `run_planning_workflow` patched to raise `asyncio.CancelledError`, `main` raises `asyncio.CancelledError` and does not return `1`. `--directive` is required: `parse_arguments(["--build", "demo"])` raises `SystemExit` with code `2`, and stderr names `--directive`.
    **(B) Carry check CLI (§4.6).**
    Implement `modules/orchestrator/scripts/check_carry.py` per §4.6: `parse_arguments`
    (`--directive`, required), `check_carry(directive_path) -> int` and a sync
    `main(argv=None) -> int`, with `plan.py`'s two module-top `sys.path.insert` statements.
    It calls M17's `_carry_resolutions` and parses no `*Carry:*` line itself.
    *Must-carry:* stderr messages, each followed by `return 1`: `f"Error: Directive file not found: {directive_path}"`, `f"Error: Golden sidecar not found: {golden}"` and `f"Error: {exc}"` for the resolver's `RuntimeError`, with nothing on stdout. Stdout lines: `f"Golden bullet {ordinal}: {ref}"`; `f"  item {number}: {lines} line"`, `lines` when the count is not 1; `f"  WARNING: item {number} is followed directly by an unindented line, which is not carried"` after a lazy item; last, `f"{references} reference(s) resolved, {warnings} warning(s)."`. A warning does NOT change the exit code `0`. Eight REQUIRED properties, each its own test, specified by the property and NOT by a test name:
    (1) A golden whose SECOND bullet holds `*Carry:* §4.3 (1), (3)`, over a contract whose item `(1)` has one indented continuation line: exit `0`, stdout EQUALS `Golden bullet 2: §4.3 (1), (3)`, `  item 1: 2 lines`, `  item 3: 1 line` and `1 reference(s) resolved, 0 warning(s).`, one per line, and stderr is empty.
    (2) An item followed directly by an unindented line prints `1 line`, then its WARNING line, and the summary counts `1 warning(s)`; the exit is `0`.
    (3) An unresolvable reference exits `1`; stderr EQUALS `Error: ` followed by the engine's `Golden bullet …` message and a newline, and stdout is empty.
    (4) A golden with no `*Carry:*` line and no contract file exits `0`, and stdout EQUALS `0 reference(s) resolved, 0 warning(s).\n`.
    (5) A missing directive, then a directive without a golden: each exits `1`, and stderr EQUALS its message.
    (6) The script run as a bare file in a subprocess whose environment has NO `PYTHONPATH` exits `0`. Its `subprocess.run` `timeout` is below pytest's `--timeout=20`.
    (7) Both sidecars are read as UTF-8 (amendment #593): a golden whose bullet holds `*Carry:* §4.3 [Prüfung] 1`, over a contract whose §4.3 holds the group `- **Prüfung** lead` with the item `  1. a`, exits `0`, and stdout holds `Golden bullet 1: §4.3 [Prüfung] 1`.
    (8) Bullets print in ordinal order, not the golden's line order (amendment #618): a golden whose bullet 2 stands before its bullet 1, each with a `*Carry:*` line, prints the `Golden bullet 1:` line first.
    *Must-carry (amendment #560):* two REQUIRED values (names not prescribed): in the container, where `/app` is a real directory, `plan.py`'s `_app_root_exists()` is `Path("/app").exists()`, both `True`; and `load_context` keeps the directive as read: a file holding `"# Directive\n\nBuild the thing.\n"` gives `context["directive"]` EQUAL to that string, its trailing newline included.
    *Must-carry (amendment #574):* two REQUIRED properties (names not prescribed): `run_planning_workflow` calls `log_calls_to_stderr()` BEFORE the repository is built, so when it is called no `ThreadRepository` has been constructed; and `bootstrap_project_directory` called twice for the same project returns the same existing directory both times, without raising.
    *Settled (amendment #622):* a bare `--project`, with no value, exits `2`; its message is the builder's (argparse's own error, or the refusal with an empty value). The four REQUIRED argvs carry a value, and no test is asked for the bare form.

**[END-OF-DIRECTIVE OPERATOR GATE — §7.2 of `SD_03a_Planning_Engine.contract.md`.]**
