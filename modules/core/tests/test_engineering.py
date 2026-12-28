"""Unit tests for LSEAgent construction, persona loading and plan methods."""
import ast
import inspect
import logging
import re
from pathlib import Path
from unittest import mock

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


@pytest.fixture
def blueprints(tmp_path, monkeypatch):
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text("PERSONA TEXT é", encoding="utf-8")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def agent(blueprints):
    with mock.patch.object(engineering, "get_default_gemini_model", return_value="gem-x"), \
            mock.patch.object(engineering.llm_factory, "create_llm_client") as factory:
        instance = LSEAgent()
    instance._factory = factory
    return instance


def test_lse_agent_init_config(blueprints):
    with mock.patch.object(engineering, "get_default_gemini_model", return_value="gem-x"), \
            mock.patch.object(engineering.llm_factory, "create_llm_client") as factory:
        instance = LSEAgent({"ignored": True})
    factory.assert_called_once_with(
        provider="google", model="gem-x", max_output_tokens=65536
    )
    assert instance._model == "gem-x"
    assert instance._llm is factory.return_value
    assert instance._persona == "PERSONA TEXT é"


def test_missing_model_raises_value_error(blueprints):
    with mock.patch.object(
        engineering, "get_default_gemini_model", side_effect=ValueError("no model")
    ), mock.patch.object(engineering.llm_factory, "create_llm_client") as factory:
        with pytest.raises(ValueError, match="no model"):
            LSEAgent()
    factory.assert_not_called()


def test_missing_persona_raises_naming_path(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"
    with mock.patch.object(engineering, "get_default_gemini_model", return_value="gem-x"), \
            mock.patch.object(engineering.llm_factory, "create_llm_client"):
        with pytest.raises(RuntimeError) as info:
            LSEAgent()
    assert str(info.value).startswith(f"LSE persona file not found: {expected}")


def test_load_lse_persona_reads_file(blueprints):
    assert _load_lse_persona() == "PERSONA TEXT é"


def test_load_lse_persona_ast_single_exit():
    tree = ast.parse(inspect.getsource(_load_lse_persona))
    nodes = list(ast.walk(tree))
    assert sum(isinstance(n, ast.Return) for n in nodes) == 1
    assert sum(isinstance(n, ast.Raise) for n in nodes) == 1


def test_module_logger_is_name_derived():
    assert engineering.logger is logging.getLogger(engineering.__name__)


def _is_placeholder(func) -> bool:
    body = list(func.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(
        getattr(body[0], "value", None), ast.Constant
    ) and isinstance(body[0].value.value, str):
        body = body[1:]  # docstring
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and (
        stmt.value.value is Ellipsis
    ):
        return True
    if isinstance(stmt, ast.Raise):
        exc = stmt.exc
        if isinstance(exc, ast.Call):
            exc = exc.func
        return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
    return False


def test_no_placeholder_function_bodies():
    tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
    funcs = [
        n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    assert funcs
    assert [f.name for f in funcs if _is_placeholder(f)] == []


class TestSharedHelpers:
    def test_directive_path(self, agent):
        state = {"metadata": {"directive_path": "/a/b/dir.md"}}
        assert agent._directive_path(state) == Path("/a/b/dir.md")

    def test_sidecar(self, agent):
        assert agent._sidecar(Path("/a/b/dir.md"), ".plan.md") == Path("/a/b/dir.plan.md")


def test_normalize_section_id():
    assert _normalize_section_id(" § 4.7.1 ") == "4.7.1"
    assert _normalize_section_id("§§4.1") == "4.1"
    assert _normalize_section_id("4.2") == "4.2"


class TestExtractGoldenPath:
    def test_extracts_body(self):
        text = "# T\n## Distilled Wisdom (x)\n### Golden Path\nstep 1\nstep 2\n## Other\nz\n"
        assert _extract_golden_path(text) == "step 1\nstep 2"

    def test_missing_wisdom(self):
        assert _extract_golden_path("# T\n### Golden Path\nbody\n") is None

    def test_golden_path_outside_wisdom_ignored(self):
        text = "## Distilled Wisdom\nintro\n## Later\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Next\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_h1_terminates_body(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n"
        assert _extract_golden_path(text) == "body"

    def test_h4_does_not_terminate(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n"
        assert _extract_golden_path(text) == "body\n#### Sub\nmore"

    def test_heading_right_after_golden_path_ends_body(self):
        text = "## Distilled Wisdom\n### Golden Path\n### Pitfalls\nx\n"
        assert _extract_golden_path(text) is None


class TestGeneratePlan:
    async def test_prompt_assembly_three_sections_in_order(self, agent):
        agent._llm.generate = mock.AsyncMock(return_value=mock.Mock(text="1. A"))
        out = await agent._generate_plan({"directive": "DIRECTIVE BODY"})
        assert out == "1. A"
        system, human = agent._llm.generate.call_args.args
        assert system == "PERSONA TEXT é"
        positions = [
            human.index("# Directive Content"),
            human.index("# Supplementary Context"),
            human.index("# Output Instructions"),
        ]
        assert positions == sorted(positions)
        assert "DIRECTIVE BODY" in human[positions[0]:positions[1]]
        assert engineering._PLANNING_FORMAT_OVERRIDE in human[positions[1]:positions[2]]
        assert "List each milestone as: N. **MN - Title**: Brief description of scope." in (
            human[positions[2]:]
        )

    async def test_logs_planning_mode_at_info(self, agent, caplog):
        agent._llm.generate = mock.AsyncMock(return_value=mock.Mock(text="x"))
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._generate_plan({"directive": "d"})
        records = [
            r for r in caplog.records
            if r.getMessage() == "Generating milestone plan in planning mode."
        ]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].name == engineering.__name__

    async def test_log_precedes_llm_call(self, agent, caplog):
        seen = []

        async def generate(system, prompt):
            seen.append([r.getMessage() for r in caplog.records])
            return mock.Mock(text="x")

        agent._llm.generate = generate
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._generate_plan({"directive": "d"})
        assert "Generating milestone plan in planning mode." in seen[0]


class TestParsePlan:
    def test_em_dash(self):
        assert _parse_plan("1. Title — Scope") == [(1, "Title", "Scope")]

    def test_en_dash(self):
        assert _parse_plan("2. Title – Scope") == [(2, "Title", "Scope")]

    def test_colon_space(self):
        assert _parse_plan("3. Title: Scope") == [(3, "Title", "Scope")]

    def test_bare_hyphen_not_separator(self):
        assert _parse_plan("4. M4 - Title") == [(4, "M4 - Title", "")]

    def test_first_separator_split(self):
        assert _parse_plan("1. A: b: c — d") == [(1, "A", "b: c — d")]

    def test_marker_stripping(self):
        assert _parse_plan("-1. A — a\n**2. B** — b\n- 3. C — c") == [(3, "C", "c")]
        assert _parse_plan("* 5. E — e") == [(5, "E", "e")]

    def test_bold_stripping_wrapped_separator(self):
        assert _parse_plan("12. **M12 - Derive: Sidecars and routing.**") == [
            (12, "M12 - Derive", "Sidecars and routing.")
        ]

    def test_bold_title_then_colon(self):
        assert _parse_plan("1. **M1 - A**: a") == [(1, "M1 - A", "a")]

    def test_non_entry_lines_not_joined(self):
        text = "Here is the plan:\n\n1. **M1 - A**: a\n\nThat is all.\n"
        assert _parse_plan(text) == [(1, "M1 - A", "a")]

    def test_continuation_lines_not_joined(self):
        assert _parse_plan("1. A: a\n   more scope\nplain text") == [(1, "A", "a")]

    def test_indented_sublists_ignored(self):
        text = "1. A: a\n  2. B: b\n\t3. C: c\n    4. D: d\n5. E: e"
        assert _parse_plan(text) == [(1, "A", "a"), (5, "E", "e")]

    def test_empty(self):
        assert _parse_plan("") == []
        assert _parse_plan("no entries here") == []


# --- M11: _render_milestone_prompt, _PROMPT_CONTRACT, produces-tag stripping ---------------

_P = "@" "produces:"  # split so the strip cannot cut this test file's own literals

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

_EXPECTED_PRECEDENCE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)

_EXPECTED_ARITY = [
    ("Acceptance-criteria lists (§7.1)", "do NOT rewrite them into new per-milestone criteria"),
    ("Numbered case-ladders", "do NOT merge branches whose outcomes coincide"),
    ("Test-coverage enumerations", "do NOT compress it to a sentence"),
    ("Tables and file inventories", "reproduce EVERY ROW, even when only VERIFYING the listed items"),
]


def _expected_human(num, title, desc, plan, excerpt):
    context = f"Milestone Number: {num}\nMilestone Title: {title}\nMilestone Description: {desc}\n"
    if excerpt:
        context += (
            "\n## Contract\n\n"
            "In-scope Contract Excerpt — the authoritative source for every prescription below:\n\n"
            "```markdown\n" + excerpt + "\n```\n\n" + _EXPECTED_PRECEDENCE + "\n"
        )
    return (
        "# Directive Content\n\n" + plan + "\n\n# Supplementary Context\n\n" + context + "\n"
        "# Output Instructions\n\n"
        f"Generate the complete technical specification for Milestone {num} ({title}).\n\n"
        + _EXPECTED_PROMPT_CONTRACT
    )


class TestPromptConstants:
    def test_prompt_contract_equals_literal(self):
        assert engineering._PROMPT_CONTRACT == _EXPECTED_PROMPT_CONTRACT

    def test_precedence_rule_equals_literal(self):
        assert engineering._PRECEDENCE_RULE == _EXPECTED_PRECEDENCE

    @pytest.mark.parametrize("surface,half", _EXPECTED_ARITY)
    def test_arity_surface_single_line_with_second_half(self, surface, half):
        lines = [
            ln for ln in engineering._PROMPT_CONTRACT.splitlines()
            if ln.startswith("- ") and surface in ln
        ]
        assert len(lines) == 1
        assert half in lines[0]

    def test_produces_tag_re_pattern_and_sub(self):
        assert engineering._PRODUCES_TAG_RE.pattern == r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"
        assert engineering._PRODUCES_TAG_RE.sub("", "x @" "produces: SD-03/x[1] y") == "x y"

    def test_other_regex_patterns(self):
        assert engineering._WRAPPED_PRODUCES_TAG_RE.pattern == (
            r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
        )
        assert engineering._PARENTHESIZED_TAGS_RE.pattern == (
            r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)"
        )
        assert engineering._EMPTY_LIST_ITEM_RE.pattern == r"^\s*(?:[-*+]|\d+\.)?\s*$"


class TestStripProducesTags:
    def test_no_tag_returns_input_untouched(self):
        text = "a  \n\t- b \n"
        assert engineering._strip_produces_tags(text) == text

    def test_orphan_list_items_dropped(self):
        text = f"keep\n- {_P} SD-01/a\n1. {_P} SD-02/b\nend"
        assert engineering._strip_produces_tags(text) == "keep\nend"

    @pytest.mark.parametrize(
        "text,expected",
        [
            (f"a guard ({_P} SD-01/x). A default\n", "a guard. A default\n"),
            (f"call ({_P} A/b {_P} C/d), then\n", "call, then\n"),
            (f"x ({_P} A/b and more)\n", "x (and more)\n"),
            (f"f() (see 4) {_P} A/b\n", "f() (see 4)\n"),
            (f"keep\n   ({_P} A/b)\nend\n", "keep\nend\n"),
            (f"a guard ({_P} SD-01/x ). End\n", "a guard. End\n"),
            (f"a guard (\x60{_P} A/b\x60, \x60{_P} C/d\x60). End\n", "a guard. End\n"),
        ],
    )
    def test_parenthesized_cases(self, text, expected):
        assert engineering._strip_produces_tags(text) == expected

    @pytest.mark.parametrize(
        "text,expected",
        [
            (f"text\n{_P}\nSD-03/x.y\nmore", "text\n\n\nmore"),
            (f"- {_P}\nSD-03/x.y\nnext\n", "-\n\nnext\n"),
            (f"Keep the rule. {_P}\nSD-03/x.y\nnext\n", "Keep the rule.\n\nnext\n"),
        ],
    )
    def test_wrapped_cases(self, text, expected):
        assert engineering._strip_produces_tags(text) == expected

    def test_literal_backtick_mention_unchanged(self):
        text = f"ends in \x60{_P}\x60\nNext words stay.\n"
        assert engineering._strip_produces_tags(text) == text

    def test_incident_tag_after_produces_tag_kept(self):
        text = f"Do the thing {_P} SD-01/a (@incident: cde-41-6 sweep)\n"
        out = engineering._strip_produces_tags(text)
        assert out == "Do the thing (@incident: cde-41-6 sweep)\n"
        assert "SD-01/a" not in out

    def test_same_line_incident_after_prescription(self):
        text = f"Use `foo()` {_P} SD-01/a then @incident: cde-41-6 done\n"
        out = engineering._strip_produces_tags(text)
        assert "Use `foo()`" in out and "then @incident: cde-41-6 done" in out
        assert _P not in out and "SD-01/a" not in out

    def test_untagged_lines_byte_for_byte(self):
        text = f"Prose line {_P} SD-01/a here\n```\ncode  \t\n  more\t \n```\n"
        out = engineering._strip_produces_tags(text)
        assert out == "Prose line here\n```\ncode  \t\n  more\t \n```\n"

    def test_crlf_newline_preserved(self):
        assert engineering._strip_produces_tags(f"a {_P} X/y\r\nb\r\n") == "a\r\nb\r\n"


class TestRenderMilestonePrompt:
    def test_returns_persona_and_nonempty_excerpt_literal(self, agent):
        system, human = agent._render_milestone_prompt(3, "Title", "Desc", "PLAN", "EXCERPT")
        assert system == agent._persona == "PERSONA TEXT é"
        assert human == _expected_human(3, "Title", "Desc", "PLAN", "EXCERPT")
        assert "```markdown\nEXCERPT\n```\n\n" + _EXPECTED_PRECEDENCE + "\n" in human

    def test_empty_excerpt_literal(self, agent):
        _, human = agent._render_milestone_prompt(3, "Title", "Desc", "PLAN")
        assert human == _expected_human(3, "Title", "Desc", "PLAN", "")
        for absent in ("## Contract", "In-scope Contract Excerpt", "```", "Precedence Rule"):
            assert absent not in human

    def test_four_critical_blocks_and_bodies(self, agent):
        _, human = agent._render_milestone_prompt(1, "T", "D", "P")
        for header in (
            "VERBATIM FIDELITY (CRITICAL)",
            "AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
            "BINARY PROHIBITION SURFACES (CRITICAL)",
            "ENUMERATION-ARITY PRESERVATION (CRITICAL)",
        ):
            assert header in human
        for body in ("exception class names", "amendment provenance", "rejected alternative"):
            assert body in human
        for surface, half in _EXPECTED_ARITY:
            assert surface in human and half in human

    def test_human_content_ends_with_prompt_contract(self, agent):
        for excerpt in ("", "X"):
            _, human = agent._render_milestone_prompt(1, "T", "D", "P", excerpt)
            assert human.endswith(engineering._PROMPT_CONTRACT)

    def test_plan_section_holds_one_contract_header(self, agent):
        plan = "## VERBATIM FIDELITY (CRITICAL)\nplan copy"
        _, content = agent._render_milestone_prompt(1, "T", "D", plan, "E")
        section = content[: content.index("# Supplementary Context")]
        assert section.count("## VERBATIM FIDELITY (CRITICAL)") == 1
        assert content.count("## VERBATIM FIDELITY (CRITICAL)") == 2

    def test_pure_no_io_no_llm(self, agent):
        agent._llm.generate = mock.AsyncMock()
        boom = mock.Mock(side_effect=AssertionError("I/O attempted"))
        with mock.patch.object(Path, "read_text", boom), \
                mock.patch.object(Path, "write_text", boom), \
                mock.patch("builtins.open", boom):
            result = agent._render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")
        assert isinstance(result, tuple) and len(result) == 2
        agent._llm.generate.assert_not_called()
        boom.assert_not_called()

    def test_fixture_a_tags_stripped_incidents_kept(self, agent):
        plan = (
            f"Plan rule X holds {_P} SD-01/plan-id and @incident: cde-1-1 plan-note\n"
            "- plain plan bullet\n"
        )
        excerpt = (
            f"Contract rule Y holds {_P} SD-02/excerpt-id then @incident: cde-2-2 excerpt-note\n"
        )
        _, human = agent._render_milestone_prompt(1, "T", "D", plan, excerpt)
        assert _P not in human
        assert "SD-01/plan-id" not in human and "SD-02/excerpt-id" not in human
        assert "@incident: cde-1-1" in human and "@incident: cde-2-2" in human
        assert "Plan rule X holds" in human and "Contract rule Y holds" in human
        assert "and @incident: cde-1-1 plan-note" in human
        assert "then @incident: cde-2-2 excerpt-note" in human

    def test_fixture_b_wrapped_tag_in_excerpt(self, agent):
        excerpt = f"Reproduce the literal {_P}\nSD-09/wrapped.id\nnext prescription\n"
        _, human = agent._render_milestone_prompt(1, "T", "D", "PLAN", excerpt)
        assert "@" "produces" not in human
        assert "SD-09/wrapped.id" not in human
        assert "Reproduce the literal" in human and "next prescription" in human

    def test_fixture_c_literal_mention_survives(self, agent):
        excerpt = f"Tags look like \x60{_P}\x60\nProse after the mention.\n"
        _, human = agent._render_milestone_prompt(1, "T", "D", "PLAN", excerpt)
        assert f"Tags look like \x60{_P}\x60\nProse after the mention.\n" in human


WISDOM = "# T\n## Distilled Wisdom\n### Golden Path\nstep 1\nstep 2\n## Other\nz\n"


def _state(directive, path):
    return {"directive": directive, "metadata": {"directive_path": str(path)}}


def _no_llm(agent):
    agent._llm.generate = mock.AsyncMock(side_effect=AssertionError("LLM must not be called"))


def _msgs(caplog):
    return [r.getMessage() for r in caplog.records if r.name == engineering.__name__]


class TestDeriveStage65Sidecars:
    async def test_missing_metadata_key_raises_value_error(self, agent):
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars({"directive": "x"})

    async def test_an_absent_directive_path_raises_before_any_tier(self, agent):
        _no_llm(agent)
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars(
                {"directive": WISDOM, "metadata": {"directive_path": ""}}
            )
        agent._llm.generate.assert_not_called()

    async def test_missing_metadata_directive_path_key_raises_value_error(self, agent):
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars({"directive": "x", "metadata": {}})

    async def test_missing_directive_key_raises_key_error_first(self, agent, tmp_path):
        with pytest.raises(KeyError):
            await agent._derive_stage65_sidecars({"metadata": {"directive_path": ""}})
        with pytest.raises(KeyError):
            await agent._derive_stage65_sidecars({})

    async def test_d3_sd_class_without_golden_raises(self, agent, tmp_path):
        _no_llm(agent)
        path = tmp_path / "SD_01_Demo.md"
        path.write_text("x", encoding="utf-8")
        (tmp_path / "SD_01_Demo.frozen.md").write_text("f", encoding="utf-8")
        with pytest.raises(RuntimeError) as info:
            await agent._derive_stage65_sidecars(_state(WISDOM, path))
        assert "SD_01_Demo.golden.md" in str(info.value)
        assert "Framework Architect close packet" in str(info.value)
        agent._llm.generate.assert_not_called()

    async def test_d3_does_not_log_tier_lines(self, agent, tmp_path, caplog):
        path = tmp_path / "SD_02_X.md"
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            with pytest.raises(RuntimeError):
                await agent._derive_stage65_sidecars(_state(WISDOM, path))
        assert not [m for m in _msgs(caplog) if m.startswith("Stage 6.5 Tier")]

    async def test_d3_satisfied_by_golden_sidecar(self, agent, tmp_path):
        path = tmp_path / "SD_01_Demo.md"
        (tmp_path / "SD_01_Demo.golden.md").write_text("G", encoding="utf-8")
        assert await agent._derive_stage65_sidecars(_state("d", path)) == ("", "G", "G")

    async def test_non_sd_hyphenated_falls_through_to_tier_5(self, agent, tmp_path):
        agent._llm.generate = mock.AsyncMock(return_value=mock.Mock(text="PLAN"))
        path = tmp_path / "SD-DOCS.md"
        result = await agent._derive_stage65_sidecars(_state("no golden", path))
        assert result == ("", "", "PLAN")

    async def test_non_sd_falls_through_to_tier_4(self, agent, tmp_path):
        _no_llm(agent)
        path = tmp_path / "SD-DOCS.md"
        result = await agent._derive_stage65_sidecars(_state(WISDOM, path))
        assert result == ("", "", "step 1\nstep 2")

    async def test_tier_3_returns_golden_twice_and_logs(self, agent, tmp_path, caplog):
        _no_llm(agent)
        path = tmp_path / "FEATURE_1.md"
        golden = tmp_path / "FEATURE_1.golden.md"
        contract = tmp_path / "FEATURE_1.contract.md"
        golden.write_text("GOLDEN", encoding="utf-8")
        contract.write_text("CONTRACT", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            result = await agent._derive_stage65_sidecars(_state(WISDOM, path))
        assert result == ("CONTRACT", "GOLDEN", "GOLDEN")
        assert _msgs(caplog) == [
            f"Stage 6.5: loaded contract sidecar {contract}.",
            f"Stage 6.5 Tier 3: routing on golden path sidecar {golden}.",
        ]
        assert all(r.levelno == logging.INFO for r in caplog.records)

    async def test_tier_3_wins_over_embedded(self, agent, tmp_path):
        path = tmp_path / "F.md"
        (tmp_path / "F.golden.md").write_text("G", encoding="utf-8")
        assert await agent._derive_stage65_sidecars(_state(WISDOM, path)) == ("", "G", "G")

    async def test_tier_4_keeps_contract_no_llm_and_logs(self, agent, tmp_path, caplog):
        _no_llm(agent)
        path = tmp_path / "FEATURE_1.md"
        (tmp_path / "FEATURE_1.contract.md").write_text("CONTRACT", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            result = await agent._derive_stage65_sidecars(_state(WISDOM, path))
        assert result == ("CONTRACT", "", "step 1\nstep 2")
        assert f"Stage 6.5 Tier 4: routing on the embedded Golden Path in {path.name}." in (
            _msgs(caplog)
        )
        assert not [m for m in _msgs(caplog) if "Tier 3" in m or "Tier 5" in m]
        agent._llm.generate.assert_not_called()

    async def test_tier_5_calls_plan_and_logs(self, agent, tmp_path, caplog):
        agent._llm.generate = mock.AsyncMock(return_value=mock.Mock(text="PLAN"))
        path = tmp_path / "FEATURE_1.md"
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            result = await agent._derive_stage65_sidecars(_state("plain", path))
        assert result == ("", "", "PLAN")
        assert f"Stage 6.5 Tier 5: no golden path for {path.name}; generating a plan." in (
            _msgs(caplog)
        )
        agent._llm.generate.assert_awaited_once()

    async def test_tier_5_keeps_contract(self, agent, tmp_path):
        agent._llm.generate = mock.AsyncMock(return_value=mock.Mock(text="PLAN"))
        path = tmp_path / "FEATURE_1.md"
        (tmp_path / "FEATURE_1.contract.md").write_text("CONTRACT", encoding="utf-8")
        result = await agent._derive_stage65_sidecars(_state("plain", path))
        assert result == ("CONTRACT", "", "PLAN")

    async def test_contract_log_absent_without_contract(self, agent, tmp_path, caplog):
        _no_llm(agent)
        path = tmp_path / "F.md"
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(_state(WISDOM, path))
        assert not [m for m in _msgs(caplog) if "loaded contract sidecar" in m]

    async def test_directive_string_is_content_not_a_path(self, agent, tmp_path):
        golden_file = tmp_path / "other.md"
        golden_file.write_text(WISDOM, encoding="utf-8")
        agent._llm.generate = mock.AsyncMock(return_value=mock.Mock(text="PLAN"))
        path = tmp_path / "FEATURE_1.md"
        real_path = engineering.Path
        seen = []

        class SpyPath(type(real_path())):
            def __new__(cls, *args, **kwargs):
                seen.extend(str(a) for a in args)
                return super().__new__(cls, *args, **kwargs)

        with mock.patch.object(engineering, "Path", SpyPath):
            result = await agent._derive_stage65_sidecars(_state(str(golden_file), path))
        assert result == ("", "", "PLAN")
        assert str(golden_file) not in seen
        assert str(path) in seen

    async def test_directive_path_file_never_read_for_text(self, agent, tmp_path):
        _no_llm(agent)
        path = tmp_path / "FEATURE_1.md"
        path.write_text("# no golden path here\n", encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("read")):
            result = await agent._derive_stage65_sidecars(_state(WISDOM, path))
        assert result == ("", "", "step 1\nstep 2")
        agent._llm.generate.assert_not_called()

    async def test_utf8_sidecars_decoded(self, agent, tmp_path, monkeypatch):
        # A non-UTF-8 locale default would garble these without an explicit encoding.
        path = tmp_path / "F.md"
        (tmp_path / "F.contract.md").write_bytes("§ — →".encode("utf-8"))
        (tmp_path / "F.golden.md").write_bytes("1. § — → go".encode("utf-8"))
        seen = []
        original = Path.read_text

        def spy(self, *args, **kwargs):
            seen.append(kwargs.get("encoding"))
            return original(self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", spy):
            result = await agent._derive_stage65_sidecars(_state("d", path))
        assert result == ("§ — →", "1. § — → go", "1. § — → go")
        assert seen == ["utf-8", "utf-8"]


# --------------------------------------------------------------------------
# Milestone 13: _mask_code, _tokenize_section_list, _compute_scope_map
# --------------------------------------------------------------------------
from app.core.agents.engineering import (  # noqa: E402
    _COVERAGE_MAP_RE,
    _mask_code,
    _tokenize_section_list,
)

NO_MAPS_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one — add coverage maps to the golden path to enable scoping."
)


def _scope(golden, plan=None, contract="c"):
    return LSEAgent._compute_scope_map(None, plan if plan is not None else [], contract, golden)


def _map_golden(payload, globals_line="**Global sections:** §1\n"):
    return f"{globals_line}1. B (Covers Contract {payload})\n"


def test_mask_code_fenced_blocks_and_inline_spans():
    text = "## 1 A\n```\n## 2 B\n```\n"
    assert _mask_code(text) == "## 1 A\n   \n      \n   \n"
    assert _mask_code("## 1 A\n```\n## 2 B\n") == "## 1 A\n   \n      \n"
    inline = "a `b` c ``dd`` f\n"
    masked = _mask_code(inline)
    assert len(masked) == len(inline)
    assert masked == "a " + " " * 3 + " c " + " " * 6 + " f\n"
    assert _mask_code("~~~\n## 2 B\n~~~\n") == "~~~\n## 2 B\n~~~\n"
    assert _mask_code("  ```py\nx\n  ```\ny") == "       \n \n     \ny"


def test_mask_code_unpaired_backtick():
    text = "one ` unpaired\ntwo `code` here\n"
    masked = _mask_code(text)
    assert masked == "one ` unpaired\ntwo        here\n"


@pytest.mark.parametrize("contract", ["", "  \n"])
def test_empty_contract_returns_empty_without_warning(agent, contract, caplog):
    golden = "1. A (Covers Contract §2)\n"
    with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
        assert agent._compute_scope_map([], contract, golden) == {}
    assert caplog.records == []


def test_no_coverage_maps_falls_back_with_verbatim_warning(agent, caplog):
    with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
        assert agent._compute_scope_map([], "c", "1. plain\n") == {}
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        NO_MAPS_WARNING
    ]


def test_marker_without_payload_and_code_only_maps_fall_back(agent, caplog):
    for golden in (
        "1. A (Covers Contract )\n",
        "1. A `(Covers Contract §2)`\n",
        "```\n1. A (Covers Contract §2)\n```\n",
    ):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            assert agent._compute_scope_map([], "c", golden) == {}
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
            NO_MAPS_WARNING
        ]


@pytest.mark.parametrize(
    "header",
    [
        "",
        "**Global sections:**\n",
        "**Global sections:**  \n",
        "**Global sections:** `§1`\n",
        "```\n**Global sections:** §1\n```\n",
    ],
)
def test_missing_global_sections_raises_runtime_error(agent, header):
    with pytest.raises(RuntimeError, match=r"no '\*\*Global sections:\*\*' header"):
        agent._compute_scope_map([], "c", header + "1. A (Covers Contract §2)\n")


def test_empty_contract_with_maps_and_no_header_does_not_raise(agent):
    assert agent._compute_scope_map([], "", "1. A (Covers Contract §2)\n") == {}


def test_globals_plus_separator_leads_every_list(agent):
    golden = (
        "**Global sections:** §1 + §2\n"
        "1. A (Covers Contract §3)\n"
        "2. B (Covers Contract §4)\n"
    )
    assert agent._compute_scope_map([], "c", golden) == {1: ["1", "2", "3"], 2: ["1", "2", "4"]}


def test_ranged_globals_header(agent):
    golden = _map_golden("§9", "**Global sections:** §1-§3 + §6\n")
    assert agent._compute_scope_map([], "c", golden) == {1: ["1", "2", "3", "6", "9"]}


def test_coverage_map_plus_and_comma_separators(agent):
    result = agent._compute_scope_map([], "c", _map_golden("§4.8.1 + §4.8.2, §4.10"))
    assert result == {1: ["1", "4.8.1", "4.8.2", "4.10"]}


def test_plus_joins_plain_id_and_dash_range(agent):
    result = agent._compute_scope_map([], "c", _map_golden("§4.6 + §4.7.1-4.7.3"))
    assert result == {1: ["1", "4.6", "4.7.1", "4.7.2", "4.7.3"]}


def test_empty_chunks_yield_no_ids(agent):
    golden = "**Global sections:** §1 ++ , §2 ,\n1. B (Covers Contract §4.3 ++ ,)"
    assert agent._compute_scope_map([], "c", golden) == {1: ["1", "2", "4.3"]}


def test_range_expansion():
    assert _tokenize_section_list("§1-§3") == ["1", "2", "3"]
    assert _tokenize_section_list("§4–6") == ["4", "5", "6"]
    assert _tokenize_section_list("§4.7.1-3") == ["4.7.1", "4.7.2", "4.7.3"]
    assert _tokenize_section_list("§4.7.1–4.7.3") == ["4.7.1", "4.7.2", "4.7.3"]
    assert _tokenize_section_list("§4.7.1-4.7.3") == ["4.7.1", "4.7.2", "4.7.3"]


def test_en_dash_separator(agent):
    result = agent._compute_scope_map([], "c", _map_golden("§4–6"))
    assert result == {1: ["1", "4", "5", "6"]}


def test_em_dash_separator(agent):
    result = agent._compute_scope_map([], "c", _map_golden("§4.7.1—4.7.3"))
    assert result == {1: ["1", "4.7.1", "4.7.2", "4.7.3"]}


@pytest.mark.parametrize(
    "payload, expected",
    [
        ("§4.7-§5.2", ["4.7", "5.2"]),
        ("§4-5.2", ["4", "5.2"]),
        ("§4.3.1-4.4", ["4.3.1", "4.4"]),
        ("§4.7.3-4.7.1", ["4.7.3", "4.7.1"]),
        ("§4.1-4.2-4.3", ["4.1", "4.2", "4.3"]),
        ("§4-", ["4"]),
        ("§2 — always in scope", ["2", "always in scope"]),
        ("see note — later", ["see note", "later"]),
        ("§4.1 re-run", ["4.1 re", "run"]),
    ],
)
def test_malformed_and_non_id_dash_chunks_yield_both_parts(payload, expected):
    assert _tokenize_section_list(payload) == expected


def test_non_dash_prose_chunk_yields_nothing():
    assert _tokenize_section_list("see note") == []


def test_bare_section_symbol_keeps_empty_token(agent):
    result = agent._compute_scope_map([], "c", _map_golden("§4.1–§"))
    assert result == {1: ["1", "4.1", ""]}


def test_present_but_empty_map_registers_ordinal(agent):
    assert agent._compute_scope_map([], "c", _map_golden("see note")) == {1: ["1"]}


def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(agent):
    golden = "**Global sections:** §1\n1. A (Covers Contract §2,\n   §3)\n"
    assert _COVERAGE_MAP_RE.search(golden) is not None
    assert agent._compute_scope_map([], "contract", golden) == {}


def test_indented_lines_and_continuations(agent):
    golden = (
        "**Global sections:** §1\n"
        "1. **M1**\n"
        "   continuation (Covers Contract §4.1)\n"
        "   2. indented (Covers Contract §4.2)\n"
    )
    assert agent._compute_scope_map([], "c", golden) == {1: ["1", "4.1", "4.2"]}


def test_only_bullet_lines_change_the_owning_ordinal(agent):
    golden = (
        "**Global sections:** §1\n(Covers Contract §9)\n1. First\n"
        "   continued (Covers Contract §2)\n## Heading\n   more (Covers Contract §3)\n"
        "2. No marker here\n3. Third (Covers Contract §4)\n"
    )
    assert agent._compute_scope_map([], "c", golden) == {1: ["1", "2", "3"], 3: ["1", "4"]}


def test_only_first_globals_header_is_read(agent):
    golden = "**Global sections:** §1\n**Global sections:** §9\n1. B (Covers Contract §2)"
    assert agent._compute_scope_map([], "c", golden) == {1: ["1", "2"]}


def test_globals_first_then_declaration_order_deduplicated_never_sorted(agent):
    golden = "**Global sections:** §5 + §2 + §5\n1. A (Covers Contract §9 + §2 + §3 + §9)\n"
    assert agent._compute_scope_map([], "c", golden) == {1: ["5", "2", "9", "3"]}


def test_per_milestone_scope_set_isolation(agent):
    golden = (
        "**Global sections:** §1\n"
        "1. A (Covers Contract §4.1 + §4.2)\n"
        "2. B (Covers Contract §5.1)\n"
    )
    result = agent._compute_scope_map([], "c", golden)
    assert result == {1: ["1", "4.1", "4.2"], 2: ["1", "5.1"]}
    assert not {"5.1"} & set(result[1])
    assert not {"4.1", "4.2"} & set(result[2])


def test_ordinal_is_golden_numbering(agent):
    golden = "**Global sections:** §1\n7. A (Covers Contract §2)\n"
    assert agent._compute_scope_map([], "c", golden) == {7: ["1", "2"]}


def test_code_masked_structures_are_not_structure(agent):
    quoted = (
        "**Global sections:** §1\n"
        "1. A (Covers Contract §4.3) quotes `   2. indented (Covers Contract §4.2)`\n"
    )
    assert agent._compute_scope_map([], "c", quoted) == {1: ["1", "4.3"]}
    fenced = (
        "**Global sections:** §1\n1. A\n```\n2. example (Covers Contract §4.2)\n```\n"
        "   after (Covers Contract §4.4)\n"
    )
    assert agent._compute_scope_map([], "c", fenced) == {1: ["1", "4.4"]}
    fenced_header = (
        "```\n**Global sections:** §9\n```\n**Global sections:** §1\n"
        "1. A (Covers Contract §2)\n"
    )
    assert agent._compute_scope_map([], "c", fenced_header) == {1: ["1", "2"]}
    unpaired = (
        "**Global sections:** §1\n1. one ` unpaired\n2. has `code` (Covers Contract §2)\n"
    )
    assert agent._compute_scope_map([], "c", unpaired) == {2: ["1", "2"]}


def test_logs_scope_map_summary(agent, caplog):
    golden = (
        "**Global sections:** §1-§3\n"
        "1. A (Covers Contract §4)\n2. B (Covers Contract §5)\n3. C no map\n"
    )
    with caplog.at_level(logging.INFO, logger=engineering.logger.name):
        agent._compute_scope_map([], "c", golden)
    assert (
        "Stage 6.5: computed a scope map for 2 milestone(s) over 3 global section(s)."
        in [r.getMessage() for r in caplog.records]
    )


def test_logs_uncovered_plan_ordinals_in_plan_order(agent, caplog):
    golden = "**Global sections:** §1\n1. A (Covers Contract §2)\n"
    with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
        agent._compute_scope_map([(3, "x", ""), (1, "y", ""), (2, "z", "")], "c", golden)
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert messages == [
        "Stage 6.5: plan entries [3, 2] carry no coverage map and are generated "
        "from plan context alone."
    ]
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
        result = agent._compute_scope_map([(1, "y", "")], "c", golden)
    assert result == {1: ["1", "2"]}
    assert not [r for r in caplog.records if "carry no coverage map" in r.getMessage()]


@pytest.mark.parametrize("plan", [None, [5, (1, "a"), ("x", "b"), (), [None]], "12"])
def test_plan_entries_read_tolerantly(agent, plan):
    golden = "**Global sections:** §1\n1. A (Covers Contract §2)\n"
    assert agent._compute_scope_map(plan, "c", golden) == {1: ["1", "2"]}


def test_scope_map_not_filtered_by_plan_entries(agent):
    golden = "**Global sections:** §1\n1. A (Covers Contract §2)\n4. D (Covers Contract §3)\n"
    assert set(agent._compute_scope_map([(1, "a", "")], "c", golden)) == {1, 4}


# --- _slice_to_excerpts (M14) ---

_EIGHT = "## 1 A\na\n## 2 B\nb\n## 3 C\nc\n## 4 D\nd\n## 5 E\ne\n## 6 F\nf\n## 7 G\ng\n## 8 H\nh\n"


def test_contract_heading_regex_literal():
    assert engineering._CONTRACT_HEADING_RE.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
    assert engineering._CONTRACT_HEADING_RE.flags & re.MULTILINE


def test_per_milestone_section_isolation(agent):
    contract = "## 1 One\nMARK_ONE\n## 2 Two\nMARK_TWO\n"
    out = agent._slice_to_excerpts({1: ["1"], 2: ["§2"]}, contract)
    assert out == {1: "## 1 One\nMARK_ONE", 2: "## 2 Two\nMARK_TWO"}
    assert "MARK_TWO" not in out[1] and "MARK_ONE" not in out[2]


def test_an_unnumbered_heading_is_not_a_span_boundary(agent):
    contract = "## 1 A\na\n## Appendix\nap\n### Notes\nn\n## 2 B\nb\n"
    out = agent._slice_to_excerpts({1: ["1"]}, contract)
    assert out[1] == "## 1 A\na\n## Appendix\nap\n### Notes\nn"


def test_ancestor_intro_included_without_unlisted_siblings(agent):
    contract = (
        "## 4 E\ne\n"
        "### 4.3 S\ns\n"
        "#### 4.3.4 C\nc\n"
        "### Notes\nnote body\n"
        "#### 4.3.4.1 M\nm\n"
        "#### 4.3.4.2 L\nl\n"
        "#### 4.3.4.3 N\nn\n"
        "## 7 G\ng\n"
    )
    out = agent._slice_to_excerpts({1: ["§4.3.4.2"]}, contract)
    assert out[1] == (
        "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n### Notes\nnote body"
        "\n\n#### 4.3.4.2 L\nl"
    )


def test_same_level_child_ends_a_span(agent):
    contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"
    assert agent._slice_to_excerpts({1: ["4.3.4"]}, contract) == {1: "#### 4.3.4 A\na"}


def test_deeper_child_is_inside_parent_span(agent):
    contract = "## 1 A\na\n### 1.1 B\nb\n## 2 C\nc\n"
    assert agent._slice_to_excerpts({1: ["1"]}, contract)[1] == "## 1 A\na\n### 1.1 B\nb"


def test_only_boundary_newlines_are_stripped(agent):
    contract = "\n\n## 1 A\n    indented line\n\n\n## 2 B\nb\n"
    out = agent._slice_to_excerpts({1: ["1"]}, contract)
    assert out[1] == "## 1 A\n    indented line"


def test_overlapping_spans_merge_to_larger_end(agent):
    contract = (
        "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n"
        "#### 4.3.4.2 L\nl\n## 7 G\ng\n"
    )
    out = agent._slice_to_excerpts({1: ["4.3", "4.3.4.2"]}, contract)
    assert out[1] == (
        "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl"
    )


def test_unlisted_ancestor_without_heading_contributes_nothing(agent):
    contract = "## 4 E\ne\n#### 4.3.4.2 L\nl\n"
    assert agent._slice_to_excerpts({1: ["4.3.4.2"]}, contract) == {1: contract[:-1]}


def test_duplicated_heading_ids_contribute_both_runs(agent):
    contract = "## 1 A\na\n## 2 X\nx\n## 1 B\nb\n"
    assert agent._slice_to_excerpts({1: ["1"]}, contract)[1] == "## 1 A\na\n\n## 1 B\nb"
    adjacent = "## 1 A\na\n## 1 B\nb\n## 2 C\n"
    assert agent._slice_to_excerpts({1: ["1"]}, adjacent)[1] == "## 1 A\na\n## 1 B\nb"


def test_headings_inside_code_are_ignored(agent):
    contract = (
        "## 1 A\n```\n## 2 fake\nfence\n```\ninline `## 3 x` text\n## 2 B\nb\n"
    )
    out = agent._slice_to_excerpts({1: ["1"], 2: ["2"]}, contract)
    assert out[1] == "## 1 A\n```\n## 2 fake\nfence\n```\ninline `## 3 x` text"
    assert out[2] == "## 2 B\nb"
    with pytest.raises(RuntimeError):
        agent._slice_to_excerpts({1: ["3"]}, contract)


def test_listing_4_3_without_4_2_heading_does_not_raise(agent):
    contract = "## 4 E\ne\n### 4.3 S\ns\n"
    out = agent._slice_to_excerpts({1: ["4.3"]}, contract)
    assert "### 4.3 S" in out[1]


@pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", "§"]])
def test_unresolvable_token_raises(agent, tokens):
    with pytest.raises(RuntimeError):
        agent._slice_to_excerpts({1: tokens}, "## 1 A\na\n")


def test_an_empty_token_list_maps_to_empty_even_without_headings(agent):
    assert agent._slice_to_excerpts({7: []}, "no headings here\n") == {7: ""}


def test_empty_scope_map_returns_empty(agent):
    assert agent._slice_to_excerpts({}, _EIGHT) == {}


def test_an_empty_scope_map_still_logs_the_slice_count(agent, caplog):
    with caplog.at_level(logging.INFO, logger=engineering.logger.name):
        agent._slice_to_excerpts({}, _EIGHT)
    assert (
        "Stage 6.5: sliced 0 scoped contract excerpt(s) from a 8-heading contract."
        in [r.getMessage() for r in caplog.records]
    )


def test_logs_slice_summary(agent, caplog):
    with caplog.at_level(logging.INFO, logger=engineering.logger.name):
        agent._slice_to_excerpts({1: ["1"], 2: ["2"], 3: []}, _EIGHT)
    assert (
        "Stage 6.5: sliced 3 scoped contract excerpt(s) from a 8-heading contract."
        in [r.getMessage() for r in caplog.records]
    )


def test_slice_log_counts_repeated_ids_each_time(agent, caplog):
    with caplog.at_level(logging.INFO, logger=engineering.logger.name):
        agent._slice_to_excerpts({1: ["1"]}, "## 1 A\n## 1 B\n## 2 C\n")
    assert "from a 3-heading contract." in caplog.records[-1].getMessage()


def test_slice_uses_real_mask_code(agent):
    with mock.patch.object(engineering, "_mask_code", wraps=engineering._mask_code) as spy:
        agent._slice_to_excerpts({1: ["1"]}, "## 1 A\n")
    spy.assert_called_once_with("## 1 A\n")


class TestLSEAgent_finalize_plan:
    PLAN = "1. **A**: a\n2. **B**: b\n"

    def _entries(self):
        return [(1, "A", "a"), [2, "B", "b"]]

    def _ms(self, root):
        d = root / ".ai" / "milestones"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _run(self, agent, root, entries=None, plan=None, path="x/SD_01.md"):
        entries = self._entries() if entries is None else entries
        return agent._finalize_plan(entries, self.PLAN if plan is None else plan, root, path)

    def test_empty_plan_guard_raises_before_mkdir(self, agent, tmp_path):
        text = "z" * 600
        with pytest.raises(RuntimeError) as exc:
            agent._finalize_plan([], text, tmp_path, "d.md")
        assert str(exc.value) == (
            "Milestone plan parsing produced zero entries. "
            f"Plan text may not match expected format. Raw plan text: {'z' * 500}"
        )
        assert not (tmp_path / ".ai" / "milestones").exists()

    def test_finalize_plan_creates_dir_and_writes_original_plan_file(self, agent, tmp_path):
        result = self._run(agent, tmp_path, path="a/SD_01.md")
        assert result == 1 and type(result) is int
        plan_file = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_01.md"
        assert plan_file.read_text(encoding="utf-8") == self.PLAN

    def test_finalize_plan_overwrites_existing_plan_file(self, agent, tmp_path):
        self._run(agent, tmp_path)
        self._run(agent, tmp_path, plan="changed plan")
        plan_file = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_01.md"
        assert plan_file.read_text(encoding="utf-8") == "changed plan"

    def test_plan_file_naming_with_front_door_path(self, agent, tmp_path):
        self._run(agent, tmp_path, path="path/to/SD_03a_Planning_Engine.md")
        names = sorted(p.name for p in (tmp_path / ".ai" / "milestones").iterdir())
        assert names == ["MILESTONE_PLAN_SD_03a_Planning_Engine.md"]

    def test_defensive_renumbering_starts_at_1_when_no_prior_milestones(self, agent, tmp_path):
        self._ms(tmp_path)
        entries = [(5, "A", "a"), (6, "B", "b")]
        assert self._run(agent, tmp_path, entries) == 1
        assert entries == [(1, "A", "a"), (2, "B", "b")]

    def test_defensive_renumbering_gap_handling(self, agent, tmp_path):
        d = self._ms(tmp_path)
        for n in (1, 2, 4):
            (d / f"MILESTONE_{n}.md").write_text("x")
        assert self._run(agent, tmp_path) == 5

    def test_defensive_renumbering_in_place_tuple_replacement(self, agent, tmp_path):
        d = self._ms(tmp_path)
        (d / "MILESTONE_2.md").write_text("x")
        entries = [[1, "A", "a"], (2, "B", "b"), [9, "C", "c"]]
        ref = entries
        start = self._run(agent, tmp_path, entries)
        assert start == 3
        assert entries is ref
        assert entries == [(3, "A", "a"), (4, "B", "b"), (5, "C", "c")]
        assert all(type(e) is tuple for e in entries)

    def test_existing_nums_scan_ignores_plan_file(self, agent, tmp_path):
        d = self._ms(tmp_path)
        (d / "MILESTONE_PLAN_SD_01.md").write_text("old")
        assert self._run(agent, tmp_path) == 1

    def test_existing_nums_scan_near_misses_ignored(self, agent, tmp_path):
        d = self._ms(tmp_path)
        for name in ("MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3x.md", "MILESTONE_3.md.bak"):
            (d / name).write_text("x")
        assert self._run(agent, tmp_path) == 2

    def test_a_directory_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        (self._ms(tmp_path) / "MILESTONE_7.md").mkdir()
        assert self._run(agent, tmp_path) == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        (self._ms(tmp_path) / "MILESTONE_7.md").symlink_to(tmp_path / "nowhere")
        assert self._run(agent, tmp_path) == 8

    def test_scan_extracts_whole_digit_run(self, agent, tmp_path):
        assert engineering._MILESTONE_FILENAME_RE.match("MILESTONE_42.md").group(1) == "42"
        d = self._ms(tmp_path)
        (d / "MILESTONE_1.md").write_text("x")
        (d / "MILESTONE_12.md").write_text("x")
        assert self._run(agent, tmp_path) == 13

    def test_real_milestone_beside_near_miss_counts(self, agent, tmp_path):
        d = self._ms(tmp_path)
        for name in ("MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3.md"):
            (d / name).write_text("x")
        assert self._run(agent, tmp_path) == 4

    def test_only_canonical_milestones_directory_scanned(self, agent, tmp_path):
        self._ms(tmp_path)
        (tmp_path / ".ai" / "MILESTONE_9.md").write_text("x")
        (tmp_path / "milestones").mkdir()
        (tmp_path / "milestones" / "MILESTONE_9.md").write_text("x")
        assert self._run(agent, tmp_path) == 1

    def test_finalize_plan_makes_no_llm_call(self, agent, tmp_path):
        _no_llm(agent)
        self._run(agent, tmp_path)
        agent._llm.generate.assert_not_called()

    def test_finalize_plan_is_synchronous(self):
        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)

    def test_finalize_plan_emits_info_log(self, agent, tmp_path, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            self._run(agent, tmp_path)
        plan_file = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_01.md"
        records = [r for r in caplog.records if r.name == engineering.__name__]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].getMessage() == (
            f"Finalized a 2-milestone plan renumbered from 1; wrote the plan to {plan_file}."
        )


# --------------------------------------------------------------------------- M16

_REMEDY = "re-roll; if it truncates again the section is over-capacity and must be split"
_VALID_TEXT = "# T\n\n## Acceptance Criteria\n\n1. Done.\n\n## Verification\n\nRun tests.\n"


def _res(text=_VALID_TEXT, finish_reason="STOP", output_tokens=10, reasoning_tokens=2):
    return mock.Mock(
        text=text,
        finish_reason=finish_reason,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
    )


class TestGenerateWithRetry:
    def test_no_retry_error_is_a_module_level_runtime_error(self):
        assert engineering._NoRetryError.__qualname__ == "_NoRetryError"
        assert issubclass(engineering._NoRetryError, RuntimeError)
        assert engineering._NoRetryError.__module__ == engineering.__name__

    def test_constants(self):
        assert engineering._MILESTONE_GEN_ATTEMPTS == 3
        assert engineering._MILESTONE_TRUNCATION_REMEDY == _REMEDY
        assert engineering._COMPLETE_LINE_ENDINGS == (
            ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|",
        )

    def test_raise_if_output_budget_exhausted_noop_on_none_and_stop(self, agent):
        assert agent._raise_if_output_budget_exhausted(
            12, _res(finish_reason=None, output_tokens=1, reasoning_tokens=0)
        ) is None
        assert agent._raise_if_output_budget_exhausted(12, _res(finish_reason="STOP")) is None

    @pytest.mark.parametrize("fr", ["max_tokens", "MAX_TOKENS", "length"])
    def test_raise_if_output_budget_exhausted_raises_exact_split(self, agent, fr):
        with pytest.raises(engineering._NoRetryError) as info:
            agent._raise_if_output_budget_exhausted(
                7, _res(finish_reason=fr, output_tokens=100, reasoning_tokens=30)
            )
        fr_up = fr.upper()
        assert str(info.value) == (
            f"Milestone 7 generation exhausted the output budget (finish_reason={fr_up}): "
            "100 output tokens = 30 reasoning + 70 content, against max_output_tokens=65536"
        )

    def test_budget_zero_split(self, agent):
        with pytest.raises(engineering._NoRetryError) as info:
            agent._raise_if_output_budget_exhausted(
                3, _res(finish_reason="MAX_TOKENS", output_tokens=0, reasoning_tokens=0)
            )
        assert "0 output tokens = 0 reasoning + 0 content" in str(info.value)

    def test_raise_if_milestone_incomplete_exact_cases(self, agent):
        tail = (
            f"no 'Acceptance Criteria' section; no 'Verification' section"
        )
        with pytest.raises(RuntimeError) as info:
            agent._raise_if_milestone_incomplete(4, "# T\nacceptance criteria\nverification.\n")
        assert str(info.value) == (
            f"Milestone 4 generation is structurally incomplete ({tail}). Remedy: {_REMEDY}."
        )
        agent._raise_if_milestone_incomplete(4, "Acceptance Criteria\nVerification.\n")
        for blank in ("", "  \n\t\n"):
            with pytest.raises(RuntimeError) as info:
                agent._raise_if_milestone_incomplete(4, blank)
            assert str(info.value) == (
                "Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' "
                "section; no 'Verification' section; last line ends mid-line: ''). "
                f"Remedy: {_REMEDY}."
            )

    def test_raise_if_milestone_incomplete_missing_verification_only(self, agent):
        with pytest.raises(RuntimeError) as info:
            agent._raise_if_milestone_incomplete(14, "# T\nAcceptance Criteria\nDone.\n")
        assert str(info.value) == (
            "Milestone 14 generation is structurally incomplete (no 'Verification' section). "
            "Remedy: re-roll; if it truncates again the section is over-capacity and must be split."
        )

    def test_raise_if_milestone_incomplete_tail_quoting(self, agent):
        tail = "x" * 70 + " and then"
        with pytest.raises(RuntimeError) as info:
            agent._raise_if_milestone_incomplete(
                4, f"Acceptance Criteria\nVerification\n{tail}  \n\n"
            )
        assert f"last line ends mid-line: {tail[-60:]!r}" in str(info.value)

    def test_raise_if_milestone_incomplete_table_row(self, agent):
        text = "Acceptance Criteria\nVerification\n| File | Role |\n| a.py | engi"
        with pytest.raises(RuntimeError, match="last line ends mid-line"):
            agent._raise_if_milestone_incomplete(5, text)
        agent._raise_if_milestone_incomplete(
            5, "Acceptance Criteria\nVerification\n| File | Role |\n| a.py | engine |"
        )

    def test_raise_if_milestone_incomplete_single_line_repr(self, agent):
        with pytest.raises(RuntimeError, match=re.escape(
            "entire body is a single line (a container repr?)"
        )):
            agent._raise_if_milestone_incomplete(6, "['Acceptance Criteria', 'Verification']")

    def test_raise_if_milestone_incomplete_all_four_problems_value(self, agent):
        with pytest.raises(RuntimeError) as info:
            agent._raise_if_milestone_incomplete(4, "cut off")
        assert str(info.value) == (
            "Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' "
            "section; no 'Verification' section; last line ends mid-line: 'cut off'; "
            "entire body is a single line (a container repr?)). Remedy: re-roll; if it "
            "truncates again the section is over-capacity and must be split."
        )

    async def test_generate_with_retry_success_passes_prompt_unpacked(self, agent):
        agent._llm.generate = mock.AsyncMock(return_value=_res())
        out = await agent._generate_with_retry(("SYS", "HUMAN"), 3)
        assert out == _VALID_TEXT
        agent._llm.generate.assert_awaited_once_with("SYS", "HUMAN")

    async def test_generate_with_retry_strips_fences(self, agent):
        fenced = "```markdown\n" + _VALID_TEXT.strip() + "\n```"
        agent._llm.generate = mock.AsyncMock(return_value=_res(text=fenced))
        assert await agent._generate_with_retry(("S", "H"), 3) == _VALID_TEXT.strip()

    async def test_generate_with_retry_order_strip_first(self, agent, caplog):
        results = [_res(text="BAD", finish_reason="MAX_TOKENS"), _res(finish_reason="STOP")]
        agent._llm.generate = mock.AsyncMock(side_effect=results)

        def fake_strip(text):
            if text == "BAD":
                raise ValueError("bad fence")
            return text

        with mock.patch.object(engineering, "strip_markdown_fences", side_effect=fake_strip):
            with caplog.at_level(logging.WARNING, logger=engineering.__name__):
                out = await agent._generate_with_retry(("S", "H"), 2)
        assert out == _VALID_TEXT
        assert agent._llm.generate.call_count == 2

    async def test_generate_with_retry_max_tokens_not_retried(self, agent):
        agent._llm.generate = mock.AsyncMock(
            return_value=_res(finish_reason="MAX_TOKENS", output_tokens=65536, reasoning_tokens=60000)
        )
        with pytest.raises(engineering._NoRetryError) as info:
            await agent._generate_with_retry(("S", "H"), 9)
        assert str(info.value) == (
            "Milestone 9 generation exhausted the output budget (finish_reason=MAX_TOKENS): "
            "65536 output tokens = 60000 reasoning + 5536 content, against max_output_tokens=65536"
        )
        assert agent._llm.generate.call_count == 1

    async def test_generate_with_retry_budget_exhaustion_before_incomplete(self, agent):
        agent._llm.generate = mock.AsyncMock(
            return_value=_res(text="cut off", finish_reason="MAX_TOKENS")
        )
        with pytest.raises(engineering._NoRetryError):
            await agent._generate_with_retry(("S", "H"), 4)
        assert agent._llm.generate.call_count == 1

    async def test_stop_flake_retry_recovers(self, agent, caplog):
        agent._llm.generate = mock.AsyncMock(side_effect=[_res(text="cut off"), _res()])
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            assert await agent._generate_with_retry(("S", "H"), 4) == _VALID_TEXT
        assert agent._llm.generate.call_count == 2

    @pytest.mark.parametrize(
        "exc",
        [
            httpx.RemoteProtocolError("disc"),
            httpx.ReadTimeout("slow"),
            httpx.ConnectError("nope"),
            ConnectionError("reset"),
            TimeoutError("late"),
        ],
    )
    async def test_generate_with_retry_transport_errors(self, agent, caplog, exc):
        agent._llm.generate = mock.AsyncMock(side_effect=[exc, _res()])
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            assert await agent._generate_with_retry(("S", "H"), 5) == _VALID_TEXT
        assert agent._llm.generate.call_count == 2
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1

    async def test_transport_error_then_max_tokens_still_fails_fast(self, agent):
        agent._llm.generate = mock.AsyncMock(
            side_effect=[httpx.ConnectError("x"), _res(finish_reason="MAX_TOKENS")]
        )
        with pytest.raises(engineering._NoRetryError):
            await agent._generate_with_retry(("S", "H"), 5)
        assert agent._llm.generate.call_count == 2

    async def test_terminal_failure_and_warning_arithmetic(self, agent, caplog):
        err = httpx.RemoteProtocolError("Server disconnected without sending a response.")
        agent._llm.generate = mock.AsyncMock(side_effect=err)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with pytest.raises(RuntimeError) as info:
                await agent._generate_with_retry(("S", "H"), 8)
        assert str(info.value) == (
            "Milestone 8 generation failed on all 3 attempts. "
            "Last error: Server disconnected without sending a response."
        )
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 3
        for n, message in enumerate(warnings, start=1):
            assert f"attempt {n} of 3 failed:" in message
            assert message.startswith("Milestone 8 generation attempt")
        assert agent._llm.generate.call_count == 3

    async def test_general_runtime_error_is_preserved(self, agent):
        agent._llm.generate = mock.AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError) as info:
            await agent._generate_with_retry(("S", "H"), 2)
        assert str(info.value) == "Milestone 2 generation failed on all 3 attempts. Last error: boom"

    async def test_incomplete_on_all_attempts_exhausts_with_last_error(self, agent):
        agent._llm.generate = mock.AsyncMock(return_value=_res(text="cut off"))
        with pytest.raises(RuntimeError) as info:
            await agent._generate_with_retry(("S", "H"), 2)
        assert not isinstance(info.value, engineering._NoRetryError)
        assert "Last error: Milestone 2 generation is structurally incomplete" in str(info.value)
        assert f"Remedy: {_REMEDY}." in str(info.value)

    async def test_unhandled_exception_propagates_immediately(self, agent):
        agent._llm.generate = mock.AsyncMock(side_effect=KeyError("k"))
        with pytest.raises(KeyError):
            await agent._generate_with_retry(("S", "H"), 2)
        assert agent._llm.generate.call_count == 1

    async def test_generate_with_retry_no_side_effects(self, agent, tmp_path, monkeypatch):
        work = tmp_path / "empty"
        work.mkdir()
        monkeypatch.chdir(work)
        agent._llm.generate = mock.AsyncMock(return_value=_res())
        await agent._generate_with_retry(("S", "H"), 1)
        assert list(work.iterdir()) == []

    def test_methods_declared_on_agent(self):
        assert inspect.iscoroutinefunction(LSEAgent._generate_with_retry)
        assert not inspect.iscoroutinefunction(LSEAgent._raise_if_output_budget_exhausted)
        assert not inspect.iscoroutinefunction(LSEAgent._raise_if_milestone_incomplete)


# --------------------------------------------------------------------------------------
# M17: run-level warning sweeps and the carried text
# --------------------------------------------------------------------------------------

_TAG = "@" "produces"
_HEADING = "## Carried from the directive"


def _write_window(tmp_path, texts):
    """Write MILESTONE_<n>.md files; ``texts`` maps number to text (bytes allowed, None = dir)."""
    directory = tmp_path / ".ai" / "milestones"
    directory.mkdir(parents=True, exist_ok=True)
    for number, text in texts.items():
        path = directory / f"MILESTONE_{number}.md"
        if text is None:
            path.mkdir()
        elif isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
    return directory


def _entries(count):
    return [(i + 1, f"t{i}", "s") for i in range(count)]


def _messages(caplog, level=logging.WARNING):
    return [r.getMessage() for r in caplog.records if r.levelno >= level]


class TestWindowAndReaders:
    def test_run_milestone_paths_unresolved(self, agent):
        paths = agent._run_milestone_paths(_entries(3), 5, "proj")
        assert paths == [
            Path("proj") / ".ai" / "milestones" / f"MILESTONE_{n}.md" for n in (5, 6, 7)
        ]
        assert not paths[0].is_absolute()
        assert agent._run_milestone_paths([], 5, "proj") == []

    def test_readers_strip_or_keep_the_carried_text(self, tmp_path):
        path = tmp_path / "m.md"
        path.write_text(f"body\n\n{_HEADING}\n\ncarried\n", encoding="utf-8")
        assert engineering._read_for_sweep(path) == "body\n"
        assert engineering._read_whole_for_sweep(path) == f"body\n\n{_HEADING}\n\ncarried\n"

    def test_readers_skip_bad_paths_without_raising(self, tmp_path, caplog):
        bad = tmp_path / "bad.md"
        bad.write_bytes(b"\xff\xfe\x00bad")
        directory = tmp_path / "dir.md"
        directory.mkdir()
        missing = tmp_path / "missing.md"
        for reader in (engineering._read_for_sweep, engineering._read_whole_for_sweep):
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
                assert reader(bad) is None
                assert reader(directory) is None
                assert reader(missing) is None
            messages = _messages(caplog)
            assert len(messages) == 3
            assert all(m.startswith("Could not read ") for m in messages)
            assert f"Could not read {bad} for the warning sweep: " in messages[0]


class TestStripSurvival:
    def _literal(self):
        return 're.compile(r"' + _TAG + ':\\s*(\\S+)")'

    def test_strip_casualties_names_a_regex_literal_the_strip_would_cut(self):
        literal = self._literal()
        text = f"x = {literal}\n"
        found = engineering._strip_casualties(text)
        assert len(found) == 1
        assert found[0].startswith('re.compile(r"') and found[0] in text
        assert found[0] not in engineering._strip_produces_tags(text)

    def test_a_real_tag_after_a_literal_is_not_a_casualty(self):
        text = 'y = re.compile(r"abc")\n- thing ' + _TAG + ": a.py\n"
        assert engineering._strip_casualties(text) == []

    def test_no_marker_means_no_casualties(self):
        assert engineering._strip_casualties('re.compile(r"abc")') == []
        assert engineering._span_casualties("`x`") == []

    def test_the_split_literal_compiles_to_the_parents_pattern(self):
        assert engineering._PRODUCES_TAG_RE.pattern == "`?@" + "produces:\\s*[^\\s`]+`?[ \\t]?"
        assert engineering._REGEX_LITERAL_RE.pattern.startswith("re\\.compile")

    def test_each_strip_casualty_is_warned_once(self, agent, caplog):
        literal = self._literal()
        text = f"x = {literal}\n"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_strip_casualties(text, text)
        found = engineering._strip_casualties(text)
        assert len(found) == 1
        assert _messages(caplog) == [
            "The " + _TAG + " strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {found[0]}"
        ]

    def test_a_tag_wrapped_in_a_longer_span_is_a_casualty_but_declarations_are_not(self):
        wrapped = "see ``" + _TAG + ": a.py`` here"
        assert engineering._span_casualties(wrapped) == [wrapped.strip()]
        ok_end = "- file `x.py` `" + _TAG + ": x.py`"
        ok_paren = "- file (`" + _TAG + ": x.py`)"
        assert engineering._span_casualties(ok_end + "\n" + ok_paren) == []

    def test_a_span_holding_words_beside_a_tag_is_a_casualty(self):
        line = "  use `call it " + _TAG + ": x.py now` please"
        assert engineering._span_casualties(line) == [line.strip()]

    def test_a_line_with_two_altered_spans_is_named_once(self):
        line = "`a " + _TAG + ": x` and `b " + _TAG + ": y`"
        assert engineering._span_casualties(line + "\nplain") == [line]

    def test_a_marker_with_no_tag_and_a_line_without_it_are_not_casualties(self):
        text = "the `" + _TAG + "` marker alone\nplain `code span` line\n"
        assert engineering._span_casualties(text) == []

    def test_a_span_casualty_in_both_texts_is_warned_once(self, agent, caplog):
        line = "see `go " + _TAG + ": x.py` now"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_strip_casualties(line + "\n", "other\n" + line + "\n")
        assert _messages(caplog) == [
            "The " + _TAG + " strip alters a code span before the planner sees it "
            "(keep the tag outside the span, or split the marker into two adjacent "
            f"literals): {line}"
        ]

    def test_literal_warnings_precede_span_warnings_per_text(self, agent, caplog):
        span = "see `go " + _TAG + ": x.py` now"
        literal = self._literal()
        plan = f"{span}\nlater x = {literal}\n"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_strip_casualties(plan, "")
        found = engineering._strip_casualties(plan)[0]
        assert _messages(caplog) == [
            "The " + _TAG + " strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {found}",
            "The " + _TAG + " strip alters a code span before the planner sees it "
            "(keep the tag outside the span, or split the marker into two adjacent "
            f"literals): {span}",
        ]


class TestAbsenceDetectors:
    def test_absence_prescriptions_are_flagged(self):
        lines = [
            "- The module contains no stubs for execute.",
            "- It does not declare `execute` here.",
            "- No test method is declared for it.",
            "- The file does not contain any stub.",
        ]
        assert engineering._scan_absence_prescriptions("\n".join(lines)) == lines

    def test_guarded_or_ordinary_prohibitions_are_not_flagged(self):
        text = (
            "- The module contains no stubs (inspection-only).\n"
            "- Do not use eval anywhere.\n"
            "- Absence is verified by review inspection.\n"
        )
        assert engineering._scan_absence_prescriptions(text) == []

    def test_an_absence_verified_by_review_inspection_is_guarded(self):
        text = "- It contains no stubs, verified by review inspection.\n"
        assert engineering._scan_absence_prescriptions(text) == []

    def test_no_stub_clause_flags_the_first_line_only_without_a_guard(self):
        text = "Do not declare `_one` here.\nDo not stub `_two` either.\n"
        assert engineering._scan_absence_prescriptions(text) == ["Do not declare `_one` here."]
        guarded = text + "One case is inspection-only.\n"
        assert engineering._scan_absence_prescriptions(guarded) == []

    def test_the_r2_line_is_appended_after_the_r1_lines(self):
        text = "- It contains no stubs.\nfiller\nDo not declare `_later` here.\n"
        assert engineering._scan_absence_prescriptions(text) == [
            "- It contains no stubs.",
            "Do not declare `_later` here.",
        ]

    def test_r2_matches_a_whole_backticked_name_only(self):
        assert engineering._scan_absence_prescriptions("Do not declare `_finalize_plan` yet.") == [
            "Do not declare `_finalize_plan` yet."
        ]
        assert engineering._scan_absence_prescriptions(
            "Do not declare `execute_command_in_container` yet."
        ) == []
        assert engineering._scan_absence_prescriptions(
            "Do not declare `_finalize_plan(self, plan_entries)` yet."
        ) == []

    def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged(self):
        line = "- A test asserts the body raises NotImplementedError."
        assert engineering._scan_placeholder_pins(line + "\nother") == [line]
        line2 = "- Use pytest.raises(NotImplementedError) on it."
        assert engineering._scan_placeholder_pins(line2) == [line2]

    def test_prescribing_a_placeholder_is_not_a_pin(self):
        assert engineering._scan_placeholder_pins(
            "- The body is a placeholder that raises NotImplementedError until M5."
        ) == []

    def test_the_permanent_no_placeholder_scan_is_not_a_pin(self):
        assert engineering._scan_placeholder_pins(
            "- A test asserts no function body is a placeholder raising NotImplementedError."
        ) == []

    def test_a_line_citing_the_no_placeholder_test_is_not_a_pin(self):
        line = (
            "- `test_no_placeholder_function_bodies` asserts none raises NotImplementedError."
        )
        assert engineering._scan_placeholder_pins(line) == []

    def test_a_scoped_absence_phrased_as_a_verification_is_flagged(self):
        line = "- Verify no `foo` appears in the source for M5."
        assert engineering._scan_scoped_absences(line) == [line]

    def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged(self):
        assert engineering._scan_scoped_absences(
            "- Verify no `foo` is emitted for M5 behaviourally."
        ) == []
        assert engineering._scan_scoped_absences(
            "- Verify no `foo` is emitted for M5 using a decoy."
        ) == []

    def test_the_sweep_logs_each_full_message(self, agent, tmp_path, caplog):
        _write_window(
            tmp_path,
            {
                3: (
                    "- A test asserts the body raises NotImplementedError.\n"
                    "- It contains no stubs.\n"
                    "- Verify no `x` in source for M2.\n"
                    f"\n{_HEADING}\n\ncarried contains no stubs\n"
                ),
            },
        )
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_absence_prescriptions(_entries(2), 2, str(tmp_path))
        assert _messages(caplog) == [
            "Milestone 3 pins a placeholder body to NotImplementedError (the milestone "
            "that fills it in will break the test): "
            "- A test asserts the body raises NotImplementedError.",
            "Milestone 3 prescribes an absence without the inspection-only marker (a "
            "test may assert a later method is absent): - It contains no stubs.",
            "Milestone 3 verifies a scoped absence (test it behaviourally; a source "
            "grep breaks when a later milestone uses the name for another purpose): "
            "- Verify no `x` in source for M2.",
        ]

    def test_the_sweep_skips_unreadable_files_and_still_reads_the_rest(
        self, agent, tmp_path, caplog
    ):
        _write_window(tmp_path, {1: b"\xff\xfe\x00", 2: None, 3: "- It contains no stubs.\n"})
        before = sorted(p.name for p in (tmp_path / ".ai" / "milestones").iterdir())
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_absence_prescriptions(_entries(4), 1, str(tmp_path))
        messages = _messages(caplog)
        assert sum(m.startswith("Could not read ") for m in messages) == 2
        assert any(m.startswith("Milestone 3 prescribes an absence") for m in messages)
        assert sorted(p.name for p in (tmp_path / ".ai" / "milestones").iterdir()) == before


class TestGoldenBullets:
    def test_indented_bodies_belong_to_the_bullet(self):
        assert engineering._golden_bullets("1. One\n   continues\n") == {
            1: "1. One\n   continues"
        }

    def test_an_indented_numbered_line_opens_no_bullet(self):
        assert engineering._golden_bullets("1. One\n  2. nested\n") == {
            1: "1. One\n  2. nested"
        }

    def test_a_bold_bracket_line_closes_the_bullet(self):
        assert engineering._golden_bullets("1. One\n**[G]** g\n") == {1: "1. One"}

    def test_heading_closes_and_empty_text(self):
        assert engineering._golden_bullets("1. A\n\n# H\nstray\n2. B\n") == {1: "1. A", 2: "2. B"}
        assert engineering._golden_bullets("") == {}


_CONTRACT = (
    "## 7.1 Exec\n"
    "intro paragraph\n"
    "- **Executor** lead line.\n"
    "  1. one\n"
    "  2. two\n"
    "     (a) sub a\n"
    "\n"
    "     (b) sub b\n"
    "  3. three\n"
    "- **Other** x\n"
    "## 4.3 Thing\n"
    "intro\n"
    "(1) first\n"
    "    cont\n"
    "(2) second\n"
    "(3) third\n"
    "\n"
    "Paragraph after.\n"
    "## 5 End\n"
    "tail\n"
)


class TestCarriedTextFunctions:
    def test_constants_by_value(self):
        assert engineering._CARRY_HEADING == "## Carried from the directive"
        assert engineering._CARRIED_FROM_PREFIX == "*From the contract: "
        assert engineering._CARRY_PREAMBLE == (
            "The text below is the directive's own, copied verbatim. Where it and the "
            "specification above differ, the text below governs. Each numbered case below "
            "is a test of every clause it states; a line above that names a case by "
            "number points to it and does not restate it."
        )

    def test_synthesized_part(self):
        assert engineering._synthesized_part(f"a\n{_HEADING}\nb") == "a"
        assert engineering._synthesized_part("a\nb") == "a\nb"

    def test_appendix_is_byte_for_byte(self):
        golden = "1. Build it.\n   *Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)\n"
        appendix = engineering._carry_appendices(golden, _CONTRACT)
        assert appendix == {
            1: "1. Build it.\n   *Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)\n\n"
            "*From the contract: §7.1 [Executor] 3, 1–3*\n\n"
            "- **Executor** lead line.\n\n"
            "  3. three\n  1. one\n  2. two\n     (a) sub a\n\n     (b) sub b\n\n"
            "*From the contract: §4.3 (2)–(3)*\n\n(2) second\n(3) third"
        }

    def test_a_bullet_with_no_carry_line_is_appended_alone(self):
        assert engineering._carry_appendices("1. One\n   plain\n", "") == {1: "1. One\n   plain"}
        golden = "1. Build it.\n   *Carry:* §4.3 (2)\n2. Two.\n   plain\n"
        assert engineering._carry_appendices(golden, _CONTRACT)[2] == "2. Two.\n   plain"

    def test_section_item_keeps_continuation_and_omits_intro(self):
        text, items = engineering._resolve_carry_ref("§4.3 (1)", _CONTRACT)
        assert text == "*From the contract: §4.3 (1)*\n\n(1) first\n    cont"
        assert items == [(1, 2, False)]
        assert "intro" not in text and "Paragraph" not in text

    def test_item_text_trailing_whitespace_and_first_wins(self):
        contract = "## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"
        assert engineering._resolve_carry_ref("§4.3 (1)", contract) == (
            "*From the contract: §4.3 (1)*\n\n(1) alpha\n    more",
            [(1, 2, False)],
        )

    def test_unresolvable_references_raise_the_golden_error(self):
        contract = (
            "## 4 S\n- **Tier 1 extraction** a\n  1. x\n- **Tier 1b extraction** b\n  1. y\n"
            "- **Executor** e\n  1. a\n  2. b\n  3. c\n"
        )
        cases = {
            "§9 1": "the contract has no §9",
            "§4 [Nope] 1": "0 groups led by [Nope], not one",
            "§4 [Tier] 1": "2 groups led by [Tier], not one",
            "§4 [Executor] 3, 8, 9": "no item 8, 9 there",
            "§4 [Executor] 1, (2)": "it mixes (n) and n items",
            "§4 [Executor] 3-1": "'3-1' runs backwards",
            "§4 [Executor] one": "'one' is not an item number or range",
            "4 [Executor] 1": "it is not of the form §<section> [<group>] <items>",
        }
        for ref, message in cases.items():
            golden = f"1. B\n   *Carry:* {ref}\n"
            with pytest.raises(RuntimeError) as info:
                engineering._carry_appendices(golden, contract)
            assert str(info.value) == (
                f"Golden bullet 1 carries an unresolvable reference {ref!r}: {message}."
            )

    def test_group_label_selection(self):
        contract = (
            "## 4 S\n- **Tier 1 extraction** a\n  1. x\n- **Tier 1b extraction** b\n  1. y\n"
            "- **Executor** two\n  1. a\n- **Executor** again\n  1. b\n"
        )
        text, _ = engineering._resolve_carry_ref("§4 [Tier 1] 1", contract)
        assert "Tier 1 extraction" in text and "Tier 1b" not in text and "y" not in text
        with pytest.raises(ValueError) as info:
            engineering._resolve_carry_ref("§4 [Executor] 1", contract)
        assert str(info.value) == "2 groups led by [Executor], not one"

    def test_parse_carry_items_messages(self):
        assert engineering._parse_carry_items("3, 1–3") == ([3, 1, 2, 3], False)
        assert engineering._parse_carry_items("(2)-(3)") == ([2, 3], True)
        for spec, message in {
            "x": "'x' is not an item number or range",
            "3–1": "'3–1' runs backwards",
            "1, (2)": "it mixes (n) and n items",
        }.items():
            with pytest.raises(ValueError) as info:
                engineering._parse_carry_items(spec)
            assert str(info.value) == message

    def test_lazy_items(self):
        contract = "## 4 S\n(1) one\n(2) two\ntail\n\n(3) three\n\nparagraph\n"
        resolved = engineering._carry_resolutions("1. B\n   *Carry:* §4 (1)–(3)\n", contract)
        assert resolved[1][0][2] == [(1, 1, False), (2, 1, True), (3, 1, False)]
        assert engineering._carry_resolutions("1. no carry\n", contract) == {1: []}

    def test_missing_item_message(self):
        contract = "## 4 S\n- **Executor** e\n  1. a\n  2. b\n  3. c\n"
        with pytest.raises(ValueError) as info:
            engineering._resolve_carry_ref("§4 [Executor] 3, 8, 9", contract)
        assert str(info.value) == "no item 8, 9 there"

    def test_line_count_counts_blank_lines(self):
        contract = (
            "## 7.1 S\n- **Executor** lead\n  1. a\n  2. b\n     (a) x\n\n     (b) y\n"
        )
        assert engineering._resolve_carry_ref("§7.1 [Executor] 2", contract)[1] == [
            (2, 4, False)
        ]

    def test_contract_section_boundaries(self):
        text = "## 4 A\nx\n## Notes\ny\n## 5 B\nz\n"
        assert engineering._contract_section(text, "4") == "x\n## Notes\ny\n"
        assert engineering._contract_section(text, "5") == "z\n"
        assert engineering._contract_section(text, "6") is None

    def test_contract_group_shapes(self):
        group = engineering._contract_group(
            "- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n", "Executor"
        )
        assert group[:2] == ["- **Executor** two.", "  1. b"]
        assert engineering._contract_group(
            "Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\n"
            "Unindented paragraph\n- **Other** x\n",
            "Executor",
        ) == ["- **Executor** lead line", "  (1) alpha", "  (2) beta"]

    def test_carry_items_depth(self):
        assert engineering._carry_items(
            "lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n", True
        ) == (["lead", "  (1) deep one"], {2: "(2) shallow two", 3: "(3) shallow three"}, set())

    def test_history_labels_and_tags_are_stripped_from_the_appendix(self):
        contract = "## 4 S\n(1) rule (amendment #12: why) here " + _TAG + ": a.py\n"
        golden = "1. B\n   *Carry:* §4 (1)\n"
        appendix = engineering._carry_appendices(golden, contract)[1]
        assert "amendment" not in appendix
        assert _TAG not in appendix
        assert "(1) rule here" in appendix


class TestAppendCarries:
    def _setup(self, tmp_path, numbers=(2, 3)):
        _write_window(tmp_path, {n: f"text {n}\n\n\n" for n in numbers})
        return str(tmp_path)

    def test_appends_the_exact_block_and_logs(self, agent, tmp_path, caplog):
        project = self._setup(tmp_path)
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            count = agent._append_carries({0: "CARRIED", 1: ""}, _entries(2), 2, project)
        assert count == 1
        first = (tmp_path / ".ai" / "milestones" / "MILESTONE_2.md").read_text(encoding="utf-8")
        assert first == (
            f"text 2\n\n{_HEADING}\n\n{engineering._CARRY_PREAMBLE}\n\nCARRIED\n"
        )
        assert (tmp_path / ".ai" / "milestones" / "MILESTONE_3.md").read_text(
            encoding="utf-8"
        ) == "text 3\n\n\n"
        assert (
            "Appended the directive's own text to 1 milestone file(s) under "
            "'## Carried from the directive'."
        ) in _messages(caplog, logging.INFO)

    def test_a_missing_window_file_is_skipped(self, agent, tmp_path):
        project = self._setup(tmp_path, numbers=(2,))
        assert agent._append_carries({0: "A", 1: "B"}, _entries(2), 2, project) == 1

    @pytest.mark.parametrize("failure", [OSError("disk"), KeyboardInterrupt()])
    def test_a_failed_write_unlinks_the_window_and_reraises(
        self, agent, tmp_path, monkeypatch, failure
    ):
        project = self._setup(tmp_path, numbers=(1, 2, 3))
        real_write = Path.write_text

        def fake_write(self, *args, **kwargs):
            if self.name == "MILESTONE_3.md":
                raise failure
            return real_write(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fake_write)
        with pytest.raises(type(failure)):
            agent._append_carries({0: "A", 1: "B"}, _entries(2), 2, project)
        directory = tmp_path / ".ai" / "milestones"
        assert not (directory / "MILESTONE_2.md").exists()
        assert not (directory / "MILESTONE_3.md").exists()
        assert (directory / "MILESTONE_1.md").read_text(encoding="utf-8") == "text 1\n\n\n"

    def test_unlink_errors_are_silent_and_the_original_is_reraised(
        self, agent, tmp_path, monkeypatch, caplog
    ):
        project = self._setup(tmp_path, numbers=(1, 2, 3))
        real_write = Path.write_text
        real_unlink = Path.unlink

        def fake_write(self, *args, **kwargs):
            if self.name == "MILESTONE_3.md":
                raise KeyboardInterrupt()
            return real_write(self, *args, **kwargs)

        def fake_unlink(self, *args, **kwargs):
            if self.name == "MILESTONE_1.md":
                raise OSError("busy")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fake_write)
        monkeypatch.setattr(Path, "unlink", fake_unlink)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            with pytest.raises(KeyboardInterrupt):
                agent._append_carries({0: "A", 1: "B", 2: "C"}, _entries(3), 1, project)
        directory = tmp_path / ".ai" / "milestones"
        assert (directory / "MILESTONE_1.md").exists()
        assert not (directory / "MILESTONE_2.md").exists()
        assert not (directory / "MILESTONE_3.md").exists()
        assert _messages(caplog) == []


_CARRIED_TEXT = "NOT the earliest of the three.\n"


def _with_carried(synthesized, carried=_CARRIED_TEXT):
    return f"{synthesized}\n{_HEADING}\n\n{carried}"


class TestNegatedPhrases:
    def test_negated_phrases_extraction(self):
        text = (
            "a NOT the earliest of the three) b\n"
            "c NEVER by file order. d (not two) e (not its earliest prompt)\n"
            "NOT The Earliest of x; not the lower case one; NOTHING here at all\n"
            "NOT one two - three four\n"
        )
        assert engineering._negated_phrases(text) == [
            "the earliest of",
            "by file order",
            "its earliest prompt",
        ]

    def test_a_comma_or_a_line_end_ends_a_run(self):
        assert engineering._negated_phrases("NOT one two, three four\nNOT the\nearliest of x.\n") == []

    def test_phrase_re_boundaries(self):
        pattern = engineering._phrase_re("the earliest of")
        assert pattern.search("to The  earliest\tof: x")
        assert pattern.search("x the earliest ofy") is None
        assert pattern.search("x `the earliest of` y") is None
        assert pattern.search("xthe earliest of y") is None

    def test_unnegated_lines(self):
        text = (
            "runs to the earliest of: a\nNOT the earliest of\n"
            "it is not by design the earliest of\nnot here. Then the earliest of y\n"
            "never mind; the earliest of z\nwithout it, the earliest of w\n"
        )
        pattern = engineering._phrase_re("the earliest of")
        assert engineering._unnegated_lines(text, pattern) == [1, 4, 5]

    def test_unnegated_phrases_hit_and_negated_synthesis(self):
        text = _with_carried("Intro.\nIts interval runs to the earliest of: a, b.\n")
        assert engineering._unnegated_phrases(text, "") == [(2, "the earliest of")]
        negated = _with_carried("Its interval ends at the first, NOT the earliest of them.\n")
        assert engineering._unnegated_phrases(negated, "") == []

    def test_carried_or_excerpt_stating_it_plain_clears_the_hit(self):
        synthesized = "Intro.\nIts interval runs to the earliest of: a, b.\n"
        both = _with_carried(synthesized, _CARRIED_TEXT + "Take the earliest of a and b.\n")
        assert engineering._unnegated_phrases(both, "") == []
        text = _with_carried(synthesized)
        assert engineering._unnegated_phrases(text, "Use the earliest of x.") == []
        assert engineering._unnegated_phrases(text, "NOT the earliest of x.") == [
            (2, "the earliest of")
        ]

    def test_no_heading_gives_nothing(self):
        assert engineering._unnegated_phrases("runs to the earliest of: a\n", "") == []

    def test_hits_come_in_line_order(self):
        text = _with_carried(
            "by file order here\nthe earliest of a\n",
            "NOT the earliest of x.\nNEVER by file order.\n",
        )
        assert engineering._unnegated_phrases(text, "") == [
            (1, "by file order"),
            (2, "the earliest of"),
        ]

    def test_sweep_returns_positions_and_logs_in_full(self, agent, tmp_path, caplog):
        _write_window(
            tmp_path,
            {
                6: _with_carried("Clean.\nNothing here.\n"),
                7: _with_carried("Intro.\nIts interval runs to the earliest of: a.\n"),
            },
        )
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            result = agent._warn_negated_phrases(_entries(2), 6, str(tmp_path), {})
        assert result == {1: [2]}
        assert _messages(caplog) == [
            "Milestone 7 states un-negated a phrase its directive text states only after "
            "NOT, NEVER or (not (check the line keeps the directive's polarity): "
            "line 2: the earliest of"
        ]

    def test_sweep_uses_the_excerpt_of_the_plan_position(self, agent, tmp_path):
        flagged = _with_carried("Runs to the earliest of: a.\n")
        _write_window(tmp_path, {1: flagged, 2: flagged})
        result = agent._warn_negated_phrases(
            _entries(2), 1, str(tmp_path), {0: "the earliest of b"}
        )
        assert result == {1: [1]}

    def test_sweep_skips_unreadable_files(self, agent, tmp_path, caplog):
        _write_window(
            tmp_path,
            {1: b"\xff\xfe\x00", 2: None, 3: _with_carried("Runs to the earliest of: a.\n")},
        )
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            result = agent._warn_negated_phrases(_entries(4), 1, str(tmp_path), {})
        assert result == {2: [1]}
        assert sum(m.startswith("Could not read") for m in _messages(caplog)) == 2


class TestContradictedSignatures:
    def test_close_paren(self):
        assert engineering._close_paren("f(a, (b)) -> T", 1) == 8
        assert engineering._close_paren("f(a`b) -> T", 1) == -1
        assert engineering._close_paren("f(a, b -> T", 1) == -1
        assert engineering._close_paren("f(" + "x" * 598 + ") -> T", 1) == 600
        assert engineering._close_paren("f(" + "x" * 599 + ") -> T", 1) == -1

    @pytest.mark.parametrize(
        "text, expected",
        [
            (") -> Dict[str, Any]: x", "Dict[str, Any]"),
            (")->str | None.", "str | None"),
            (") -> logging.Logger and", "logging.Logger"),
            (") -> Tuple[int, str] | None` ", "Tuple[int, str] | None"),
            (") -> str |", "str"),
            (") -> None. Then", "None"),
            (") x", None),
            (") -> `", None),
            (") -> ...", None),
            (") -> list[\nstr]", None),
            (") -> list[str", None),
            (") -> str | list[int", None),
            (") -> list[`str`]", None),
        ],
    )
    def test_return_type(self, text, expected):
        assert engineering._return_type(text, 1) == expected

    def test_signatures(self):
        text = (
            "Call `def f(x) -> int` and\ng(a,\n b) -> str | None, self.h(y) -> T, "
            "obj.m() -> X, k(`v`) -> int, n(x) no\n"
        )
        assert engineering._signatures(text) == [(1, "f", "int"), (2, "g", "str | None")]

    def test_split_top(self):
        assert engineering._split_top("a|b[c|d]|(e|f)", "|") == ["a", "b[c|d]", "(e|f)"]

    @pytest.mark.parametrize(
        "annotation, expected",
        [
            ("Dict[str, Any]", {"dict"}),
            ("typing.List[int]", {"list"}),
            ("logging.Logger", {"Logger"}),
            ("Optional[Path]", {"Path", "None"}),
            ("typing.Optional[Path]", {"Path", "None"}),
            ("Union[int, str]", {"int", "str"}),
            ("str | None", {"str", "None"}),
            ("Optional[Union[int, str]]", {"int", "str", "None"}),
            ("_CliFailureClass", {"_CliFailureClass"}),
            ("grade_fn", None),
            ("gradeFn", None),
            ("T", None),
            ("_T", None),
            ("_graded", None),
            ("int | grade_fn", None),
            ("Optional[x_y]", None),
        ],
    )
    def test_type_origins(self, annotation, expected):
        result = engineering._type_origins(annotation)
        assert result == (None if expected is None else frozenset(expected))

    def test_a_contradicting_signature_is_a_hit(self):
        text = _with_carried(
            "Intro.\nAdd `async def f(self, state: GraphState) -> Dict[str, Any]`.\n", ""
        )
        contract = "`async def f(self, state: GraphState) -> GraphState`"
        assert engineering._contradicted_signatures(text, contract) == [
            (2, "f", "Dict[str, Any]", ["GraphState"])
        ]

    @pytest.mark.parametrize(
        "synthesized, contract",
        [
            ("`def f() -> dict[str, str]`", "`def f() -> dict`"),
            ("`def f() -> logging.Logger`", "`def f() -> Logger`"),
            ("`def f() -> Path | None`", "`def f() -> Optional[Path]`"),
            ("`def f() -> str`", "`def f() -> int` in one class and `def f() -> str` in another"),
            ("`def f() -> str`", "`def other() -> int`"),
            ("`def f() -> Callable[[Path], Graded]`", "`f(root) -> grade_fn`"),
            ("`def f() -> plan_entries`", "`def f() -> list[str]`"),
            ("`def f() -> R`", "`def f() -> T`"),
        ],
    )
    def test_no_hit_pairs(self, synthesized, contract):
        assert engineering._contradicted_signatures(_with_carried(synthesized + "\n", ""), contract) == []

    def test_carried_signatures_count_and_no_heading_gives_nothing(self):
        text = _with_carried("`def f() -> str`\n", "`def f() -> int`\n")
        assert engineering._contradicted_signatures(text, "") == [(1, "f", "str", ["int"])]
        assert engineering._contradicted_signatures("`def f() -> str`", "`def f() -> int`") == []

    def test_stated_list_is_sorted_with_first_annotation_per_origin_set(self):
        contract = "`g() -> str` `g() -> Dict[str, int]` `g() -> dict` `g() -> int`"
        text = _with_carried("`def g() -> bytes`\n", "")
        assert engineering._contradicted_signatures(text, contract) == [
            (1, "g", "bytes", ["Dict[str, int]", "int", "str"])
        ]

    def test_sweep_returns_positions_and_logs_in_full(self, agent, tmp_path, caplog):
        _write_window(
            tmp_path,
            {
                6: _with_carried("Clean.\n", ""),
                7: _with_carried("Intro.\nAdd `def f() -> bytes`.\n", ""),
            },
        )
        contract = "`def f() -> int` and `def f() -> str`"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            result = agent._warn_contradicted_signatures(_entries(2), 6, str(tmp_path), contract)
        assert result == {1: [2]}
        assert _messages(caplog) == [
            "Milestone 7 gives f a return type the directive text never states for it "
            "(it states int or str): line 2: -> bytes"
        ]

    def test_sweep_skips_unreadable_files(self, agent, tmp_path, caplog):
        _write_window(
            tmp_path,
            {1: b"\xff\xfe\x00", 2: None, 3: _with_carried("`def f() -> bytes`\n", "")},
        )
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            result = agent._warn_contradicted_signatures(
                _entries(4), 1, str(tmp_path), "`def f() -> int`"
            )
        assert result == {2: [1]}
        assert sum(m.startswith("Could not read") for m in _messages(caplog)) == 2


def test_no_execute_declared_by_m17_inspection_only_placeholder_scan():
    tree = ast.parse(inspect.getsource(engineering))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = [n for n in node.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
            assert body, node.name


# --------------------------------------------------------------------------- M18

import asyncio  # noqa: E402

_PLAN2 = "1. Alpha — a\n2. Beta — b\n"
_MS = "### Milestone {n}: T{n}\n\n## Acceptance Criteria\n\n1. Done.\n\n## Verification\n\nRun tests.\n"
_PREAMBLE = engineering._CARRY_PREAMBLE


def _ms(n):
    return _MS.format(n=n)


def _exec_state(tmp_path, name="SD_01_X.md", directive="d"):
    return {
        "directive": directive,
        "project_context": str(tmp_path),
        "metadata": {"directive_path": str(tmp_path / name)},
    }


def _wire(agent, contract="", golden=_PLAN2, plan=None, gen=None):
    plan = golden if plan is None else plan
    agent._derive_stage65_sidecars = mock.AsyncMock(return_value=(contract, golden, plan))

    async def default_gen(prompt, number):
        return _ms(number)

    agent._generate_with_retry = mock.AsyncMock(side_effect=gen or default_gen)


async def _exec(agent, tmp_path, **kwargs):
    name = kwargs.pop("name", "SD_01_X.md")
    _wire(agent, **kwargs)
    return await agent.execute(_exec_state(tmp_path, name=name))


def _run_sync(coro):
    """Drive a coroutine on a private loop so a KeyboardInterrupt cannot escape into pytest."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _milestone_dir(tmp_path):
    return tmp_path / ".ai" / "milestones"


def _synthesis(tmp_path):
    return tmp_path / ".ai" / "synthesis"


def _text(tmp_path, number):
    return (_milestone_dir(tmp_path) / f"MILESTONE_{number}.md").read_text(encoding="utf-8")


class TestExecuteInputs:
    @pytest.mark.parametrize("key", ["directive", "project_context"])
    @pytest.mark.parametrize("value", ["absent", None, ""])
    async def test_missing_or_empty_required_key_raises_value_error(
        self, agent, tmp_path, key, value
    ):
        state = _exec_state(tmp_path)
        if value == "absent":
            del state[key]
        else:
            state[key] = value
        agent._derive_stage65_sidecars = mock.AsyncMock()
        with pytest.raises(ValueError) as info:
            await agent.execute(state)
        assert str(info.value) == f"LSEAgent.execute requires state['{key}']"
        agent._derive_stage65_sidecars.assert_not_called()

    @pytest.mark.parametrize("metadata", [{}, {"other": "x"}])
    async def test_missing_directive_path_raises_key_error_before_siblings(
        self, agent, tmp_path, metadata
    ):
        state = {"directive": "d", "project_context": str(tmp_path), "metadata": metadata}
        agent._derive_stage65_sidecars = mock.AsyncMock()
        agent._generate_milestone = mock.AsyncMock()
        with pytest.raises(KeyError):
            await agent.execute(state)
        agent._derive_stage65_sidecars.assert_not_called()
        agent._generate_milestone.assert_not_called()
        assert not (tmp_path / ".ai").exists()

    async def test_duplicate_ordinals_raise_with_zero_composer_calls(
        self, agent, tmp_path, monkeypatch
    ):
        _wire(agent)
        agent._generate_milestone = mock.AsyncMock()
        agent._finalize_plan = mock.Mock()
        monkeypatch.setattr(
            engineering, "_parse_plan", lambda text: [(3, "a", "x"), (3, "b", "y")]
        )
        with pytest.raises(RuntimeError) as info:
            await agent.execute(_exec_state(tmp_path))
        assert str(info.value).startswith("Duplicate milestone ordinal 3 in the parsed plan. ")
        agent._generate_milestone.assert_not_called()
        agent._finalize_plan.assert_not_called()

    async def test_clean_run_returns_exact_two_key_dict_and_leaves_state_alone(
        self, agent, tmp_path
    ):
        _write_window(tmp_path, {n: "old" for n in range(1, 6)})
        state = _exec_state(tmp_path)
        before = {k: v for k, v in state.items()}
        _wire(agent)
        result = await agent.execute(state)
        directory = _milestone_dir(tmp_path)
        assert result == {
            "agent_name": "lead_systems_engineer",
            "milestones_content": [
                str((directory / "MILESTONE_6.md").resolve()),
                str((directory / "MILESTONE_7.md").resolve()),
            ],
        }
        assert all(isinstance(p, str) for p in result["milestones_content"])
        assert state == before
        assert "milestones_content" not in state

    async def test_check_phase2_results_called_once_with_real_values(self, agent, tmp_path):
        _write_window(tmp_path, {n: "old" for n in range(1, 6)})
        _wire(agent)
        agent._run_phase2_generation = mock.AsyncMock(return_value="RESULTS")
        agent._check_phase2_results = mock.Mock()
        await agent.execute(_exec_state(tmp_path))
        gather_args = agent._run_phase2_generation.call_args.args
        plan_entries = gather_args[0]
        agent._check_phase2_results.assert_called_once()
        args = agent._check_phase2_results.call_args.args
        assert args == ("RESULTS", plan_entries, 6, str(tmp_path))
        assert args[1] is plan_entries
        assert [e[0] for e in plan_entries] == [6, 7]


_OFFSET_CONTRACT = (
    "## 1 Global\nGLOBAL-MARK\n## 2 Alpha\nALPHA-MARK\n## 3 Beta\nBETA-MARK\n"
    "## 4 Unmapped\nUNMAPPED-MARK\n"
)


def _recording_composer(agent, record):
    async def composer(number, title, description, plan_text, contract_excerpt=""):
        record[number] = contract_excerpt
        return (number, _ms(number))

    agent._generate_milestone = mock.AsyncMock(side_effect=composer)


class TestExcerptRouting:
    async def test_offset_golden_routes_excerpts_by_plan_position(self, agent, tmp_path):
        golden = (
            "**Global sections:** §1\n\n"
            "20. Alpha — a (Covers Contract §2)\n"
            "21. Beta — b (Covers Contract §3)\n"
        )
        _write_window(tmp_path, {5: "old"})
        _wire(agent, contract=_OFFSET_CONTRACT, golden=golden)
        seen = {}
        _recording_composer(agent, seen)
        await agent.execute(_exec_state(tmp_path))
        assert sorted(seen) == [6, 7]
        assert "ALPHA-MARK" in seen[6] and "BETA-MARK" not in seen[6]
        assert "BETA-MARK" in seen[7] and "ALPHA-MARK" not in seen[7]
        assert "GLOBAL-MARK" in seen[6] and "GLOBAL-MARK" in seen[7]
        assert "UNMAPPED-MARK" not in seen[6] + seen[7]

    async def test_unmapped_middle_bullet_does_not_shift_later_excerpts(self, agent, tmp_path):
        contract = "## 1 G\nGLOBAL\n## 2 One\nONE-MARK\n## 3 Three\nTHREE-MARK\n"
        golden = (
            "**Global sections:** §1\n\n"
            "1. A — a (Covers Contract §2)\n"
            "2. B — b\n"
            "3. C — c (Covers Contract §3)\n"
        )
        _wire(agent, contract=contract, golden=golden)
        seen = {}
        _recording_composer(agent, seen)
        await agent.execute(_exec_state(tmp_path))
        assert seen[2] == ""
        assert "THREE-MARK" in seen[3] and "ONE-MARK" not in seen[3]


class TestGenerateMilestone:
    async def test_passes_arguments_and_returns_pair(self, agent):
        agent._render_milestone_prompt = mock.Mock(return_value=("S", "H"))
        agent._generate_with_retry = mock.AsyncMock(return_value="CONTENT")
        result = await agent._generate_milestone(7, "T", "D", "plan", contract_excerpt="X")
        agent._render_milestone_prompt.assert_called_once_with(
            7, "T", "D", "plan", contract_excerpt="X"
        )
        agent._generate_with_retry.assert_awaited_once_with(("S", "H"), 7)
        assert result == (7, "CONTENT")

    async def test_excerpt_defaults_to_empty_string_by_keyword(self, agent):
        agent._render_milestone_prompt = mock.Mock(return_value=("S", "H"))
        agent._generate_with_retry = mock.AsyncMock(return_value="C")
        await agent._generate_milestone(1, "T", "D", "P")
        assert agent._render_milestone_prompt.call_args.kwargs == {"contract_excerpt": ""}
        assert agent._render_milestone_prompt.call_args.args == (1, "T", "D", "P")


def _archive(agent, tmp_path, titles, start, excerpts=None):
    entries = [(0, title, "d") for title in titles]
    agent._archive_lse_inputs(entries, "plan", excerpts or {}, start, str(tmp_path))


def _index_lines(tmp_path):
    return (_synthesis(tmp_path) / "INDEX.md").read_text(encoding="utf-8").splitlines()


def _cells(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


class TestArchive:
    async def test_archive_is_written_before_any_generation(self, agent, tmp_path):
        seen = {}

        async def composer(number, title, description, plan_text, contract_excerpt=""):
            if not seen:
                seen["files"] = sorted(p.name for p in _synthesis(tmp_path).iterdir())
            return (number, _ms(number))

        agent._generate_milestone = mock.AsyncMock(side_effect=composer)
        await agent._run_phase2_generation(
            [(1, "A", "a"), (2, "B", "b")], "plan", {}, 1, str(tmp_path)
        )
        assert seen["files"] == [
            "INDEX.md", "MILESTONE_1.prompt.md", "MILESTONE_2.prompt.md", "SYSTEM.md",
        ]
        assert (_synthesis(tmp_path) / "SYSTEM.md").read_text(encoding="utf-8") == agent._persona

    async def test_run_phase2_archives_with_five_positional_arguments(self, agent, tmp_path):
        agent._archive_lse_inputs = mock.Mock()
        agent._generate_milestone = mock.AsyncMock(side_effect=lambda n, *a, **k: (n, _ms(n)))
        entries, excerpts = [(1, "A", "a")], {0: "x"}
        await agent._run_phase2_generation(entries, "plan", excerpts, 4, str(tmp_path))
        agent._archive_lse_inputs.assert_called_once_with(
            entries, "plan", excerpts, 4, str(tmp_path)
        )
        assert agent._archive_lse_inputs.call_args.kwargs == {}

    def test_header_prompt_files_and_cumulative_rows(self, agent, tmp_path):
        _archive(agent, tmp_path, ["Alpha", "Beta"], 4)
        _archive(agent, tmp_path, ["Gamma"], 6)
        lines = _index_lines(tmp_path)
        assert lines[0] == "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
        assert lines[1] == "|---|---|---|---|---|---|"
        assert [_cells(line)[1] for line in lines[2:]] == ["Alpha", "Beta", "Gamma"]
        _, human = agent._render_milestone_prompt(4, "Alpha", "d", "plan", contract_excerpt="")
        assert (_synthesis(tmp_path) / "MILESTONE_4.prompt.md").read_text(
            encoding="utf-8"
        ) == human

    def test_replanned_milestone_replaces_its_row(self, agent, tmp_path):
        _archive(agent, tmp_path, ["Alpha", "Beta"], 4)
        _archive(agent, tmp_path, ["Beta again"], 5)
        rows = [_cells(line)[:2] for line in _index_lines(tmp_path)[2:]]
        assert rows == [["4", "Alpha"], ["5", "Beta again"]]

    def test_rows_sort_numerically(self, agent, tmp_path):
        _archive(agent, tmp_path, ["Ten"], 10)
        _archive(agent, tmp_path, ["Nine"], 9)
        assert [_cells(line)[0] for line in _index_lines(tmp_path)[2:]] == ["9", "10"]

    def test_model_column_is_the_default_gemini_model(self, blueprints, tmp_path):
        with mock.patch.object(
            engineering, "get_default_gemini_model", return_value="gemini-test"
        ), mock.patch.object(engineering.llm_factory, "create_llm_client"):
            instance = LSEAgent()
        _archive(instance, tmp_path, ["Alpha"], 1)
        assert _cells(_index_lines(tmp_path)[2])[2] == "gemini-test"

    def test_counts_are_grouped(self, agent, tmp_path):
        agent._render_milestone_prompt = mock.Mock(return_value=("s", "x" * 1234))
        _archive(agent, tmp_path, ["Alpha"], 1, {0: "y" * 1500})
        cells = _cells(_index_lines(tmp_path)[2])
        assert cells[3:5] == ["1,234", "1,500"]

    def test_sections_column(self, agent, tmp_path):
        excerpts = {
            0: "## 5.3 a\nx\n### 5.3b b\ny\n",
            1: "## 1 a\n### 1.1 b\n## 1 again\n",
            2: "text\n```\n## 9 hidden\n```\n## 2 shown\n",
            3: "",
        }
        _archive(agent, tmp_path, ["A", "B", "C", "D"], 1, excerpts)
        sections = [_cells(line)[5] for line in _index_lines(tmp_path)[2:]]
        assert sections == ["5.3, 5.3b", "1, 1.1", "2", "—"]


class TestWriteMilestone:
    async def test_one_response_is_one_file_decoy_intact(self, agent, tmp_path):
        bodies = {}

        async def gen(prompt, number):
            bodies[number] = f"{_ms(number)}\n### Milestone 99: decoy\nmore\n"
            return bodies[number]

        plan = "1. A — a\n2. B — b\n3. C — c\n"
        _wire(agent, golden=plan, gen=gen)
        await agent.execute(_exec_state(tmp_path))
        assert agent._generate_with_retry.await_count == 3
        for number in (1, 2, 3):
            text = _text(tmp_path, number)
            assert engineering._synthesized_part(text) == bodies[number]
            assert f"\n{engineering._CARRY_HEADING}\n" in text

    async def test_offset_entries_write_stamped_files(self, agent, tmp_path):
        async def composer(number, title, description, plan_text, contract_excerpt=""):
            return (number, f"### Milestone {20 + number - 6}: Name\n\nbody\n")

        agent._generate_milestone = mock.AsyncMock(side_effect=composer)
        await agent._run_phase2_generation(
            [(20, "A", "a"), (21, "B", "b")], "plan", {}, 6, str(tmp_path)
        )
        assert _text(tmp_path, 6).startswith("### Milestone 6: Name")
        assert _text(tmp_path, 7).startswith("### Milestone 7: Name")

    @pytest.mark.parametrize(
        "title, expected",
        [
            (" M1 - Timing", " Timing"),
            (" M1 – Timing", " Timing"),
            (" M1 — Timing", " Timing"),
            (" M1: Timing", " Timing"),
            (" Timing Report (M6)", " Timing Report"),
            (" M1 - Timing Report (M6)", " Timing Report"),
        ],
    )
    def test_local_labels_are_stripped_from_the_title_only(self, agent, tmp_path, title, expected):
        body = "\nM1 - body (M6)\n\n### Milestone 3: M3 - later (M3)\n"
        agent._write_milestone(10, f"### Milestone 3:{title}\n{body}", str(tmp_path))
        assert _text(tmp_path, 10) == f"### Milestone 10:{expected}\n{body}"

    @pytest.mark.parametrize(
        "title", [" M2M Bridge", " M2-Bridge", " M2", " (M6)", " M1 - ", " Retry M2 - later"]
    )
    def test_kept_titles_are_written_unchanged(self, agent, tmp_path, title):
        agent._write_milestone(10, f"### Milestone 3:{title}\nbody\n", str(tmp_path))
        assert _text(tmp_path, 10) == f"### Milestone 10:{title}\nbody\n"

    def test_blank_remaining_title_returns_content_unchanged(self, monkeypatch):
        monkeypatch.setattr(
            engineering,
            "_LOCAL_LABEL_LEAD_RE",
            re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+"),
        )
        text = "### Milestone 10: M1 - \nbody\n"
        assert engineering._strip_local_label(text) == text

    def test_a_missing_heading_is_written_unchanged_with_a_warning(
        self, agent, tmp_path, caplog
    ):
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._write_milestone(7, "no heading here\n", str(tmp_path))
        assert _text(tmp_path, 7) == "no heading here\n"
        assert _messages(caplog) == [
            "No '### Milestone' heading found to normalize in milestone 7"
        ]


class TestFailedRun:
    async def test_cancelled_generation_cleans_window_and_keeps_prompts(self, agent, tmp_path):
        async def gen(prompt, number):
            if number == 2:
                raise asyncio.CancelledError()
            return _ms(number)

        with pytest.raises(RuntimeError) as info:
            await _exec(agent, tmp_path, golden="1. A — a\n2. B — b\n3. C — c\n", gen=gen)
        message = str(info.value)
        assert "Incomplete milestone generation: 2/3 succeeded" in message
        assert "Missing milestones: [2]" in message
        assert "Errors: ['CancelledError: ']" in message
        assert not list(_milestone_dir(tmp_path).glob("MILESTONE_[0-9]*.md"))
        names = sorted(p.name for p in _synthesis(tmp_path).glob("MILESTONE_*.prompt.md"))
        assert names == ["MILESTONE_1.prompt.md", "MILESTONE_2.prompt.md", "MILESTONE_3.prompt.md"]

    async def test_non_tuple_result_is_an_invalid_shape(self, agent, tmp_path):
        async def composer(number, *args, **kwargs):
            return "bad" if number == 2 else (number, _ms(number))

        agent._generate_milestone = mock.AsyncMock(side_effect=composer)
        with pytest.raises(RuntimeError) as info:
            await agent._run_phase2_generation(
                [(1, "A", "a"), (2, "B", "b")], "plan", {}, 1, str(tmp_path)
            )
        assert "invalid result shape: 'bad'" in str(info.value)

    async def test_a_failed_generation_writes_nothing(self, agent, tmp_path):
        async def composer(number, *args, **kwargs):
            if number == 2:
                raise RuntimeError("boom")
            return (number, _ms(number))

        agent._generate_milestone = mock.AsyncMock(side_effect=composer)
        agent._write_milestone = mock.Mock()
        with pytest.raises(RuntimeError, match="Incomplete milestone generation"):
            await agent._run_phase2_generation(
                [(1, "A", "a"), (2, "B", "b")], "plan", {}, 1, str(tmp_path)
            )
        agent._write_milestone.assert_not_called()

    def _fail_write_on_three(self, agent, exc):
        real = agent._write_milestone

        def fake(num, content, project_context):
            if num == 3:
                raise exc
            return real(num, content, project_context)

        agent._write_milestone = fake

    @pytest.mark.parametrize("exc", [OSError("disk"), KeyboardInterrupt()])
    def test_write_failure_cleans_the_window_and_keeps_older_files(self, agent, tmp_path, exc):
        _write_window(tmp_path, {1: "keep"})
        self._fail_write_on_three(agent, exc)
        with pytest.raises(type(exc)):
            _run_sync(
                _exec(agent, tmp_path, golden="1. A — a\n2. B — b\n3. C — c\n")
            )
        for number in (2, 3, 4):
            assert not (_milestone_dir(tmp_path) / f"MILESTONE_{number}.md").exists()
        assert _text(tmp_path, 1) == "keep"

    def test_unlink_failure_never_masks_the_original_exception(
        self, agent, tmp_path, monkeypatch, caplog
    ):
        self._fail_write_on_three(agent, KeyboardInterrupt())
        real_unlink = Path.unlink

        def fake_unlink(self, *args, **kwargs):
            if self.name == "MILESTONE_1.md":
                raise OSError("busy")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fake_unlink)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            with pytest.raises(KeyboardInterrupt):
                _run_sync(_exec(agent, tmp_path, golden="1. A — a\n2. B — b\n3. C — c\n"))
        assert not (_milestone_dir(tmp_path) / "MILESTONE_2.md").exists()
        assert _messages(caplog) == []

    def test_missing_realized_file_raises_and_cleans_the_window(self, agent, tmp_path):
        _write_window(tmp_path, {1: "keep", 2: "two"})
        with pytest.raises(RuntimeError) as info:
            agent._check_phase2_results([], [(2, "a", "x"), (3, "b", "y")], 2, str(tmp_path))
        assert str(info.value) == "Missing expected milestone files: {3}"
        assert not (_milestone_dir(tmp_path) / "MILESTONE_2.md").exists()
        assert (_milestone_dir(tmp_path) / "MILESTONE_1.md").exists()

    def test_near_miss_names_are_not_realized_files(self, agent, tmp_path):
        directory = _milestone_dir(tmp_path)
        directory.mkdir(parents=True)
        for name in (
            "MILESTONE_3_old.md", "MILESTONE_3x.md", "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        ):
            (directory / name).write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError) as info:
            agent._check_phase2_results([], [(3, "a", "x")], 3, str(tmp_path))
        assert str(info.value) == "Missing expected milestone files: {3}"


_DARK = "contract sections in no milestone slice: {} — prescription the LSE will never see"
_NESTED = (
    "## 1 G\ng\n## 4 Top\nt\n### 4.1 Mid\nm\n#### 4.1.1 Leaf\nl\n### 4.2 Sib\ns\n"
)


def _dark_messages(caplog):
    return [m for m in _messages(caplog) if m.startswith("contract sections in no")]


async def _coverage(agent, tmp_path, caplog, contract, golden):
    with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
        await _exec(agent, tmp_path, contract=contract, golden=golden)
    return _dark_messages(caplog)


class TestCoverageSweep:
    async def test_closure_covers_ancestor_and_descendant_but_not_sibling(
        self, agent, tmp_path, caplog
    ):
        golden = "**Global sections:** §1\n\n1. A — a (Covers Contract §4.1)\n"
        assert await _coverage(agent, tmp_path, caplog, _NESTED, golden) == [_DARK.format("['4.2']")]

    async def test_empty_scope_map_logs_nothing(self, agent, tmp_path, caplog):
        assert await _coverage(agent, tmp_path, caplog, _NESTED, "1. A — a\n") == []

    async def test_fully_covered_contract_logs_nothing(self, agent, tmp_path, caplog):
        golden = "**Global sections:** §1\n\n1. A — a (Covers Contract §4)\n"
        assert await _coverage(agent, tmp_path, caplog, _NESTED, golden) == []

    async def test_repeated_dark_ids_are_named_once(self, agent, tmp_path, caplog):
        contract = "## 1 G\ng\n## 4 T\nt\n## 4.2 A\na\n## 4.2 B\nb\n"
        golden = "**Global sections:** §1\n\n1. A — a (Covers Contract §1)\n"
        assert await _coverage(agent, tmp_path, caplog, contract, golden) == [
            _DARK.format("['4', '4.2']")
        ]

    async def test_gate_section_exempts_itself_and_descendants_only(self, agent, tmp_path, caplog):
        golden = (
            "**Global sections:** §1\n**Gate sections:** §4.1\n\n1. A — a (Covers Contract §1)\n"
        )
        assert await _coverage(agent, tmp_path, caplog, _NESTED, golden) == [
            _DARK.format("['4', '4.2']")
        ]

    @pytest.mark.parametrize(
        "gate",
        [
            "**Gate sections:**\n4 and 4.1 are described below\n",
            "```\n**Gate sections:** §4\n```\n",
            "**Gate sections:** `§4`\n",
        ],
    )
    async def test_non_gate_lines_name_no_gate(self, agent, tmp_path, caplog, gate):
        golden = f"{gate}**Global sections:** §1\n\n1. A — a (Covers Contract §1)\n"
        assert await _coverage(agent, tmp_path, caplog, _NESTED, golden) == [
            _DARK.format("['4', '4.1', '4.1.1', '4.2']")
        ]

    async def test_gate_section_is_not_added_to_the_slice(self, agent, tmp_path, caplog):
        contract = (
            "## 1 G\ng\n## 7 Top\nt\n### 7.1 One\nSEVEN-ONE\n### 7.2 Two\nSEVEN-TWO\n"
            "#### 7.2.1 Deep\nSEVEN-TWO-ONE\n"
        )
        golden = (
            "**Global sections:** §1\n**Gate sections:** §7.2\n\n"
            "1. A — a (Covers Contract §7.1)\n"
        )
        seen = {}
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            _wire(agent, contract=contract, golden=golden)
            _recording_composer(agent, seen)
            await agent.execute(_exec_state(tmp_path))
        assert _dark_messages(caplog) == []
        assert "SEVEN-ONE" in seen[1]
        assert "SEVEN-TWO" not in seen[1]

    async def test_ranged_gate_expands(self, agent, tmp_path, caplog):
        contract = (
            "## 1 G\ng\n## 7 T\nt\n### 7.1 a\na\n### 7.2 b\nb\n### 7.3 c\nc\n### 7.4 d\nd\n"
        )
        golden = (
            "**Global sections:** §1\n**Gate sections:** §7.1–7.3\n\n"
            "1. A — a (Covers Contract §1)\n"
        )
        assert await _coverage(agent, tmp_path, caplog, contract, golden) == [
            _DARK.format("['7', '7.4']")
        ]


_TAG_LITERAL = 're.compile(r"' + _TAG + ':\\s*(\\S+)")'


class TestRunLevelSweeps:
    async def test_regex_literal_casualty_in_the_contract_is_warned_once(
        self, agent, tmp_path, caplog
    ):
        contract = f"## 1 G\nx = {_TAG_LITERAL}\n"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await _exec(agent, tmp_path, contract=contract)
        found = engineering._strip_casualties(contract)[0]
        expected = (
            "The " + _TAG + " strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {found}"
        )
        assert _messages(caplog).count(expected) == 1

    async def test_code_span_casualty_in_an_unlisted_section_is_warned_once(
        self, agent, tmp_path, caplog
    ):
        line = "see `go " + _TAG + ": x.py` now"
        contract = f"## 1 G\ng\n## 2 H\n{line}\n"
        golden = "**Global sections:** §1\n\n1. A — a (Covers Contract §1)\n"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await _exec(agent, tmp_path, contract=contract, golden=golden)
        expected = (
            "The " + _TAG + " strip alters a code span before the planner sees it "
            "(keep the tag outside the span, or split the marker into two adjacent "
            f"literals): {line}"
        )
        assert _messages(caplog).count(expected) == 1

    @pytest.mark.parametrize(
        "line, warning",
        [
            (
                "- It contains no stubs.",
                "Milestone 1 prescribes an absence without the inspection-only marker "
                "(a test may assert a later method is absent): - It contains no stubs.",
            ),
            (
                "Asserts the body raises NotImplementedError.",
                "Milestone 1 pins a placeholder body to NotImplementedError (the milestone "
                "that fills it in will break the test): Asserts the body raises NotImplementedError.",
            ),
            (
                "Verify no stub methods remain for later work.",
                "Milestone 1 verifies a scoped absence (test it behaviourally; a source grep "
                "breaks when a later milestone uses the name for another purpose): "
                "Verify no stub methods remain for later work.",
            ),
        ],
    )
    async def test_step_9a_scans_warn(self, agent, tmp_path, caplog, line, warning):
        async def gen(prompt, number):
            return f"### Milestone {number}: T\n\n{line}\n"

        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await _exec(agent, tmp_path, golden="1. A — a\n", gen=gen)
        assert warning in _messages(caplog)

    async def test_step_9e_flags_an_unnegated_phrase(self, agent, tmp_path, caplog):
        golden = "1. Alpha — a\n   NOT the earliest of the three.\n   *Carry:* §4.3 (2)\n"

        async def gen(prompt, number):
            return f"### Milestone {number}: T\n\nIt runs to the earliest of: a.\n"

        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await _exec(agent, tmp_path, contract=_CONTRACT, golden=golden, gen=gen)
        assert (
            "Milestone 1 states un-negated a phrase its directive text states only after "
            "NOT, NEVER or (not (check the line keeps the directive's polarity): line 3: "
            "the earliest of"
        ) in _messages(caplog)

    async def test_step_9f_flags_a_contradicted_signature(self, agent, tmp_path, caplog):
        contract = (
            "## 4.3 Thing\nintro\n(1) first\n(2) second\n\n## 5 Sig\nThe API is `def run_it(x) -> int`.\n"
        )
        golden = "1. A — a\n   *Carry:* §4.3 (2)\n"

        async def gen(prompt, number):
            return f"### Milestone {number}: T\n\nWrite `def run_it(x) -> str`.\n"

        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await _exec(agent, tmp_path, contract=contract, golden=golden, gen=gen)
        assert (
            "Milestone 1 gives run_it a return type the directive text never states for it "
            "(it states int): line 3: -> str"
        ) in _messages(caplog)

    async def test_sweep_order_and_lse_wrote_last(self, agent, tmp_path, caplog):
        order = []
        names = [
            "_append_carries", "_warn_absence_prescriptions",
            "_warn_negated_phrases", "_warn_contradicted_signatures",
        ]
        for name in names:
            def make(real, name):
                def spy(*args, **kwargs):
                    order.append(name)
                    return real(*args, **kwargs)
                return spy
            setattr(agent, name, make(getattr(agent, name), name))

        class Marker(logging.Handler):
            def emit(self, record):
                if record.getMessage().startswith("LSE wrote"):
                    order.append("LSE wrote")

        handler = Marker()
        engineering.logger.addHandler(handler)
        try:
            with caplog.at_level(logging.INFO, logger=engineering.logger.name):
                await _exec(agent, tmp_path)
        finally:
            engineering.logger.removeHandler(handler)
        assert order == names + ["LSE wrote"]

    async def test_clean_run_logs_lse_wrote(self, agent, tmp_path, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await _exec(agent, tmp_path)
        assert "LSE wrote 2 milestone file(s) starting at MILESTONE_1.md." in _messages(
            caplog, logging.INFO
        )

    @pytest.mark.parametrize("failure", ["gather", "count-check", "carry"])
    async def test_failures_suppress_lse_wrote(self, agent, tmp_path, caplog, failure):
        async def gen(prompt, number):
            if failure == "gather" and number == 2:
                raise RuntimeError("boom")
            return _ms(number)

        _wire(agent, gen=gen)
        if failure == "count-check":
            agent._run_phase2_generation = mock.AsyncMock(return_value=[])
        if failure == "carry":
            agent._append_carries = mock.Mock(side_effect=RuntimeError("carry"))
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            with pytest.raises(RuntimeError):
                await agent.execute(_exec_state(tmp_path))
        assert not any(m.startswith("LSE wrote") for m in _messages(caplog, logging.INFO))


_CARRY_GOLDEN = (
    "1. Alpha — a\n"
    f"   *Must-carry (amendment #12):* keep this. {_TAG}: x.py\n"
    "   *Carry:* §4.3 (2)–(3)\n"
    "2. Beta — b\n"
    "   *Carry:* §4.3 (2)\n"
)


class TestCarriedText:
    async def test_carried_text_is_appended_to_generated_files_only(self, agent, tmp_path):
        _write_window(tmp_path, {n: "old" for n in range(1, 6)})
        await _exec(agent, tmp_path, contract=_CONTRACT, golden=_CARRY_GOLDEN)
        appendices = engineering._carry_appendices(_CARRY_GOLDEN, _CONTRACT)
        for ordinal, number in ((1, 6), (2, 7)):
            expected = (
                _ms(number).rstrip("\n")
                + f"\n\n{_HEADING}\n\n{_PREAMBLE}\n\n{appendices[ordinal]}\n"
            )
            assert _text(tmp_path, number) == expected
        first = _text(tmp_path, 6)
        assert "keep this." in first and "amendment" not in first and _TAG not in first
        assert _text(tmp_path, 5) == "old"

    async def test_no_golden_appends_nothing(self, agent, tmp_path):
        await _exec(agent, tmp_path, golden="", plan=_PLAN2)
        assert _text(tmp_path, 1) == _ms(1)

    async def test_unresolvable_reference_raises_before_any_generation(self, agent, tmp_path):
        golden = "1. A — a\n   *Carry:* §9.9 (1)\n"
        _wire(agent, contract=_CONTRACT, golden=golden)
        with pytest.raises(RuntimeError):
            await agent.execute(_exec_state(tmp_path))
        agent._generate_with_retry.assert_not_called()
        assert not _milestone_dir(tmp_path).exists()

    async def test_absence_in_carried_text_raises_no_absence_warning(
        self, agent, tmp_path, caplog
    ):
        golden = "1. A — a\n   The module contains no stubs.\n   *Carry:* §4.3 (2)\n"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await _exec(agent, tmp_path, contract=_CONTRACT, golden=golden)
        assert not any("prescribes an absence" in m for m in _messages(caplog))
        assert "The module contains no stubs." in _text(tmp_path, 1)

    async def test_archived_prompt_has_no_carried_heading(self, agent, tmp_path):
        await _exec(agent, tmp_path, contract=_CONTRACT, golden=_CARRY_GOLDEN)
        prompt = (_synthesis(tmp_path) / "MILESTONE_1.prompt.md").read_text(encoding="utf-8")
        assert _HEADING not in prompt
        assert _HEADING in _text(tmp_path, 1)

    async def test_append_logs_its_count(self, agent, tmp_path, caplog):
        golden = "".join(f"{n}. B{n} — b\n   *Carry:* §4.3 (2)\n" for n in (1, 2, 3))
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await _exec(agent, tmp_path, contract=_CONTRACT, golden=golden)
        assert (
            "Appended the directive's own text to 3 milestone file(s) under "
            "'## Carried from the directive'."
        ) in _messages(caplog, logging.INFO)


def _warnings_file(tmp_path):
    return _synthesis(tmp_path) / "WARNINGS.md"


def _log_in_step_6c(agent, *records):
    def sweep(plan_text, contract_text):
        for level, message, args in records:
            engineering.logger.log(level, message, *args)

    agent._warn_strip_casualties = sweep


class TestWarningsRecord:
    async def test_records_are_written_and_still_reach_the_handlers(
        self, agent, tmp_path, caplog
    ):
        _log_in_step_6c(
            agent,
            (logging.INFO, "quiet", ()),
            (logging.WARNING, "first %s", ("one",)),
            (logging.ERROR, "second\nline", ()),
        )
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await _exec(agent, tmp_path)
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == (
            "## SD_01_X.md\n\n- first one\n- second\n  line\n\n2 warning(s).\n\n"
        )
        messages = [r.getMessage() for r in caplog.records]
        assert {"quiet", "first one", "second\nline"} <= set(messages)

    async def test_a_warning_is_on_disk_while_the_run_is_in_progress(self, agent, tmp_path):
        _log_in_step_6c(agent, (logging.WARNING, "early", ()))
        seen = []

        async def gen(prompt, number):
            seen.append(_warnings_file(tmp_path).read_text(encoding="utf-8"))
            return _ms(number)

        await _exec(agent, tmp_path, gen=gen)
        assert seen[0] == "## SD_01_X.md\n\n- early\n"

    async def test_clean_run(self, agent, tmp_path):
        await _exec(agent, tmp_path)
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == (
            "## SD_01_X.md\n\n0 warning(s).\n\n"
        )

    async def test_stopped_runs_record_the_exception_and_reraise_it(self, agent, tmp_path):
        _log_in_step_6c(agent, (logging.WARNING, "w", ()))
        boom = RuntimeError("boom")
        _wire(agent)
        agent._finalize_plan = mock.Mock(side_effect=boom)
        with pytest.raises(RuntimeError) as info:
            await agent.execute(_exec_state(tmp_path))
        assert info.value is boom
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == (
            "## SD_01_X.md\n\n- w\n\nStopped by RuntimeError after 1 warning(s).\n\n"
        )

    async def test_cancelled_run(self, agent, tmp_path):
        stop = asyncio.CancelledError()
        _wire(agent)
        agent._finalize_plan = mock.Mock(side_effect=stop)
        with pytest.raises(asyncio.CancelledError) as info:
            await agent.execute(_exec_state(tmp_path))
        assert info.value is stop
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == (
            "## SD_01_X.md\n\nStopped by CancelledError after 0 warning(s).\n\n"
        )

    async def test_step_three_failure(self, agent, tmp_path):
        agent._derive_stage65_sidecars = mock.AsyncMock(side_effect=RuntimeError("no sidecar"))
        with pytest.raises(RuntimeError):
            await agent.execute(_exec_state(tmp_path))
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == (
            "## SD_01_X.md\n\nStopped by RuntimeError after 0 warning(s).\n\n"
        )

    async def test_a_second_directive_appends_its_own_section(self, agent, tmp_path):
        await _exec(agent, tmp_path)
        await _exec(agent, tmp_path, name="SD_02_Y.md")
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == (
            "## SD_01_X.md\n\n0 warning(s).\n\n## SD_02_Y.md\n\n0 warning(s).\n\n"
        )

    async def test_the_filter_is_detached_after_a_run_and_after_a_failure(
        self, agent, tmp_path
    ):
        def attached():
            return [f for f in engineering.logger.filters if isinstance(f, engineering._WarningsRecord)]

        await _exec(agent, tmp_path)
        before = _warnings_file(tmp_path).read_text(encoding="utf-8")
        engineering.logger.warning("after the run")
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == before
        assert attached() == []

        agent._finalize_plan = mock.Mock(side_effect=RuntimeError("x"))
        with pytest.raises(RuntimeError):
            await agent.execute(_exec_state(tmp_path))
        assert attached() == []

    async def test_an_unwritable_warnings_file_does_not_stop_the_run(
        self, agent, tmp_path, caplog
    ):
        _warnings_file(tmp_path).mkdir(parents=True)
        _log_in_step_6c(agent, (logging.WARNING, "still seen", ()))
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            result = await _exec(agent, tmp_path)
        assert result["agent_name"] == "lead_systems_engineer"
        assert "still seen" in _messages(caplog)

    def test_an_unrenderable_message_is_written_raw(self, tmp_path):
        record = engineering._WarningsRecord(tmp_path, "SD_01_X.md")
        log_record = logging.LogRecord(
            "n", logging.WARNING, "p", 1, "x %d", ("not a number",), None
        )
        assert record.filter(log_record) is True
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == "## SD_01_X.md\n\n- x %d\n"

    def test_filter_returns_true_below_warning_and_writes_nothing(self, tmp_path):
        record = engineering._WarningsRecord(tmp_path, "SD_01_X.md")
        info = logging.LogRecord("n", logging.INFO, "p", 1, "fine", (), None)
        assert record.filter(info) is True
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == "## SD_01_X.md\n\n"

    @pytest.mark.parametrize("break_state", ["no-path", "empty-directive"])
    async def test_a_refused_run_creates_no_ai_directory(self, agent, tmp_path, break_state):
        state = _exec_state(tmp_path)
        if break_state == "no-path":
            state["metadata"] = {}
            expected = KeyError
        else:
            state["directive"] = ""
            expected = ValueError
        with pytest.raises(expected):
            await agent.execute(state)
        assert not (tmp_path / ".ai").exists()

    def test_every_write_recreates_the_synthesis_directory(self, tmp_path):
        import shutil

        record = engineering._WarningsRecord(tmp_path, "SD_01_X.md")
        shutil.rmtree(_synthesis(tmp_path))
        record.close(None)
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == "0 warning(s).\n\n"
