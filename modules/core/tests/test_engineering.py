import ast
import asyncio
import inspect
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import app.core.agents.engineering as engineering
from app.core.agents.engineering import (
    LSEAgent,
    _extract_golden_path,
    _load_lse_persona,
    _normalize_section_id,
    _parse_plan,
)

PERSONA_TEXT = "# LSE persona\nbody"


@pytest.fixture
def blueprints(tmp_path, monkeypatch):
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text(PERSONA_TEXT, encoding="utf-8")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def factory():
    with patch.object(engineering.llm_factory, "create_llm_client") as create, patch.object(
        engineering, "get_default_gemini_model", return_value="gemini-test"
    ):
        yield create


@pytest.fixture
def agent(blueprints, factory):
    return LSEAgent()


class TestConstruction:
    def test_factory_called_once_with_exactly_three_kwargs(self, blueprints, factory):
        agent = LSEAgent()
        factory.assert_called_once_with(
            provider="google", model="gemini-test", max_output_tokens=65536
        )
        assert agent._model == "gemini-test"
        assert agent._llm is factory.return_value

    def test_llm_config_not_threaded_into_factory(self, blueprints, factory):
        LSEAgent(llm_config={"temperature": 0.1})
        assert set(factory.call_args.kwargs) == {"provider", "model", "max_output_tokens"}

    def test_persona_loaded_into_self_persona(self, agent):
        assert agent._persona == PERSONA_TEXT
        assert not hasattr(agent, "_persona_path")

    def test_missing_persona_raises_naming_path(self, tmp_path, monkeypatch, factory):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
        expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"
        with pytest.raises(RuntimeError) as exc:
            LSEAgent()
        assert str(exc.value).startswith(f"LSE persona file not found: {expected}")

    def test_persona_uses_resolve_blueprints_dir_override(self, tmp_path, monkeypatch):
        other = tmp_path / "other"
        (other / "personas").mkdir(parents=True)
        (other / "personas" / "LEAD_SYSTEMS_ENGINEER.md").write_text("other", encoding="utf-8")
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(other))
        assert _load_lse_persona() == "other"


def test_load_lse_persona_has_exactly_one_return_and_one_raise():
    tree = ast.parse(inspect.getsource(_load_lse_persona))
    nodes = list(ast.walk(tree))
    assert sum(isinstance(n, ast.Return) for n in nodes) == 1
    assert sum(isinstance(n, ast.Raise) for n in nodes) == 1


def _is_placeholder(fn) -> bool:
    body = list(fn.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body:
        return True
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    ):
        return True
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
    return False


def test_no_placeholder_function_bodies():
    tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
    functions = [
        n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    assert functions
    assert [f.name for f in functions if _is_placeholder(f)] == []


def test_placeholder_detector_can_fail():
    tree = ast.parse("def a():\n    pass\ndef b():\n    ...\ndef c():\n    raise NotImplementedError\n")
    assert all(_is_placeholder(f) for f in tree.body)
    ok = ast.parse("def d():\n    return 1\n").body[0]
    assert not _is_placeholder(ok)


def test_module_logger_is_name_derived():
    assert engineering.logger is logging.getLogger("app.core.agents.engineering")


class TestSharedHelpers:
    def test_directive_path(self, agent):
        state = {"metadata": {"directive_path": "some/dir/test.md"}}
        assert agent._directive_path(state) == Path("some/dir/test.md")

    def test_sidecar(self, agent):
        assert agent._sidecar(Path("dir/test.md"), ".golden.md") == Path("dir/test.golden.md")

    def test_normalize_section_id(self):
        assert _normalize_section_id(" § 4.7.1 ") == "4.7.1"
        assert _normalize_section_id("§4.7.1") == _normalize_section_id("4.7.1")


class TestGeneratePlan:
    async def test_logs_planning_mode_at_info(self, agent, caplog):
        calls = []
        agent._llm = MagicMock()

        async def generate(system, prompt):
            calls.append(
                [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
            )
            return MagicMock(text="plan")

        agent._llm.generate = generate
        with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
            await agent._generate_plan({"directive": "D"})
        assert calls == [["Generating milestone plan in planning mode."]]
        record = next(
            r for r in caplog.records if r.getMessage() == "Generating milestone plan in planning mode."
        )
        assert record.name == "app.core.agents.engineering"
        assert record.levelno == logging.INFO

    async def test_prompt_assembly_three_sections_in_order(self, agent):
        agent._llm = MagicMock()
        agent._llm.generate = AsyncMock(return_value=MagicMock(text="the plan"))
        result = await agent._generate_plan({"directive": "DIRECTIVE BODY"})
        assert result == "the plan"
        system, human = agent._llm.generate.call_args.args
        assert system == PERSONA_TEXT
        i1 = human.index("# Directive Content")
        i2 = human.index("# Supplementary Context")
        i3 = human.index("# Output Instructions")
        assert i1 < i2 < i3
        assert "DIRECTIVE BODY" in human[i1:i2]
        assert engineering._PLANNING_FORMAT_OVERRIDE in human[i2:i3]
        assert "List each milestone as: N. **MN - Title**: Brief description of scope." in human[i3:]
        assert human.count("\n# ") + human.startswith("# ") == 3


class TestExtractGoldenPath:
    def test_missing_wisdom(self):
        assert _extract_golden_path("# D\n### Golden Path\nbody\n") is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Next\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_immediate_heading_boundary(self):
        assert _extract_golden_path("## Distilled Wisdom\n### Golden Path\n### Pitfalls\nx\n") is None

    def test_h1_boundary(self):
        assert _extract_golden_path("## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n") == "body"

    def test_extracts_body_and_stops_at_next_h2(self):
        text = "## Distilled Wisdom\n### Golden Path\nstep 1\nstep 2\n\n## Other\n### Golden Path\nwrong\n"
        assert _extract_golden_path(text) == "step 1\nstep 2"

    def test_prefix_heading_forms_match(self):
        text = "## Distilled Wisdom (v2)\n### Golden Path: notes\nbody\n### Pitfalls\nx\n"
        assert _extract_golden_path(text) == "body"

    def test_golden_path_outside_wisdom_ignored(self):
        text = "### Golden Path\nbody\n## Distilled Wisdom\nnothing here\n"
        assert _extract_golden_path(text) is None


class TestParsePlan:
    def test_standard_bold_format(self):
        assert _parse_plan("12. **M12 - Derive: Sidecars and routing.**") == [
            (12, "M12 - Derive", "Sidecars and routing.")
        ]

    def test_em_dash(self):
        assert _parse_plan("1. Title — Scope") == [(1, "Title", "Scope")]

    def test_en_dash(self):
        assert _parse_plan("1. Title – Scope") == [(1, "Title", "Scope")]

    def test_first_separator_only(self):
        assert _parse_plan("1. A: b: c — d") == [(1, "A", "b: c — d")]

    def test_bare_hyphen_is_not_a_separator(self):
        assert _parse_plan("1. M1 - Title") == [(1, "M1 - Title", "")]

    def test_no_separator(self):
        assert _parse_plan("3. Just a title") == [(3, "Just a title", "")]

    def test_indented_lines_skipped(self):
        plan = "1. **M1 - A**: scope\n   1. Nested step\n\t2. Tab nested\n2. **M2 - B**: scope b"
        assert _parse_plan(plan) == [(1, "M1 - A", "scope"), (2, "M2 - B", "scope b")]

    def test_indented_numbered_line_alone_is_skipped(self):
        assert _parse_plan("   1. Nested step") == []

    def test_list_markers_stripped(self):
        assert _parse_plan("- 1. Title: Scope") == [(1, "Title", "Scope")]
        assert _parse_plan("* 1. Title: Scope") == [(1, "Title", "Scope")]

    def test_double_marker_not_stripped(self):
        assert _parse_plan("- - 1. Title: Scope") == []

    def test_bold_stripped_before_split(self):
        assert _parse_plan("2. **M2 - T**: S") == [(2, "M2 - T", "S")]

    def test_no_match_returns_empty(self):
        assert _parse_plan("prose only\n\nnothing numbered") == []


# ---------------------------------------------------------------------------
# Milestone 11: _render_milestone_prompt, _PROMPT_CONTRACT, _strip_produces_tags
# ---------------------------------------------------------------------------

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
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)
HEADERS = [
    "## VERBATIM FIDELITY (CRITICAL)",
    "## AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
    "## BINARY PROHIBITION SURFACES (CRITICAL)",
    "## ENUMERATION-ARITY PRESERVATION (CRITICAL)",
]
ARITY_SURFACES = [
    ("Acceptance-criteria lists (§7.1)", "do NOT rewrite them into new per-milestone criteria"),
    ("Numbered case-ladders", "do NOT merge branches whose outcomes coincide"),
    ("Test-coverage enumerations", "do NOT compress it to a sentence"),
    ("Tables and file inventories", "reproduce EVERY ROW, even when only VERIFYING the listed items"),
]

_TAG = "@" "produces:"


class TestPromptContract:
    def test_prompt_contract_equals_literal(self):
        assert engineering._PROMPT_CONTRACT == EXPECTED_PROMPT_CONTRACT

    def test_precedence_rule_equals_literal(self):
        assert engineering._PRECEDENCE_RULE == EXPECTED_PRECEDENCE_RULE

    @pytest.mark.parametrize("surface,second_half", ARITY_SURFACES)
    def test_arity_surface_line_carries_second_half(self, surface, second_half):
        lines = [
            ln
            for ln in engineering._PROMPT_CONTRACT.splitlines()
            if ln.startswith("- ") and surface in ln
        ]
        assert len(lines) == 1
        assert second_half in lines[0]

    def test_contract_ac_headers_and_bodies_in_constructed_content(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "plan", "excerpt")
        for header in HEADERS:
            assert header in content
        for body in ("exception class names", "amendment provenance", "rejected alternative"):
            assert body in content
        for surface, second_half in ARITY_SURFACES:
            assert surface in content
            assert second_half in content
        assert content.endswith(engineering._PROMPT_CONTRACT)


class TestRenderMilestonePrompt:
    def test_persona_returned_without_disk_read(self, agent, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("disk read during render")

        monkeypatch.setattr(Path, "read_text", boom)
        monkeypatch.setattr(Path, "open", boom)
        system, _ = agent._render_milestone_prompt(1, "T", "D", "plan")
        assert system == PERSONA_TEXT
        assert system is agent._persona

    def test_literal_equivalence_with_excerpt(self, agent):
        _, content = agent._render_milestone_prompt(
            3, "Title", "Desc", "PLAN BODY", "EXCERPT BODY"
        )
        expected = (
            "# Directive Content\n\n"
            "PLAN BODY\n\n"
            "# Supplementary Context\n\n"
            "Milestone Number: 3\n"
            "Milestone Title: Title\n"
            "Milestone Description: Desc\n"
            "\n## Contract\n\n"
            "In-scope Contract Excerpt — the authoritative source for every "
            "prescription below:\n\n"
            "```markdown\n"
            "EXCERPT BODY\n"
            "```\n\n"
            + EXPECTED_PRECEDENCE_RULE
            + "\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (Title).\n\n"
            + EXPECTED_PROMPT_CONTRACT
        )
        assert content == expected

    def test_literal_equivalence_without_excerpt(self, agent):
        _, content = agent._render_milestone_prompt(3, "Title", "Desc", "PLAN BODY")
        expected = (
            "# Directive Content\n\n"
            "PLAN BODY\n\n"
            "# Supplementary Context\n\n"
            "Milestone Number: 3\n"
            "Milestone Title: Title\n"
            "Milestone Description: Desc\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (Title).\n\n"
            + EXPECTED_PROMPT_CONTRACT
        )
        assert content == expected
        for absent in ("## Contract", "In-scope Contract Excerpt", "```", "Precedence Rule"):
            assert absent not in content

    def test_precedence_rule_only_when_excerpt_nonempty(self, agent):
        _, with_ex = agent._render_milestone_prompt(1, "T", "D", "p", "x")
        _, without = agent._render_milestone_prompt(1, "T", "D", "p", "")
        assert EXPECTED_PRECEDENCE_RULE in with_ex
        assert EXPECTED_PRECEDENCE_RULE not in without

    def test_plan_slice_holds_exactly_one_header_occurrence(self, agent):
        header = "## VERBATIM FIDELITY (CRITICAL)"
        _, content = agent._render_milestone_prompt(
            1, "T", "D", f"intro\n{header}\nbody", "excerpt"
        )
        plan_slice = content[: content.index("# Supplementary Context")]
        assert plan_slice.count(header) == 1
        assert content.count(header) == 2

    def test_produces_stripped_from_both_inputs_incident_kept(self, agent):
        plan = f"Do X `{_TAG} SD-01/a.b` now (@incident: cde-1 note)\nkeep"
        excerpt = f"Rule Y {_TAG} SD-02/c[1] stays\n@incident: cde-2"
        _, content = agent._render_milestone_prompt(1, "T", "D", plan, excerpt)
        assert "@" "produces" not in content
        assert "@incident: cde-1 note" in content
        assert "@incident: cde-2" in content
        assert "Do X now" in content
        assert "Rule Y stays" in content

    def test_section_order_and_h1_count(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "plan", "x")
        i1 = content.index("# Directive Content")
        i2 = content.index("# Supplementary Context")
        i3 = content.index("# Output Instructions")
        assert i1 < i2 < i3


class TestStripProducesTags:
    def test_untouched_without_tag(self):
        text = "plain\n\n\n  text  \n"
        assert engineering._strip_produces_tags(text) is text

    def test_single_line_tag_and_incident_survive(self):
        text = f"Use foo() {_TAG} SD-03/x[1] here @incident: cde-9 why\n"
        out = engineering._strip_produces_tags(text)
        assert "@" "produces" not in out
        assert "@incident: cde-9 why" in out
        assert out == "Use foo() here @incident: cde-9 why\n"

    def test_wrapped_tag_removed_with_identifier(self):
        text = f"Prescription text.\n{_TAG}\nSD-04/ident.py\nNext prose\n"
        out = engineering._strip_produces_tags(text)
        assert "@" "produces" not in out
        assert "SD-04/ident.py" not in out
        assert "Prescription text." in out
        assert "Next prose" in out

    def test_wrapped_tag_with_trailing_text_leaves_no_blank_line(self):
        text = f"head {_TAG}\nSD-04/ident.py tail\nnext\n"
        assert engineering._strip_produces_tags(text) == "head\ntail\nnext\n"

    def test_closing_backtick_colon_is_not_a_wrapped_tag(self):
        text = f"The tag is `{_TAG}`\nfollowing prose line\n"
        assert engineering._strip_produces_tags(text) == text

    def test_a_wrapped_tag_on_its_own_line_leaves_two_blank_lines(self):
        text = f"before\n{_TAG}\nSD-01/a\nafter\n"
        assert engineering._strip_produces_tags(text) == "before\n\n\nafter\n"

    def test_orphan_list_marker_survives_wrapped_tag(self):
        text = f"- {_TAG}\nSD-03/x.y\nnext\n"
        assert engineering._strip_produces_tags(text) == "-\n\nnext\n"

    def test_orphan_bullets_dropped_for_dash_and_numbered(self):
        text = f"keep\n- {_TAG} SD-01/a\n1. {_TAG} SD-02/b\nend"
        assert engineering._strip_produces_tags(text) == "keep\nend"

    def test_code_fence_whitespace_untouched(self):
        text = f"```\n    indented  line\n```\nrule {_TAG} SD-1/a\n"
        out = engineering._strip_produces_tags(text)
        assert out == "```\n    indented  line\n```\nrule\n"

    def test_pattern_invariant(self):
        assert engineering._PRODUCES_TAG_RE.pattern == r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"
        assert engineering._PRODUCES_TAG_RE.sub("", f"x {_TAG} SD-03/x[1] y") == "x y"
        assert engineering._WRAPPED_PRODUCES_TAG_RE.pattern == (
            r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
        )


_LOGGER_NAME = "app.core.agents.engineering"
_WISDOM_DIRECTIVE = (
    "# Title\n\n## Distilled Wisdom (notes)\n\n### Golden Path\n\n1. **M1 - A**: scope\n\n"
    "## Other\ntext\n"
)


def _state(directive_path, content="# Directive\nbody\n"):
    return {"directive": content, "metadata": {"directive_path": str(directive_path)}}


def _info(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]


class TestDeriveStage65Sidecars:
    async def test_d3_sd_class_without_golden_raises(self, agent, tmp_path):
        path = tmp_path / "SD_03_thing.md"
        agent._generate_plan = AsyncMock(return_value="plan")
        with pytest.raises(RuntimeError) as exc:
            await agent._derive_stage65_sidecars(_state(path, _WISDOM_DIRECTIVE))
        assert "SD_03_thing.golden.md" in str(exc.value)
        assert "Phoenix Architect close packet" in str(exc.value)
        agent._generate_plan.assert_not_called()

    async def test_d3_holds_with_stray_frozen_sidecar(self, agent, tmp_path):
        path = tmp_path / "SD_03_thing.md"
        (tmp_path / "SD_03_thing.frozen.md").write_text("frozen", encoding="utf-8")
        with pytest.raises(RuntimeError, match="Phoenix Architect close packet"):
            await agent._derive_stage65_sidecars(_state(path))

    async def test_sd_class_with_golden_routes_tier3(self, agent, tmp_path):
        path = tmp_path / "SD_03_thing.md"
        (tmp_path / "SD_03_thing.golden.md").write_text("G", encoding="utf-8")
        assert await agent._derive_stage65_sidecars(_state(path)) == ("", "G", "G")

    async def test_non_sd_hyphenated_falls_to_tier5(self, agent, tmp_path):
        agent._generate_plan = AsyncMock(return_value="the plan")
        path = tmp_path / "SD-DOCS_example.md"
        result = await agent._derive_stage65_sidecars(_state(path))
        assert result == ("", "", "the plan")
        agent._generate_plan.assert_awaited_once()

    async def test_non_sd_falls_to_tier4_with_wisdom(self, agent, tmp_path):
        agent._generate_plan = AsyncMock(return_value="the plan")
        path = tmp_path / "CUSTOM_01.md"
        contract, golden, plan = await agent._derive_stage65_sidecars(
            _state(path, _WISDOM_DIRECTIVE)
        )
        assert (contract, golden) == ("", "")
        assert plan == "1. **M1 - A**: scope"
        agent._generate_plan.assert_not_called()

    async def test_tier4_empty_golden_body_continues_to_tier5(self, agent, tmp_path):
        agent._generate_plan = AsyncMock(return_value="the plan")
        content = "## Distilled Wisdom\n\n### Golden Path\n\n## Next\nx\n"
        result = await agent._derive_stage65_sidecars(_state(tmp_path / "CUSTOM_01.md", content))
        assert result == ("", "", "the plan")

    async def test_content_shape_directive_never_used_as_path(self, agent, tmp_path):
        path = tmp_path / "CUSTOM_01.md"
        content = "multi\nline\nmarkdown " + "x" * 5000
        agent._generate_plan = AsyncMock(return_value="p")
        assert await agent._derive_stage65_sidecars(_state(path, content)) == ("", "", "p")

    async def test_directive_as_path_string_still_works(self, agent, tmp_path):
        path = tmp_path / "CUSTOM_01.md"
        agent._generate_plan = AsyncMock(return_value="p")
        state = {"directive": str(path), "metadata": {"directive_path": str(path)}}
        assert await agent._derive_stage65_sidecars(state) == ("", "", "p")

    async def test_missing_directive_key_raises_key_error_first(self, agent, tmp_path):
        (tmp_path / "SD_03_x.contract.md").write_text("C", encoding="utf-8")
        state = {"metadata": {"directive_path": str(tmp_path / "SD_03_x.md")}}
        with pytest.raises(KeyError, match="directive"):
            await agent._derive_stage65_sidecars(state)

    async def test_missing_metadata_key_raises_value_error(self, agent):
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars({"directive": "D"})

    async def test_an_absent_directive_path_raises_before_any_tier(self, agent):
        agent._generate_plan = AsyncMock(return_value="p")
        for state in (
            {"directive": _WISDOM_DIRECTIVE, "metadata": {}},
            {"directive": _WISDOM_DIRECTIVE, "metadata": {"directive_path": ""}},
        ):
            with pytest.raises(ValueError):
                await agent._derive_stage65_sidecars(state)
        agent._generate_plan.assert_not_called()

    async def test_contract_returned_on_tier5(self, agent, tmp_path):
        (tmp_path / "CUSTOM_01.contract.md").write_text("contract é", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="plan")
        result = await agent._derive_stage65_sidecars(_state(tmp_path / "CUSTOM_01.md"))
        assert result == ("contract é", "", "plan")

    async def test_tier3_return_shape(self, agent, tmp_path):
        (tmp_path / "CUSTOM_01.contract.md").write_text("C", encoding="utf-8")
        (tmp_path / "CUSTOM_01.golden.md").write_text("G é", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="plan")
        result = await agent._derive_stage65_sidecars(
            _state(tmp_path / "CUSTOM_01.md", _WISDOM_DIRECTIVE)
        )
        assert result == ("C", "G é", "G é")
        agent._generate_plan.assert_not_called()

    async def test_tier4_return_shape_with_contract(self, agent, tmp_path):
        (tmp_path / "CUSTOM_01.contract.md").write_text("C", encoding="utf-8")
        result = await agent._derive_stage65_sidecars(
            _state(tmp_path / "CUSTOM_01.md", _WISDOM_DIRECTIVE)
        )
        assert result == ("C", "", "1. **M1 - A**: scope")

    async def test_tier3_log_line_equality(self, agent, tmp_path, caplog):
        golden = tmp_path / "CUSTOM_01.golden.md"
        golden.write_text("G", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            await agent._derive_stage65_sidecars(_state(tmp_path / "CUSTOM_01.md"))
        assert _info(caplog) == [f"Stage 6.5 Tier 3: routing on golden path sidecar {golden}."]
        assert caplog.records[0].name == _LOGGER_NAME

    async def test_tier4_log_line_equality(self, agent, tmp_path, caplog):
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            await agent._derive_stage65_sidecars(
                _state(tmp_path / "CUSTOM_01.md", _WISDOM_DIRECTIVE)
            )
        assert _info(caplog) == [
            "Stage 6.5 Tier 4: routing on the embedded Golden Path in CUSTOM_01.md."
        ]

    async def test_tier5_log_line_equality(self, agent, tmp_path, caplog):
        agent._generate_plan = AsyncMock(return_value="plan")
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            await agent._derive_stage65_sidecars(_state(tmp_path / "CUSTOM_01.md"))
        assert _info(caplog) == [
            "Stage 6.5 Tier 5: no golden path for CUSTOM_01.md; generating a plan."
        ]

    async def test_contract_log_line_present_with_contract(self, agent, tmp_path, caplog):
        contract = tmp_path / "CUSTOM_01.contract.md"
        contract.write_text("C", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="plan")
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            await agent._derive_stage65_sidecars(_state(tmp_path / "CUSTOM_01.md"))
        assert _info(caplog)[0] == f"Stage 6.5: loaded contract sidecar {contract}."

    async def test_contract_log_line_absent_without_contract(self, agent, tmp_path, caplog):
        agent._generate_plan = AsyncMock(return_value="plan")
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            await agent._derive_stage65_sidecars(_state(tmp_path / "CUSTOM_01.md"))
        assert not any("loaded contract sidecar" in m for m in _info(caplog))

    def test_sd_class_regex_literal(self):
        assert engineering._SD_CLASS_RE.pattern == r"^SD_\d+"
        assert engineering._SD_CLASS_RE.match("SD_03_x")
        assert engineering._SD_CLASS_RE.match("SD-DOCS_x") is None
        assert engineering._SD_CLASS_RE.match("SD_x") is None


# --------------------------------------------------------------------------- #
# _compute_scope_map (M13)
# --------------------------------------------------------------------------- #

_SCOPE_LOGGER = "app.core.agents.engineering"
_NO_MAP_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one — add coverage maps to the golden path to enable scoping."
)


def _golden(payload: str, globals_line: str = "**Global sections:** §1") -> str:
    return f"{globals_line}\n\n1. **M1 - A (Covers Contract {payload}).**\n"


def _scope(agent, payload: str, globals_line: str = "**Global sections:** §1"):
    return agent._compute_scope_map([], "contract", _golden(payload, globals_line))[1]


class TestComputeScopeMap:
    def test_globals_plus_separator_leads_every_list(self, agent):
        golden = (
            "**Global sections:** §1 + §2\n\n"
            "1. **M1 - A (Covers Contract §4.1).**\n"
            "2. **M2 - B (Covers Contract §5.1).**\n"
        )
        result = agent._compute_scope_map([], "contract", golden)
        assert result == {1: ["1", "2", "4.1"], 2: ["1", "2", "5.1"]}

    def test_coverage_map_plus_and_comma_separators(self, agent):
        assert _scope(agent, "§4.8.1 + §4.8.2, §4.10") == ["1", "4.8.1", "4.8.2", "4.10"]

    def test_plus_joins_plain_id_and_dash_range(self, agent):
        assert _scope(agent, "§4.6 + §4.7.1-4.7.3") == ["1", "4.6", "4.7.1", "4.7.2", "4.7.3"]

    def test_ranged_globals_header_leads_every_list(self, agent):
        golden = (
            "**Global sections:** §1-§3 + §6\n\n"
            "1. **M1 - A (Covers Contract §4.1).**\n"
            "2. **M2 - B (Covers Contract §5.1).**\n"
        )
        result = agent._compute_scope_map([], "contract", golden)
        assert result == {1: ["1", "2", "3", "6", "4.1"], 2: ["1", "2", "3", "6", "5.1"]}

    def test_range_expansion(self, agent):
        g = "**Global sections:** §9"
        assert _scope(agent, "§1-§3", g) == ["9", "1", "2", "3"]
        assert _scope(agent, "§4.7.1-3", g) == ["9", "4.7.1", "4.7.2", "4.7.3"]
        assert _scope(agent, "§4.7.1-4.7.3", g) == ["9", "4.7.1", "4.7.2", "4.7.3"]

    def test_en_dash_separator(self, agent):
        g = "**Global sections:** §9"
        assert _scope(agent, "§4.7.1–4.7.3", g) == ["9", "4.7.1", "4.7.2", "4.7.3"]
        assert _scope(agent, "§4–6", g) == ["9", "4", "5", "6"]

    def test_em_dash_separator(self, agent):
        g = "**Global sections:** §9"
        assert _scope(agent, "§4.7.1—4.7.3", g) == ["9", "4.7.1", "4.7.2", "4.7.3"]

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(self, agent):
        got = _scope(agent, "§7, §2, §5, §7", "**Global sections:** §5 + §3")
        assert got == ["5", "3", "7", "2"]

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
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(self, agent, payload, expected):
        assert _scope(agent, payload, "**Global sections:** §9") == ["9"] + expected

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(self, agent):
        golden = (
            "**Global sections:** §1\n\n"
            "1. **M1 - A (Covers Contract §4.1 +\n"
            "   §4.2).**\n"
        )
        assert engineering._COVERAGE_MAP_RE.search(golden) is not None
        assert agent._compute_scope_map([], "contract", golden) == {}

    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(self, agent, caplog, contract):
        with caplog.at_level(logging.DEBUG, logger=_SCOPE_LOGGER):
            assert agent._compute_scope_map([(1, "a", "")], contract, _golden("§4")) == {}
        assert caplog.records == []

    def test_no_coverage_maps_falls_back_with_verbatim_warning(self, agent, caplog):
        with caplog.at_level(logging.DEBUG, logger=_SCOPE_LOGGER):
            assert agent._compute_scope_map([], "contract", "1. **M1 - A**\n") == {}
        assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
            (logging.WARNING, _NO_MAP_WARNING)
        ]

    def test_payloadless_marker_is_not_a_map(self, agent, caplog):
        with caplog.at_level(logging.WARNING, logger=_SCOPE_LOGGER):
            assert agent._compute_scope_map([], "contract", "1. **M1 (Covers Contract )**\n") == {}
        assert [r.getMessage() for r in caplog.records] == [_NO_MAP_WARNING]

    def test_logs_uncovered_plan_ordinals_in_plan_order(self, agent, caplog):
        golden = "**Global sections:** §1\n\n1. **M1 (Covers Contract §4)**\n2. **M2**\n3. **M3**\n"
        plan = [(3, "c", ""), (1, "a", ""), (2, "b", "")]
        with caplog.at_level(logging.DEBUG, logger=_SCOPE_LOGGER):
            result = agent._compute_scope_map(plan, "contract", golden)
        assert list(result) == [1]
        debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
        assert debug == [
            "Stage 6.5: plan entries [3, 2] carry no coverage map and are generated "
            "from plan context alone."
        ]

    def test_fully_covered_plan_logs_no_uncovered_record(self, agent, caplog):
        with caplog.at_level(logging.DEBUG, logger=_SCOPE_LOGGER):
            agent._compute_scope_map([(1, "a", "")], "contract", _golden("§4"))
        assert not any("carry no coverage map" in r.getMessage() for r in caplog.records)

    def test_logs_scope_map_summary(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=_SCOPE_LOGGER):
            agent._compute_scope_map([], "contract", _golden("§4", "**Global sections:** §1 + §2"))
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.INFO] == [
            "Stage 6.5: computed a scope map for 1 milestone(s) over 2 global section(s)."
        ]

    def test_a_present_but_empty_coverage_map_gets_the_globals_only_list(self, agent):
        assert agent._compute_scope_map([], "c", _golden("see note")) == {1: ["1"]}

    def test_bullet_without_marker_is_omitted(self, agent):
        golden = "**Global sections:** §1\n\n1. **M1 (Covers Contract §4)**\n2. **M2**\n"
        assert agent._compute_scope_map([], "c", golden) == {1: ["1", "4"]}

    def test_unowned_map_before_first_bullet(self, agent):
        unowned = "**Global sections:** §1\n(Covers Contract §4)\n1. **M1**\n"
        assert agent._compute_scope_map([], "c", unowned) == {}
        with pytest.raises(RuntimeError):
            agent._compute_scope_map([], "c", "(Covers Contract §4)\n1. **M1**\n")

    def test_missing_global_sections_header_raises_runtime_error(self, agent):
        with pytest.raises(RuntimeError, match="Global sections"):
            agent._compute_scope_map([], "c", "1. **M1 (Covers Contract §4)**\n")

    def test_empty_part_in_range_token_preserved(self, agent):
        assert _scope(agent, "§4.1–§") == ["1", "4.1", ""]

    def test_plan_entries_tolerant_read(self, agent):
        expected = {1: ["1", "4"]}
        golden = _golden("§4")
        assert agent._compute_scope_map(None, "c", golden) == expected
        junk = [None, 5, ("x", "y", ""), (), [1], ("2", "b", "")]
        assert agent._compute_scope_map(junk, "c", golden) == expected

    def test_per_milestone_scope_isolation_and_sticky_ordinal(self, agent):
        golden = (
            "**Global sections:** §1\n\n"
            "1. **M1 - A**\n"
            "   continuation (Covers Contract §4.1)\n"
            "Some unindented prose\n"
            "   more (Covers Contract §4.2)\n"
            "2. **M2 - B (Covers Contract §5.1)**\n"
        )
        result = agent._compute_scope_map([], "c", golden)
        assert result == {1: ["1", "4.1", "4.2"], 2: ["1", "5.1"]}

    def test_first_global_header_wins(self, agent):
        golden = (
            "**Global sections:** §1\n**Global sections:** §8\n"
            "1. **M1 (Covers Contract §4)**\n"
        )
        assert agent._compute_scope_map([], "c", golden) == {1: ["1", "4"]}


EIGHT_HEADINGS = (
    "## 1 One\none body\n"
    "## 2 Two\ntwo body\n"
    "## 3 Three\nthree body\n"
    "## 4 Four\nfour body\n"
    "### 4.1 Four-one\nfour-one body\n"
    "### 4.2 Four-two\nfour-two body\n"
    "## 5 Five\nfive body\n"
    "## 6 Six\nsix body\n"
)


def _slice(agent, scope_map, text):
    return agent._slice_to_excerpts(scope_map, text)


class TestMaskCode:
    def test_fenced_heading_masked_and_outer_kept(self):
        text = "## 1 A\n```\n## 2 B\n```\n"
        masked = engineering._mask_code(text)
        assert "## 1 A" in masked
        assert "## 2 B" not in masked
        assert len(masked) == len(text)

    def test_unterminated_fence_masks_to_end(self):
        text = "## 1 A\n```\n## 2 B\nmore\n"
        masked = engineering._mask_code(text)
        assert masked == "## 1 A\n   \n      \n    \n"

    def test_tilde_is_not_a_fence(self):
        text = "~~~\n## 2 B\n~~~\n"
        assert engineering._mask_code(text) == text

    def test_inline_code_masked_preserving_offsets(self):
        text = "a `code` b\n## 1 `x` y\n"
        masked = engineering._mask_code(text)
        assert masked == "a        b\n## 1     y\n"
        assert len(masked) == len(text)
        assert [i for i, c in enumerate(text) if c == "\n"] == [
            i for i, c in enumerate(masked) if c == "\n"
        ]


class TestSliceToExcerpts:
    def test_heading_regex_literal_and_flag(self):
        import re

        assert (
            engineering._CONTRACT_HEADING_RE.pattern
            == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
        )
        assert engineering._CONTRACT_HEADING_RE.flags & re.MULTILINE

    def test_fenced_heading_is_not_a_heading(self, agent):
        text = "## 1 A\na\n```\n## 2 B\n```\n## 3 C\nc\n"
        assert _slice(agent, {1: ["1"]}, text) == {1: "## 1 A\na\n```\n## 2 B\n```"}
        with pytest.raises(RuntimeError):
            _slice(agent, {1: ["2"]}, text)

    def test_an_unnumbered_heading_is_not_a_span_boundary(self, agent):
        text = "## 1 A\na\n## Appendix\nappendix body\n## 2 B\nb\n"
        assert _slice(agent, {1: ["1"]}, text) == {1: "## 1 A\na\n## Appendix\nappendix body"}

    def test_same_level_child_ends_span(self, agent):
        text = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"
        assert _slice(agent, {1: ["4.3.4"]}, text) == {1: "#### 4.3.4 A\na"}

    def test_deeper_child_stays_in_span(self, agent):
        text = "## 4 A\na\n### 4.1 B\nb\n## 5 C\nc\n"
        assert _slice(agent, {1: ["4"]}, text) == {1: "## 4 A\na\n### 4.1 B\nb"}

    def test_ancestor_intro_included_without_unlisted_siblings(self, agent):
        text = (
            "## 4 Four\nfour intro\n"
            "### 4.1 Sibling of 4.3\nsibling body\n"
            "### 4.3 Four-three\nfour-three intro\n"
            "#### 4.3.1 Sibling of 4.3.4\nsibling body 2\n"
            "#### 4.3.4 Four-three-four\n"
            "### Notes\nnotes body line\n"
            "#### 4.3.4.1 Leaf sibling\nleaf sibling body\n"
            "#### 4.3.4.2 Leaf\nleaf body\n"
            "#### 4.3.4.3 Next leaf sibling\nnext body\n"
            "## 5 Five\nfive body\n"
        )
        expected = (
            "## 4 Four\nfour intro\n\n"
            "### 4.3 Four-three\nfour-three intro\n\n"
            "#### 4.3.4 Four-three-four\n### Notes\nnotes body line\n\n"
            "#### 4.3.4.2 Leaf\nleaf body"
        )
        assert _slice(agent, {1: ["4.3.4.2"]}, text) == {1: expected}

    def test_duplicate_headings_contribute_both_runs(self, agent):
        text = "## 1 First\nfirst body\n## 2 Mid\nmid body\n## 1 Again\nagain body\n"
        result = _slice(agent, {1: ["1"]}, text)[1]
        assert result == "## 1 First\nfirst body\n\n## 1 Again\nagain body"

    def test_missing_ancestor_headings_do_not_raise(self, agent):
        text = "## 4 Four\nfour intro\n#### 4.3.4.2 Leaf\nleaf body\n## 5 Five\nx\n"
        assert _slice(agent, {1: ["4.3.4.2"]}, text) == {
            # the §4 intro abuts the leaf heading, so the two spans merge into one chunk
            1: "## 4 Four\nfour intro\n#### 4.3.4.2 Leaf\nleaf body"
        }

    def test_overlapping_spans_merged_without_repeat(self, agent):
        text = "## 4 Four\nbody\n### 4.1 Sub\nsub body\n## 5 F\nf\n"
        result = _slice(agent, {1: ["4", "4.1"]}, text)[1]
        assert result == "## 4 Four\nbody\n### 4.1 Sub\nsub body"

    def test_section_sign_stripped_from_tokens(self, agent):
        assert _slice(agent, {1: ["§2"]}, EIGHT_HEADINGS)[1] == "## 2 Two\ntwo body"

    def test_an_empty_token_list_maps_to_empty_even_without_headings(self, agent):
        assert _slice(agent, {7: []}, "no headings here\n") == {7: ""}

    def test_empty_scope_map_returns_empty(self, agent):
        assert _slice(agent, {}, EIGHT_HEADINGS) == {}

    def test_an_empty_scope_map_still_logs_the_slice_count(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
            _slice(agent, {}, EIGHT_HEADINGS)
        assert (
            "Stage 6.5: sliced 0 scoped contract excerpt(s) from a 8-heading contract."
            in [r.getMessage() for r in caplog.records]
        )

    def test_logs_slice_summary(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
            _slice(agent, {1: ["1"], 2: ["2"], 3: []}, EIGHT_HEADINGS)
        assert (
            "Stage 6.5: sliced 3 scoped contract excerpt(s) from a 8-heading contract."
            in [r.getMessage() for r in caplog.records]
        )

    def test_distinct_heading_count_ignores_duplicates(self, agent, caplog):
        text = "## 1 A\na\n## 1 B\nb\n## 2 C\nc\n"
        with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
            _slice(agent, {}, text)
        assert "from a 2-heading contract." in caplog.text

    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", "§"]])
    def test_unresolvable_token_raises(self, agent, tokens):
        with pytest.raises(RuntimeError):
            _slice(agent, {1: tokens}, EIGHT_HEADINGS)

    def test_unresolvable_token_aborts_without_partial_return(self, agent):
        with pytest.raises(RuntimeError):
            _slice(agent, {1: ["1"], 2: ["4.99"]}, EIGHT_HEADINGS)

    def test_per_milestone_section_isolation(self, agent):
        text = "## 1 One\nMARK_ONE\n## 2 Two\nMARK_TWO\n"
        result = _slice(agent, {1: ["1"], 2: ["2"]}, text)
        assert "MARK_ONE" in result[1] and "MARK_TWO" not in result[1]
        assert "MARK_TWO" in result[2] and "MARK_ONE" not in result[2]


def _ms_dir(tmp_path):
    path = tmp_path / ".ai" / "milestones"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _entries(count=2):
    return [(90 + i, f"Title {i}", f"Scope {i}") for i in range(count)]


class TestLSEAgent_finalize_plan:
    def test_empty_plan_raises_before_creating_directory(self, agent, tmp_path):
        with pytest.raises(RuntimeError) as exc:
            agent._finalize_plan([], "plan text", tmp_path, "directive.md")
        assert str(exc.value).startswith(
            "Milestone plan parsing produced zero entries. Plan text may not match "
            "expected format. Raw plan text: "
        )
        assert str(exc.value).endswith("plan text")
        assert not (tmp_path / ".ai" / "milestones").exists()

    def test_empty_plan_message_truncates_plan_text_to_500(self, agent, tmp_path):
        with pytest.raises(RuntimeError) as exc:
            agent._finalize_plan([], "a" * 500 + "TAIL", tmp_path, "d.md")
        assert "TAIL" not in str(exc.value)
        assert str(exc.value).endswith("a" * 500)

    def test_renumbers_from_one_with_no_prior_milestones(self, agent, tmp_path):
        _ms_dir(tmp_path)
        entries = _entries()
        assert agent._finalize_plan(entries, "plan", tmp_path, "d.md") == 1
        assert [e[0] for e in entries] == [1, 2]

    def test_missing_milestones_dir_starts_at_one_and_is_created(self, agent, tmp_path):
        assert agent._finalize_plan(_entries(), "plan", tmp_path, "d.md") == 1
        assert (tmp_path / ".ai" / "milestones").is_dir()

    def test_gap_case_uses_max_plus_one(self, agent, tmp_path):
        ms = _ms_dir(tmp_path)
        for n in (1, 2, 4):
            (ms / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        entries = _entries()
        assert agent._finalize_plan(entries, "plan", tmp_path, "d.md") == 5
        assert [e[0] for e in entries] == [5, 6]

    def test_near_misses_are_ignored(self, agent, tmp_path):
        ms = _ms_dir(tmp_path)
        for name in ("MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3x.md", "MILESTONE_3.md.bak"):
            (ms / name).write_text("x", encoding="utf-8")
        assert agent._finalize_plan(_entries(), "plan", tmp_path, "d.md") == 2

    def test_near_miss_alone_does_not_move_window(self, agent, tmp_path):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_3x.md").write_text("x", encoding="utf-8")
        assert agent._finalize_plan(_entries(), "plan", tmp_path, "d.md") == 1

    def test_pre_existing_plan_index_is_ignored(self, agent, tmp_path):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_PLAN_SD_01_Foundation.md").write_text("old", encoding="utf-8")
        assert agent._finalize_plan(_entries(), "plan", tmp_path, "d.md") == 1

    def test_a_directory_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        (_ms_dir(tmp_path) / "MILESTONE_7.md").mkdir()
        assert agent._finalize_plan(_entries(), "plan", tmp_path, "d.md") == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        link = _ms_dir(tmp_path) / "MILESTONE_7.md"
        link.symlink_to(tmp_path / "does-not-exist")
        assert not link.exists()
        assert agent._finalize_plan(_entries(), "plan", tmp_path, "d.md") == 8

    def test_plan_file_named_by_directive_stem_with_original_text(self, agent, tmp_path):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_2.md").write_text("x", encoding="utf-8")
        plan_text = "1. **M1 - A**: scope\n2. **M2 - B**: scope\n"
        agent._finalize_plan(
            _entries(), plan_text, tmp_path, "path/to/SD_03a_Planning_Engine.md"
        )
        plan_file = ms / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        assert plan_file.read_text(encoding="utf-8") == plan_text
        assert sorted(p.name for p in ms.glob("MILESTONE_PLAN_*")) == [plan_file.name]

    def test_replan_overwrites_plan_file(self, agent, tmp_path):
        plan_file = _ms_dir(tmp_path) / "MILESTONE_PLAN_d.md"
        agent._finalize_plan(_entries(), "a much longer first plan text", tmp_path, "d.md")
        agent._finalize_plan(_entries(), "second", tmp_path, "d.md")
        assert plan_file.read_text(encoding="utf-8") == "second"

    def test_returns_bare_int_and_mutates_entries_in_place(self, agent, tmp_path):
        entries = [(99, "Title A", "Scope A"), [100, "Title B", "Scope B"]]
        same_list = entries
        result = agent._finalize_plan(entries, "plan", tmp_path, "d.md")
        assert type(result) is int
        assert entries is same_list
        assert entries[0] == (result, "Title A", "Scope A") and type(entries[0]) is tuple
        assert entries[1] == (result + 1, "Title B", "Scope B") and type(entries[1]) is tuple

    def test_is_synchronous(self):
        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)

    def test_logs_finalization_summary(self, agent, tmp_path, caplog):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_3.md").write_text("x", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
            agent._finalize_plan(_entries(2), "plan", tmp_path, "d.md")
        plan_file = ms / "MILESTONE_PLAN_d.md"
        assert (
            f"Finalized a 2-milestone plan renumbered from 4; wrote the plan to {plan_file}."
            in [r.getMessage() for r in caplog.records]
        )


GOOD_MILESTONE = (
    "### Milestone 3: X\n\n**Acceptance Criteria:**\n1. It works.\n\n"
    "**Verification:**\n* Run the tests.\n"
)
BUDGET_LITERAL = (
    "Milestone 14 generation exhausted the output budget (finish_reason=MAX_TOKENS): "
    "1000 output tokens = 800 reasoning + 200 content, against max_output_tokens=65536"
)


def _res(text=GOOD_MILESTONE, finish_reason="STOP", out=10, reasoning=0):
    return MagicMock(
        text=text, finish_reason=finish_reason, output_tokens=out, reasoning_tokens=reasoning
    )


def _gen(agent, *effects):
    agent._llm = MagicMock()
    agent._llm.generate = AsyncMock(side_effect=list(effects))
    return agent._llm.generate


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


class TestGenerateWithRetry:
    def test_no_retry_error_is_a_module_level_runtime_error(self):
        tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
        assert any(
            isinstance(n, ast.ClassDef) and n.name == "_NoRetryError" for n in tree.body
        )
        assert issubclass(engineering._NoRetryError, RuntimeError)
        assert engineering._NoRetryError.__qualname__ == "_NoRetryError"

    def test_constants(self):
        assert engineering._COMPLETE_LINE_ENDINGS == (
            ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|"
        )
        assert engineering._MILESTONE_GEN_ATTEMPTS == 3
        assert engineering._MILESTONE_TRUNCATION_REMEDY == (
            "re-roll; if it truncates again the section is over-capacity and must be split"
        )

    async def test_valid_response_returned_once(self, agent):
        gen = _gen(agent, _res("```markdown\n" + GOOD_MILESTONE + "```"))
        out = await agent._generate_with_retry(("sys", "human"), 3)
        assert out == GOOD_MILESTONE.strip()
        gen.assert_awaited_once_with("sys", "human")

    async def test_max_tokens_raises_no_retry_with_exact_literal_and_one_call(self, agent):
        gen = _gen(agent, _res(finish_reason="MAX_TOKENS", out=1000, reasoning=800))
        with pytest.raises(engineering._NoRetryError) as ei:
            await agent._generate_with_retry(("s", "h"), 14)
        assert str(ei.value) == BUDGET_LITERAL
        assert gen.call_count == 1

    async def test_length_finish_reason_lowercase_is_detected(self, agent):
        _gen(agent, _res(finish_reason="length", out=5, reasoning=2))
        with pytest.raises(engineering._NoRetryError, match=r"finish_reason=LENGTH\): 5 output"):
            await agent._generate_with_retry(("s", "h"), 1)

    async def test_zero_counts_reported_literally(self, agent):
        _gen(agent, _res(finish_reason="MAX_TOKENS", out=0, reasoning=0))
        with pytest.raises(
            engineering._NoRetryError, match="0 output tokens = 0 reasoning \\+ 0 content"
        ):
            await agent._generate_with_retry(("s", "h"), 1)

    def test_stop_does_not_trip_budget_detector(self, agent):
        agent._raise_if_output_budget_exhausted(1, _res(finish_reason="STOP", out=9, reasoning=9))

    async def test_max_tokens_with_incomplete_content_still_no_retry_single_call(self, agent):
        gen = _gen(agent, _res(text="cut off", finish_reason="MAX_TOKENS", out=3, reasoning=1))
        with pytest.raises(engineering._NoRetryError):
            await agent._generate_with_retry(("s", "h"), 2)
        assert gen.call_count == 1

    async def test_strip_runs_first_so_strip_failure_on_max_tokens_is_retried(self, agent):
        gen = _gen(
            agent,
            _res(text="BOOM", finish_reason="MAX_TOKENS", out=9, reasoning=1),
            _res(),
        )
        real = engineering.strip_markdown_fences

        def fake(text):
            if text == "BOOM":
                raise ValueError("bad fence")
            return real(text)

        with patch.object(engineering, "strip_markdown_fences", side_effect=fake):
            out = await agent._generate_with_retry(("s", "h"), 3)
        assert out == GOOD_MILESTONE
        assert gen.call_count == 2

    def test_missing_verification_exact_message(self, agent):
        text = "**Acceptance Criteria:**\n1. ok.\n"
        with pytest.raises(RuntimeError) as ei:
            agent._raise_if_milestone_incomplete(14, text)
        assert str(ei.value) == (
            "Milestone 14 generation is structurally incomplete (no 'Verification' section). "
            f"Remedy: {engineering._MILESTONE_TRUNCATION_REMEDY}."
        )

    def test_all_problem_labels_in_canonical_order(self, agent):
        with pytest.raises(RuntimeError) as ei:
            agent._raise_if_milestone_incomplete(7, "cut off")
        assert str(ei.value) == (
            "Milestone 7 generation is structurally incomplete (no 'Acceptance Criteria' section; "
            "no 'Verification' section; last line ends mid-line: 'cut off'; "
            "entire body is a single line (a container repr?)). "
            f"Remedy: {engineering._MILESTONE_TRUNCATION_REMEDY}."
        )

    def test_empty_and_whitespace_content_fire_last_line_condition(self, agent):
        for text in ("", "  \n\n "):
            with pytest.raises(RuntimeError, match=r"last line ends mid-line: ''"):
                agent._raise_if_milestone_incomplete(1, text)

    def test_case_sensitive_section_names(self, agent):
        text = "acceptance criteria\nverification\nend.\n"
        with pytest.raises(RuntimeError, match="no 'Acceptance Criteria' section; no 'Verification'"):
            agent._raise_if_milestone_incomplete(1, text)

    def test_trailing_table_row_passes_and_mid_line_fails(self, agent):
        table = "Acceptance Criteria\nVerification\n| a | b |\n"
        agent._raise_if_milestone_incomplete(1, table)
        with pytest.raises(RuntimeError, match="last line ends mid-line"):
            agent._raise_if_milestone_incomplete(1, table + "| a | b")

    def test_mid_line_label_truncates_to_last_60_chars(self, agent):
        text = "Acceptance Criteria\nVerification\n" + "x" * 100 + "y"
        with pytest.raises(RuntimeError) as ei:
            agent._raise_if_milestone_incomplete(1, text)
        assert repr("x" * 59 + "y") in str(ei.value)

    def test_single_line_repr_rejected_even_with_sections_and_closing_bracket(self, agent):
        text = "['Acceptance Criteria', 'Verification']"
        with pytest.raises(RuntimeError) as ei:
            agent._raise_if_milestone_incomplete(1, text)
        assert str(ei.value).startswith(
            "Milestone 1 generation is structurally incomplete "
            "(entire body is a single line (a container repr?))."
        )

    async def test_terminal_failure_and_warning_arithmetic(self, agent, caplog):
        gen = _gen(agent, _res(text="cut off"), _res(text="cut off"), _res(text="cut off"))
        with caplog.at_level(logging.WARNING, logger="app.core.agents.engineering"):
            with pytest.raises(RuntimeError) as ei:
                await agent._generate_with_retry(("s", "h"), 5)
        msg = str(ei.value)
        assert msg.startswith("Milestone 5 generation failed on all 3 attempts. Last error: ")
        assert engineering._MILESTONE_TRUNCATION_REMEDY in msg
        assert not isinstance(ei.value, engineering._NoRetryError)
        assert gen.call_count == 3
        warns = _warnings(caplog)
        assert len(warns) == 3
        for n, w in enumerate(warns, 1):
            assert w.startswith(f"Milestone 5 generation attempt {n} of 3 failed: ")
        assert all(r.name == "app.core.agents.engineering" for r in caplog.records)

    async def test_general_runtime_error_is_preserved(self, agent, caplog):
        gen = _gen(agent, RuntimeError("boom"), RuntimeError("boom"), RuntimeError("boom"))
        with caplog.at_level(logging.WARNING, logger="app.core.agents.engineering"):
            with pytest.raises(RuntimeError) as ei:
                await agent._generate_with_retry(("s", "h"), 4)
        assert str(ei.value) == "Milestone 4 generation failed on all 3 attempts. Last error: boom"
        assert gen.call_count == 3
        assert "Milestone 4 generation attempt 1 of 3 failed: boom" in _warnings(caplog)

    async def test_short_document_flake_then_recovery(self, agent, caplog):
        gen = _gen(agent, _res(text="cut off"), _res(text="cut off"), _res())
        with caplog.at_level(logging.WARNING, logger="app.core.agents.engineering"):
            out = await agent._generate_with_retry(("s", "h"), 3)
        assert out == GOOD_MILESTONE
        assert gen.call_count == 3
        assert len(_warnings(caplog)) == 2

    @pytest.mark.parametrize(
        "error",
        [
            httpx.RemoteProtocolError("Server disconnected without sending a response."),
            httpx.ReadTimeout("slow"),
            httpx.ConnectError("refused"),
            ConnectionError("reset"),
            TimeoutError("timed out"),
        ],
        ids=lambda e: type(e).__name__,
    )
    async def test_transport_error_then_valid_response(self, agent, caplog, error):
        gen = _gen(agent, error, _res())
        with caplog.at_level(logging.WARNING, logger="app.core.agents.engineering"):
            out = await agent._generate_with_retry(("s", "h"), 3)
        assert out == GOOD_MILESTONE
        assert gen.call_count == 2
        assert len(_warnings(caplog)) == 1

    async def test_terminal_transport_error_message(self, agent, caplog):
        err = "Server disconnected without sending a response."
        gen = _gen(agent, *[httpx.RemoteProtocolError(err) for _ in range(3)])
        with caplog.at_level(logging.WARNING, logger="app.core.agents.engineering"):
            with pytest.raises(RuntimeError) as ei:
                await agent._generate_with_retry(("s", "h"), 3)
        assert str(ei.value).endswith(f"Last error: {err}")
        assert gen.call_count == 3
        assert len(_warnings(caplog)) == 3

    async def test_unhandled_exception_propagates_without_retry(self, agent):
        gen = _gen(agent, KeyError("k"), _res())
        with pytest.raises(KeyError):
            await agent._generate_with_retry(("s", "h"), 3)
        assert gen.call_count == 1

    async def test_transport_error_then_max_tokens_is_no_retry_after_two_calls(self, agent):
        gen = _gen(
            agent,
            httpx.ConnectError("refused"),
            _res(finish_reason="MAX_TOKENS", out=4, reasoning=1),
            _res(),
        )
        with pytest.raises(engineering._NoRetryError):
            await agent._generate_with_retry(("s", "h"), 3)
        assert gen.call_count == 2

    def test_guards_are_methods_and_generate_is_async(self):
        assert callable(LSEAgent._raise_if_output_budget_exhausted)
        assert callable(LSEAgent._raise_if_milestone_incomplete)
        assert inspect.iscoroutinefunction(LSEAgent._generate_with_retry)


# --- M17: run-level warning sweeps + the carried text ----------------------------------------

TAG = "@" + "produces"
REPO_ROOT = Path(__file__).resolve().parents[3]


def _write_window(tmp_path, texts, start=1):
    """Write MILESTONE_<start+i>.md for each text; return (entries, start, project_context)."""
    ms = _ms_dir(tmp_path)
    for i, text in enumerate(texts):
        (ms / f"MILESTONE_{start + i}.md").write_text(text, encoding="utf-8")
    return _entries(len(texts)), start, tmp_path


class TestRunMilestonePaths:
    def test_unresolved_paths_follow_the_window(self, agent):
        paths = agent._run_milestone_paths([None, None, None], 7, "rel/proj")
        assert paths == [
            Path("rel/proj") / ".ai" / "milestones" / f"MILESTONE_{n}.md" for n in (7, 8, 9)
        ]
        assert all(not p.is_absolute() for p in paths)

    def test_empty_plan_has_empty_window(self, agent):
        assert agent._run_milestone_paths([], 1, "p") == []

    def test_synthesized_part_cuts_the_carried_appendix(self):
        text = f"spec\n{engineering._CARRY_HEADING}\n\ncarried"
        assert engineering._synthesized_part(text) == "spec"
        assert engineering._synthesized_part("spec only\n") == "spec only\n"


class TestStripSurvival:
    def test_strip_casualties_names_a_regex_literal_the_strip_would_cut(self):
        literal = 're.compile(r"`?@' + 'produces:\\s*x"'
        text = f"pattern: {literal})\n"
        assert engineering._strip_casualties(text) == [literal]

    def test_a_real_tag_after_a_literal_is_not_a_casualty(self):
        text = f'x = re.compile(r"abc")  {TAG}: mod.py\n'
        assert engineering._strip_casualties(text) == []

    def test_no_marker_means_no_casualties(self):
        assert engineering._strip_casualties('re.compile(r"abc")') == []
        assert engineering._span_casualties("``x y``") == []

    def test_the_split_literal_compiles_to_the_parents_pattern(self):
        joined = "`?@" + "produces:\\s*[^\\s`]+`?[ \\t]?"
        assert engineering._PRODUCES_TAG_RE.pattern == joined
        source = Path(engineering.__file__).read_text(encoding="utf-8")
        assert engineering._strip_casualties(source) == []

    def test_each_strip_casualty_is_warned_once(self, agent, caplog):
        literal = 're.compile(r"@' + 'produces:\\s*x"'
        other = 're.compile(r"@' + 'produces:\\s*y"'
        with caplog.at_level(logging.WARNING):
            agent._warn_strip_casualties(f"{literal})\n{other})\n", f"{literal})\n")
        msg = "The @produces strip alters a regex literal before the planner sees it (write it as two adjacent literals): %s"
        assert _warnings(caplog) == [msg % literal, msg % other]

    def test_a_tag_in_a_longer_span_is_a_casualty_single_backtick_tags_are_not(self):
        text = (
            f"Wrap ``{TAG}: a.py`` here\n"
            f"Declare `{TAG}: b.py`\n"
            f"(see `{TAG}: c.py`)\n"
        )
        assert engineering._span_casualties(text) == [f"Wrap ``{TAG}: a.py`` here"]

    def test_a_span_with_words_beside_a_tag_is_a_casualty(self):
        line = f"  Use `do {TAG}: a.py now` please  "
        assert engineering._span_casualties(line + "\n") == [line.strip()]

    def test_a_line_with_two_altered_spans_is_named_once(self):
        line = f"``{TAG}: a.py`` and `see {TAG}: b.py`"
        assert engineering._span_casualties(line) == [line]

    def test_marker_without_tag_and_unmarked_lines_are_not_casualties(self):
        text = f"the {TAG} marker in `code span` here\n``other words`` only\n"
        assert engineering._span_casualties(text) == []

    def test_a_span_casualty_line_in_both_texts_is_warned_once(self, agent, caplog):
        line = f"Wrap ``{TAG}: a.py`` here"
        with caplog.at_level(logging.WARNING):
            agent._warn_strip_casualties(line + "\n", "pre\n" + line + "\n")
        assert _warnings(caplog) == [
            "The @produces strip alters a code span before the planner sees it (keep the tag "
            f"outside the span, or split the marker into two adjacent literals): {line}"
        ]

    def test_literals_are_warned_before_spans_per_text(self, agent, caplog):
        literal = 're.compile(r"@' + 'produces:\\s*x"'
        span = f"Wrap ``{TAG}: a.py`` here"
        with caplog.at_level(logging.WARNING):
            agent._warn_strip_casualties(f"{span}\n{literal})\n", "")
        warned = _warnings(caplog)
        assert "regex literal" in warned[0] and "code span" in warned[1]


class TestAbsenceScanners:
    def test_absence_prescriptions_are_flagged(self):
        lines = [
            "The module contains no stubs.",
            "It does not declare `execute`.",
            "No stub is declared here.",
            "The file does not contain any stubs.",
        ]
        assert engineering._scan_absence_prescriptions("\n".join(lines)) == lines

    def test_guarded_or_ordinary_prohibitions_are_not_flagged(self):
        text = (
            "Contains no stubs (inspection-only).\n"
            "Do not use mocks here.\n"
            "That does not matter.\n"
        )
        assert engineering._scan_absence_prescriptions(text) == []

    def test_an_absence_verified_by_review_inspection_is_guarded(self):
        text = "Contains no stubs (verified by review inspection).\nDo NOT declare `_alpha`.\n"
        assert engineering._scan_absence_prescriptions(text) == []

    def test_no_stub_clause_flags_the_first_line_only_without_a_guard(self):
        text = "Do NOT declare `_alpha`.\nDo NOT stub `_beta`.\n"
        assert engineering._scan_absence_prescriptions(text) == ["Do NOT declare `_alpha`."]
        assert engineering._scan_absence_prescriptions(text + "no test asserts absence\n") == []

    def test_no_stub_clause_is_appended_to_r1_hits_not_replacing_them(self):
        text = "The module contains no stubs.\nOther.\nDo NOT declare `_finalize_plan`.\n"
        assert engineering._scan_absence_prescriptions(text) == [
            "The module contains no stubs.",
            "Do NOT declare `_finalize_plan`.",
        ]

    def test_no_stub_clause_matches_a_whole_backticked_name_only(self):
        scan = engineering._scan_absence_prescriptions
        assert scan("Do NOT declare `_finalize_plan`.") == ["Do NOT declare `_finalize_plan`."]
        assert scan("Do NOT declare `execute_command_in_container`.") == []
        assert scan("Do NOT declare `_finalize_plan(self, plan_entries)`.") == []

    def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged(self):
        line = "The test asserts that execute raises NotImplementedError."
        assert engineering._scan_placeholder_pins(f"ok\n{line}\n") == [line]
        pytest_line = "Use pytest.raises(NotImplementedError) on it."
        assert engineering._scan_placeholder_pins(pytest_line) == [pytest_line]

    def test_prescribing_a_placeholder_is_not_a_pin(self):
        text = "Give it a body of `raise NotImplementedError(...)`.\n"
        assert engineering._scan_placeholder_pins(text) == []

    def test_the_permanent_no_placeholder_scan_is_not_a_pin(self):
        line = "A scan asserts no body is a bare raise NotImplementedError placeholder."
        assert engineering._scan_placeholder_pins(line) == []
        cited = "`test_no_placeholder_function_bodies` asserts none raises NotImplementedError."
        assert engineering._scan_placeholder_pins(cited) == []

    def test_a_scoped_absence_phrased_as_a_verification_is_flagged(self):
        line = "Verify no stub names appear for later milestones."
        assert engineering._scan_scoped_absences(line) == [line]

    def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged(self):
        text = (
            "Verify no stub names appear for later milestones, behaviourally.\n"
            "Verify no value leaks for a decoy input.\n"
        )
        assert engineering._scan_scoped_absences(text) == []


class TestWarnAbsencePrescriptions:
    def test_each_warning_is_asserted_by_its_full_message(self, agent, tmp_path, caplog):
        pin = "The test asserts that run raises NotImplementedError."
        absence = "The module contains no stubs."
        scoped = "Verify no stub names appear for later milestones."
        entries, start, ctx = _write_window(tmp_path, ["ok\n", f"{pin}\n{absence}\n{scoped}\n"], 5)
        with caplog.at_level(logging.WARNING):
            assert agent._warn_absence_prescriptions(entries, start, ctx) is None
        assert _warnings(caplog) == [
            "Milestone 6 pins a placeholder body to NotImplementedError (the milestone that "
            f"fills it in will break the test): {pin}",
            "Milestone 6 prescribes an absence without the inspection-only marker (a test may "
            f"assert a later method is absent): {absence}",
            "Milestone 6 verifies a scoped absence (test it behaviourally; a source grep breaks "
            f"when a later milestone uses the name for another purpose): {scoped}",
        ]

    def test_carried_text_is_not_swept(self, agent, tmp_path, caplog):
        text = f"fine\n{engineering._CARRY_HEADING}\n\nThe module contains no stubs.\n"
        entries, start, ctx = _write_window(tmp_path, [text])
        with caplog.at_level(logging.WARNING):
            agent._warn_absence_prescriptions(entries, start, ctx)
        assert _warnings(caplog) == []

    def test_unreadable_files_are_logged_skipped_and_the_rest_still_swept(
        self, agent, tmp_path, caplog
    ):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_1.md").write_bytes(b"\xff\xfe\x80 not utf-8")
        (ms / "MILESTONE_2.md").mkdir()
        (ms / "MILESTONE_3.md").write_text("The module contains no stubs.\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING):
            agent._warn_absence_prescriptions(_entries(4), 1, tmp_path)
        warned = _warnings(caplog)
        unread = [w for w in warned if w.startswith("Could not read ")]
        assert len(unread) == 2
        assert str(ms / "MILESTONE_1.md") in unread[0]
        assert str(ms / "MILESTONE_2.md") in unread[1]
        assert not any("MILESTONE_4" in w for w in warned)
        assert [w for w in warned if w.startswith("Milestone 3 prescribes")]
        assert len(warned) == 3

    def test_never_edits_the_files(self, agent, tmp_path):
        text = "The module contains no stubs.\n"
        entries, start, ctx = _write_window(tmp_path, [text])
        agent._warn_absence_prescriptions(entries, start, ctx)
        assert (tmp_path / ".ai" / "milestones" / "MILESTONE_1.md").read_text() == text


class TestCarriesTestName:
    @pytest.mark.parametrize(
        "text, expected",
        [
            ("Add test_alpha to the suite.", True),
            ("Add test_alpha_more.", False),
            ("Do NOT write `test_alpha`.", False),
            ("Do NOT write `test_alpha`.\nTests: test_alpha", True),
            ("Do not write\n`test_alpha`", False),
        ],
    )
    def test_cases(self, text, expected):
        assert engineering._carries_test_name(text, "test_alpha") is expected

    def test_whole_word_match(self):
        assert not engineering._carries_test_name("see test_alphab here", "test_alpha")
        assert not engineering._carries_test_name("see my_test_alpha here", "test_alpha")
        assert engineering._carries_test_name("see (test_alpha) here", "test_alpha")

    @pytest.mark.parametrize(
        "prefix", ["Do not write `", "you must not redefine the ", "Never re-declare "]
    )
    def test_negated_mention_is_not_a_carry(self, prefix):
        assert not engineering._carries_test_name(prefix + "test_alpha", "test_alpha")


class TestGoldenMustCarryTests:
    def test_an_indented_continuation_line_is_read(self):
        golden = "1. One\n   REQUIRED `test_a`: yes\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_a"]}

    def test_an_indented_nested_bullet_stays_in_the_open_bullet(self):
        golden = "1. One\n   2. nested `test_n`\n"
        assert engineering._golden_must_carry_tests(golden) == {1: ["test_n"]}

    def test_each_name_belongs_to_the_last_bullet_naming_it(self):
        golden = (
            "1. One `test_x` and `test_only_one`\n"
            "2. Two `TestFoo::test_x`\n"
            "3. Three `TestFoo::test_q` and `test_r`\n"
        )
        assert engineering._golden_must_carry_tests(golden) == {
            1: ["test_only_one"],
            2: ["test_x"],
            3: ["test_q", "test_r"],
        }

    def test_a_heading_or_bracket_line_closes_the_bullet(self):
        golden = "1. One\n## Notes\n   `test_late`\n**[X]** `test_bracket`\n"
        assert engineering._golden_must_carry_tests(golden) == {}

    def test_no_golden_carries_nothing(self):
        assert engineering._golden_must_carry_tests("") == {}

    def test_the_shipped_gate_golden(self):
        golden = (REPO_ROOT / "blueprints" / "fixtures" / "SD_90_Gate_Golden.golden.md").read_text(
            encoding="utf-8"
        )
        assert engineering._golden_must_carry_tests(golden) == {
            1: ["test_double_of_three"],
            2: ["test_negate_of_four"],
        }


class TestWarnDroppedMustCarries:
    def test_dropped_names_are_warned_once_and_returned_by_position(
        self, agent, tmp_path, caplog
    ):
        entries, start, ctx = _write_window(
            tmp_path, ["has test_a and test_b\n", "only test_a\n"], 4
        )
        with caplog.at_level(logging.WARNING):
            dropped = agent._warn_dropped_must_carries(
                {0: ["test_a", "test_b"], 1: ["test_a", "test_b"]}, entries, start, ctx
            )
        assert dropped == {1: ["test_b"]}
        assert _warnings(caplog) == [
            "Milestone 5 drops a test its golden bullet names (a must-carry the planner did "
            "not keep): test_b"
        ]

    def test_all_carried_returns_empty_map(self, agent, tmp_path):
        entries, start, ctx = _write_window(tmp_path, ["test_a\n"])
        assert agent._warn_dropped_must_carries({0: ["test_a"]}, entries, start, ctx) == {}

    def test_a_name_mentioned_only_as_do_not_write_is_still_warned(self, agent, tmp_path, caplog):
        entries, start, ctx = _write_window(tmp_path, ["Do NOT write `test_alpha`.\n"])
        with caplog.at_level(logging.WARNING):
            dropped = agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, start, ctx)
        assert dropped == {0: ["test_alpha"]}

    def test_a_name_kept_only_as_a_prefix_is_still_warned(self, agent, tmp_path, caplog):
        entries, start, ctx = _write_window(tmp_path, ["Add test_alpha_more.\n"])
        with caplog.at_level(logging.WARNING):
            agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, start, ctx)
        assert len(_warnings(caplog)) == 1
        assert _warnings(caplog)[0].endswith(": test_alpha")

    def test_a_name_only_in_the_carried_text_is_dropped(self, agent, tmp_path):
        text = f"spec\n{engineering._CARRY_HEADING}\n\ncites test_alpha\n"
        entries, start, ctx = _write_window(tmp_path, [text])
        assert agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, start, ctx) == {
            0: ["test_alpha"]
        }

    def test_unreadable_and_missing_files_are_skipped_never_dropped(
        self, agent, tmp_path, caplog
    ):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_1.md").write_bytes(b"\xff\xfe\x80")
        (ms / "MILESTONE_2.md").mkdir()
        (ms / "MILESTONE_3.md").write_text("nothing here\n", encoding="utf-8")
        must = {i: ["test_third"] for i in range(4)}
        with caplog.at_level(logging.WARNING):
            dropped = agent._warn_dropped_must_carries(must, _entries(4), 1, tmp_path)
        assert dropped == {2: ["test_third"]}
        unread = [w for w in _warnings(caplog) if w.startswith("Could not read ")]
        assert len(unread) == 2
        assert len(_warnings(caplog)) == 3
        assert not any("MILESTONE_4" in w for w in _warnings(caplog))

    def test_never_modifies_the_files(self, agent, tmp_path):
        entries, start, ctx = _write_window(tmp_path, ["body\n"])
        agent._warn_dropped_must_carries({0: ["test_zz"]}, entries, start, ctx)
        assert (tmp_path / ".ai" / "milestones" / "MILESTONE_1.md").read_text() == "body\n"


CONTRACT = """# Contract

## 7.1 Executor interface

Section intro NOT copied.

- **Executor** is the one runner.
  Second lead line.

  1. First item
  2. Second item
     a. sub a

     b. sub b after blank
  3. Third item

- **Planner** group
  1. planner item

## 4.3 Section

Intro of the section.

(1) one
(2) two
    continues
(3) three
    more of three

An unindented paragraph.

## 5 Next
"""

TIER_CONTRACT = """## 3 Tiers

- **Tier 1 extraction** rules
  1. a1
  2. a2
- **Tier 1b extraction** rules
  1. b1
"""


def _golden_with(*refs):
    return "1. **M1 - X.** Body.\n" + "".join(f"   *Carry:* {r}\n" for r in refs)


class TestCarriedText:
    def test_constants_are_verbatim(self):
        assert engineering._CARRY_HEADING == "## Carried from the directive"
        assert engineering._CARRY_PREAMBLE == (
            "The text below is the directive's own, copied verbatim. Where it and the "
            "specification above differ, the text below governs."
        )

    def test_golden_bullets_keep_body_and_trim_blank_edges(self):
        golden = "intro\n1. One\n   body\n\n2. Two\n"
        assert engineering._golden_bullets(golden) == {1: "1. One\n   body", 2: "2. Two"}
        assert engineering._golden_bullets("") == {}

    def test_contract_section_stops_at_same_or_higher_heading(self):
        section = engineering._contract_section(CONTRACT, "7.1")
        assert section.startswith("\nSection intro") and "Planner" in section
        assert "Intro of the section." not in section
        assert engineering._contract_section(CONTRACT, "9") is None

    def test_contract_section_ignores_headings_inside_code(self):
        text = "## 1 A\n```\n## 2 fake\n```\nbody\n## 3 B\n"
        assert engineering._contract_section(text, "2") is None
        assert "body" in engineering._contract_section(text, "1")

    def test_a_deeper_heading_stays_inside_the_section(self):
        text = "## 1 A\nx\n### 1.1 sub\ny\n## 2 B\n"
        assert engineering._contract_section(text, "1") == "x\n### 1.1 sub\ny"

    @pytest.mark.parametrize(
        "spec, expected",
        [
            ("3, 1–2", ([3, 1, 2], False)),
            ("(2)–(3)", ([2, 3], True)),
            ("4", ([4], False)),
            ("(1), (3)", ([1, 3], True)),
        ],
    )
    def test_parse_carry_items(self, spec, expected):
        assert engineering._parse_carry_items(spec) == expected

    @pytest.mark.parametrize(
        "spec, message",
        [
            ("two", "'two' is not an item number or range"),
            ("1,", "'' is not an item number or range"),
            ("3–1", "'3–1' runs backwards"),
            ("(1), 2", "it mixes (n) and n items"),
        ],
    )
    def test_parse_carry_items_errors(self, spec, message):
        with pytest.raises(ValueError) as exc:
            engineering._parse_carry_items(spec)
        assert str(exc.value) == message

    def test_a_carry_appendix_copies_leads_items_and_subitems_byte_for_byte(self):
        ref1 = "§7.1 [Executor] 3, 1–2"
        ref2 = "§4.3 (2)–(3)"
        golden = _golden_with(f"{ref1}; {ref2}")
        appendices = engineering._carry_appendices(golden, CONTRACT)
        bullet = engineering._golden_bullets(golden)[1]
        expected = "\n\n".join(
            [
                bullet,
                f"*From the contract: {ref1}*\n\n"
                "- **Executor** is the one runner.\n  Second lead line."
                "\n\n"
                "  3. Third item\n"
                "  1. First item\n"
                "  2. Second item\n     a. sub a\n\n     b. sub b after blank",
                f"*From the contract: {ref2}*\n\n"
                "(2) two\n    continues\n(3) three\n    more of three",
            ]
        )
        assert appendices == {1: expected}
        assert "Planner" not in expected and "planner item" not in expected

    def test_a_section_item_keeps_its_continuation_and_stops_at_a_paragraph(self):
        text, items = engineering._resolve_carry_ref("§4.3 (3)", CONTRACT)
        assert text == "*From the contract: §4.3 (3)*\n\n(3) three\n    more of three"
        assert items == [(3, 2, False)]
        assert "Intro of the section" not in text

    def test_a_bullet_that_routes_nothing_still_has_an_appendix_and_no_resolutions(self):
        golden = "1. **M1 - X.** Body.\n"
        assert engineering._carry_resolutions(golden, CONTRACT) == {1: []}
        assert engineering._carry_appendices(golden, CONTRACT) == {1: "1. **M1 - X.** Body."}

    def test_the_appendix_drops_tags_and_history_labels(self):
        golden = f"1. **M1 - X.** Body (Amendment #12) here.\n   `{TAG}: m.py`\n"
        appendix = engineering._carry_appendices(golden, CONTRACT)[1]
        assert TAG not in appendix and "Amendment" not in appendix
        assert "Body here." in appendix

    @pytest.mark.parametrize(
        "ref, contract, message",
        [
            ("§9 1", CONTRACT, "the contract has no §9"),
            ("§7.1 [Nope] 1", CONTRACT, "0 groups led by [Nope], not one"),
            ("§3 [Tier] 1", TIER_CONTRACT, "2 groups led by [Tier], not one"),
            ("§4.3 (9)", CONTRACT, "no item 9 there"),
            ("§4.3 (1), 2", CONTRACT, "it mixes (n) and n items"),
            ("§4.3 (3)–(1)", CONTRACT, "'(3)–(1)' runs backwards"),
            ("§4.3 two", CONTRACT, "'two' is not an item number or range"),
            ("4.3 (1)", CONTRACT, "it is not of the form §<section> [<group>] <items>"),
        ],
    )
    def test_an_unresolvable_reference_raises_the_golden_bullet_error(
        self, ref, contract, message
    ):
        with pytest.raises(RuntimeError) as exc:
            engineering._carry_appendices(_golden_with(ref), contract)
        assert str(exc.value) == (
            f"Golden bullet 1 carries an unresolvable reference {ref!r}: {message}."
        )

    def test_a_group_label_copies_its_own_group_and_not_a_longer_sibling(self):
        text, _ = engineering._resolve_carry_ref("§3 [Tier 1] 1–2", TIER_CONTRACT)
        assert "a1" in text and "a2" in text
        assert "Tier 1b" not in text and "b1" not in text

    def test_two_groups_led_by_the_same_label_raise(self):
        section = "- **Executor** a\n  1. x\n- **Executor** b\n  1. y\n"
        with pytest.raises(ValueError) as exc:
            engineering._contract_group(section, "Executor")
        assert str(exc.value) == "2 groups led by [Executor], not one"

    def test_a_group_ends_at_the_first_unindented_non_blank_line(self):
        section = "- **G** lead\n  1. a\n\n  2. b\npara\n  3. c\n"
        assert engineering._contract_group(section, "G") == [
            "- **G** lead", "  1. a", "", "  2. b",
        ]

    def test_missing_items_are_joined_with_a_comma_not_a_list_repr(self):
        contract = "## 1 S\n- **G** lead\n  1. a\n  2. b\n  3. c\n"
        with pytest.raises(ValueError) as exc:
            engineering._resolve_carry_ref("§1 [G] 3, 8, 9", contract)
        assert str(exc.value) == "no item 8, 9 there"

    def test_a_repeated_item_is_carried_once_in_the_order_written(self):
        text, items = engineering._resolve_carry_ref("§4.3 (3), (1), (3)", CONTRACT)
        assert text.endswith("(3) three\n    more of three\n(1) one")
        assert [n for n, _, _ in items] == [3, 1]

    def test_lazy_items_are_detected(self):
        contract = (
            "## 5 Lazy\n\nIntro.\n\n(1) one\n(2) two\nlazy line\n(3) three\n\nA paragraph.\n"
        )
        lead, items, lazy = engineering._carry_items(
            engineering._contract_section(contract, "5"), True
        )
        assert lazy == {2}
        text_resolutions = engineering._carry_resolutions(
            "1. B\n   *Carry:* §5 (1)–(3)\n", contract
        )
        assert text_resolutions[1][0][2] == [(1, 1, False), (2, 1, True), (3, 1, False)]

    def test_carry_items_without_markers_returns_the_whole_block_as_lead(self):
        assert engineering._carry_items("a\nb", False) == (["a", "b"], {}, set())

    def test_first_item_with_a_number_wins_and_depth_is_the_smallest_indent(self):
        block = ["  1. deep", "1. shallow", "1. dup"]
        lead, items, _ = engineering._carry_items(block, False)
        assert lead == ["  1. deep"]
        assert items == {1: "1. shallow"}

    def test_the_resolver_is_the_only_parser_of_carry_lines(self):
        tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
        users = [
            n.name
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef)
            and any(
                isinstance(c, ast.Name) and c.id == "_CARRY_LINE_RE" for c in ast.walk(n)
            )
        ]
        assert users == ["_carry_resolutions"]


class TestAppendCarries:
    def _window(self, tmp_path):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        (ms / "MILESTONE_2.md").write_text("two body\n\n\n", encoding="utf-8")
        (ms / "MILESTONE_3.md").write_text("three body\n", encoding="utf-8")
        return ms

    def test_appends_the_heading_preamble_and_text(self, agent, tmp_path, caplog):
        ms = self._window(tmp_path)
        with caplog.at_level(logging.INFO):
            count = agent._append_carries({0: "CARRY TWO", 1: ""}, _entries(2), 2, tmp_path)
        assert count == 1
        assert (ms / "MILESTONE_2.md").read_text() == (
            "two body\n\n## Carried from the directive\n\n"
            f"{engineering._CARRY_PREAMBLE}\n\nCARRY TWO\n"
        )
        assert (ms / "MILESTONE_3.md").read_text() == "three body\n"
        assert (ms / "MILESTONE_1.md").read_text() == "keep"
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert infos == [
            "Appended the directive's own text to 1 milestone file(s) under "
            "'## Carried from the directive'."
        ]

    def test_missing_file_or_empty_map_appends_nothing_and_logs_nothing(
        self, agent, tmp_path, caplog
    ):
        self._window(tmp_path)
        with caplog.at_level(logging.INFO):
            # window is MILESTONE_2..4; position 1 exists, position 2 (MILESTONE_4) does not
            assert agent._append_carries({1: "x", 2: "y"}, _entries(3), 2, tmp_path) == 1
            caplog.clear()
            assert agent._append_carries({}, _entries(2), 2, tmp_path) == 0
        assert [r for r in caplog.records if r.levelno == logging.INFO] == []

    def test_a_synthesized_part_round_trips_after_the_append(self, agent, tmp_path):
        ms = self._window(tmp_path)
        agent._append_carries({0: "c"}, _entries(2), 2, tmp_path)
        text = (ms / "MILESTONE_2.md").read_text()
        assert engineering._synthesized_part(text) == "two body\n"

    @pytest.mark.parametrize("exc_type", [OSError, KeyboardInterrupt])
    def test_a_failed_write_unlinks_the_window_and_reraises(
        self, agent, tmp_path, monkeypatch, exc_type
    ):
        ms = self._window(tmp_path)
        real = Path.write_text
        calls = {"n": 0}

        def flaky(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise exc_type("boom")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", flaky)
        with pytest.raises(exc_type):
            agent._append_carries({0: "a", 1: "b"}, _entries(2), 2, tmp_path)
        assert not (ms / "MILESTONE_2.md").exists()
        assert not (ms / "MILESTONE_3.md").exists()
        assert (ms / "MILESTONE_1.md").read_text() == "keep"


# --- M18: execute() single-owner + generation orchestration -------------------------------------

LSE_WROTE = "LSE wrote %d milestone file(s) starting at MILESTONE_%d.md."


def _gen_text(n, extra=""):
    return (
        f"### Milestone {n}: Title {n}\n\n**Acceptance Criteria:**\n1. ok.\n{extra}\n"
        "**Verification:**\n* Run.\n"
    )


def _xstate(project):
    return {
        "directive": "# D\nbody\n",
        "project_context": str(project),
        "metadata": {"directive_path": str(project / "d.md")},
    }


def _wire(agent, contract="", golden="", plan=None, gen=_gen_text):
    """Mock the sidecars and the composer; return {file_number: contract_excerpt}."""
    agent._derive_stage65_sidecars = AsyncMock(
        return_value=(contract, golden, golden if plan is None else plan)
    )
    seen = {}

    async def composer(n, title, desc, plan_text, contract_excerpt=""):
        seen[n] = contract_excerpt
        return n, gen(n)

    agent._generate_milestone = AsyncMock(side_effect=composer)
    return seen


def _plain_golden(count=3):
    return "".join(f"{i}. **M{i} - T{i}.** Scope {i}.\n" for i in range(1, count + 1))


def _existing(tmp_path, upto):
    ms = _ms_dir(tmp_path)
    for i in range(1, upto + 1):
        (ms / f"MILESTONE_{i}.md").write_text("keep" if i == 1 else f"old {i}", encoding="utf-8")
    return ms


def _wrote_lines(caplog):
    return [r for r in caplog.records if r.msg == LSE_WROTE]


class TestExecuteValidation:
    @pytest.mark.parametrize("key", ["directive", "project_context"])
    @pytest.mark.parametrize("value", ["absent", None, ""])
    async def test_missing_or_empty_required_key_raises(self, agent, tmp_path, key, value):
        state = _xstate(tmp_path)
        if value == "absent":
            del state[key]
        else:
            state[key] = value
        with pytest.raises(ValueError, match=rf"^LSEAgent\.execute requires state\['{key}'\]"):
            await agent.execute(state)

    async def test_execute_binds_directive_path_fail_loud_before_any_sibling(self, agent):
        _wire(agent)
        agent._compute_scope_map = MagicMock()
        with pytest.raises(KeyError):
            await agent.execute({"directive": "x", "project_context": "p"})
        agent._derive_stage65_sidecars.assert_not_called()
        agent._compute_scope_map.assert_not_called()

    async def test_duplicate_ordinal_raises_before_generation(self, agent, tmp_path):
        _wire(agent, golden=_plain_golden(2))
        with patch.object(
            engineering, "_parse_plan", return_value=[(1, "A", "x"), (1, "B", "y")]
        ):
            with pytest.raises(RuntimeError, match=r"Duplicate milestone ordinal 1 in the parsed plan\. "):
                await agent.execute(_xstate(tmp_path))
        assert agent._generate_milestone.call_count == 0
        assert not (tmp_path / ".ai" / "milestones").exists()


class TestComposer:
    async def test_generate_milestone_is_a_thin_composer(self, agent):
        agent._render_milestone_prompt = MagicMock(return_value=("sys", "human"))
        agent._generate_with_retry = AsyncMock(return_value="generated")
        result = await agent._generate_milestone(7, "T", "D", "plan", "EXCERPT")
        assert result == (7, "generated")
        agent._render_milestone_prompt.assert_called_once_with(
            7, "T", "D", "plan", contract_excerpt="EXCERPT"
        )
        agent._generate_with_retry.assert_awaited_once_with(("sys", "human"), 7)


class TestWriteMilestone:
    async def test_one_response_per_milestone_is_written_byte_for_byte(self, agent, tmp_path):
        bodies = {}

        def gen(n):
            bodies[n] = _gen_text(n, extra="\n### Milestone 99: decoy\nmore\n")
            return bodies[n]

        _wire(agent, golden="", plan=_plain_golden(3), gen=gen)
        await agent.execute(_xstate(tmp_path))
        assert agent._generate_milestone.call_count == 3
        for n in (1, 2, 3):
            assert (tmp_path / ".ai" / "milestones" / f"MILESTONE_{n}.md").read_text() == bodies[n]
            assert "### Milestone 99: decoy" in bodies[n]

    def test_heading_is_stamped_with_the_file_number(self, agent, tmp_path):
        path = agent._write_milestone(12, "### Milestone 99: Title\nbody\n", tmp_path)
        assert path == tmp_path / ".ai" / "milestones" / "MILESTONE_12.md"
        assert path.read_text() == "### Milestone 12: Title\nbody\n"

    def test_missing_heading_warns_and_keeps_content(self, agent, tmp_path, caplog):
        with caplog.at_level(logging.WARNING):
            path = agent._write_milestone(7, "no heading\n", tmp_path)
        assert path.read_text() == "no heading\n"
        assert _warnings(caplog) == ["No '### Milestone' heading found to normalize in milestone 7"]

    @pytest.mark.parametrize(
        "title_in, title_out",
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
            ("Retry M2 - later", "Retry M2 - later"),
            ("M1 - ", "M1 - "),
        ],
    )
    def test_strip_local_label(self, agent, tmp_path, title_in, title_out):
        body = "body M1 - keep (M6)\n### Milestone 5: M1 - Later (M2)\n"
        written = agent._write_milestone(10, f"### Milestone 99: {title_in}\n{body}", tmp_path)
        assert written.read_text() == f"### Milestone 10: {title_out}\n{body}"


class TestArchive:
    def _archive(self, agent, tmp_path, titles, start, excerpts=None):
        entries = [(i + 1, t, "d") for i, t in enumerate(titles)]
        agent._archive_lse_inputs(entries, "plan", excerpts or {}, start, tmp_path)
        return (tmp_path / ".ai" / "synthesis" / "INDEX.md").read_text().splitlines()

    async def test_archive_runs_before_any_generation(self, agent, tmp_path):
        _wire(agent, golden=_plain_golden(2))
        agent._generate_milestone = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="Incomplete milestone generation"):
            await agent.execute(_xstate(tmp_path))
        synth = tmp_path / ".ai" / "synthesis"
        assert (synth / "SYSTEM.md").read_text() == PERSONA_TEXT
        assert (synth / "MILESTONE_1.prompt.md").is_file()
        assert (synth / "MILESTONE_2.prompt.md").is_file()
        assert (synth / "INDEX.md").is_file()
        assert not list((tmp_path / ".ai" / "milestones").glob("MILESTONE_?.md"))

    def test_synthesis_index_accumulation_and_replacement(self, agent, tmp_path):
        self._archive(agent, tmp_path, ["Alpha", "Beta"], 4)
        lines = self._archive(agent, tmp_path, ["Gamma"], 6)
        assert lines[0] == "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
        assert lines[1] == "|---|---|---|---|---|---|"
        assert [row.split("|")[2].strip() for row in lines[2:]] == ["Alpha", "Beta", "Gamma"]
        assert [row.split("|")[1].strip() for row in lines[2:]] == ["4", "5", "6"]
        lines = self._archive(agent, tmp_path, ["Beta again"], 5)
        rows = [(r.split("|")[1].strip(), r.split("|")[2].strip()) for r in lines[2:]]
        assert rows == [("4", "Alpha"), ("5", "Beta again"), ("6", "Gamma")]
        assert all(r.split("|")[3].strip() == "gemini-test" for r in lines[2:])

    def test_synthesis_index_keeps_a_letter_suffixed_section_distinct(self, agent, tmp_path):
        lines = self._archive(agent, tmp_path, ["A"], 1, {0: "## 5.3 x\n\n### 5.3b y\n"})
        assert lines[2].split("|")[6].strip() == "5.3, 5.3b"

    def test_synthesis_index_reports_the_sections_in_each_slice(self, agent, tmp_path):
        excerpt = "## 1 a\ntext\n## 1 again\n### 1.1 b\n```\n## 9 fake\n```\n"
        lines = self._archive(agent, tmp_path, ["A", "B"], 1, {0: excerpt})
        assert lines[2].split("|")[6].strip() == "1, 1.1"
        assert lines[3].split("|")[6].strip() == "—"
        assert f"| {len(excerpt):,} |" in lines[2]


class TestAtomicity:
    async def test_gather_cancellation_removes_the_window_and_keeps_synthesis(
        self, agent, tmp_path, caplog
    ):
        ms = _existing(tmp_path, 1)
        _wire(agent, golden=_plain_golden(2))
        agent._generate_milestone = AsyncMock(side_effect=asyncio.CancelledError())
        with caplog.at_level(logging.INFO):
            with pytest.raises(RuntimeError) as exc:
                await agent.execute(_xstate(tmp_path))
        assert "Errors: ['CancelledError: ', 'CancelledError: ']" in str(exc.value)
        assert "Missing milestones: [2, 3]" in str(exc.value)
        assert not (ms / "MILESTONE_2.md").exists() and not (ms / "MILESTONE_3.md").exists()
        assert (ms / "MILESTONE_1.md").read_text() == "keep"
        assert (tmp_path / ".ai" / "synthesis" / "SYSTEM.md").is_file()
        assert (tmp_path / ".ai" / "synthesis" / "INDEX.md").is_file()
        assert _wrote_lines(caplog) == []

    async def test_an_invalid_result_shape_fails_the_gather(self, agent, tmp_path):
        _wire(agent, golden=_plain_golden(1))
        agent._generate_milestone = AsyncMock(return_value="not a tuple")
        with pytest.raises(RuntimeError, match="invalid result shape: 'not a tuple'"):
            await agent.execute(_xstate(tmp_path))

    @pytest.mark.parametrize("exc_type", [OSError, KeyboardInterrupt])
    async def test_write_failure_cleans_up_window(self, agent, tmp_path, monkeypatch, exc_type):
        ms = _existing(tmp_path, 1)
        _wire(agent, golden=_plain_golden(3))
        real = Path.write_text

        def flaky(self, *args, **kwargs):
            if self.name == "MILESTONE_3.md":
                raise exc_type("boom")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", flaky)
        with pytest.raises(exc_type):
            await agent.execute(_xstate(tmp_path))
        monkeypatch.undo()
        for n in (2, 3, 4):
            assert not (ms / f"MILESTONE_{n}.md").exists()
        assert (ms / "MILESTONE_1.md").read_text() == "keep"

    def test_realized_file_reglob_failure_cleans_up_and_raises(self, agent, tmp_path):
        ms = _ms_dir(tmp_path)
        near = [
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        ]
        for name in near:
            (ms / name).write_text("x")
        with pytest.raises(RuntimeError) as exc:
            agent._check_phase2_results([], _entries(1), 3, tmp_path)
        assert str(exc.value) == "Missing expected milestone files: {3}"
        assert all((ms / name).exists() for name in near)

    def test_a_failed_reglob_removes_every_window_file(self, agent, tmp_path):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_1.md").write_text("keep")
        (ms / "MILESTONE_2.md").write_text("w")
        with pytest.raises(RuntimeError, match=r"Missing expected milestone files: \{3\}"):
            agent._check_phase2_results([], _entries(2), 2, tmp_path)
        assert not (ms / "MILESTONE_2.md").exists()
        assert (ms / "MILESTONE_1.md").read_text() == "keep"

    def test_a_complete_window_passes_the_reglob(self, agent, tmp_path):
        ms = _ms_dir(tmp_path)
        (ms / "MILESTONE_2.md").write_text("w")
        (ms / "MILESTONE_3.md").write_text("w")
        assert agent._check_phase2_results([], _entries(2), 2, tmp_path) is None
        assert (ms / "MILESTONE_2.md").exists()


CONTRACT_4 = (
    "## 1 Intro\nintro\n## 4 Four\nfour\n### 4.1 FourOne\none\n"
    "#### 4.1.1 Leaf\nleaf\n### 4.2 FourTwo\ntwo\n"
)
DARK = "contract sections in no milestone slice: %s — prescription the LSE will never see"


def _dark(caplog):
    return [w for w in _warnings(caplog) if w.startswith("contract sections in no milestone slice")]


class TestCoverageSweep:
    async def test_uncovered_sections_use_ancestor_and_descendant_closure(
        self, agent, tmp_path, caplog
    ):
        golden = "**Global sections:** §1\n\n1. **M1 - A (Covers Contract §4.1).**\n"
        _wire(agent, CONTRACT_4, golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _dark(caplog) == [DARK % "['4.2']"]

    async def test_uncovered_sections_skipped_when_nothing_was_sliced(
        self, agent, tmp_path, caplog
    ):
        _wire(agent, CONTRACT_4, "1. **M1 - A.** No coverage map.\n")
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _dark(caplog) == []

    async def test_a_fully_covered_contract_logs_no_uncovered_sections(
        self, agent, tmp_path, caplog
    ):
        golden = "**Global sections:** §1\n\n1. **M1 - A (Covers Contract §4).**\n"
        _wire(agent, CONTRACT_4, golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _dark(caplog) == []

    async def test_gate_sections_exempt_from_coverage_warning(self, agent, tmp_path, caplog):
        golden = (
            "**Global sections:** §1\n**Gate sections:** §4.1\n\n"
            "1. **M1 - A (Covers Contract §1).**\n"
        )
        _wire(agent, CONTRACT_4, golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _dark(caplog) == [DARK % "['4', '4.2']"]

    async def test_a_gate_section_is_never_added_to_a_slice(self, agent, tmp_path, caplog):
        contract = (
            "## 1 Global\nGLOB\n## 7 Seven\nSEVEN\n### 7.1 One\nSEVEN-ONE\n### 7.2 Two\n"
            "SEVEN-TWO\n#### 7.2.1 Deep\nSEVEN-TWO-ONE\n"
        )
        golden = (
            "**Global sections:** §1\n**Gate sections:** §7.2\n\n"
            "1. **M1 - A (Covers Contract §7.1).**\n"
        )
        seen = _wire(agent, contract, golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _dark(caplog) == []
        assert "SEVEN-ONE" in seen[1]
        assert "SEVEN-TWO" not in seen[1]


OFFSET_CONTRACT = (
    "## 1 Global\nGLOBAL-MARK\n## 2 Alpha\nALPHA-MARK\n## 3 Beta\nBETA-MARK\n"
    "## 4 Unmapped\nUNMAPPED-MARK\n"
)


class TestReKey:
    async def test_execute_renumbering_really_ran_on_the_offset_golden(self, agent, tmp_path):
        golden = (
            "**Global sections:** §1\n\n"
            "20. **M1 - Alpha (Covers Contract §2).**\n"
            "21. **M2 - Beta (Covers Contract §3).**\n"
        )
        _existing(tmp_path, 5)
        seen = _wire(agent, OFFSET_CONTRACT, golden)
        state = await agent.execute(_xstate(tmp_path))
        assert set(seen) == {6, 7}
        assert "ALPHA-MARK" in seen[6] and "BETA-MARK" not in seen[6]
        assert "BETA-MARK" in seen[7] and "ALPHA-MARK" not in seen[7]
        assert "GLOBAL-MARK" in seen[6] and "GLOBAL-MARK" in seen[7]
        assert "UNMAPPED-MARK" not in seen[6] and "UNMAPPED-MARK" not in seen[7]
        ms = tmp_path / ".ai" / "milestones"
        assert state["milestones_content"] == [
            str((ms / "MILESTONE_6.md").resolve()),
            str((ms / "MILESTONE_7.md").resolve()),
        ]
        assert state["agent_name"] == "lead_systems_engineer"

    async def test_a_bullet_with_no_coverage_map_does_not_shift_later_excerpts(
        self, agent, tmp_path
    ):
        golden = (
            "**Global sections:** §1\n\n"
            "1. **M1 - A (Covers Contract §2).**\n"
            "2. **M2 - B.** No map.\n"
            "3. **M3 - C (Covers Contract §3).**\n"
        )
        seen = _wire(agent, OFFSET_CONTRACT, golden)
        await agent.execute(_xstate(tmp_path))
        assert seen[2] == ""
        assert "BETA-MARK" in seen[3] and "ALPHA-MARK" not in seen[3]


class TestSiblingCalls:
    async def test_check_phase2_results_receives_the_pinned_values(self, agent, tmp_path):
        _existing(tmp_path, 5)
        _wire(agent, golden=_plain_golden(2))
        gathered = [(6, "a"), (7, "b")]
        agent._run_phase2_generation = AsyncMock(return_value=gathered)
        agent._check_phase2_results = MagicMock()
        agent._append_carries = MagicMock()
        agent._warn_dropped_must_carries = MagicMock()
        agent._warn_absence_prescriptions = MagicMock()
        state = _xstate(tmp_path)
        await agent.execute(state)
        agent._check_phase2_results.assert_called_once()
        args = agent._check_phase2_results.call_args.args
        gen_args = agent._run_phase2_generation.call_args.args
        assert args[0] is gathered
        assert args[1] is gen_args[0]
        assert args[2] == 6
        assert args[3] == state["project_context"]
        assert len(gen_args) == 5 and gen_args[3] == 6

    async def test_the_strip_sweep_reads_the_whole_contract(self, agent, tmp_path, caplog):
        literal = 're.compile(r"@' + 'produces:\\s*x"'
        contract = f"## 1 A\nx = {literal})\n"
        _wire(agent, contract, _plain_golden(1))
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        strip = [w for w in _warnings(caplog) if w.startswith("The @produces strip")]
        assert strip == [
            "The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {literal}"
        ]

    async def test_a_code_span_casualty_in_an_unsliced_section_is_warned_once(
        self, agent, tmp_path, caplog
    ):
        line = f"Wrap ``{TAG}: a.py`` here"
        _wire(agent, f"## 1 A\n{line}\n", _plain_golden(1))
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert [w for w in _warnings(caplog) if "code span" in w] == [
            "The @produces strip alters a code span before the planner sees it (keep the tag "
            f"outside the span, or split the marker into two adjacent literals): {line}"
        ]

    async def test_the_three_absence_warnings_are_asserted_in_full(self, agent, tmp_path, caplog):
        pin = "The test asserts that run raises NotImplementedError."
        absence = "The module contains no stubs."
        scoped = "Verify no stub names appear for later milestones."
        _wire(agent, golden=_plain_golden(1), gen=lambda n: _gen_text(n, f"{pin}\n{absence}\n{scoped}\n"))
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _warnings(caplog) == [
            "Milestone 1 pins a placeholder body to NotImplementedError (the milestone that "
            f"fills it in will break the test): {pin}",
            "Milestone 1 prescribes an absence without the inspection-only marker (a test may "
            f"assert a later method is absent): {absence}",
            "Milestone 1 verifies a scoped absence (test it behaviourally; a source grep breaks "
            f"when a later milestone uses the name for another purpose): {scoped}",
        ]


def _drops(caplog):
    return [w for w in _warnings(caplog) if "drops a test its golden bullet names" in w]


DROP = "Milestone %d drops a test its golden bullet names (a must-carry the planner did not keep): %s"


class TestMustCarryAlignment:
    GOLDEN = (
        "1. **M1 - A.** Add `test_one`.\n"
        "2. **M2 - B.** Nothing named here.\n"
        "3. **M3 - C.** Add `test_three`.\n"
    )

    async def test_must_carry_positional_alignment_and_warnings(self, agent, tmp_path, caplog):
        _existing(tmp_path, 5)
        _wire(agent, golden=self.GOLDEN)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert agent._generate_milestone.call_count == 3
        assert _drops(caplog) == [DROP % (6, "test_one"), DROP % (8, "test_three")]
        assert (tmp_path / ".ai" / "milestones" / "MILESTONE_6.md").read_text().startswith(
            _gen_text(6).rstrip("\n")
        )

    async def test_a_name_in_the_wrong_milestone_does_not_count(self, agent, tmp_path, caplog):
        def gen(n):
            return _gen_text(n, "test_three\n" if n in (1, 2) else "test_one\n")

        _wire(agent, golden=self.GOLDEN, gen=gen)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _drops(caplog) == [DROP % (1, "test_one"), DROP % (3, "test_three")]

    async def test_the_map_is_keyed_before_finalize_renumbers(self, agent, tmp_path, caplog):
        golden = (
            "7. **M1 - A.** Add `test_one`.\n8. **M2 - B.** Plain.\n"
            "9. **M3 - C.** Add `test_three`.\n"
        )
        _wire(agent, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _drops(caplog) == [DROP % (1, "test_one"), DROP % (3, "test_three")]


class TestCarriedAppend:
    GOLDEN = (
        f"1. **M1 - A.** Must-carry (amendment #12) keep it. `{TAG}: a.py`\n"
        "2. **M2 - B.** Second.\n"
    )
    PREFIX = f"\n\n{engineering._CARRY_HEADING}\n\n{engineering._CARRY_PREAMBLE}\n\n"

    async def test_carried_text_is_appended_after_the_generation(self, agent, tmp_path, caplog):
        ms = _existing(tmp_path, 5)
        _wire(agent, golden=self.GOLDEN)
        with caplog.at_level(logging.INFO):
            await agent.execute(_xstate(tmp_path))
        text6 = (ms / "MILESTONE_6.md").read_text()
        head = _gen_text(6).rstrip("\n") + self.PREFIX
        assert text6.startswith(head)
        tail = text6[len(head):]
        assert tail.strip() == "1. **M1 - A.** Must-carry keep it."
        assert "amendment" not in tail and TAG not in tail
        assert (ms / "MILESTONE_7.md").read_text().endswith("2. **M2 - B.** Second.\n")
        assert (ms / "MILESTONE_5.md").read_text() == "old 5"
        assert (
            "Appended the directive's own text to 2 milestone file(s) under "
            "'## Carried from the directive'."
        ) in [r.getMessage() for r in caplog.records]

    async def test_a_plan_with_no_golden_appends_nothing(self, agent, tmp_path):
        _wire(agent, golden="", plan="1. **A**: x\n")
        await agent.execute(_xstate(tmp_path))
        assert (tmp_path / ".ai" / "milestones" / "MILESTONE_1.md").read_text() == _gen_text(1)

    async def test_an_unresolvable_carry_raises_before_the_lse_or_any_write(
        self, agent, tmp_path
    ):
        golden = "1. **M1 - A.** Body.\n   *Carry:* §9 1\n"
        _wire(agent, "## 1 A\nx\n", golden)
        with pytest.raises(RuntimeError, match="unresolvable reference"):
            await agent.execute(_xstate(tmp_path))
        assert agent._generate_milestone.call_count == 0
        assert not (tmp_path / ".ai" / "milestones").exists()

    async def test_the_drop_warning_reads_the_generation_not_the_carried_text(
        self, agent, tmp_path, caplog
    ):
        golden = "1. **M1 - A.** Add `test_gone`. The module contains no stubs.\n"
        _wire(agent, golden=golden)
        with caplog.at_level(logging.WARNING):
            await agent.execute(_xstate(tmp_path))
        assert _drops(caplog) == [DROP % (1, "test_gone")]
        assert not [w for w in _warnings(caplog) if "prescribes an absence" in w]
        assert "test_gone" in (tmp_path / ".ai" / "milestones" / "MILESTONE_1.md").read_text()

    async def test_the_archived_prompt_omits_the_carried_heading(self, agent, tmp_path):
        _wire(agent, golden=self.GOLDEN)
        await agent.execute(_xstate(tmp_path))
        prompt = (tmp_path / ".ai" / "synthesis" / "MILESTONE_1.prompt.md").read_text()
        assert engineering._CARRY_HEADING not in prompt
        assert engineering._CARRY_HEADING in (
            tmp_path / ".ai" / "milestones" / "MILESTONE_1.md"
        ).read_text()


class TestLogRegister:
    async def test_a_clean_run_logs_the_wrote_line(self, agent, tmp_path, caplog):
        _existing(tmp_path, 2)
        _wire(agent, golden=_plain_golden(2))
        with caplog.at_level(logging.INFO):
            await agent.execute(_xstate(tmp_path))
        records = _wrote_lines(caplog)
        assert [r.getMessage() for r in records] == [
            "LSE wrote 2 milestone file(s) starting at MILESTONE_3.md."
        ]

    async def test_a_failed_gather_logs_no_wrote_line(self, agent, tmp_path, caplog):
        _wire(agent, golden=_plain_golden(2))
        agent._generate_milestone = AsyncMock(side_effect=RuntimeError("x"))
        with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
            await agent.execute(_xstate(tmp_path))
        assert _wrote_lines(caplog) == []

    async def test_a_real_check_failure_logs_no_wrote_line(self, agent, tmp_path, caplog):
        _wire(agent, golden=_plain_golden(2))
        agent._run_phase2_generation = AsyncMock(return_value=[])
        with caplog.at_level(logging.INFO):
            with pytest.raises(RuntimeError, match="Missing expected milestone files"):
                await agent.execute(_xstate(tmp_path))
        assert _wrote_lines(caplog) == []

    async def test_an_append_failure_logs_no_wrote_line(self, agent, tmp_path, caplog):
        _wire(agent, golden=_plain_golden(2))
        agent._append_carries = MagicMock(side_effect=OSError("disk"))
        with caplog.at_level(logging.INFO), pytest.raises(OSError):
            await agent.execute(_xstate(tmp_path))
        assert _wrote_lines(caplog) == []
