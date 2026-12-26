"""Unit tests for the LSEAgent class, shared helpers and plan methods."""
import ast
import asyncio
import inspect
import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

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
def blueprints(tmp_path):
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text("PERSONA TEXT", encoding="utf-8")
    return tmp_path


@pytest.fixture
def agent(blueprints):
    with patch.object(engineering, "get_default_gemini_model", return_value="gemini-test"), \
         patch.object(engineering, "resolve_blueprints_dir", return_value=blueprints), \
         patch("app.core.llm_factory.create_llm_client") as factory:
        factory.return_value = MagicMock()
        yield LSEAgent()


class TestLSEAgentConstruction:
    def test_lse_agent_init_llm_factory_kwargs(self, blueprints):
        with patch.object(engineering, "get_default_gemini_model", return_value="gemini-test"), \
             patch.object(engineering, "resolve_blueprints_dir", return_value=blueprints), \
             patch("app.core.llm_factory.create_llm_client") as factory:
            lse = LSEAgent()
        factory.assert_called_once_with(
            provider="google", model="gemini-test", max_output_tokens=65536
        )
        assert lse._model == "gemini-test"
        assert lse._persona == "PERSONA TEXT"
        assert lse._llm is factory.return_value

    def test_missing_model_raises_value_error(self, blueprints):
        with patch.object(engineering, "get_default_gemini_model", side_effect=ValueError("no model")), \
             patch.object(engineering, "resolve_blueprints_dir", return_value=blueprints), \
             patch("app.core.llm_factory.create_llm_client") as factory:
            with pytest.raises(ValueError):
                LSEAgent()
        factory.assert_not_called()

    def test_missing_persona_raises_naming_path(self, tmp_path):
        expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"
        with patch.object(engineering, "get_default_gemini_model", return_value="gemini-test"), \
             patch.object(engineering, "resolve_blueprints_dir", return_value=tmp_path), \
             patch("app.core.llm_factory.create_llm_client") as factory:
            with pytest.raises(RuntimeError) as excinfo:
                LSEAgent()
        assert str(excinfo.value).startswith(f"LSE persona file not found: {expected}")
        factory.assert_not_called()

    def test_load_persona_ast_single_exit(self):
        tree = ast.parse(inspect.getsource(_load_lse_persona))
        nodes = list(ast.walk(tree))
        assert sum(isinstance(n, ast.Return) for n in nodes) == 1
        assert sum(isinstance(n, ast.Raise) for n in nodes) == 1

    def test_no_placeholder_function_bodies(self):
        tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))

        def is_placeholder(stmt):
            if isinstance(stmt, ast.Pass):
                return True
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                    and stmt.value.value is Ellipsis:
                return True
            if isinstance(stmt, ast.Raise):
                exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
                return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
            return False

        found = 0
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found += 1
                body = [
                    s for s in node.body
                    if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                            and isinstance(s.value.value, str))
                ]
                assert not (body and all(is_placeholder(s) for s in body)), node.name
        assert found > 0


class TestSharedHelpers:
    def test_directive_path(self, agent):
        state = {"metadata": {"directive_path": "/x/y/d.md"}}
        assert agent._directive_path(state) == Path("/x/y/d.md")

    def test_sidecar(self, agent):
        assert agent._sidecar(Path("/x/y/d.md"), ".golden.md") == Path("/x/y/d.golden.md")

    def test_normalize_section_id(self):
        assert _normalize_section_id(" § 4.7.1 ") == "4.7.1"
        assert _normalize_section_id("4.7.1") == "4.7.1"


class TestExtractGoldenPath:
    def test_missing_wisdom(self):
        assert _extract_golden_path("# D\n### Golden Path\nbody\n") is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Other\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_h1_terminates_golden_path(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n"
        assert _extract_golden_path(text) == "body"

    def test_h4_does_not_terminate_golden_path(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n"
        assert _extract_golden_path(text) == "body\n#### Sub\nmore"

    def test_next_heading_immediately_after_golden_path(self):
        text = "## Distilled Wisdom\n### Golden Path\n### Pitfalls\nx\n"
        assert _extract_golden_path(text) is None

    def test_golden_path_outside_wisdom_section_ignored(self):
        text = "## Distilled Wisdom\nintro\n## Later\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_golden_path_found_when_present(self):
        text = "## Distilled Wisdom\n### Golden Path\n1. a\n2. b\n\n### Pitfalls\nx\n"
        assert _extract_golden_path(text) == "1. a\n2. b"


class TestParsePlan:
    def test_em_dash(self):
        assert _parse_plan("1. Title — Scope") == [(1, "Title", "Scope")]

    def test_first_separator_split_only(self):
        assert _parse_plan("1. A: b: c — d") == [(1, "A", "b: c — d")]

    def test_leading_list_marker_strip(self):
        assert _parse_plan("-1. A — a\n**2. B** — b\n- 3. C — c") == [(3, "C", "c")]

    def test_star_marker_strip(self):
        assert _parse_plan("* 5. E — e") == [(5, "E", "e")]

    def test_bold_wrapping_separator(self):
        assert _parse_plan("12. **M12 - Derive: Sidecars and routing.**") == [
            (12, "M12 - Derive", "Sidecars and routing.")
        ]

    def test_non_entry_lines_skipped(self):
        text = "Here is the plan:\n\n1. **M1 - A**: a\n\nThat is all.\n"
        assert _parse_plan(text) == [(1, "M1 - A", "a")]

    def test_indented_lines_skipped(self):
        text = "1. A — a\n   2. sub — x\n\t3. tab — y\n4. D — d"
        assert _parse_plan(text) == [(1, "A", "a"), (4, "D", "d")]

    def test_en_dash_and_no_separator(self):
        assert _parse_plan("1. A – b\n2. Plain") == [(1, "A", "b"), (2, "Plain", "")]


class TestGeneratePlan:
    async def test_prompt_assembly_three_sections_in_order(self, agent):
        agent._llm.generate = AsyncMock(return_value=MagicMock(text="PLAN"))
        result = await agent._generate_plan({"directive": "DIRECTIVE BODY"})
        assert result == "PLAN"
        system, human = agent._llm.generate.call_args.args
        assert system == "PERSONA TEXT"
        i1 = human.index("# Directive Content")
        i2 = human.index("# Supplementary Context")
        i3 = human.index("# Output Instructions")
        assert i1 < human.index("DIRECTIVE BODY") < i2 < i3
        assert engineering._PLANNING_FORMAT_OVERRIDE in human[i2:i3]
        assert "List each milestone as:" in human[i3:]

    async def test_logs_planning_mode_at_info(self, agent, caplog):
        seen = []

        async def fake_generate(system, human):
            seen.append([r.getMessage() for r in caplog.records])
            return MagicMock(text="PLAN")

        agent._llm.generate = fake_generate
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._generate_plan({"directive": "d"})
        records = [r for r in caplog.records
                   if r.getMessage() == "Generating milestone plan in planning mode."]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].name == engineering.__name__
        assert "Generating milestone plan in planning mode." in seen[0]


# --- M11: _strip_produces_tags, _PROMPT_CONTRACT, _render_milestone_prompt -------------

_TAG = "@" "produces:"
_INC = "@" "incident:"

_EXPECTED_PRECEDENCE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)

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

strip = engineering._strip_produces_tags


class TestTagRegexes:
    def test_produces_tag_re_pattern_and_sub(self):
        assert engineering._PRODUCES_TAG_RE.pattern == r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"
        assert engineering._PRODUCES_TAG_RE.sub("", "x " + _TAG + " SD-03/x[1] y") == "x y"

    def test_other_patterns_literal(self):
        assert engineering._PARENTHESIZED_TAGS_RE.pattern == (
            r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)"
        )
        assert engineering._WRAPPED_PRODUCES_TAG_RE.pattern == (
            r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
        )
        assert engineering._EMPTY_LIST_ITEM_RE.pattern == r"^\s*(?:[-*+]|\d+\.)?\s*$"


class TestStripProducesTags:
    def test_no_tag_returns_input_untouched(self):
        text = "plain  \n- \n\t\n"
        assert strip(text) == text

    def test_orphan_list_items_dropped(self):
        text = f"keep\n- {_TAG} SD-01/a\n1. {_TAG} SD-02/b\nend"
        assert strip(text) == "keep\nend"

    def test_orphan_star_and_plus_bullets_dropped(self):
        assert strip(f"a\n* {_TAG} X/y\n+ {_TAG} X/z\nb") == "a\nb"

    @pytest.mark.parametrize("src, expected", [
        (f"a guard ({_TAG} SD-01/x). A default\n", "a guard. A default\n"),
        (f"call ({_TAG} A/b {_TAG} C/d), then\n", "call, then\n"),
        (f"x ({_TAG} A/b and more)\n", "x (and more)\n"),
        (f"f() (see 4) {_TAG} A/b\n", "f() (see 4)\n"),
        (f"keep\n   ({_TAG} A/b)\nend\n", "keep\nend\n"),
        (f"a guard ({_TAG} SD-01/x ). End\n", "a guard. End\n"),
        (f"a guard (\x60{_TAG} A/b\x60, \x60{_TAG} C/d\x60). End\n", "a guard. End\n"),
    ])
    def test_parenthesized_cases(self, src, expected):
        assert strip(src) == expected

    def test_wrapped_tag_alone_on_line(self):
        assert strip(f"text\n{_TAG}\nSD-03/x.y\nmore") == "text\n\n\nmore"

    def test_wrapped_tag_after_list_marker(self):
        assert strip(f"- {_TAG}\nSD-03/x.y\nnext\n") == "-\n\nnext\n"

    def test_wrapped_tag_after_text(self):
        assert strip(f"Keep the rule. {_TAG}\nSD-03/x.y\nnext\n") == "Keep the rule.\n\nnext\n"

    def test_mention_ending_line_is_no_tag(self):
        src = f"ends in \x60{_TAG}\x60\nNext words stay.\n"
        assert strip(src) == src

    def test_wrapped_fixture_leaves_no_marker_or_identifier(self):
        src = f"Rule one applies.\n{_TAG}\nSD-09/zed.py\nRule two applies.\n"
        out = strip(src)
        assert "SD-09" not in out and "produces" not in out
        assert "Rule one applies." in out and "Rule two applies." in out

    def test_untagged_lines_byte_for_byte(self):
        plan = (
            f"Prose line {_TAG} SD-01/x here.\n"
            "```python\n"
            "x = 1   \n"
            "\ty = 2\t\n"
            "```\n"
            "tail  \n"
        )
        out = strip(plan)
        assert out.split("\n")[0] == "Prose line here."
        assert out.split("\n")[1:] == plan.split("\n")[1:]

    def test_incident_after_produces_survives(self):
        line = f"Use the foo() helper {_TAG} SD-04/foo {_INC} cde-41-6 promotion-gap sweep\n"
        out = strip(line)
        assert out == f"Use the foo() helper {_INC} cde-41-6 promotion-gap sweep\n"

    def test_incident_only_line_untouched(self):
        src = f"keep {_INC} cde-1-1 x\n"
        assert strip(src) == src


def _contract_lines():
    return [ln for ln in _EXPECTED_PROMPT_CONTRACT.split("\n") if ln.startswith("- ")]


class TestPromptContract:
    def test_equals_literal(self):
        assert engineering._PROMPT_CONTRACT == _EXPECTED_PROMPT_CONTRACT

    def test_precedence_rule_literal(self):
        assert engineering._PRECEDENCE_RULE == _EXPECTED_PRECEDENCE

    @pytest.mark.parametrize("surface, second_half", [
        ("Acceptance-criteria lists (§7.1)", "do NOT rewrite them into new per-milestone criteria"),
        ("Numbered case-ladders", "do NOT merge branches whose outcomes coincide"),
        ("Test-coverage enumerations", "do NOT compress it to a sentence"),
        ("Tables and file inventories", "reproduce EVERY ROW, even when only VERIFYING the listed items"),
    ])
    def test_arity_surfaces(self, surface, second_half):
        lines = [ln for ln in engineering._PROMPT_CONTRACT.split("\n")
                 if ln.startswith("- ") and surface in ln]
        assert len(lines) == 1
        assert second_half in lines[0]

    def test_human_content_ends_with_contract(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "PLAN")
        assert content.endswith(engineering._PROMPT_CONTRACT)

    def test_four_critical_headers_and_bodies_in_human_content(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "PLAN", "EXC")
        for header in ("VERBATIM FIDELITY (CRITICAL)", "AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
                       "BINARY PROHIBITION SURFACES (CRITICAL)",
                       "ENUMERATION-ARITY PRESERVATION (CRITICAL)"):
            assert header in content
        for body in ("exception class names", "amendment provenance", "rejected alternative"):
            assert body in content
        for ln in _contract_lines():
            assert ln in content


class TestRenderMilestonePrompt:
    def _expected(self, num, title, desc, plan, excerpt):
        context = f"Milestone Number: {num}\nMilestone Title: {title}\nMilestone Description: {desc}\n"
        if excerpt:
            context += (
                "\n## Contract\n\n"
                "In-scope Contract Excerpt — the authoritative source for every "
                "prescription below:\n\n"
                "```markdown\n" + excerpt + "\n```\n\n" + _EXPECTED_PRECEDENCE + "\n"
            )
        return (
            "# Directive Content\n\n" + plan + "\n\n"
            "# Supplementary Context\n\n" + context + "\n"
            "# Output Instructions\n\n"
            f"Generate the complete technical specification for Milestone {num} ({title}).\n\n"
            + _EXPECTED_PROMPT_CONTRACT
        )

    def test_non_empty_excerpt_whole_literal(self, agent):
        system, content = agent._render_milestone_prompt(3, "Title", "Desc", "PLAN BODY", "EXCERPT")
        assert system == "PERSONA TEXT"
        assert content == self._expected(3, "Title", "Desc", "PLAN BODY", "EXCERPT")
        assert "```markdown\nEXCERPT\n```\n\n" + _EXPECTED_PRECEDENCE + "\n" in content

    def test_empty_excerpt_whole_literal(self, agent):
        _, content = agent._render_milestone_prompt(3, "Title", "Desc", "PLAN BODY")
        assert content == self._expected(3, "Title", "Desc", "PLAN BODY", "")
        for absent in ("## Contract", "In-scope Contract Excerpt", "```", "Precedence Rule"):
            assert absent not in content
        assert "Milestone Description: Desc\n\n# Output Instructions" in content

    def test_blank_line_before_output_instructions_with_excerpt(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "P", "E")
        assert "follow the Contract.\n\n# Output Instructions" in content

    def test_tags_stripped_from_plan_and_excerpt(self, agent):
        _, content = agent._render_milestone_prompt(
            1, "T", "D", f"plan {_TAG} A/b rest", f"excerpt {_TAG} C/d rest {_INC} cde-1-1 z"
        )
        assert "plan rest" in content
        assert "A/b" not in content and "C/d" not in content
        assert f"excerpt rest {_INC} cde-1-1 z" in content

    def test_plan_section_isolation(self, agent):
        plan = "## VERBATIM FIDELITY (CRITICAL)\n\nfrom plan"
        _, content = agent._render_milestone_prompt(1, "T", "D", plan, "E")
        section = content[:content.index("# Supplementary Context")]
        assert section.count("## VERBATIM FIDELITY (CRITICAL)") == 1
        assert content.count("## VERBATIM FIDELITY (CRITICAL)") == 2

    def test_pure_no_io_no_llm(self, agent):
        agent._llm.generate = AsyncMock()
        boom = MagicMock(side_effect=AssertionError("I/O attempted"))
        with patch("builtins.open", boom), \
             patch.object(Path, "read_text", boom), \
             patch.object(Path, "write_text", boom):
            result = agent._render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")
        assert isinstance(result, tuple) and len(result) == 2
        agent._llm.generate.assert_not_called()
        boom.assert_not_called()

    def test_persona_is_loaded_once_not_reread(self, agent, blueprints):
        (blueprints / "personas" / "LEAD_SYSTEMS_ENGINEER.md").write_text("CHANGED", encoding="utf-8")
        system, _ = agent._render_milestone_prompt(1, "T", "D", "P")
        assert system == "PERSONA TEXT"


# --- M12: _derive_stage65_sidecars -----------------------------------------------------

_GOLDEN_DIRECTIVE = (
    "# Directive\n\n## Distilled Wisdom\n\n### Golden Path\n\n"
    "1. **M1 - First**: scope one.\n2. **M2 - Second**: scope two.\n\n## Other\n"
)
_GOLDEN_BODY = "1. **M1 - First**: scope one.\n2. **M2 - Second**: scope two."
_PLAIN_DIRECTIVE = "# Directive\n\nNo wisdom here.\n"


def make_state(directive=_PLAIN_DIRECTIVE, **overrides):
    state = {"directive": directive, "metadata": {}}
    state.update(overrides)
    return state


def _meta(path):
    return {"directive_path": str(path)}


def _agile(agent, text="LLM PLAN"):
    agent._llm.generate = AsyncMock(return_value=MagicMock(text=text))
    return agent._llm.generate


def _records(caplog, prefix):
    return [r for r in caplog.records if r.getMessage().startswith(prefix)]


class TestDeriveStage65Sidecars:
    async def test_missing_metadata_key_raises_value_error(self, agent):
        generate = _agile(agent)
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars({"directive": _PLAIN_DIRECTIVE})
        generate.assert_not_called()

    @pytest.mark.parametrize("metadata", [{}, {"directive_path": ""}, {"directive_path": None}])
    async def test_an_absent_directive_path_raises_before_any_tier(self, agent, metadata):
        generate = _agile(agent)
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars(make_state(_GOLDEN_DIRECTIVE, metadata=metadata))
        generate.assert_not_called()

    async def test_missing_directive_key_raises_key_error(self, agent, tmp_path):
        generate = _agile(agent)
        with pytest.raises(KeyError):
            await agent._derive_stage65_sidecars({"metadata": _meta(tmp_path / "FEATURE_1.md")})
        generate.assert_not_called()

    async def test_d3_sd_class_without_golden_raises(self, agent, tmp_path):
        generate = _agile(agent)
        (tmp_path / "SD_03a.frozen.md").write_text("frozen", encoding="utf-8")
        state = make_state(_GOLDEN_DIRECTIVE, metadata=_meta(tmp_path / "SD_03a.md"))
        with pytest.raises(RuntimeError) as excinfo:
            await agent._derive_stage65_sidecars(state)
        assert "SD_03a.golden.md" in str(excinfo.value)
        assert "Framework Architect close packet" in str(excinfo.value)
        generate.assert_not_called()

    async def test_d3_sd_class_with_golden_routes_tier3(self, agent, tmp_path):
        generate = _agile(agent)
        (tmp_path / "SD_03a.golden.md").write_text("GOLDEN", encoding="utf-8")
        state = make_state(metadata=_meta(tmp_path / "SD_03a.md"))
        assert await agent._derive_stage65_sidecars(state) == ("", "GOLDEN", "GOLDEN")
        generate.assert_not_called()

    @pytest.mark.parametrize("stem", ["SD-DOCS", "FEATURE_1", "SDX_1", "sd_1"])
    async def test_non_sd_stem_falls_through_to_tier5(self, agent, tmp_path, stem):
        _agile(agent)
        state = make_state(metadata=_meta(tmp_path / f"{stem}.md"))
        assert await agent._derive_stage65_sidecars(state) == ("", "", "LLM PLAN")

    async def test_non_sd_stem_falls_through_to_tier4(self, agent, tmp_path):
        generate = _agile(agent)
        state = make_state(_GOLDEN_DIRECTIVE, metadata=_meta(tmp_path / "SD-DOCS.md"))
        assert await agent._derive_stage65_sidecars(state) == ("", "", _GOLDEN_BODY)
        generate.assert_not_called()

    async def test_tier3_precedence_over_embedded_golden(self, agent, tmp_path):
        generate = _agile(agent)
        (tmp_path / "FEATURE_1.golden.md").write_text("SIDE GOLDEN", encoding="utf-8")
        (tmp_path / "FEATURE_1.contract.md").write_text("CONTRACT", encoding="utf-8")
        state = make_state(_GOLDEN_DIRECTIVE, metadata=_meta(tmp_path / "FEATURE_1.md"))
        assert await agent._derive_stage65_sidecars(state) == ("CONTRACT", "SIDE GOLDEN", "SIDE GOLDEN")
        generate.assert_not_called()

    async def test_whitespace_only_embedded_golden_falls_to_tier5(self, agent, tmp_path):
        _agile(agent)
        directive = "## Distilled Wisdom\n\n### Golden Path\n\n   \n\n## Other\n"
        state = make_state(directive, metadata=_meta(tmp_path / "FEATURE_1.md"))
        assert await agent._derive_stage65_sidecars(state) == ("", "", "LLM PLAN")

    async def test_tier4_keeps_contract(self, agent, tmp_path):
        generate = _agile(agent)
        (tmp_path / "FEATURE_1.contract.md").write_text("CONTRACT TEXT", encoding="utf-8")
        state = make_state(_GOLDEN_DIRECTIVE, metadata=_meta(tmp_path / "FEATURE_1.md"))
        result = await agent._derive_stage65_sidecars(state)
        assert result == ("CONTRACT TEXT", "", _GOLDEN_BODY)
        generate.assert_not_called()

    async def test_tier5_keeps_contract(self, agent, tmp_path):
        generate = _agile(agent)
        (tmp_path / "FEATURE_1.contract.md").write_text("CONTRACT TEXT", encoding="utf-8")
        state = make_state(metadata=_meta(tmp_path / "FEATURE_1.md"))
        result = await agent._derive_stage65_sidecars(state)
        assert result == ("CONTRACT TEXT", "", "LLM PLAN")
        generate.assert_awaited_once()

    async def test_directive_string_is_content_never_a_path(self, agent, tmp_path):
        generate = _agile(agent)
        decoy = tmp_path / "decoy.md"
        decoy.write_text(_GOLDEN_DIRECTIVE, encoding="utf-8")
        directive_str = str(decoy)
        real = tmp_path / "FEATURE_1.md"
        spy = MagicMock(wraps=Path)
        with patch.object(engineering, "Path", spy):
            result = await agent._derive_stage65_sidecars(
                make_state(directive_str, metadata=_meta(real))
            )
        assert result == ("", "", "LLM PLAN")
        generate.assert_awaited_once()
        for call in spy.call_args_list:
            assert directive_str not in [str(a) for a in call.args]

    async def test_directive_path_file_is_never_read_for_text(self, agent, tmp_path):
        generate = _agile(agent)
        on_disk = tmp_path / "FEATURE_1.md"
        on_disk.write_text("# On disk\n\nNo golden path here.\n", encoding="utf-8")
        state = make_state(_GOLDEN_DIRECTIVE, metadata=_meta(on_disk))
        real_read = Path.read_text
        read_paths = []

        def tracking(self, *a, **kw):
            read_paths.append(self)
            return real_read(self, *a, **kw)

        with patch.object(Path, "read_text", tracking):
            result = await agent._derive_stage65_sidecars(state)
        assert result == ("", "", _GOLDEN_BODY)
        assert on_disk not in read_paths
        generate.assert_not_called()

    async def test_realistic_state_fixture(self, agent, tmp_path):
        generate = _agile(agent)
        path = tmp_path / "FEATURE_1.md"
        path.write_text("unrelated on-disk text", encoding="utf-8")
        state = make_state(
            directive=_GOLDEN_DIRECTIVE,
            metadata={"directive_path": str(path), "other": "x"},
            messages=[],
        )
        assert await agent._derive_stage65_sidecars(state) == ("", "", _GOLDEN_BODY)
        generate.assert_not_called()

    async def test_sidecars_derive_from_metadata_path_only(self, agent, tmp_path):
        _agile(agent)
        (tmp_path / "decoy.golden.md").write_text("WRONG", encoding="utf-8")
        state = make_state(str(tmp_path / "decoy.md"), metadata=_meta(tmp_path / "FEATURE_1.md"))
        assert await agent._derive_stage65_sidecars(state) == ("", "", "LLM PLAN")


class TestDeriveStage65SidecarsLogging:
    async def test_tier3_log_line_and_contract_line_by_equality(self, agent, tmp_path, caplog):
        _agile(agent)
        golden = tmp_path / "FEATURE_1.golden.md"
        contract = tmp_path / "FEATURE_1.contract.md"
        golden.write_text("G", encoding="utf-8")
        contract.write_text("C", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(make_state(metadata=_meta(tmp_path / "FEATURE_1.md")))
        tier = _records(caplog, "Stage 6.5 Tier")
        assert [r.getMessage() for r in tier] == [
            f"Stage 6.5 Tier 3: routing on golden path sidecar {golden}."
        ]
        sidecar = _records(caplog, "Stage 6.5: loaded")
        assert [r.getMessage() for r in sidecar] == [
            f"Stage 6.5: loaded contract sidecar {contract}."
        ]
        for r in tier + sidecar:
            assert r.levelno == logging.INFO and r.name == engineering.__name__

    async def test_tier4_log_line(self, agent, tmp_path, caplog):
        _agile(agent)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(
                make_state(_GOLDEN_DIRECTIVE, metadata=_meta(tmp_path / "FEATURE_1.md"))
            )
        tier = _records(caplog, "Stage 6.5 Tier")
        assert [r.getMessage() for r in tier] == [
            "Stage 6.5 Tier 4: routing on the embedded Golden Path in FEATURE_1.md."
        ]
        assert tier[0].levelno == logging.INFO

    async def test_tier5_log_line(self, agent, tmp_path, caplog):
        _agile(agent)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(make_state(metadata=_meta(tmp_path / "FEATURE_1.md")))
        tier = _records(caplog, "Stage 6.5 Tier")
        assert [r.getMessage() for r in tier] == [
            "Stage 6.5 Tier 5: no golden path for FEATURE_1.md; generating a plan."
        ]
        assert tier[0].levelno == logging.INFO

    async def test_contract_line_present_only_with_contract(self, agent, tmp_path, caplog):
        _agile(agent)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(make_state(metadata=_meta(tmp_path / "FEATURE_1.md")))
        assert not _records(caplog, "Stage 6.5: loaded contract sidecar")
        contract = tmp_path / "FEATURE_1.contract.md"
        contract.write_text("C", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent._derive_stage65_sidecars(make_state(metadata=_meta(tmp_path / "FEATURE_1.md")))
        found = _records(caplog, "Stage 6.5: loaded contract sidecar")
        assert [r.getMessage() for r in found] == [f"Stage 6.5: loaded contract sidecar {contract}."]


# ---------------------------------------------------------------------------
# Milestone 13: _mask_code, the section tokenizer and _compute_scope_map
# ---------------------------------------------------------------------------

from app.core.agents.engineering import (  # noqa: E402
    _COVERAGE_MAP_RE,
    _mask_code,
    _tokenize_section_list,
)

_NO_MAPS_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape and "
    "injecting no contract excerpt. An unscoped whole-contract blob is not a substitute "
    "for a scoped one — add coverage maps to the golden path to enable scoping."
)


def _scope(golden, plan_entries=None, contract="c"):
    return LSEAgent._compute_scope_map(None, plan_entries, contract, golden)


class TestMaskCode:
    def test_fence_delimiter_lines_blanked(self):
        assert _mask_code("## 1 A\n```\n## 2 B\n```\n") == "## 1 A\n   \n      \n   \n"

    def test_unterminated_fence_masks_to_end(self):
        masked = _mask_code("## 1 A\n```\n## 2 B\n")
        assert masked == "## 1 A\n   \n      \n"
        assert "## 1 A" in masked and "## 2 B" not in masked

    def test_inline_spans_blanked_and_offsets_preserved(self):
        text = "a `b` c ``d e`` f\nx"
        masked = _mask_code(text)
        assert masked == "a " + " " * 3 + " c " + " " * 7 + " f\nx"
        assert len(masked) == len(text) and masked.count("\n") == text.count("\n")

    def test_unpaired_backtick_does_not_cross_lines(self):
        masked = _mask_code("1. one ` unpaired\n2. two `code` here\n")
        assert masked == "1. one ` unpaired\n2. two        here\n"

    def test_tilde_is_not_a_fence(self):
        assert _mask_code("~~~\n## 2 B\n~~~\n") == "~~~\n## 2 B\n~~~\n"

    def test_indented_fence_and_longer_fence(self):
        assert _mask_code("  ````\nx\n````\ny") == "      \n \n    \ny"


class TestTokenizer:
    def test_range_expansion(self):
        assert _tokenize_section_list("§4.7.1-4.7.3") == ["4.7.1", "4.7.2", "4.7.3"]
        assert _tokenize_section_list("§4.7.1–4.7.3") == ["4.7.1", "4.7.2", "4.7.3"]
        assert _tokenize_section_list("§4.7.1—4.7.3") == ["4.7.1", "4.7.2", "4.7.3"]

    def test_en_dash_separator(self):
        assert _tokenize_section_list("§4–6") == ["4", "5", "6"]

    def test_em_dash_separator(self):
        assert _tokenize_section_list("§4.7.1—4.7.3") == ["4.7.1", "4.7.2", "4.7.3"]

    @pytest.mark.parametrize(
        "payload, expected",
        [
            ("§1-§3", ["1", "2", "3"]),
            ("§4–6", ["4", "5", "6"]),
            ("§4.7.1-3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.7-§5.2", ["4.7", "5.2"]),
            ("§4-5.2", ["4", "5.2"]),
            ("§4.3.1-4.4", ["4.3.1", "4.4"]),
            ("§4.7.3-4.7.1", ["4.7.3", "4.7.1"]),
            ("§4.1-4.2-4.3", ["4.1", "4.2", "4.3"]),
            ("§4-", ["4"]),
            ("§2 — always in scope", ["2", "always in scope"]),
            ("see note — later", ["see note", "later"]),
            ("§4.1 re-run", ["4.1 re", "run"]),
            ("§4.1–§", ["4.1", ""]),
        ],
    )
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(self, payload, expected):
        assert _tokenize_section_list(payload) == expected

    def test_separators_and_empty_chunks(self):
        assert _tokenize_section_list("§4.8.1 + §4.8.2, §4.10") == ["4.8.1", "4.8.2", "4.10"]
        assert _tokenize_section_list("§1 ++ , §2 ,") == ["1", "2"]
        assert _tokenize_section_list("§4.6 + §4.7.1-4.7.3") == ["4.6", "4.7.1", "4.7.2", "4.7.3"]

    def test_no_token_chunk_yields_nothing(self):
        assert _tokenize_section_list("see note") == []
        assert _tokenize_section_list("  ") == []


class TestComputeScopeMap:
    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(self, contract, caplog):
        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            assert _scope("1. A (Covers Contract §1)", contract=contract) == {}
            assert _scope("1. A (Covers Contract §1)", plan_entries=[(1, "t", "s")], contract=contract) == {}
        assert caplog.records == []

    def test_empty_contract_with_map_and_no_header_does_not_raise(self):
        assert _scope("1. A (Covers Contract §1)", contract="") == {}

    def test_no_coverage_maps_falls_back_with_verbatim_warning(self, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            assert _scope("**Global sections:** §1\n1. A\n2. B\n") == {}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [r.getMessage() for r in warnings] == [_NO_MAPS_WARNING]
        assert warnings[0].name == engineering.__name__

    def test_backtick_masked_map_only_falls_back(self, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            assert _scope("1. A `(Covers Contract §1)`\n") == {}
            assert _scope("```\n1. A (Covers Contract §1)\n```\n") == {}
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
            _NO_MAPS_WARNING
        ] * 2

    def test_marker_without_payload_is_not_a_map(self, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            assert _scope("1. A (Covers Contract )\n") == {}
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
            _NO_MAPS_WARNING
        ]

    @pytest.mark.parametrize(
        "header",
        [
            "",
            "**Global sections:**\n",
            "**Global sections:**  \n",
            "**Global sections:** `§1`\n",
        ],
    )
    def test_missing_empty_or_masked_globals_header_raises(self, header):
        with pytest.raises(RuntimeError, match=r"Missing \*\*Global sections:\*\* header"):
            _scope(header + "1. A (Covers Contract §2)")

    def test_globals_plus_separator_leads_every_list(self):
        assert _scope("**Global sections:** §1 + §2\n1. A (Covers Contract §4)\n") == {
            1: ["1", "2", "4"]
        }

    def test_coverage_map_plus_and_comma_separators(self):
        golden = "**Global sections:** §1 + §2\n1. A (Covers Contract §4.8.1 + §4.8.2, §4.10)\n"
        assert _scope(golden) == {1: ["1", "2", "4.8.1", "4.8.2", "4.10"]}

    def test_plus_joining_id_and_dash_range(self):
        golden = "**Global sections:** §1\n1. A (Covers Contract §4.6 + §4.7.1-4.7.3)\n"
        assert _scope(golden) == {1: ["1", "4.6", "4.7.1", "4.7.2", "4.7.3"]}

    def test_ranged_globals_header_leads_every_list(self):
        golden = "**Global sections:** §1-§3 + §6\n1. A (Covers Contract §9)\n2. B (Covers Contract §8)\n"
        assert _scope(golden) == {1: ["1", "2", "3", "6", "9"], 2: ["1", "2", "3", "6", "8"]}

    def test_empty_chunks_yield_no_ids(self):
        golden = "**Global sections:** §1 ++ , §2 ,\n1. B (Covers Contract §4.3 ++ ,)"
        assert _scope(golden, plan_entries=[]) == {1: ["1", "2", "4.3"]}

    def test_bare_section_sign_in_range_is_kept(self):
        golden = "**Global sections:** §1\n1. A (Covers Contract §4.1–§)\n"
        assert _scope(golden) == {1: ["1", "4.1", ""]}

    def test_per_milestone_scope_isolation(self):
        golden = (
            "**Global sections:** §1 + §2\n"
            "1. First (Covers Contract §4.1 + §4.2)\n"
            "2. Second (Covers Contract §5.1)\n"
        )
        scope = _scope(golden)
        assert scope == {1: ["1", "2", "4.1", "4.2"], 2: ["1", "2", "5.1"]}
        assert not set(scope[1]) & {"5.1"} and not set(scope[2]) & {"4.1", "4.2"}

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(self):
        golden = "**Global sections:** §3 + §1\n1. A (Covers Contract §9 + §1 + §2 + §9)\n"
        assert _scope(golden) == {1: ["3", "1", "9", "2"]}

    def test_bullet_ordinal_is_golden_own_numbering(self):
        golden = "**Global sections:** §1\n7. Seven (Covers Contract §2)\n12. Twelve (Covers Contract §3)\n"
        assert _scope(golden) == {7: ["1", "2"], 12: ["1", "3"]}

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(self):
        golden = "**Global sections:** §1\n1. A (Covers Contract §4.1\n   + §4.2)\n"
        assert _COVERAGE_MAP_RE.search(golden) is not None
        assert _scope(golden) == {}
        assert _scope("**Global sections:** §1\n1. A (Covers Contract §2)\n2. B (Covers Contract §4.1\n + §4.2)\n") == {
            1: ["1", "2"]
        }

    def test_see_note_payload_is_present_with_globals_only(self):
        assert _scope("**Global sections:** §1\n1. A (Covers Contract see note)\n") == {1: ["1"]}

    def test_indented_numbered_line_is_a_continuation(self):
        golden = (
            "**Global sections:** §1\n"
            "1. **M1**\n"
            "   continuation (Covers Contract §4.1)\n"
            "   2. indented (Covers Contract §4.2)\n"
        )
        scope = _scope(golden)
        assert scope == {1: ["1", "4.1", "4.2"]}
        assert 2 not in scope

    def test_only_a_bullet_line_changes_the_owner(self):
        golden = (
            "**Global sections:** §1\n(Covers Contract §9)\n1. First\n"
            "   continued (Covers Contract §2)\n## Heading\n   more (Covers Contract §3)\n"
            "2. No marker here\n3. Third (Covers Contract §4)\n"
        )
        assert _scope(golden) == {1: ["1", "2", "3"], 3: ["1", "4"]}

    def test_only_first_globals_header_is_read(self):
        golden = "**Global sections:** §1\n**Global sections:** §9\n1. B (Covers Contract §2)"
        assert _scope(golden) == {1: ["1", "2"]}

    def test_quoted_map_in_backticks_is_ignored(self):
        golden = (
            "**Global sections:** §1\n"
            "1. A (Covers Contract §4.3) quoting `   2. indented (Covers Contract §4.2)` here\n"
        )
        assert _scope(golden) == {1: ["1", "4.3"]}

    def test_fenced_lines_open_no_bullet_and_add_no_section(self):
        golden = (
            "**Global sections:** §1\n1. A (Covers Contract §2)\n```\n"
            "2. example (Covers Contract §4.2)\n```\n   after (Covers Contract §5)\n"
        )
        assert _scope(golden) == {1: ["1", "2", "5"]}

    def test_fenced_globals_header_is_not_the_header(self):
        golden = (
            "```\n**Global sections:** §9\n```\n**Global sections:** §1\n"
            "1. A (Covers Contract §2)\n2. B (Covers Contract §3)\n"
        )
        scope = _scope(golden)
        assert scope == {1: ["1", "2"], 2: ["1", "3"]}

    def test_unpaired_backtick_on_one_bullet_leaves_next_bullet_intact(self):
        golden = (
            "**Global sections:** §1\n1. one ` unpaired (Covers Contract §2)\n"
            "2. two `code` (Covers Contract §3)\n"
        )
        assert _scope(golden) == {1: ["1", "2"], 2: ["1", "3"]}

    @pytest.mark.parametrize(
        "entries",
        [
            None,
            [],
            [(1, "t", "s"), "not-a-sequence-int-free", 5, None, ("x", "t", "s"), (), [2, "t", "s"]],
            7,
        ],
    )
    def test_plan_entries_read_tolerantly(self, entries):
        golden = "**Global sections:** §1\n1. A (Covers Contract §2)\n2. B (Covers Contract §3)\n"
        assert _scope(golden, plan_entries=entries) == {1: ["1", "2"], 2: ["1", "3"]}

    def test_logs_uncovered_plan_ordinals_in_plan_order(self, caplog):
        golden = "**Global sections:** §1\n2. B (Covers Contract §3)\n"
        entries = [(5, "e", "s"), (2, "b", "s"), (1, "a", "s"), (4, "d", "s")]
        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            _scope(golden, plan_entries=entries)
        found = [r for r in caplog.records if "carry no coverage map" in r.getMessage()]
        assert [r.getMessage() for r in found] == [
            "Stage 6.5: plan entries [5, 1, 4] carry no coverage map and are generated from "
            "plan context alone."
        ]
        assert found[0].levelno == logging.DEBUG and found[0].name == engineering.__name__

    def test_no_debug_log_when_every_entry_covered(self, caplog):
        golden = "**Global sections:** §1\n1. A (Covers Contract §2)\n2. B (Covers Contract §3)\n"
        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            _scope(golden, plan_entries=[(1, "a", "s"), (2, "b", "s")])
        assert not [r for r in caplog.records if "carry no coverage map" in r.getMessage()]

    def test_logs_scope_map_summary(self, caplog):
        golden = (
            "**Global sections:** §1-§3\n1. A (Covers Contract §4)\n2. B\n3. C (Covers Contract §5)\n"
        )
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            _scope(golden)
        found = [r for r in caplog.records if r.getMessage().startswith("Stage 6.5: computed")]
        assert [r.getMessage() for r in found] == [
            "Stage 6.5: computed a scope map for 2 milestone(s) over 3 global section(s)."
        ]
        assert found[0].levelno == logging.INFO and found[0].name == engineering.__name__


_EIGHT_HEADINGS = "".join(f"## {n} H{n}\nbody{n}\n" for n in range(1, 9))


def _slice(scope_map, contract, agent_obj=None):
    return LSEAgent._slice_to_excerpts(agent_obj, scope_map, contract)


class TestSliceToExcerpts:
    def test_heading_regex_literal_and_flags(self):
        import re

        assert engineering._CONTRACT_HEADING_RE.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
        assert engineering._CONTRACT_HEADING_RE.flags & re.MULTILINE

    def test_an_unnumbered_heading_is_not_a_span_boundary(self, agent):
        contract = "## 1 A\na\n## Appendix\nz\n### Notes\nn\n## 2 B\nb\n"
        assert _slice({1: ["1"]}, contract, agent) == {
            1: "## 1 A\na\n## Appendix\nz\n### Notes\nn"
        }

    def test_ancestor_intro_included_without_unlisted_siblings(self, agent):
        contract = (
            "## 4 E\ne\n"
            "### 4.3 S\ns\n"
            "#### 4.3.4 C\nc\n"
            "### Notes\nnote body\n"
            "#### 4.3.4.1 M\nm\n"
            "#### 4.3.4.2 L\nl\n"
            "## 7 G\ng\n"
        )
        assert _slice({1: ["4.3.4.2"]}, contract, agent) == {
            1: "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n### Notes\nnote body"
            "\n\n#### 4.3.4.2 L\nl"
        }

    def test_same_level_child_ends_a_span(self, agent):
        contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"
        assert _slice({1: ["4.3.4"]}, contract, agent) == {1: "#### 4.3.4 A\na"}

    def test_deeper_headings_stay_inside_the_span(self, agent):
        contract = "## 1 A\na\n### 1.1 B\nb\n## 2 C\nc\n"
        assert _slice({1: ["1"]}, contract, agent) == {1: "## 1 A\na\n### 1.1 B\nb"}

    def test_strips_only_edge_newlines(self, agent):
        contract = "## 1 A\n    indented line\n\n\n## 2 B\nb\n"
        assert _slice({1: ["1"]}, contract, agent) == {1: "## 1 A\n    indented line"}

    def test_leading_newlines_stripped_but_not_indent(self, agent):
        contract = "\n\n## 1 A\n  x\n"
        assert _slice({1: ["1"]}, contract, agent) == {1: "## 1 A\n  x"}

    def test_overlapping_spans_merge_to_larger_end(self, agent):
        contract = (
            "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n"
            "#### 4.3.4.2 L\nl\n## 7 G\ng\n"
        )
        assert _slice({1: ["4.3", "4.3.4.2"]}, contract, agent) == {
            1: "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl"
        }

    def test_duplicate_heading_ids_both_reach_the_excerpt(self, agent):
        contract = "## 1 A\na\n## 2 B\nb\n## 1 C\nc\n"
        assert _slice({1: ["1"]}, contract, agent) == {1: "## 1 A\na\n\n## 1 C\nc"}

    def test_missing_ancestor_heading_does_not_raise(self, agent):
        contract = "## 4 E\ne\n#### 4.3.4.2 L\nl\n"
        assert _slice({1: ["4.3.4.2"]}, contract, agent) == {
            1: "## 4 E\ne\n#### 4.3.4.2 L\nl"
        }

    def test_section_sign_and_whitespace_normalised(self, agent):
        assert _slice({1: [" §2 "]}, _EIGHT_HEADINGS, agent) == {1: "## 2 H2\nbody2"}

    def test_fenced_heading_is_not_indexed(self, agent):
        contract = "## 4.3 A\na\n```\n## 4.2 X\n```\nafter\n"
        out = _slice({1: ["4.3"]}, contract, agent)
        assert out == {1: contract.rstrip("\n")}
        with pytest.raises(RuntimeError):
            _slice({1: ["4.2"]}, contract, agent)

    def test_inline_code_heading_is_not_indexed(self, agent):
        contract = "## 1 A\n`## 2 B`\n"
        with pytest.raises(RuntimeError):
            _slice({1: ["2"]}, contract, agent)

    def test_per_milestone_excerpts_are_isolated(self, agent):
        contract = "## 1 A\nALPHA\n## 2 B\nBETA\n## 3 C\nGAMMA\n"
        out = _slice({1: ["1"], 2: ["2", "3"]}, contract, agent)
        assert "ALPHA" in out[1] and "BETA" not in out[1] and "GAMMA" not in out[1]
        assert "BETA" in out[2] and "GAMMA" in out[2] and "ALPHA" not in out[2]

    def test_empty_scope_map_returns_empty(self, agent):
        assert _slice({}, _EIGHT_HEADINGS, agent) == {}

    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", "§"]])
    def test_unresolvable_tokens_raise(self, agent, tokens):
        with pytest.raises(RuntimeError):
            _slice({1: tokens}, _EIGHT_HEADINGS, agent)

    def test_unresolvable_token_is_named(self, agent):
        with pytest.raises(RuntimeError, match="4.99"):
            _slice({1: ["§4.99"]}, _EIGHT_HEADINGS, agent)

    def test_an_empty_token_list_maps_to_empty_even_without_headings(self, agent):
        assert _slice({7: []}, "no headings here\n", agent) == {7: ""}

    def test_an_empty_scope_map_still_logs_the_slice_count(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            _slice({}, _EIGHT_HEADINGS, agent)
        assert [r.getMessage() for r in caplog.records if "Stage 6.5" in r.getMessage()] == [
            "Stage 6.5: sliced 0 scoped contract excerpt(s) from a 8-heading contract."
        ]

    def test_logs_slice_summary(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            out = _slice({1: ["1"], 2: ["2"], 3: []}, _EIGHT_HEADINGS, agent)
        assert out[3] == ""
        found = [r for r in caplog.records if "Stage 6.5" in r.getMessage()]
        assert [r.getMessage() for r in found] == [
            "Stage 6.5: sliced 3 scoped contract excerpt(s) from a 8-heading contract."
        ]
        assert found[0].levelno == logging.INFO and found[0].name == engineering.__name__

    def test_repeated_heading_ids_each_counted(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            _slice({1: ["1"]}, "## 1 A\n## 1 B\n## 2 C\n", agent)
        assert any(
            r.getMessage().endswith("sliced 1 scoped contract excerpt(s) from a 3-heading contract.")
            for r in caplog.records
        )


def _entries(n=2):
    return [(i + 90, f"Title {i}", f"Desc {i}") for i in range(n)]


def _finalize(agent_obj, root, entries=None, plan_text="PLAN", directive="d/SD_03a_Planning_Engine.md"):
    entries = _entries() if entries is None else entries
    return agent_obj._finalize_plan(entries, plan_text, root, directive)


def _mdir(root):
    path = root / ".ai" / "milestones"
    path.mkdir(parents=True, exist_ok=True)
    return path


class TestLSEAgent_finalize_plan:
    def test_is_synchronous(self):
        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)

    def test_empty_plan_raises_with_text_head_and_creates_nothing(self, agent, tmp_path):
        with pytest.raises(RuntimeError) as excinfo:
            _finalize(agent, tmp_path, entries=[], plan_text="x" * 600)
        assert str(excinfo.value) == (
            "Milestone plan parsing produced zero entries. Plan text may not match "
            "expected format. Raw plan text: " + "x" * 500
        )
        assert not (tmp_path / ".ai" / "milestones").exists()

    def test_first_run_starts_at_one_and_creates_directory(self, agent, tmp_path):
        assert not (tmp_path / ".ai").exists()
        result = _finalize(agent, tmp_path)
        assert result == 1 and type(result) is int
        assert (tmp_path / ".ai" / "milestones").is_dir()

    def test_empty_existing_directory_starts_at_one(self, agent, tmp_path):
        _mdir(tmp_path)
        assert _finalize(agent, tmp_path) == 1

    def test_gap_set_uses_max_plus_one(self, agent, tmp_path):
        d = _mdir(tmp_path)
        for n in (1, 2, 4):
            (d / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        assert _finalize(agent, tmp_path) == 5

    def test_entries_renumbered_in_place_as_tuples(self, agent, tmp_path):
        d = _mdir(tmp_path)
        for n in (1, 2, 4):
            (d / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        entries = [[9, "A", "da"], (9, "B", "db"), (9, "C", "dc")]
        outer = entries
        start = _finalize(agent, tmp_path, entries=entries)
        assert start == 5
        assert entries is outer
        assert entries == [(5, "A", "da"), (6, "B", "db"), (7, "C", "dc")]
        assert all(isinstance(e, tuple) for e in entries)

    def test_a_directory_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        (_mdir(tmp_path) / "MILESTONE_7.md").mkdir()
        assert _finalize(agent, tmp_path) == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        link = _mdir(tmp_path) / "MILESTONE_7.md"
        link.symlink_to(tmp_path / "does-not-exist")
        assert not link.exists() and link.is_symlink()
        assert _finalize(agent, tmp_path) == 8

    def test_near_misses_and_plan_files_are_ignored(self, agent, tmp_path):
        d = _mdir(tmp_path)
        for name in (
            "MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3x.md",
            "MILESTONE_3.md.bak", "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        ):
            (d / name).write_text("x", encoding="utf-8")
        assert _finalize(agent, tmp_path) == 2

    def test_whole_digit_run_is_read(self, agent, tmp_path):
        d = _mdir(tmp_path)
        (d / "MILESTONE_42.md").write_text("x", encoding="utf-8")
        assert _finalize(agent, tmp_path) == 43
        assert engineering._MILESTONE_FILE_RE.match("MILESTONE_42.md").group(1) == "42"

    def test_twelve_beside_one_gives_thirteen(self, agent, tmp_path):
        d = _mdir(tmp_path)
        for n in (1, 12):
            (d / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        assert _finalize(agent, tmp_path) == 13

    def test_real_milestone_beside_its_near_miss_counts(self, agent, tmp_path):
        d = _mdir(tmp_path)
        for name in ("MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3.md"):
            (d / name).write_text("x", encoding="utf-8")
        assert _finalize(agent, tmp_path) == 4

    def test_only_the_canonical_directory_is_scanned(self, agent, tmp_path):
        _mdir(tmp_path)
        (tmp_path / ".ai" / "MILESTONE_9.md").write_text("x", encoding="utf-8")
        (tmp_path / "milestones").mkdir()
        (tmp_path / "milestones" / "MILESTONE_9.md").write_text("x", encoding="utf-8")
        assert _finalize(agent, tmp_path) == 1

    def test_project_context_may_be_a_string(self, agent, tmp_path):
        assert agent._finalize_plan(_entries(), "P", str(tmp_path), "SD_01.md") == 1
        assert (tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_01.md").is_file()

    def test_plan_file_holds_original_text_and_is_overwritten(self, agent, tmp_path):
        entries = _entries()
        _finalize(agent, tmp_path, entries=entries, plan_text="FIRST plan")
        plan = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        assert plan.read_text(encoding="utf-8") == "FIRST plan"
        # the plan file is itself ignored by the scan, so a re-plan restarts at 1
        _finalize(agent, tmp_path, plan_text="SECOND plan \N{EM DASH}")
        assert plan.read_text(encoding="utf-8") == "SECOND plan \N{EM DASH}"
        names = sorted(p.name for p in plan.parent.iterdir())
        assert names == ["MILESTONE_PLAN_SD_03a_Planning_Engine.md"]

    def test_logs_one_info_line_and_calls_no_llm(self, agent, tmp_path, caplog):
        entries = _entries(3)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            start = _finalize(agent, tmp_path, entries=entries)
        found = [r for r in caplog.records if r.getMessage().startswith("Finalized")]
        plan = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        assert [r.getMessage() for r in found] == [
            f"Finalized a 3-milestone plan renumbered from {start}; wrote the plan to {plan}."
        ]
        assert found[0].levelno == logging.INFO and found[0].name == engineering.__name__
        agent._llm.generate.assert_not_called()
        assert agent._llm.method_calls == []


# ---------------------------------------------------------------------------
# Milestone 16: reliable-generation primitive
# ---------------------------------------------------------------------------

from app.core.agents.engineering import _NoRetryError  # noqa: E402
from app.core.llm_factory import LLMResult  # noqa: E402
import httpx  # noqa: E402

_REMEDY = "re-roll; if it truncates again the section is over-capacity and must be split"
_GOOD = "# M\n\nAcceptance Criteria\n\nVerification.\n"


def _res(text=_GOOD, finish_reason="STOP", out=10, reasoning=2):
    return LLMResult(text=text, finish_reason=finish_reason, output_tokens=out, reasoning_tokens=reasoning)


def _gen(agent, *side_effect):
    agent._llm.generate = AsyncMock(side_effect=list(side_effect))
    return agent._llm.generate


class TestConstants:
    def test_values(self):
        assert engineering._MILESTONE_GEN_ATTEMPTS == 3
        assert engineering._MILESTONE_TRUNCATION_REMEDY == _REMEDY
        assert engineering._COMPLETE_LINE_ENDINGS == (
            ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|"
        )


class TestOutputBudget:
    def test_none_finish_reason_returns_none(self, agent):
        assert agent._raise_if_output_budget_exhausted(12, _res(finish_reason=None, out=1, reasoning=0)) is None

    def test_stop_returns_none(self, agent):
        assert agent._raise_if_output_budget_exhausted(1, _res(finish_reason="STOP")) is None

    @pytest.mark.parametrize("fr,shown", [("MAX_TOKENS", "MAX_TOKENS"), ("LENGTH", "LENGTH"), ("max_tokens", "MAX_TOKENS")])
    def test_hit_raises_exact_message(self, agent, fr, shown):
        with pytest.raises(_NoRetryError) as exc:
            agent._raise_if_output_budget_exhausted(7, _res(finish_reason=fr, out=100, reasoning=30))
        assert str(exc.value) == (
            f"Milestone 7 generation exhausted the output budget (finish_reason={shown}): "
            "100 output tokens = 30 reasoning + 70 content, against max_output_tokens=65536"
        )

    def test_zero_counts(self, agent):
        with pytest.raises(_NoRetryError) as exc:
            agent._raise_if_output_budget_exhausted(3, _res(finish_reason="MAX_TOKENS", out=0, reasoning=0))
        assert "0 output tokens = 0 reasoning + 0 content" in str(exc.value)


class TestMilestoneIncomplete:
    def _msg(self, agent, content, n=4):
        with pytest.raises(RuntimeError) as exc:
            agent._raise_if_milestone_incomplete(n, content)
        assert not isinstance(exc.value, _NoRetryError)
        return str(exc.value)

    def test_missing_verification_equality(self, agent):
        assert self._msg(agent, "Acceptance Criteria\nlooks fine.\n", n=14) == (
            "Milestone 14 generation is structurally incomplete (no 'Verification' section). "
            f"Remedy: {_REMEDY}."
        )

    def test_exact_case(self, agent):
        assert self._msg(agent, "# T\nacceptance criteria\nverification.\n") == (
            "Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' section; "
            f"no 'Verification' section). Remedy: {_REMEDY}."
        )

    def test_cut_off_equality(self, agent):
        assert self._msg(agent, "cut off") == (
            "Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' section; "
            "no 'Verification' section; last line ends mid-line: 'cut off'; "
            "entire body is a single line (a container repr?)). "
            "Remedy: re-roll; if it truncates again the section is over-capacity and must be split."
        )

    def test_two_line_passes(self, agent):
        assert agent._raise_if_milestone_incomplete(4, "Acceptance Criteria\nVerification.\n") is None

    @pytest.mark.parametrize("content", ["", "  \n\t\n"])
    def test_empty_has_no_single_line_label(self, agent, content):
        msg = self._msg(agent, content)
        assert msg == (
            "Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' section; "
            "no 'Verification' section; last line ends mid-line: ''). "
            f"Remedy: {_REMEDY}."
        )
        assert "single line" not in msg

    def test_tail_quotes_last_60_chars(self, agent):
        tail = "x" * 70 + " and then"
        msg = self._msg(agent, f"Acceptance Criteria\nVerification\n{tail}  \n\n")
        assert f"last line ends mid-line: {tail[-60:]!r}" in msg
        assert repr(tail) not in msg

    def test_trailing_table_row_passes(self, agent):
        text = "Acceptance Criteria\nVerification\n\n| a.py | engine |\n"
        assert agent._raise_if_milestone_incomplete(4, text) is None

    def test_truncated_table_row_fires(self, agent):
        text = "Acceptance Criteria\nVerification\n\n| a.py | engi\n"
        assert "last line ends mid-line" in self._msg(agent, text)

    def test_single_line_repr_rejected(self, agent):
        msg = self._msg(agent, "['Acceptance Criteria', 'Verification']")
        assert "entire body is a single line (a container repr?)" in msg
        assert "mid-line" not in msg

    @pytest.mark.parametrize("end", list(engineering._COMPLETE_LINE_ENDINGS))
    def test_every_ending_passes(self, agent, end):
        assert agent._raise_if_milestone_incomplete(1, f"Acceptance Criteria\nVerification{end}\n") is None


class TestGenerateWithRetry:
    PROMPT = ("sys", "human")

    def test_no_retry_error_is_a_module_level_runtime_error(self):
        assert issubclass(_NoRetryError, RuntimeError)
        assert _NoRetryError.__module__ == engineering.__name__
        assert getattr(engineering, "_NoRetryError") is _NoRetryError
        tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
        assert any(isinstance(n, ast.ClassDef) and n.name == "_NoRetryError" for n in tree.body)

    async def test_success_returns_content_and_passes_prompt_positionally(self, agent):
        gen = _gen(agent, _res("```markdown\n" + _GOOD + "```"))
        assert await agent._generate_with_retry(self.PROMPT, 5) == _GOOD.strip()
        gen.assert_awaited_once_with("sys", "human")

    async def test_fence_strip_value_error_retried_even_on_max_tokens(self, agent):
        first = _res("BOOM TEXT", finish_reason="MAX_TOKENS", out=9, reasoning=1)
        gen = _gen(agent, first, _res(_GOOD))
        real = engineering.strip_markdown_fences

        def fake(text):
            if text == "BOOM TEXT":
                raise ValueError("bad fence")
            return real(text)

        with patch.object(engineering, "strip_markdown_fences", side_effect=fake):
            assert await agent._generate_with_retry(self.PROMPT, 2) == _GOOD
        assert gen.await_count == 2

    async def test_max_tokens_fails_fast_before_structural_check(self, agent):
        gen = _gen(agent, _res("cut off", finish_reason="MAX_TOKENS", out=0, reasoning=0))
        with pytest.raises(_NoRetryError) as exc:
            await agent._generate_with_retry(self.PROMPT, 6)
        assert str(exc.value) == (
            "Milestone 6 generation exhausted the output budget (finish_reason=MAX_TOKENS): "
            "0 output tokens = 0 reasoning + 0 content, against max_output_tokens=65536"
        )
        assert gen.await_count == 1

    @pytest.mark.parametrize("err", [
        httpx.RemoteProtocolError("x"), httpx.ReadTimeout("x"), httpx.ConnectError("x"),
        ConnectionError("x"), TimeoutError("x"),
    ])
    async def test_transport_error_then_success(self, agent, caplog, err):
        gen = _gen(agent, err, _res(_GOOD))
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            assert await agent._generate_with_retry(self.PROMPT, 3) == _GOOD
        assert gen.await_count == 2
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1

    async def test_transport_exhaustion_message_and_warnings(self, agent, caplog):
        msg = "Server disconnected without sending a response."
        gen = _gen(agent, *[httpx.RemoteProtocolError(msg) for _ in range(3)])
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with pytest.raises(RuntimeError) as exc:
                await agent._generate_with_retry(self.PROMPT, 9)
        assert str(exc.value) == f"Milestone 9 generation failed on all 3 attempts. Last error: {msg}"
        assert gen.await_count == 3
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [r.getMessage() for r in warnings] == [
            f"Milestone 9 generation attempt {i} of 3 failed: {msg}" for i in (1, 2, 3)
        ]

    async def test_terminal_failure_and_warning_arithmetic(self, agent, caplog):
        gen = _gen(agent, _res("cut off"), _res("cut off"), _res("cut off"))
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with pytest.raises(RuntimeError) as exc:
                await agent._generate_with_retry(self.PROMPT, 8)
        assert not isinstance(exc.value, _NoRetryError)
        assert "failed on all 3 attempts" in str(exc.value)
        assert _REMEDY in str(exc.value)
        assert gen.await_count == 3
        assert "attempt 1 of 3 failed:" in caplog.text
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3

    async def test_general_runtime_error_is_preserved(self, agent):
        _gen(agent, *[RuntimeError("boom") for _ in range(3)])
        with pytest.raises(RuntimeError) as exc:
            await agent._generate_with_retry(self.PROMPT, 1)
        assert "Last error: boom" in str(exc.value)

    async def test_key_error_propagates_immediately(self, agent):
        gen = _gen(agent, KeyError("k"), _res(_GOOD))
        with pytest.raises(KeyError):
            await agent._generate_with_retry(self.PROMPT, 1)
        assert gen.await_count == 1

    async def test_transport_error_then_max_tokens_raises_no_retry(self, agent):
        gen = _gen(agent, httpx.ConnectError("x"), _res(_GOOD, finish_reason="MAX_TOKENS"), _res(_GOOD))
        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(self.PROMPT, 1)
        assert gen.await_count == 2

    async def test_working_directory_left_empty(self, agent, tmp_path, monkeypatch):
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        _gen(agent, _res(_GOOD))
        assert await agent._generate_with_retry(self.PROMPT, 1) == _GOOD
        assert list(work.iterdir()) == []


# ---------------------------------------------------------------------------
# Milestone 17: run-level warning sweeps and the carried directive text
# ---------------------------------------------------------------------------

TAG = "@" + "produces"
HEAD = engineering._CARRY_HEADING
BLOCK41 = "*From the contract: §4.1 1–3*\n\n(1) one\n(2) two\n(3) three"


def _file(synth, carried):
    return f"{synth}\n{HEAD}\n\n{carried}\n"


def _window(root, contents, start=6):
    """Write MILESTONE_<start+i>.md per entry; None leaves it missing, 'dir' makes a directory."""
    d = _mdir(root)
    for i, content in enumerate(contents):
        p = d / f"MILESTONE_{start + i}.md"
        if content is None:
            continue
        if content == "dir":
            p.mkdir()
        elif isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")
    return [None] * len(contents)


def _msgs(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


class TestRunMilestonePathsAndReaders:
    def test_paths_are_unresolved_projection(self, agent, tmp_path):
        paths = agent._run_milestone_paths([1, 2, 3], 7, str(tmp_path))
        assert paths == [tmp_path / ".ai" / "milestones" / f"MILESTONE_{n}.md" for n in (7, 8, 9)]
        assert all(isinstance(p, Path) for p in paths)
        assert agent._run_milestone_paths([], 1, "x") == []
        assert agent._run_milestone_paths([1], 1, "rel")[0] == Path("rel/.ai/milestones/MILESTONE_1.md")

    def test_readers_split_and_keep(self, tmp_path):
        p = tmp_path / "m.md"
        p.write_text(_file("syn", "carried"), encoding="utf-8")
        assert engineering._read_for_sweep(p) == "syn"
        assert engineering._read_whole_for_sweep(p) == _file("syn", "carried")

    def test_readers_missing_silent_and_bad_logged(self, tmp_path, caplog):
        bad = tmp_path / "bad.md"
        bad.write_bytes(b"\xff\xfe\x00bad")
        d = tmp_path / "dir"
        d.mkdir()
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            assert engineering._read_for_sweep(tmp_path / "none.md") is None
            assert engineering._read_whole_for_sweep(tmp_path / "none.md") is None
            assert engineering._read_for_sweep(bad) is None
            assert engineering._read_whole_for_sweep(d) is None
        msgs = _msgs(caplog)
        assert len(msgs) == 2
        assert msgs[0].startswith(f"Could not read {bad} for the warning sweep: ")
        assert msgs[1].startswith(f"Could not read {d} for the warning sweep: ")

    def test_synthesized_part(self):
        assert engineering._synthesized_part("a\nb") == "a\nb"
        assert engineering._synthesized_part(_file("a", "b")) == "a"


class TestStripSurvivalSweep:
    LIT = 're.compile(r"^' + "@" + 'produces: x"'

    def test_strip_casualties_names_a_regex_literal_the_strip_would_cut(self):
        text = f'pattern {self.LIT} here\n'
        assert engineering._strip_casualties(text) == [self.LIT]

    def test_a_real_tag_after_a_literal_is_not_a_casualty(self):
        lit = 're.compile(r"abc")'
        text = f"- uses {lit} {TAG}: a.py\n"
        assert engineering._strip_casualties(text) == []
        assert engineering._strip_casualties("no marker re.compile(r'x')") == []

    def test_the_split_literal_compiles_to_the_parents_pattern(self):
        assert engineering._PRODUCES_TAG_RE.pattern == r"`?@produces:\s*[^\s`]+`?[ \t]?"
        assert engineering._strip_casualties(
            "re.compile(r\"`?@\" r\"produces:\") " + TAG + ": x") == []

    def test_each_strip_casualty_is_warned_once(self, agent, caplog):
        text = f"a {self.LIT}\nb {self.LIT}\n"
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            agent._warn_strip_casualties(text, text)
        assert _msgs(caplog) == [
            "The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {self.LIT}"
        ]

    def test_span_wrapped_tag_is_casualty_declarations_are_not(self):
        wrapped = f"``{TAG}: a.py`` is made"
        assert engineering._span_casualties(wrapped) == [wrapped]
        assert engineering._span_casualties(f"files: `{TAG}: a.py`") == []
        assert engineering._span_casualties(f"(see `{TAG}: a.py`) done") == []

    def test_span_with_words_beside_tag(self):
        line = f"  `the tag {TAG}: a.py here` x  "
        assert engineering._span_casualties(line) == [line.strip()]

    def test_two_altered_spans_named_once(self):
        line = f"`w {TAG}: a` and ``{TAG}: b``"
        assert engineering._span_casualties(line) == [line]

    def test_marker_without_tag_and_line_without_marker(self):
        assert engineering._span_casualties(f"`the {TAG} marker`") == []
        assert engineering._span_casualties("`just code` text") == []
        assert engineering._span_casualties("") == []

    def test_span_casualty_in_both_texts_warned_once_in_full(self, agent, caplog):
        line = f"`w {TAG}: a`"
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            agent._warn_strip_casualties(line, line)
        assert _msgs(caplog) == [
            "The @produces strip alters a code span before the planner sees it (keep the tag "
            f"outside the span, or split the marker into two adjacent literals): {line}"
        ]

    def test_literal_warning_precedes_span_warning_per_text(self, agent, caplog):
        span = f"`w {TAG}: a`"
        lit = TestStripSurvivalSweep.LIT
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            agent._warn_strip_casualties(f"{span}\nx {lit}\n", "")
        msgs = _msgs(caplog)
        assert msgs == [
            "The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {lit}",
            "The @produces strip alters a code span before the planner sees it (keep the tag "
            f"outside the span, or split the marker into two adjacent literals): {span}",
        ]


class TestAbsenceDetectors:
    def test_absence_prescriptions_are_flagged(self):
        for line in (
            "The module contains no stubs.",
            "The class does not declare `execute`.",
            "No method is declared here.",
            "The file does not contain any stub bodies.",
        ):
            assert engineering._scan_absence_prescriptions(line) == [line]

    def test_guarded_or_ordinary_prohibitions_are_not_flagged(self):
        for text in (
            "The module contains no stubs (inspection-only).",
            "Do not write this. verified by review inspection",
            "Build the thing. It must be fast.",
            "Do not declare it.",
        ):
            assert engineering._scan_absence_prescriptions(text) == []

    def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged(self):
        line = "A test asserts the body raises NotImplementedError."
        assert engineering._scan_placeholder_pins(line) == [line]
        line2 = "use pytest.raises(NotImplementedError) on it"
        assert engineering._scan_placeholder_pins(line2) == [line2]

    def test_prescribing_a_placeholder_is_not_a_pin(self):
        assert engineering._scan_placeholder_pins("The body is `raise NotImplementedError`.") == []

    def test_no_stub_clause_flags_the_first_line_only_without_a_guard(self):
        text = "Do not declare `_one`.\nDo not declare `_two`.\n"
        assert engineering._scan_absence_prescriptions(text) == ["Do not declare `_one`."]
        guarded = text + "No test asserts absence.\n"
        assert engineering._scan_absence_prescriptions(guarded) == []

    def test_no_stub_clause_appends_after_r1_hits(self):
        text = "It contains no stubs.\nDo not declare `_two`.\n"
        assert engineering._scan_absence_prescriptions(text) == [
            "It contains no stubs.", "Do not declare `_two`."]

    def test_no_stub_clause_matches_whole_backticked_name_only(self):
        assert engineering._scan_absence_prescriptions("Do not declare `_finalize_plan`.") != []
        assert engineering._scan_absence_prescriptions("Do not declare `execute_command_in_container`.") == []
        assert engineering._scan_absence_prescriptions("Do not declare `_finalize_plan(self, plan_entries)`.") == []

    def test_the_permanent_no_placeholder_scan_is_not_a_pin(self):
        line = "`test_no_placeholder_function_bodies` asserts none raises NotImplementedError."
        assert engineering._scan_placeholder_pins(line) == []
        line2 = "No placeholder body: asserts it raises NotImplementedError."
        assert engineering._scan_placeholder_pins(line2) == []

    def test_a_scoped_absence_phrased_as_a_verification_is_flagged(self):
        line = "Verify no `x` reads the file for something."
        assert engineering._scan_scoped_absences(line) == [line]

    def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged(self):
        assert engineering._scan_scoped_absences("Verify no `x` reads it for Y, behaviourally.") == []
        assert engineering._scan_scoped_absences("Verify no `x` for y using a decoy.") == []

    def test_an_absence_verified_by_review_inspection_is_guarded(self):
        assert engineering._scan_absence_prescriptions(
            "It contains no stubs, verified by review inspection.") == []

    def test_warn_logs_each_full_message_in_order(self, agent, tmp_path, caplog):
        body = (
            "Intro\nA test asserts it raises NotImplementedError.\nIt contains no stubs.\n"
            "Verify no `x` for y.\n"
        )
        _window(tmp_path, [body, None], start=3)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            agent._warn_absence_prescriptions([1, 2], 3, str(tmp_path))
        assert _msgs(caplog) == [
            "Milestone 3 pins a placeholder body to NotImplementedError (the milestone that "
            "fills it in will break the test): A test asserts it raises NotImplementedError.",
            "Milestone 3 prescribes an absence without the inspection-only marker (a test may "
            "assert a later method is absent): It contains no stubs.",
            "Milestone 3 verifies a scoped absence (test it behaviourally; a source grep breaks "
            "when a later milestone uses the name for another purpose): Verify no `x` for y.",
        ]

    def test_warn_reads_only_the_synthesized_part(self, agent, tmp_path, caplog):
        _window(tmp_path, [_file("fine", "It contains no stubs.")], start=1)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            agent._warn_absence_prescriptions([1], 1, str(tmp_path))
        assert _msgs(caplog) == []

    def test_unreadable_window(self, agent, tmp_path, caplog):
        _window(tmp_path, [b"\xff\xfe\x80", "dir", "It contains no stubs.", None], start=1)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            agent._warn_absence_prescriptions([1, 2, 3, 4], 1, str(tmp_path))
        msgs = _msgs(caplog)
        assert sum(m.startswith("Could not read") for m in msgs) == 2
        assert any(m.startswith("Milestone 3 prescribes an absence") for m in msgs)
        assert len(msgs) == 3


GOLDEN = (
    "**Global sections:** 1\n\n"
    "1. **M1 - One**\n"
    "   body one\n"
    "   *Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)\n"
    "2. **M2 - Two**\n"
    "   plain\n"
)
CONTRACT = (
    "## 4.3 Section\n"
    "Intro that is not copied.\n"
    "(1) alpha\n"
    "(2) beta\n"
    "    continued\n"
    "(3) gamma\n"
    "\n"
    "## 7.1 Other\n"
    "- **Executor** lead text\n"
    "  1. first\n"
    "  2. second\n"
    "     a. sub a\n"
    "\n"
    "     b. sub b\n"
    "  3. third\n"
    "- **Tier 1 extraction** t1\n"
    "  1. x\n"
    "- **Tier 1b extraction** t1b\n"
    "  1. y\n"
    "## 8 Z\n"
)


class TestGoldenBullets:
    def test_values(self):
        gb = engineering._golden_bullets
        assert gb("1. One\n   continues\n") == {1: "1. One\n   continues"}
        assert gb("1. One\n  2. nested\n") == {1: "1. One\n  2. nested"}
        assert gb("1. One\n**[G]** g\n") == {1: "1. One"}
        assert gb("") == {}

    def test_heading_closes_bullet_and_next_opens(self):
        assert engineering._golden_bullets("1. a\n# H\nstray\n2. b\n") == {1: "1. a", 2: "2. b"}


class TestCarriedText:
    def test_contract_section_value(self):
        f = engineering._contract_section
        assert f("## 4 A\nx\n## Notes\ny\n## 5 B\nz\n", "4") == "x\n## Notes\ny\n"
        assert f("## 4 A\nx\n", "9") is None

    def test_contract_group_values(self):
        g = engineering._contract_group
        got = g("- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n", "Executor")
        assert got[:2] == ["- **Executor** two.", "  1. b"]
        assert g("Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\nUnindented paragraph\n- **Other** x\n",
                 "Executor") == ["- **Executor** lead line", "  (1) alpha", "  (2) beta"]
        with pytest.raises(ValueError) as e:
            g("- **Executor** a\n- **Executor** b\n", "Executor")
        assert str(e.value) == "2 groups led by [Executor], not one"

    def test_parse_carry_items(self):
        p = engineering._parse_carry_items
        assert p("3, 1–3") == ([3, 1, 2, 3], False)
        assert p("(2)–(3)") == ([2, 3], True)
        for spec, msg in (
            ("one", "'one' is not an item number or range"),
            ("3-1", "'3-1' runs backwards"),
            ("1, (2)", "it mixes (n) and n items"),
        ):
            with pytest.raises(ValueError) as e:
                p(spec)
            assert str(e.value) == msg

    def test_carry_items_value(self):
        assert engineering._carry_items("lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n", True) == (
            ["lead", "  (1) deep one"], {2: "(2) shallow two", 3: "(3) shallow three"}, set())

    def test_resolve_first_item_wins_and_trailing_space_stripped(self):
        contract = "## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"
        assert engineering._resolve_carry_ref("§4.3 (1)", contract) == (
            "*From the contract: §4.3 (1)*\n\n(1) alpha\n    more", [(1, 2, False)])

    def test_resolve_line_count_includes_blank(self):
        text, triples = engineering._resolve_carry_ref("§7.1 [Executor] 2", CONTRACT)
        assert triples == [(2, 4, False)]

    def test_resolve_missing_numbers_message(self):
        contract = "## 4 A\n- **G** lead\n  1. a\n  2. b\n  3. c\n"
        with pytest.raises(ValueError) as e:
            engineering._resolve_carry_ref("§4 [G] 3, 8, 9", contract)
        assert str(e.value) == "no item 8, 9 there"

    def test_resolve_messages(self):
        r = engineering._resolve_carry_ref
        with pytest.raises(ValueError) as e:
            r("4.3 (1)", CONTRACT)
        assert str(e.value) == "it is not of the form §<section> [<group>] <items>"
        with pytest.raises(ValueError) as e:
            r("§99 (1)", CONTRACT)
        assert str(e.value) == "the contract has no §99"
        with pytest.raises(ValueError) as e:
            r("§7.1 [Nope] 1", CONTRACT)
        assert str(e.value) == "0 groups led by [Nope], not one"

    def test_group_label_does_not_pick_longer_sibling(self):
        text, _ = engineering._resolve_carry_ref("§7.1 [Tier 1] 1", CONTRACT)
        assert "Tier 1 extraction" in text and "Tier 1b" not in text
        with pytest.raises(ValueError):
            engineering._resolve_carry_ref("§7.1 [Tier] 1", CONTRACT)

    def test_appendix_byte_for_byte(self):
        out = engineering._carry_appendices(GOLDEN, CONTRACT)
        bullet = engineering._golden_bullets(GOLDEN)[1]
        expected = "\n\n".join([
            bullet,
            "*From the contract: §7.1 [Executor] 3, 1–3*",
            "- **Executor** lead text",
            "  3. third\n  1. first\n  2. second\n     a. sub a\n\n     b. sub b",
            "*From the contract: §4.3 (2)–(3)*",
            "(2) beta\n    continued\n(3) gamma",
        ])
        # blank lines separate the parts; the lead and the items are two parts
        assert out[1] == expected
        assert out[2] == "2. **M2 - Two**\n   plain"

    def test_section_intro_not_copied_and_lazy_pairing(self):
        contract = "## 4 S\nintro\n(1) a\nlazy line\n(2) b\n\npara\n(3) c\n(4) d\n"
        res = engineering._carry_resolutions("1. b\n   *Carry:* §4 (1)–(4)\n", contract)
        (ref, text, items), = res[1]
        assert "intro" not in text
        assert items == [(1, 1, True), (2, 1, False), (3, 1, False), (4, 1, False)]

    @pytest.mark.parametrize("carry,message", [
        ("§99 (1)", "the contract has no §99"),
        ("§7.1 [Missing] 1", "0 groups led by [Missing], not one"),
        ("§7.1 [Tier] 1", "2 groups led by [Tier], not one"),
        ("§4.3 (9)", "no item 9 there"),
        ("§4.3 1, (2)", "it mixes (n) and n items"),
        ("§4.3 (3)–(1)", "'(3)–(1)' runs backwards"),
        ("§4.3 one", "'one' is not an item number or range"),
        ("4.3 (1)", "it is not of the form §<section> [<group>] <items>"),
    ])
    def test_unresolvable_refs_raise_runtime_error(self, carry, message):
        golden = f"1. b\n   *Carry:* {carry}\n"
        ref = carry
        with pytest.raises(RuntimeError) as e:
            engineering._carry_appendices(golden, CONTRACT)
        assert str(e.value) == f"Golden bullet 1 carries an unresolvable reference {ref!r}: {message}."

    def test_appendix_strips_tags_and_history_labels(self):
        golden = f"1. b (amendment #12) text `{TAG}: a.py` end\n"
        out = engineering._carry_appendices(golden, "")
        assert out == {1: "1. b text end"}

    def test_preamble_and_heading_literals(self):
        assert engineering._CARRY_HEADING == "## Carried from the directive"
        assert engineering._CARRY_PREAMBLE == (
            "The text below is the directive's own, copied verbatim. Where it and the "
            "specification above differ, the text below governs. Each numbered case below is "
            "a test of every clause it states; a line above that names a case by number points "
            "to it and does not restate it."
        )


class TestAppendCarries:
    def test_appends_exact_shape_and_logs(self, agent, tmp_path, caplog):
        _window(tmp_path, ["one\n\n\n", None, "three  \n"], start=2)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            n = agent._append_carries({0: "A", 1: "B", 2: "C", 5: ""}, [1, 2, 3], 2, str(tmp_path))
        assert n == 2
        d = tmp_path / ".ai" / "milestones"
        assert (d / "MILESTONE_2.md").read_text(encoding="utf-8") == (
            f"one\n\n{HEAD}\n\n{engineering._CARRY_PREAMBLE}\n\nA\n")
        assert (d / "MILESTONE_4.md").read_text(encoding="utf-8").startswith("three  \n\n## Carried")
        assert any(r.getMessage() == "Appended the directive's own text to 2 milestone file(s) under '## Carried from the directive'."
                   for r in caplog.records)

    def test_nothing_appended_no_log(self, agent, tmp_path, caplog):
        _window(tmp_path, ["x"], start=1)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            assert agent._append_carries({0: ""}, [1], 1, str(tmp_path)) == 0
        assert not caplog.records

    @pytest.mark.parametrize("exc", [OSError("boom"), KeyboardInterrupt()])
    def test_failure_unlinks_window_and_reraises(self, agent, tmp_path, exc):
        d = _mdir(tmp_path)
        (d / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        _window(tmp_path, ["a", "b"], start=2)
        real = Path.write_text

        def fake(self, *a, **k):
            if self.name == "MILESTONE_3.md":
                raise exc
            return real(self, *a, **k)

        with patch.object(Path, "write_text", fake):
            with pytest.raises(type(exc)) as e:
                agent._append_carries({0: "A", 1: "B"}, [1, 2], 2, str(tmp_path))
        assert e.value is exc
        assert not (d / "MILESTONE_2.md").exists() and not (d / "MILESTONE_3.md").exists()
        assert (d / "MILESTONE_1.md").read_text(encoding="utf-8") == "keep"

    def test_unlink_oserror_is_swallowed_and_no_warning(self, agent, tmp_path, caplog):
        _window(tmp_path, ["a", "b", "c"], start=1)
        d = tmp_path / ".ai" / "milestones"
        real_w, real_u = Path.write_text, Path.unlink

        def fake_w(self, *a, **k):
            if self.name == "MILESTONE_3.md":
                raise KeyboardInterrupt()
            return real_w(self, *a, **k)

        def fake_u(self, *a, **k):
            if self.name == "MILESTONE_1.md":
                raise OSError("no")
            return real_u(self, *a, **k)

        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            with patch.object(Path, "write_text", fake_w), patch.object(Path, "unlink", fake_u):
                with pytest.raises(KeyboardInterrupt):
                    agent._append_carries({0: "A", 1: "B", 2: "C"}, [1, 2, 3], 1, str(tmp_path))
        assert not (d / "MILESTONE_2.md").exists() and not (d / "MILESTONE_3.md").exists()
        assert not _msgs(caplog)

    def test_written_file_carries_preamble_by_value(self, agent, tmp_path):
        _window(tmp_path, ["x"], start=1)
        agent._append_carries({0: "A"}, [1], 1, str(tmp_path))
        text = (tmp_path / ".ai" / "milestones" / "MILESTONE_1.md").read_text(encoding="utf-8")
        assert engineering._CARRY_PREAMBLE in text
        assert engineering._synthesized_part(text) == "x\n"


def _cc(syn, carried=BLOCK41):
    return [n for n, _ in engineering._false_carried_citations(_file(syn, carried))]


class TestCarriedCitationCheck:
    def test_1_held_and_unheld(self):
        assert _cc("ok\nAs carried §4.1 and §9.9.") == [2]
        assert _cc("As carried §4.1.") == []

    def test_2_covers_header_not_held(self):
        carried = "17. thing (Covers Contract §5.5)\n" + BLOCK41
        assert _cc("As carried §5.5.", carried) == [1]
        assert _cc("As carried §5.5.", carried + "\nIt cites §5.5 itself.") == []

    def test_3_groups(self):
        carried = "*From the contract: §4.3 [Tier 1] 1*\n\n(1) a"
        assert _cc("see §4.3 [`tier   1`].", carried) == []
        assert _cc("see §4.3 [Tier1].", carried) == [1]
        assert _cc("see §4.3 [Tier 2].", carried) == [1]
        assert _cc("see §4.3 [Tier 1].", "Sentence naming §4.3 here.") == [1]
        assert _cc("see §4.3 [Tier 1].", "*From the contract: §4.3 (1)*\n\n(1) a") == []

    def test_4_code_masked(self):
        assert _cc("`as carried §9.9` and §9.9 elsewhere") == []
        assert _cc("```\nas carried §9.9\n```\n") == []
        assert _cc("`§9.9 [G]` as carried §4.1") == []

    def test_5_no_section_no_value_kind(self):
        carried = "has `alpha` and `beta` only"
        for syn in (
            "Names as given in the carried section: `gamma`.",
            "The carried section mentions `gamma`",
            "Define the regexes specified in the carried section: `gamma`",
            "The carried section lists `gamma`",
            "Use the name as given in the carried section: `gamma`",
        ):
            assert _cc(syn, carried) == []

    def test_6_no_carried_section(self):
        assert engineering._false_carried_citations("As carried §9.9.\n") == []

    def test_7_warning_and_return_map(self, agent, tmp_path, caplog):
        _window(tmp_path, [_file("ok", BLOCK41), _file("fine\nAs carried §9.9.", BLOCK41)], start=6)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            out = agent._warn_false_carried_citations([1, 2], 6, str(tmp_path))
        assert out == {1: [2]}
        assert _msgs(caplog) == [
            "Milestone 7 cites the carried section for text it does not hold (the coding agent "
            "never sees it): line 2: As carried §9.9."]

    def test_8_unreadable_window(self, agent, tmp_path, caplog):
        _window(tmp_path, [b"\xff\xfe\x80", "dir", _file("As carried §9.9.", BLOCK41), None], start=1)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            out = agent._warn_false_carried_citations([1, 2, 3, 4], 1, str(tmp_path))
        assert out == {2: [1]}
        assert sum(m.startswith("Could not read") for m in _msgs(caplog)) == 2

    def test_9_block_prefix(self):
        text, _ = engineering._resolve_carry_ref("§4.3 (1)", "## 4.3 S\n(1) a\n")
        assert text.startswith(engineering._CARRIED_FROM_PREFIX + "§4.3 (1)*")

    def test_heading_naming_no_items_is_not_a_block(self):
        assert _cc("as carried §4.3 [G]", "*From the contract: §4.3*") == [1]
        assert _cc("as carried §4.3", "text `§4.3` here") == []

    def test_12_contract_handoff(self):
        line = "matching the literal in Contract §4.3.1."
        assert _cc(line, "only mentions §4.3.1") == [1]
        assert _cc(line, "*From the contract: §4.3 (1)*\n\n(1) a") == [1]
        line2 = "matching the literal in Contract §4.3.1, item (1)."
        assert _cc(line2, "only mentions §4.3.1") == [1]
        assert _cc(line2, "*From the contract: §4.3 (1)*\n\n(1) a") == []
        assert _cc("as specified in Contract §4.3.1: `x`", "only mentions §4.3.1") == []
        assert _cc("per Contract §4.3.1", "only mentions §4.3.1") == []

    def test_13_value_kind(self):
        for syn in ("emit the warning from the log-line register in the carried section",
                    "logs the exact fallback warning from the carried section"):
            assert _cc(syn) == [1]
        assert _cc("the project-name regex in the carried section (`x`)") == []
        assert _cc("the literal equality test cited in the carried section") == []

    def test_14_item_lists(self):
        assert _cc("Report the missing items in the exact format prescribed in Contract §4.1.") == [1]
        assert _cc("the exact text specified in Contract §4.1 item 2.") == []
        assert _cc("the exact text specified in Contract §4.1 item 7.") == [1]
        assert _cc("Write the 3 REQUIRED tests in the exact text defined in Contract §4.1.") == []
        assert _cc("the exact text as specified in Contract §4.1 for the tests.") == [1]
        assert _cc("The tests are many and various and long, so: the literal from Contract §4.1.") == [1]
        unparsable = "*From the contract: §4.1 one to three*"
        assert _cc("the exact text specified in Contract §4.1 item 2.", unparsable) == [1]

    def test_15_open_fence(self, agent, tmp_path, caplog):
        syn = "x\nAs carried §9.9.\ny\n```\nz\nAs carried §9.9.\n"
        _window(tmp_path, [_file(syn, BLOCK41)], start=3)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            out = agent._warn_false_carried_citations([1], 3, str(tmp_path))
        assert out == {0: [2]}
        msgs = _msgs(caplog)
        assert ("Milestone 3 has an unterminated code fence at line 4: the carried-citation "
                "check reads nothing after it") in msgs
        assert len(msgs) == 2
        syn2 = "x\nAs carried §9.9.\ny\n```\n```\nAs carried §9.9.\n"
        _window(tmp_path, [_file(syn2, BLOCK41)], start=3)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            agent._warn_false_carried_citations([1], 3, str(tmp_path))
        assert not any("unterminated" in m for m in _msgs(caplog))

    def test_open_fence_line(self):
        f = engineering._open_fence_line
        assert f("a\nb\n") is None
        assert f("a\n```\nb\n```\nc\n```\nd\n") == 6

    def test_17_span_only_directly_after(self):
        assert _cc("It logs the exact fallback warning from the carried section and returns `x`") == [1]
        assert _cc("matching the literal in Contract §4.3.1 and returns `x`", "none") == [1]
        assert _cc("as specified in Contract §4.3.1: `x`", "none") == []

    def test_18_no_value_named(self):
        for syn in (
            "All required property tests from Contract §7.1 are implemented.",
            "verify the properties specified in the carried golden bullet and Contract §4.3.4.1.",
            "Report missing items as prescribed in Contract §4.1.",
            "(From Contract §7.1 AC #17, #18 and Section 4 constraints)",
            "(the exact text from Contract §7.1)",
        ):
            assert _cc(syn) == [], syn
        assert _cc("Rule (2) (see above) takes its exact text from Contract §7.1.") == [1]

    def test_19_items_named(self):
        for syn in (
            "Run the exact check from Contract §4.1 (2) across every command.",
            "Literal rendering from Contract §4.1 [Any group] 3 passes.",
            "It passes the exact binding assertion from Contract §4.1 Test 1.",
            "Author tests of all 30 acceptance criteria verbatim from Contract §4.1.",
        ):
            assert _cc(syn) == [], syn
        assert _cc("Run the exact check from Contract §4.1 (7) across every command.") == [1]

    def test_20_log_line_register(self):
        assert _cc("Emit the coverage warning from the carried log-line register.") == [1]
        assert _cc("Emit the coverage warning from the carried log-line register: `x`") == []

    def test_21_exact_promise(self):
        assert _cc("`f` raises `RuntimeError` with exact wording on missing sections.") == [1]
        assert _cc("It fails with the exact message on a bad spec.") == [1]
        assert _cc("It fails with the exact message `x`") == []
        assert _cc("Each level returns the exact string.") == []
        assert _cc("- It raises `ValueError` with exact wording:\n  `x`") == []
        assert _cc("Verify the exact wording anchors.") == []
        assert _cc("It logs it with the exact message template `x`") == []
        assert _cc("It logs it with the exact message template, then returns `x`") == [1]
        assert _cc("It logs it with the exact message in this form `x`") == [1]

    def test_22_colon_introduces(self):
        line = "- the exact text specified in Contract §4.3:"
        assert _cc(line + "\n  deeper") == []
        assert _cc(line + "\n```\ncode\n```") == []
        assert _cc(line + "\n- sibling") == [1]
        assert _cc(line) == [1]
        assert _cc("Carried verbatim from Contract §4.3 and §5.4:\n\n1. item") == []
        assert _cc("exactly as specified in Contract §4.3 (fields: `x`)") == []
        assert _cc("Match the literal in Contract §4.3. It has four parts:\n  - a") == [1]
        assert _cc("exactly as defined in Contract §4.2 and M2:\n  - a") == []
        assert _cc("the literal in Contract §4.3; four parts:\n  - a") == [1]

    def test_23_window_and_per(self):
        assert _cc("as prescribed in Contract §5.") == []
        assert _cc("the exact format prescribed in Contract §5.") == [1]
        assert _cc("The format is long and has many parts, each one as prescribed in Contract §5.") == []
        assert _cc("`ValueError` formatted per Contract §5.") == [1]
        assert _cc("(the exact text per Contract §5)") == []
        assert _cc("uses the exact help string from the carried Contract §5.") == [1]
        assert _cc("uses the exact help string from the carried Contract §4.1 (2).") == []

    def test_24_value_kind_with_section(self):
        assert _cc("As carried §4.1, emit the warning from the carried section.") == [1]
        assert _cc("As carried §4.1, emit the warning from the carried section: `x`") == []
        assert _cc("Emit the warning line from the carried log-line register.") == [1]
        assert _cc("Emit the warning line from the carried log-line register: `x`") == []


def _nf(syn, carried):
    return engineering._unnegated_phrases(_file(syn, carried), "")


class TestNegatedPhraseCheck:
    def test_1_negated_phrases(self):
        text = ("a NOT the earliest of the three) b\nc NEVER by file order. d (not two) e (not its earliest prompt)\n"
                "NOT The Earliest of x; not the lower case one; NOTHING here at all\nNOT one two - three four\n")
        assert engineering._negated_phrases(text) == ["the earliest of", "by file order", "its earliest prompt"]

    def test_2_phrase_re(self):
        r = engineering._phrase_re("the earliest of")
        assert r.search("to The  earliest\tof: x")
        assert not r.search("x the earliest ofy")
        assert not r.search("x `the earliest of` y")
        assert not r.search("xthe earliest of y")

    def test_3_unnegated_lines(self):
        text = ("runs to the earliest of: a\nNOT the earliest of\nit is not by design the earliest of\n"
                "not here. Then the earliest of y\nnever mind; the earliest of z\nwithout it, the earliest of w\n")
        assert engineering._unnegated_lines(text, engineering._phrase_re("the earliest of")) == [1, 4, 5]

    def test_4_flags_and_negated_synth(self):
        assert _nf("Intro.\nIts interval runs to the earliest of: a, b.\n", "NOT the earliest of the three.") == [(2, "the earliest of")]
        assert _nf("Its interval ends at the first, NOT the earliest of them.\n", "NOT the earliest of the three.") == []

    def test_5_stated_unnegated_elsewhere(self):
        syn = "Its interval runs to the earliest of: a, b.\n"
        carried = "NOT the earliest of the three.\nTake the earliest of a and b."
        assert _nf(syn, carried) == []
        full = _file(syn, "NOT the earliest of the three.")
        assert engineering._unnegated_phrases(full, "Use the earliest of x.") == []
        assert engineering._unnegated_phrases(full, "NOT the earliest of x.") == [(1, "the earliest of")]

    def test_6_no_heading(self):
        assert engineering._unnegated_phrases("the earliest of\nNOT the earliest of x", "") == []

    def test_7_line_order(self):
        assert _nf("by file order here\nthe earliest of a\n", "NOT the earliest of x.\nNEVER by file order.\n") == [
            (1, "by file order"), (2, "the earliest of")]

    def test_8_sweep(self, agent, tmp_path, caplog):
        carried = "NOT the earliest of the three."
        _window(tmp_path, [_file("clean", carried), _file("x\nruns to the earliest of a", carried)], start=6)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            out = agent._warn_negated_phrases([1, 2], 6, str(tmp_path), {})
        assert out == {1: [2]}
        assert _msgs(caplog) == [
            "Milestone 7 states un-negated a phrase its directive text states only after NOT, "
            "NEVER or (not (check the line keeps the directive's polarity): line 2: the earliest of"]
        flagged = _file("runs to the earliest of a", carried)
        _window(tmp_path, [flagged, flagged], start=6)
        assert agent._warn_negated_phrases([1, 2], 6, str(tmp_path), {0: "the earliest of b"}) == {1: [1]}

    def test_8_unreadable_window(self, agent, tmp_path, caplog):
        flagged = _file("runs to the earliest of a", "NOT the earliest of the three.")
        _window(tmp_path, [b"\xff\xfe\x80", "dir", flagged, None], start=1)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            out = agent._warn_negated_phrases([1, 2, 3, 4], 1, str(tmp_path), {})
        assert out == {2: [1]}
        assert sum(m.startswith("Could not read") for m in _msgs(caplog)) == 2

    def test_10_comma_and_line_end(self):
        assert engineering._negated_phrases("NOT one two, three four\nNOT the\nearliest of x.\n") == []


class TestSignatureCheck:
    def test_1_close_paren(self):
        f = engineering._close_paren
        assert f("f(a, (b)) -> T", 1) == 8
        assert f("f(a`b) -> T", 1) == -1
        assert f("f(a, b -> T", 1) == -1
        assert f("f(" + "x" * 598 + ") -> T", 1) == 600
        assert f("f(" + "x" * 599 + ") -> T", 1) == -1

    @pytest.mark.parametrize("text,expected", [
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
        (") -> list[`str`]", None),
    ])
    def test_2_return_type(self, text, expected):
        assert engineering._return_type(text, 1) == expected

    def test_3_signatures(self):
        text = "Call `def f(x) -> int` and\ng(a,\n b) -> str | None, self.h(y) -> T, obj.m() -> X, k(`v`) -> int, n(x) no\n"
        assert engineering._signatures(text) == [(1, "f", "int"), (2, "g", "str | None")]

    @pytest.mark.parametrize("ann,expected", [
        ("Dict[str, Any]", {"dict"}), ("typing.List[int]", {"list"}), ("logging.Logger", {"Logger"}),
        ("Optional[Path]", {"Path", "None"}), ("typing.Optional[Path]", {"Path", "None"}),
        ("Union[int, str]", {"int", "str"}), ("str | None", {"str", "None"}),
        ("Optional[Union[int, str]]", {"int", "str", "None"}), ("_CliFailureClass", {"_CliFailureClass"}),
        ("grade_fn", None), ("gradeFn", None), ("T", None), ("_T", None), ("_graded", None),
        ("int | grade_fn", None), ("Optional[x_y]", None),
    ])
    def test_4_type_origins(self, ann, expected):
        assert engineering._type_origins(ann) == (None if expected is None else frozenset(expected))

    def test_5_contradiction(self):
        syn = "x\nAdd `async def f(self, state: GraphState) -> Dict[str, Any]`.\n"
        contract = "`async def f(self, state: GraphState) -> GraphState`"
        assert engineering._contradicted_signatures(_file(syn, ""), contract) == [
            (2, "f", "Dict[str, Any]", ["GraphState"])]

    @pytest.mark.parametrize("syn,contract", [
        ("`def f() -> dict[str, str]`", "`def f() -> dict`"),
        ("`def f() -> logging.Logger`", "`def f() -> Logger`"),
        ("`def f() -> Path | None`", "`def f() -> Optional[Path]`"),
        ("`def f() -> str`", "`def f() -> int` and in another class `def f() -> str`"),
        ("`def f() -> str`", "`def other() -> int`"),
        ("`def f() -> Callable[[Path], Graded]`", "`f(root) -> grade_fn`"),
        ("`def f() -> plan_entries`", "`def f() -> list[str]`"),
        ("`def f() -> R`", "`def f() -> T`"),
    ])
    def test_6_no_hit(self, syn, contract):
        assert engineering._contradicted_signatures(_file(syn, ""), contract) == []

    def test_7_carried_states_and_no_heading(self):
        assert engineering._contradicted_signatures(_file("`def f() -> str`", "`def f() -> int`"), "") == [
            (1, "f", "str", ["int"])]
        assert engineering._contradicted_signatures("`def f() -> str`", "`def f() -> int`") == []

    def test_8_stated_list(self):
        contract = "`def f() -> str` `def f() -> Dict[str, int]` `def f() -> dict` `def f() -> int`"
        hits = engineering._contradicted_signatures(_file("`def f() -> bytes`", ""), contract)
        assert hits == [(1, "f", "bytes", ["Dict[str, int]", "int", "str"])]

    def test_9_sweep(self, agent, tmp_path, caplog):
        _window(tmp_path, [_file("clean", ""), _file("x\n`def f() -> bytes`", "")], start=6)
        contract = "`def f() -> int` and `def f() -> str`"
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            out = agent._warn_contradicted_signatures([1, 2], 6, str(tmp_path), contract)
        assert out == {1: [2]}
        assert _msgs(caplog) == [
            "Milestone 7 gives f a return type the directive text never states for it (it states "
            "int or str): line 2: -> bytes"]

    def test_9_unreadable_window(self, agent, tmp_path, caplog):
        good = _file("`def f() -> bytes`", "")
        _window(tmp_path, [b"\xff\xfe\x80", "dir", good, None], start=1)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            out = agent._warn_contradicted_signatures([1, 2, 3, 4], 1, str(tmp_path), "`def f() -> int`")
        assert out == {2: [1]}
        assert sum(m.startswith("Could not read") for m in _msgs(caplog)) == 2


# ---------------------------------------------------------------------------
# Milestone 18: execute() single-owner and generation orchestration
# ---------------------------------------------------------------------------

_PLAN2 = "1. **M1 - A**: s1\n2. **M2 - B**: s2"
_SYN = "SD_01_X.md"


async def _ret(value):
    return value


def _paths(tmp_path):
    return tmp_path / "proj", tmp_path / "d" / _SYN


def _state(tmp_path, **overrides):
    root, directive = _paths(tmp_path)
    state = {
        "directive": "D",
        "project_context": str(root),
        "metadata": {"directive_path": str(directive)},
    }
    state.update(overrides)
    return state


def _mdir_of(tmp_path):
    d = _paths(tmp_path)[0] / ".ai" / "milestones"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _derive(agent, contract="", golden="", plan=None):
    agent._derive_stage65_sidecars = AsyncMock(
        return_value=(contract, golden, golden if plan is None else plan)
    )


def _composer(agent, body=None):
    calls = []

    async def comp(num, title, desc, plan_text, contract_excerpt=""):
        calls.append((num, contract_excerpt))
        text = body(num) if body else f"### Milestone {num}: T{num}\n\nbody\n"
        return (num, text)

    agent._generate_milestone = AsyncMock(side_effect=comp)
    return calls


_SWEEPS = (
    "_append_carries",
    "_warn_absence_prescriptions",
    "_warn_false_carried_citations",
    "_warn_negated_phrases",
    "_warn_contradicted_signatures",
)


def _siblings(agent, plan=_PLAN2, start=6):
    _derive(agent, "", "", plan)
    mocks = {
        "_compute_scope_map": MagicMock(return_value={}),
        "_slice_to_excerpts": MagicMock(return_value={}),
        "_finalize_plan": MagicMock(return_value=start),
        "_run_phase2_generation": AsyncMock(return_value=["res"]),
        "_check_phase2_results": MagicMock(),
        "_warn_strip_casualties": MagicMock(),
    }
    for name in _SWEEPS:
        mocks[name] = MagicMock()
    for name, mock in mocks.items():
        setattr(agent, name, mock)
    return mocks


def _warnings_file(tmp_path):
    return _paths(tmp_path)[0] / ".ai" / "synthesis" / "WARNINGS.md"


def _no_record_attached():
    assert not [f for f in engineering.logger.filters if isinstance(f, engineering._WarningsRecord)]


class TestWarningsRecord:
    async def test_values_and_propagation(self, agent, tmp_path, caplog):
        mocks = _siblings(agent)

        def sweep(*a):
            engineering.logger.info("quiet")
            engineering.logger.warning("first %s", "one")
            engineering.logger.error("second\nline")

        mocks["_warn_strip_casualties"].side_effect = sweep
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent.execute(_state(tmp_path))
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == (
            f"## {_SYN}\n\n- first one\n- second\n  line\n\n2 warning(s).\n\n"
        )
        got = [r.getMessage() for r in caplog.records]
        assert "quiet" in got and "first one" in got and "second\nline" in got
        _no_record_attached()

    async def test_warning_is_in_the_file_before_the_run_ends(self, agent, tmp_path):
        mocks = _siblings(agent)
        mocks["_warn_strip_casualties"].side_effect = lambda *a: engineering.logger.warning("early")
        seen = []

        async def phase2(*a):
            seen.append(_warnings_file(tmp_path).read_text(encoding="utf-8"))
            return ["res"]

        agent._run_phase2_generation = AsyncMock(side_effect=phase2)
        await agent.execute(_state(tmp_path))
        assert seen == [f"## {_SYN}\n\n- early\n"]

    async def test_clean_run(self, agent, tmp_path):
        _siblings(agent)
        await agent.execute(_state(tmp_path))
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == f"## {_SYN}\n\n0 warning(s).\n\n"

    @pytest.mark.parametrize(
        "exc,warn,expected",
        [
            (RuntimeError("boom"), True, "- w\n\nStopped by RuntimeError after 1 warning(s).\n\n"),
            (asyncio.CancelledError(), False, "Stopped by CancelledError after 0 warning(s).\n\n"),
        ],
    )
    async def test_stopped_at_step_7(self, agent, tmp_path, exc, warn, expected):
        mocks = _siblings(agent)
        if warn:
            mocks["_warn_strip_casualties"].side_effect = lambda *a: engineering.logger.warning("w")
        mocks["_finalize_plan"].side_effect = exc
        with pytest.raises(type(exc)) as info:
            await agent.execute(_state(tmp_path))
        assert info.value is exc
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == f"## {_SYN}\n\n{expected}"
        _no_record_attached()

    async def test_stopped_at_step_3(self, agent, tmp_path):
        _siblings(agent)
        agent._derive_stage65_sidecars = AsyncMock(side_effect=RuntimeError("x"))
        with pytest.raises(RuntimeError):
            await agent.execute(_state(tmp_path))
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == (
            f"## {_SYN}\n\nStopped by RuntimeError after 0 warning(s).\n\n"
        )

    async def test_second_run_appends_and_filter_is_removed(self, agent, tmp_path):
        _siblings(agent)
        await agent.execute(_state(tmp_path))
        other = _state(tmp_path)
        other["metadata"] = {"directive_path": str(tmp_path / "d" / "SD_02_Y.md")}
        await agent.execute(other)
        before = _warnings_file(tmp_path).read_text(encoding="utf-8")
        assert before == f"## {_SYN}\n\n0 warning(s).\n\n## SD_02_Y.md\n\n0 warning(s).\n\n"
        engineering.logger.warning("after the run")
        assert _warnings_file(tmp_path).read_text(encoding="utf-8") == before
        _no_record_attached()

    async def test_warnings_md_a_directory_does_not_stop_the_run(self, agent, tmp_path, caplog):
        mocks = _siblings(agent)
        mocks["_warn_strip_casualties"].side_effect = lambda *a: engineering.logger.warning("still here")
        (_paths(tmp_path)[0] / ".ai" / "synthesis" / "WARNINGS.md").mkdir(parents=True)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            result = await agent.execute(_state(tmp_path))
        assert result["agent_name"] == "lead_systems_engineer"
        assert "still here" in [r.getMessage() for r in caplog.records]

    def test_unrenderable_message_is_written_as_its_msg(self, tmp_path):
        record = engineering._WarningsRecord(tmp_path, "d.md")
        log = logging.LogRecord("n", logging.WARNING, "f", 1, "x %d", ("not a number",), None)
        assert record.filter(log) is True
        text = (tmp_path / ".ai" / "synthesis" / "WARNINGS.md").read_text(encoding="utf-8")
        assert text.endswith("- x %d\n")

    def test_close_recreates_the_directory(self, tmp_path):
        import shutil

        record = engineering._WarningsRecord(tmp_path, "d.md")
        shutil.rmtree(tmp_path / ".ai" / "synthesis")
        record.close(None)
        target = tmp_path / ".ai" / "synthesis" / "WARNINGS.md"
        assert target.read_text(encoding="utf-8") == "0 warning(s).\n\n"

    @pytest.mark.parametrize("bad", ["missing_path", "empty_directive"])
    async def test_refused_at_step_1_creates_no_ai_directory(self, agent, tmp_path, bad):
        _siblings(agent)
        state = _state(tmp_path)
        if bad == "missing_path":
            state["metadata"] = {}
            with pytest.raises(KeyError):
                await agent.execute(state)
        else:
            state["directive"] = ""
            with pytest.raises(ValueError):
                await agent.execute(state)
        assert not (_paths(tmp_path)[0] / ".ai").exists()


class TestStripLocalLabel:
    @pytest.mark.parametrize(
        "title,expected",
        [
            (" M1 - Timing", " Timing"),
            (" M1 – Timing", " Timing"),
            (" M1 — Timing", " Timing"),
            (" M1: Timing", " Timing"),
            (" Report (M6)", " Report"),
            (" M2M Bridge", " M2M Bridge"),
            (" M2-Bridge", " M2-Bridge"),
            (" M2", " M2"),
            (" (M6)", " (M6)"),
            (" Retry M2 - later", " Retry M2 - later"),
        ],
    )
    def test_titles(self, title, expected):
        later = "### Milestone 11: M3 - Later (M3)\n"
        content = f"### Milestone 10:{title}\nbody M1 - x\n{later}"
        assert engineering._strip_local_label(content) == f"### Milestone 10:{expected}\nbody M1 - x\n{later}"

    def test_blank_title_returns_input_unchanged(self):
        content = "### Milestone 10: M1 - \nbody\n"
        lead = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+")
        with patch.object(engineering, "_LOCAL_LABEL_LEAD_RE", lead):
            assert engineering._strip_local_label(content) == content

    def test_no_heading_unchanged(self):
        assert engineering._strip_local_label("body\n") == "body\n"


class TestWriteMilestone:
    @pytest.mark.parametrize(
        "heading,expected",
        [
            ("### Milestone 1: M1 - Timing", "### Milestone 6: Timing"),
            ("### Milestone 99: Report (M6)", "### Milestone 6: Report"),
            ("### Milestone 3: M2M Bridge", "### Milestone 6: M2M Bridge"),
            ("###  Milestone 3: Plain", "### Milestone 6: Plain"),
        ],
    )
    def test_heading_is_stamped_with_the_file_number(self, agent, tmp_path, heading, expected):
        body = "\nbody\n### Milestone 99: Decoy\n"
        path = agent._write_milestone(6, heading + body, tmp_path)
        assert path == tmp_path / ".ai" / "milestones" / "MILESTONE_6.md"
        assert path.read_text(encoding="utf-8") == expected + body

    def test_missing_heading_warns_and_keeps_content(self, agent, tmp_path, caplog):
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            path = agent._write_milestone(7, "no heading\n", tmp_path)
        assert path.read_text(encoding="utf-8") == "no heading\n"
        assert _msgs(caplog) == ["No '### Milestone' heading found to normalize in milestone 7"]


def _idx_lines(root):
    return (Path(root) / ".ai" / "synthesis" / "INDEX.md").read_text(encoding="utf-8").splitlines()


class TestArchive:
    def test_files_and_single_system(self, agent, tmp_path):
        entries = [(4, "Alpha", "da"), (5, "Beta", "db")]
        agent._archive_lse_inputs(entries, "PLAN", {0: "## 1\nx", 1: ""}, 4, tmp_path)
        syn = tmp_path / ".ai" / "synthesis"
        assert (syn / "SYSTEM.md").read_text(encoding="utf-8") == "PERSONA TEXT"
        human = agent._render_milestone_prompt(4, "Alpha", "da", "PLAN", contract_excerpt="## 1\nx")[1]
        assert (syn / "MILESTONE_4.prompt.md").read_text(encoding="utf-8") == human
        assert (syn / "MILESTONE_5.prompt.md").exists()
        lines = _idx_lines(tmp_path)
        assert lines[0] == "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
        assert lines[1] == "|---|---|---|---|---|---|"
        assert lines[2].startswith("| 4 | Alpha | gemini-test | ")
        assert lines[2].endswith(" | 1 |")
        assert lines[3].endswith(" | 0 | — |")

    def test_a_later_plan_appends_to_the_index(self, agent, tmp_path):
        agent._archive_lse_inputs([(4, "Alpha", "x"), (5, "Beta", "x")], "P", {}, 4, tmp_path)
        agent._archive_lse_inputs([(6, "Gamma", "x")], "P", {}, 6, tmp_path)
        lines = _idx_lines(tmp_path)
        assert [row.split(" | ")[1] for row in lines[2:]] == ["Alpha", "Beta", "Gamma"]

    def test_a_replanned_milestone_replaces_its_row(self, agent, tmp_path):
        agent._archive_lse_inputs([(4, "Alpha", "x"), (5, "Beta", "x")], "P", {}, 4, tmp_path)
        agent._archive_lse_inputs([(5, "Beta again", "x")], "P", {}, 5, tmp_path)
        rows = [row.split(" | ")[:2] for row in _idx_lines(tmp_path)[2:]]
        assert rows == [["| 4", "Alpha"], ["| 5", "Beta again"]]

    def test_rows_sort_numerically(self, agent, tmp_path):
        agent._archive_lse_inputs([(10, "Ten", "x")], "P", {}, 10, tmp_path)
        agent._archive_lse_inputs([(9, "Nine", "x")], "P", {}, 9, tmp_path)
        assert [row.split(" | ")[0] for row in _idx_lines(tmp_path)[2:]] == ["| 9", "| 10"]

    def test_counts_are_grouped(self, agent, tmp_path):
        with patch.object(agent, "_render_milestone_prompt", return_value=("s", "h" * 1234)):
            agent._archive_lse_inputs([(1, "T", "d")], "P", {0: "e" * 1500}, 1, tmp_path)
        assert _idx_lines(tmp_path)[2].split(" | ")[3:5] == ["1,234", "1,500"]

    def test_model_cell_is_the_bound_model(self, agent, tmp_path):
        agent._archive_lse_inputs([(1, "T", "d")], "P", {}, 1, tmp_path)
        assert _idx_lines(tmp_path)[2].split(" | ")[2] == "gemini-test"

    def test_letter_suffix_distinct_and_repeats_listed_once(self, agent, tmp_path):
        excerpt = "## 5.3\nx\n## 5.3b\ny\n### 5.3\nz\n```\n## 9\n```\n"
        agent._archive_lse_inputs([(1, "T", "d")], "P", {0: excerpt}, 1, tmp_path)
        assert _idx_lines(tmp_path)[2].endswith(" | 5.3, 5.3b |")

    def test_index_row_pattern_is_literal(self):
        assert engineering._INDEX_ROW_RE.match("| 12 | x")
        assert not engineering._INDEX_ROW_RE.match("|12 | x")
        assert not engineering._INDEX_ROW_RE.match("|  12 | x")


class TestComposer:
    async def test_generate_milestone_is_a_thin_composer(self, agent):
        agent._render_milestone_prompt = MagicMock(return_value=("S", "H"))
        agent._generate_with_retry = AsyncMock(return_value="CONTENT")
        assert await agent._generate_milestone(3, "T", "D", "P", contract_excerpt="X") == (3, "CONTENT")
        agent._render_milestone_prompt.assert_called_once_with(3, "T", "D", "P", contract_excerpt="X")
        agent._generate_with_retry.assert_awaited_once_with(("S", "H"), 3)

    async def test_default_excerpt_is_an_empty_string(self, agent):
        agent._render_milestone_prompt = MagicMock(return_value=("S", "H"))
        agent._generate_with_retry = AsyncMock(return_value="C")
        await agent._generate_milestone(1, "T", "D", "P")
        assert agent._render_milestone_prompt.call_args.kwargs == {"contract_excerpt": ""}


def _plan_entries(n, start=1):
    return [(start + i, f"T{i}", f"D{i}") for i in range(n)]


class TestPhase2Generation:
    async def test_one_response_per_milestone_is_written_byte_for_byte(self, agent, tmp_path):
        bodies = {6: "### Milestone 6: A\n\nx\n### Milestone 99: Decoy\n\ny", 7: "### Milestone 7: B\nz\n"}
        agent._generate_with_retry = AsyncMock(side_effect=lambda prompt, n: bodies[n])
        results = await agent._run_phase2_generation(_plan_entries(2, 6), "P", {}, 6, tmp_path)
        assert agent._generate_with_retry.await_count == 2
        assert len(results) == 2
        for n in (6, 7):
            written = (tmp_path / ".ai" / "milestones" / f"MILESTONE_{n}.md").read_text(encoding="utf-8")
            assert written == bodies[n]

    async def test_archive_runs_before_any_generation(self, agent, tmp_path):
        agent._generate_milestone = AsyncMock(side_effect=RuntimeError("no"))
        with pytest.raises(RuntimeError):
            await agent._run_phase2_generation(_plan_entries(2, 1), "P", {}, 1, tmp_path)
        syn = tmp_path / ".ai" / "synthesis"
        assert (syn / "MILESTONE_1.prompt.md").exists() and (syn / "MILESTONE_2.prompt.md").exists()
        assert (syn / "SYSTEM.md").exists()

    async def test_archive_call_is_positional(self, agent, tmp_path):
        agent._archive_lse_inputs = MagicMock()
        agent._generate_milestone = AsyncMock(return_value=(1, "### Milestone 1: x\n"))
        entries = _plan_entries(1)
        await agent._run_phase2_generation(entries, "P", {0: "e"}, 1, tmp_path)
        agent._archive_lse_inputs.assert_called_once_with(entries, "P", {0: "e"}, 1, tmp_path)

    async def test_gather_cancellation_removes_the_window_and_keeps_synthesis(self, agent, tmp_path):
        mdir = tmp_path / ".ai" / "milestones"
        mdir.mkdir(parents=True)
        (mdir / "MILESTONE_1.md").write_text("keep", encoding="utf-8")

        async def comp(num, *a, **k):
            if num == 3:
                raise asyncio.CancelledError()
            return (num, f"### Milestone {num}: x\n")

        agent._generate_milestone = AsyncMock(side_effect=comp)
        with pytest.raises(RuntimeError) as info:
            await agent._run_phase2_generation(_plan_entries(2, 2), "P", {}, 2, tmp_path)
        text = str(info.value)
        assert "Incomplete milestone generation: 1/2 succeeded. Missing milestones: [3]." in text
        assert "Errors: ['CancelledError: ']" in text
        assert sorted(p.name for p in mdir.glob("*.md")) == ["MILESTONE_1.md"]
        assert (tmp_path / ".ai" / "synthesis" / "MILESTONE_2.prompt.md").exists()

    async def test_invalid_result_shape_is_reported(self, agent, tmp_path):
        agent._generate_milestone = AsyncMock(side_effect=[(1, "x"), "bad"])
        with pytest.raises(RuntimeError) as info:
            await agent._run_phase2_generation(_plan_entries(2), "P", {}, 1, tmp_path)
        assert "Errors: [\"invalid result shape: 'bad'\"]" in str(info.value)

    async def test_failed_generation_writes_nothing(self, agent, tmp_path):
        agent._generate_milestone = AsyncMock(side_effect=[(1, "### Milestone 1: x\n"), ValueError("v")])
        spy = MagicMock(wraps=agent._write_milestone)
        agent._write_milestone = spy
        with pytest.raises(RuntimeError, match="Incomplete milestone generation"):
            await agent._run_phase2_generation(_plan_entries(2), "P", {}, 1, tmp_path)
        spy.assert_not_called()

    @pytest.mark.parametrize("exc", [OSError("disk"), KeyboardInterrupt()])
    async def test_a_failed_write_removes_the_window(self, agent, tmp_path, exc):
        mdir = tmp_path / ".ai" / "milestones"
        mdir.mkdir(parents=True)
        (mdir / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        real = agent._write_milestone

        def write(num, content, root):
            if num == 3:
                raise exc
            return real(num, content, root)

        agent._write_milestone = write
        agent._generate_milestone = AsyncMock(
            side_effect=lambda n, *a, **k: (n, f"### Milestone {n}: x\n")
        )
        with pytest.raises(type(exc)) as info:
            await agent._run_phase2_generation(_plan_entries(3, 2), "P", {}, 2, tmp_path)
        assert info.value is exc
        assert sorted(p.name for p in mdir.glob("*.md")) == ["MILESTONE_1.md"]
        assert (mdir / "MILESTONE_1.md").read_text(encoding="utf-8") == "keep"

    async def test_unlink_oserror_does_not_mask_the_original(self, agent, tmp_path, caplog):
        mdir = tmp_path / ".ai" / "milestones"
        real = agent._write_milestone

        def write(num, content, root):
            if num == 3:
                raise KeyboardInterrupt()
            return real(num, content, root)

        agent._write_milestone = write
        agent._generate_milestone = AsyncMock(
            side_effect=lambda n, *a, **k: (n, f"### Milestone {n}: x\n")
        )
        first = mdir / "MILESTONE_1.md"
        real_unlink = Path.unlink

        def unlink(self, missing_ok=False):
            if self == first:
                raise OSError("busy")
            return real_unlink(self, missing_ok=missing_ok)

        with caplog.at_level(logging.WARNING, logger=engineering.__name__), \
                patch.object(Path, "unlink", unlink):
            with pytest.raises(KeyboardInterrupt):
                await agent._run_phase2_generation(_plan_entries(3), "P", {}, 1, tmp_path)
        assert not (mdir / "MILESTONE_2.md").exists()
        assert _msgs(caplog) == []


class TestCheckPhase2Results:
    def test_near_misses_do_not_satisfy_the_window(self, agent, tmp_path):
        mdir = tmp_path / ".ai" / "milestones"
        mdir.mkdir(parents=True)
        for name in ("MILESTONE_3_old.md", "MILESTONE_3x.md", "MILESTONE_3.md.bak",
                     "MILESTONE_PLAN_SD_03a_Planning_Engine.md"):
            (mdir / name).write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError, match=re.escape("Missing expected milestone files: {3}")):
            agent._check_phase2_results([], _plan_entries(1), 3, tmp_path)

    def test_complete_window_passes(self, agent, tmp_path):
        mdir = tmp_path / ".ai" / "milestones"
        mdir.mkdir(parents=True)
        for n in (2, 3):
            (mdir / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        assert agent._check_phase2_results([], _plan_entries(2), 2, tmp_path) is None

    def test_a_missing_window_file_removes_the_rest(self, agent, tmp_path):
        mdir = tmp_path / ".ai" / "milestones"
        mdir.mkdir(parents=True)
        (mdir / "MILESTONE_1.md").write_text("x", encoding="utf-8")
        (mdir / "MILESTONE_2.md").write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError, match=re.escape("{3}")):
            agent._check_phase2_results([], _plan_entries(2), 2, tmp_path)
        assert sorted(p.name for p in mdir.glob("*.md")) == ["MILESTONE_1.md"]


_CONTRACT = "## 1\nGLOBAL-MARK\n## 2\nALPHA-MARK\n## 3\nBETA-MARK\n## 4\nUNMAPPED-MARK\n"
_OFFSET_GOLDEN = (
    "**Global sections:** §1\n\n"
    "20. **M1 - Alpha**: scope (Covers Contract §2)\n"
    "21. **M2 - Beta**: scope (Covers Contract §3)\n"
)


class TestExecuteInputs:
    @pytest.mark.parametrize("key", ["directive", "project_context"])
    @pytest.mark.parametrize("value", [None, ""])
    async def test_missing_or_empty_required_key_raises(self, agent, tmp_path, key, value):
        mocks = _siblings(agent)
        state = _state(tmp_path)
        state[key] = value
        with pytest.raises(ValueError) as info:
            await agent.execute(state)
        assert str(info.value) == f"LSEAgent.execute requires state['{key}'] to be present and non-empty."
        del state[key]
        with pytest.raises(ValueError):
            await agent.execute(state)
        agent._derive_stage65_sidecars.assert_not_called()
        mocks["_finalize_plan"].assert_not_called()

    async def test_both_keys_empty_and_absent(self, agent):
        with pytest.raises(ValueError):
            await agent.execute({"directive": "", "project_context": ""})
        with pytest.raises(ValueError):
            await agent.execute({})

    @pytest.mark.parametrize("metadata", [None, {}])
    async def test_execute_binds_directive_path_fail_loud_before_any_sibling(self, agent, tmp_path, metadata):
        _siblings(agent)
        state = _state(tmp_path)
        if metadata is None:
            del state["metadata"]
        else:
            state["metadata"] = metadata
        with pytest.raises(KeyError):
            await agent.execute(state)
        agent._derive_stage65_sidecars.assert_not_called()

    async def test_duplicate_ordinal_raises_before_generation(self, agent, tmp_path):
        mocks = _siblings(agent)
        calls = _composer(agent)
        with patch.object(engineering, "_parse_plan", return_value=[(1, "A", "a"), (1, "B", "b")]):
            with pytest.raises(RuntimeError, match="Duplicate milestone ordinal 1 in the parsed plan"):
                await agent.execute(_state(tmp_path))
        assert agent._generate_milestone.call_count == 0 and calls == []
        mocks["_run_phase2_generation"].assert_not_called()
        mocks["_compute_scope_map"].assert_not_called()
        mocks["_finalize_plan"].assert_not_called()


class TestExecuteWiring:
    async def test_check_is_called_once_with_the_real_values(self, agent, tmp_path):
        mocks = _siblings(agent, start=9)
        state = _state(tmp_path)
        await agent.execute(state)
        entries = mocks["_run_phase2_generation"].call_args.args[0]
        mocks["_check_phase2_results"].assert_called_once_with(["res"], entries, 9, state["project_context"])
        mocks["_run_phase2_generation"].assert_awaited_once_with(
            entries, _PLAN2, {0: "", 1: ""}, 9, state["project_context"]
        )
        mocks["_finalize_plan"].assert_called_once_with(
            entries, _PLAN2, state["project_context"], str(_paths(tmp_path)[1])
        )

    async def test_return_contract_and_state_untouched(self, agent, tmp_path):
        _siblings(agent, start=6)
        state = _state(tmp_path)
        before = dict(state)
        result = await agent.execute(state)
        root = Path(state["project_context"])
        assert result == {
            "agent_name": "lead_systems_engineer",
            "milestones_content": [
                str((root / ".ai" / "milestones" / f"MILESTONE_{n}.md").resolve()) for n in (6, 7)
            ],
        }
        assert state == before and "milestones_content" not in state

    async def test_post_step_9_sweep_order_and_lse_wrote_last(self, agent, tmp_path, caplog):
        _derive(agent, "", "", _PLAN2)
        _composer(agent)
        order = []
        for name in _SWEEPS:
            real = getattr(agent, name)

            def spy(*a, _real=real, _name=name, **k):
                order.append(_name)
                return _real(*a, **k)

            setattr(agent, name, spy)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent.execute(_state(tmp_path))
        assert order == list(_SWEEPS)
        assert [r.getMessage() for r in _records(caplog, "LSE wrote")] == [
            "LSE wrote 2 milestone file(s) starting at MILESTONE_1.md."
        ]
        assert caplog.records[-1].getMessage().startswith("LSE wrote")

    async def test_failed_gather_logs_no_lse_wrote(self, agent, tmp_path, caplog):
        _derive(agent, "", "", _PLAN2)
        agent._generate_milestone = AsyncMock(side_effect=RuntimeError("x"))
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            with pytest.raises(RuntimeError):
                await agent.execute(_state(tmp_path))
        assert _records(caplog, "LSE wrote") == []

    async def test_a_missing_window_file_stops_before_lse_wrote(self, agent, tmp_path, caplog):
        mocks = _siblings(agent, start=1)
        _mdir_of(tmp_path)
        agent._check_phase2_results = type(agent)._check_phase2_results.__get__(agent)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            with pytest.raises(RuntimeError, match="Missing expected milestone files"):
                await agent.execute(_state(tmp_path))
        assert _records(caplog, "LSE wrote") == []
        mocks["_append_carries"].assert_not_called()

    async def test_append_carries_failure_logs_no_lse_wrote(self, agent, tmp_path, caplog):
        mocks = _siblings(agent)
        mocks["_append_carries"].side_effect = RuntimeError("no append")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            with pytest.raises(RuntimeError, match="no append"):
                await agent.execute(_state(tmp_path))
        assert _records(caplog, "LSE wrote") == []


class TestExecuteScopingAndRekey:
    async def test_execute_renumbering_really_ran_on_the_offset_golden(self, agent, tmp_path):
        mdir = _mdir_of(tmp_path)
        (mdir / "MILESTONE_5.md").write_text("earlier", encoding="utf-8")
        _derive(agent, _CONTRACT, _OFFSET_GOLDEN)
        calls = _composer(agent)
        result = await agent.execute(_state(tmp_path))
        got = dict(calls)
        assert set(got) == {6, 7}
        assert "ALPHA-MARK" in got[6] and "BETA-MARK" not in got[6]
        assert "BETA-MARK" in got[7] and "ALPHA-MARK" not in got[7]
        assert "GLOBAL-MARK" in got[6] and "GLOBAL-MARK" in got[7]
        assert "UNMAPPED-MARK" not in got[6] and "UNMAPPED-MARK" not in got[7]
        assert result["milestones_content"] == [
            str((mdir / f"MILESTONE_{n}.md").resolve()) for n in (6, 7)
        ]
        assert (mdir / "MILESTONE_5.md").read_text(encoding="utf-8") == "earlier"
        assert (mdir / "MILESTONE_6.md").read_text(encoding="utf-8").startswith("### Milestone 6: T6\n\nbody\n")

    async def test_a_bullet_without_a_coverage_map_does_not_shift_later_excerpts(self, agent, tmp_path):
        golden = (
            "**Global sections:** §1\n\n"
            "1. **M1 - A**: s (Covers Contract §2)\n"
            "2. **M2 - B**: s\n"
            "3. **M3 - C**: s (Covers Contract §3)\n"
        )
        _derive(agent, _CONTRACT, golden)
        calls = _composer(agent)
        await agent.execute(_state(tmp_path))
        got = dict(calls)
        assert "ALPHA-MARK" in got[1]
        assert got[2] == ""
        assert "BETA-MARK" in got[3] and "ALPHA-MARK" not in got[3]


_NESTED = "## 1\nG\n## 4\nfour\n### 4.1\nfour-one\n#### 4.1.1\nfour-one-one\n### 4.2\nfour-two\n"


def _golden_with(extra="", covers="§1"):
    return f"**Global sections:** §1\n{extra}\n1. **M1 - A**: s (Covers Contract {covers})\n"


async def _cov_warnings(agent, tmp_path, caplog, contract, golden):
    _derive(agent, contract, golden)
    _composer(agent)
    with caplog.at_level(logging.WARNING, logger=engineering.__name__):
        await agent.execute(_state(tmp_path))
    return [m for m in _msgs(caplog) if m.startswith("contract sections in no milestone slice")]


def _dark(ids):
    return f"contract sections in no milestone slice: {ids} — prescription the LSE will never see"


class TestCoverageCompleteness:
    async def test_uncovered_sections_use_ancestor_and_descendant_closure(self, agent, tmp_path, caplog):
        golden = "**Global sections:** §1\n\n1. **M1 - A**: s (Covers Contract §4.1)\n"
        got = await _cov_warnings(agent, tmp_path, caplog, _NESTED, golden)
        assert got == [_dark(['4.2'])]

    async def test_uncovered_sections_skipped_when_nothing_was_sliced(self, agent, tmp_path, caplog):
        assert await _cov_warnings(agent, tmp_path, caplog, _NESTED, "1. **M1 - A**: s\n") == []

    async def test_a_fully_covered_contract_logs_no_uncovered_sections(self, agent, tmp_path, caplog):
        golden = "**Global sections:** §1\n\n1. **M1 - A**: s (Covers Contract §4)\n"
        assert await _cov_warnings(agent, tmp_path, caplog, _NESTED, golden) == []

    @pytest.mark.parametrize(
        "gate",
        [
            "**Gate sections:**\n4 and 4.1 are described below",
            "```\n**Gate sections:** §4\n```",
            "**Gate sections:** `§4`",
        ],
    )
    async def test_a_gate_line_that_names_no_gate_exempts_nothing(self, agent, tmp_path, caplog, gate):
        got = await _cov_warnings(agent, tmp_path, caplog, _NESTED, _golden_with(gate + "\n"))
        assert got == [_dark(['4', '4.1', '4.1.1', '4.2'])]

    async def test_gate_section_and_descendants_are_exempt(self, agent, tmp_path, caplog):
        got = await _cov_warnings(
            agent, tmp_path, caplog, _NESTED, _golden_with("**Gate sections:** §4.1\n")
        )
        assert got == [_dark(['4', '4.2'])]

    async def test_gate_section_is_not_sliced_into_a_covered_sibling(self, agent, tmp_path, caplog):
        contract = "## 1\nG\n## 7\nseven\n### 7.1\nSEVEN-ONE\n### 7.2\nSEVEN-TWO\n#### 7.2.1\nSEVEN-TWO-ONE\n"
        golden = _golden_with("**Gate sections:** §7.2\n", covers="§7.1")
        _derive(agent, contract, golden)
        calls = _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            await agent.execute(_state(tmp_path))
        assert [m for m in _msgs(caplog) if "no milestone slice" in m] == []
        assert "SEVEN-ONE" in calls[0][1] and "SEVEN-TWO" not in calls[0][1]

    async def test_gate_range_expands(self, agent, tmp_path, caplog):
        contract = "## 1\nG\n## 7\ns\n### 7.1\na\n### 7.2\nb\n### 7.3\nc\n### 7.4\nd\n"
        got = await _cov_warnings(
            agent, tmp_path, caplog, contract, _golden_with("**Gate sections:** §7.1–7.3\n")
        )
        assert got == [_dark(['7', '7.4'])]


class TestExecuteSweeps:
    async def test_strip_casualty_in_an_unlisted_contract_section_warns_once(self, agent, tmp_path, caplog):
        literal = 're.compile(r"@' + 'produces:x"'
        contract = f"## 1\nG\n## 2\nUse {literal}) here\n## 3\nz\n"
        golden = "**Global sections:** §1\n\n1. **M1 - A**: s (Covers Contract §3)\n"
        _derive(agent, contract, golden)
        _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            await agent.execute(_state(tmp_path))
        hits = [m for m in _msgs(caplog) if m.startswith("The @produces strip alters")]
        assert hits == [
            "The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {literal}"
        ]

    async def test_absence_placeholder_and_scoped_warnings_are_logged_in_full(self, agent, tmp_path, caplog):
        lines = [
            "Test asserts NotImplementedError is raised.",
            "The module contains no stubs.",
            "Then verify no stubs for later milestones.",
        ]
        body = "### Milestone 1: T\n\n" + "\n".join(lines) + "\n"
        _derive(agent, "", "", "1. **M1 - A**: s")
        _composer(agent, body=lambda n: body)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            await agent.execute(_state(tmp_path))
        msgs = _msgs(caplog)
        assert (
            "Milestone 1 pins a placeholder body to NotImplementedError (the milestone that fills it "
            "in will break the test): Test asserts NotImplementedError is raised." in msgs
        )
        assert (
            "Milestone 1 prescribes an absence without the inspection-only marker (a test may assert "
            "a later method is absent): The module contains no stubs." in msgs
        )
        assert (
            "Milestone 1 verifies a scoped absence (test it behaviourally; a source grep breaks when "
            "a later milestone uses the name for another purpose): Then verify no stubs for later milestones."
            in msgs
        )

    async def test_negated_phrase_sweep_receives_the_golden_bullet(self, agent, tmp_path, caplog):
        golden = "1. **M1 - A**: NOT the earliest of the three.\n"
        body = "### Milestone 1: T\n\nIt runs to the earliest of: a.\n"
        _derive(agent, "", golden)
        _composer(agent, body=lambda n: body)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            await agent.execute(_state(tmp_path))
        assert (
            "Milestone 1 states un-negated a phrase its directive text states only after NOT, "
            "NEVER or (not (check the line keeps the directive's polarity): line 3: the earliest of"
            in _msgs(caplog)
        )

    async def test_contradicted_signature_sweep_receives_the_whole_contract(self, agent, tmp_path, caplog):
        contract = "## 1\nStates `def run_it(x) -> int` here.\n"
        body = "### Milestone 1: T\n\nWrite `def run_it(x) -> str`.\n"
        _derive(agent, contract, "1. **M1 - A**: s\n")
        _composer(agent, body=lambda n: body)
        with caplog.at_level(logging.WARNING, logger=engineering.__name__):
            await agent.execute(_state(tmp_path))
        assert (
            "Milestone 1 gives run_it a return type the directive text never states for it "
            "(it states int): line 3: -> str" in _msgs(caplog)
        )

    async def test_carried_text_appended_to_the_window_only(self, agent, tmp_path, caplog):
        mdir = _mdir_of(tmp_path)
        for n in range(1, 6):
            (mdir / f"MILESTONE_{n}.md").write_text(f"old {n}", encoding="utf-8")
        golden = "1. **M1 - A**: s\n2. **M2 - B**: s\n"
        _derive(agent, "", golden, golden)
        _composer(agent)
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            await agent.execute(_state(tmp_path))
        assert (mdir / "MILESTONE_5.md").read_text(encoding="utf-8") == "old 5"
        assert (mdir / "MILESTONE_6.md").read_text(encoding="utf-8").startswith("### Milestone 6: T6")
