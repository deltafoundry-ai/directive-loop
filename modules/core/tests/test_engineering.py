"""Tests for the LSEAgent class, persona loading and plan methods (M10)."""

import ast
import asyncio
import inspect
import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import app.core.agents.engineering as engineering
from app.core.agents.engineering import (
    _COMPLETE_LINE_ENDINGS,
    _MAX_OUTPUT_TOKENS,
    _MILESTONE_TRUNCATION_REMEDY,
    LSEAgent,
    _NoRetryError,
    _extract_golden_path,
    _load_lse_persona,
    _normalize_section_id,
    _parse_plan,
)
from app.core.config_loader import get_default_gemini_model


@pytest.fixture
def agent():
    with patch.object(engineering.llm_factory, "create_llm_client") as factory:
        factory.return_value = MagicMock()
        yield LSEAgent()


def test_missing_persona_raises_naming_path(tmp_path, monkeypatch):
    monkeypatch.setattr(engineering, "resolve_blueprints_dir", lambda: tmp_path)
    expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"
    with patch.object(engineering.llm_factory, "create_llm_client"):
        with pytest.raises(RuntimeError) as excinfo:
            LSEAgent()
    assert str(excinfo.value).startswith(f"LSE persona file not found: {expected}")


def test_persona_loaded_from_override_dir(tmp_path, monkeypatch):
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text("persona-text", encoding="utf-8")
    monkeypatch.setattr(engineering, "resolve_blueprints_dir", lambda: tmp_path)
    assert _load_lse_persona() == "persona-text"
    with patch.object(engineering.llm_factory, "create_llm_client"):
        assert LSEAgent()._persona == "persona-text"


def test_load_lse_persona_ast_single_return_single_raise():
    tree = ast.parse(inspect.getsource(_load_lse_persona))
    nodes = list(ast.walk(tree))
    assert sum(isinstance(n, ast.Return) for n in nodes) == 1
    assert sum(isinstance(n, ast.Raise) for n in nodes) == 1


def test_llm_factory_called_with_exact_three_kwargs():
    with patch.object(engineering.llm_factory, "create_llm_client") as factory:
        agent = LSEAgent(llm_config={"ignored": True})
    factory.assert_called_once_with(
        provider="google",
        model=get_default_gemini_model(),
        max_output_tokens=65536,
    )
    assert agent._model == get_default_gemini_model()
    assert agent._llm is factory.return_value
    assert agent._persona


def test_no_placeholder_function_bodies():
    tree = ast.parse(inspect.getsource(engineering))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = [
            stmt
            for stmt in node.body
            if not (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            )
        ]
        placeholder = len(body) == 0 or (
            len(body) == 1
            and (
                isinstance(body[0], ast.Pass)
                or (
                    isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and body[0].value.value is Ellipsis
                )
                or (
                    isinstance(body[0], ast.Raise)
                    and (
                        (
                            isinstance(body[0].exc, ast.Name)
                            and body[0].exc.id == "NotImplementedError"
                        )
                        or (
                            isinstance(body[0].exc, ast.Call)
                            and isinstance(body[0].exc.func, ast.Name)
                            and body[0].exc.func.id == "NotImplementedError"
                        )
                    )
                )
            )
        )
        assert not placeholder, f"placeholder body in {node.name}"


class TestSharedHelpers:
    def test_directive_path(self, agent):
        state = {"metadata": {"directive_path": "/tmp/dir/my_directive.md"}}
        assert agent._directive_path(state) == Path("/tmp/dir/my_directive.md")

    def test_sidecar(self, agent):
        result = agent._sidecar(Path("/tmp/dir/my_directive.md"), ".contract.md")
        assert result == Path("/tmp/dir/my_directive.contract.md")


def test_normalize_section_id():
    assert _normalize_section_id(" § 4.7.1 ") == "4.7.1"
    assert _normalize_section_id("4.7.1") == "4.7.1"


class TestExtractGoldenPath:
    def test_missing_wisdom(self):
        assert _extract_golden_path("### Golden Path\nbody\n") is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Next\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_extracts_body(self):
        text = (
            "## Distilled Wisdom\n### Golden Path\n1. one\n2. two\n"
            "### Pitfalls\nx\n## Other\ny\n"
        )
        assert _extract_golden_path(text) == "1. one\n2. two"

    def test_golden_path_after_next_section_ignored(self):
        text = "## Distilled Wisdom\nintro\n## Other\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_heading_prefix_match(self):
        text = "## Distilled Wisdom (v2)\n### Golden Path: ordered\nbody\n"
        assert _extract_golden_path(text) == "body"


def test_extract_golden_path_h1_terminator():
    text = "## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n"
    assert _extract_golden_path(text) == "body"


def test_extract_golden_path_immediate_subheading_returns_none():
    text = "## Distilled Wisdom\n### Golden Path\n### Pitfalls\nstuff\n"
    assert _extract_golden_path(text) is None


class TestParsePlan:
    def test_em_dash(self):
        assert _parse_plan("1. Title — Scope") == [(1, "Title", "Scope")]

    def test_en_dash(self):
        assert _parse_plan("2. Title – Scope") == [(2, "Title", "Scope")]

    def test_colon(self):
        assert _parse_plan("3. Title: Scope") == [(3, "Title", "Scope")]

    def test_hyphen_is_not_a_separator(self):
        assert _parse_plan("1. M1 - Title") == [(1, "M1 - Title", "")]

    def test_no_separator(self):
        assert _parse_plan("4. Just a title") == [(4, "Just a title", "")]

    def test_empty(self):
        assert _parse_plan("nothing numbered here\n") == []

    def test_list_marker_stripped(self):
        assert _parse_plan("- 5. **M5 - X**: Do it") == [(5, "M5 - X", "Do it")]


def test_parse_plan_bold_stripping():
    assert _parse_plan("12. **M12 - Derive: Sidecars and routing.**") == [
        (12, "M12 - Derive", "Sidecars and routing.")
    ]


def test_parse_plan_first_separator_only():
    assert _parse_plan("1. A: b: c — d") == [(1, "A", "b: c — d")]


def test_parse_plan_skips_indented_sublists():
    text = "1. **M1 - A**: top\n   1. sub-item\n\t2. tab-item\n2. **M2 - B**: next\n"
    assert _parse_plan(text) == [(1, "M1 - A", "top"), (2, "M2 - B", "next")]


async def test_logs_planning_mode_at_info(agent, caplog):
    agent._llm.generate = AsyncMock(return_value=MagicMock(text="1. A: b"))
    with caplog.at_level(logging.INFO, logger=engineering.logger.name):
        text = await agent._generate_plan({"directive": "D"})
    assert text == "1. A: b"
    records = [
        r
        for r in caplog.records
        if r.getMessage() == "Generating milestone plan in planning mode."
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].name == engineering.__name__


async def test_prompt_assembly_three_sections_in_order(agent):
    agent._llm.generate = AsyncMock(return_value=MagicMock(text="x"))
    await agent._generate_plan({"directive": "THE DIRECTIVE"})
    system, human = agent._llm.generate.call_args.args
    assert system == agent._persona
    first = human.index("# Directive Content")
    second = human.index("# Supplementary Context")
    third = human.index("# Output Instructions")
    assert first < second < third
    assert "THE DIRECTIVE" in human[first:second]
    assert engineering._PLANNING_FORMAT_OVERRIDE in human[second:third]
    assert "List each milestone as:" in human[third:]
    assert "N. **MN - Title**: Brief description of scope." in human[third:]


# ---------------------------------------------------------------------------
# M11 - _render_milestone_prompt, _PROMPT_CONTRACT and tag stripping
# ---------------------------------------------------------------------------

_EXPECTED_PROMPT_CONTRACT = (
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

_EXPECTED_PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)

_ARITY_SURFACES = [
    (
        "Acceptance-criteria lists (§7.1)",
        "do NOT rewrite them into new per-milestone criteria",
    ),
    ("Numbered case-ladders", "do NOT merge branches whose outcomes coincide"),
    ("Test-coverage enumerations", "do NOT compress it to a sentence"),
    (
        "Tables and file inventories",
        "reproduce EVERY ROW, even when only VERIFYING the listed items",
    ),
]

_TAG = "@" "produces:"


def test_prompt_contract_equals_canonical_literal():
    assert engineering._PROMPT_CONTRACT == _EXPECTED_PROMPT_CONTRACT


def test_precedence_rule_equals_canonical_literal():
    assert engineering._PRECEDENCE_RULE == _EXPECTED_PRECEDENCE_RULE


@pytest.mark.parametrize("surface,second_half", _ARITY_SURFACES)
def test_prompt_contract_arity_surface_on_one_bullet_line(surface, second_half):
    lines = [
        line
        for line in engineering._PROMPT_CONTRACT.split("\n")
        if line.startswith("- ") and surface in line
    ]
    assert len(lines) == 1
    assert second_half in lines[0]


def test_headers_uniformly_critical_without_provenance():
    headers = [
        line
        for line in engineering._PROMPT_CONTRACT.split("\n")
        if line.startswith("## ")
    ]
    assert headers == [
        "## VERBATIM FIDELITY (CRITICAL)",
        "## AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
        "## BINARY PROHIBITION SURFACES (CRITICAL)",
        "## ENUMERATION-ARITY PRESERVATION (CRITICAL)",
    ]


class TestRenderMilestonePrompt:
    def test_headers_and_bodies_in_constructed_content(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "PLAN")
        for header in (
            "VERBATIM FIDELITY (CRITICAL)",
            "AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
            "BINARY PROHIBITION SURFACES (CRITICAL)",
            "ENUMERATION-ARITY PRESERVATION (CRITICAL)",
        ):
            assert header in content
        for body in (
            "exception class names",
            "amendment provenance",
            "rejected alternative",
        ):
            assert body in content
        for surface, second_half in _ARITY_SURFACES:
            assert surface in content
            assert second_half in content
        assert content.endswith(_EXPECTED_PROMPT_CONTRACT)

    def test_returns_persona_as_system(self, agent):
        system, _ = agent._render_milestone_prompt(1, "T", "D", "PLAN")
        assert system == agent._persona

    def test_exact_assembly_with_excerpt(self, agent):
        _, content = agent._render_milestone_prompt(3, "T", "D", "PLAN", "EXCERPT")
        expected = (
            "# Directive Content\n\n"
            "PLAN\n\n"
            "# Supplementary Context\n\n"
            "Milestone Number: 3\n"
            "Milestone Title: T\n"
            "Milestone Description: D\n"
            "\n## Contract\n\n"
            "In-scope Contract Excerpt — the authoritative source for every "
            "prescription below:\n\n"
            "```markdown\n"
            "EXCERPT\n"
            "```\n\n"
            + _EXPECTED_PRECEDENCE_RULE
            + "\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (T).\n\n"
            + _EXPECTED_PROMPT_CONTRACT
        )
        assert content == expected

    def test_exact_assembly_without_excerpt(self, agent):
        _, content = agent._render_milestone_prompt(3, "T", "D", "PLAN", "")
        expected = (
            "# Directive Content\n\n"
            "PLAN\n\n"
            "# Supplementary Context\n\n"
            "Milestone Number: 3\n"
            "Milestone Title: T\n"
            "Milestone Description: D\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (T).\n\n"
            + _EXPECTED_PROMPT_CONTRACT
        )
        assert content == expected
        assert "## Contract" not in content
        assert "```" not in content
        assert "Precedence Rule" not in content
        assert "In-scope Contract Excerpt" not in content

    def test_plan_section_isolation(self, agent):
        plan = "## VERBATIM FIDELITY (CRITICAL)\nplan prose"
        _, content = agent._render_milestone_prompt(1, "T", "D", plan)
        plan_section = content[: content.index("# Supplementary Context")]
        assert plan_section.count("## VERBATIM FIDELITY (CRITICAL)") == 1
        assert content.count("## VERBATIM FIDELITY (CRITICAL)") == 2

    def test_no_llm_call(self, agent):
        agent._llm.generate = AsyncMock()
        agent._render_milestone_prompt(1, "T", "D", "PLAN", "X")
        agent._llm.generate.assert_not_called()

    def test_strips_tags_from_plan_and_excerpt_fixture_a(self, agent):
        plan = f"Do X `foo()` {_TAG} SD-01/a.b and keep @incident: cde-41-6 note\n"
        excerpt = f"Rule: use `bar` {_TAG} SD-02/c[1] verbatim @incident: cde-41-5 x\n"
        _, content = agent._render_milestone_prompt(1, "T", "D", plan, excerpt)
        assert "@" "produces" not in content
        assert "@incident: cde-41-6" in content
        assert "@incident: cde-41-5" in content
        assert "Do X `foo()` and keep" in content
        assert "Rule: use `bar` verbatim" in content

    def test_wrapped_tag_fixture_b(self, agent):
        excerpt = f"Use `parse()` exactly. {_TAG}\nSD-09/ident.one\nNext line.\n"
        _, content = agent._render_milestone_prompt(1, "T", "D", "P", excerpt)
        assert "@" "produces" not in content
        assert "SD-09/ident.one" not in content
        assert "Use `parse()` exactly." in content
        assert "Next line." in content

    def test_backticked_tag_token_survives_fixture_c(self, agent):
        excerpt = f"The marker is `{_TAG}`\nfollowing prose here\n"
        _, content = agent._render_milestone_prompt(1, "T", "D", "P", excerpt)
        assert f"`{_TAG}`\nfollowing prose here" in content


class TestStripProducesTags:
    def test_no_tag_returns_text_untouched(self):
        text = "plain `code` text\n- item\n"
        assert engineering._strip_produces_tags(text) is text

    def test_produces_tag_regex_pattern(self):
        assert engineering._PRODUCES_TAG_RE.pattern == (
            r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"
        )
        assert engineering._PRODUCES_TAG_RE.sub("", f"x {_TAG} SD-03/x[1] y") == "x y"

    def test_wrapped_regex_pattern(self):
        assert engineering._WRAPPED_PRODUCES_TAG_RE.pattern == (
            r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
        )

    def test_a_wrapped_tag_on_its_own_line_leaves_two_blank_lines(self):
        text = f"text\n{_TAG}\nSD-03/x.y\nmore"
        assert engineering._strip_produces_tags(text) == "text\n\n\nmore"

    def test_orphaned_list_markers_dropped(self):
        text = f"keep\n- {_TAG} SD-01/a\n1. {_TAG} SD-02/b\nend"
        assert engineering._strip_produces_tags(text) == "keep\nend"

    def test_orphaned_marker_by_wrapped_tag_survives(self):
        text = f"- {_TAG}\nSD-03/x.y\nnext\n"
        assert engineering._strip_produces_tags(text) == "-\n\nnext\n"

    def test_trailing_newline_preserved(self):
        assert engineering._strip_produces_tags(f"a {_TAG} SD-1/x\n") == "a\n"

    def test_same_line_prescription_and_incident_preserved(self):
        text = f"`foo(x)` {_TAG} SD-01/a (@incident: cde-41-6 gap)\n"
        out = engineering._strip_produces_tags(text)
        assert out == "`foo(x)` (@incident: cde-41-6 gap)\n"

    def test_backticked_colon_line_survives_intact(self):
        text = f"marker `{_TAG}`\nprose follows\n"
        assert engineering._strip_produces_tags(text) == text


_EMBEDDED_DIRECTIVE = (
    "# Title\n\n## Distilled Wisdom (v2)\n\n### Golden Path\n\n1. **M1 - A**: scope.\n\n"
    "## Next\n"
)
_EMPTY_EMBEDDED_DIRECTIVE = "# Title\n\n## Distilled Wisdom\n\n### Golden Path\n\n## Next\n"


def _state(directive_path, directive="no golden path here"):
    return {"directive": directive, "metadata": {"directive_path": str(directive_path)}}


def _tier_messages(caplog):
    return [r.getMessage() for r in caplog.records if "Tier" in r.getMessage()]


class TestDeriveStage65Sidecars:
    async def test_missing_directive_key_raises_key_error(self, agent, tmp_path):
        with pytest.raises(KeyError):
            await agent._derive_stage65_sidecars(
                {"metadata": {"directive_path": str(tmp_path / "FEATURE-X.md")}}
            )

    async def test_missing_metadata_key_raises_value_error(self, agent):
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars({"directive": "text"})

    @pytest.mark.parametrize("metadata", [{"directive_path": ""}, {}])
    async def test_an_absent_directive_path_raises_before_any_tier(self, agent, metadata):
        agent._generate_plan = AsyncMock(return_value="plan")
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars(
                {"directive": _EMBEDDED_DIRECTIVE, "metadata": metadata}
            )
        agent._generate_plan.assert_not_called()

    async def test_directive_content_is_not_treated_as_a_path(self, agent, tmp_path):
        directive_file = tmp_path / "FEATURE-X.md"
        content = "/nonexistent/path/that/looks/like/a/file.md\n" + _EMBEDDED_DIRECTIVE
        result = await agent._derive_stage65_sidecars(_state(directive_file, content))
        assert result == ("", "", "1. **M1 - A**: scope.")

    async def test_sd_class_without_golden_raises(self, agent, tmp_path):
        directive_file = tmp_path / "SD_03a_Planning_Engine.md"
        agent._generate_plan = AsyncMock(return_value="plan")
        with pytest.raises(RuntimeError) as excinfo:
            await agent._derive_stage65_sidecars(_state(directive_file, _EMBEDDED_DIRECTIVE))
        assert "SD_03a_Planning_Engine.golden.md" in str(excinfo.value)
        assert "Phoenix Architect close packet" in str(excinfo.value)
        agent._generate_plan.assert_not_called()

    async def test_sd_class_with_stray_frozen_still_raises(self, agent, tmp_path):
        directive_file = tmp_path / "SD_03a_Planning_Engine.md"
        (tmp_path / "SD_03a_Planning_Engine.frozen.md").write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError, match="Phoenix Architect close packet"):
            await agent._derive_stage65_sidecars(_state(directive_file))

    @pytest.mark.parametrize("stem", ["SD-DOCS", "FEATURE-AUTH"])
    async def test_non_sd_stem_without_golden_does_not_raise(self, agent, tmp_path, stem):
        agent._generate_plan = AsyncMock(return_value="generated")
        result = await agent._derive_stage65_sidecars(_state(tmp_path / f"{stem}.md"))
        assert result == ("", "", "generated")

    async def test_sd_class_with_golden_routes_tier_3(self, agent, tmp_path):
        directive_file = tmp_path / "SD_01_X.md"
        (tmp_path / "SD_01_X.golden.md").write_text("golden § — →", encoding="utf-8")
        (tmp_path / "SD_01_X.contract.md").write_text("contract § — →", encoding="utf-8")
        result = await agent._derive_stage65_sidecars(_state(directive_file))
        assert result == ("contract § — →", "golden § — →", "golden § — →")

    async def test_tier_3_wins_over_embedded_golden_path(self, agent, tmp_path):
        directive_file = tmp_path / "FEATURE-A.md"
        (tmp_path / "FEATURE-A.golden.md").write_text("sidecar", encoding="utf-8")
        result = await agent._derive_stage65_sidecars(
            _state(directive_file, _EMBEDDED_DIRECTIVE)
        )
        assert result == ("", "sidecar", "sidecar")

    async def test_tier_4_returns_embedded(self, agent, tmp_path):
        (tmp_path / "FEATURE-A.contract.md").write_text("C", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="plan")
        result = await agent._derive_stage65_sidecars(
            _state(tmp_path / "FEATURE-A.md", _EMBEDDED_DIRECTIVE)
        )
        assert result == ("C", "", "1. **M1 - A**: scope.")
        agent._generate_plan.assert_not_called()

    async def test_tier_4_empty_embedded_body_falls_to_tier_5(self, agent, tmp_path):
        agent._generate_plan = AsyncMock(return_value="generated")
        state = _state(tmp_path / "FEATURE-A.md", _EMPTY_EMBEDDED_DIRECTIVE)
        result = await agent._derive_stage65_sidecars(state)
        assert result == ("", "", "generated")
        agent._generate_plan.assert_awaited_once_with(state)

    async def test_tier_5_returns_contract_text_with_generated_plan(self, agent, tmp_path):
        (tmp_path / "FEATURE-A.contract.md").write_text("C § — →", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="generated")
        result = await agent._derive_stage65_sidecars(_state(tmp_path / "FEATURE-A.md"))
        assert result == ("C § — →", "", "generated")

    async def test_tier_3_log_line(self, agent, tmp_path, caplog):
        golden = tmp_path / "FEATURE-A.golden.md"
        golden.write_text("g", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await agent._derive_stage65_sidecars(_state(tmp_path / "FEATURE-A.md"))
        assert _tier_messages(caplog) == [
            f"Stage 6.5 Tier 3: routing on golden path sidecar {golden}."
        ]

    async def test_tier_4_log_line(self, agent, tmp_path, caplog):
        directive_file = tmp_path / "FEATURE-A.md"
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await agent._derive_stage65_sidecars(_state(directive_file, _EMBEDDED_DIRECTIVE))
        assert _tier_messages(caplog) == [
            f"Stage 6.5 Tier 4: routing on the embedded Golden Path in {directive_file.name}."
        ]

    async def test_tier_5_log_line(self, agent, tmp_path, caplog):
        directive_file = tmp_path / "FEATURE-A.md"
        agent._generate_plan = AsyncMock(return_value="p")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await agent._derive_stage65_sidecars(_state(directive_file))
        assert _tier_messages(caplog) == [
            f"Stage 6.5 Tier 5: no golden path for {directive_file.name}; generating a plan."
        ]

    async def test_contract_sidecar_log_line_present_with_contract(
        self, agent, tmp_path, caplog
    ):
        contract = tmp_path / "FEATURE-A.contract.md"
        contract.write_text("C", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="p")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await agent._derive_stage65_sidecars(_state(tmp_path / "FEATURE-A.md"))
        messages = [r.getMessage() for r in caplog.records if "contract sidecar" in r.getMessage()]
        assert messages == [f"Stage 6.5: loaded contract sidecar {contract}."]

    async def test_contract_sidecar_log_line_absent_without_contract(
        self, agent, tmp_path, caplog
    ):
        agent._generate_plan = AsyncMock(return_value="p")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await agent._derive_stage65_sidecars(_state(tmp_path / "FEATURE-A.md"))
        assert not [r for r in caplog.records if "contract sidecar" in r.getMessage()]


_FALLBACK_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one — add coverage maps to the golden path to enable "
    "scoping."
)


def _golden(*payloads, globals_line="**Global sections:** §1 + §2"):
    lines = [globals_line, ""] if globals_line else []
    for i, payload in enumerate(payloads, start=1):
        lines.append(f"{i}. **M{i}** - Title (Covers Contract {payload}).")
    return "\n".join(lines)


class TestComputeScopeMap:
    def _scope(self, agent, golden, plan_entries=None):
        return agent._compute_scope_map(plan_entries, "contract", golden)

    def _single(self, agent, payload):
        golden = _golden(payload, globals_line="**Global sections:** §9")
        return agent._compute_scope_map([], "contract", golden)[1][1:]

    def test_per_milestone_scope_set_isolation(self, agent):
        result = self._scope(agent, _golden("§4.1", "§4.2"))
        assert result == {1: ["1", "2", "4.1"], 2: ["1", "2", "4.2"]}
        assert "4.2" not in result[1]
        assert "4.1" not in result[2]

    def test_keyed_by_golden_ordinal(self, agent):
        golden = "**Global sections:** §1\n\n7. **X** (Covers Contract §4.1)\n"
        assert self._scope(agent, golden) == {7: ["1", "4.1"]}

    def test_missing_global_sections_header_raises_runtime_error(self, agent):
        golden = _golden("§4.1", globals_line="")
        with pytest.raises(RuntimeError, match=r"\*\*Global sections:\*\*"):
            self._scope(agent, golden)

    def test_no_coverage_maps_falls_back_with_verbatim_warning(self, agent, caplog):
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            result = agent._compute_scope_map([], "contract", "1. **M1** - no maps\n")
        assert result == {}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [r.getMessage() for r in warnings] == [_FALLBACK_WARNING]

    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(
        self, agent, caplog, contract
    ):
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            assert agent._compute_scope_map([], contract, _golden("§4.1")) == {}
            assert agent._compute_scope_map([], contract, "no maps") == {}
        assert caplog.records == []

    def test_range_expansion(self, agent):
        assert self._single(agent, "§4.7.1–4.7.3") == ["4.7.1", "4.7.2", "4.7.3"]
        assert self._single(agent, "§1-§3") == ["1", "2", "3"]
        assert self._single(agent, "§4–6") == ["4", "5", "6"]
        assert self._single(agent, "§4.7.1-3") == ["4.7.1", "4.7.2", "4.7.3"]

    def test_en_dash_separator(self, agent):
        assert self._single(agent, "§4–6") == ["4", "5", "6"]

    def test_em_dash_separator(self, agent):
        assert self._single(agent, "§4.7.1—4.7.3") == ["4.7.1", "4.7.2", "4.7.3"]

    @pytest.mark.parametrize(
        "payload, expected",
        [
            ("§4.1-4.2-4.3", ["4.1", "4.2", "4.3"]),
            ("§4-", ["4"]),
            ("§4.7-§5.2", ["4.7", "5.2"]),
            ("§4-5.2", ["4", "5.2"]),
            ("§4.3.1-4.4", ["4.3.1", "4.4"]),
            ("§4.7.3-4.7.1", ["4.7.3", "4.7.1"]),
            ("§2 — always in scope", ["2", "always in scope"]),
            ("see note — later", ["see note", "later"]),
            ("§4.1 re-run", ["4.1 re", "run"]),
        ],
    )
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(
        self, agent, payload, expected
    ):
        assert self._single(agent, payload) == expected

    def test_globals_plus_separator_leads_every_list(self, agent):
        result = self._scope(agent, _golden("§4.1", "§4.2"))
        assert all(v[:2] == ["1", "2"] for v in result.values())

    def test_coverage_map_plus_and_comma_separators(self, agent):
        assert self._single(agent, "§4.6 + §4.7.1-4.7.3") == [
            "4.6",
            "4.7.1",
            "4.7.2",
            "4.7.3",
        ]
        assert self._single(agent, "§4.8.1 + §4.8.2, §4.10") == [
            "4.8.1",
            "4.8.2",
            "4.10",
        ]
        golden = _golden("§5", globals_line="**Global sections:** §1-§3 + §6")
        assert self._scope(agent, golden) == {1: ["1", "2", "3", "6", "5"]}

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(
        self, agent
    ):
        golden = _golden(
            "§9 + §2 + §4.1 + §9", globals_line="**Global sections:** §3 + §2"
        )
        assert self._scope(agent, golden) == {1: ["3", "2", "9", "4.1"]}

    def test_first_globals_header_wins(self, agent):
        golden = (
            "**Global sections:** §1\n**Global sections:** §8\n"
            "1. A (Covers Contract §4)"
        )
        assert self._scope(agent, golden) == {1: ["1", "4"]}

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(self, agent):
        golden = (
            "**Global sections:** §1\n\n"
            "1. **M1** - Title (Covers Contract §4.1\n"
            "   + §4.2) tail\n"
        )
        assert engineering._COVERAGE_MAP_RE.search(golden) is not None
        assert agent._compute_scope_map([], "contract", golden) == {}

    def test_a_present_but_empty_coverage_map_gets_the_globals_only_list(self, agent):
        golden = "**Global sections:** §1\n\n1. **M1** (Covers Contract see note)\n"
        assert self._scope(agent, golden) == {1: ["1"]}

    def test_empty_marker_without_payload_does_not_activate(self, agent, caplog):
        golden = "1. **M1** (Covers Contract )\n"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            assert self._scope(agent, golden) == {}
        assert [r.getMessage() for r in caplog.records] == [_FALLBACK_WARNING]

    def test_bare_section_symbol_range_retains_empty_part(self, agent):
        assert self._single(agent, "§4.1–§") == ["4.1", ""]

    def test_unowned_map_before_first_bullet_is_ignored(self, agent):
        golden = (
            "**Global sections:** §1\n(Covers Contract §7)\n"
            "1. A (Covers Contract §4)\n"
        )
        assert self._scope(agent, golden) == {1: ["1", "4"]}
        only_unowned = "**Global sections:** §1\n(Covers Contract §7)\n1. A\n"
        assert self._scope(agent, only_unowned) == {}
        with pytest.raises(RuntimeError):
            self._scope(agent, "(Covers Contract §7)\n1. A\n")

    def test_ownership_is_sticky_across_indented_and_prose_lines(self, agent):
        golden = (
            "**Global sections:** §1\n"
            "1. A\n"
            "   continuation (Covers Contract §4.1)\n"
            "Unindented prose (Covers Contract §4.2)\n"
            "2. B (Covers Contract §5)\n"
        )
        assert self._scope(agent, golden) == {1: ["1", "4.1", "4.2"], 2: ["1", "5"]}

    def test_logs_scope_map_summary(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            self._scope(agent, _golden("§4.1", "§4.2"))
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert messages == [
            "Stage 6.5: computed a scope map for 2 milestone(s) over 2 global section(s)."
        ]

    def test_logs_uncovered_plan_ordinals_in_plan_order(self, agent, caplog):
        golden = _golden("§4.1")
        entries = [(3, "t", "s"), (1, "t", "s"), (2, "t", "s")]
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            self._scope(agent, golden, entries)
        debug = [r for r in caplog.records if r.levelno == logging.DEBUG]
        assert [r.getMessage() for r in debug] == [
            "Stage 6.5: plan entries [3, 2] carry no coverage map and are generated "
            "from plan context alone."
        ]
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            self._scope(agent, golden, [(1, "t", "s")])
        assert not [r for r in caplog.records if "carry no coverage map" in r.getMessage()]

    def test_plan_entries_never_filter_scope_map(self, agent):
        result = self._scope(agent, _golden("§4.1", "§4.2"), [(1, "t", "s")])
        assert set(result) == {1, 2}

    @pytest.mark.parametrize("entries", [None, ["invalid", 123], [None, (), ("x",), 5]])
    def test_tolerant_plan_entries(self, agent, entries):
        assert self._scope(agent, _golden("§4.1"), entries) == {1: ["1", "2", "4.1"]}


_LOG_LINE = "Stage 6.5: sliced {n} scoped contract excerpt(s) from a {h}-heading contract."


def _eight_heading_contract() -> str:
    return "".join(f"## {n} S{n}\nbody{n}\n" for n in range(1, 9))


class TestMaskCode:
    def test_heading_regex_literal_and_flags(self):
        assert engineering._CONTRACT_HEADING_RE.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
        assert engineering._CONTRACT_HEADING_RE.flags & re.MULTILINE

    def test_fenced_heading_masked_and_real_heading_kept(self):
        text = "## 1 A\n```\n## 2 B\n"
        masked = engineering._mask_code(text)
        assert len(masked) == len(text)
        ids = [m.group(2) for m in engineering._CONTRACT_HEADING_RE.finditer(masked)]
        assert ids == ["1"]
        assert masked.startswith("## 1 A\n")
        assert masked.count("\n") == text.count("\n")

    def test_closed_fence_ends_masking(self):
        text = "```\n## 2 B\n```\n## 3 C\n"
        assert engineering._mask_code(text) == "   \n      \n   \n## 3 C\n"

    def test_tilde_is_not_a_fence(self):
        text = "~~~\n## 2 B\n~~~\n"
        assert engineering._mask_code(text) == text

    def test_inline_code_masked_per_line_length_preserved(self):
        text = "see `## 1 x` and ``a b`` ok\n## 2 B"
        masked = engineering._mask_code(text)
        assert len(masked) == len(text)
        assert masked == "see " + " " * 8 + " and " + " " * 7 + " ok\n## 2 B"

    def test_unterminated_inline_span_does_not_mask_next_line(self):
        text = "`\n## 1 A\n`"
        masked = engineering._mask_code(text)
        ids = [m.group(2) for m in engineering._CONTRACT_HEADING_RE.finditer(masked)]
        assert ids == ["1"]


class TestSliceToExcerpts:
    def test_an_unnumbered_heading_is_not_a_span_boundary(self, agent):
        contract = "## 1 A\na\n## Appendix\nappx\n## 2 B\nb\n"
        assert agent._slice_to_excerpts({1: ["1"]}, contract) == {
            1: "## 1 A\na\n## Appendix\nappx"
        }

    def test_section_tokens_strip_section_symbol(self, agent):
        contract = "## 1 A\na\n## 2 B\nb\n"
        assert agent._slice_to_excerpts({1: ["§2"]}, contract) == {1: "## 2 B\nb"}

    def test_fenced_heading_does_not_end_span(self, agent):
        contract = "## 1 A\na\n```\n## 2 B\n```\nz\n## 3 C\nc\n"
        out = agent._slice_to_excerpts({1: ["1"]}, contract)
        assert out == {1: "## 1 A\na\n```\n## 2 B\n```\nz"}
        with pytest.raises(RuntimeError):
            agent._slice_to_excerpts({1: ["2"]}, contract)

    def test_duplicated_headings_both_reach_the_excerpt(self, agent):
        contract = "## 1 First\nfirst\n## 2 B\nb\n## 1 Second\nsecond\n"
        out = agent._slice_to_excerpts({1: ["1"]}, contract)
        assert out == {1: "## 1 First\nfirst\n\n## 1 Second\nsecond"}

    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", "§"]])
    def test_unresolvable_tokens_raise(self, agent, tokens):
        with pytest.raises(RuntimeError):
            agent._slice_to_excerpts({1: tokens}, _eight_heading_contract())

    def test_first_unresolvable_token_aborts_whole_call(self, agent):
        with pytest.raises(RuntimeError):
            agent._slice_to_excerpts(
                {1: ["1"], 2: ["§4.99"], 3: ["2"]}, _eight_heading_contract()
            )

    def test_missing_ancestor_without_heading_does_not_raise(self, agent):
        contract = "## 4 Top\nintro4\n#### 4.3.4.2 Leaf\nleaf\n"
        out = agent._slice_to_excerpts({1: ["4.3.4.2"]}, contract)
        # The `## 4` intro abuts the leaf, so the two spans merge into one chunk.
        assert out == {1: "## 4 Top\nintro4\n#### 4.3.4.2 Leaf\nleaf"}

    def test_ancestor_intro_included_without_unlisted_siblings(self, agent):
        contract = (
            "## 4 Top\n"
            "intro4\n"
            "### 4.1 Other\n"
            "other41\n"
            "### 4.3 Mid\n"
            "intro43\n"
            "#### 4.3.4 Deep\n"
            "intro434\n"
            "### Notes\n"
            "notes body\n"
            "#### 4.3.4.1 Sib\n"
            "sibling\n"
            "#### 4.3.4.2 Leaf\n"
            "leaf\n"
            "#### 4.3.5 Next\n"
            "next\n"
            "## 5 Gate\n"
            "gate\n"
        )
        out = agent._slice_to_excerpts({1: ["4.3.4.2"]}, contract)
        assert out == {
            1: (
                "## 4 Top\nintro4\n\n"
                "### 4.3 Mid\nintro43\n"
                "#### 4.3.4 Deep\nintro434\n### Notes\nnotes body\n\n"
                "#### 4.3.4.2 Leaf\nleaf"
            )
        }

    def test_listed_ancestor_is_not_introed_twice(self, agent):
        contract = "## 1 A\na\n### 1.1 B\nb\n### 1.2 C\nc\n"
        out = agent._slice_to_excerpts({1: ["1", "1.1"]}, contract)
        assert out == {1: contract.strip("\n")}

    def test_same_level_child_ends_span(self, agent):
        contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"
        assert agent._slice_to_excerpts({1: ["4.3.4"]}, contract) == {
            1: "#### 4.3.4 A\na"
        }

    def test_deeper_child_stays_inside_span(self, agent):
        contract = "### 4.3 A\na\n#### 4.3.1 B\nb\n### 4.4 C\nc\n"
        assert agent._slice_to_excerpts({1: ["4.3"]}, contract) == {
            1: "### 4.3 A\na\n#### 4.3.1 B\nb"
        }

    def test_abutting_spans_merge_without_separator(self, agent):
        contract = "## 1 A\na\n## 2 B\nb\n## 3 C\nc\n"
        assert agent._slice_to_excerpts({1: ["1", "2"]}, contract) == {
            1: "## 1 A\na\n## 2 B\nb"
        }

    def test_an_empty_token_list_maps_to_empty_even_without_headings(self, agent):
        assert agent._slice_to_excerpts({7: []}, "no headings here") == {7: ""}

    def test_empty_scope_map_returns_empty(self, agent):
        assert agent._slice_to_excerpts({}, "") == {}

    def test_an_empty_scope_map_still_logs_the_slice_count(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            assert agent._slice_to_excerpts({}, _eight_heading_contract()) == {}
        assert [r.getMessage() for r in caplog.records] == [
            "Stage 6.5: sliced 0 scoped contract excerpt(s) from a 8-heading contract."
        ]

    def test_logs_slice_summary(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            agent._slice_to_excerpts(
                {1: ["1"], 2: ["2"], 3: []}, _eight_heading_contract()
            )
        assert [r.getMessage() for r in caplog.records] == [
            "Stage 6.5: sliced 3 scoped contract excerpt(s) from a 8-heading contract."
        ]

    def test_per_milestone_section_isolation(self, agent):
        contract = (
            "## 1 Global\nGLOBAL_MARK\n## 2 Alpha\nALPHA_MARK\n"
            "## 3 Beta\nBETA_MARK\n## 7 Gate\nGATE_MARK\n"
        )
        out = agent._slice_to_excerpts({1: ["1", "2"], 2: ["1", "3"]}, contract)
        assert "ALPHA_MARK" in out[1] and "BETA_MARK" not in out[1]
        assert "BETA_MARK" in out[2] and "ALPHA_MARK" not in out[2]
        assert all("GATE_MARK" not in v for v in out.values())
        assert all("GLOBAL_MARK" in v for v in out.values())


class TestLSEAgent_finalize_plan:
    @staticmethod
    def _entries(*numbers):
        return [[n, f"Title {n}", f"Scope {n}"] for n in numbers]

    @staticmethod
    def _mdir(root):
        d = root / ".ai" / "milestones"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _call(self, agent, root, entries, plan_text="PLAN", directive="d/SD_01.md"):
        return agent._finalize_plan(entries, plan_text, str(root), directive)

    def test_is_synchronous(self):
        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)

    def test_empty_plan_raises_with_raw_text_head(self, agent, tmp_path):
        with pytest.raises(RuntimeError) as exc:
            self._call(agent, tmp_path, [], plan_text="X" * 600)
        assert str(exc.value) == (
            "Milestone plan parsing produced zero entries. Plan text may not match "
            "expected format. Raw plan text: " + "X" * 500
        )

    def test_empty_plan_creates_no_directory(self, agent, tmp_path):
        with pytest.raises(RuntimeError):
            self._call(agent, tmp_path, [])
        assert not (tmp_path / ".ai" / "milestones").exists()

    def test_no_existing_milestones_starts_at_one(self, agent, tmp_path):
        entries = self._entries(10, 11)
        result = self._call(agent, tmp_path, entries)
        assert result == 1
        assert entries == [(1, "Title 10", "Scope 10"), (2, "Title 11", "Scope 11")]
        assert all(isinstance(e, tuple) for e in entries)

    def test_gap_uses_max_plus_one(self, agent, tmp_path):
        mdir = self._mdir(tmp_path)
        for n in (1, 2, 4):
            (mdir / f"MILESTONE_{n}.md").write_text("x")
        entries = self._entries(1, 2, 3)
        result = self._call(agent, tmp_path, entries)
        assert result == 5
        for index, entry in enumerate(entries):
            assert entry[0] == result + index

    def test_a_directory_named_like_a_milestone_still_moves_the_window(
        self, agent, tmp_path
    ):
        (self._mdir(tmp_path) / "MILESTONE_7.md").mkdir()
        assert self._call(agent, tmp_path, self._entries(1)) == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(
        self, agent, tmp_path
    ):
        link = self._mdir(tmp_path) / "MILESTONE_7.md"
        link.symlink_to(tmp_path / "does-not-exist")
        assert not link.exists() and link.is_symlink()
        assert self._call(agent, tmp_path, self._entries(1)) == 8

    def test_near_misses_do_not_move_the_window(self, agent, tmp_path):
        mdir = self._mdir(tmp_path)
        (mdir / "MILESTONE_1.md").write_text("x")
        for name in ("MILESTONE_3_old.md", "MILESTONE_3x.md", "MILESTONE_3.md.bak"):
            (mdir / name).write_text("x")
        assert self._call(agent, tmp_path, self._entries(1)) == 2

    def test_existing_plan_files_do_not_move_the_window(self, agent, tmp_path):
        mdir = self._mdir(tmp_path)
        (mdir / "MILESTONE_PLAN_SD_01.md").write_text("old")
        (mdir / "MILESTONE_PLAN_9.md").write_text("old")
        assert self._call(agent, tmp_path, self._entries(1)) == 1

    def test_plan_file_named_by_directive_stem_with_original_text(
        self, agent, tmp_path
    ):
        entries = self._entries(5)
        text = "5. **M5 - Title**: Scope"
        self._call(
            agent,
            tmp_path,
            entries,
            plan_text=text,
            directive="path/to/SD_03a_Planning_Engine.md",
        )
        plan_file = (
            tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        )
        assert plan_file.read_text(encoding="utf-8") == text
        assert entries[0][0] == 1

    def test_replan_overwrites_existing_plan_file(self, agent, tmp_path):
        self._call(agent, tmp_path, self._entries(1), plan_text="first")
        self._call(agent, tmp_path, self._entries(1), plan_text="second")
        plan_file = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_01.md"
        assert plan_file.read_text(encoding="utf-8") == "second"

    def test_logs_finalize_line(self, agent, tmp_path, caplog):
        mdir = self._mdir(tmp_path)
        (mdir / "MILESTONE_2.md").write_text("x")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            self._call(agent, tmp_path, self._entries(1, 2))
        plan_file = mdir / "MILESTONE_PLAN_SD_01.md"
        assert [r.getMessage() for r in caplog.records] == [
            f"Finalized a 2-milestone plan renumbered from 3; wrote the plan to {plan_file}."
        ]

    def test_returns_bare_int(self, agent, tmp_path):
        result = self._call(agent, tmp_path, self._entries(1))
        assert isinstance(result, int) and not isinstance(result, tuple)


VALID_MILESTONE = (
    "### Milestone 3: Thing\n\n"
    "**Acceptance Criteria:**\n1. It works.\n\n"
    "**Verification:**\n* Run the tests.\n"
)
PROMPT = ("system", "human")


def _res(text=VALID_MILESTONE, finish_reason="STOP", out=100, reasoning=10):
    return MagicMock(
        text=text,
        finish_reason=finish_reason,
        output_tokens=out,
        reasoning_tokens=reasoning,
    )


def _gen(agent, *effects):
    agent._llm = MagicMock()
    agent._llm.generate = AsyncMock(side_effect=list(effects))
    return agent._llm.generate


async def _run(agent, milestone_num=3):
    return await agent._generate_with_retry(PROMPT, milestone_num)


class TestGenerateWithRetry:
    def test_no_retry_error_is_a_module_level_runtime_error(self):
        tree = ast.parse(inspect.getsource(engineering))
        top_level = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
        assert "_NoRetryError" in top_level
        assert issubclass(_NoRetryError, RuntimeError)
        assert _NoRetryError.__module__ == engineering.__name__

    async def test_returns_valid_content_and_passes_prompt_pair(self, agent):
        gen = _gen(agent, _res("```markdown\n" + VALID_MILESTONE + "```"))
        assert await _run(agent) == VALID_MILESTONE.strip()
        gen.assert_called_once_with("system", "human")

    async def test_max_tokens_raises_no_retry_once_with_verbatim_message(self, agent):
        gen = _gen(agent, _res(finish_reason="MAX_TOKENS", out=500, reasoning=200))
        with pytest.raises(_NoRetryError) as excinfo:
            await _run(agent, 7)
        assert gen.call_count == 1
        assert str(excinfo.value) == (
            "Milestone 7 generation exhausted the output budget "
            "(finish_reason=MAX_TOKENS): 500 output tokens = 200 reasoning + "
            f"300 content, against max_output_tokens={_MAX_OUTPUT_TOKENS}"
        )

    async def test_length_finish_reason_lowercase_also_fails_fast(self, agent):
        gen = _gen(agent, _res(finish_reason="length"))
        with pytest.raises(_NoRetryError, match=r"finish_reason=LENGTH"):
            await _run(agent)
        assert gen.call_count == 1

    async def test_zero_counts_name_zero_split(self, agent):
        _gen(agent, _res(finish_reason="MAX_TOKENS", out=0, reasoning=0))
        with pytest.raises(_NoRetryError, match="0 output tokens = 0 reasoning \\+ 0 content"):
            await _run(agent)

    async def test_max_tokens_with_incomplete_content_still_no_retry(self, agent):
        gen = _gen(agent, _res(text="cut off", finish_reason="MAX_TOKENS"))
        with pytest.raises(_NoRetryError):
            await _run(agent)
        assert gen.call_count == 1

    def test_stop_does_not_trigger_budget_detector(self, agent):
        assert agent._raise_if_output_budget_exhausted(1, _res(finish_reason="STOP")) is None

    async def test_strip_failure_on_max_tokens_is_an_ordinary_retried_attempt(
        self, agent, monkeypatch
    ):
        real = engineering.strip_markdown_fences

        def fake(text):
            if text == "BAD FENCE":
                raise ValueError("bad fence")
            return real(text)

        monkeypatch.setattr(engineering, "strip_markdown_fences", fake)
        gen = _gen(agent, _res(text="BAD FENCE", finish_reason="MAX_TOKENS"), _res())
        assert await _run(agent) == VALID_MILESTONE
        assert gen.call_count == 2

    async def test_terminal_failure_and_warning_arithmetic(self, agent, caplog):
        gen = _gen(agent, _res(text="cut off"), _res(text="cut off"), _res(text="cut off"))
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            with pytest.raises(RuntimeError) as excinfo:
                await _run(agent, 5)
        assert gen.call_count == 3
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 3
        for n in (1, 2, 3):
            assert f"generation attempt {n} of 3 failed:" in warnings[n - 1]
        message = str(excinfo.value)
        assert message.startswith("Milestone 5 generation failed on all 3 attempts. Last error:")
        assert _MILESTONE_TRUNCATION_REMEDY in message

    async def test_general_runtime_error_is_preserved(self, agent):
        gen = _gen(agent, *[RuntimeError("boom")] * 3)
        with pytest.raises(RuntimeError) as excinfo:
            await _run(agent)
        assert gen.call_count == 3
        assert "Last error: boom" in str(excinfo.value)

    @pytest.mark.parametrize(
        "error",
        [
            httpx.RemoteProtocolError("dropped"),
            httpx.ReadTimeout("slow"),
            httpx.ConnectError("nope"),
            ConnectionError("reset"),
            TimeoutError("late"),
        ],
    )
    async def test_transport_error_then_valid_response_recovers(self, agent, caplog, error):
        gen = _gen(agent, error, _res())
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            assert await _run(agent) == VALID_MILESTONE
        assert gen.call_count == 2
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1

    async def test_three_transport_errors_exhaust_with_last_error(self, agent, caplog):
        msg = "Server disconnected without sending a response."
        gen = _gen(agent, *[httpx.RemoteProtocolError(msg) for _ in range(3)])
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            with pytest.raises(RuntimeError) as excinfo:
                await _run(agent, 4)
        assert gen.call_count == 3
        assert str(excinfo.value).startswith(
            f"Milestone 4 generation failed on all 3 attempts. Last error: {msg}"
        )
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3

    async def test_key_error_propagates_immediately(self, agent):
        gen = _gen(agent, KeyError("x"), _res())
        with pytest.raises(KeyError):
            await _run(agent)
        assert gen.call_count == 1

    async def test_transport_error_then_max_tokens_raises_no_retry(self, agent):
        gen = _gen(agent, httpx.ConnectError("nope"), _res(finish_reason="MAX_TOKENS"))
        with pytest.raises(_NoRetryError):
            await _run(agent)
        assert gen.call_count == 2


class TestRaiseIfMilestoneIncomplete:
    def test_valid_content_passes(self, agent):
        assert agent._raise_if_milestone_incomplete(1, VALID_MILESTONE) is None

    def test_missing_acceptance_criteria(self, agent):
        with pytest.raises(RuntimeError, match="no 'Acceptance Criteria' section"):
            agent._raise_if_milestone_incomplete(1, "# M\nVerification\nok.\n")

    def test_missing_verification(self, agent):
        with pytest.raises(RuntimeError, match="no 'Verification' section"):
            agent._raise_if_milestone_incomplete(1, "# M\nAcceptance Criteria\nok.\n")

    def test_checks_are_case_sensitive(self, agent):
        with pytest.raises(RuntimeError, match="no 'Acceptance Criteria' section"):
            agent._raise_if_milestone_incomplete(
                1, "# M\nacceptance criteria\nVerification\nok.\n"
            )

    def test_exact_message_for_missing_verification(self, agent):
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(14, "# M\nAcceptance Criteria\nok.\n")
        assert str(excinfo.value) == (
            "Milestone 14 generation is structurally incomplete "
            f"(no 'Verification' section). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
        )

    def test_mid_line_ending_rejected_with_tail(self, agent):
        content = "# M\nAcceptance Criteria\nVerification\nand then it stops abru"
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(1, content)
        assert "last line ends mid-line: 'and then it stops abru'" in str(excinfo.value)

    def test_mid_line_tail_truncated_to_60_chars(self, agent):
        content = "# M\nAcceptance Criteria\nVerification\n" + "a" * 100
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(1, content)
        assert f"last line ends mid-line: {'a' * 60!r}" in str(excinfo.value)
        assert "a" * 61 not in str(excinfo.value)

    def test_trailing_table_row_passes(self, agent):
        content = "# M\nAcceptance Criteria\nVerification\n| a | b |\n"
        assert agent._raise_if_milestone_incomplete(1, content) is None

    def test_every_complete_ending_passes(self, agent):
        for ending in _COMPLETE_LINE_ENDINGS:
            content = f"# M\nAcceptance Criteria\nVerification\nend{ending}\n\n  \n"
            assert agent._raise_if_milestone_incomplete(1, content) is None

    def test_empty_content_reports_empty_mid_line(self, agent):
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(1, "  \n")
        assert "last line ends mid-line: ''" in str(excinfo.value)

    def test_single_line_container_repr_rejected(self, agent):
        content = str(["### Milestone 1", "Acceptance Criteria", "Verification"])
        assert content.endswith("]")
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(1, content)
        assert str(excinfo.value) == (
            "Milestone 1 generation is structurally incomplete "
            "(entire body is a single line (a container repr?)). "
            f"Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
        )

    def test_problems_listed_in_canonical_order(self, agent):
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(2, "cut off")
        assert str(excinfo.value).split("(", 1)[1].startswith(
            "no 'Acceptance Criteria' section; no 'Verification' section; "
            "last line ends mid-line: 'cut off'; entire body is a single line"
        )


# ---------------------------------------------------------------------------
# M17 - run-level warning sweeps and the carried text
# ---------------------------------------------------------------------------

MARK = "@" + "produces"
_REPO_ROOT = Path(engineering.__file__).resolve().parents[6]


def _messages(caplog):
    return [r.getMessage() for r in caplog.records if r.name == engineering.__name__]


def _window(tmp_path, texts, start=1):
    milestones = tmp_path / ".ai" / "milestones"
    milestones.mkdir(parents=True, exist_ok=True)
    for offset, text in enumerate(texts):
        if text is not None:
            (milestones / f"MILESTONE_{start + offset}.md").write_text(text, encoding="utf-8")
    return [("x",)] * len(texts)


class TestRunMilestonePaths:
    def test_unresolved_window_projection(self, agent):
        paths = agent._run_milestone_paths([1, 2, 3], 5, "proj")
        assert paths == [
            Path("proj") / ".ai" / "milestones" / f"MILESTONE_{n}.md" for n in (5, 6, 7)
        ]
        assert not paths[0].is_absolute()


class TestStripCasualties:
    def test_strip_casualties_names_a_regex_literal_the_strip_would_cut(self):
        literal = f're.compile(r"{MARK}:\\s*x"'
        assert _strip_casualties_of(f"pat = {literal})\n") == [literal]
        assert _strip_casualties_of("re.compile(r'abc')") == []

    def test_a_real_tag_after_a_literal_is_not_a_casualty(self):
        text = f're.compile(r"abc")\n- thing {MARK}: foo.py\n'
        assert _strip_casualties_of(text) == []

    def test_the_split_literal_compiles_to_the_parents_pattern(self):
        split = 're.compile(r"`?@" r"produces:\\s*[^\\s`]+`?[ \\t]?")'
        assert _strip_casualties_of(split) == []
        compiled = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
        assert compiled.pattern == engineering._PRODUCES_TAG_RE.pattern

    def test_each_strip_casualty_is_warned_once(self, agent, caplog):
        literal = f're.compile(r"{MARK}:\\s*x"'
        with caplog.at_level(logging.WARNING):
            agent._warn_strip_casualties(f"{literal})\n{literal})\n", f"y {literal})\n")
        assert _messages(caplog) == [
            "The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {literal}"
        ]

    def test_span_properties(self):
        wrapped = f"Use ``see {MARK}: a.py`` here"
        text = "\n".join(
            [
                f"- File `{MARK}: a.py`",
                f"(see `{MARK}: b.py`) x",
                f"  {wrapped}  ",
                f"Use `the {MARK}: x.py file` today",
                f"``a {MARK}: x`` and ``b {MARK}: y``",
                f"`{MARK}:` alone",
                "no marker `here`",
            ]
        )
        assert engineering._span_casualties(text) == [
            wrapped,
            f"Use `the {MARK}: x.py file` today",
            f"``a {MARK}: x`` and ``b {MARK}: y``",
        ]
        assert engineering._span_casualties("plain `code`") == []

    def test_a_span_casualty_in_both_texts_is_warned_once_by_full_message(
        self, agent, caplog
    ):
        line = f"Use `the {MARK}: x.py file` today"
        with caplog.at_level(logging.WARNING):
            agent._warn_strip_casualties(line + "\n", f"  {line}  \n" + line + "\n")
        assert _messages(caplog) == [
            "The @produces strip alters a code span before the planner sees it (keep "
            "the tag outside the span, or split the marker into two adjacent "
            f"literals): {line}"
        ]


def _strip_casualties_of(text):
    return engineering._strip_casualties(text)


class TestAbsenceSweeps:
    def test_absence_prescriptions_are_flagged(self):
        lines = [
            "- The module contains no stubs for later work.",
            "- The class does not declare `execute`.",
            "- No later method of the class is declared here.",
            "- engineering.py does not contain stubs.",
        ]
        assert engineering._scan_absence_prescriptions("\n".join(lines)) == lines

    def test_guarded_or_ordinary_prohibitions_are_not_flagged(self):
        scan = engineering._scan_absence_prescriptions
        assert scan("- Do not use print.\n- Never log secrets.") == []
        guarded = "- The module contains no stubs (inspection-only).\nDo NOT declare `_x`."
        assert scan(guarded) == []
        # The guard is per line for R1: an unguarded R1 line is flagged even when a
        # guard appears elsewhere in the text.
        assert scan("- The module contains no stubs.\nverified by review inspection") == [
            "- The module contains no stubs."
        ]

    def test_an_absence_verified_by_review_inspection_is_guarded(self):
        line = "- The module contains no stubs, verified by review inspection."
        assert engineering._scan_absence_prescriptions(line) == []

    def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged(self):
        line = "- A test asserts `_x` raises NotImplementedError."
        assert engineering._scan_placeholder_pins(line) == [line]
        line2 = "- Use pytest.raises(NotImplementedError) on the stub."
        assert engineering._scan_placeholder_pins(line2) == [line2]

    def test_prescribing_a_placeholder_is_not_a_pin(self):
        text = "- Declare `_x` with a body of raise NotImplementedError."
        assert engineering._scan_placeholder_pins(text) == []

    def test_the_permanent_no_placeholder_scan_is_not_a_pin(self):
        text = (
            "- A test asserts no function body is a placeholder that raises "
            "NotImplementedError.\n"
            "- `test_no_placeholder_function_bodies` asserts none raises "
            "NotImplementedError."
        )
        assert engineering._scan_placeholder_pins(text) == []

    def test_no_stub_clause_flags_the_first_line_only_without_a_guard(self):
        text = "Do NOT declare `_foo`.\nDo NOT declare `_bar`.\n"
        assert engineering._scan_absence_prescriptions(text) == ["Do NOT declare `_foo`."]

    def test_r2_is_appended_to_r1_never_in_place_of_it(self):
        r1 = "- The module contains no stubs."
        r2 = "Do NOT declare `execute()`."
        assert engineering._scan_absence_prescriptions(f"{r1}\nfiller\n{r2}\n") == [r1, r2]

    def test_r2_matches_a_whole_backticked_name_only(self):
        scan = engineering._scan_absence_prescriptions
        assert scan("Do not declare `_finalize_plan`.") == ["Do not declare `_finalize_plan`."]
        assert scan("Do not declare `execute_command_in_container`.") == []
        assert scan("Do not declare `_finalize_plan(self, plan_entries)`.") == []

    def test_a_scoped_absence_phrased_as_a_verification_is_flagged(self):
        line = "- Verify no stub methods remain in the module for later milestones."
        assert engineering._scan_scoped_absences(line) == [line]

    def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged(self):
        line = "- Verify no stub remains for `_x`, behaviourally, with a decoy."
        assert engineering._scan_scoped_absences(line) == []

    def test_warnings_by_full_rendered_message(self, agent, tmp_path, caplog):
        pin = "- A test asserts `_x` raises NotImplementedError."
        absence = "- The module contains no stubs."
        scoped = "- Verify no stub methods remain in the module for later milestones."
        entries = _window(tmp_path, [None, f"{pin}\n{absence}\n{scoped}\n"], start=4)
        with caplog.at_level(logging.WARNING):
            agent._warn_absence_prescriptions(entries, 4, str(tmp_path))
        assert _messages(caplog) == [
            "Milestone 5 pins a placeholder body to NotImplementedError (the milestone "
            f"that fills it in will break the test): {pin}",
            "Milestone 5 prescribes an absence without the inspection-only marker (a "
            f"test may assert a later method is absent): {absence}",
            "Milestone 5 verifies a scoped absence (test it behaviourally; a source "
            "grep breaks when a later milestone uses the name for another purpose): "
            f"{scoped}",
        ]

    def test_sweeps_read_only_the_synthesized_part(self, agent, tmp_path, caplog):
        text = f"fine\n\n{engineering._CARRY_HEADING}\n\n- The module contains no stubs.\n"
        entries = _window(tmp_path, [text])
        with caplog.at_level(logging.WARNING):
            agent._warn_absence_prescriptions(entries, 1, str(tmp_path))
        assert _messages(caplog) == []

    def test_guarded_read_logs_and_skips_for_the_absence_sweep(
        self, agent, tmp_path, caplog
    ):
        entries = _window(tmp_path, [None, None, "fine\n", None])
        milestones = tmp_path / ".ai" / "milestones"
        (milestones / "MILESTONE_1.md").write_bytes(b"\xff\xfe\x80")
        (milestones / "MILESTONE_2.md").mkdir()
        with caplog.at_level(logging.WARNING):
            agent._warn_absence_prescriptions(entries, 1, str(tmp_path))
        messages = _messages(caplog)
        assert len(messages) == 2
        assert messages[0].startswith(
            f"Could not read {milestones / 'MILESTONE_1.md'} for the warning sweep: "
        )
        assert messages[1].startswith(
            f"Could not read {milestones / 'MILESTONE_2.md'} for the warning sweep: "
        )


class TestGoldenMustCarryTests:
    def test_continuation_line_is_read(self):
        golden = "1. One\n   cites `test_a` here\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_a"]}

    def test_indented_nested_number_stays_in_the_open_bullet(self):
        golden = "1. One\n   2. nested `test_n`\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_n"]}

    def test_bold_bracket_line_closes_the_bullet_with_no_heading(self):
        golden = "1. One `test_a`\n**[G]** `test_g`\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_a"]}

    def test_heading_closes_the_bullet(self):
        golden = "1. One `test_a`\n## H\n   `test_h`\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_a"]}

    def test_each_name_belongs_to_the_last_bullet_naming_it(self):
        golden = (
            "1. One `test_x` and `test_only_one`\n"
            "2. Two `TestFoo::test_x`\n"
            "   then bare `test_x` again\n"
        )
        assert engineering._golden_must_carry_tests(golden) == {
            1: ["test_only_one"],
            2: ["test_x"],
        }
        qualified_first = "1. One `TestFoo::test_x`\n2. Two `test_x`\n"
        assert engineering._golden_must_carry_tests(qualified_first) == {2: ["test_x"]}
        qualified_last = "1. One `test_x`\n2. Two `TestFoo::test_x`\n"
        assert engineering._golden_must_carry_tests(qualified_last) == {2: ["test_x"]}

    def test_no_golden_carries_nothing(self):
        assert engineering._golden_must_carry_tests("") == {}

    def test_shipped_gate_golden(self):
        path = _REPO_ROOT / "blueprints" / "fixtures" / "SD_90_Gate_Golden.golden.md"
        assert path.is_file()
        assert engineering._golden_must_carry_tests(path.read_text(encoding="utf-8")) == {
            1: ["test_double_of_three"],
            2: ["test_negate_of_four"],
        }


class TestCarriesTestName:
    def test_cases(self):
        carries = engineering._carries_test_name
        assert carries("Add test_alpha to the suite.", "test_alpha")
        assert not carries("Add test_alpha_more.", "test_alpha")
        assert not carries("Do NOT write `test_alpha`.", "test_alpha")
        assert carries("Do NOT write `test_alpha`.\nTests: test_alpha", "test_alpha")
        assert not carries("Do not write\n`test_alpha`", "test_alpha")

    def test_whole_word_match(self):
        assert not engineering._carries_test_name("see test_alphab here", "test_alpha")
        assert not engineering._carries_test_name("see my_test_alpha here", "test_alpha")

    @pytest.mark.parametrize(
        "prefix", ["Do not write `", "you must not redefine the ", "Never re-declare "]
    )
    def test_negated_mention_is_not_a_carry(self, prefix):
        assert not engineering._carries_test_name(prefix + "test_alpha", "test_alpha")


class TestWarnDroppedMustCarries:
    def test_warns_once_per_missing_name_and_returns_by_position(
        self, agent, tmp_path, caplog
    ):
        entries = _window(tmp_path, ["has test_a only\n", "nothing\n"], start=3)
        with caplog.at_level(logging.WARNING):
            dropped = agent._warn_dropped_must_carries(
                {0: ["test_a", "test_b"], 1: ["test_c"]}, entries, 3, str(tmp_path)
            )
        assert dropped == {0: ["test_b"], 1: ["test_c"]}
        assert _messages(caplog) == [
            "Milestone 3 drops a test its golden bullet names (a must-carry the planner "
            "did not keep): test_b",
            "Milestone 4 drops a test its golden bullet names (a must-carry the planner "
            "did not keep): test_c",
        ]

    def test_nothing_dropped_returns_empty(self, agent, tmp_path):
        entries = _window(tmp_path, ["test_a\n"])
        assert agent._warn_dropped_must_carries({0: ["test_a"]}, entries, 1, str(tmp_path)) == {}

    def test_a_name_mentioned_only_as_do_not_write_is_still_warned(
        self, agent, tmp_path
    ):
        entries = _window(tmp_path, ["Do NOT write `test_alpha`.\n"])
        result = agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, 1, str(tmp_path))
        assert result == {0: ["test_alpha"]}

    def test_a_name_kept_only_as_a_prefix_is_still_warned(self, agent, tmp_path, caplog):
        entries = _window(tmp_path, ["Add test_alpha_more.\n"])
        with caplog.at_level(logging.WARNING):
            agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, 1, str(tmp_path))
        assert _messages(caplog)[0].endswith(": test_alpha")

    def test_carried_text_does_not_count_as_kept(self, agent, tmp_path):
        text = f"body\n\n{engineering._CARRY_HEADING}\n\n`test_a`\n"
        entries = _window(tmp_path, [text])
        assert agent._warn_dropped_must_carries({0: ["test_a"]}, entries, 1, str(tmp_path)) == {
            0: ["test_a"]
        }

    def test_guarded_read_skips_unreadable_and_missing_files(self, agent, tmp_path, caplog):
        entries = _window(tmp_path, [None, None, "keeps test_x\nand test_y\n", None])
        milestones = tmp_path / ".ai" / "milestones"
        (milestones / "MILESTONE_1.md").write_bytes(b"\xff\xfe\x80")
        (milestones / "MILESTONE_2.md").mkdir()
        must = {i: ["test_x", "test_missing"] for i in range(4)}
        with caplog.at_level(logging.WARNING):
            dropped = agent._warn_dropped_must_carries(must, entries, 1, str(tmp_path))
        assert dropped == {2: ["test_missing"]}
        unreadable = [m for m in _messages(caplog) if m.startswith("Could not read")]
        assert len(unreadable) == 2
        assert str(milestones / "MILESTONE_1.md") in unreadable[0]
        assert str(milestones / "MILESTONE_2.md") in unreadable[1]
        assert not any("MILESTONE_4" in m for m in _messages(caplog))


_CONTRACT = """\
# Contract

## 4 Section Four
Intro of four.

### 4.3 Rules
The section intro that is not copied.

(1) one
(2) two
(3) three
(4) four

## 5 Section Five
intro five
(1) first
(2) second
unindented lazy line
(3) third

a paragraph after a blank line
(4) fourth

## 7 Seven

### 7.1 Executor
Intro that is not copied.

- **Executor** does the work:
  1. First item.
  2. Second item:
     a. sub a

     b. sub b after blank
  3. Third item.
- **Other** group:
  1. other

## 8 Tiers
- **Tier 1 extraction**:
  1. a1
- **Tier 1b extraction**:
  1. b1
- **Twin** one:
  1. t1
- **Twin** two:
  1. t2
"""


def _golden_with(ref, ordinal=1):
    return f"{ordinal}. **M{ordinal} - X.**\n   *Carry:* {ref}\n"


class TestCarriedText:
    def test_synthesized_part_cuts_at_the_heading(self):
        text = f"a\nb\n{engineering._CARRY_HEADING}\nc\n"
        assert engineering._synthesized_part(text) == "a\nb"
        assert engineering._synthesized_part("a\nb\n") == "a\nb\n"

    def test_golden_bullets_text_and_empty(self):
        golden = "# Plan\n\n1. One\n   body\n\n\n2. Two\n**[G]** gate\n3. Three\n"
        assert engineering._golden_bullets(golden) == {
            1: "1. One\n   body",
            2: "2. Two",
            3: "3. Three",
        }
        assert engineering._golden_bullets("") == {}

    def test_contract_section_boundaries(self):
        text = "## 4 A\nx\n## Notes\ny\n## 5 B\nz\n"
        assert engineering._contract_section(text, "4") == "x\n## Notes\ny\n"
        assert engineering._contract_section(text, "5") == "z\n"
        assert engineering._contract_section(text, "9") is None

    def test_contract_section_stops_at_equal_or_higher_but_not_deeper(self):
        text = "## 4 A\nx\n### 4.1 sub\ny\n## 5 B\nz\n"
        assert engineering._contract_section(text, "4") == "x\n### 4.1 sub\ny\n"
        assert engineering._contract_section(text, "4.1") == "y\n"

    def test_contract_section_ignores_headings_in_code(self):
        text = "## 4 A\n```\n## 5 B\n```\nz\n## 6 C\n"
        assert engineering._contract_section(text, "4") == "```\n## 5 B\n```\nz\n"

    def test_parse_carry_items(self):
        parse = engineering._parse_carry_items
        assert parse("3, 1–3") == ([3, 1, 2, 3], False)
        assert parse("(2)–(3)") == ([2, 3], True)
        assert parse("(2)") == ([2], True)

    @pytest.mark.parametrize(
        "spec, message",
        [
            ("three", "'three' is not an item number or range"),
            ("1,,2", "'' is not an item number or range"),
            ("1-2-3", "'1-2-3' is not an item number or range"),
            ("3-1", "'3-1' runs backwards"),
            ("1, (2)", "it mixes (n) and n items"),
            ("(1)-2", "it mixes (n) and n items"),
        ],
    )
    def test_parse_carry_items_errors(self, spec, message):
        with pytest.raises(ValueError) as excinfo:
            engineering._parse_carry_items(spec)
        assert str(excinfo.value) == message

    def test_the_full_carry_appendix_byte_for_byte(self):
        ref = "§7.1 [Executor] 3, 1–3; §4.3 (2)–(3)"
        golden = _golden_with(ref)
        expected = (
            f"1. **M1 - X.**\n   *Carry:* {ref}"
            f"\n\n*From the contract: §7.1 [Executor] 3, 1–3*"
            "\n\n- **Executor** does the work:"
            "\n\n  3. Third item."
            "\n  1. First item."
            "\n  2. Second item:\n     a. sub a\n\n     b. sub b after blank"
            "\n\n*From the contract: §4.3 (2)–(3)*"
            "\n\n(2) two\n(3) three"
        )
        assert engineering._carry_appendices(golden, _CONTRACT) == {1: expected}

    def test_a_section_item_keeps_its_continuation_and_stops_at_a_paragraph(self):
        text, items = engineering._resolve_carry_ref("§5 (1)–(3)", _CONTRACT)
        assert text == (
            "*From the contract: §5 (1)–(3)*\n\n"
            "(1) first\n(2) second\n(3) third"
        )
        assert "intro five" not in text
        assert "a paragraph" not in text

    def test_group_label_matches_whole_label_and_exactly_one_group(self):
        text, _ = engineering._resolve_carry_ref("§8 [Tier 1] 1", _CONTRACT)
        assert "a1" in text and "b1" not in text
        with pytest.raises(ValueError, match=r"2 groups led by \[Twin\], not one"):
            engineering._resolve_carry_ref("§8 [Twin] 1", _CONTRACT)

    @pytest.mark.parametrize(
        "ref, exc",
        [
            ("§9 1", "the contract has no §9"),
            ("§7.1 [Nope] 1", "0 groups led by [Nope], not one"),
            ("§8 [Tier] 1", "2 groups led by [Tier], not one"),
            ("§7.1 [Executor] 7", "no item 7 there"),
            ("§7.1 [Executor] 1, (2)", "it mixes (n) and n items"),
            ("§7.1 [Executor] 3-1", "'3-1' runs backwards"),
            ("§7.1 [Executor] three", "'three' is not an item number or range"),
            ("7.1 [Executor] 1", "it is not of the form §<section> [<group>] <items>"),
        ],
    )
    def test_unresolvable_references_raise_with_the_resolvers_message(self, ref, exc):
        with pytest.raises(RuntimeError) as excinfo:
            engineering._carry_appendices(_golden_with(ref), _CONTRACT)
        assert str(excinfo.value) == (
            f"Golden bullet 1 carries an unresolvable reference {ref!r}: {exc}."
        )

    def test_missing_items_are_joined_by_commas_without_brackets(self):
        with pytest.raises(ValueError) as excinfo:
            engineering._resolve_carry_ref("§7.1 [Executor] 3, 8, 9", _CONTRACT)
        assert str(excinfo.value) == "no item 8, 9 there"

    def test_line_count_counts_blank_lines_inside_an_item(self):
        _, items = engineering._resolve_carry_ref("§7.1 [Executor] 2", _CONTRACT)
        assert items == [(2, 4, False)]

    def test_lazy_items(self):
        golden = _golden_with("§5 (2)–(3)") + _golden_with("§5 (1)", 2) + _golden_with(
            "§5 (4)", 3
        )
        resolutions = engineering._carry_resolutions(golden, _CONTRACT)
        assert resolutions[1][0][2] == [(2, 1, True), (3, 1, False)]
        assert resolutions[2][0][2] == [(1, 1, False)]
        assert resolutions[3][0][2] == [(4, 1, False)]
        assert resolutions[1][0][0] == "§5 (2)–(3)"

    def test_resolutions_are_empty_for_a_bullet_that_routes_nothing(self):
        assert engineering._carry_resolutions("1. One\n2. Two\n", _CONTRACT) == {1: [], 2: []}

    def test_appendix_strips_tags_and_history_labels(self):
        golden = f"1. One (amendment #12) and `{MARK}: a.py`\n"
        appendix = engineering._carry_appendices(golden, "")[1]
        assert appendix == "1. One and"
        assert "amendment" not in appendix and MARK not in appendix


class TestAppendCarries:
    def test_appends_with_heading_preamble_and_logs(self, agent, tmp_path, caplog):
        entries = _window(tmp_path, ["one\n\n", None, "three"], start=2)
        with caplog.at_level(logging.INFO):
            count = agent._append_carries({0: "A", 1: "B", 2: "C"}, entries, 2, str(tmp_path))
        milestones = tmp_path / ".ai" / "milestones"
        assert count == 2
        assert (milestones / "MILESTONE_2.md").read_text(encoding="utf-8") == (
            "one\n\n## Carried from the directive\n\n"
            "The text below is the directive's own, copied verbatim. Where it and the "
            "specification above differ, the text below governs.\n\nA\n"
        )
        assert not (milestones / "MILESTONE_3.md").exists()
        assert (milestones / "MILESTONE_4.md").read_text(encoding="utf-8").startswith(
            "three\n\n## Carried"
        )
        assert (
            "Appended the directive's own text to 2 milestone file(s) under "
            "'## Carried from the directive'."
        ) in _messages(caplog)

    def test_empty_carry_text_appends_nothing_and_logs_nothing(self, agent, tmp_path, caplog):
        entries = _window(tmp_path, ["one\n"])
        with caplog.at_level(logging.INFO):
            assert agent._append_carries({0: ""}, entries, 1, str(tmp_path)) == 0
        assert (tmp_path / ".ai" / "milestones" / "MILESTONE_1.md").read_text() == "one\n"
        assert _messages(caplog) == []

    @pytest.mark.parametrize("failure", [OSError("disk"), KeyboardInterrupt()])
    def test_a_failed_write_unlinks_the_window_and_reraises(
        self, agent, tmp_path, monkeypatch, failure
    ):
        entries = _window(tmp_path, ["a\n", "b\n"], start=2)
        keep = tmp_path / ".ai" / "milestones" / "MILESTONE_1.md"
        keep.write_text("keep", encoding="utf-8")
        original = Path.write_text

        def flaky(self, *args, **kwargs):
            if self.name == "MILESTONE_3.md":
                raise failure
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", flaky)
        with pytest.raises(type(failure)):
            agent._append_carries({0: "A", 1: "B"}, entries, 2, str(tmp_path))
        monkeypatch.undo()
        milestones = tmp_path / ".ai" / "milestones"
        assert not (milestones / "MILESTONE_2.md").exists()
        assert not (milestones / "MILESTONE_3.md").exists()
        assert keep.read_text(encoding="utf-8") == "keep"


# --------------------------------------------------------------------------- M18

_PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs."
)
_PLAN3 = "1. **A**: a\n2. **B**: b\n3. **C**: c\n"


def _gen_text(number, extra=""):
    return f"### Milestone {number}: Thing\n\nBody.\n{extra}"


def _exec_state(tmp_path):
    return {
        "agent_name": "x",
        "directive": "D",
        "project_context": str(tmp_path),
        "metadata": {"directive_path": str(tmp_path / "d.md")},
    }


def _wire(agent, *, contract="", golden="", plan=None, texts=None):
    """Mock the sidecar derivation and the composer; return the composer's call log."""
    plan = golden if plan is None else plan
    agent._derive_stage65_sidecars = AsyncMock(return_value=(contract, golden, plan))
    calls = []

    async def composer(number, title, description, plan_text, contract_excerpt=""):
        calls.append({"number": number, "title": title, "excerpt": contract_excerpt})
        return number, (texts or {}).get(number, _gen_text(number))

    agent._generate_milestone = AsyncMock(side_effect=composer)
    return calls


def _milestones(tmp_path):
    return tmp_path / ".ai" / "milestones"


def _seed(tmp_path, *numbers):
    _milestones(tmp_path).mkdir(parents=True, exist_ok=True)
    for n in numbers:
        (_milestones(tmp_path) / f"MILESTONE_{n}.md").write_text("keep", encoding="utf-8")


def _msgs_with(caplog, needle):
    return [m for m in _messages(caplog) if needle in m]


def _wrote(caplog):
    return [m for m in _messages(caplog) if m.startswith("LSE wrote")]


def _cells(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


class TestExecuteValidation:
    @pytest.mark.parametrize("key", ["directive", "project_context"])
    @pytest.mark.parametrize("mode", ["missing", "empty", "none"])
    async def test_missing_or_empty_required_key_raises(self, agent, tmp_path, key, mode):
        state = _exec_state(tmp_path)
        if mode == "missing":
            del state[key]
        else:
            state[key] = "" if mode == "empty" else None
        agent._derive_stage65_sidecars = AsyncMock()
        with pytest.raises(ValueError) as excinfo:
            await agent.execute(state)
        assert str(excinfo.value).startswith(f"LSEAgent.execute requires state['{key}']")
        agent._derive_stage65_sidecars.assert_not_called()

    async def test_execute_binds_directive_path_fail_loud_before_any_sibling(
        self, agent, tmp_path
    ):
        state = _exec_state(tmp_path)
        state["metadata"] = {}
        agent._derive_stage65_sidecars = AsyncMock()
        with pytest.raises(KeyError):
            await agent.execute(state)
        agent._derive_stage65_sidecars.assert_not_called()

    async def test_duplicate_ordinal_raises_before_generation(self, agent, tmp_path):
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", "plan"))
        agent._generate_milestone = AsyncMock()
        agent._run_phase2_generation = AsyncMock()
        agent._finalize_plan = MagicMock()
        with patch.object(
            engineering, "_parse_plan", return_value=[(1, "A", "a"), (1, "B", "b")]
        ):
            with pytest.raises(RuntimeError) as excinfo:
                await agent.execute(_exec_state(tmp_path))
        assert str(excinfo.value).startswith("Duplicate milestone ordinal 1 in the parsed plan.")
        assert agent._generate_milestone.call_count == 0
        assert agent._run_phase2_generation.call_count == 0
        agent._finalize_plan.assert_not_called()

    async def test_duplicate_ordinal_in_a_real_plan_text_raises(self, agent, tmp_path):
        calls = _wire(agent, plan="1. **A**: a\n2. **B**: b\n1. **C**: c\n")
        with pytest.raises(RuntimeError, match=r"^Duplicate milestone ordinal 1 in the parsed"):
            await agent.execute(_exec_state(tmp_path))
        assert calls == []
        assert not _milestones(tmp_path).exists()


class TestComposerAndWriter:
    async def test_generate_milestone_is_a_thin_composer(self, agent):
        agent._render_milestone_prompt = MagicMock(return_value=("s", "h"))
        agent._generate_with_retry = AsyncMock(return_value="body")
        result = await agent._generate_milestone(5, "T", "D", "PLAN", contract_excerpt="X")
        assert result == (5, "body")
        agent._render_milestone_prompt.assert_called_once_with(
            5, "T", "D", "PLAN", contract_excerpt="X"
        )
        agent._generate_with_retry.assert_awaited_once_with(("s", "h"), 5)

    async def test_the_composer_excerpt_defaults_to_empty(self, agent):
        agent._render_milestone_prompt = MagicMock(return_value=("s", "h"))
        agent._generate_with_retry = AsyncMock(return_value="body")
        await agent._generate_milestone(1, "T", "D", "PLAN")
        agent._render_milestone_prompt.assert_called_once_with(
            1, "T", "D", "PLAN", contract_excerpt=""
        )

    async def test_one_response_per_milestone_is_written_byte_for_byte(self, agent, tmp_path):
        bodies = {}

        def respond(prompt, number):
            bodies[number] = (
                f"### Milestone {number}: Title {number}\n\nbody\n\n"
                "### Milestone 99: decoy\n\ntail\n"
            )
            return bodies[number]

        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", _PLAN3))
        agent._generate_with_retry = AsyncMock(side_effect=respond)
        await agent.execute(_exec_state(tmp_path))
        assert agent._generate_with_retry.call_count == 3
        assert sorted(bodies) == [1, 2, 3]
        for number, body in bodies.items():
            written = (_milestones(tmp_path) / f"MILESTONE_{number}.md").read_text(
                encoding="utf-8"
            )
            assert written == body
            assert "### Milestone 99: decoy" in written

    @pytest.mark.parametrize(
        "content, expected",
        [
            ("### Milestone 1: Title\nbody\n", "### Milestone 9: Title\nbody\n"),
            ("### Milestone 12: Title\nbody\n", "### Milestone 9: Title\nbody\n"),
            ("### Milestone: Title\nbody\n", "### Milestone 9: Title\nbody\n"),
            ("preamble\n### Milestone 4: T\n", "preamble\n### Milestone 9: T\n"),
            (
                "### Milestone 1: A\n### Milestone 2: B\n",
                "### Milestone 9: A\n### Milestone 2: B\n",
            ),
        ],
    )
    def test_heading_is_stamped_with_the_file_number(self, agent, tmp_path, content, expected):
        path = agent._write_milestone(9, content, str(tmp_path))
        assert path == _milestones(tmp_path) / "MILESTONE_9.md"
        assert path.read_text(encoding="utf-8") == expected

    async def test_execute_stamps_the_renumbered_file_number(self, agent, tmp_path):
        _seed(tmp_path, 1)
        _wire(agent, plan="1. **A**: a\n", texts={2: "### Milestone 1: A\n\nbody\n"})
        await agent.execute(_exec_state(tmp_path))
        assert (_milestones(tmp_path) / "MILESTONE_2.md").read_text(encoding="utf-8") == (
            "### Milestone 2: A\n\nbody\n"
        )

    async def test_missing_heading_warns_and_keeps_content(self, agent, tmp_path, caplog):
        _seed(tmp_path, 1)
        _wire(agent, plan="1. **A**: a\n", texts={2: "no heading here\n"})
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        records = [
            r for r in caplog.records if "No '### Milestone' heading" in r.getMessage()
        ]
        assert [r.getMessage() for r in records] == [
            "No '### Milestone' heading found to normalize in milestone 2"
        ]
        assert records[0].levelno == logging.WARNING
        assert (_milestones(tmp_path) / "MILESTONE_2.md").read_text(encoding="utf-8") == (
            "no heading here\n"
        )

    @pytest.mark.parametrize(
        "raw, kept",
        [
            ("M1 - Timing", "Timing"),
            ("M1 – Timing", "Timing"),
            ("M1 — Timing", "Timing"),
            ("M1: Timing", "Timing"),
            ("Report (M6)", "Report"),
            ("M2M Bridge", "M2M Bridge"),
            ("M2-Bridge", "M2-Bridge"),
            ("M2", "M2"),
            ("(M6)", "(M6)"),
            ("M1 - ", "M1 - "),
            ("Retry M2 - later", "Retry M2 - later"),
        ],
    )
    def test_local_label_stripping(self, agent, tmp_path, raw, kept):
        body = "\nBody M1 - keep and (M6)\n\n### Milestone 11: M3 - later (M4)\n"
        content = f"### Milestone 10: {raw}{body}"
        agent._write_milestone(10, content, str(tmp_path))
        written = (_milestones(tmp_path) / "MILESTONE_10.md").read_text(encoding="utf-8")
        assert written == f"### Milestone 10: {kept}{body}"

    def test_strip_local_label_leaves_headingless_content_alone(self):
        assert engineering._strip_local_label("M1 - x (M2)\n") == "M1 - x (M2)\n"


class TestArchive:
    @staticmethod
    def _agent(model="gemini-test"):
        with patch.object(engineering, "get_default_gemini_model", return_value=model):
            with patch.object(engineering.llm_factory, "create_llm_client"):
                return LSEAgent()

    @staticmethod
    def _rows(tmp_path):
        text = (tmp_path / ".ai" / "synthesis" / "INDEX.md").read_text(encoding="utf-8")
        return text.splitlines()

    async def test_archive_runs_before_any_generation(self, agent, tmp_path):
        synthesis = tmp_path / ".ai" / "synthesis"
        seen = {}

        async def composer(number, title, description, plan_text, contract_excerpt=""):
            seen["files"] = sorted(p.name for p in synthesis.iterdir())
            raise RuntimeError("boom")

        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", "1. **A**: a\n"))
        agent._generate_milestone = AsyncMock(side_effect=composer)
        agent._archive_lse_inputs = MagicMock(wraps=agent._archive_lse_inputs)
        with pytest.raises(RuntimeError, match="Incomplete milestone generation"):
            await agent.execute(_exec_state(tmp_path))
        assert seen["files"] == ["INDEX.md", "MILESTONE_1.prompt.md", "SYSTEM.md"]
        call = agent._archive_lse_inputs.call_args
        assert call.kwargs == {}
        assert call.args[1] == "1. **A**: a\n"
        assert call.args[2] == {0: ""}
        assert call.args[3:] == (1, str(tmp_path))
        assert (synthesis / "SYSTEM.md").read_text(encoding="utf-8") == agent._persona
        assert not (_milestones(tmp_path) / "MILESTONE_1.md").exists()

    def test_prompt_file_is_the_human_message(self, agent, tmp_path, caplog):
        entries = [(4, "Alpha", "a")]
        with caplog.at_level(logging.INFO):
            agent._archive_lse_inputs(entries, "PLAN", {0: "## 1 X\nzz\n"}, 4, str(tmp_path))
        synthesis = tmp_path / ".ai" / "synthesis"
        _, human = agent._render_milestone_prompt(
            4, "Alpha", "a", "PLAN", contract_excerpt="## 1 X\nzz\n"
        )
        assert (synthesis / "MILESTONE_4.prompt.md").read_text(encoding="utf-8") == human
        assert f"LSE synthesis inputs archived: 1 prompts → {synthesis}" in _messages(caplog)

    def test_synthesis_index_accumulation_and_replacement(self, tmp_path):
        agent = self._agent()
        ctx = str(tmp_path)
        agent._archive_lse_inputs([(4, "Alpha", "a"), (5, "Beta", "b")], "P", {}, 4, ctx)
        agent._archive_lse_inputs([(6, "Gamma", "g")], "P", {}, 6, ctx)
        lines = self._rows(tmp_path)
        assert lines[0] == "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
        assert lines[1] == "|---|---|---|---|---|---|"
        assert [_cells(line)[1] for line in lines[2:]] == ["Alpha", "Beta", "Gamma"]
        assert [_cells(line)[0] for line in lines[2:]] == ["4", "5", "6"]

    def test_a_replanned_milestone_replaces_its_row(self, tmp_path):
        agent = self._agent()
        ctx = str(tmp_path)
        agent._archive_lse_inputs([(4, "Alpha", "a"), (5, "Beta", "b")], "P", {}, 4, ctx)
        agent._archive_lse_inputs([(5, "Beta again", "b")], "P", {}, 5, ctx)
        lines = self._rows(tmp_path)
        assert len(lines) == 4
        assert [(_cells(line)[0], _cells(line)[1]) for line in lines[2:]] == [
            ("4", "Alpha"),
            ("5", "Beta again"),
        ]

    def test_rows_sort_numerically_not_lexically(self, tmp_path):
        agent = self._agent()
        ctx = str(tmp_path)
        agent._archive_lse_inputs([(10, "Ten", "t")], "P", {}, 10, ctx)
        agent._archive_lse_inputs([(9, "Nine", "n")], "P", {}, 9, ctx)
        assert [_cells(line)[0] for line in self._rows(tmp_path)[2:]] == ["9", "10"]

    def test_the_model_cell_is_the_configured_model(self, tmp_path):
        agent = self._agent("gemini-test")
        agent._archive_lse_inputs([(1, "A", "a"), (2, "B", "b")], "P", {}, 1, str(tmp_path))
        assert [_cells(line)[2] for line in self._rows(tmp_path)[2:]] == [
            "gemini-test",
            "gemini-test",
        ]

    def test_byte_columns_and_exact_row(self, tmp_path):
        agent = self._agent()
        excerpt = "## 1 X\n" + "z" * 2000
        agent._archive_lse_inputs([(1, "A", "a")], "P", {0: excerpt}, 1, str(tmp_path))
        human = (tmp_path / ".ai" / "synthesis" / "MILESTONE_1.prompt.md").read_text(
            encoding="utf-8"
        )
        assert self._rows(tmp_path)[2] == (
            f"| 1 | A | gemini-test | {len(human):,} | {len(excerpt):,} | 1 |"
        )
        assert "," in self._rows(tmp_path)[2].split("|")[5]

    def test_synthesis_index_keeps_a_letter_suffixed_section_distinct(self, tmp_path):
        agent = self._agent()
        excerpt = "## 5 Five\nx\n### 5.3 Three\ny\n#### 5.3b Three b\nz\n"
        agent._archive_lse_inputs([(1, "A", "a")], "P", {0: excerpt}, 1, str(tmp_path))
        assert _cells(self._rows(tmp_path)[2])[5] == "5, 5.3, 5.3b"

    def test_synthesis_index_reports_the_sections_in_each_slice(self, tmp_path):
        agent = self._agent()
        excerpt = (
            "## 1 A\nx\n### 1.1 B\ny\n## 1 A again\nz\n```\n## 9 fenced\n```\n"
            "and `## 8 inline`\n"
        )
        agent._archive_lse_inputs(
            [(1, "A", "a"), (2, "B", "b")], "P", {0: excerpt}, 1, str(tmp_path)
        )
        rows = self._rows(tmp_path)
        assert _cells(rows[2])[5] == "1, 1.1"
        assert _cells(rows[3])[5] == "—"


class TestGatherAndAtomicity:
    async def test_gather_cancellation_removes_the_window_and_keeps_synthesis(
        self, agent, tmp_path
    ):
        _seed(tmp_path, 1)

        def respond(prompt, number):
            if number == 3:
                raise asyncio.CancelledError()
            return _gen_text(number, "**Acceptance Criteria:**\n1. x\n\n**Verification:**\nok.\n")

        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", _PLAN3))
        agent._generate_with_retry = AsyncMock(side_effect=respond)
        with pytest.raises(RuntimeError) as excinfo:
            await agent.execute(_exec_state(tmp_path))
        message = str(excinfo.value)
        assert message == (
            "Incomplete milestone generation: 2/3 succeeded. Missing milestones: [3]. "
            "Errors: ['CancelledError: ']"
        )
        for n in (2, 3, 4):
            assert not (_milestones(tmp_path) / f"MILESTONE_{n}.md").exists()
        assert (_milestones(tmp_path) / "MILESTONE_1.md").read_text() == "keep"
        synthesis = tmp_path / ".ai" / "synthesis"
        assert (synthesis / "SYSTEM.md").is_file()
        assert (synthesis / "INDEX.md").is_file()
        assert (synthesis / "MILESTONE_3.prompt.md").is_file()

    async def test_an_invalid_result_shape_is_a_failure(self, agent, tmp_path):
        _seed(tmp_path, 1)
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", "1. **A**: a\n"))
        agent._generate_milestone = AsyncMock(return_value="not a tuple")
        with pytest.raises(RuntimeError) as excinfo:
            await agent.execute(_exec_state(tmp_path))
        assert "0/1 succeeded. Missing milestones: [2]. Errors: [\"invalid result shape: 'not a tuple'\"]" in str(
            excinfo.value
        )
        assert not (_milestones(tmp_path) / "MILESTONE_2.md").exists()

    @pytest.mark.parametrize("failure", [OSError("disk"), KeyboardInterrupt()])
    async def test_write_failure_cleans_up_window(self, agent, tmp_path, monkeypatch, failure):
        _seed(tmp_path, 1)
        _wire(agent, plan=_PLAN3)
        original = Path.write_text

        def flaky(self, *args, **kwargs):
            if self.name == "MILESTONE_3.md":
                raise failure
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", flaky)
        with pytest.raises(type(failure)):
            await agent.execute(_exec_state(tmp_path))
        monkeypatch.undo()
        for n in (2, 3, 4):
            assert not (_milestones(tmp_path) / f"MILESTONE_{n}.md").exists()
        assert (_milestones(tmp_path) / "MILESTONE_1.md").read_text() == "keep"
        assert (tmp_path / ".ai" / "synthesis" / "INDEX.md").is_file()


class TestCheckPhase2Results:
    def test_check_phase2_results_window_filter_and_near_misses(self, agent, tmp_path):
        milestones = _milestones(tmp_path)
        milestones.mkdir(parents=True)
        for name in (
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        ):
            (milestones / name).write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError) as excinfo:
            agent._check_phase2_results([], [("x",)], 3, str(tmp_path))
        assert str(excinfo.value) == "Missing expected milestone files: {3}"

    def test_a_file_outside_the_window_is_ignored_and_not_required(self, agent, tmp_path):
        _seed(tmp_path, 2, 3)
        assert agent._check_phase2_results([], [("x",), ("y",)], 2, str(tmp_path)) is None
        (_milestones(tmp_path) / "MILESTONE_1.md").write_text("old", encoding="utf-8")
        assert agent._check_phase2_results([], [("x",), ("y",)], 2, str(tmp_path)) is None

    def test_a_pre_existing_file_outside_the_window_does_not_satisfy_it(self, agent, tmp_path):
        _seed(tmp_path, 1, 2)
        with pytest.raises(RuntimeError) as excinfo:
            agent._check_phase2_results([], [("x",), ("y",)], 2, str(tmp_path))
        assert str(excinfo.value) == "Missing expected milestone files: {3}"
        assert not (_milestones(tmp_path) / "MILESTONE_2.md").exists()
        assert (_milestones(tmp_path) / "MILESTONE_1.md").read_text() == "keep"

    def test_a_missing_directory_is_a_missing_window(self, agent, tmp_path):
        with pytest.raises(RuntimeError, match=r"Missing expected milestone files: \{1\}"):
            agent._check_phase2_results([], [("x",)], 1, str(tmp_path))


_OFFSET_CONTRACT = (
    "## 1 Global\nGLOBAL-MARK\n\n## 2 Alpha\nALPHA-MARK\n\n"
    "## 3 Beta\nBETA-MARK\n\n## 4 Unmapped\nUNMAPPED-MARK\n"
)
_OFFSET_GOLDEN = (
    "**Global sections:** §1\n\n"
    "20. **M1 - Alpha**: alpha scope (Covers Contract §2).\n"
    "21. **M2 - Beta**: beta scope (Covers Contract §3).\n"
)


class TestExecuteWiring:
    async def test_execute_renumbering_really_ran_on_the_offset_golden(
        self, agent, tmp_path
    ):
        _seed(tmp_path, 5)
        calls = _wire(agent, contract=_OFFSET_CONTRACT, golden=_OFFSET_GOLDEN)
        state = await agent.execute(_exec_state(tmp_path))

        ordinals, positions_plus_one, files = [20, 21], [1, 2], [6, 7]
        for a, b, c in zip(ordinals, positions_plus_one, files):
            assert len({a, b, c}) == 3
        assert [c["number"] for c in calls] == files
        first, second = calls[0]["excerpt"], calls[1]["excerpt"]
        assert "ALPHA-MARK" in first and "BETA-MARK" not in first
        assert "BETA-MARK" in second and "ALPHA-MARK" not in second
        assert "GLOBAL-MARK" in first and "GLOBAL-MARK" in second
        assert "UNMAPPED-MARK" not in first and "UNMAPPED-MARK" not in second
        assert (_milestones(tmp_path) / "MILESTONE_PLAN_d.md").read_text() == _OFFSET_GOLDEN
        assert state["agent_name"] == "lead_systems_engineer"
        assert state["milestones_content"] == [
            str((_milestones(tmp_path) / f"MILESTONE_{n}.md").resolve()) for n in (6, 7)
        ]
        assert (_milestones(tmp_path) / "MILESTONE_5.md").read_text() == "keep"

    async def test_a_golden_bullet_without_a_coverage_map_does_not_shift_excerpts(
        self, agent, tmp_path
    ):
        contract = "## 1 G\nGMARK\n\n## 2 One\nONE-MARK\n\n## 3 Three\nTHREE-MARK\n"
        golden = (
            "**Global sections:** §1\n\n"
            "7. **M1 - One**: x (Covers Contract §2).\n"
            "8. **M2 - Two**: y.\n"
            "9. **M3 - Three**: z (Covers Contract §3).\n"
        )
        calls = _wire(agent, contract=contract, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        assert [c["number"] for c in calls] == [1, 2, 3]
        assert "ONE-MARK" in calls[0]["excerpt"]
        assert calls[1]["excerpt"] == ""
        assert "THREE-MARK" in calls[2]["excerpt"]
        assert "ONE-MARK" not in calls[2]["excerpt"]

    async def test_check_phase2_results_is_called_with_the_values(self, agent, tmp_path):
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", _PLAN3))
        agent._finalize_plan = MagicMock(return_value=7)
        gathered = [(7, "a"), (8, "b"), (9, "c")]
        agent._run_phase2_generation = AsyncMock(return_value=gathered)
        agent._check_phase2_results = MagicMock()
        await agent.execute(_exec_state(tmp_path))
        agent._check_phase2_results.assert_called_once()
        args = agent._check_phase2_results.call_args.args
        gather_args = agent._run_phase2_generation.call_args.args
        assert args[0] is gathered
        assert args[1] is gather_args[0]
        assert len(args[1]) == 3
        assert args[2] == 7
        assert args[3] == str(tmp_path)
        assert len(args) == 4
        assert gather_args[1] == _PLAN3
        assert gather_args[3] == 7 and gather_args[4] == str(tmp_path)
        agent._finalize_plan.assert_called_once()
        assert agent._finalize_plan.call_args.args[3] == str(tmp_path / "d.md")

    async def test_the_composer_receives_the_renumbered_title_and_scope(self, agent, tmp_path):
        _seed(tmp_path, 1)
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", "1. **A**: scope a\n"))
        agent._generate_milestone = AsyncMock(return_value=(2, _gen_text(2)))
        await agent.execute(_exec_state(tmp_path))
        agent._generate_milestone.assert_called_once_with(
            2, "A", "scope a", "1. **A**: scope a\n", contract_excerpt=""
        )


_NESTED_CONTRACT = (
    "## 1 Intro\nintro\n\n## 4 Four\nfour\n\n### 4.1 FourOne\nfo\n\n"
    "#### 4.1.1 Deep\ndeep\n\n### 4.2 FourTwo\nft\n"
)


class TestCoverageSweep:
    DARK = "contract sections in no milestone slice: {} — prescription the LSE will never see"

    def _dark(self, caplog):
        return [m for m in _messages(caplog) if m.startswith("contract sections in no")]

    async def test_uncovered_sections_use_ancestor_and_descendant_closure(
        self, agent, tmp_path, caplog
    ):
        golden = "**Global sections:** §1\n\n1. **M1 - A**: x (Covers Contract §4.1).\n"
        _wire(agent, contract=_NESTED_CONTRACT, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert self._dark(caplog) == [self.DARK.format("['4.2']")]

    async def test_gate_sections_skipped_by_coverage_sweep(self, agent, tmp_path, caplog):
        golden = (
            "**Global sections:** §1\n**Gate sections:** §4.1\n\n"
            "1. **M1 - A**: x (Covers Contract §1).\n"
        )
        _wire(agent, contract=_NESTED_CONTRACT, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert self._dark(caplog) == [self.DARK.format("['4', '4.2']")]

    async def test_a_covered_section_beside_a_gate_sibling_is_not_dark_and_not_sliced(
        self, agent, tmp_path, caplog
    ):
        contract = (
            "## 1 G\ng\n\n## 7 Seven\nseven\n\n### 7.1 One\nONE-TEXT\n\n"
            "### 7.2 Two\nTWO-TEXT\n\n#### 7.2.1 Deep\nDEEP-TEXT\n"
        )
        golden = (
            "**Global sections:** §1\n**Gate sections:** §7.2\n\n"
            "1. **M1 - A**: x (Covers Contract §7.1).\n"
        )
        calls = _wire(agent, contract=contract, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert self._dark(caplog) == []
        assert "ONE-TEXT" in calls[0]["excerpt"]
        assert "TWO-TEXT" not in calls[0]["excerpt"]
        assert "DEEP-TEXT" not in calls[0]["excerpt"]

    async def test_uncovered_sections_skipped_when_nothing_was_sliced(
        self, agent, tmp_path, caplog
    ):
        _wire(agent, contract=_NESTED_CONTRACT, golden="", plan="1. **A**: a\n")
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert self._dark(caplog) == []

    async def test_a_fully_covered_contract_logs_no_uncovered_sections(
        self, agent, tmp_path, caplog
    ):
        golden = "**Global sections:** §1\n\n1. **M1 - A**: x (Covers Contract §4).\n"
        _wire(agent, contract=_NESTED_CONTRACT, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert self._dark(caplog) == []

    async def test_a_heading_inside_a_fence_is_not_a_dark_section(self, agent, tmp_path, caplog):
        contract = "## 1 G\ng\n\n## 2 A\na\n\n```\n## 9 fenced\n```\n"
        golden = "**Global sections:** §1\n\n1. **M1 - A**: x (Covers Contract §2).\n"
        _wire(agent, contract=contract, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert self._dark(caplog) == []

    async def test_a_strip_casualty_in_the_whole_contract_is_warned_once(
        self, agent, tmp_path, caplog
    ):
        literal = f're.compile(r"{MARK}:\\s*x"'
        contract = f"## 1 G\ng\n\n## 2 Dark\npat = {literal})\n"
        golden = "**Global sections:** §1\n\n1. **M1 - A**: x (Covers Contract §1).\n"
        _wire(agent, contract=contract, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert _msgs_with(caplog, "strip alters") == [
            "The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {literal}"
        ]

    async def test_a_strip_casualty_is_warned_even_when_nothing_was_sliced(
        self, agent, tmp_path, caplog
    ):
        line = f"Use `the {MARK}: x.py file` today"
        _wire(agent, contract=f"## 1 G\n{line}\n", golden="", plan="1. **A**: a\n")
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert _msgs_with(caplog, "strip alters") == [
            "The @produces strip alters a code span before the planner sees it (keep "
            "the tag outside the span, or split the marker into two adjacent "
            f"literals): {line}"
        ]


class TestCarriedAndWarnings:
    async def test_carried_appendices_lifecycle_in_execute(self, agent, tmp_path):
        _seed(tmp_path, 1, 2, 3, 4, 5)
        golden = (
            "1. **M1 - Alpha**: scope one.\n"
            f"   *Must-carry (amendment #12):* keep it. {MARK}: a.py\n"
            "2. **M2 - Beta**: scope two.\n"
        )
        _wire(agent, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        milestones = _milestones(tmp_path)
        head = "\n\n## Carried from the directive\n\n" + _PREAMBLE + "\n\n"
        assert (milestones / "MILESTONE_6.md").read_text(encoding="utf-8") == (
            _gen_text(6).rstrip("\n")
            + head
            + "1. **M1 - Alpha**: scope one.\n   *Must-carry:* keep it.\n"
        )
        assert (milestones / "MILESTONE_7.md").read_text(encoding="utf-8") == (
            _gen_text(7).rstrip("\n") + head + "2. **M2 - Beta**: scope two.\n"
        )
        assert (milestones / "MILESTONE_5.md").read_text() == "keep"
        prompt = (tmp_path / ".ai" / "synthesis" / "MILESTONE_6.prompt.md").read_text(
            encoding="utf-8"
        )
        assert "## Carried from the directive" not in prompt

    async def test_a_plan_with_no_golden_appends_nothing(self, agent, tmp_path):
        _wire(agent, golden="", plan="1. **A**: a\n")
        await agent.execute(_exec_state(tmp_path))
        assert (_milestones(tmp_path) / "MILESTONE_1.md").read_text(encoding="utf-8") == (
            _gen_text(1)
        )

    async def test_a_missing_carry_reference_fails_loud_before_any_llm_call(
        self, agent, tmp_path
    ):
        golden = "1. **M1 - X.**\n   *Carry:* §9 1\n"
        calls = _wire(agent, contract="## 1 Intro\nx\n", golden=golden)
        with pytest.raises(RuntimeError, match="unresolvable reference"):
            await agent.execute(_exec_state(tmp_path))
        assert calls == []
        assert agent._generate_milestone.call_count == 0
        assert not _milestones(tmp_path).exists()

    async def test_the_carried_text_is_not_swept_for_absences_but_is_for_drops(
        self, agent, tmp_path, caplog
    ):
        golden = "1. **M1 - X.**: x. `test_gone` and The module contains no stubs.\n"
        _wire(agent, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert _msgs_with(caplog, "drops a test") == [
            "Milestone 1 drops a test its golden bullet names (a must-carry the "
            "planner did not keep): test_gone"
        ]
        assert _msgs_with(caplog, "prescribes an absence") == []
        assert "test_gone" in (_milestones(tmp_path) / "MILESTONE_1.md").read_text()

    async def test_a_clean_three_bullet_run_logs_the_append_line(self, agent, tmp_path, caplog):
        _wire(agent, golden="1. **A**: a\n2. **B**: b\n3. **C**: c\n")
        with caplog.at_level(logging.INFO):
            await agent.execute(_exec_state(tmp_path))
        assert (
            "Appended the directive's own text to 3 milestone file(s) under "
            "'## Carried from the directive'."
        ) in _messages(caplog)

    async def test_must_carry_warnings_use_the_renumbered_milestone_numbers(
        self, agent, tmp_path, caplog
    ):
        _seed(tmp_path, 1, 2, 3, 4, 5)
        golden = (
            "1. **A**: a `test_one`\n2. **B**: b nothing\n3. **C**: c `test_three`\n"
        )
        calls = _wire(agent, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert [c["number"] for c in calls] == [6, 7, 8]
        assert _msgs_with(caplog, "drops a test") == [
            "Milestone 6 drops a test its golden bullet names (a must-carry the "
            "planner did not keep): test_one",
            "Milestone 8 drops a test its golden bullet names (a must-carry the "
            "planner did not keep): test_three",
        ]
        text = (_milestones(tmp_path) / "MILESTONE_6.md").read_text(encoding="utf-8")
        assert text.startswith(_gen_text(6).rstrip("\n"))

    async def test_a_golden_numbered_from_seven_warns_for_milestones_one_and_three(
        self, agent, tmp_path, caplog
    ):
        golden = "7. **A**: a `test_a`\n8. **B**: b\n9. **C**: c `test_c`\n"
        _wire(agent, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert [m.split(" drops")[0] for m in _msgs_with(caplog, "drops a test")] == [
            "Milestone 1",
            "Milestone 3",
        ]

    async def test_a_name_carried_by_its_own_milestone_is_not_flagged_on_another(
        self, agent, tmp_path, caplog
    ):
        golden = "1. **A**: a `test_one`\n2. **B**: b\n3. **C**: c `test_three`\n"
        texts = {
            1: _gen_text(1, "Add test_one.\n"),
            2: _gen_text(2),
            3: _gen_text(3, "Add test_three.\n"),
        }
        _wire(agent, golden=golden, texts=texts)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert _msgs_with(caplog, "drops a test") == []
        # Shifted: bullet 3's name appears only in milestone 1's file.
        texts = {1: _gen_text(1, "Add test_three.\n"), 3: _gen_text(3)}
        agent2 = agent
        # The window files are removed first, so the second run starts again at 1.
        _wire(agent2, golden="1. **A**: a\n2. **B**: b\n3. **C**: c `test_three`\n", texts=texts)
        for p in _milestones(tmp_path).glob("MILESTONE_[0-9]*.md"):
            p.unlink()
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            await agent2.execute(_exec_state(tmp_path))
        assert [m.split(" drops")[0] for m in _msgs_with(caplog, "drops a test")] == [
            "Milestone 3"
        ]

    async def test_a_dropped_test_neither_regenerates_nor_raises(self, agent, tmp_path, caplog):
        calls = _wire(agent, golden="1. **A**: a `test_gone`\n")
        with caplog.at_level(logging.WARNING):
            state = await agent.execute(_exec_state(tmp_path))
        assert len(calls) == 1
        assert len(_msgs_with(caplog, "drops a test")) == 1
        text = (_milestones(tmp_path) / "MILESTONE_1.md").read_text(encoding="utf-8")
        assert text.startswith(_gen_text(1).rstrip("\n"))
        assert len(state["milestones_content"]) == 1

    async def test_must_carry_and_absence_warning_logging(self, agent, tmp_path, caplog):
        pin = "- A test asserts `_x` raises NotImplementedError."
        absence = "- The module contains no stubs."
        scoped = "- Verify no stub methods remain in the module for later milestones."
        _wire(
            agent,
            plan="1. **A**: a\n",
            texts={1: _gen_text(1, f"{pin}\n{absence}\n{scoped}\n")},
        )
        with caplog.at_level(logging.WARNING):
            await agent.execute(_exec_state(tmp_path))
        assert _msgs_with(caplog, "Milestone 1 ") == [
            "Milestone 1 pins a placeholder body to NotImplementedError (the milestone "
            f"that fills it in will break the test): {pin}",
            "Milestone 1 prescribes an absence without the inspection-only marker (a "
            f"test may assert a later method is absent): {absence}",
            "Milestone 1 verifies a scoped absence (test it behaviourally; a source "
            "grep breaks when a later milestone uses the name for another purpose): "
            f"{scoped}",
        ]


class TestWroteLogLine:
    async def test_a_failed_gather_logs_no_wrote_line(self, agent, tmp_path, caplog):
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", "1. **A**: a\n"))
        agent._generate_with_retry = AsyncMock(side_effect=asyncio.CancelledError())
        with caplog.at_level(logging.INFO):
            with pytest.raises(RuntimeError):
                await agent.execute(_exec_state(tmp_path))
        assert _wrote(caplog) == []

    async def test_a_failed_real_check_logs_no_wrote_line(self, agent, tmp_path, caplog):
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", "1. **A**: a\n"))
        agent._run_phase2_generation = AsyncMock(return_value=[(1, "x")])
        with caplog.at_level(logging.INFO):
            with pytest.raises(RuntimeError, match=r"Missing expected milestone files: \{1\}"):
                await agent.execute(_exec_state(tmp_path))
        assert _wrote(caplog) == []

    async def test_a_failed_append_logs_no_wrote_line(self, agent, tmp_path, caplog):
        _wire(agent, plan="1. **A**: a\n")
        agent._append_carries = MagicMock(side_effect=OSError("disk"))
        with caplog.at_level(logging.INFO):
            with pytest.raises(OSError):
                await agent.execute(_exec_state(tmp_path))
        assert _wrote(caplog) == []

    async def test_a_clean_run_logs_the_wrote_line_after_the_sweeps(
        self, agent, tmp_path, caplog
    ):
        _seed(tmp_path, 1)
        _wire(agent, plan=_PLAN3)
        order = []
        for name in ("_append_carries", "_warn_dropped_must_carries", "_warn_absence_prescriptions"):
            real = getattr(agent, name)

            def spy(*args, _real=real, _name=name):
                order.append(_name)
                return _real(*args)

            setattr(agent, name, spy)
        with caplog.at_level(logging.INFO):
            await agent.execute(_exec_state(tmp_path))
        assert order == [
            "_append_carries",
            "_warn_dropped_must_carries",
            "_warn_absence_prescriptions",
        ]
        assert _wrote(caplog) == ["LSE wrote 3 milestone file(s) starting at MILESTONE_2.md."]
