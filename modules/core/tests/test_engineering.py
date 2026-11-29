"""Unit tests for ``app.core.agents.engineering`` (M10: LSEAgent, LLM config, plan methods;
M11: ``_render_milestone_prompt``; M12: ``_derive_stage65_sidecars`` routing; M13:
``_compute_scope_map`` and the section tokenizer; M14: ``_mask_code`` and
``_slice_to_excerpts``; M15: ``_finalize_plan``; M16: ``_generate_with_retry``, its guards
and ``_NoRetryError``; M17: the run-level warning sweeps and the carried text; M18: the thin
``execute()``, the composer, the synthesis archive, the Phase-2 gather and the realized-file
check)."""

import ast
import asyncio
import inspect
import logging
import re
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import app.core.llm_factory as llm_factory
from app.core.agents import engineering
from app.core.agents.engineering import (
    LSEAgent,
    _PLANNING_FORMAT_OVERRIDE,
    _PRECEDENCE_RULE,
    _PRODUCES_TAG_RE,
    _PROMPT_CONTRACT,
    _CONTRACT_HEADING_RE,
    _COVERAGE_MAP_RE,
    _FENCE_RE,
    _GLOBAL_SECTIONS_RE,
    _INLINE_CODE_RE,
    _GOLDEN_BULLET_RE,
    _MILESTONE_FILE_RE,
    _RANGE_DASH_RE,
    _SD_CLASS_RE,
    _SECTION_ID_RE,
    _SECTION_SEPARATOR_RE,
    _SECTION_TOKEN_RE,
    _COMPLETE_LINE_ENDINGS,
    _MAX_OUTPUT_TOKENS,
    _MILESTONE_GEN_ATTEMPTS,
    _MILESTONE_TRUNCATION_REMEDY,
    _NoRetryError,
    _extract_golden_path,
    _load_lse_persona,
    _mask_code,
    _normalize_section_id,
    _parse_plan,
    _strip_produces_tags,
    _tokenize_sections,
)
from app.core.llm_factory import LLMResult

PERSONA_TEXT = "# Agent Persona: Lead Systems Engineer\n\nYou plan milestones.\n"
GEMINI_MODEL = "gemini-test-model"
PARSE_FORMAT = "List each milestone as: N. **MN - Title**: Brief description of scope."


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def blueprints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated blueprints tree holding the LSE persona and a workflow.yaml."""
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text(PERSONA_TEXT, encoding="utf-8")
    (personas / "workflow.yaml").write_text(
        f'defaults:\n  gemini_model: "{GEMINI_MODEL}"\n', encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace the LLM factory with a mock whose client has an async ``generate``."""
    client = MagicMock()
    client.generate = AsyncMock(
        return_value=LLMResult(text="1. **M1 - Plan**: scope", finish_reason="STOP",
                               output_tokens=5, reasoning_tokens=0)
    )
    create = MagicMock(return_value=client)
    monkeypatch.setattr(llm_factory, "create_llm_client", create)
    return create


@pytest.fixture
def agent(blueprints: Path, factory: MagicMock) -> LSEAgent:
    return LSEAgent()


# --------------------------------------------------------------------------- persona loading


class TestPersonaLoading:
    def test_missing_persona_raises_naming_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, factory: MagicMock
    ) -> None:
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
        expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"

        with pytest.raises(RuntimeError) as excinfo:
            LSEAgent()

        assert str(excinfo.value).startswith(f"LSE persona file not found: {expected}")
        factory.assert_not_called()

    def test_present_persona_is_loaded_once_from_blueprints_dir(self, agent: LSEAgent) -> None:
        assert agent._persona == PERSONA_TEXT

    def test_persona_honours_blueprints_override(self, blueprints: Path) -> None:
        assert _load_lse_persona() == PERSONA_TEXT

    def test_load_lse_persona_has_one_return_and_one_raise(self) -> None:
        tree = ast.parse(textwrap.dedent(inspect.getsource(_load_lse_persona)))
        returns = [node for node in ast.walk(tree) if isinstance(node, ast.Return)]
        raises = [node for node in ast.walk(tree) if isinstance(node, ast.Raise)]
        assert len(returns) == 1
        assert len(raises) == 1


# --------------------------------------------------------------------------- construction


class TestConstruction:
    def test_factory_called_once_with_exactly_three_kwargs(
        self, agent: LSEAgent, factory: MagicMock
    ) -> None:
        factory.assert_called_once_with(
            provider="google", model=GEMINI_MODEL, max_output_tokens=65536
        )
        assert factory.call_args.args == ()
        assert set(factory.call_args.kwargs) == {"provider", "model", "max_output_tokens"}

    def test_model_comes_from_workflow_and_is_bound(self, agent: LSEAgent) -> None:
        assert agent._model == GEMINI_MODEL

    def test_client_is_bound(self, agent: LSEAgent, factory: MagicMock) -> None:
        assert agent._llm is factory.return_value

    def test_llm_config_is_not_threaded_into_client(
        self, blueprints: Path, factory: MagicMock
    ) -> None:
        LSEAgent(llm_config={"temperature": 0.9, "timeout": 5})
        factory.assert_called_once_with(
            provider="google", model=GEMINI_MODEL, max_output_tokens=65536
        )


# --------------------------------------------------------------------------- shared helpers


class TestSharedHelpers:
    def test_directive_path(self, agent: LSEAgent) -> None:
        state = {"agent_name": "lse", "metadata": {"directive_path": "/x/dirs/SD-01.md"}}
        assert agent._directive_path(state) == Path("/x/dirs/SD-01.md")

    def test_sidecar(self, agent: LSEAgent) -> None:
        directive = Path("/x/dirs/SD-01.md")
        assert agent._sidecar(directive, ".contract.md") == Path("/x/dirs/SD-01.contract.md")
        assert agent._sidecar(directive, ".golden.md") == Path("/x/dirs/SD-01.golden.md")

    def test_normalize_section_id(self) -> None:
        assert _normalize_section_id(" § 4.7.1 ") == "4.7.1"
        assert _normalize_section_id("§4.3.2") == "4.3.2"
        assert _normalize_section_id("4.3.5") == "4.3.5"


# --------------------------------------------------------------------------- placeholder bodies


def _is_placeholder_stmt(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
        return True
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
    return False


def _placeholder_functions(source: str) -> list[str]:
    """Names of functions/methods whose whole body (after a docstring) is a placeholder."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = list(node.body)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            body = body[1:]
        if all(_is_placeholder_stmt(stmt) for stmt in body):
            found.append(node.name)
    return found


def test_no_placeholder_function_bodies() -> None:
    source = Path(engineering.__file__).read_text(encoding="utf-8")
    assert _placeholder_functions(source) == []


def test_placeholder_scan_detects_each_placeholder_form() -> None:
    source = textwrap.dedent(
        '''
        class C:
            def a(self):
                raise NotImplementedError
            async def b(self):
                """Doc."""
                ...
            def c(self):
                pass
            def d(self):
                raise NotImplementedError("later")
            def real(self):
                return 1
        '''
    )
    assert sorted(_placeholder_functions(source)) == ["a", "b", "c", "d"]


# --------------------------------------------------------------------------- _generate_plan


class TestGeneratePlan:
    STATE = {"agent_name": "lse", "metadata": {}, "directive": "Build the widget factory."}

    async def test_logs_planning_mode_at_info(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        seen_at_call: list[list[str]] = []

        async def generate(system: str, prompt: str) -> LLMResult:
            seen_at_call.append([record.getMessage() for record in caplog.records])
            return LLMResult(text="plan", finish_reason="STOP", output_tokens=1, reasoning_tokens=0)

        agent._llm.generate = generate
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._generate_plan(self.STATE)

        records = [
            r for r in caplog.records
            if r.getMessage() == "Generating milestone plan in planning mode."
        ]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].name == "app.core.agents.engineering"
        assert "Generating milestone plan in planning mode." in seen_at_call[0]

    async def test_prompt_assembly_three_sections_in_order(self, agent: LSEAgent) -> None:
        await agent._generate_plan(self.STATE)

        agent._llm.generate.assert_awaited_once()
        system, prompt = agent._llm.generate.await_args.args
        assert system == PERSONA_TEXT

        directive_at = prompt.index("# Directive Content\n\n")
        supplementary_at = prompt.index("# Supplementary Context\n\n")
        output_at = prompt.index("# Output Instructions\n\n")
        assert directive_at < supplementary_at < output_at
        assert PARSE_FORMAT in prompt
        assert "List each milestone as:" in prompt[output_at:]
        assert "Build the widget factory." in prompt[directive_at:supplementary_at]
        assert _PLANNING_FORMAT_OVERRIDE in prompt[supplementary_at:output_at]

    async def test_prompt_matches_canonical_body(self, agent: LSEAgent) -> None:
        await agent._generate_plan(self.STATE)
        _, prompt = agent._llm.generate.await_args.args
        assert prompt == (
            "# Directive Content\n\nBuild the widget factory.\n\n"
            "# Supplementary Context\n\nFor this planning step ONLY, output a brief numbered "
            "list. Do NOT generate full milestone specifications.\n\n"
            "# Output Instructions\n\n" + PARSE_FORMAT
        )

    async def test_returns_result_text_unchanged(self, agent: LSEAgent) -> None:
        agent._llm.generate.return_value = LLMResult(
            text="  1. **M1 - A**: b\n", finish_reason="STOP", output_tokens=1, reasoning_tokens=0
        )
        assert await agent._generate_plan(self.STATE) == "  1. **M1 - A**: b\n"


# --------------------------------------------------------------------------- _extract_golden_path


class TestExtractGoldenPath:
    def test_extracts_body(self) -> None:
        text = (
            "# SD-01\n\nIntro.\n\n## Distilled Wisdom\n\n### Golden Path\n\n"
            "1. **M1 - A**: a\n2. **M2 - B**: b\n\n### Pitfalls\n\nnope\n\n## Next\n"
        )
        assert _extract_golden_path(text) == "1. **M1 - A**: a\n2. **M2 - B**: b"

    def test_missing_wisdom(self) -> None:
        text = "# SD-01\n\n## Other\n\n### Golden Path\n\n1. **M1 - A**: a\n"
        assert _extract_golden_path(text) is None

    def test_next_section_immediately_after_wisdom(self) -> None:
        text = "## Distilled Wisdom\n## Next\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_golden_path_outside_wisdom_section_is_ignored(self) -> None:
        text = "## Distilled Wisdom\nsomething\n\n## Later\n\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_heading_directly_after_golden_path(self) -> None:
        assert _extract_golden_path("## Distilled Wisdom\n### Golden Path\n### Pitfalls\nx\n") is None

    def test_h1_ends_golden_path_body(self) -> None:
        text = "## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n"
        assert _extract_golden_path(text) == "body"

    def test_h4_does_not_end_golden_path_body(self) -> None:
        text = "## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n"
        assert _extract_golden_path(text) == "body\n#### Sub\nmore"

    def test_whitespace_only_body(self) -> None:
        assert _extract_golden_path("## Distilled Wisdom\n### Golden Path\n   \n\n## Next\n") is None

    def test_heading_suffixes_are_allowed(self) -> None:
        text = "## Distilled Wisdom (v2)\n### Golden Path — final\nbody\n"
        assert _extract_golden_path(text) == "body"


# --------------------------------------------------------------------------- _parse_plan


class TestParsePlan:
    def test_em_dash(self) -> None:
        assert _parse_plan("1. Title — Scope") == [(1, "Title", "Scope")]

    def test_en_dash(self) -> None:
        assert _parse_plan("2. Title – Scope") == [(2, "Title", "Scope")]

    def test_canonical_format(self) -> None:
        assert _parse_plan("3. **M3 - Plan Methods**: Parse the plan.") == [
            (3, "M3 - Plan Methods", "Parse the plan.")
        ]

    def test_bold_wrapped_separator(self) -> None:
        assert _parse_plan("12. **M12 - Derive: Sidecars and routing.**") == [
            (12, "M12 - Derive", "Sidecars and routing.")
        ]

    def test_first_separator_only(self) -> None:
        assert _parse_plan("1. A: b: c — d") == [(1, "A", "b: c — d")]

    def test_bare_hyphen_is_not_a_separator(self) -> None:
        assert _parse_plan("4. M4 - Title") == [(4, "M4 - Title", "")]

    def test_line_without_separator(self) -> None:
        assert _parse_plan("5. Just a title") == [(5, "Just a title", "")]

    def test_indented_sub_list_excluded(self) -> None:
        plan = (
            "1. **M1 - A**: first\n"
            "   1. sub: not a milestone\n"
            "\t2. tabbed: not a milestone\n"
            "2. **M2 - B**: second\n"
        )
        assert _parse_plan(plan) == [(1, "M1 - A", "first"), (2, "M2 - B", "second")]

    def test_unindented_counterpart_of_sub_item_is_parsed(self) -> None:
        assert _parse_plan("1. sub: not a milestone") == [(1, "sub", "not a milestone")]

    def test_single_leading_list_marker_allowed(self) -> None:
        plan = "- 1. **M1 - A**: a\n* 2. **M2 - B**: b\n"
        assert _parse_plan(plan) == [(1, "M1 - A", "a"), (2, "M2 - B", "b")]

    def test_indented_list_marker_excluded(self) -> None:
        assert _parse_plan("  - 1. **M1 - A**: a") == []

    def test_non_plan_lines_ignored(self) -> None:
        plan = "Here is the plan:\n\n1. **M1 - A**: a\n\nThat is all.\n"
        assert _parse_plan(plan) == [(1, "M1 - A", "a")]

    def test_empty_plan(self) -> None:
        assert _parse_plan("") == []
        assert _parse_plan("no numbered lines here") == []


# --------------------------------------------------------------------------- M11: prompt contract

# The test file's own copy of the contract §4.3.1 literal (NOT imported from the module).
EXPECTED_PROMPT_CONTRACT = (
    "## VERBATIM FIDELITY (CRITICAL)\n\n"
    "Reproduce EVERY prescriptive token exactly as the source states it: function and "
    "method signatures, string and numeric literals, regex patterns, filenames, table "
    "cells, and exception class names. Do NOT paraphrase, re-name, re-format, or "
    '"improve" a token.\n\n'
    "## AMENDMENT-BLOCK PRESERVATION (CRITICAL)\n\n"
    "Preserve EVERY surface that carries amendment provenance (any "
    "`(cde-NN-N amendment #M)` marker) verbatim, together with the provenance marker "
    "itself. Dropping, merging, or summarizing one silently re-opens the defect it was "
    "written to close.\n\n"
    "## BINARY PROHIBITION SURFACES (CRITICAL)\n\n"
    "Reproduce EVERY rejected alternative verbatim. Where the source states both what "
    "to do AND what NOT to do, carry BOTH halves. The proscription is the load-bearing "
    "half: without it the reader cannot tell which reading was already ruled out.\n\n"
    "## ENUMERATION-ARITY PRESERVATION (CRITICAL)\n\n"
    "Every enumeration reaches the milestone at its full arity. The surfaces below are "
    "the authoritative list:\n"
    "- Acceptance-criteria lists (§7.1): carry the contract's acceptance criteria; do "
    "NOT rewrite them into new per-milestone criteria.\n"
    "- Numbered case-ladders: render every path; do NOT merge branches whose outcomes "
    "coincide.\n"
    '- Test-coverage enumerations: an N-case "Tests must cover" list reaches the '
    "milestone as N cases; do NOT compress it to a sentence.\n"
    "- Tables and file inventories: a markdown TABLE is an enumeration; reproduce EVERY "
    "ROW, even when only VERIFYING the listed items.\n"
)

EXPECTED_PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, follow the "
    "Contract."
)

ARITY_SURFACES = [
    ("Acceptance-criteria lists (§7.1)", "do NOT rewrite them into new per-milestone criteria"),
    ("Numbered case-ladders", "do NOT merge branches whose outcomes coincide"),
    ("Test-coverage enumerations", "do NOT compress it to a sentence"),
    ("Tables and file inventories", "reproduce EVERY ROW, even when only VERIFYING the listed items"),
]

CRITICAL_HEADERS = [
    "VERBATIM FIDELITY (CRITICAL)",
    "AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
    "BINARY PROHIBITION SURFACES (CRITICAL)",
    "ENUMERATION-ARITY PRESERVATION (CRITICAL)",
]

BODY_SUBSTRINGS = ["exception class names", "amendment provenance", "rejected alternative"]

# Tag literals are split so the produces-strip can never cut them out of this file's text.
TAG = "@" "produces:"


def _expected_human_content(
    milestone_num: int, title: str, description: str, plan_text: str, contract_excerpt: str
) -> str:
    """The test file's own copy of the contract §4.3.6 assembled literal."""
    context = (
        f"Milestone Number: {milestone_num}\n"
        f"Milestone Title: {title}\n"
        f"Milestone Description: {description}\n"
    )
    if contract_excerpt:
        context += (
            "\n## Contract\n\n"
            "In-scope Contract Excerpt — the authoritative source for every "
            "prescription below:\n\n"
            "```markdown\n"
            f"{contract_excerpt}\n"
            "```\n\n"
            f"{EXPECTED_PRECEDENCE_RULE}\n"
        )
    return (
        "# Directive Content\n\n"
        f"{plan_text}\n\n"
        "# Supplementary Context\n\n"
        f"{context}\n"
        "# Output Instructions\n\n"
        f"Generate the complete technical specification for Milestone "
        f"{milestone_num} ({title}).\n\n"
        f"{EXPECTED_PROMPT_CONTRACT}"
    )


class TestPromptContractConstants:
    def test_prompt_contract_equals_literal(self) -> None:
        assert _PROMPT_CONTRACT == EXPECTED_PROMPT_CONTRACT

    def test_precedence_rule_equals_literal(self) -> None:
        assert _PRECEDENCE_RULE == EXPECTED_PRECEDENCE_RULE
        assert _PRECEDENCE_RULE.startswith("Precedence Rule: ")

    @pytest.mark.parametrize(("surface", "second_half"), ARITY_SURFACES)
    def test_each_arity_surface_line_carries_its_second_half(
        self, surface: str, second_half: str
    ) -> None:
        lines = [
            line for line in _PROMPT_CONTRACT.splitlines()
            if line.startswith("- ") and surface in line
        ]
        assert len(lines) == 1
        assert second_half in lines[0]

    def test_headers_carry_no_build_provenance(self) -> None:
        headers = [line for line in _PROMPT_CONTRACT.splitlines() if line.startswith("## ")]
        assert headers == [f"## {header}" for header in CRITICAL_HEADERS]


# --------------------------------------------------------------------------- M11: renderer


class TestRenderMilestonePrompt:
    def test_returns_persona_and_ends_with_prompt_contract(self, agent: LSEAgent) -> None:
        system, content = agent._render_milestone_prompt(1, "T", "D", "PLAN")
        assert system == PERSONA_TEXT
        assert system is agent._persona
        assert content.endswith(_PROMPT_CONTRACT)

    def test_is_pure_no_file_io_no_llm(
        self, agent: LSEAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbidden(*args: object, **kwargs: object) -> None:
            raise AssertionError("_render_milestone_prompt touched the filesystem")

        monkeypatch.setattr(Path, "read_text", forbidden)
        monkeypatch.setattr(Path, "write_text", forbidden)
        monkeypatch.setattr("builtins.open", forbidden)
        result = agent._render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")

        assert not inspect.iscoroutine(result)
        assert isinstance(result, tuple) and len(result) == 2
        agent._llm.generate.assert_not_called()
        assert not inspect.iscoroutinefunction(LSEAgent._render_milestone_prompt)

    def test_constructed_content_holds_critical_headers_and_bodies(self, agent: LSEAgent) -> None:
        _, content = agent._render_milestone_prompt(4, "Title", "Desc", "PLAN", "EXCERPT")
        for header in CRITICAL_HEADERS:
            assert header in content
        for body in BODY_SUBSTRINGS:
            assert body in content
        for surface, second_half in ARITY_SURFACES:
            line = next(
                line for line in content.splitlines()
                if line.startswith("- ") and surface in line
            )
            assert second_half in line

    def test_assembly_with_excerpt_equals_literal(self, agent: LSEAgent) -> None:
        _, content = agent._render_milestone_prompt(3, "T", "D", "PLAN", "EXCERPT")
        assert content == _expected_human_content(3, "T", "D", "PLAN", "EXCERPT")
        assert "```markdown\nEXCERPT\n```\n\n" in content
        assert f"{EXPECTED_PRECEDENCE_RULE}\n\n# Output Instructions" in content

    def test_assembly_without_excerpt_equals_literal(self, agent: LSEAgent) -> None:
        _, content = agent._render_milestone_prompt(3, "T", "D", "PLAN")
        assert content == _expected_human_content(3, "T", "D", "PLAN", "")
        assert content == (
            "# Directive Content\n\nPLAN\n\n"
            "# Supplementary Context\n\n"
            "Milestone Number: 3\nMilestone Title: T\nMilestone Description: D\n\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (T).\n\n"
            + EXPECTED_PROMPT_CONTRACT
        )
        assert "## Contract" not in content
        assert "In-scope Contract Excerpt" not in content
        assert "```" not in content
        assert "Precedence Rule" not in content

    def test_plan_section_keeps_its_own_fidelity_header_without_dedupe(
        self, agent: LSEAgent
    ) -> None:
        plan = "1. Do it.\n\n## VERBATIM FIDELITY (CRITICAL)\n\nPlan's own block.\n"
        _, content = agent._render_milestone_prompt(5, "T", "D", plan, "EXCERPT")
        plan_section = content[:content.index("# Supplementary Context")]
        assert plan_section.count("## VERBATIM FIDELITY (CRITICAL)") == 1
        assert content.count("## VERBATIM FIDELITY (CRITICAL)") == 2

    def test_strips_tags_from_plan_and_excerpt(self, agent: LSEAgent) -> None:
        plan = f"Build the seam {TAG} SD-03/plan.seam now.\n"
        excerpt = f"- the excerpt {TAG} SD-03/excerpt.seam line\n"
        _, content = agent._render_milestone_prompt(6, "T", "D", plan, excerpt)
        assert TAG not in content
        assert "SD-03/plan.seam" not in content
        assert "SD-03/excerpt.seam" not in content
        assert "Build the seam now.\n" in content
        assert "- the excerpt line\n" in content

    def test_excerpt_is_not_tag_stripped_when_untagged(self, agent: LSEAgent) -> None:
        excerpt = "    indented  \n@incident: cde-41-6 sweep\n"
        _, content = agent._render_milestone_prompt(7, "T", "D", "PLAN", excerpt)
        assert f"```markdown\n{excerpt}\n```" in content


# --------------------------------------------------------------------------- M11: tag stripping


class TestProducesTagStripping:
    def test_single_line_pattern_equals_parent(self) -> None:
        assert _PRODUCES_TAG_RE.pattern == r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"

    def test_single_line_pattern_substitutes_inline_tag(self) -> None:
        assert _PRODUCES_TAG_RE.sub("", "x @" "produces: SD-03/x[1] y") == "x y"

    def test_untagged_text_is_returned_untouched(self) -> None:
        text = "  keep   \n- \n\n1.\n"
        assert _strip_produces_tags(text) is text

    def test_orphan_dash_and_numbered_items_dropped(self) -> None:
        text = "keep\n- @" "produces: SD-01/a\n1. @" "produces: SD-02/b\nend"
        assert _strip_produces_tags(text) == "keep\nend"

    @pytest.mark.parametrize("marker", ["*", "+", "12."])
    def test_orphan_star_plus_and_multi_digit_items_dropped(self, marker: str) -> None:
        assert _strip_produces_tags(f"a\n{marker} {TAG} SD-01/a\nb") == "a\nb"

    def test_item_with_remaining_text_is_kept(self) -> None:
        assert _strip_produces_tags(f"a\n- real item {TAG} SD-01/a\nb") == "a\n- real item\nb"

    def test_wrapped_orphan_marker_no_blank_line_collapse(self) -> None:
        assert _strip_produces_tags("- @" "produces:\nSD-03/x.y\nnext\n") == "-\n\nnext\n"

    # Fixture A: one text exercising the inline tag, an incident tag and a trailing
    # backticked tag-word line, so the three arms are checked against each other.
    FIXTURE_A = (
        "Intro line.\n"
        f"- Wire the seam `{TAG} SD-03/seam.x` and keep this tail.\n"
        "- Pinned literal (`@incident: cde-41-6 promotion-gap sweep`) stays.\n"
        "Annotations are written as `@produces:`\n"
        "Outro line.\n"
    )

    def test_arm1_inline_tag_stripped_text_after_identifier_kept(self) -> None:
        result = _strip_produces_tags(self.FIXTURE_A)
        assert "SD-03/seam.x" not in result
        assert "- Wire the seam and keep this tail.\n" in result
        assert result.startswith("Intro line.\n")
        assert result.endswith("Outro line.\n")

    def test_arm2_incident_tag_preserved(self) -> None:
        result = _strip_produces_tags(self.FIXTURE_A)
        assert "- Pinned literal (`@incident: cde-41-6 promotion-gap sweep`) stays.\n" in result

    def test_arm3_line_ending_in_backticked_tag_word_preserved(self) -> None:
        result = _strip_produces_tags(self.FIXTURE_A)
        assert "Annotations are written as `@produces:`\n" in result
        assert result == (
            "Intro line.\n"
            "- Wire the seam and keep this tail.\n"
            "- Pinned literal (`@incident: cde-41-6 promotion-gap sweep`) stays.\n"
            "Annotations are written as `@produces:`\n"
            "Outro line.\n"
        )

    # Fixture B: a tag wrapped across one line break between the tag word and its identifier.
    FIXTURE_B = f"Carry the seam `{TAG}\n  SD-03/x.y` and continue.\nNext line.\n"

    def test_arm4_wrapped_tag_stripped_across_line_break(self) -> None:
        result = _strip_produces_tags(self.FIXTURE_B)
        assert result == "Carry the seam\nand continue.\nNext line.\n"

    # Fixture C: a fenced code block whose whitespace must survive a strip elsewhere.
    FIXTURE_C = (
        f"Prose {TAG} SD-01/a here.\n"
        "```python\n"
        "def f():\n"
        "        return 1   \n"
        "\t\tx = 2\n"
        "```\n"
    )

    def test_arm5_fenced_code_whitespace_untouched(self) -> None:
        result = _strip_produces_tags(self.FIXTURE_C)
        assert result == (
            "Prose here.\n"
            "```python\n"
            "def f():\n"
            "        return 1   \n"
            "\t\tx = 2\n"
            "```\n"
        )

    def test_a_wrapped_tag_on_its_own_line_leaves_two_blank_lines(self) -> None:
        assert _strip_produces_tags(f"text\n{TAG}\nSD-03/x.y\nmore") == "text\n\n\nmore"


# --------------------------------------------------------------------------- _derive_stage65_sidecars

PLAN_TEXT = "1. **M1 - Plan**: scope"
EMBEDDED_BODY = "1. **M1 - Embedded**: from the directive"
EMBEDDED_DIRECTIVE = (
    "# FEATURE_X\n\nIntro.\n\n## Distilled Wisdom\n\n### Golden Path\n\n"
    f"{EMBEDDED_BODY}\n\n### Pitfalls\n\nnone\n"
)
PLAIN_DIRECTIVE = "# FEATURE_X\n\nBuild the widget factory.\n"
GOLDEN_TEXT = "1. **M1 - Golden**: from the sidecar\n"
CONTRACT_TEXT = "# Contract\n\n§4.3.3 the prescription.\n"


def _state(directive_path: Path, directive: str = PLAIN_DIRECTIVE) -> dict:
    return {
        "agent_name": "lse",
        "metadata": {"directive_path": str(directive_path)},
        "directive": directive,
    }


def _directive(dir_: Path, stem: str, *, golden: bool = False, contract: bool = False,
               frozen: bool = False) -> Path:
    """Write ``<stem>.md`` (a decoy the method must never read) and the requested sidecars."""
    path = dir_ / f"{stem}.md"
    path.write_text(EMBEDDED_DIRECTIVE, encoding="utf-8")
    if golden:
        (dir_ / f"{stem}.golden.md").write_text(GOLDEN_TEXT, encoding="utf-8")
    if contract:
        (dir_ / f"{stem}.contract.md").write_text(CONTRACT_TEXT, encoding="utf-8")
    if frozen:
        (dir_ / f"{stem}.frozen.md").write_text("1. **M1 - Frozen**: stale\n", encoding="utf-8")
    return path


def _stage65_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Stage 6.5")]


class TestDeriveStage65Sidecars:
    def test_sd_class_regex(self) -> None:
        assert _SD_CLASS_RE.pattern == r"^SD_\d+"
        assert _SD_CLASS_RE.match("SD_03")
        assert _SD_CLASS_RE.match("SD_12_router")
        assert _SD_CLASS_RE.match("SD-DOCS") is None
        assert _SD_CLASS_RE.match("SD-03") is None
        assert _SD_CLASS_RE.match("FEATURE_X") is None
        assert _SD_CLASS_RE.match("XSD_03") is None

    # ------------------------------------------------------------------ input shape errors

    async def test_missing_directive_key_raises_key_error(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        path = _directive(tmp_path, "FEATURE_X", golden=True)
        state = {"agent_name": "lse", "metadata": {"directive_path": str(path)}}

        with pytest.raises(KeyError):
            await agent._derive_stage65_sidecars(state)

    @pytest.mark.parametrize("metadata", [{"directive_path": ""}, {}], ids=["empty", "omitted"])
    async def test_an_absent_directive_path_raises_before_any_tier(
        self, agent: LSEAgent, metadata: dict, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # A cwd holding sidecars for the empty path: code that got past the ValueError would
        # find and log them.
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".contract.md").write_text(CONTRACT_TEXT, encoding="utf-8")
        (tmp_path / ".golden.md").write_text(GOLDEN_TEXT, encoding="utf-8")
        state = {"agent_name": "lse", "metadata": metadata, "directive": EMBEDDED_DIRECTIVE}

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            with pytest.raises(ValueError):
                await agent._derive_stage65_sidecars(state)

        assert _stage65_messages(caplog) == []
        agent._llm.generate.assert_not_awaited()

    async def test_missing_metadata_key_raises_value_error(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        state = {"agent_name": "lse", "directive": EMBEDDED_DIRECTIVE}

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            with pytest.raises(ValueError):
                await agent._derive_stage65_sidecars(state)

        assert _stage65_messages(caplog) == []
        agent._llm.generate.assert_not_awaited()

    # ------------------------------------------------------------------ D3 fail-loud

    async def test_d3_fail_loud_sd_class_without_golden(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A stray .frozen.md and an embedded Golden Path must not rescue an SD-class directive.
        path = _directive(tmp_path, "SD_03", frozen=True, contract=True)

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            with pytest.raises(RuntimeError) as excinfo:
                await agent._derive_stage65_sidecars(_state(path, EMBEDDED_DIRECTIVE))

        message = str(excinfo.value)
        assert "SD_03.golden.md" in message
        assert "Framework Architect close packet" in message
        assert not any("Tier" in m for m in _stage65_messages(caplog))
        agent._llm.generate.assert_not_awaited()

    async def test_d3_sd_class_with_golden_routes_tier_3(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        path = _directive(tmp_path, "SD_03", golden=True)

        result = await agent._derive_stage65_sidecars(_state(path))

        assert result == ("", GOLDEN_TEXT, GOLDEN_TEXT)

    @pytest.mark.parametrize("stem", ["SD-DOCS", "FEATURE_X"])
    async def test_non_sd_class_agile_fallthrough(
        self, agent: LSEAgent, tmp_path: Path, stem: str
    ) -> None:
        path = _directive(tmp_path, stem, frozen=True)

        # Tier 4 when the directive content embeds a Golden Path.
        tier4 = await agent._derive_stage65_sidecars(_state(path, EMBEDDED_DIRECTIVE))
        assert tier4 == ("", "", EMBEDDED_BODY)
        agent._llm.generate.assert_not_awaited()

        # Tier 5 when it does not.
        tier5 = await agent._derive_stage65_sidecars(_state(path, PLAIN_DIRECTIVE))
        assert tier5 == ("", "", PLAN_TEXT)
        agent._llm.generate.assert_awaited_once()

    # ------------------------------------------------------------------ routing precedence

    async def test_tier_3_short_circuits_over_embedded_golden_path(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        path = _directive(tmp_path, "FEATURE_X", golden=True, contract=True)

        result = await agent._derive_stage65_sidecars(_state(path, EMBEDDED_DIRECTIVE))

        assert result == (CONTRACT_TEXT, GOLDEN_TEXT, GOLDEN_TEXT)
        agent._llm.generate.assert_not_awaited()

    async def test_tier_4_preserves_contract_sidecar(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        path = _directive(tmp_path, "FEATURE_X", contract=True)

        result = await agent._derive_stage65_sidecars(_state(path, EMBEDDED_DIRECTIVE))

        assert result == (CONTRACT_TEXT, "", EMBEDDED_BODY)
        agent._llm.generate.assert_not_awaited()

    async def test_tier_5_preserves_contract_sidecar(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        path = _directive(tmp_path, "SD-DOCS", contract=True)

        result = await agent._derive_stage65_sidecars(_state(path, PLAIN_DIRECTIVE))

        assert result == (CONTRACT_TEXT, "", PLAN_TEXT)
        agent._llm.generate.assert_awaited_once()
        _, prompt = agent._llm.generate.await_args.args
        assert PLAIN_DIRECTIVE in prompt

    async def test_whitespace_only_embedded_golden_path_falls_to_tier_5(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        path = _directive(tmp_path, "FEATURE_X")
        directive = "## Distilled Wisdom\n### Golden Path\n   \n\n## Next\n"

        result = await agent._derive_stage65_sidecars(_state(path, directive))

        assert result == ("", "", PLAN_TEXT)

    async def test_sidecars_read_as_utf8(self, agent: LSEAgent, tmp_path: Path) -> None:
        path = _directive(tmp_path, "FEATURE_X")
        (tmp_path / "FEATURE_X.golden.md").write_bytes("1. **M1 — Café**: ü\n".encode("utf-8"))
        (tmp_path / "FEATURE_X.contract.md").write_bytes("§4.3.3 — naïve\n".encode("utf-8"))

        result = await agent._derive_stage65_sidecars(_state(path))

        assert result == ("§4.3.3 — naïve\n", "1. **M1 — Café**: ü\n", "1. **M1 — Café**: ü\n")

    # ------------------------------------------------------------------ content-shape contract

    async def test_content_shape_contract_no_fs_access_on_directive_key(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        directive_path = _directive(tmp_path, "FEATURE_X")
        # The directive string is also the path of a file holding a Golden Path: code that read
        # it from disk would route Tier 4 on the decoy; content-shape code routes Tier 5.
        decoy = tmp_path / "decoy.md"
        decoy.write_text(EMBEDDED_DIRECTIVE, encoding="utf-8")
        directive_content = str(decoy)

        path_args: list[tuple] = []
        real_path = engineering.Path

        def spy_path(*args: object) -> Path:
            path_args.append(args)
            return real_path(*args)

        monkeypatch.setattr(engineering, "Path", spy_path)

        result = await agent._derive_stage65_sidecars(_state(directive_path, directive_content))

        assert result == ("", "", PLAN_TEXT)
        assert (str(directive_path),) in path_args
        assert all(directive_content not in args for args in path_args)
        _, prompt = agent._llm.generate.await_args.args
        assert f"# Directive Content\n\n{directive_content}\n\n" in prompt

    async def test_markdown_directive_content_routes_without_reading_the_directive_file(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        directive_path = _directive(tmp_path, "FEATURE_X", contract=True)
        read_paths: list[Path] = []
        real_read_text = Path.read_text

        def spy_read_text(self: Path, *args: object, **kwargs: object) -> str:
            read_paths.append(self)
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", spy_read_text)

        result = await agent._derive_stage65_sidecars(_state(directive_path, EMBEDDED_DIRECTIVE))

        assert result == (CONTRACT_TEXT, "", EMBEDDED_BODY)
        assert read_paths == [tmp_path / "FEATURE_X.contract.md"]

    # ------------------------------------------------------------------ log-line register

    async def test_contract_sidecar_log_line_present_with_contract(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _directive(tmp_path, "FEATURE_X", golden=True, contract=True)
        contract_path = tmp_path / "FEATURE_X.contract.md"

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(_state(path))

        records = [
            r for r in caplog.records
            if r.getMessage() == f"Stage 6.5: loaded contract sidecar {contract_path}."
        ]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].name == "app.core.agents.engineering"

    async def test_contract_sidecar_log_line_absent_without_contract(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _directive(tmp_path, "FEATURE_X", golden=True)

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            result = await agent._derive_stage65_sidecars(_state(path))

        assert result[0] == ""
        assert not any("loaded contract sidecar" in m for m in _stage65_messages(caplog))

    async def test_tier_3_log_line(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _directive(tmp_path, "FEATURE_X", golden=True, contract=True)
        golden_path = tmp_path / "FEATURE_X.golden.md"
        contract_path = tmp_path / "FEATURE_X.contract.md"

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(_state(path))

        assert _stage65_messages(caplog) == [
            f"Stage 6.5: loaded contract sidecar {contract_path}.",
            f"Stage 6.5 Tier 3: routing on golden path sidecar {golden_path}.",
        ]
        tier3 = [r for r in caplog.records if "Tier 3" in r.getMessage()]
        assert tier3[0].levelno == logging.INFO
        assert tier3[0].name == "app.core.agents.engineering"

    async def test_tier_4_log_line(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _directive(tmp_path, "SD-DOCS")

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(_state(path, EMBEDDED_DIRECTIVE))

        assert _stage65_messages(caplog) == [
            f"Stage 6.5 Tier 4: routing on the embedded Golden Path in {path.name}."
        ]

    async def test_tier_5_log_line(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _directive(tmp_path, "FEATURE_X")

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(_state(path, PLAIN_DIRECTIVE))

        assert _stage65_messages(caplog) == [
            f"Stage 6.5 Tier 5: no golden path for {path.name}; generating a plan."
        ]
        assert "Generating milestone plan in planning mode." in [
            r.getMessage() for r in caplog.records
        ]


# --------------------------------------------------------------------------- M13: scope map

NO_COVERAGE_MAP_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no '(Covers Contract ...)' "
    "coverage maps; falling back to the pre-Stage-6.5 shape and injecting no contract excerpt. "
    "An unscoped whole-contract blob is not a substitute for a scoped one — add coverage maps "
    "to the golden path to enable scoping."
)
CONTRACT = "# Contract\n\n## §1 Purpose\n"


def _golden(*bullets: str, globals_line: str | None = "**Global sections:** §1 + §2") -> str:
    """A golden path: an optional globals header, a heading, then the given raw bullet lines."""
    lines = ["# Golden Path", ""]
    if globals_line is not None:
        lines += [globals_line, ""]
    lines += list(bullets)
    return "\n".join(lines) + "\n"


def _messages(caplog: pytest.LogCaptureFixture, needle: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


class TestScopeRegexConstants:
    def test_regex_values(self) -> None:
        assert _COVERAGE_MAP_RE.pattern == r"\(Covers Contract\s+([^)]+)\)"
        assert _GOLDEN_BULLET_RE.pattern == r"^(\d+)\.\s"
        assert _SECTION_SEPARATOR_RE.pattern == r"[+,]"
        assert _SECTION_TOKEN_RE.pattern == r"§?\d+(?:\.\d+)*"
        assert _GLOBAL_SECTIONS_RE.pattern == r"^\*\*Global sections:\*\*\s*(.+)$"
        assert _GLOBAL_SECTIONS_RE.flags & re.MULTILINE
        assert _RANGE_DASH_RE.pattern == r"[-–—]"
        assert _SECTION_ID_RE.pattern == r"\d+(?:\.\d+)*"

    def test_first_global_sections_header_wins(self) -> None:
        text = "**Global sections:** §1\n**Global sections:** §9\n"
        assert _GLOBAL_SECTIONS_RE.search(text).group(1) == "§1"

    def test_no_payload_marker_does_not_match(self) -> None:
        assert _COVERAGE_MAP_RE.search("1. M1 (Covers Contract )") is None
        assert _COVERAGE_MAP_RE.search("1. M1 (Covers Contract §4)") is not None


class TestSectionTokenizer:
    def test_plus_and_comma_separators(self) -> None:
        assert _tokenize_sections("§1 + §2") == ["1", "2"]
        assert _tokenize_sections("§4.8.1 + §4.8.2, §4.10") == ["4.8.1", "4.8.2", "4.10"]

    def test_plus_joins_plain_id_and_dash_range(self) -> None:
        assert _tokenize_sections("§4.6 + §4.7.1-4.7.3") == ["4.6", "4.7.1", "4.7.2", "4.7.3"]

    def test_ranged_globals_payload(self) -> None:
        assert _tokenize_sections("§1-§3 + §6") == ["1", "2", "3", "6"]

    @pytest.mark.parametrize(
        "payload, expected",
        [
            ("§1-§3", ["1", "2", "3"]),
            ("§4–6", ["4", "5", "6"]),
            ("§4.7.1-3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.7.1-4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.7.1–4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.7.1—4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.7.9-4.7.11", ["4.7.9", "4.7.10", "4.7.11"]),
            ("§5-5", ["5"]),
        ],
    )
    def test_range_expansion(self, payload: str, expected: list[str]) -> None:
        assert _tokenize_sections(payload) == expected

    @pytest.mark.parametrize(
        "payload, expected",
        [
            ("§4.7-§5.2", ["4.7", "5.2"]),
            ("§4-5.2", ["4", "5.2"]),
            ("§4.7.3-4.7.1", ["4.7.3", "4.7.1"]),
            ("§4.3.1-4.4", ["4.3.1", "4.4"]),
            ("§4.7.1-4.7.x", ["4.7.1", "4.7.x"]),
            ("§4.1-4.2-4.3", ["4.1", "4.2", "4.3"]),
            ("§4-", ["4"]),
            ("§2 — always in scope", ["2", "always in scope"]),
            ("see note — later", ["see note", "later"]),
            ("§4.1 re-run", ["4.1 re", "run"]),
        ],
    )
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(
        self, payload: str, expected: list[str]
    ) -> None:
        assert _tokenize_sections(payload) == expected

    def test_bare_section_sign_endpoint_normalises_to_empty_and_is_kept(self) -> None:
        assert _tokenize_sections("§4.1–§") == ["4.1", ""]

    def test_chunk_without_section_token_contributes_nothing(self) -> None:
        assert _tokenize_sections("see note") == []
        assert _tokenize_sections("see note + §3") == ["3"]

    def test_declaration_order_deduplicated_never_sorted(self) -> None:
        assert _tokenize_sections("§3 + §1, §3 + §1-§2") == ["3", "1", "2"]

    def test_empty_chunks_are_discarded(self) -> None:
        assert _tokenize_sections(" + , §1 ,, ") == ["1"]


class TestComputeScopeMap:
    def test_no_coverage_maps_falls_back_with_verbatim_warning(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        golden = _golden("1. **M1 - Alpha**: no map here.")

        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            result = agent._compute_scope_map([(1, "Alpha", "")], CONTRACT, golden)

        assert result == {}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [r.getMessage() for r in warnings] == [NO_COVERAGE_MAP_WARNING]
        assert warnings[0].name == "app.core.agents.engineering"
        assert _messages(caplog, "computed a scope map") == []

    def test_no_payload_marker_does_not_activate(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        golden = _golden("1. **M1 - Alpha** (Covers Contract )", globals_line=None)

        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            result = agent._compute_scope_map([], CONTRACT, golden)

        assert result == {}
        assert _messages(caplog, "coverage maps; falling back") == [NO_COVERAGE_MAP_WARNING]

    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture, contract: str
    ) -> None:
        golden = _golden("1. **M1 - Alpha** (Covers Contract §4.1)")

        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            result = agent._compute_scope_map([(1, "Alpha", "")], contract, golden)

        assert result == {}
        assert caplog.records == []

    def test_empty_contract_wins_over_missing_globals_header(self, agent: LSEAgent) -> None:
        golden = _golden("1. **M1** (Covers Contract §4.1)", globals_line=None)
        assert agent._compute_scope_map([], "", golden) == {}

    def test_missing_global_sections_header_raises(self, agent: LSEAgent) -> None:
        golden = _golden("1. **M1 - Alpha** (Covers Contract §4.1)", globals_line=None)

        with pytest.raises(RuntimeError, match=r"\*\*Global sections:\*\*"):
            agent._compute_scope_map([(1, "Alpha", "")], CONTRACT, golden)

    def test_per_milestone_scope_set_isolation(self, agent: LSEAgent) -> None:
        golden = _golden(
            "1. **M1 - Alpha** (Covers Contract §4.1 + §4.2)",
            "2. **M2 - Beta** (Covers Contract §5.1 + §5.2)",
        )

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result == {1: ["1", "2", "4.1", "4.2"], 2: ["1", "2", "5.1", "5.2"]}
        exclusive_1 = set(result[1]) - {"1", "2"}
        exclusive_2 = set(result[2]) - {"1", "2"}
        assert exclusive_1 and exclusive_2
        assert exclusive_1.isdisjoint(result[2])
        assert exclusive_2.isdisjoint(result[1])

    def test_globals_plus_separator_leads_every_list(self, agent: LSEAgent) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.1)",
            "2. **M2** (Covers Contract §5)",
            globals_line="**Global sections:** §1 + §2",
        )

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert set(result) == {1, 2}
        for scope in result.values():
            assert scope[:2] == ["1", "2"]

    def test_coverage_map_plus_and_comma_separators(self, agent: LSEAgent) -> None:
        golden = _golden("1. **M1** (Covers Contract §4.8.1 + §4.8.2, §4.10)")

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result == {1: ["1", "2", "4.8.1", "4.8.2", "4.10"]}
        assert "4.8" not in result[1]

    def test_plus_joining_plain_id_and_dash_range(self, agent: LSEAgent) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.6 + §4.7.1-4.7.3)", globals_line="**Global sections:** §1"
        )

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result[1][1:] == ["4.6", "4.7.1", "4.7.2", "4.7.3"]

    def test_ranged_globals_header_leads_every_list(self, agent: LSEAgent) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.1)",
            "2. **M2** (Covers Contract §5.1)",
            globals_line="**Global sections:** §1-§3 + §6",
        )

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result[1][:4] == ["1", "2", "3", "6"]
        assert result[2][:4] == ["1", "2", "3", "6"]

    def test_range_expansion(self, agent: LSEAgent) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.7.1-4.7.3)",
            "2. **M2** (Covers Contract §4.7.1–4.7.3)",
            "3. **M3** (Covers Contract §1-§3)",
            "4. **M4** (Covers Contract §4–6)",
            "5. **M5** (Covers Contract §4.7.1-3)",
            globals_line="**Global sections:** §9",
        )

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result[1] == ["9", "4.7.1", "4.7.2", "4.7.3"]
        assert result[2] == result[1]
        assert result[3] == ["9", "1", "2", "3"]
        assert result[4] == ["9", "4", "5", "6"]
        assert result[5] == ["9", "4.7.1", "4.7.2", "4.7.3"]

    def test_en_dash_separator(self, agent: LSEAgent) -> None:
        golden = _golden("1. **M1** (Covers Contract §4–6)", globals_line="**Global sections:** §1")
        assert agent._compute_scope_map([], CONTRACT, golden) == {1: ["1", "4", "5", "6"]}

    def test_em_dash_separator(self, agent: LSEAgent) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.7.1—4.7.3)", globals_line="**Global sections:** §1"
        )
        assert agent._compute_scope_map([], CONTRACT, golden) == {
            1: ["1", "4.7.1", "4.7.2", "4.7.3"]
        }

    def test_malformed_and_non_id_dash_chunks_yield_both_parts(self, agent: LSEAgent) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.7-§5.2)",
            "2. **M2** (Covers Contract §4-5.2)",
            "3. **M3** (Covers Contract §4.7.3-4.7.1)",
            "4. **M4** (Covers Contract §4.3.1-4.4)",
            "5. **M5** (Covers Contract §4.1-4.2-4.3)",
            "6. **M6** (Covers Contract §4-)",
            "7. **M7** (Covers Contract §2 — always in scope)",
            "8. **M8** (Covers Contract see note — later)",
            "9. **M9** (Covers Contract §4.1 re-run)",
            "10. **M10** (Covers Contract §4.7.1-4.7.x)",
            globals_line="**Global sections:** §1",
        )

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result == {
            1: ["1", "4.7", "5.2"],
            2: ["1", "4", "5.2"],
            3: ["1", "4.7.3", "4.7.1"],
            4: ["1", "4.3.1", "4.4"],
            5: ["1", "4.1", "4.2", "4.3"],
            6: ["1", "4"],
            7: ["1", "2", "always in scope"],
            8: ["1", "see note", "later"],
            9: ["1", "4.1 re", "run"],
            10: ["1", "4.7.1", "4.7.x"],
        }

    def test_bare_section_sign_range_end_keeps_empty_string(self, agent: LSEAgent) -> None:
        golden = _golden("1. **M1** (Covers Contract §4.1–§)", globals_line="**Global sections:** §1")

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result == {1: ["1", "4.1", ""]}

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(
        self, agent: LSEAgent
    ) -> None:
        golden = _golden("1. **M1 - Alpha** (Covers Contract §4.1 +", "   §4.2)")

        assert _COVERAGE_MAP_RE.search(golden) is not None
        assert agent._compute_scope_map([], "contract", golden) == {}

    def test_a_present_but_empty_coverage_map_gets_the_globals_only_list(
        self, agent: LSEAgent
    ) -> None:
        golden = _golden(
            "1. **M1 - Alpha** (Covers Contract see note)", globals_line="**Global sections:** §1"
        )
        assert agent._compute_scope_map([], CONTRACT, golden) == {1: ["1"]}

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(
        self, agent: LSEAgent
    ) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.10 + §1 + §3 + §4.10 + §2 + §4.9)",
            globals_line="**Global sections:** §2 + §1",
        )

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result == {1: ["2", "1", "4.10", "3", "4.9"]}

    def test_golden_ordinal_is_the_key_not_the_file_number(self, agent: LSEAgent) -> None:
        golden = _golden(
            "7. **M7** (Covers Contract §4.1)", "8. **M8** (Covers Contract §4.2)"
        )

        result = agent._compute_scope_map([(7, "M7", ""), (8, "M8", "")], CONTRACT, golden)

        assert set(result) == {7, 8}

    def test_maps_are_attributed_to_the_bullet_above(self, agent: LSEAgent) -> None:
        golden = _golden(
            "Prose before any bullet (Covers Contract §9.9).",
            "1. **M1** — first bullet",
            "   continuation (Covers Contract §4.1)",
            "   2. indented ordinal is a continuation (Covers Contract §4.2)",
            "## A heading does not reset the ordinal",
            "Unindented prose (Covers Contract §4.3)",
            "2. **M2** (Covers Contract §5.1) and (Covers Contract §5.2)",
            "3. **M3** — no coverage map",
        )

        result = agent._compute_scope_map([], CONTRACT, golden)

        assert result == {1: ["1", "2", "4.1", "4.2", "4.3"], 2: ["1", "2", "5.1", "5.2"]}

    def test_logs_uncovered_plan_ordinals_in_plan_order(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.1)",
            "2. **M2** — no map",
            "3. **M3** — no map",
            "4. **M4** (Covers Contract §4.4)",
        )
        plan = [(3, "M3", ""), (1, "M1", ""), (2, "M2", ""), (4, "M4", "")]

        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            agent._compute_scope_map(plan, CONTRACT, golden)

        records = [r for r in caplog.records if "carry no coverage map" in r.getMessage()]
        assert [r.getMessage() for r in records] == [
            "Stage 6.5: plan entries [3, 2] carry no coverage map and are generated from plan "
            "context alone."
        ]
        assert records[0].levelno == logging.DEBUG

    def test_fully_covered_plan_logs_no_uncovered_line(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        golden = _golden("1. **M1** (Covers Contract §4.1)", "2. **M2** (Covers Contract §4.2)")

        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            agent._compute_scope_map([(1, "M1", ""), (2, "M2", "")], CONTRACT, golden)

        assert _messages(caplog, "carry no coverage map") == []
        assert _messages(caplog, "computed a scope map") != []

    def test_logs_scope_map_summary(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        golden = _golden(
            "1. **M1** (Covers Contract §4.1)",
            "2. **M2** — no map",
            "3. **M3** (Covers Contract §4.3)",
            globals_line="**Global sections:** §1-§3",
        )

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            agent._compute_scope_map([], CONTRACT, golden)

        records = [r for r in caplog.records if "computed a scope map" in r.getMessage()]
        assert [r.getMessage() for r in records] == [
            "Stage 6.5: computed a scope map for 2 milestone(s) over 3 global section(s)."
        ]
        assert records[0].levelno == logging.INFO

    @pytest.mark.parametrize(
        "plan_entries",
        [None, [], [None, 5, "12", (), {"a": 1}, ("x", "t", "s"), [2, "M2", ""]]],
    )
    def test_plan_entries_are_read_tolerantly(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture, plan_entries: object
    ) -> None:
        golden = _golden("1. **M1** (Covers Contract §4.1)")

        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            result = agent._compute_scope_map(plan_entries, CONTRACT, golden)

        assert result == {1: ["1", "2", "4.1"]}
        uncovered = _messages(caplog, "carry no coverage map")
        if plan_entries:
            assert uncovered == [
                "Stage 6.5: plan entries [2] carry no coverage map and are generated from plan "
                "context alone."
            ]
        else:
            assert uncovered == []

    def test_is_pure_no_llm_call(self, agent: LSEAgent) -> None:
        golden = _golden("1. **M1** (Covers Contract §4.1)")
        agent._compute_scope_map([], CONTRACT, golden)
        agent._llm.generate.assert_not_called()


# --------------------------------------------------------------------------- M14: slicing

FENCE = "```"

# Eight distinct numbered headings; a fenced `## 9` inside §8 must not count as a ninth.
EIGHT_HEADING_CONTRACT = (
    "# Contract\n\n"
    "## 1 Globals\nSECTION-ONE\n\n"
    "## 2 Roles\nSECTION-TWO\n\n"
    "## 3 Data\nSECTION-THREE\n\n"
    "## 4 Engine\nSECTION-FOUR\n\n"
    "### 4.1 Planner\nSECTION-FOUR-ONE\n\n"
    "### 4.2 Foreman\nSECTION-FOUR-TWO\n\n"
    "## 5 Gates\nSECTION-FIVE\n\n"
    f"## 8 Examples\nSECTION-EIGHT\n{FENCE}python\n## 9 not a heading\n{FENCE}\nafter-fence\n"
)

ANCESTOR_CONTRACT = (
    "## 4 Engine\n"
    "engine intro\n"
    "### 4.3 Stage 6.5\n"
    "stage intro\n"
    "#### 4.3.4 Scoping\n"
    "scoping intro\n"
    "### Notes\n"
    "notes body\n"
    "#### 4.3.4.1 Scope map\n"
    "SIBLING-BODY\n"
    "#### 4.3.4.2 Slicing\n"
    "slicing body\n"
    "## 7 Gate\n"
    "GATE-BODY\n"
)


class TestSliceRegexConstants:
    def test_contract_heading_regex_is_the_canonical_literal(self) -> None:
        assert _CONTRACT_HEADING_RE.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
        assert _CONTRACT_HEADING_RE.flags & re.MULTILINE

    def test_contract_heading_regex_sees_every_line(self) -> None:
        text = "## 1 A\n### 4.3 B\n#### 4.3.4.2 C\n# 5 too shallow\n##### 6 too deep\n## Appendix\n"
        ids = [m.group(2) for m in _CONTRACT_HEADING_RE.finditer(text)]
        assert ids == ["1", "4.3", "4.3.4.2"]

    def test_fence_and_inline_regex_values(self) -> None:
        assert _FENCE_RE.pattern == r"^\s*`{3,}"
        assert _INLINE_CODE_RE.pattern == r"(`+)([^`]*)\1"
        assert _FENCE_RE.match("  ```python")
        assert _FENCE_RE.match("``not a fence") is None
        assert _FENCE_RE.match("~~~") is None


class TestMaskCode:
    def test_fenced_heading_is_blanked_and_outer_heading_kept(self) -> None:
        text = f"## 1 A\n{FENCE}\n## 2 B\n{FENCE}\n"
        masked = _mask_code(text)
        assert masked == "## 1 A\n   \n      \n   \n"
        assert len(masked) == len(text)
        assert [m.group(2) for m in _CONTRACT_HEADING_RE.finditer(masked)] == ["1"]

    def test_inline_code_is_blanked_preserving_length(self) -> None:
        text = "before `# not a heading` after\n## 2 real\n"
        masked = _mask_code(text)
        assert len(masked) == len(text)
        assert masked == "before " + " " * len("`# not a heading`") + " after\n## 2 real\n"
        assert "#" not in masked.split("\n")[0]

    def test_double_backtick_inline_span_is_blanked(self) -> None:
        text = "x ``# code`` y"
        assert _mask_code(text) == "x " + " " * len("``# code``") + " y"

    def test_unterminated_fence_masks_to_the_end(self) -> None:
        text = f"## 1 A\nbody\n{FENCE}\n## 2 B\ntail `code`\n"
        masked = _mask_code(text)
        assert len(masked) == len(text)
        assert masked.startswith("## 1 A\nbody\n")
        assert masked[len("## 1 A\nbody\n"):].strip(" \n") == ""
        assert masked.count("\n") == text.count("\n")

    def test_tilde_blocks_are_not_fences(self) -> None:
        text = "~~~\n## 2 B\n~~~\n"
        assert _mask_code(text) == text

    def test_text_without_code_is_unchanged(self) -> None:
        assert _mask_code(EIGHT_HEADING_CONTRACT.split(FENCE)[0]) == (
            EIGHT_HEADING_CONTRACT.split(FENCE)[0]
        )
        assert _mask_code("") == ""

    def test_offsets_align_with_the_original(self) -> None:
        masked = _mask_code(EIGHT_HEADING_CONTRACT)
        assert len(masked) == len(EIGHT_HEADING_CONTRACT)
        for match in _CONTRACT_HEADING_RE.finditer(masked):
            assert EIGHT_HEADING_CONTRACT[match.start():match.end()] == match.group(0)


class TestSliceToExcerpts:
    def test_per_milestone_section_isolation(self, agent: LSEAgent) -> None:
        contract = "## 1 Alpha\nMARKER-ONE\n## 2 Beta\nMARKER-TWO\n"

        excerpts = agent._slice_to_excerpts({1: ["1"], 2: ["2"]}, contract)

        assert "MARKER-ONE" in excerpts[1]
        assert "MARKER-TWO" not in excerpts[1]
        assert "MARKER-TWO" in excerpts[2]
        assert "MARKER-ONE" not in excerpts[2]

    def test_section_tokens_carrying_a_section_sign_resolve(self, agent: LSEAgent) -> None:
        excerpts = agent._slice_to_excerpts({1: [" §4.1 "]}, EIGHT_HEADING_CONTRACT)
        assert excerpts == {
            1: "## 4 Engine\nSECTION-FOUR\n\n### 4.1 Planner\nSECTION-FOUR-ONE"
        }

    def test_duplicate_section_headings_both_reach_the_excerpt(self, agent: LSEAgent) -> None:
        contract = "## 1 First\nrun-a\n## 2 Two\nTWO-BODY\n## 1 Again\nrun-b\n"

        excerpts = agent._slice_to_excerpts({1: ["1"]}, contract)

        assert excerpts == {1: "## 1 First\nrun-a\n\n## 1 Again\nrun-b"}

    def test_an_unnumbered_heading_is_not_a_span_boundary(self, agent: LSEAgent) -> None:
        contract = "## 1 One\none\n## Appendix\nappendix body\n## 2 Two\nTWO-BODY\n"

        excerpts = agent._slice_to_excerpts({1: ["1"]}, contract)

        assert excerpts == {1: "## 1 One\none\n## Appendix\nappendix body"}

    def test_a_fenced_heading_is_not_a_span_boundary(self, agent: LSEAgent) -> None:
        excerpts = agent._slice_to_excerpts({1: ["8"]}, EIGHT_HEADING_CONTRACT)

        assert excerpts[1] == (
            f"## 8 Examples\nSECTION-EIGHT\n{FENCE}python\n## 9 not a heading\n{FENCE}\n"
            "after-fence"
        )

    def test_same_level_numbered_heading_ends_the_span(self, agent: LSEAgent) -> None:
        contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"

        excerpts = agent._slice_to_excerpts({1: ["4.3.4"]}, contract)

        assert excerpts == {1: "#### 4.3.4 A\na"}

    def test_deeper_numbered_heading_stays_inside_the_span(self, agent: LSEAgent) -> None:
        contract = "### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n### 4.3.5 C\nc\n"

        excerpts = agent._slice_to_excerpts({1: ["4.3.4"]}, contract)

        assert excerpts == {1: "### 4.3.4 A\na\n#### 4.3.4.1 B\nb"}

    def test_ancestor_intro_included_without_unlisted_siblings(self, agent: LSEAgent) -> None:
        excerpts = agent._slice_to_excerpts({1: ["4.3.4.2"]}, ANCESTOR_CONTRACT)

        assert excerpts == {
            1: (
                "## 4 Engine\n"
                "engine intro\n"
                "### 4.3 Stage 6.5\n"
                "stage intro\n"
                "#### 4.3.4 Scoping\n"
                "scoping intro\n"
                "### Notes\n"
                "notes body"
                "\n\n"
                "#### 4.3.4.2 Slicing\n"
                "slicing body"
            )
        }

    def test_a_listed_ancestor_contributes_its_whole_span(self, agent: LSEAgent) -> None:
        excerpts = agent._slice_to_excerpts({1: ["4.3", "4.3.4.2"]}, ANCESTOR_CONTRACT)

        # §4.3 is listed, so its whole span (siblings included) replaces its intro; §4 and
        # §4.3.4 stay intros, and every span overlaps into one chunk with no duplicates.
        assert excerpts == {1: ANCESTOR_CONTRACT.split("## 7 Gate")[0].strip("\n")}
        assert excerpts[1].count("#### 4.3.4.2 Slicing") == 1

    def test_missing_ancestor_headings_do_not_raise(self, agent: LSEAgent) -> None:
        contract = "## 4 Engine\nengine intro\n#### 4.3.4.2 Slicing\nslicing body\n## 7 Gate\nGATE\n"

        excerpts = agent._slice_to_excerpts({1: ["4.3.4.2"]}, contract)

        assert excerpts == {1: "## 4 Engine\nengine intro\n#### 4.3.4.2 Slicing\nslicing body"}

    def test_spans_are_joined_in_contract_order_by_a_blank_line(self, agent: LSEAgent) -> None:
        excerpts = agent._slice_to_excerpts({1: ["5", "1"]}, EIGHT_HEADING_CONTRACT)

        assert excerpts == {1: "## 1 Globals\nSECTION-ONE\n\n## 5 Gates\nSECTION-FIVE"}

    def test_strip_keeps_internal_indentation(self, agent: LSEAgent) -> None:
        contract = "## 1 A\n    indented line\n\n\n## 2 B\nb\n"

        excerpts = agent._slice_to_excerpts({1: ["1"]}, contract)

        assert excerpts == {1: "## 1 A\n    indented line"}

    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", "§"]])
    def test_unresolvable_token_raises(self, agent: LSEAgent, tokens: list[str]) -> None:
        with pytest.raises(RuntimeError):
            agent._slice_to_excerpts({1: ["1"], 2: tokens}, EIGHT_HEADING_CONTRACT)

    def test_resolvable_tokens_on_the_same_fixture_do_not_raise(self, agent: LSEAgent) -> None:
        excerpts = agent._slice_to_excerpts({1: ["1"], 2: ["4.1", "§1"]}, EIGHT_HEADING_CONTRACT)
        assert set(excerpts) == {1, 2}

    def test_an_empty_token_list_maps_to_empty_even_without_headings(
        self, agent: LSEAgent
    ) -> None:
        contract = "# Contract\n\nNo numbered headings here.\n## Appendix\n"

        assert agent._slice_to_excerpts({1: []}, contract) == {1: ""}

    def test_an_empty_scope_map_returns_empty(self, agent: LSEAgent) -> None:
        assert agent._slice_to_excerpts({}, EIGHT_HEADING_CONTRACT) == {}

    def test_an_empty_scope_map_still_logs_the_slice_count(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            agent._slice_to_excerpts({}, EIGHT_HEADING_CONTRACT)

        records = [r for r in caplog.records if "scoped contract excerpt" in r.getMessage()]
        assert [r.getMessage() for r in records] == [
            "Stage 6.5: sliced 0 scoped contract excerpt(s) from a 8-heading contract."
        ]
        assert records[0].levelno == logging.INFO
        assert records[0].name == engineering.__name__

    def test_logs_slice_summary(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            agent._slice_to_excerpts({1: ["1"], 2: ["2"], 3: []}, EIGHT_HEADING_CONTRACT)

        records = [r for r in caplog.records if "scoped contract excerpt" in r.getMessage()]
        assert [r.getMessage() for r in records] == [
            "Stage 6.5: sliced 3 scoped contract excerpt(s) from a 8-heading contract."
        ]
        assert records[0].levelno == logging.INFO
        assert records[0].name == engineering.__name__

    def test_is_pure_no_llm_call(self, agent: LSEAgent) -> None:
        agent._slice_to_excerpts({1: ["1"]}, EIGHT_HEADING_CONTRACT)
        agent._llm.generate.assert_not_called()


# --------------------------------------------------------------------------- _finalize_plan (M15)

FRONT_DOOR = "path/to/SD_03a_Planning_Engine.md"
PLAN_FILE_NAME = "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
FINALIZE_PLAN_TEXT = (
    "1. **M1 - Alpha**: first scope.\n"
    "2. **M2 - Beta**: second scope.\n"
    "3. **M3 - Gamma**: third scope.\n"
)


def _entries() -> list:
    return [(1, "Alpha", "first scope."), [2, "Beta", "second scope."], (3, "Gamma", "third scope.")]


def _milestones(project: Path) -> Path:
    return project / ".ai" / "milestones"


def _seed(project: Path, *names: str) -> Path:
    milestones = _milestones(project)
    milestones.mkdir(parents=True, exist_ok=True)
    for name in names:
        (milestones / name).write_text("seed\n", encoding="utf-8")
    return milestones


class TestMilestoneFileRegex:
    def test_is_the_c012_literal(self) -> None:
        assert _MILESTONE_FILE_RE.pattern == r"^MILESTONE_(\d+)\.md$"

    @pytest.mark.parametrize("name,number", [("MILESTONE_1.md", 1), ("MILESTONE_42.md", 42)])
    def test_matches_milestone_names(self, name: str, number: int) -> None:
        match = _MILESTONE_FILE_RE.match(name)
        assert match is not None and int(match.group(1)) == number

    @pytest.mark.parametrize(
        "name",
        ["MILESTONE_PLAN_SD_03a_Planning_Engine.md", "MILESTONE_3_old.md", "MILESTONE_3x.md",
         "MILESTONE_3.md.bak"],
    )
    def test_rejects_near_misses(self, name: str) -> None:
        assert _MILESTONE_FILE_RE.match(name) is None


class TestLSEAgent_finalize_plan:
    def test_is_synchronous(self) -> None:
        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)

    def test_empty_plan_raises_naming_the_raw_plan_head_and_creates_nothing(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        project = tmp_path / "project"
        plan_text = "no numbered entries here " + "x" * 600

        with pytest.raises(RuntimeError) as excinfo:
            agent._finalize_plan([], plan_text, project, FRONT_DOOR)

        assert str(excinfo.value) == (
            "Milestone plan parsing produced zero entries. Plan text may not match expected "
            f"format. Raw plan text: {plan_text[:500]}"
        )
        assert not project.exists()
        assert not _milestones(project).exists()

    def test_empty_plan_guard_runs_on_the_same_fixture_with_one_entry(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        project = tmp_path / "project"

        assert agent._finalize_plan([(1, "Alpha", "scope")], FINALIZE_PLAN_TEXT,project, FRONT_DOOR) == 1
        assert _milestones(project).is_dir()

    def test_empty_milestones_dir_starts_at_one(self, agent: LSEAgent, tmp_path: Path) -> None:
        _milestones(tmp_path).mkdir(parents=True)

        result = agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR)

        assert result == 1
        assert type(result) is int

    def test_gap_set_starts_after_the_maximum(self, agent: LSEAgent, tmp_path: Path) -> None:
        _seed(tmp_path, "MILESTONE_1.md", "MILESTONE_2.md", "MILESTONE_4.md")

        assert agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR) == 5

    def test_near_misses_leave_starting_number_at_two(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        _seed(
            tmp_path,
            "MILESTONE_1.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        )

        assert agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR) == 2

    def test_the_near_miss_fixture_counts_a_real_milestone_three(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        _seed(tmp_path, "MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3.md")

        assert agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR) == 4

    def test_a_directory_named_like_a_milestone_still_moves_the_window(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        milestones = _seed(tmp_path, "MILESTONE_1.md")
        (milestones / "MILESTONE_7.md").mkdir()

        assert agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR) == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        milestones = _seed(tmp_path, "MILESTONE_1.md")
        link = milestones / "MILESTONE_7.md"
        link.symlink_to(tmp_path / "does-not-exist.md")
        assert link.is_symlink() and not link.exists()

        assert agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR) == 8

    def test_only_the_canonical_milestones_dir_is_scanned(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        (tmp_path / ".ai").mkdir()
        (tmp_path / ".ai" / "MILESTONE_9.md").write_text("decoy\n", encoding="utf-8")
        (tmp_path / "milestones").mkdir()
        (tmp_path / "milestones" / "MILESTONE_9.md").write_text("decoy\n", encoding="utf-8")

        assert agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR) == 1

    def test_entries_are_renumbered_in_place_as_tuples(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        _seed(tmp_path, "MILESTONE_1.md", "MILESTONE_2.md", "MILESTONE_4.md")
        entries = _entries()
        original = entries

        starting_number = agent._finalize_plan(entries, FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR)

        assert entries is original
        assert entries == [
            (5, "Alpha", "first scope."),
            (6, "Beta", "second scope."),
            (7, "Gamma", "third scope."),
        ]
        assert all(type(entry) is tuple for entry in entries)
        assert [entry[0] for entry in entries] == [
            starting_number + index for index in range(len(entries))
        ]

    def test_plan_file_is_named_by_directive_stem_and_holds_the_original_text(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        _seed(tmp_path, "MILESTONE_1.md", "MILESTONE_2.md")

        agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR)

        plan_file = _milestones(tmp_path) / PLAN_FILE_NAME
        assert plan_file.is_file()
        assert plan_file.read_text(encoding="utf-8") == FINALIZE_PLAN_TEXT

    def test_plan_file_is_overwritten_on_rerun(self, agent: LSEAgent, tmp_path: Path) -> None:
        plan_file = _seed(tmp_path) / PLAN_FILE_NAME
        plan_file.write_text("stale plan\n", encoding="utf-8")
        replacement = "1. **M1 - Fresh**: new scope.\n"

        agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR)
        agent._finalize_plan([(1, "Fresh", "new scope.")], replacement, tmp_path, FRONT_DOOR)

        assert plan_file.read_text(encoding="utf-8") == replacement
        plan_files = sorted(p.name for p in _milestones(tmp_path).glob("MILESTONE_PLAN_*"))
        assert plan_files == [PLAN_FILE_NAME]

    def test_logs_the_finalization_line(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _seed(tmp_path, "MILESTONE_1.md", "MILESTONE_2.md", "MILESTONE_4.md")
        plan_file = _milestones(tmp_path) / PLAN_FILE_NAME

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR)

        records = [r for r in caplog.records if r.getMessage().startswith("Finalized a ")]
        assert [r.getMessage() for r in records] == [
            f"Finalized a 3-milestone plan renumbered from 5; wrote the plan to {plan_file}."
        ]
        assert records[0].levelno == logging.INFO
        assert records[0].name == engineering.__name__
        assert records[0].msg == (
            "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s."
        )

    def test_makes_no_llm_call(self, agent: LSEAgent, tmp_path: Path) -> None:
        agent._finalize_plan(_entries(), FINALIZE_PLAN_TEXT,tmp_path, FRONT_DOOR)
        agent._llm.generate.assert_not_called()


# --------------------------------------------------------------------------- M16: _generate_with_retry


VALID_MILESTONE = (
    "### Milestone 1: Widget\n\n"
    "**Acceptance Criteria:**\n1. The widget works.\n\n"
    "**Verification:**\n* Run the widget tests.\n"
)
GEN_PROMPT = ("SYSTEM PERSONA", "HUMAN CONTENT")
ATTEMPT_WARNING = "Milestone %d generation attempt %d of %d failed: %s"


def _result(
    text: str = VALID_MILESTONE,
    finish_reason: str = "STOP",
    output_tokens: int = 10,
    reasoning_tokens: int = 0,
) -> LLMResult:
    return LLMResult(text=text, finish_reason=finish_reason, output_tokens=output_tokens,
                     reasoning_tokens=reasoning_tokens)


def _attempt_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.msg == ATTEMPT_WARNING]


def _incomplete(milestone_num: int, problems: str) -> str:
    return (
        f"Milestone {milestone_num} generation is structurally incomplete ({problems}). "
        f"Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
    )


class TestGenerationConstants:
    def test_constant_values(self) -> None:
        assert _MILESTONE_GEN_ATTEMPTS == 3
        assert _MILESTONE_TRUNCATION_REMEDY == (
            "re-roll; if it truncates again the section is over-capacity and must be split"
        )
        assert _COMPLETE_LINE_ENDINGS == (
            ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|"
        )

    def test_transport_error_tuple(self) -> None:
        for exc_type in (httpx.TransportError, ConnectionError, TimeoutError):
            assert exc_type in engineering._TRANSPORT_ERRORS


class TestRaiseIfOutputBudgetExhausted:
    def test_raise_if_output_budget_exhausted_noop_on_stop(self, agent: LSEAgent) -> None:
        assert agent._raise_if_output_budget_exhausted(
            12, _result(finish_reason="STOP", output_tokens=100, reasoning_tokens=40)
        ) is None

    def test_noop_on_none_finish_reason(self, agent: LSEAgent) -> None:
        result = MagicMock(finish_reason=None, output_tokens=1, reasoning_tokens=0)
        assert agent._raise_if_output_budget_exhausted(12, result) is None

    @pytest.mark.parametrize("finish_reason", ["MAX_TOKENS", "LENGTH", "max_tokens", "length"])
    def test_raise_if_output_budget_exhausted_raises_no_retry_error(
        self, agent: LSEAgent, finish_reason: str
    ) -> None:
        with pytest.raises(_NoRetryError) as excinfo:
            agent._raise_if_output_budget_exhausted(
                12, _result(finish_reason=finish_reason, output_tokens=100, reasoning_tokens=40)
            )
        assert _MAX_OUTPUT_TOKENS == 65536
        assert str(excinfo.value) == (
            f"Milestone 12 generation exhausted the output budget "
            f"(finish_reason={finish_reason.upper()}): 100 output tokens = 40 reasoning + "
            f"60 content, against max_output_tokens=65536"
        )

    def test_max_tokens_literal_equality(self, agent: LSEAgent) -> None:
        with pytest.raises(_NoRetryError) as excinfo:
            agent._raise_if_output_budget_exhausted(
                12, _result(finish_reason="MAX_TOKENS", output_tokens=100, reasoning_tokens=40)
            )
        assert str(excinfo.value) == (
            "Milestone 12 generation exhausted the output budget (finish_reason=MAX_TOKENS): "
            "100 output tokens = 40 reasoning + 60 content, against max_output_tokens=65536"
        )

    def test_raise_if_output_budget_exhausted_zero_tokens(self, agent: LSEAgent) -> None:
        with pytest.raises(_NoRetryError) as excinfo:
            agent._raise_if_output_budget_exhausted(
                3, _result(finish_reason="MAX_TOKENS", output_tokens=0, reasoning_tokens=0)
            )
        assert "0 output tokens = 0 reasoning + 0 content" in str(excinfo.value)


class TestRaiseIfMilestoneIncomplete:
    def test_complete_content_passes(self, agent: LSEAgent) -> None:
        assert agent._raise_if_milestone_incomplete(1, VALID_MILESTONE) is None

    def test_structural_guard_missing_verification_equality(self, agent: LSEAgent) -> None:
        content = "**Acceptance Criteria:**\n1. The widget works.\n"
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(14, content)
        assert str(excinfo.value) == (
            f"Milestone 14 generation is structurally incomplete (no 'Verification' section). "
            f"Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
        )

    def test_missing_acceptance_criteria(self, agent: LSEAgent) -> None:
        content = "**Verification:**\n* Run the widget tests.\n"
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(2, content)
        assert str(excinfo.value) == _incomplete(2, "no 'Acceptance Criteria' section")

    def test_section_checks_are_exact_case(self, agent: LSEAgent) -> None:
        content = "**acceptance criteria:**\n1. Works.\n\n**VERIFICATION:**\n* Run it.\n"
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(2, content)
        assert str(excinfo.value) == _incomplete(
            2, "no 'Acceptance Criteria' section; no 'Verification' section"
        )

    def test_structural_guard_empty_content(self, agent: LSEAgent) -> None:
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(5, "")
        assert str(excinfo.value) == _incomplete(
            5,
            "no 'Acceptance Criteria' section; no 'Verification' section; "
            "last line ends mid-line: ''",
        )

    def test_whitespace_only_content_fires_line_ending(self, agent: LSEAgent) -> None:
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(5, "  \n\t\n   ")
        assert "last line ends mid-line: ''" in str(excinfo.value)
        assert "single line" not in str(excinfo.value)

    def test_last_line_ends_mid_line(self, agent: LSEAgent) -> None:
        content = VALID_MILESTONE + "\nThe widget then proceeds to   \n\n"
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(7, content)
        assert str(excinfo.value) == _incomplete(
            7, "last line ends mid-line: 'The widget then proceeds to'"
        )

    def test_mid_line_tail_is_capped_at_sixty_characters(self, agent: LSEAgent) -> None:
        tail = "word " * 30 + "cut"
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(7, VALID_MILESTONE + tail)
        assert f"last line ends mid-line: {tail[-60:]!r}" in str(excinfo.value)

    @pytest.mark.parametrize("ending", list(_COMPLETE_LINE_ENDINGS))
    def test_each_complete_line_ending_passes(self, agent: LSEAgent, ending: str) -> None:
        agent._raise_if_milestone_incomplete(1, VALID_MILESTONE + f"Final line{ending}\n")

    def test_structural_guard_single_line_container_repr(self, agent: LSEAgent) -> None:
        content = "['Acceptance Criteria: works.', 'Verification: run it.']"
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(9, content)
        assert str(excinfo.value) == _incomplete(
            9, "entire body is a single line (a container repr?)"
        )

    def test_two_line_body_is_not_a_single_line(self, agent: LSEAgent) -> None:
        content = "Acceptance Criteria: works.\nVerification: run it.]"
        agent._raise_if_milestone_incomplete(9, content)

    def test_structural_guard_trailing_table_row_passes(self, agent: LSEAgent) -> None:
        content = VALID_MILESTONE + "\n| file | role |\n|---|---|\n| a.py | engine |\n\n"
        assert agent._raise_if_milestone_incomplete(1, content) is None

    def test_trailing_table_row_without_pipe_fails(self, agent: LSEAgent) -> None:
        content = VALID_MILESTONE + "\n| file | role |\n|---|---|\n| a.py | engi\n"
        with pytest.raises(RuntimeError, match="last line ends mid-line"):
            agent._raise_if_milestone_incomplete(1, content)

    def test_all_problems_are_named_in_order(self, agent: LSEAgent) -> None:
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(4, "cut off")
        assert str(excinfo.value) == _incomplete(
            4,
            "no 'Acceptance Criteria' section; no 'Verification' section; "
            "last line ends mid-line: 'cut off'; "
            "entire body is a single line (a container repr?)",
        )


class TestGenerateWithRetry:
    def test_no_retry_error_is_a_module_level_runtime_error(self) -> None:
        assert engineering._NoRetryError is _NoRetryError
        assert _NoRetryError.__qualname__ == "_NoRetryError"
        assert _NoRetryError.__module__ == engineering.__name__
        assert issubclass(_NoRetryError, RuntimeError)
        assert _NoRetryError.__bases__ == (RuntimeError,)

    async def test_returns_valid_content_after_one_call(self, agent: LSEAgent) -> None:
        agent._llm.generate = AsyncMock(return_value=_result())

        content = await agent._generate_with_retry(GEN_PROMPT, 1)

        assert content == VALID_MILESTONE
        agent._llm.generate.assert_awaited_once_with("SYSTEM PERSONA", "HUMAN CONTENT")

    async def test_strips_markdown_fences(self, agent: LSEAgent) -> None:
        agent._llm.generate = AsyncMock(
            return_value=_result(text=f"```markdown\n{VALID_MILESTONE}```\n")
        )

        content = await agent._generate_with_retry(GEN_PROMPT, 1)

        assert content == VALID_MILESTONE.strip()

    async def test_max_tokens_with_incomplete_content_fails_fast_with_one_call(
        self, agent: LSEAgent
    ) -> None:
        agent._llm.generate = AsyncMock(
            return_value=_result(text="cut off", finish_reason="MAX_TOKENS",
                                 output_tokens=100, reasoning_tokens=40)
        )

        with pytest.raises(_NoRetryError) as excinfo:
            await agent._generate_with_retry(GEN_PROMPT, 12)

        assert agent._llm.generate.call_count == 1
        assert str(excinfo.value) == (
            "Milestone 12 generation exhausted the output budget (finish_reason=MAX_TOKENS): "
            "100 output tokens = 40 reasoning + 60 content, against max_output_tokens=65536"
        )

    async def test_max_tokens_with_complete_content_fails_fast(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent._llm.generate = AsyncMock(return_value=_result(finish_reason="LENGTH"))

        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with pytest.raises(_NoRetryError):
                await agent._generate_with_retry(GEN_PROMPT, 1)

        assert agent._llm.generate.call_count == 1
        assert _attempt_warnings(caplog) == []

    async def test_strip_first_order_of_operations(
        self, agent: LSEAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bad_text = "```markdown\nATTEMPT ONE cut off"
        real_strip = engineering.strip_markdown_fences

        def strip(text: str) -> str:
            if text == bad_text:
                raise ValueError("fence strip failed")
            return real_strip(text)

        monkeypatch.setattr(engineering, "strip_markdown_fences", strip)
        agent._llm.generate = AsyncMock(side_effect=[
            _result(text=bad_text, finish_reason="MAX_TOKENS", output_tokens=100,
                    reasoning_tokens=0),
            _result(text=VALID_MILESTONE, finish_reason="STOP"),
        ])

        content = await agent._generate_with_retry(GEN_PROMPT, 1)

        assert content == VALID_MILESTONE
        assert agent._llm.generate.call_count == 2

    async def test_stop_flake_recovers_on_third_attempt(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent._llm.generate = AsyncMock(side_effect=[
            _result(text="short"),
            _result(text="**Acceptance Criteria:**\n1. Works.\n"),
            _result(),
        ])

        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            content = await agent._generate_with_retry(GEN_PROMPT, 6)

        assert content == VALID_MILESTONE
        assert agent._llm.generate.call_count == 3
        warnings = _attempt_warnings(caplog)
        assert [r.args[:3] for r in warnings] == [(6, 1, 3), (6, 2, 3)]

    @pytest.mark.parametrize(
        "error",
        [
            httpx.RemoteProtocolError("Server disconnected without sending a response."),
            httpx.ReadTimeout("read timed out"),
            httpx.ConnectError("connection refused"),
            ConnectionError("connection reset"),
            TimeoutError("timed out"),
        ],
        ids=["RemoteProtocolError", "ReadTimeout", "ConnectError", "ConnectionError",
             "TimeoutError"],
    )
    async def test_transport_error_retries_parametrized(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture, error: Exception
    ) -> None:
        agent._llm.generate = AsyncMock(side_effect=[error, _result()])

        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            content = await agent._generate_with_retry(GEN_PROMPT, 1)

        assert content == VALID_MILESTONE
        assert agent._llm.generate.call_count == 2
        warnings = _attempt_warnings(caplog)
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING
        assert warnings[0].name == engineering.__name__
        assert warnings[0].getMessage() == (
            f"Milestone 1 generation attempt 1 of 3 failed: {error}"
        )

    async def test_transport_error_terminal_failure(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        message = "Server disconnected without sending a response."
        agent._llm.generate = AsyncMock(side_effect=[
            httpx.RemoteProtocolError(message) for _ in range(3)
        ])

        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with pytest.raises(RuntimeError) as excinfo:
                await agent._generate_with_retry(GEN_PROMPT, 1)

        assert type(excinfo.value) is RuntimeError
        assert str(excinfo.value).startswith(
            "Milestone 1 generation failed on all 3 attempts. Last error: "
            "Server disconnected without sending a response."
        )
        assert agent._llm.generate.call_count == 3
        assert len(_attempt_warnings(caplog)) == 3

    async def test_transport_error_followed_by_max_tokens(self, agent: LSEAgent) -> None:
        agent._llm.generate = AsyncMock(side_effect=[
            httpx.ReadTimeout("read timed out"),
            _result(finish_reason="MAX_TOKENS", output_tokens=65536, reasoning_tokens=1000),
        ])

        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(GEN_PROMPT, 1)

        assert agent._llm.generate.call_count == 2

    async def test_key_error_propagates_immediately(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent._llm.generate = AsyncMock(side_effect=KeyError("missing"))

        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with pytest.raises(KeyError):
                await agent._generate_with_retry(GEN_PROMPT, 1)

        assert agent._llm.generate.call_count == 1
        assert _attempt_warnings(caplog) == []

    async def test_terminal_failure_and_warning_arithmetic(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent._llm.generate = AsyncMock(return_value=_result(text="**Acceptance Criteria:**\nhalf"))

        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with pytest.raises(RuntimeError) as excinfo:
                await agent._generate_with_retry(GEN_PROMPT, 8)

        assert not isinstance(excinfo.value, _NoRetryError)
        assert agent._llm.generate.call_count == 3
        warnings = _attempt_warnings(caplog)
        assert len(warnings) == 3
        messages = [r.getMessage() for r in warnings]
        for attempt, message in enumerate(messages, start=1):
            assert message.startswith(f"Milestone 8 generation attempt {attempt} of 3 failed:")
        assert "attempt 1 of 3 failed:" in caplog.text
        text = str(excinfo.value)
        assert "failed on all 3 attempts" in text
        assert _MILESTONE_TRUNCATION_REMEDY in text
        assert text == (
            "Milestone 8 generation failed on all 3 attempts. Last error: "
            + _incomplete(8, "no 'Verification' section; last line ends mid-line: 'half'")
        )

    async def test_general_runtime_error_is_preserved(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent._llm.generate = AsyncMock(side_effect=[RuntimeError("boom") for _ in range(3)])

        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with pytest.raises(RuntimeError) as excinfo:
                await agent._generate_with_retry(GEN_PROMPT, 1)

        assert "Last error: boom" in str(excinfo.value)
        assert str(excinfo.value) == "Milestone 1 generation failed on all 3 attempts. Last error: boom"
        assert "truncat" not in str(excinfo.value).split("Last error:")[0]
        assert agent._llm.generate.call_count == 3
        assert len(_attempt_warnings(caplog)) == 3

    async def test_value_error_is_retried(self, agent: LSEAgent) -> None:
        agent._llm.generate = AsyncMock(side_effect=[ValueError("bad"), _result()])

        assert await agent._generate_with_retry(GEN_PROMPT, 1) == VALID_MILESTONE
        assert agent._llm.generate.call_count == 2

    async def test_writes_no_files(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        monkeypatch.chdir(workdir)
        agent._llm.generate = AsyncMock(return_value=_result())

        await agent._generate_with_retry(GEN_PROMPT, 1)

        assert list(workdir.iterdir()) == []


# =========================================================================== M17: warning sweeps

# The annotation marker is built by concatenation so the strip never cuts this file's text.
MARKER = "@" + "produces"
SWEEP_LOGGER = engineering.__name__


def _sweep_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == SWEEP_LOGGER]


def _window(count: int) -> list[tuple[int, str, str]]:
    return [(index + 1, f"M{index + 1}", "") for index in range(count)]


def _milestones_dir(tmp_path: Path) -> Path:
    directory = tmp_path / ".ai" / "milestones"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _four_file_window(tmp_path: Path, third_text: str) -> Path:
    """MILESTONE_1 invalid UTF-8, MILESTONE_2 a directory, MILESTONE_3 readable, 4 absent."""
    directory = _milestones_dir(tmp_path)
    (directory / "MILESTONE_1.md").write_bytes(b"\xff\xfe\xfa not utf-8")
    (directory / "MILESTONE_2.md").mkdir()
    (directory / "MILESTONE_3.md").write_text(third_text, encoding="utf-8")
    return directory


def _with_carry(synthesized: str, carried: str) -> str:
    return (
        f"{synthesized}\n\n{engineering._CARRY_HEADING}\n\n{engineering._CARRY_PREAMBLE}\n\n"
        f"{carried}\n"
    )


class TestRunMilestonePaths:
    def test_window_is_unresolved_and_numbered_from_the_start(self, agent: LSEAgent) -> None:
        paths = agent._run_milestone_paths(_window(3), 4, "proj")
        assert paths == [
            Path("proj") / ".ai" / "milestones" / "MILESTONE_4.md",
            Path("proj") / ".ai" / "milestones" / "MILESTONE_5.md",
            Path("proj") / ".ai" / "milestones" / "MILESTONE_6.md",
        ]
        assert not paths[0].is_absolute()

    def test_empty_plan_projects_no_paths(self, agent: LSEAgent) -> None:
        assert agent._run_milestone_paths([], 1, "proj") == []


class TestGuardedReads:
    def test_read_for_sweep_keeps_only_the_synthesized_part(self, tmp_path: Path) -> None:
        path = tmp_path / "MILESTONE_1.md"
        path.write_text(_with_carry("# Spec\n\nBody.", "Carried body."), encoding="utf-8")
        assert engineering._read_for_sweep(path) == "# Spec\n\nBody.\n"
        assert engineering._read_whole_for_sweep(path) == path.read_text(encoding="utf-8")

    @pytest.mark.parametrize("kind", ["invalid_utf8", "directory", "missing"])
    def test_unreadable_path_logs_and_returns_none(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, kind: str
    ) -> None:
        path = tmp_path / "MILESTONE_1.md"
        if kind == "invalid_utf8":
            path.write_bytes(b"\xff\xfe\xfa")
        elif kind == "directory":
            path.mkdir()
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            assert engineering._read_for_sweep(path) is None
            assert engineering._read_whole_for_sweep(path) is None
        messages = _sweep_messages(caplog)
        assert len(messages) == 2
        for message in messages:
            assert message.startswith(f"Could not read {path} for the warning sweep: ")

    def test_synthesized_part_without_carry_is_the_whole_text(self) -> None:
        assert engineering._synthesized_part("a\nb\n") == "a\nb\n"


# --------------------------------------------------------------------------- step 6c


REGEX_CASUALTY = 're.compile(r"' + MARKER + r':\s*\S+"'
SPLIT_SOURCE = 'P = re.compile(r"`?@" r"produces:\\s*[^\\s`]+`?[ \\t]?")'
LITERAL_WARNING = (
    "The " + MARKER + " strip alters a regex literal before the planner sees it "
    "(write it as two adjacent literals): "
)
SPAN_WARNING = (
    "The " + MARKER + " strip alters a code span before the planner sees it (keep the tag "
    "outside the span, or split the marker into two adjacent literals): "
)
REAL_TAG = MARKER + ": modules/core/x.py"


class TestStripCasualties:
    def test_strip_casualties_names_a_regex_literal_the_strip_would_cut(self) -> None:
        text = f"Define `X = {REGEX_CASUALTY})`.\n"
        assert engineering._strip_casualties(text) == [REGEX_CASUALTY]
        # Without the marker, nothing is a casualty.
        assert engineering._strip_casualties('Define `X = re.compile(r"\\d+")`.\n') == []

    def test_a_real_tag_after_a_literal_is_not_a_casualty(self) -> None:
        text = 'Define `X = re.compile(r"\\d+")` here. `' + REAL_TAG + "`\n"
        assert MARKER in text
        assert engineering._strip_casualties(text) == []

    def test_the_split_literal_compiles_to_the_parents_pattern(self) -> None:
        joined_pattern = "`?" + MARKER + r":\s*[^\s`]+`?[ \t]?"
        split_literals = SPLIT_SOURCE[len("P = re.compile("):-1]
        assert ast.literal_eval(split_literals) == joined_pattern
        assert engineering._PRODUCES_TAG_RE.pattern == joined_pattern
        # The split form survives the strip; the joined form beside it is cut.
        joined_source = 'P = re.compile(r"' + joined_pattern + '")'
        text = f"{SPLIT_SOURCE}\n`{REAL_TAG}`\n"
        assert engineering._strip_casualties(text) == []
        assert engineering._strip_casualties(f"{joined_source}\n") == [joined_source[4:-1]]

    def test_each_strip_casualty_is_warned_once(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        other = 're.compile(r"' + MARKER + r':(\w+)"'
        plan = f"X = {REGEX_CASUALTY})\nY = {REGEX_CASUALTY})\n"
        contract = f"Z = {REGEX_CASUALTY})\nW = {other})\n"
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_strip_casualties(plan, contract)
        assert _sweep_messages(caplog) == [
            LITERAL_WARNING + REGEX_CASUALTY,
            LITERAL_WARNING + other,
        ]


class TestSpanCasualties:
    def test_a_tag_wrapped_in_a_longer_span_is_a_casualty_but_declarations_are_not(self) -> None:
        wrapped = f"Write ``{REAL_TAG}`` in the file."
        assert engineering._span_casualties(f"   {wrapped}  \n") == [wrapped]
        at_end = f"- Writes the module. `{REAL_TAG}`"
        in_parens = f"- Writes the module (`{REAL_TAG}`) once."
        assert engineering._span_casualties(f"{at_end}\n{in_parens}\n") == []

    def test_a_span_holding_words_beside_a_tag_is_a_casualty(self) -> None:
        line = f"Mark it `see {REAL_TAG} here` now."
        assert engineering._span_casualties(line) == [line]

    def test_a_line_with_two_altered_spans_is_named_once(self) -> None:
        line = f"First ``{REAL_TAG}`` then `x {REAL_TAG}`."
        assert engineering._span_casualties(f"{line}\n{line}\n") == [line]

    def test_the_marker_without_a_tag_and_lines_without_the_marker_are_not_casualties(
        self,
    ) -> None:
        text = f"Name the `{MARKER}` marker in `code`.\n``x wrapped``\n"
        assert engineering._span_casualties(text) == []
        assert engineering._span_casualties("Plain ``x`` and `y`.\n") == []

    def test_a_casualty_in_both_texts_is_warned_once(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        line = f"Write ``{REAL_TAG}`` in the file."
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_strip_casualties(f"{line}\n", f"  {line}\n")
        assert _sweep_messages(caplog) == [SPAN_WARNING + line]

    def test_literal_warnings_precede_each_texts_span_warnings(
        self, agent: LSEAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        span_line = f"Write ``{REAL_TAG}`` in the file."
        plan = f"{span_line}\nX = {REGEX_CASUALTY})\n"
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_strip_casualties(plan, "")
        assert _sweep_messages(caplog) == [LITERAL_WARNING + REGEX_CASUALTY, SPAN_WARNING + span_line]


# --------------------------------------------------------------------------- step 9a


ABSENCE_WARNING = (
    "Milestone {n} prescribes an absence without the inspection-only marker (a test may "
    "assert a later method is absent): {line}"
)
PIN_WARNING = (
    "Milestone {n} pins a placeholder body to NotImplementedError (the milestone that fills "
    "it in will break the test): {line}"
)
SCOPED_WARNING = (
    "Milestone {n} verifies a scoped absence (test it behaviourally; a source grep breaks "
    "when a later milestone uses the name for another purpose): {line}"
)
R1_LINES = [
    "3. The module contains no stubs or declarations of `execute()`.",
    "4. `LSEAgent` does not declare `execute`.",
    "5. No `execute` method is declared on `LSEAgent`.",
    "6. `engineering.py` does not contain any execute stubs.",
]
R2_LINE = "Do NOT declare or stub `_finalize_plan` in this milestone."
PIN_LINE = "- `test_execute_stub`: asserts `execute()` raises `NotImplementedError`."
SCOPED_LINE = "Verify no `json.loads` call is used for parsing the markdown."


class TestAbsencePrescriptions:
    def test_absence_prescriptions_are_flagged(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        text = "\n".join(["# Milestone 7", "", *R1_LINES, ""])
        assert engineering._scan_absence_prescriptions(text) == R1_LINES
        (_milestones_dir(tmp_path) / "MILESTONE_7.md").write_text(text, encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_absence_prescriptions(_window(1), 7, str(tmp_path))
        assert _sweep_messages(caplog) == [ABSENCE_WARNING.format(n=7, line=line) for line in R1_LINES]

    def test_guarded_or_ordinary_prohibitions_are_not_flagged(self) -> None:
        text = (
            "The module contains no stubs of `execute()` (inspection-only — no test asserts "
            "absence).\n"
            "Do NOT use `print` for logging.\n"
            "Do NOT declare `execute()` here.\n"
        )
        assert engineering._scan_absence_prescriptions(text) == []
        # The same R1 line without its guard is flagged.
        assert engineering._scan_absence_prescriptions(
            "The module contains no stubs of `execute()`.\n"
        ) == ["The module contains no stubs of `execute()`."]

    def test_an_absence_verified_by_review_inspection_is_guarded(self) -> None:
        guarded = "The module contains no stubs of `execute()` (verified by review inspection)."
        assert engineering._scan_absence_prescriptions(guarded) == []

    def test_no_stub_clause_flags_the_first_line_only_without_a_guard(self) -> None:
        second = "You must not stub `_append_carries` either."
        assert engineering._scan_absence_prescriptions(f"{R2_LINE}\n{second}\n") == [R2_LINE]
        guarded = f"{R2_LINE}\n{second}\nThis is inspection-only.\n"
        assert engineering._scan_absence_prescriptions(guarded) == []

    def test_the_first_no_stub_line_is_appended_after_the_r1_hits(self) -> None:
        r1 = R1_LINES[0]
        text = f"Intro.\n{r1}\nMore.\n{R2_LINE}\n"
        assert engineering._scan_absence_prescriptions(text) == [r1, R2_LINE]

    def test_no_stub_clause_matches_a_whole_backticked_name_only(self) -> None:
        assert engineering._scan_absence_prescriptions(
            "Do NOT declare `_finalize_plan`.\n"
        ) == ["Do NOT declare `_finalize_plan`."]
        assert engineering._scan_absence_prescriptions(
            "Do NOT declare `execute_command_in_container`.\n"
        ) == []
        assert engineering._scan_absence_prescriptions(
            "Do NOT declare `_finalize_plan(self, plan_entries)`.\n"
        ) == []

    def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert engineering._scan_placeholder_pins(f"Intro.\n{PIN_LINE}\n") == [PIN_LINE]
        (_milestones_dir(tmp_path) / "MILESTONE_2.md").write_text(
            f"# M2\n{PIN_LINE}\n", encoding="utf-8"
        )
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_absence_prescriptions(_window(1), 2, str(tmp_path))
        assert _sweep_messages(caplog) == [PIN_WARNING.format(n=2, line=PIN_LINE)]

    def test_prescribing_a_placeholder_is_not_a_pin(self) -> None:
        line = "Declare `execute()` with a body that raises `NotImplementedError` until M18."
        assert engineering._scan_placeholder_pins(line) == []

    def test_the_permanent_no_placeholder_scan_is_not_a_pin(self) -> None:
        line = (
            "- A test asserts no function body in the module is a placeholder (a whole body "
            "of `raise NotImplementedError`)."
        )
        assert engineering._scan_placeholder_pins(line) == []

    def test_citing_the_no_placeholder_test_is_not_a_pin(self) -> None:
        cited = (
            "Keep `test_no_placeholder_function_bodies`: it asserts none raises "
            "NotImplementedError."
        )
        assert engineering._scan_placeholder_pins(cited) == []
        uncited = "Keep `test_execute_body`: it asserts it raises NotImplementedError."
        assert engineering._scan_placeholder_pins(uncited) == [uncited]

    def test_a_scoped_absence_phrased_as_a_verification_is_flagged(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert engineering._scan_scoped_absences(f"{SCOPED_LINE}\n") == [SCOPED_LINE]
        (_milestones_dir(tmp_path) / "MILESTONE_1.md").write_text(
            f"# M1\n{SCOPED_LINE}\n", encoding="utf-8"
        )
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_absence_prescriptions(_window(1), 1, str(tmp_path))
        assert _sweep_messages(caplog) == [SCOPED_WARNING.format(n=1, line=SCOPED_LINE)]

    def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged(self) -> None:
        line = f"{SCOPED_LINE[:-1]}, tested behaviourally with a decoy value."
        assert engineering._scan_scoped_absences(line) == []

    def test_warnings_come_in_pin_absence_scoped_order_per_file(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        text = f"{SCOPED_LINE}\n{R1_LINES[0]}\n{PIN_LINE}\n"
        (_milestones_dir(tmp_path) / "MILESTONE_3.md").write_text(text, encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_absence_prescriptions(_window(1), 3, str(tmp_path))
        assert _sweep_messages(caplog) == [
            PIN_WARNING.format(n=3, line=PIN_LINE),
            ABSENCE_WARNING.format(n=3, line=R1_LINES[0]),
            SCOPED_WARNING.format(n=3, line=SCOPED_LINE),
        ]

    def test_an_absence_in_the_carried_section_is_not_swept(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (_milestones_dir(tmp_path) / "MILESTONE_1.md").write_text(
            _with_carry("# M1\nBody.", R1_LINES[0]), encoding="utf-8"
        )
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_absence_prescriptions(_window(1), 1, str(tmp_path))
        assert _sweep_messages(caplog) == []

    def test_unreadable_files_are_skipped_and_the_third_still_reported(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = _four_file_window(tmp_path, f"# M3\n{R1_LINES[0]}\n")
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            agent._warn_absence_prescriptions(_window(4), 1, str(tmp_path))
        messages = _sweep_messages(caplog)
        assert len(messages) == 3
        assert messages[0].startswith(
            f"Could not read {directory / 'MILESTONE_1.md'} for the warning sweep: "
        )
        assert messages[1].startswith(
            f"Could not read {directory / 'MILESTONE_2.md'} for the warning sweep: "
        )
        assert messages[2] == ABSENCE_WARNING.format(n=3, line=R1_LINES[0])
        assert "MILESTONE_4" not in "\n".join(messages)


# --------------------------------------------------------------------------- step 9b


DROP_WARNING = (
    "Milestone {n} drops a test its golden bullet names (a must-carry the planner did not "
    "keep): {name}"
)
REPO_ROOT = Path(__file__).resolve().parents[3]


class TestGoldenMustCarryTests:
    def test_an_indented_continuation_line_is_read(self) -> None:
        golden = "1. One\n   REQUIRED test `test_a`.\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_a"]}

    def test_an_indented_numbered_line_does_not_open_a_bullet(self) -> None:
        golden = "1. One\n   2. nested `test_n`\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_n"]}

    def test_a_group_line_closes_the_open_bullet(self) -> None:
        golden = "1. One `test_a`\n**[G]** `test_g`\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_a"]}

    def test_a_heading_closes_the_open_bullet(self) -> None:
        golden = "1. One `test_a`\n## Notes `test_h`\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_a"]}

    def test_the_shipped_gate_golden(self) -> None:
        golden = (REPO_ROOT / "blueprints" / "fixtures" / "SD_90_Gate_Golden.golden.md").read_text(
            encoding="utf-8"
        )
        assert engineering._golden_must_carry_tests(golden) == {
            1: ["test_double_of_three"],
            2: ["test_negate_of_four"],
        }

    def test_each_name_belongs_to_the_last_bullet_naming_it(self) -> None:
        golden = (
            "1. **M1** Cites `test_x` and `test_y`.\n"
            "2. **M2** Moves `TestFoo::test_x` here.\n"
        )
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_y"], 2: ["test_x"]}

    def test_no_golden_carries_nothing(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert engineering._golden_must_carry_tests("") == {}
        (_milestones_dir(tmp_path) / "MILESTONE_1.md").write_text("Nothing.\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            assert agent._warn_dropped_must_carries({}, _window(1), 1, str(tmp_path)) == {}
        assert _sweep_messages(caplog) == []


class TestCarriesTestName:
    def test_cases(self) -> None:
        carries = engineering._carries_test_name
        assert carries("Add test_alpha to the suite.", "test_alpha") is True
        assert carries("Add test_alpha_more.", "test_alpha") is False
        assert carries("Do NOT write `test_alpha`.", "test_alpha") is False
        assert carries("Do NOT write `test_alpha`. Tests: test_alpha", "test_alpha") is True
        assert carries("Keep it.\nDo not write\n`test_alpha` again.", "test_alpha") is False

    def test_whole_word_match(self) -> None:
        assert engineering._carries_test_name("see test_alphab here", "test_alpha") is False
        assert engineering._carries_test_name("see my_test_alpha here", "test_alpha") is False
        assert engineering._carries_test_name("see test_alpha here", "test_alpha") is True

    @pytest.mark.parametrize(
        "prefix", ["Do not write `", "you must not redefine the ", "Never re-declare "]
    )
    def test_negated_mention_is_not_a_carry(self, prefix: str) -> None:
        assert engineering._carries_test_name(f"{prefix}test_alpha", "test_alpha") is False


class TestWarnDroppedMustCarries:
    def test_a_carried_name_is_not_warned(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (_milestones_dir(tmp_path) / "MILESTONE_1.md").write_text(
            "Add test_alpha to the suite.\n", encoding="utf-8"
        )
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            result = agent._warn_dropped_must_carries(
                {0: ["test_alpha"]}, _window(1), 1, str(tmp_path)
            )
        assert result == {}
        assert _sweep_messages(caplog) == []

    def test_a_name_kept_only_as_a_prefix_is_still_warned(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _milestones_dir(tmp_path) / "MILESTONE_5.md"
        path.write_text("Add test_alpha_more.\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            result = agent._warn_dropped_must_carries(
                {0: ["test_alpha"]}, _window(1), 5, str(tmp_path)
            )
        assert result == {0: ["test_alpha"]}
        assert _sweep_messages(caplog) == [DROP_WARNING.format(n=5, name="test_alpha")]
        assert path.read_text(encoding="utf-8") == "Add test_alpha_more.\n"

    def test_a_name_mentioned_only_as_do_not_write_is_still_warned(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (_milestones_dir(tmp_path) / "MILESTONE_1.md").write_text(
            "Do NOT write `test_alpha`.\n", encoding="utf-8"
        )
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            result = agent._warn_dropped_must_carries(
                {0: ["test_alpha"]}, _window(1), 1, str(tmp_path)
            )
        assert result == {0: ["test_alpha"]}
        assert _sweep_messages(caplog) == [DROP_WARNING.format(n=1, name="test_alpha")]

    def test_a_name_only_in_the_carried_section_is_dropped(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        (_milestones_dir(tmp_path) / "MILESTONE_1.md").write_text(
            _with_carry("# M1\nBody.", "REQUIRED test `test_alpha`."), encoding="utf-8"
        )
        result = agent._warn_dropped_must_carries(
            {0: ["test_alpha"]}, _window(1), 1, str(tmp_path)
        )
        assert result == {0: ["test_alpha"]}

    def test_unreadable_files_are_skipped_never_recorded_as_dropped(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = _four_file_window(tmp_path, "# M3\nNo tests here.\n")
        must_carries = {i: [f"test_case_{i}"] for i in range(4)}
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            result = agent._warn_dropped_must_carries(must_carries, _window(4), 1, str(tmp_path))
        assert result == {2: ["test_case_2"]}
        messages = _sweep_messages(caplog)
        assert len(messages) == 3
        assert messages[0].startswith(
            f"Could not read {directory / 'MILESTONE_1.md'} for the warning sweep: "
        )
        assert messages[1].startswith(
            f"Could not read {directory / 'MILESTONE_2.md'} for the warning sweep: "
        )
        assert messages[2] == DROP_WARNING.format(n=3, name="test_case_2")


# --------------------------------------------------------------------------- steps 6d / 9c


CARRY_CONTRACT = (
    "## 4 Architecture\n"
    "\n"
    "### 4.3 Stages\n"
    "\n"
    "The stages run in order.\n"
    "\n"
    "(1) Stage one.\n"
    "(2) Stage two.\n"
    "(3) Stage three.\n"
    "\n"
    "## 7 Acceptance\n"
    "\n"
    "### 7.1 Criteria\n"
    "\n"
    "- **Executor** criteria, in order:\n"
    "  1. Runs each milestone.\n"
    "  2. Commits once.\n"
    "     a. After Phase 2.\n"
    "\n"
    "     b. With a trailer.\n"
    "  3. Never pushes.\n"
    "- **Tier 1 extraction** reads the tags:\n"
    "  1. Tier one item.\n"
    "- **Tier 1b extraction** reads the rest:\n"
    "  1. Tier one-b item.\n"
    "- **Planner** criteria:\n"
    "  1. Plans the window.\n"
)
CARRY_GOLDEN = (
    "# Plan\n"
    "\n"
    "1. **M1 - Exec (Covers Contract §7.1).** Build the executor.\n"
    "   *Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)\n"
    "\n"
    "2. **M2 - Plain.** Nothing routed.\n"
)
CARRY_APPENDIX = (
    "1. **M1 - Exec (Covers Contract §7.1).** Build the executor.\n"
    "   *Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)\n"
    "\n"
    "*From the contract: §7.1 [Executor] 3, 1–3*\n"
    "\n"
    "- **Executor** criteria, in order:\n"
    "\n"
    "  3. Never pushes.\n"
    "  1. Runs each milestone.\n"
    "  2. Commits once.\n"
    "     a. After Phase 2.\n"
    "\n"
    "     b. With a trailer.\n"
    "\n"
    "*From the contract: §4.3 (2)–(3)*\n"
    "\n"
    "(2) Stage two.\n"
    "(3) Stage three."
)


class TestCarryConstants:
    def test_literals(self) -> None:
        assert engineering._CARRY_HEADING == "## Carried from the directive"
        assert engineering._CARRY_PREAMBLE == (
            "The text below is the directive's own, copied verbatim. Where it and the "
            "specification above differ, the text below governs."
        )
        assert engineering._CARRIED_FROM_PREFIX == "*From the contract: "
        assert engineering._CARRY_LINE_RE.pattern == r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$"
        assert engineering._CARRY_REF_RE.pattern == (
            r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$"
        )
        assert engineering._CARRY_ITEM_RE.pattern == r"^(\()?(\d+)(?(1)\))$"
        assert engineering._ITEM_MARKER_RE.pattern == r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]"
        assert engineering._GROUP_LEAD_RE.pattern == r"^[-*][ \t]+\*\*(.+?)\*\*"
        assert engineering._LIST_BREAK_RE.pattern == (
            r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])"
        )
        assert engineering._HISTORY_LABEL_RE.pattern == r"[ \t]*\((?i:amendments?) #[^()\n]*\)"


class TestContractSection:
    def test_an_unnumbered_heading_stays_inside(self) -> None:
        contract = "## 4 A\nx\n## Notes\ny\n## 5 B\nz\n"
        assert engineering._contract_section(contract, "4") == "x\n## Notes\ny\n"

    def test_a_deeper_numbered_heading_stays_inside(self) -> None:
        body = engineering._contract_section(CARRY_CONTRACT, "4")
        assert body is not None
        assert body.startswith("\n### 4.3 Stages\n")
        assert "## 7 Acceptance" not in body

    def test_a_missing_section_is_none(self) -> None:
        assert engineering._contract_section(CARRY_CONTRACT, "9") is None


class TestContractGroup:
    def test_a_label_matches_at_the_lead_start_without_a_word_or_dash_after(self) -> None:
        section = engineering._contract_section(CARRY_CONTRACT, "7.1")
        assert section is not None
        assert engineering._contract_group(section, "Tier 1") == [
            "- **Tier 1 extraction** reads the tags:",
            "  1. Tier one item.",
        ]
        with pytest.raises(ValueError) as excinfo:
            engineering._contract_group(section, "Exec")
        assert str(excinfo.value) == "0 groups led by [Exec], not one"

    def test_a_dash_after_the_label_is_not_a_match(self) -> None:
        section = "- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n"
        assert engineering._contract_group(section, "Executor") == ["- **Executor** two.", "  1. b", ""]

    def test_two_groups_led_by_the_label_raise(self) -> None:
        section = "- **Executor** one.\n  1. a\n- **Executor** two.\n  1. b\n"
        with pytest.raises(ValueError) as excinfo:
            engineering._contract_group(section, "Executor")
        assert str(excinfo.value) == "2 groups led by [Executor], not one"


class TestParseCarryItems:
    def test_numbers_and_ranges_in_the_order_written_each_once(self) -> None:
        assert engineering._parse_carry_items("3, 1–3") == ([3, 1, 2], False)
        assert engineering._parse_carry_items("(2)–(3)") == ([2, 3], True)
        assert engineering._parse_carry_items("(4), (1)-(2)") == ([4, 1, 2], True)

    @pytest.mark.parametrize(
        ("spec", "message"),
        [
            ("three", "'three' is not an item number or range"),
            ("1, x2", "'x2' is not an item number or range"),
            ("1–2–3", "'1–2–3' is not an item number or range"),
            ("3–1", "'3–1' runs backwards"),
            ("(1), 2", "it mixes (n) and n items"),
            ("(1)–2", "it mixes (n) and n items"),
        ],
    )
    def test_error_messages(self, spec: str, message: str) -> None:
        with pytest.raises(ValueError) as excinfo:
            engineering._parse_carry_items(spec)
        assert str(excinfo.value) == message


class TestResolveCarryRef:
    def test_a_group_ref_copies_lead_and_items_in_order(self) -> None:
        text, counts = engineering._resolve_carry_ref("§7.1 [Executor] 3, 1–3", CARRY_CONTRACT)
        assert text == (
            "*From the contract: §7.1 [Executor] 3, 1–3*\n"
            "\n"
            "- **Executor** criteria, in order:\n"
            "\n"
            "  3. Never pushes.\n"
            "  1. Runs each milestone.\n"
            "  2. Commits once.\n"
            "     a. After Phase 2.\n"
            "\n"
            "     b. With a trailer."
        )
        assert counts == [(3, 1, False), (1, 1, False), (2, 4, False)]

    def test_line_count_includes_a_blank_line_inside_the_item(self) -> None:
        _text, counts = engineering._resolve_carry_ref("§7.1 [Executor] 2", CARRY_CONTRACT)
        assert counts == [(2, 4, False)]

    def test_items_are_joined_and_trailing_whitespace_stripped_first_number_wins(self) -> None:
        contract = "## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"
        assert engineering._resolve_carry_ref("§4.3 (1)", contract) == (
            "*From the contract: §4.3 (1)*\n\n(1) alpha\n    more",
            [(1, 2, False)],
        )

    def test_a_section_item_keeps_its_continuation_and_not_the_intro(self) -> None:
        contract = (
            "## 6 Notes\nIntro line.\n\n(1) Alpha\n    continued here\n\n"
            "Closing paragraph.\n(2) Beta\n"
        )
        text, counts = engineering._resolve_carry_ref("§6 (1)", contract)
        assert text == "*From the contract: §6 (1)*\n\n(1) Alpha\n    continued here"
        assert counts == [(1, 2, False)]

    def test_tier_1_copies_nothing_of_tier_1b(self) -> None:
        text, _counts = engineering._resolve_carry_ref("§7.1 [Tier 1] 1", CARRY_CONTRACT)
        assert text == (
            "*From the contract: §7.1 [Tier 1] 1*\n\n- **Tier 1 extraction** reads the tags:\n\n"
            "  1. Tier one item."
        )
        assert "1b" not in text

    def test_missing_items_are_named_joined_by_comma(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            engineering._resolve_carry_ref("§7.1 [Executor] 3, 8, 9", CARRY_CONTRACT)
        assert str(excinfo.value) == "no item 8, 9 there"

    def test_the_block_begins_with_the_from_prefix_the_ref_and_a_star(self) -> None:
        ref = "§4.3 (2)–(3)"
        text, _counts = engineering._resolve_carry_ref(ref, CARRY_CONTRACT)
        assert text.startswith(f"{engineering._CARRIED_FROM_PREFIX}{ref}*\n")


class TestCarryResolutions:
    def test_every_bullet_maps_to_its_resolved_refs(self) -> None:
        resolutions = engineering._carry_resolutions(CARRY_GOLDEN, CARRY_CONTRACT)
        assert list(resolutions) == [1, 2]
        assert [ref for ref, _text, _items in resolutions[1]] == [
            "§7.1 [Executor] 3, 1–3",
            "§4.3 (2)–(3)",
        ]
        assert resolutions[2] == []

    def test_lazy_items(self) -> None:
        contract = "## 5 Rules\n(1) First.\n(2) Second.\nlazy tail\n(3) Third.\n\nA paragraph.\n"
        golden = "1. **M1**\n   *Carry:* §5 (1)–(3)\n"
        resolutions = engineering._carry_resolutions(golden, contract)
        assert resolutions[1][0][2] == [(1, 1, False), (2, 1, True), (3, 1, False)]


class TestCarryAppendices:
    def test_the_bullet_and_its_blocks_byte_for_byte(self) -> None:
        appendices = engineering._carry_appendices(CARRY_GOLDEN, CARRY_CONTRACT)
        assert appendices[1] == CARRY_APPENDIX
        assert appendices[2] == "2. **M2 - Plain.** Nothing routed."

    def test_tags_and_amendment_labels_are_stripped(self) -> None:
        golden = f"1. **M1** Build it (amendment #12). `{REAL_TAG}`\n   More text.\n"
        assert engineering._carry_appendices(golden, CARRY_CONTRACT) == {
            1: "1. **M1** Build it.\n   More text."
        }

    @pytest.mark.parametrize(
        ("ref", "message"),
        [
            ("§9.9 1", "the contract has no §9.9"),
            ("§7.1 [Nobody] 1", "0 groups led by [Nobody], not one"),
            ("§7.1 [Tier] 1", "2 groups led by [Tier], not one"),
            ("§7.1 [Executor] 3, 8, 9", "no item 8, 9 there"),
            ("§7.1 [Executor] (1), 2", "it mixes (n) and n items"),
            ("§7.1 [Executor] 3–1", "'3–1' runs backwards"),
            ("§7.1 [Executor] three", "'three' is not an item number or range"),
            ("7.1 [Executor] 1", "it is not of the form §<section> [<group>] <items>"),
        ],
    )
    def test_an_unresolvable_reference_raises(self, ref: str, message: str) -> None:
        golden = f"1. **M1** Build.\n   *Carry:* {ref}\n"
        with pytest.raises(RuntimeError) as excinfo:
            engineering._carry_appendices(golden, CARRY_CONTRACT)
        assert str(excinfo.value) == (
            f"Golden bullet 1 carries an unresolvable reference {ref!r}: {message}."
        )


class TestAppendCarries:
    def test_appends_under_the_heading_to_existing_files_only(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = _milestones_dir(tmp_path)
        (directory / "MILESTONE_1.md").write_text("# M1\n\nBody.\n\n\n", encoding="utf-8")
        (directory / "MILESTONE_2.md").write_text("# M2\n", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            count = agent._append_carries(
                {0: "Carried one.", 1: "", 2: "Carried three."}, _window(3), 1, str(tmp_path)
            )
        assert count == 1
        assert (directory / "MILESTONE_1.md").read_text(encoding="utf-8") == (
            "# M1\n\nBody.\n\n## Carried from the directive\n\n"
            "The text below is the directive's own, copied verbatim. Where it and the "
            "specification above differ, the text below governs.\n\nCarried one.\n"
        )
        assert (directory / "MILESTONE_2.md").read_text(encoding="utf-8") == "# M2\n"
        assert not (directory / "MILESTONE_3.md").exists()
        assert _sweep_messages(caplog) == [
            "Appended the directive's own text to 1 milestone file(s) under "
            "'## Carried from the directive'."
        ]

    def test_nothing_appended_logs_nothing(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (_milestones_dir(tmp_path) / "MILESTONE_1.md").write_text("# M1\n", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            assert agent._append_carries({}, _window(1), 1, str(tmp_path)) == 0
        assert _sweep_messages(caplog) == []

    def test_the_appended_section_is_what_the_sweeps_strip(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        path = _milestones_dir(tmp_path) / "MILESTONE_1.md"
        path.write_text("# M1\nBody.\n", encoding="utf-8")
        agent._append_carries({0: CARRY_APPENDIX}, _window(1), 1, str(tmp_path))
        assert engineering._read_for_sweep(path) == "# M1\nBody.\n"

    @pytest.mark.parametrize("error", [OSError("disk full"), KeyboardInterrupt()])
    def test_a_failed_write_unlinks_the_window_and_reraises(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: BaseException,
    ) -> None:
        directory = _milestones_dir(tmp_path)
        (directory / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        (directory / "MILESTONE_2.md").write_text("# M2\n", encoding="utf-8")
        (directory / "MILESTONE_3.md").write_text("# M3\n", encoding="utf-8")
        real_write_text = Path.write_text

        def failing_write_text(self: Path, *args: object, **kwargs: object) -> int:
            if self.name == "MILESTONE_3.md":
                raise error
            return real_write_text(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "write_text", failing_write_text)
        with pytest.raises(type(error)):
            agent._append_carries({0: "a", 1: "b"}, _window(2), 2, str(tmp_path))
        assert not (directory / "MILESTONE_2.md").exists()
        assert not (directory / "MILESTONE_3.md").exists()
        assert (directory / "MILESTONE_1.md").read_text(encoding="utf-8") == "keep"


# --------------------------------------------------------------------------- step 9d


CITATION_WARNING = (
    "Milestone {n} cites the carried section for text it does not hold (the coding agent "
    "never sees it): line {line_num}: {line}"
)
CARRIED_BODY = (
    "1. **M1 - Exec (Covers Contract §7.1 + §8.2).** Build it per §4.3.\n"
    "\n"
    "*From the contract: §7.1 [Executor] 1–2*\n"
    "\n"
    "- **Executor** criteria:\n"
    "\n"
    "  1. Runs `run_all` once.\n"
    "  2. Commits."
)


def _flagged(*lines: str) -> list[tuple[int, str]]:
    synthesized = "\n".join(["# Milestone", "", *lines])
    return engineering._false_carried_citations(_with_carry(synthesized, CARRIED_BODY))


class TestFalseCarriedCitations:
    def test_a_claim_citing_an_unheld_section_is_flagged_with_its_line(self) -> None:
        unheld = "See the carried section §7.1 and §9.9."
        held = "As carried, §7.1 [Executor] and §4.3 govern."
        assert _flagged(held, unheld) == [(4, unheld)]

    def test_a_section_only_in_the_covers_header_is_not_held(self) -> None:
        covers_only = "The carried section's §8.2 rules apply."
        cited = "The carried section's §4.3 rules apply."
        assert _flagged(covers_only, cited) == [(3, covers_only)]

    def test_group_citations(self) -> None:
        spaced = "Follow §7.1 [ `Executor` ] criteria."
        other_group = "Follow §7.1 [Planner] criteria."
        groupless_block = "Follow §4.3 [Stages] criteria."
        assert _flagged(spaced, other_group, groupless_block) == [(4, other_group)]

    def test_code_spans_are_neither_claims_nor_citations(self) -> None:
        claim_in_span = "The `as carried` note sits beside §9.9."
        cite_in_span = "As carried, see `§7.1 [Planner]` for the shape."
        claim_outside = "The as carried note sits beside §9.9."
        assert _flagged(claim_in_span, cite_in_span, claim_outside) == [(5, claim_outside)]

    def test_a_prescriptive_claim_without_a_section_checks_its_values(self) -> None:
        present = "Use the name as given in the carried section: `run_all`."
        absent = "Use the name as given in the carried section: `run_some`."
        not_prescriptive = "The carried section lists `run_some`."
        short = "See the carried section for `ab`."
        assert _flagged(present, absent, not_prescriptive, short) == [(4, absent)]

    def test_a_file_without_a_carried_section_gives_nothing(self) -> None:
        text = "# M1\nSee the carried section §9.9 and §7.1 [Planner].\n"
        assert engineering._false_carried_citations(text) == []

    def test_the_warning_and_the_return_map(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = _milestones_dir(tmp_path)
        clean = _with_carry("# M5\nAs carried, §7.1 [Executor] governs.", CARRIED_BODY)
        bad_line = "See the carried section §9.9."
        dirty = _with_carry(f"# M6\n\n{bad_line}", CARRIED_BODY)
        (directory / "MILESTONE_5.md").write_text(clean, encoding="utf-8")
        (directory / "MILESTONE_6.md").write_text(dirty, encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            result = agent._warn_false_carried_citations(_window(3), 5, str(tmp_path))
        assert result == {1: [3]}
        assert _sweep_messages(caplog) == [CITATION_WARNING.format(n=6, line_num=3, line=bad_line)]
        assert (directory / "MILESTONE_6.md").read_text(encoding="utf-8") == dirty

    def test_an_unreadable_file_is_logged_once_and_skipped(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _milestones_dir(tmp_path) / "MILESTONE_1.md"
        path.write_bytes(b"\xff\xfe\xfa")
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            result = agent._warn_false_carried_citations(_window(1), 1, str(tmp_path))
        assert result == {}
        messages = _sweep_messages(caplog)
        assert len(messages) == 1
        assert messages[0].startswith(f"Could not read {path} for the warning sweep: ")

    def test_resolved_blocks_begin_with_the_from_prefix(self) -> None:
        ref = "§7.1 [Executor] 1–2"
        text, _counts = engineering._resolve_carry_ref(ref, CARRY_CONTRACT)
        assert text.startswith(f"*From the contract: {ref}*")
        assert engineering._CARRIED_FROM_PREFIX == "*From the contract: "

    def test_citation_group_normalization(self) -> None:
        assert engineering._citation_group("  `Tier   1`  Extraction ") == "tier 1 extraction"


# =========================================================================== M18: execute()


LSE_WROTE = "LSE wrote {count} milestone file(s) starting at MILESTONE_{start}.md."
COVERAGE_PREFIX = "contract sections in no milestone slice: "
COVERAGE_WARNING = COVERAGE_PREFIX + "{ids} — prescription the LSE will never see"
APPENDED_INFO = (
    "Appended the directive's own text to {n} milestone file(s) under "
    "'## Carried from the directive'."
)
INDEX_HEADER = "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
INDEX_SEPARATOR = "|---|---|---|---|---|---|"

OFFSET_CONTRACT = (
    "# Contract\n"
    "\n"
    "## 1 Purpose\n"
    "GLOBAL-MARK\n"
    "\n"
    "## 2 Alpha\n"
    "ALPHA-MARK\n"
    "\n"
    "## 3 Beta\n"
    "BETA-MARK\n"
    "\n"
    "## 4 Unmapped\n"
    "UNMAPPED-MARK\n"
)
NESTED_CONTRACT = (
    "## 1 Purpose\nP\n\n"
    "## 4 Engine\nE\n\n"
    "### 4.1 Planner\nPL\n\n"
    "#### 4.1.1 Scope\nSC\n\n"
    "### 4.2 Executor\nEX\n"
)


def _gen(n: int, extra: str = "") -> str:
    """A generated milestone body for file number ``n``; ``extra`` lines sit in the body."""
    return (
        f"### Milestone {n}: Generated\n\nBody of milestone {n}.\n{extra}\n"
        "## Acceptance Criteria\n1. Works.\n\n## Verification\nRun the suite.\n"
    )


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    return project


def _exec_state(tmp_path: Path) -> dict:
    return {
        "agent_name": "orchestrator",
        "metadata": {"directive_path": str(tmp_path / "dirs" / "FEATURE_X.md")},
        "directive": "# FEATURE_X\n\nBuild it.\n",
        "project_context": str(_project(tmp_path)),
    }


def _exec_milestones(tmp_path: Path) -> Path:
    return _project(tmp_path) / ".ai" / "milestones"


def _seed_milestones(tmp_path: Path, *numbers: int) -> Path:
    directory = _exec_milestones(tmp_path)
    directory.mkdir(parents=True, exist_ok=True)
    for number in numbers:
        (directory / f"MILESTONE_{number}.md").write_text(f"old {number}\n", encoding="utf-8")
    return directory


def _exec_golden(*bullets: str, globals_line: str | None = None, gate_line: str | None = None) -> str:
    lines = ["# Golden Path", ""]
    if globals_line is not None:
        lines += [globals_line, ""]
    if gate_line is not None:
        lines += [gate_line, ""]
    lines += list(bullets)
    return "\n".join(lines) + "\n"


def _sidecars(
    agent: LSEAgent,
    monkeypatch: pytest.MonkeyPatch,
    *,
    contract: str = "",
    golden: str = "",
    plan: str | None = None,
) -> AsyncMock:
    """Mock the routing step: tier 3 (``plan`` omitted, the golden is the plan) or 4/5."""
    mock = AsyncMock(return_value=(contract, golden, golden if plan is None else plan))
    monkeypatch.setattr(agent, "_derive_stage65_sidecars", mock)
    return mock


def _primitive(
    agent: LSEAgent, monkeypatch: pytest.MonkeyPatch, body=_gen
) -> AsyncMock:
    """Mock the generation primitive; the real composer renders each prompt."""

    async def generate(prompt: tuple[str, str], milestone_num: int) -> str:
        return body(milestone_num)

    mock = AsyncMock(side_effect=generate)
    monkeypatch.setattr(agent, "_generate_with_retry", mock)
    return mock


def _composer(agent: LSEAgent, monkeypatch: pytest.MonkeyPatch, body=_gen) -> AsyncMock:
    """Mock the composer; each call's ``contract_excerpt`` is recorded on the mock."""

    async def compose(
        milestone_num: int, title: str, description: str, plan_text: str, contract_excerpt: str = ""
    ) -> tuple[int, str]:
        return (milestone_num, body(milestone_num))

    mock = AsyncMock(side_effect=compose)
    monkeypatch.setattr(agent, "_generate_milestone", mock)
    return mock


def _excerpts_by_file(composer: AsyncMock) -> dict[int, str]:
    return {call.args[0]: call.kwargs["contract_excerpt"] for call in composer.call_args_list}


def _mock_siblings(
    agent: LSEAgent,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sidecars: tuple[str, str, str] = ("", "", "1. **Alpha**: a\n2. **Beta**: b\n"),
    starting_number: int = 4,
) -> dict[str, MagicMock]:
    """Mock every sibling ``execute()`` calls (amendment #142)."""
    mocks: dict[str, MagicMock] = {
        "_derive_stage65_sidecars": AsyncMock(return_value=sidecars),
        "_compute_scope_map": MagicMock(return_value={}),
        "_slice_to_excerpts": MagicMock(return_value={}),
        "_warn_strip_casualties": MagicMock(),
        "_finalize_plan": MagicMock(return_value=starting_number),
        "_run_phase2_generation": AsyncMock(return_value=[(4, "a"), (5, "b")]),
        "_check_phase2_results": MagicMock(),
        "_append_carries": MagicMock(return_value=0),
        "_warn_dropped_must_carries": MagicMock(return_value={}),
        "_warn_absence_prescriptions": MagicMock(),
        "_warn_false_carried_citations": MagicMock(return_value={}),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(agent, name, mock)
    return mocks


def _lse_wrote(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for m in _sweep_messages(caplog) if m.startswith("LSE wrote ")]


def _coverage(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for m in _sweep_messages(caplog) if m.startswith(COVERAGE_PREFIX)]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.name == SWEEP_LOGGER and r.levelno == logging.WARNING
    ]


class TestOrchestrationConstants:
    def test_literals(self) -> None:
        assert engineering._GATE_SECTIONS_RE.pattern == r"^\*\*Gate sections:\*\*\s*(.+)$"
        assert engineering._GATE_SECTIONS_RE.flags & re.MULTILINE
        assert engineering._INDEX_ROW_RE.pattern == r"^\| (\d+) \|"
        assert engineering._MANIFEST_HEADING_RE.pattern == r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)"
        assert engineering._GENERATED_HEADING_RE.pattern == r"^###\s+Milestone\b[^\n:]*:?"
        assert engineering._LOCAL_LABEL_LEAD_RE.pattern == (
            r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)"
        )
        assert engineering._LOCAL_LABEL_TAIL_RE.pattern == r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$"
        assert engineering._INDEX_HEADER == f"{INDEX_HEADER}\n{INDEX_SEPARATOR}"


# --------------------------------------------------------------------------- input validation


class TestExecuteInputs:
    @pytest.mark.parametrize("key", ["directive", "project_context"])
    @pytest.mark.parametrize("value", ["absent", None, ""])
    async def test_missing_or_empty_required_key_raises(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        key: str,
        value: object,
    ) -> None:
        mocks = _mock_siblings(agent, monkeypatch)
        state = _exec_state(tmp_path)
        if value == "absent":
            del state[key]
        else:
            state[key] = value
        with pytest.raises(ValueError) as excinfo:
            await agent.execute(state)
        assert str(excinfo.value).startswith(f"LSEAgent.execute requires state['{key}']")
        mocks["_derive_stage65_sidecars"].assert_not_called()

    async def test_execute_binds_directive_path_fail_loud_before_any_sibling(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mocks = _mock_siblings(agent, monkeypatch)
        state = _exec_state(tmp_path)
        state["metadata"] = {}
        with pytest.raises(KeyError):
            await agent.execute(state)
        for mock in mocks.values():
            mock.assert_not_called()


# --------------------------------------------------------------------------- pipeline wiring


class TestExecuteWiring:
    async def test_duplicate_ordinal_raises_before_generation(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mocks = _mock_siblings(agent, monkeypatch)
        composer = _composer(agent, monkeypatch)
        monkeypatch.setattr(
            engineering, "_parse_plan", MagicMock(return_value=[(1, "A", "a"), (1, "B", "b")])
        )
        with pytest.raises(RuntimeError) as excinfo:
            await agent.execute(_exec_state(tmp_path))
        assert str(excinfo.value).startswith("Duplicate milestone ordinal 1 in the parsed plan. ")
        assert composer.call_count == 0
        assert mocks["_run_phase2_generation"].call_count == 0
        assert mocks["_finalize_plan"].call_count == 0
        assert mocks["_compute_scope_map"].call_count == 0

    async def test_check_phase2_results_receives_the_pipelines_values(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mocks = _mock_siblings(agent, monkeypatch, starting_number=4)
        gathered = [(4, "first"), (5, "second")]
        mocks["_run_phase2_generation"].return_value = gathered
        state = _exec_state(tmp_path)
        await agent.execute(state)
        phase2_args = mocks["_run_phase2_generation"].call_args.args
        assert len(phase2_args) == 5
        mocks["_check_phase2_results"].assert_called_once()
        args = mocks["_check_phase2_results"].call_args.args
        assert args[0] is gathered
        assert args[1] is phase2_args[0]
        assert args[2] == 4
        assert args[3] == state["project_context"]
        assert len(args) == 4

    async def test_finalize_and_phase2_get_the_pinned_arguments(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan = "1. **Alpha**: a\n2. **Beta**: b\n"
        mocks = _mock_siblings(agent, monkeypatch, sidecars=("", "", plan), starting_number=4)
        mocks["_slice_to_excerpts"].return_value = {1: "ONE", 2: "TWO"}
        state = _exec_state(tmp_path)
        await agent.execute(state)
        mocks["_finalize_plan"].assert_called_once_with(
            [(1, "Alpha", "a"), (2, "Beta", "b")],
            plan,
            state["project_context"],
            state["metadata"]["directive_path"],
        )
        entries, plan_text, excerpts, start, project = mocks["_run_phase2_generation"].call_args.args
        assert plan_text == plan
        assert excerpts == {0: "ONE", 1: "TWO"}
        assert (start, project) == (4, state["project_context"])

    @pytest.mark.parametrize(
        "sidecars",
        [
            ("## 1 C\n", "1. **Alpha**: a\n2. **Beta**: b\n", "1. **Alpha**: a\n2. **Beta**: b\n"),
            ("", "", "1. **Alpha**: a\n2. **Beta**: b\n"),
            ("## 1 C\n", "", "1. **M1 - Alpha**: a\n2. **M2 - Beta**: b\n"),
        ],
        ids=["tier3-golden-sidecar", "tier4-embedded-golden", "tier5-agile-plan"],
    )
    async def test_return_contract_per_routing_tier(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        sidecars: tuple[str, str, str],
    ) -> None:
        _mock_siblings(agent, monkeypatch, sidecars=sidecars, starting_number=4)
        state = _exec_state(tmp_path)
        returned = await agent.execute(state)
        directory = _exec_milestones(tmp_path)
        assert returned is state
        assert returned["agent_name"] == "lead_systems_engineer"
        assert returned["milestones_content"] == [
            str((directory / "MILESTONE_4.md").resolve()),
            str((directory / "MILESTONE_5.md").resolve()),
        ]


# --------------------------------------------------------------------------- re-keying


class TestExecuteReKeying:
    async def test_execute_renumbering_really_ran_on_the_offset_golden(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_milestones(tmp_path, 5)
        golden = _exec_golden(
            "20. **M1 - Alpha**: alpha scope (Covers Contract §2)",
            "21. **M2 - Beta**: beta scope (Covers Contract §3)",
            globals_line="**Global sections:** §1",
        )
        _sidecars(agent, monkeypatch, contract=OFFSET_CONTRACT, golden=golden)
        composer = _composer(agent, monkeypatch)
        state = _exec_state(tmp_path)
        await agent.execute(state)

        received = _excerpts_by_file(composer)
        assert sorted(received) == [6, 7]
        # File 6: position 0, golden ordinal 20. File 7: position 1, golden ordinal 21.
        assert "ALPHA-MARK" in received[6] and "BETA-MARK" not in received[6]
        assert "BETA-MARK" in received[7] and "ALPHA-MARK" not in received[7]
        assert "GLOBAL-MARK" in received[6] and "GLOBAL-MARK" in received[7]
        assert "UNMAPPED-MARK" not in received[6] and "UNMAPPED-MARK" not in received[7]
        directory = _exec_milestones(tmp_path)
        assert state["milestones_content"] == [
            str((directory / "MILESTONE_6.md").resolve()),
            str((directory / "MILESTONE_7.md").resolve()),
        ]
        assert (directory / "MILESTONE_5.md").read_text(encoding="utf-8") == "old 5\n"

    async def test_a_middle_bullet_without_a_map_gets_no_excerpt_and_shifts_nothing(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        golden = _exec_golden(
            "1. **M1 - Alpha**: alpha (Covers Contract §2)",
            "2. **M2 - Plain**: no map",
            "3. **M3 - Beta**: beta (Covers Contract §3)",
            globals_line="**Global sections:** §1",
        )
        _sidecars(agent, monkeypatch, contract=OFFSET_CONTRACT, golden=golden)
        composer = _composer(agent, monkeypatch)
        await agent.execute(_exec_state(tmp_path))
        received = _excerpts_by_file(composer)
        assert received[2] == ""
        assert "BETA-MARK" in received[3]
        assert "ALPHA-MARK" not in received[3]


# --------------------------------------------------------------------------- coverage sweep


class TestCoverageCompleteness:
    async def test_uncovered_sections_use_ancestor_and_descendant_closure(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        golden = _exec_golden(
            "1. **M1 - Planner**: plan (Covers Contract §4.1)",
            globals_line="**Global sections:** §1",
        )
        _sidecars(agent, monkeypatch, contract=NESTED_CONTRACT, golden=golden)
        _composer(agent, monkeypatch)
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        # §4 (ancestor of §4.1) and §4.1.1 (descendant) are covered; the sibling leaf is not.
        assert _coverage(caplog) == [COVERAGE_WARNING.format(ids="['4.2']")]

    async def test_uncovered_sections_skipped_when_nothing_was_sliced(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        golden = _exec_golden("1. **M1 - Planner**: plan, no map")
        _sidecars(agent, monkeypatch, contract=NESTED_CONTRACT, golden=golden)
        _composer(agent, monkeypatch)
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _coverage(caplog) == []

    async def test_a_fully_covered_contract_logs_no_uncovered_sections(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        golden = _exec_golden(
            "1. **M1 - Planner**: plan (Covers Contract §4.1.1)",
            "2. **M2 - Executor**: exec (Covers Contract §4.2)",
            globals_line="**Global sections:** §1",
        )
        _sidecars(agent, monkeypatch, contract=NESTED_CONTRACT, golden=golden)
        _composer(agent, monkeypatch)
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _coverage(caplog) == []

    async def test_a_gate_section_and_its_descendants_are_not_reported(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        contract = (
            "## 1 Purpose\nP\n\n## 4 Engine\nE\n\n### 4.1 Gate\nG\n\n"
            "#### 4.1.1 Gate detail\nGD\n\n### 4.2 Executor\nEX\n"
        )
        golden = _exec_golden(
            "1. **M1 - Purpose**: purpose (Covers Contract §1)",
            globals_line="**Global sections:** §1",
            gate_line="**Gate sections:** §4.1",
        )
        _sidecars(agent, monkeypatch, contract=contract, golden=golden)
        _composer(agent, monkeypatch)
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _coverage(caplog) == [COVERAGE_WARNING.format(ids="['4', '4.2']")]

    async def test_a_gate_is_never_sliced_and_leaves_no_warning(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        contract = (
            "## 1 Purpose\nP\n\n## 7 Seven\nSEVEN-INTRO\n\n### 7.1 One\nSEVEN-ONE\n\n"
            "### 7.2 Two\nSEVEN-TWO\n\n#### 7.2.1 Two one\nSEVEN-TWO-ONE\n"
        )
        golden = _exec_golden(
            "1. **M1 - One**: one (Covers Contract §7.1)",
            globals_line="**Global sections:** §1",
            gate_line="**Gate sections:** §7.2",
        )
        _sidecars(agent, monkeypatch, contract=contract, golden=golden)
        composer = _composer(agent, monkeypatch)
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _coverage(caplog) == []
        excerpt = _excerpts_by_file(composer)[1]
        assert "SEVEN-ONE" in excerpt
        assert "SEVEN-TWO" not in excerpt


# --------------------------------------------------------------------------- composer


class TestGenerateMilestone:
    async def test_generate_milestone_is_a_thin_composer(
        self, agent: LSEAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        render = MagicMock(return_value=("SYSTEM", "HUMAN"))
        primitive = AsyncMock(return_value="CONTENT")
        monkeypatch.setattr(agent, "_render_milestone_prompt", render)
        monkeypatch.setattr(agent, "_generate_with_retry", primitive)
        result = await agent._generate_milestone(7, "Title", "Desc", "PLAN", contract_excerpt="EX")
        render.assert_called_once_with(7, "Title", "Desc", "PLAN", contract_excerpt="EX")
        primitive.assert_awaited_once_with(("SYSTEM", "HUMAN"), 7)
        assert result == (7, "CONTENT")

    async def test_the_composer_defaults_to_an_empty_excerpt(
        self, agent: LSEAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        render = MagicMock(return_value=("S", "H"))
        monkeypatch.setattr(agent, "_render_milestone_prompt", render)
        monkeypatch.setattr(agent, "_generate_with_retry", AsyncMock(return_value="C"))
        await agent._generate_milestone(1, "T", "D", "P")
        assert render.call_args.kwargs == {"contract_excerpt": ""}


# --------------------------------------------------------------------------- heading stamp


class TestHeadingStamp:
    def test_heading_is_stamped_with_the_file_number(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        content = "### Milestone 3: M1 - Timing\n\nBody.\n\n### Milestone 4: M2 - Later\n"
        path = agent._write_milestone(10, content, str(tmp_path))
        assert path == tmp_path / ".ai" / "milestones" / "MILESTONE_10.md"
        assert path.read_text(encoding="utf-8") == (
            "### Milestone 10: Timing\n\nBody.\n\n### Milestone 4: M2 - Later\n"
        )

    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("M1 - Timing", "Timing"),
            ("M1 – Timing", "Timing"),
            ("M1 — Timing", "Timing"),
            ("M1: Timing", "Timing"),
            ("Report (M6)", "Report"),
        ],
    )
    def test_each_local_label_form_is_stripped(
        self, agent: LSEAgent, tmp_path: Path, title: str, expected: str
    ) -> None:
        tail = "\nBody keeps M1 - this.\n### Milestone 99: M3 - Decoy (M4)\n"
        path = agent._write_milestone(10, f"### Milestone 1: {title}{tail}", str(tmp_path))
        assert path.read_text(encoding="utf-8") == f"### Milestone 10: {expected}{tail}"

    @pytest.mark.parametrize(
        "title", ["M2M Bridge", "M2-Bridge", "M2", "(M6)", "M1 - ", "Retry M2 - later"]
    )
    def test_kept_titles_are_written_unchanged_after_the_stamp(
        self, agent: LSEAgent, tmp_path: Path, title: str
    ) -> None:
        path = agent._write_milestone(10, f"### Milestone 2: {title}\nbody\n", str(tmp_path))
        assert path.read_text(encoding="utf-8") == f"### Milestone 10: {title}\nbody\n"

    def test_a_blank_title_after_the_strip_returns_the_content_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            engineering, "_LOCAL_LABEL_LEAD_RE", re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+")
        )
        content = "### Milestone 10: M1 - \nbody\n"
        assert engineering._strip_local_label(content) == content

    def test_missing_heading_warns_and_keeps_content(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        content = "# Not a milestone heading\n\nM1 - Body.\n"
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            path = agent._write_milestone(7, content, str(tmp_path))
        assert path.read_text(encoding="utf-8") == content
        assert _sweep_messages(caplog) == [
            "No '### Milestone' heading found to normalize in milestone 7"
        ]


# --------------------------------------------------------------------------- synthesis archive


def _archive(agent: LSEAgent, project: Path, start: int, *entries: tuple[str, str]) -> None:
    plan_entries = [(start + i, title, "scope") for i, (title, _excerpt) in enumerate(entries)]
    excerpts = {i: excerpt for i, (_title, excerpt) in enumerate(entries)}
    agent._archive_lse_inputs(plan_entries, "PLAN", excerpts, start, str(project))


def _index_lines(project: Path) -> list[str]:
    return (project / ".ai" / "synthesis" / "INDEX.md").read_text(encoding="utf-8").splitlines()


def _cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip("|").split("|")]


class TestArchiveLseInputs:
    def test_writes_the_persona_prompts_and_index(self, agent: LSEAgent, tmp_path: Path) -> None:
        _archive(agent, tmp_path, 4, ("Alpha", "## 2 Alpha\nA\n"), ("Beta", ""))
        archive = tmp_path / ".ai" / "synthesis"
        assert (archive / "SYSTEM.md").read_text(encoding="utf-8") == PERSONA_TEXT
        _, human = agent._render_milestone_prompt(
            4, "Alpha", "scope", "PLAN", contract_excerpt="## 2 Alpha\nA\n"
        )
        assert (archive / "MILESTONE_4.prompt.md").read_text(encoding="utf-8") == human
        assert (archive / "MILESTONE_5.prompt.md").exists()
        lines = _index_lines(tmp_path)
        assert lines[:2] == [INDEX_HEADER, INDEX_SEPARATOR]
        assert lines[2] == (
            f"| 4 | Alpha | {GEMINI_MODEL} | {len(human):,} | {len('## 2 Alpha' + chr(10) + 'A' + chr(10)):,} | 2 |"
        )
        assert _cells(lines[3])[5] == "—"

    def test_a_later_plan_appends_to_the_index(self, agent: LSEAgent, tmp_path: Path) -> None:
        _archive(agent, tmp_path, 4, ("Alpha", ""), ("Beta", ""))
        _archive(agent, tmp_path, 6, ("Gamma", ""))
        lines = _index_lines(tmp_path)
        assert lines[0] == INDEX_HEADER
        assert lines[1] == INDEX_SEPARATOR
        assert [_cells(row)[1] for row in lines[2:]] == ["Alpha", "Beta", "Gamma"]

    def test_a_replanned_milestone_replaces_its_row(self, agent: LSEAgent, tmp_path: Path) -> None:
        _archive(agent, tmp_path, 4, ("Alpha", ""), ("Beta", ""))
        _archive(agent, tmp_path, 5, ("Beta again", ""))
        rows = [(_cells(row)[0], _cells(row)[1]) for row in _index_lines(tmp_path)[2:]]
        assert rows == [("4", "Alpha"), ("5", "Beta again")]

    def test_rows_sort_numerically(self, agent: LSEAgent, tmp_path: Path) -> None:
        _archive(agent, tmp_path, 10, ("Ten", ""))
        _archive(agent, tmp_path, 9, ("Nine", ""))
        assert [_cells(row)[0] for row in _index_lines(tmp_path)[2:]] == ["9", "10"]

    def test_the_model_column_is_the_workflow_model(self, agent: LSEAgent, tmp_path: Path) -> None:
        _archive(agent, tmp_path, 1, ("Alpha", ""))
        assert _cells(_index_lines(tmp_path)[2])[2] == GEMINI_MODEL

    def test_the_model_column_is_the_bound_default_model(
        self,
        blueprints: Path,
        factory: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(engineering, "get_default_gemini_model", lambda: "gemini-test")
        agent = LSEAgent()
        _archive(agent, tmp_path, 1, ("Alpha", ""))
        assert _cells(_index_lines(tmp_path)[2])[2] == "gemini-test"

    def test_synthesis_index_keeps_a_letter_suffixed_section_distinct(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        excerpt = "### 5.3 Base\nx\n\n### 5.3b Suffixed\ny\n"
        _archive(agent, tmp_path, 1, ("Alpha", excerpt))
        assert _cells(_index_lines(tmp_path)[2])[5] == "5.3, 5.3b"

    def test_synthesis_index_reports_the_sections_in_each_slice(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        excerpt = (
            "## 1 Purpose\nintro\n\n### 1.1 Detail\nd\n\n## 1 Purpose again\nmore\n\n"
            "```markdown\n## 9 Fenced heading\n```\n"
        )
        _archive(agent, tmp_path, 1, ("Alpha", excerpt), ("Beta", ""))
        rows = _index_lines(tmp_path)[2:]
        assert _cells(rows[0])[5] == "1, 1.1"
        assert _cells(rows[1])[5] == "—"

    def test_logs_the_archive(
        self, agent: LSEAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            _archive(agent, tmp_path, 1, ("Alpha", ""), ("Beta", ""))
        assert _sweep_messages(caplog) == [
            f"LSE synthesis inputs archived: 2 prompts → {tmp_path / '.ai' / 'synthesis'}"
        ]


# --------------------------------------------------------------------------- phase-2 gather


class TestRunPhase2Generation:
    async def test_archive_runs_before_any_generation(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        recorded: dict[str, object] = {}
        real_archive = agent._archive_lse_inputs

        def archive_spy(*args: object, **kwargs: object) -> None:
            order.append("archive")
            recorded["args"], recorded["kwargs"] = args, kwargs
            real_archive(*args, **kwargs)

        async def failing(prompt: tuple[str, str], milestone_num: int) -> str:
            order.append(f"generate {milestone_num}")
            raise RuntimeError("generation failed")

        monkeypatch.setattr(agent, "_archive_lse_inputs", archive_spy)
        monkeypatch.setattr(agent, "_generate_with_retry", AsyncMock(side_effect=failing))
        _sidecars(agent, monkeypatch, plan="1. **Alpha**: a\n2. **Beta**: b\n")
        state = _exec_state(tmp_path)
        with pytest.raises(RuntimeError, match="Incomplete milestone generation"):
            await agent.execute(state)

        assert order[0] == "archive"
        assert sorted(order[1:]) == ["generate 1", "generate 2"]
        args = recorded["args"]
        assert recorded["kwargs"] == {}
        assert len(args) == 5  # type: ignore[arg-type]
        assert args[0] == [(1, "Alpha", "a"), (2, "Beta", "b")]  # type: ignore[index]
        assert args[1:] == ("1. **Alpha**: a\n2. **Beta**: b\n", {0: "", 1: ""}, 1,  # type: ignore[index]
                            state["project_context"])
        archive = _project(tmp_path) / ".ai" / "synthesis"
        assert (archive / "MILESTONE_1.prompt.md").exists()
        assert (archive / "MILESTONE_2.prompt.md").exists()
        assert (archive / "INDEX.md").exists()
        assert not (_exec_milestones(tmp_path) / "MILESTONE_1.md").exists()

    async def test_gather_cancellation_removes_the_window_and_keeps_synthesis(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def compose(
            milestone_num: int, title: str, description: str, plan_text: str,
            contract_excerpt: str = "",
        ) -> tuple[int, str]:
            if milestone_num == 2:
                raise asyncio.CancelledError
            return (milestone_num, _gen(milestone_num))

        monkeypatch.setattr(agent, "_generate_milestone", AsyncMock(side_effect=compose))
        _sidecars(agent, monkeypatch, plan="1. **Alpha**: a\n2. **Beta**: b\n")
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            with pytest.raises(RuntimeError) as excinfo:
                await agent.execute(_exec_state(tmp_path))
        assert str(excinfo.value) == (
            "Incomplete milestone generation: 1/2 succeeded. Missing milestones: [2]. "
            "Errors: ['CancelledError: ']"
        )
        directory = _exec_milestones(tmp_path)
        assert not (directory / "MILESTONE_1.md").exists()
        assert not (directory / "MILESTONE_2.md").exists()
        archive = _project(tmp_path) / ".ai" / "synthesis"
        assert (archive / "MILESTONE_2.prompt.md").exists()
        assert (archive / "INDEX.md").exists()
        assert _lse_wrote(caplog) == []

    async def test_a_malformed_result_is_named_by_its_repr(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent, "_generate_milestone", AsyncMock(return_value="oops"))
        with pytest.raises(RuntimeError) as excinfo:
            await agent._run_phase2_generation([(1, "A", "")], "PLAN", {}, 1, str(tmp_path))
        assert str(excinfo.value) == (
            "Incomplete milestone generation: 0/1 succeeded. Missing milestones: [1]. "
            "Errors: [\"invalid result shape: 'oops'\"]"
        )

    async def test_one_response_per_milestone_is_written_byte_for_byte(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def body(n: int) -> str:
            return (
                f"### Milestone {n}: Part {n}\n\nBody {n}.\n\n<<<MILESTONE_BOUNDARY>>>\n\n"
                "### Milestone 99: decoy\n\n```json\n{\"x\": 1}\n```\n"
            )

        primitive = _primitive(agent, monkeypatch, body)
        entries = [(4, "A", ""), (5, "B", ""), (6, "C", "")]
        results = await agent._run_phase2_generation(entries, "PLAN", {}, 4, str(tmp_path))
        assert primitive.call_count == 3
        directory = tmp_path / ".ai" / "milestones"
        for n in (4, 5, 6):
            assert (directory / f"MILESTONE_{n}.md").read_text(encoding="utf-8") == body(n)
        assert results == [(n, body(n)) for n in (4, 5, 6)]

    async def test_seventh_of_seven_write_failing_removes_the_six(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _primitive(agent, monkeypatch)
        real_write = agent._write_milestone

        def write(num: int, content: str, project_context: str) -> Path:
            if num == 7:
                raise OSError("disk full")
            return real_write(num, content, project_context)

        monkeypatch.setattr(agent, "_write_milestone", write)
        entries = [(n, f"T{n}", "") for n in range(1, 8)]
        with pytest.raises(OSError):
            await agent._run_phase2_generation(entries, "PLAN", {}, 1, str(tmp_path))
        directory = tmp_path / ".ai" / "milestones"
        assert sorted(directory.glob("MILESTONE_*.md")) == []
        assert (tmp_path / ".ai" / "synthesis" / "INDEX.md").exists()

    @pytest.mark.parametrize("error", [OSError("disk full"), KeyboardInterrupt()])
    async def test_a_failed_write_through_execute_removes_the_window_only(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: BaseException,
    ) -> None:
        directory = _exec_milestones(tmp_path)
        directory.mkdir(parents=True)
        (directory / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        golden = _exec_golden("1. **A**: a", "2. **B**: b", "3. **C**: c")
        _sidecars(agent, monkeypatch, golden=golden)
        _primitive(agent, monkeypatch)
        real_write_text = Path.write_text

        def failing_write_text(self: Path, *args: object, **kwargs: object) -> int:
            if self.name == "MILESTONE_3.md":
                raise error
            return real_write_text(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "write_text", failing_write_text)
        with pytest.raises(type(error)):
            await agent.execute(_exec_state(tmp_path))
        for n in (2, 3, 4):
            assert not (directory / f"MILESTONE_{n}.md").exists()
        assert (directory / "MILESTONE_1.md").read_text(encoding="utf-8") == "keep"


# --------------------------------------------------------------------------- realized-file check


class TestCheckPhase2Results:
    def test_near_miss_names_do_not_count(self, agent: LSEAgent, tmp_path: Path) -> None:
        directory = _milestones_dir(tmp_path)
        for name in (
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        ):
            (directory / name).write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError) as excinfo:
            agent._check_phase2_results([], [(3, "T", "")], 3, str(tmp_path))
        assert str(excinfo.value) == "Missing expected milestone files: {3}"

    def test_a_missing_window_file_removes_the_window(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        directory = _milestones_dir(tmp_path)
        (directory / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        (directory / "MILESTONE_2.md").write_text("two", encoding="utf-8")
        with pytest.raises(RuntimeError) as excinfo:
            agent._check_phase2_results([], _window(2), 2, str(tmp_path))
        assert str(excinfo.value) == "Missing expected milestone files: {3}"
        assert not (directory / "MILESTONE_2.md").exists()
        assert (directory / "MILESTONE_1.md").read_text(encoding="utf-8") == "keep"

    def test_a_complete_window_passes_and_ignores_files_outside_it(
        self, agent: LSEAgent, tmp_path: Path
    ) -> None:
        directory = _milestones_dir(tmp_path)
        for n in (1, 2, 3, 9):
            (directory / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        agent._check_phase2_results([], _window(2), 2, str(tmp_path))
        assert sorted(p.name for p in directory.iterdir()) == [
            "MILESTONE_1.md", "MILESTONE_2.md", "MILESTONE_3.md", "MILESTONE_9.md"
        ]


# --------------------------------------------------------------------------- success log


class TestSuccessLog:
    async def test_a_clean_run_logs_the_line(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _sidecars(agent, monkeypatch, plan="1. **Alpha**: a\n2. **Beta**: b\n")
        _primitive(agent, monkeypatch)
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _lse_wrote(caplog) == ["LSE wrote 2 milestone file(s) starting at MILESTONE_1.md."]

    async def test_a_failed_gather_logs_no_line(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _sidecars(agent, monkeypatch, plan="1. **Alpha**: a\n2. **Beta**: b\n")
        monkeypatch.setattr(
            agent, "_generate_with_retry", AsyncMock(side_effect=RuntimeError("boom"))
        )
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            with pytest.raises(RuntimeError):
                await agent.execute(_exec_state(tmp_path))
        assert _lse_wrote(caplog) == []

    async def test_a_failed_real_check_logs_no_line(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _sidecars(agent, monkeypatch, plan="1. **Alpha**: a\n2. **Beta**: b\n")

        async def gather_writing_one(
            plan_entries: list, plan_text: str, excerpts: dict, starting_number: int,
            project_context: str,
        ) -> list[tuple[int, str]]:
            agent._write_milestone(starting_number, _gen(starting_number), project_context)
            return [(starting_number, "a"), (starting_number + 1, "b")]

        monkeypatch.setattr(agent, "_run_phase2_generation", gather_writing_one)
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            with pytest.raises(RuntimeError) as excinfo:
                await agent.execute(_exec_state(tmp_path))
        assert str(excinfo.value) == "Missing expected milestone files: {2}"
        assert not (_exec_milestones(tmp_path) / "MILESTONE_1.md").exists()
        assert _lse_wrote(caplog) == []

    async def test_a_failed_append_logs_no_line(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _sidecars(agent, monkeypatch, plan="1. **Alpha**: a\n")
        _primitive(agent, monkeypatch)
        monkeypatch.setattr(agent, "_append_carries", MagicMock(side_effect=RuntimeError("x")))
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            with pytest.raises(RuntimeError, match="^x$"):
                await agent.execute(_exec_state(tmp_path))
        assert _lse_wrote(caplog) == []

    async def test_sweeps_run_in_canonical_order_before_the_line(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        names = [
            "_append_carries",
            "_warn_dropped_must_carries",
            "_warn_absence_prescriptions",
            "_warn_false_carried_citations",
        ]
        for name in names:
            real = getattr(agent, name)

            def spy(*args: object, _name: str = name, _real=real, **kwargs: object) -> object:
                order.append(_name)
                return _real(*args, **kwargs)

            monkeypatch.setattr(agent, name, spy)

        class _Recorder(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if record.getMessage().startswith("LSE wrote "):
                    order.append("LSE wrote")

        handler = _Recorder(level=logging.INFO)
        logger = logging.getLogger(SWEEP_LOGGER)
        previous = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            _sidecars(agent, monkeypatch, golden=_exec_golden("1. **A**: a", "2. **B**: b"))
            _primitive(agent, monkeypatch)
            await agent.execute(_exec_state(tmp_path))
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous)
        assert [name for name in order if name != "LSE wrote"] == names
        assert order[-1] == "LSE wrote"


# --------------------------------------------------------------------------- sweeps via execute


class TestExecuteSweeps:
    @pytest.mark.parametrize(
        ("line", "template"),
        [(R1_LINES[0], ABSENCE_WARNING), (PIN_LINE, PIN_WARNING), (SCOPED_LINE, SCOPED_WARNING)],
        ids=["absence", "placeholder-pin", "scoped-absence"],
    )
    async def test_each_absence_scan_warns_through_execute(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        line: str,
        template: str,
    ) -> None:
        _sidecars(agent, monkeypatch, plan="1. **Alpha**: a\n")
        _primitive(agent, monkeypatch, lambda n: _gen(n, extra=line))
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _warnings(caplog) == [template.format(n=1, line=line)]

    async def test_a_dropped_test_warns_once_without_regenerating(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _sidecars(agent, monkeypatch, golden=_exec_golden("1. **A**: writes `test_gone`."))
        primitive = _primitive(agent, monkeypatch)
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert primitive.call_count == 1
        text = (_exec_milestones(tmp_path) / "MILESTONE_1.md").read_text(encoding="utf-8")
        assert text.startswith(_gen(1).rstrip("\n"))
        assert _warnings(caplog) == [DROP_WARNING.format(n=1, name="test_gone")]

    async def test_drop_warnings_use_the_file_number(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _seed_milestones(tmp_path, 1, 2, 3, 4, 5)
        golden = _exec_golden(
            "1. **A**: writes `test_one`.", "2. **B**: nothing.", "3. **C**: writes `test_three`."
        )
        _sidecars(agent, monkeypatch, golden=golden)
        _primitive(agent, monkeypatch)
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _warnings(caplog) == [
            DROP_WARNING.format(n=6, name="test_one"),
            DROP_WARNING.format(n=8, name="test_three"),
        ]

    async def test_must_carries_are_keyed_before_renumbering(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        golden = _exec_golden(
            "7. **A**: writes `test_one`.", "8. **B**: nothing.", "9. **C**: writes `test_three`."
        )
        _sidecars(agent, monkeypatch, golden=golden)
        _primitive(agent, monkeypatch)
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _warnings(caplog) == [
            DROP_WARNING.format(n=1, name="test_one"),
            DROP_WARNING.format(n=3, name="test_three"),
        ]

    @pytest.mark.parametrize(
        ("bodies", "expected"),
        [
            ({1: "Adds test_one.", 2: "Adds test_three.", 3: ""}, [(3, "test_three")]),
            ({1: "Adds test_one.", 2: "", 3: "Adds test_three."}, []),
        ],
        ids=["third-checked-against-third-only", "own-milestone-carries-it"],
    )
    async def test_a_middle_bullet_naming_no_test_shifts_nothing(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        bodies: dict[int, str],
        expected: list[tuple[int, str]],
    ) -> None:
        golden = _exec_golden(
            "1. **A**: writes `test_one`.", "2. **B**: nothing.", "3. **C**: writes `test_three`."
        )
        _sidecars(agent, monkeypatch, golden=golden)
        _primitive(agent, monkeypatch, lambda n: _gen(n, extra=bodies[n]))
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _warnings(caplog) == [DROP_WARNING.format(n=n, name=name) for n, name in expected]

    async def test_an_unsliced_contract_code_span_casualty_warns_once(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        span_line = f"Write ``{REAL_TAG}`` in the file."
        contract = OFFSET_CONTRACT + f"\n## 5 Unsliced\n{span_line}\n"
        golden = _exec_golden(
            "1. **A**: a (Covers Contract §2)", globals_line="**Global sections:** §1"
        )
        _sidecars(agent, monkeypatch, contract=contract, golden=golden)
        _primitive(agent, monkeypatch)
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert [m for m in _warnings(caplog) if m.startswith(SPAN_WARNING)] == [
            SPAN_WARNING + span_line
        ]

    async def test_a_contract_regex_casualty_warns_once(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        contract = OFFSET_CONTRACT + f"\n## 5 Regexes\nX = {REGEX_CASUALTY})\n"
        golden = _exec_golden(
            "1. **A**: a (Covers Contract §2)", globals_line="**Global sections:** §1"
        )
        _sidecars(agent, monkeypatch, contract=contract, golden=golden)
        _primitive(agent, monkeypatch)
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert REGEX_CASUALTY not in golden
        assert [m for m in _warnings(caplog) if m.startswith(LITERAL_WARNING)] == [
            LITERAL_WARNING + REGEX_CASUALTY
        ]


# --------------------------------------------------------------------------- carried text


def _carried(generation: str, bullet: str) -> str:
    return (
        f"{generation.rstrip(chr(10))}\n\n## Carried from the directive\n\n"
        f"{engineering._CARRY_PREAMBLE}\n\n{bullet}\n"
    )


class TestExecuteCarriedText:
    async def test_each_file_ends_with_its_own_bullet(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        directory = _seed_milestones(tmp_path, 1, 2, 3, 4, 5)
        golden = _exec_golden(
            f"1. **A**: alpha. *Must-carry (amendment #12):* keep it. `{REAL_TAG}`",
            "2. **B**: beta.",
        )
        _sidecars(agent, monkeypatch, golden=golden)
        _primitive(agent, monkeypatch)
        await agent.execute(_exec_state(tmp_path))
        assert (directory / "MILESTONE_6.md").read_text(encoding="utf-8") == _carried(
            _gen(6), "1. **A**: alpha. *Must-carry:* keep it."
        )
        assert (directory / "MILESTONE_7.md").read_text(encoding="utf-8") == _carried(
            _gen(7), "2. **B**: beta."
        )
        assert (directory / "MILESTONE_5.md").read_text(encoding="utf-8") == "old 5\n"

    async def test_a_plan_without_a_golden_appends_nothing(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _sidecars(agent, monkeypatch, plan="1. **Alpha**: a\n")
        _primitive(agent, monkeypatch)
        await agent.execute(_exec_state(tmp_path))
        assert (_exec_milestones(tmp_path) / "MILESTONE_1.md").read_text(encoding="utf-8") == _gen(1)

    async def test_an_unresolvable_carry_raises_before_any_write_or_call(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        golden = _exec_golden("1. **A**: a.\n   *Carry:* §7.1 [Executor] 9")
        _sidecars(agent, monkeypatch, contract=CARRY_CONTRACT, golden=golden)
        primitive = _primitive(agent, monkeypatch)
        with pytest.raises(RuntimeError, match="unresolvable reference"):
            await agent.execute(_exec_state(tmp_path))
        assert primitive.call_count == 0
        assert not _exec_milestones(tmp_path).exists()

    async def test_carried_text_is_not_read_by_the_drop_or_absence_sweeps(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        golden = _exec_golden("1. **A**: writes `test_gone`. The module contains no stubs.")
        _sidecars(agent, monkeypatch, golden=golden)
        _primitive(agent, monkeypatch)
        with caplog.at_level(logging.WARNING, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert _warnings(caplog) == [DROP_WARNING.format(n=1, name="test_gone")]
        text = (_exec_milestones(tmp_path) / "MILESTONE_1.md").read_text(encoding="utf-8")
        assert "test_gone" in text.split("## Carried from the directive", 1)[1]

    async def test_the_archive_holds_no_carried_heading_and_the_file_does(
        self, agent: LSEAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _sidecars(agent, monkeypatch, golden=_exec_golden("1. **A**: a."))
        _primitive(agent, monkeypatch)
        await agent.execute(_exec_state(tmp_path))
        prompt = (_project(tmp_path) / ".ai" / "synthesis" / "MILESTONE_1.prompt.md").read_text(
            encoding="utf-8"
        )
        assert "## Carried from the directive" not in prompt
        text = (_exec_milestones(tmp_path) / "MILESTONE_1.md").read_text(encoding="utf-8")
        assert "## Carried from the directive" in text

    async def test_a_clean_three_bullet_run_logs_the_append(
        self,
        agent: LSEAgent,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _sidecars(agent, monkeypatch, golden=_exec_golden("1. **A**: a.", "2. **B**: b.", "3. **C**: c."))
        _primitive(agent, monkeypatch)
        with caplog.at_level(logging.INFO, logger=SWEEP_LOGGER):
            await agent.execute(_exec_state(tmp_path))
        assert APPENDED_INFO.format(n=3) in _sweep_messages(caplog)
