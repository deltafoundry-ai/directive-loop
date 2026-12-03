import asyncio
import ast
import inspect
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.core.agents.engineering as engineering
from app.core.agents.engineering import (
    LSEAgent,
    _extract_golden_path,
    _COVERAGE_MAP_RE,
    _RANGE_DASH_RE,
    _normalize_section_id,
    _parse_plan,
    _tokenize_sections,
)

PERSONA_TEXT = "You are the Lead Systems Engineer."


@pytest.fixture
def blueprints(tmp_path, monkeypatch):
    personas = tmp_path / "blueprints" / "personas"
    personas.mkdir(parents=True)
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text(PERSONA_TEXT, encoding="utf-8")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path / "blueprints"))
    return tmp_path / "blueprints"


@pytest.fixture
def factory(monkeypatch):
    client = MagicMock()
    client.generate = AsyncMock(return_value=SimpleNamespace(text="1. A — a"))
    create = MagicMock(return_value=client)
    monkeypatch.setattr(engineering.llm_factory, "create_llm_client", create)
    monkeypatch.setattr(engineering, "get_default_gemini_model", lambda: "gemini-test")
    return create


@pytest.fixture
def agent(blueprints, factory):
    return LSEAgent()


class TestConstruction:
    def test_factory_called_once_with_exact_kwargs(self, blueprints, factory):
        agent = LSEAgent()
        factory.assert_called_once_with(
            provider="google", model="gemini-test", max_output_tokens=65536
        )
        assert agent._model == "gemini-test"
        assert agent._llm is factory.return_value
        assert agent._persona == PERSONA_TEXT

    def test_llm_config_not_passed_to_factory(self, blueprints, factory):
        LSEAgent(llm_config={"temperature": 0.1})
        assert set(factory.call_args.kwargs) == {"provider", "model", "max_output_tokens"}

    def test_missing_model_propagates_value_error(self, blueprints, factory, monkeypatch):
        def boom():
            raise ValueError("missing gemini_model")

        monkeypatch.setattr(engineering, "get_default_gemini_model", boom)
        with pytest.raises(ValueError):
            LSEAgent()

    def test_module_logger_is_name_derived(self):
        assert engineering.logger.name == engineering.__name__

    def test_exported_from_core(self):
        from app.core import LSEAgent as exported

        assert exported is LSEAgent


class TestPersonaLoading:
    def test_missing_persona_raises_naming_path(self, tmp_path, factory, monkeypatch):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
        expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"
        with pytest.raises(RuntimeError) as exc:
            LSEAgent()
        assert str(exc.value).startswith(f"LSE persona file not found: {expected}")

    def test_missing_persona_via_patched_resolver(self, tmp_path, factory, monkeypatch):
        monkeypatch.setattr(engineering, "resolve_blueprints_dir", lambda: tmp_path)
        with pytest.raises(RuntimeError, match="LSE persona file not found:"):
            LSEAgent()

    def test_persona_load_ast_single_exit(self):
        tree = ast.parse(inspect.getsource(engineering._load_lse_persona))
        nodes = list(ast.walk(tree))
        assert sum(isinstance(n, ast.Return) for n in nodes) == 1
        assert sum(isinstance(n, ast.Raise) for n in nodes) == 1

    def test_no_placeholder_function_bodies(self):
        tree = ast.parse(inspect.getsource(engineering))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = list(node.body)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body = body[1:]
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
                        and "NotImplementedError" in ast.dump(body[0])
                    )
                )
            )
            assert not placeholder, node.name


class TestSharedHelpers:
    def test_directive_path(self, agent):
        state = {"metadata": {"directive_path": "/x/y/d.md"}}
        assert agent._directive_path(state) == Path("/x/y/d.md")

    def test_sidecar(self, agent):
        assert agent._sidecar(Path("/x/y/d.md"), ".plan.json") == Path("/x/y/d.plan.json")

    def test_normalize_section_id(self):
        assert _normalize_section_id(" § 4.7.1 ") == "4.7.1"
        assert _normalize_section_id("4.7.1") == "4.7.1"
        assert _normalize_section_id("§4.3") == "4.3"


class TestGeneratePlan:
    async def test_prompt_assembly_three_sections_in_order(self, agent):
        text = await agent._generate_plan({"directive": "DIRECTIVE BODY", "metadata": {}})
        assert text == "1. A — a"
        system, human = agent._llm.generate.call_args.args
        assert system == PERSONA_TEXT
        positions = [
            human.index("# Directive Content"),
            human.index("# Supplementary Context"),
            human.index("# Output Instructions"),
        ]
        assert positions == sorted(positions)
        assert "DIRECTIVE BODY" in human
        assert engineering._PLANNING_FORMAT_OVERRIDE in human
        assert "List each milestone as: N. **MN - Title**: Brief description of scope." in human
        assert human.count("\n# ") + human.startswith("# ") == 3

    async def test_logs_planning_mode_at_info(self, agent, caplog):
        with caplog.at_level(logging.INFO):
            await agent._generate_plan({"directive": "d", "metadata": {}})
        records = [
            r for r in caplog.records
            if r.getMessage() == "Generating milestone plan in planning mode."
        ]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].name == engineering.__name__


class TestExtractGoldenPath:
    def test_missing_wisdom(self):
        assert _extract_golden_path("# T\n### Golden Path\nbody\n") is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Next\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_h1_ends_golden_path(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n"
        assert _extract_golden_path(text) == "body"

    def test_h2_and_h3_end_golden_path(self):
        base = "## Distilled Wisdom\n### Golden Path\nbody\n"
        assert _extract_golden_path(base + "### Other\nx\n") == "body"
        assert _extract_golden_path(base + "## Other\nx\n") == "body"

    def test_heading_immediately_after_golden_path_is_boundary(self):
        text = "## Distilled Wisdom\n### Golden Path\n### Other\nx\n"
        assert _extract_golden_path(text) is None

    def test_prefix_match_on_headings(self):
        text = "## Distilled Wisdom (v2)\n### Golden Path: steps\n1. one\n"
        assert _extract_golden_path(text) == "1. one"

    def test_golden_path_outside_wisdom_ignored(self):
        text = "## Distilled Wisdom\nprose\n## Other\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_no_golden_path_in_wisdom(self):
        assert _extract_golden_path("## Distilled Wisdom\nprose\n") is None


class TestParsePlan:
    def test_em_dash(self):
        assert _parse_plan("1. Title — Scope") == [(1, "Title", "Scope")]

    def test_en_dash(self):
        assert _parse_plan("2. Title – Scope") == [(2, "Title", "Scope")]

    def test_colon_space(self):
        assert _parse_plan("3. Title: Scope") == [(3, "Title", "Scope")]

    def test_first_separator_only(self):
        assert _parse_plan("1. A: b: c — d") == [(1, "A", "b: c — d")]

    def test_bold_wrapped_separator(self):
        text = "12. **M12 - Derive: Sidecars and routing.**"
        assert _parse_plan(text) == [(12, "M12 - Derive", "Sidecars and routing.")]

    def test_bold_title_then_colon(self):
        text = "1. **M1 - Title**: Brief scope."
        assert _parse_plan(text) == [(1, "M1 - Title", "Brief scope.")]

    def test_no_separator(self):
        assert _parse_plan("4. Just a title") == [(4, "Just a title", "")]

    def test_leading_marker_strip(self):
        text = "-1. A — a\n**2. B** — b\n- 3. C — c"
        assert _parse_plan(text) == [(3, "C", "c")]

    def test_star_marker_strip(self):
        assert _parse_plan("* 5. E — e") == [(5, "E", "e")]

    def test_indented_sublist_not_extracted(self):
        text = "1. A — a\n   2. nested — x\n\t3. tab — y\n  - 4. dash — z\n5. B — b"
        assert _parse_plan(text) == [(1, "A", "a"), (5, "B", "b")]

    def test_empty_and_prose(self):
        assert _parse_plan("") == []
        assert _parse_plan("Here is the plan:\n\nnothing numbered") == []


# ---------------------------------------------------------------------------
# M11: _render_milestone_prompt, _PROMPT_CONTRACT, _strip_produces_tags
# ---------------------------------------------------------------------------

TAG = "@" "produces:"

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

EXPECTED_PRECEDENCE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)


class TestPromptContract:
    def test_prompt_contract_literal(self):
        assert engineering._PROMPT_CONTRACT == EXPECTED_PROMPT_CONTRACT

    def test_precedence_rule_literal(self):
        assert engineering._PRECEDENCE_RULE == EXPECTED_PRECEDENCE

    @pytest.mark.parametrize(
        "surface,clause",
        [
            ("Acceptance-criteria lists (§7.1)", "do NOT rewrite them into new per-milestone criteria"),
            ("Numbered case-ladders", "do NOT merge branches whose outcomes coincide"),
            ("Test-coverage enumerations", "do NOT compress it to a sentence"),
            ("Tables and file inventories", "reproduce EVERY ROW, even when only VERIFYING the listed items"),
        ],
    )
    def test_arity_surface_line(self, surface, clause):
        lines = [
            ln for ln in engineering._PROMPT_CONTRACT.splitlines()
            if ln.startswith("- ") and surface in ln
        ]
        assert len(lines) == 1
        assert clause in lines[0]


class TestRenderMilestonePrompt:
    def test_critical_blocks_and_bodies(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "plan")
        for header in (
            "## VERBATIM FIDELITY (CRITICAL)",
            "## AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
            "## BINARY PROHIBITION SURFACES (CRITICAL)",
            "## ENUMERATION-ARITY PRESERVATION (CRITICAL)",
        ):
            assert header in content
        for body in (
            "exception class names",
            "amendment provenance",
            "rejected alternative",
            "Acceptance-criteria lists (§7.1)",
            "Numbered case-ladders",
            "Test-coverage enumerations",
            "Tables and file inventories",
        ):
            assert body in content
        assert content.endswith(engineering._PROMPT_CONTRACT)

    def test_system_is_persona(self, agent):
        system, _ = agent._render_milestone_prompt(1, "T", "D", "plan")
        assert system == PERSONA_TEXT

    def test_layout_with_excerpt(self, agent):
        system, content = agent._render_milestone_prompt(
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
            "```markdown\nEXCERPT BODY\n```\n\n"
            + EXPECTED_PRECEDENCE + "\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (Title).\n\n"
            + EXPECTED_PROMPT_CONTRACT
        )
        assert system == PERSONA_TEXT
        assert content == expected

    def test_layout_without_excerpt(self, agent):
        _, content = agent._render_milestone_prompt(2, "Title", "Desc", "PLAN BODY")
        expected = (
            "# Directive Content\n\n"
            "PLAN BODY\n\n"
            "# Supplementary Context\n\n"
            "Milestone Number: 2\n"
            "Milestone Title: Title\n"
            "Milestone Description: Desc\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 2 (Title).\n\n"
            + EXPECTED_PROMPT_CONTRACT
        )
        assert content == expected
        assert "## Contract" not in content
        assert "In-scope Contract Excerpt" not in content
        assert "```" not in content
        assert EXPECTED_PRECEDENCE not in content

    def test_plan_section_isolation(self, agent):
        header = "## VERBATIM FIDELITY (CRITICAL)"
        _, content = agent._render_milestone_prompt(1, "T", "D", f"intro\n{header}\nbody")
        plan_section = content[: content.index("# Supplementary Context")]
        assert plan_section.count(header) == 1
        assert content.count(header) == 2

    def test_tags_stripped_from_both_inputs(self, agent):
        _, content = agent._render_milestone_prompt(
            1, "T", "D", f"plan {TAG} SD-01/a rest", f"excerpt {TAG} SD-02/b tail"
        )
        assert "@" "produces" not in content
        assert "plan rest" in content
        assert "excerpt tail" in content

    def test_pure_no_llm_call(self, agent):
        agent._render_milestone_prompt(1, "T", "D", "p", "e")
        agent._llm.generate.assert_not_called()


class TestProducesTagRegex:
    def test_pattern_literal(self):
        assert engineering._PRODUCES_TAG_RE.pattern == r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"

    def test_sub(self):
        assert engineering._PRODUCES_TAG_RE.sub("", "x @" "produces: SD-03/x[1] y") == "x y"


class TestStripProducesTags:
    def test_no_tag_returns_untouched(self):
        text = "nothing here\n@incident: x\n"
        assert engineering._strip_produces_tags(text) is text

    @pytest.mark.parametrize(
        "text,keep",
        [
            (f"Use `foo(x)` {TAG} SD-01/a @incident: cde-41-6 sweep", "Use `foo(x)`"),
            (f"`{TAG} SD-02/b` The regex `^a$` stays @incident: i1", "The regex `^a$` stays"),
            (f"- @incident: i2 {TAG} SD-03/c raise ValueError", "raise ValueError"),
        ],
    )
    def test_fixture_a_inline_with_incident(self, text, keep):
        out = engineering._strip_produces_tags(text)
        assert "@" "produces" not in out
        assert "@incident:" in out
        assert keep in out

    def test_fixture_b_wrapped(self):
        text = f"Do X exactly. {TAG}\nSD-04/wrapped.id then Y stays."
        out = engineering._strip_produces_tags(text)
        assert "@" "produces" not in out
        assert "SD-04/wrapped.id" not in out
        assert "Do X exactly." in out
        assert "then Y stays." in out

    def test_fixture_c_code_span_colon_survives(self):
        text = f"Written as `{TAG}`\nthe prose continues here."
        out = engineering._strip_produces_tags(text)
        assert f"`{TAG}`" in out
        assert "the prose continues here." in out
        assert out == text

    def test_own_line_wrapped_tag(self):
        assert engineering._strip_produces_tags(f"text\n{TAG}\nSD-01/a\nmore") == "text\n\n\nmore"

    def test_empty_list_items_dropped(self):
        text = f"keep\n- {TAG} SD-01/a\n1. {TAG} SD-02/b\nend"
        assert engineering._strip_produces_tags(text) == "keep\nend"

    def test_wrapped_list_marker_survives(self):
        text = f"- {TAG}\nSD-03/x.y\nnext\n"
        assert engineering._strip_produces_tags(text) == "-\n\nnext\n"

    def test_trailing_newline_preserved(self):
        assert engineering._strip_produces_tags(f"a {TAG} SD-01/a b\n") == "a b\n"
        assert engineering._strip_produces_tags(f"a {TAG} SD-01/a b") == "a b"


EMBEDDED_DIRECTIVE = (
    "# Title\n\n## Distilled Wisdom\n\n### Golden Path\n\n1. Alpha — first\n2. Beta — second\n\n"
    "### Other\n\nx\n"
)
EMBEDDED_PLAN = "1. Alpha — first\n2. Beta — second"
PLAIN_DIRECTIVE = "# Title\n\nNo golden path here.\n"


def _state(path, directive=PLAIN_DIRECTIVE):
    return {"directive": directive, "metadata": {"directive_path": str(path)}}


def _stage_records(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Stage 6.5")]


class TestDeriveStage65Sidecars:
    async def test_missing_metadata_key_raises_value_error(self, agent):
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars({"directive": "text"})

    async def test_an_absent_directive_path_raises_before_any_tier(self, agent, caplog):
        agent._generate_plan = AsyncMock(return_value="plan")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            with pytest.raises(ValueError):
                await agent._derive_stage65_sidecars(
                    {"directive": EMBEDDED_DIRECTIVE, "metadata": {"directive_path": ""}}
                )
        agent._generate_plan.assert_not_called()
        assert _stage_records(caplog) == []

    async def test_missing_directive_key_raises_key_error(self, agent, tmp_path):
        with pytest.raises(KeyError):
            await agent._derive_stage65_sidecars(
                {"metadata": {"directive_path": str(tmp_path / "custom.md")}}
            )

    async def test_directive_content_shape_consumed_directly(self, agent, tmp_path):
        directive_path = tmp_path / "custom_directive.md"
        directive_path.write_text("FILE CONTENT NOT USED", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="plan")
        # A multi-line markdown body is not a usable path; it must be read as text only.
        result = await agent._derive_stage65_sidecars(
            _state(directive_path, EMBEDDED_DIRECTIVE + "x" * 5000)
        )
        assert result == ("", "", EMBEDDED_PLAN)
        agent._generate_plan.assert_not_called()

    async def test_d3_fail_loud_sd_class_missing_golden(self, agent, tmp_path, caplog):
        directive_path = tmp_path / "SD_03a_Test.md"
        agent._generate_plan = AsyncMock(return_value="plan")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            with pytest.raises(RuntimeError) as exc:
                await agent._derive_stage65_sidecars(_state(directive_path, EMBEDDED_DIRECTIVE))
        assert "SD_03a_Test.golden.md" in str(exc.value)
        assert "Framework Architect close packet" in str(exc.value)
        agent._generate_plan.assert_not_called()
        assert not any("Tier" in m for m in _stage_records(caplog))

    async def test_d3_fail_loud_stray_frozen_sidecar(self, agent, tmp_path):
        directive_path = tmp_path / "SD_03a_Test.md"
        (tmp_path / "SD_03a_Test.frozen.md").write_text("frozen", encoding="utf-8")
        with pytest.raises(RuntimeError) as exc:
            await agent._derive_stage65_sidecars(_state(directive_path))
        assert "SD_03a_Test.golden.md" in str(exc.value)
        assert "Framework Architect close packet" in str(exc.value)

    @pytest.mark.parametrize("stem", ["SD-DOCS", "custom_directive"])
    async def test_non_sd_class_falls_through_to_tier4_or_tier5(self, agent, tmp_path, stem):
        directive_path = tmp_path / f"{stem}.md"
        agent._generate_plan = AsyncMock(return_value="generated")
        assert await agent._derive_stage65_sidecars(
            _state(directive_path, EMBEDDED_DIRECTIVE)
        ) == ("", "", EMBEDDED_PLAN)
        assert await agent._derive_stage65_sidecars(_state(directive_path)) == (
            "",
            "",
            "generated",
        )

    async def test_tier3_golden_sidecar_routing_and_log(self, agent, tmp_path, caplog):
        directive_path = tmp_path / "SD_01_X.md"
        golden_path = tmp_path / "SD_01_X.golden.md"
        contract_path = tmp_path / "SD_01_X.contract.md"
        golden_path.write_text("GOLDEN", encoding="utf-8")
        contract_path.write_text("CONTRACT", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="plan")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            result = await agent._derive_stage65_sidecars(
                _state(directive_path, EMBEDDED_DIRECTIVE)
            )
        assert result == ("CONTRACT", "GOLDEN", "GOLDEN")
        records = _stage_records(caplog)
        assert f"Stage 6.5 Tier 3: routing on golden path sidecar {golden_path}." in records
        assert not any("Tier 4" in m or "Tier 5" in m for m in records)
        agent._generate_plan.assert_not_called()

    async def test_tier4_embedded_golden_path_routing_and_log(self, agent, tmp_path, caplog):
        directive_path = tmp_path / "custom_directive.md"
        agent._generate_plan = AsyncMock(return_value="plan")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            result = await agent._derive_stage65_sidecars(
                _state(directive_path, EMBEDDED_DIRECTIVE)
            )
        assert result == ("", "", EMBEDDED_PLAN)
        assert _stage_records(caplog) == [
            f"Stage 6.5 Tier 4: routing on the embedded Golden Path in {directive_path.name}."
        ]
        agent._generate_plan.assert_not_called()

    async def test_tier5_agile_plan_generation_and_log(self, agent, tmp_path, caplog):
        directive_path = tmp_path / "custom_directive.md"
        state = _state(directive_path)
        agent._generate_plan = AsyncMock(return_value="generated plan")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            result = await agent._derive_stage65_sidecars(state)
        assert result == ("", "", "generated plan")
        agent._generate_plan.assert_awaited_once_with(state)
        assert _stage_records(caplog) == [
            f"Stage 6.5 Tier 5: no golden path for {directive_path.name}; generating a plan."
        ]

    async def test_contract_sidecar_logged_when_present(self, agent, tmp_path, caplog):
        directive_path = tmp_path / "custom_directive.md"
        contract_path = tmp_path / "custom_directive.contract.md"
        agent._generate_plan = AsyncMock(return_value="plan")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            contract_text, _, _ = await agent._derive_stage65_sidecars(_state(directive_path))
        assert contract_text == ""
        assert not any("loaded contract sidecar" in m for m in _stage_records(caplog))

        contract_path.write_text("CONTRACT BODY", encoding="utf-8")
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            contract_text, _, _ = await agent._derive_stage65_sidecars(_state(directive_path))
        assert contract_text == "CONTRACT BODY"
        assert f"Stage 6.5: loaded contract sidecar {contract_path}." in _stage_records(caplog)

    async def test_non_sd_directive_with_contract_sidecar_returns_contract_on_tier5(
        self, agent, tmp_path
    ):
        directive_path = tmp_path / "SD-DOCS.md"
        (tmp_path / "SD-DOCS.contract.md").write_text("CONTRACT", encoding="utf-8")
        agent._generate_plan = AsyncMock(return_value="plan")
        assert await agent._derive_stage65_sidecars(_state(directive_path)) == (
            "CONTRACT",
            "",
            "plan",
        )

    @pytest.mark.parametrize("body", ["", "   \n\n  \t\n"])
    async def test_empty_embedded_golden_path_falls_through_to_tier5(
        self, agent, tmp_path, caplog, body
    ):
        directive_path = tmp_path / "custom_directive.md"
        directive = f"# T\n\n## Distilled Wisdom\n\n### Golden Path\n{body}\n### Other\n\nx\n"
        assert _extract_golden_path(directive) is None
        agent._generate_plan = AsyncMock(return_value="generated")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            result = await agent._derive_stage65_sidecars(_state(directive_path, directive))
        assert result == ("", "", "generated")
        records = _stage_records(caplog)
        assert any("Tier 5" in m for m in records)
        assert not any("Tier 4" in m for m in records)

    async def test_sidecar_utf8_encoding(self, agent, tmp_path, monkeypatch):
        directive_path = tmp_path / "SD_02_U.md"
        contract_text = "§4.3 — contract → rule"
        golden_text = "1. Étape § — golden → path"
        (tmp_path / "SD_02_U.contract.md").write_bytes(contract_text.encode("utf-8"))
        (tmp_path / "SD_02_U.golden.md").write_bytes(golden_text.encode("utf-8"))
        assert await agent._derive_stage65_sidecars(_state(directive_path)) == (
            contract_text,
            golden_text,
            golden_text,
        )


COVERS = "(Covers Contract {})"
NO_MAP_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 "
    "shape and injecting no contract excerpt. An unscoped whole-contract blob is "
    "not a substitute for a scoped one — add coverage maps to the golden path to "
    "enable scoping."
)


def _golden(globals_line: str, *payloads: str) -> str:
    lines = [f"**Global sections:** {globals_line}", ""]
    for i, payload in enumerate(payloads, start=1):
        lines.append(f"{i}. Bullet {i} {COVERS.format(payload)}")
    return "\n".join(lines)


def _messages(caplog, level=None):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == engineering.logger.name and (level is None or r.levelno == level)
    ]


class TestTokenizer:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("§4.7.1-4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.7.1–4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.7.1—4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4–6", ["4", "5", "6"]),
            ("§1-§3", ["1", "2", "3"]),
            ("§4.7.1-3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.8.1 + §4.8.2, §4.10", ["4.8.1", "4.8.2", "4.10"]),
            ("§4.6 + §4.7.1-4.7.3", ["4.6", "4.7.1", "4.7.2", "4.7.3"]),
        ],
    )
    def test_range_expansion(self, raw, expected):
        assert _tokenize_sections(raw) == expected

    def test_dash_class_constant(self):
        assert all(_RANGE_DASH_RE.fullmatch(c) for c in "-–—")

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("§4.7-§5.2", ["4.7", "5.2"]),
            ("§4-5.2", ["4", "5.2"]),
            ("§4.7.3-4.7.1", ["4.7.3", "4.7.1"]),
            ("§4.3.1-4.4", ["4.3.1", "4.4"]),
            ("§4.1-4.2-4.3", ["4.1", "4.2", "4.3"]),
            ("§4-", ["4"]),
            ("§4.1–§", ["4.1", ""]),
            ("§2 — always in scope", ["2", "always in scope"]),
            ("see note — later", ["see note", "later"]),
            ("§4.1 re-run", ["4.1 re", "run"]),
        ],
    )
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(self, raw, expected):
        assert _tokenize_sections(raw) == expected

    def test_empty_chunks_skipped(self):
        assert _tokenize_sections("§1 ++ , §2 ,") == ["1", "2"]


class TestComputeScopeMap:
    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(self, agent, caplog, contract):
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            assert agent._compute_scope_map([], contract, _golden("§1", "§2")) == {}
        assert _messages(caplog) == []

    def test_no_coverage_maps_falls_back_with_verbatim_warning(self, agent, caplog):
        golden = "1. Bullet (Covers Contract )\n"
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            assert agent._compute_scope_map([], "contract", golden) == {}
        assert _messages(caplog, logging.WARNING) == [NO_MAP_WARNING]

    def test_missing_globals_header_raises(self, agent):
        with pytest.raises(RuntimeError):
            agent._compute_scope_map([], "contract", "1. B (Covers Contract §2)")

    def test_only_first_globals_header_is_read(self, agent):
        golden = "**Global sections:** §1\n**Global sections:** §9\n1. B (Covers Contract §2)"
        assert agent._compute_scope_map([], "c", golden) == {1: ["1", "2"]}

    def test_per_milestone_scope_set_isolation(self, agent):
        golden = _golden("§1", "§4.1 + §4.2", "§5.1")
        result = agent._compute_scope_map([], "c", golden)
        assert result == {1: ["1", "4.1", "4.2"], 2: ["1", "5.1"]}

    def test_ordinal_is_golden_numbering(self, agent):
        golden = "**Global sections:** §1\n\n7. B (Covers Contract §2)\n3. C (Covers Contract §3)"
        assert agent._compute_scope_map([], "c", golden) == {7: ["1", "2"], 3: ["1", "3"]}

    def test_globals_plus_separator_leads_every_list(self, agent):
        result = agent._compute_scope_map(
            [], "c", _golden("§1 + §2", "§4.8.1 + §4.8.2, §4.10", "§7")
        )
        assert result[1] == ["1", "2", "4.8.1", "4.8.2", "4.10"]
        assert result[2] == ["1", "2", "7"]

    def test_coverage_map_plus_and_comma_separators(self, agent):
        result = agent._compute_scope_map([], "c", _golden("§1", "§4.8.1 + §4.8.2, §4.10"))
        assert result[1][1:] == ["4.8.1", "4.8.2", "4.10"]

    def test_plus_joining_plain_id_and_range(self, agent):
        result = agent._compute_scope_map([], "c", _golden("§0", "§4.6 + §4.7.1-4.7.3"))
        assert result[1][1:] == ["4.6", "4.7.1", "4.7.2", "4.7.3"]

    def test_ranged_globals_header_leads_every_list(self, agent):
        result = agent._compute_scope_map([], "c", _golden("§1-§3 + §6", "§8", "§9"))
        assert result[1][:4] == ["1", "2", "3", "6"]
        assert result[2][:4] == ["1", "2", "3", "6"]

    @pytest.mark.parametrize("dash", ["-", "–", "—"])
    def test_dash_forms_in_coverage_map(self, agent, dash):
        result = agent._compute_scope_map([], "c", _golden("§1", f"§4.7.1{dash}4.7.3"))
        assert result == {1: ["1", "4.7.1", "4.7.2", "4.7.3"]}

    def test_en_dash_separator(self, agent):
        result = agent._compute_scope_map([], "c", _golden("§1", "§4–6"))
        assert result == {1: ["1", "4", "5", "6"]}

    def test_em_dash_separator(self, agent):
        result = agent._compute_scope_map([], "c", _golden("§1", "§4.7.1—4.7.3"))
        assert result == {1: ["1", "4.7.1", "4.7.2", "4.7.3"]}

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(self, agent):
        golden = _golden("§5 + §2", "§9 + §2 + §3 + §9 + §1")
        assert agent._compute_scope_map([], "c", golden) == {1: ["5", "2", "9", "3", "1"]}

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(self, agent):
        golden = "**Global sections:** §1\n\n1. Bullet (Covers Contract\n   §4.1)\n"
        assert _COVERAGE_MAP_RE.search(golden) is not None
        assert agent._compute_scope_map([], "contract", golden) == {}

    def test_present_but_empty_coverage_map_gets_the_globals_only_list(self, agent):
        golden = "**Global sections:** §1\n\n1. Bullet (Covers Contract see note)\n"
        assert agent._compute_scope_map([], "c", golden) == {1: ["1"]}

    def test_bullet_without_marker_omitted_and_sticky_ordinal(self, agent):
        golden = (
            "**Global sections:** §1\n"
            "(Covers Contract §9)\n"
            "1. First\n"
            "   continued (Covers Contract §2)\n"
            "## Heading\n"
            "   more (Covers Contract §3)\n"
            "2. No marker here\n"
            "3. Third (Covers Contract §4)\n"
        )
        assert agent._compute_scope_map([], "c", golden) == {
            1: ["1", "2", "3"],
            3: ["1", "4"],
        }

    def test_empty_range_part_kept_as_empty_string(self, agent):
        result = agent._compute_scope_map([], "c", _golden("§1", "§4.1–§"))
        assert result == {1: ["1", "4.1", ""]}

    @pytest.mark.parametrize(
        "entries", [None, [5, ("x", 1)], [(1, "a"), 7, ("n/a",), []]]
    )
    def test_plan_entries_read_tolerantly(self, agent, entries):
        assert agent._compute_scope_map(entries, "c", _golden("§1", "§2")) == {1: ["1", "2"]}

    def test_logs_uncovered_plan_ordinals_in_plan_order(self, agent, caplog):
        entries = [(4, "d", ""), (1, "a", ""), (3, "c", ""), (2, "b", "")]
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            result = agent._compute_scope_map(entries, "c", _golden("§0", "§1", "§2", "§3"))
        assert set(result) == {1, 2, 3}
        assert _messages(caplog, logging.DEBUG) == [
            "Stage 6.5: plan entries [4] carry no coverage map and are generated "
            "from plan context alone."
        ]
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            agent._compute_scope_map(
                [(5, "", ""), (1, "", ""), (4, "", "")], "c", _golden("§1", "§2")
            )
        assert "plan entries [5, 4] carry" in _messages(caplog, logging.DEBUG)[0]

    def test_fully_covered_plan_logs_no_debug_line(self, agent, caplog):
        with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
            agent._compute_scope_map(
                [(1, "", ""), (2, "", "")], "c", _golden("§1", "§2", "§3")
            )
        assert not any("carry no coverage map" in m for m in _messages(caplog))

    def test_logs_scope_map_summary(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            agent._compute_scope_map([], "c", _golden("§1 + §2", "§3", "§4"))
        assert _messages(caplog, logging.INFO) == [
            "Stage 6.5: computed a scope map for 2 milestone(s) over 2 global section(s)."
        ]


def _eight_heading_contract() -> str:
    return "".join(f"## {n} S{n}\nbody {n}\n" for n in range(1, 9))


class TestMaskCode:
    def test_mask_code(self):
        text = "## 1 A\n```\n## 2 B\n```\n"
        masked = engineering._mask_code(text)
        assert len(masked) == len(text)
        assert masked.startswith("## 1 A\n")
        assert "## 2 B" not in masked
        assert [i for i, c in enumerate(text) if c == "\n"] == [
            i for i, c in enumerate(masked) if c == "\n"
        ]
        assert masked == "## 1 A\n   \n      \n   \n"

    def test_inline_code_blanked_and_length_preserved(self):
        text = "a `## 1 x` b ``## 2 y`` e\n"
        masked = engineering._mask_code(text)
        assert len(masked) == len(text)
        assert masked == "a" + " " * 9 + " b " + " " * 10 + " e\n"

    def test_unterminated_fence_masks_to_end(self):
        masked = engineering._mask_code("## 1 A\n```\n## 2 B\n## 3 C")
        assert "## 2" not in masked and "## 3" not in masked
        assert masked.startswith("## 1 A\n")

    def test_tilde_fence_is_not_a_fence(self):
        text = "~~~\n## 2 B\n~~~\n"
        assert engineering._mask_code(text) == text


def test_contract_heading_re():
    import re

    assert engineering._CONTRACT_HEADING_RE.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
    assert engineering._CONTRACT_HEADING_RE.flags & re.MULTILINE


class TestSliceToExcerpts:
    def test_per_milestone_section_isolation(self, agent):
        contract = "## 1 One\nONE-MARK\n## 2 Two\nTWO-MARK\n"
        out = agent._slice_to_excerpts({1: ["1"], 2: ["2"]}, contract)
        assert out == {1: "## 1 One\nONE-MARK", 2: "## 2 Two\nTWO-MARK"}

    def test_fenced_heading_is_not_a_boundary_or_heading(self, agent):
        contract = "## 1 A\n```\n## 2 B\n```\nafter\n## 3 C\nc\n"
        out = agent._slice_to_excerpts({1: ["§1"]}, contract)
        assert out[1] == "## 1 A\n```\n## 2 B\n```\nafter"
        with pytest.raises(RuntimeError):
            agent._slice_to_excerpts({1: ["2"]}, contract)

    def test_an_unnumbered_heading_is_not_a_span_boundary(self, agent):
        contract = "## 1 A\na\n### Notes\nn\n## Appendix\nz\n## 2 B\nb\n"
        out = agent._slice_to_excerpts({1: ["1"]}, contract)
        assert out[1] == "## 1 A\na\n### Notes\nn\n## Appendix\nz"

    def test_same_level_child_ends_span(self, agent):
        contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"
        assert agent._slice_to_excerpts({1: ["4.3.4"]}, contract) == {1: "#### 4.3.4 A\na"}

    def test_deeper_heading_stays_in_span(self, agent):
        contract = "## 1 A\na\n### 1.1 B\nb\n## 2 C\nc\n"
        assert agent._slice_to_excerpts({1: ["1"]}, contract)[1] == "## 1 A\na\n### 1.1 B\nb"

    def test_ancestor_intro_included_without_unlisted_siblings(self, agent):
        contract = (
            "## 4 Four\nfour intro\n"
            "### 4.3 Three\nthree intro\n"
            "#### 4.3.4 P\nparent intro\n"
            "### Notes\nnote body\n"
            "#### 4.3.4.1 Sibling\nsibling body\n"
            "#### 4.3.4.2 Leaf\nleaf body\n"
            "## 5 Other\nother\n"
        )
        out = agent._slice_to_excerpts({1: ["4.3.4.2"]}, contract)
        assert out[1] == (
            "## 4 Four\nfour intro\n"
            "### 4.3 Three\nthree intro\n"
            "#### 4.3.4 P\nparent intro\n"
            "### Notes\nnote body"
            "\n\n#### 4.3.4.2 Leaf\nleaf body"
        )

    def test_missing_intermediate_ancestor_does_not_raise(self, agent):
        contract = "## 4 Four\nintro\n#### 4.3.4.2 Leaf\nleaf\n"
        assert agent._slice_to_excerpts({1: ["4.3.4.2"]}, contract)[1] == (
            "## 4 Four\nintro\n#### 4.3.4.2 Leaf\nleaf"
        )

    def test_duplicate_heading_ids_both_included(self, agent):
        contract = "## 1 A\nfirst\n## 2 B\nb\n## 1 A again\nsecond\n"
        out = agent._slice_to_excerpts({1: ["1"]}, contract)
        assert out[1] == "## 1 A\nfirst\n\n## 1 A again\nsecond"

    def test_overlapping_spans_are_merged_once(self, agent):
        contract = "## 1 A\na\n### 1.1 B\nb\n## 2 C\nc\n"
        out = agent._slice_to_excerpts({1: ["1", "1.1"]}, contract)
        assert out[1] == "## 1 A\na\n### 1.1 B\nb"

    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", "§"]])
    def test_slicing_fail_loud_unresolvable_tokens(self, agent, tokens):
        with pytest.raises(RuntimeError):
            agent._slice_to_excerpts({1: tokens}, "## 1 A\na\n")

    def test_unresolvable_token_is_named(self, agent):
        with pytest.raises(RuntimeError, match="4.99"):
            agent._slice_to_excerpts({1: ["§4.99"]}, "## 1 A\na\n")

    def test_an_empty_token_list_maps_to_empty_even_without_headings(self, agent):
        assert agent._slice_to_excerpts({7: []}, "no headings here\n") == {7: ""}

    def test_an_empty_scope_map_still_logs_the_slice_count(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            assert agent._slice_to_excerpts({}, _eight_heading_contract()) == {}
        assert _messages(caplog, logging.INFO) == [
            "Stage 6.5: sliced 0 scoped contract excerpt(s) from a 8-heading contract."
        ]

    def test_logs_slice_summary(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            agent._slice_to_excerpts({1: ["1"], 2: ["2"], 3: []}, _eight_heading_contract())
        assert _messages(caplog, logging.INFO) == [
            "Stage 6.5: sliced 3 scoped contract excerpt(s) from a 8-heading contract."
        ]


def _milestones(root: Path) -> Path:
    return root / ".ai" / "milestones"


class TestLSEAgent_finalize_plan:
    def _call(self, agent, root, entries=None, text="PLAN", directive="x/SD_03a_Planning_Engine.md"):
        entries = [[9, "A", "a"], [10, "B", "b"]] if entries is None else entries
        return agent._finalize_plan(entries, text, root, directive), entries

    def test_is_synchronous(self):
        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)

    def test_empty_plan_raises_before_creating_directory(self, agent, tmp_path):
        with pytest.raises(RuntimeError, match="Milestone plan parsing produced zero entries.*RAWHEAD"):
            agent._finalize_plan([], "RAWHEAD" + "x" * 600, tmp_path, "d.md")
        assert not (tmp_path / ".ai").exists()

    def test_empty_plan_message_truncates_plan_text(self, agent, tmp_path):
        with pytest.raises(RuntimeError) as exc:
            agent._finalize_plan([], "a" * 500 + "TAIL", tmp_path, "d.md")
        assert "TAIL" not in str(exc.value)

    def test_empty_directory_starts_at_one(self, agent, tmp_path, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            start, entries = self._call(agent, tmp_path)
        assert start == 1 and type(start) is int
        assert entries == [(1, "A", "a"), (2, "B", "b")]
        plan = _milestones(tmp_path) / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        assert plan.read_text(encoding="utf-8") == "PLAN"
        assert _messages(caplog, logging.INFO) == [
            f"Finalized a 2-milestone plan renumbered from 1; wrote the plan to {plan}."
        ]

    def test_gap_uses_max_plus_one(self, agent, tmp_path):
        d = _milestones(tmp_path)
        d.mkdir(parents=True)
        for n in (1, 2, 4):
            (d / f"MILESTONE_{n}.md").write_text("x")
        start, entries = self._call(agent, tmp_path)
        assert start == 5
        assert [e[0] for e in entries] == [5, 6]

    def test_a_directory_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        d = _milestones(tmp_path)
        (d / "MILESTONE_7.md").mkdir(parents=True)
        start, _ = self._call(agent, tmp_path)
        assert start == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(
        self, agent, tmp_path
    ):
        d = _milestones(tmp_path)
        d.mkdir(parents=True)
        link = d / "MILESTONE_7.md"
        link.symlink_to(tmp_path / "nowhere")
        assert not link.exists() and link.is_symlink()
        start, _ = self._call(agent, tmp_path)
        assert start == 8

    def test_near_miss_names_do_not_count(self, agent, tmp_path):
        d = _milestones(tmp_path)
        d.mkdir(parents=True)
        for name in (
            "MILESTONE_1.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        ):
            (d / name).write_text("x")
        start, _ = self._call(agent, tmp_path)
        assert start == 2

    def test_entries_mutated_in_place_to_tuples(self, agent, tmp_path):
        d = _milestones(tmp_path)
        d.mkdir(parents=True)
        (d / "MILESTONE_3.md").write_text("x")
        entries = [[1, "A", "a"], (2, "B", "b"), [3, "C", "c"]]
        same = entries
        start, _ = self._call(agent, tmp_path, entries=entries)
        assert same is entries
        assert start == 4
        assert entries == [(4, "A", "a"), (5, "B", "b"), (6, "C", "c")]
        assert all(isinstance(e, tuple) for e in entries)

    def test_plan_file_holds_original_text_and_is_overwritten(self, agent, tmp_path):
        text = "1. A — a\n2. B — b\n"
        self._call(agent, tmp_path, text=text)
        plan = _milestones(tmp_path) / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        assert plan.read_text(encoding="utf-8") == text
        self._call(agent, tmp_path, text="REPLAN")
        assert plan.read_text(encoding="utf-8") == "REPLAN"
        assert sorted(p.name for p in _milestones(tmp_path).iterdir()) == [plan.name]

    def test_accepts_string_paths(self, agent, tmp_path):
        start = agent._finalize_plan([(1, "A", "a")], "P", str(tmp_path), "SD_01.md")
        assert start == 1
        assert (_milestones(tmp_path) / "MILESTONE_PLAN_SD_01.md").is_file()


# ---------------------------------------------------------------------------
# M16: _generate_with_retry and its guards
# ---------------------------------------------------------------------------
import httpx  # noqa: E402

from app.core.agents.engineering import (  # noqa: E402
    _COMPLETE_LINE_ENDINGS,
    _MILESTONE_TRUNCATION_REMEDY,
    _NoRetryError,
)
from app.core.llm_factory import LLMResult  # noqa: E402

VALID_MILESTONE = (
    "### Milestone 3: Thing\n\n"
    "### Acceptance Criteria:\n1. It works.\n\n"
    "### Verification:\n* Run the tests.\n"
)
PROMPT = ("system", "human")


def _res(text=VALID_MILESTONE, finish_reason="STOP", out=10, reasoning=2):
    return LLMResult(
        text=text, finish_reason=finish_reason, output_tokens=out, reasoning_tokens=reasoning
    )


def _gen(agent, *effects):
    agent._llm.generate = AsyncMock(side_effect=list(effects))
    return agent._llm.generate


class TestGenerateWithRetry:
    def test_no_retry_error_is_a_module_level_runtime_error(self):
        tree = ast.parse(inspect.getsource(engineering))
        top = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
        assert "_NoRetryError" in top
        lse = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LSEAgent")
        assert all(
            not (isinstance(n, ast.ClassDef) and n.name == "_NoRetryError") for n in lse.body
        )
        assert issubclass(_NoRetryError, RuntimeError)

    def test_constants(self):
        assert engineering._MILESTONE_GEN_ATTEMPTS == 3
        assert _COMPLETE_LINE_ENDINGS == (".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|")
        assert engineering._TRANSPORT_ERRORS == (httpx.TransportError, ConnectionError, TimeoutError)

    async def test_success_returns_content_and_passes_prompt_positionally(self, agent):
        gen = _gen(agent, _res("```markdown\n" + VALID_MILESTONE + "```"))
        out = await agent._generate_with_retry(PROMPT, 3)
        assert out == VALID_MILESTONE.strip()
        gen.assert_awaited_once_with("system", "human")

    # --- definitive truncation ---
    @pytest.mark.parametrize("fr", ["MAX_TOKENS", "LENGTH", "max_tokens"])
    async def test_ceiling_raises_no_retry_once(self, agent, fr):
        gen = _gen(agent, _res(finish_reason=fr))
        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(PROMPT, 5)
        assert gen.await_count == 1

    def test_stop_is_noop(self, agent):
        assert agent._raise_if_output_budget_exhausted(5, _res(finish_reason="STOP")) is None

    def test_zero_counts_named(self, agent):
        with pytest.raises(_NoRetryError, match="0 output tokens = 0 reasoning \\+ 0 content"):
            agent._raise_if_output_budget_exhausted(
                5, _res(finish_reason="MAX_TOKENS", out=0, reasoning=0)
            )

    def test_budget_message_equality(self, agent):
        with pytest.raises(_NoRetryError) as ei:
            agent._raise_if_output_budget_exhausted(
                7, _res(finish_reason="MAX_TOKENS", out=65000, reasoning=60000)
            )
        assert str(ei.value) == (
            "Milestone 7 generation exhausted the output budget (finish_reason=MAX_TOKENS): "
            "65000 output tokens = 60000 reasoning + 5000 content, against max_output_tokens=65536"
        )

    async def test_budget_check_precedes_structural_check(self, agent):
        gen = _gen(agent, _res(text="cut off", finish_reason="MAX_TOKENS"))
        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(PROMPT, 5)
        assert gen.await_count == 1

    # --- structural completeness ---
    def _incomplete(self, agent, content, n=14):
        with pytest.raises(RuntimeError) as ei:
            agent._raise_if_milestone_incomplete(n, content)
        assert not isinstance(ei.value, _NoRetryError)
        return str(ei.value)

    def test_missing_acceptance_criteria(self, agent):
        msg = self._incomplete(agent, "# T\nVerification here.\n")
        assert "no 'Acceptance Criteria' section" in msg
        assert "no 'Verification' section" not in msg

    def test_missing_verification_equality(self, agent):
        msg = self._incomplete(agent, "# T\nAcceptance Criteria below.\nmore.\n")
        assert msg == (
            "Milestone 14 generation is structurally incomplete (no 'Verification' section). "
            f"Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
        )

    def test_section_check_is_case_sensitive(self, agent):
        msg = self._incomplete(agent, "# T\nacceptance criteria\nverification.\n")
        assert "no 'Acceptance Criteria' section" in msg
        assert "no 'Verification' section" in msg

    def test_mid_line_ending(self, agent):
        tail = "x" * 70 + " and then"
        msg = self._incomplete(agent, f"Acceptance Criteria\nVerification\n{tail}  \n\n")
        assert f"last line ends mid-line: {tail[-60:]!r}" in msg

    def test_trailing_table_row_passes(self, agent):
        agent._raise_if_milestone_incomplete(
            3, "Acceptance Criteria\nVerification\n| a | b |\n"
        )

    @pytest.mark.parametrize("ending", list(_COMPLETE_LINE_ENDINGS))
    def test_each_pinned_ending_passes(self, agent, ending):
        agent._raise_if_milestone_incomplete(
            3, f"Acceptance Criteria\nVerification\nend{ending}\n"
        )

    def test_single_line_repr_rejected(self, agent):
        msg = self._incomplete(agent, "['Acceptance Criteria', 'Verification']")
        assert "entire body is a single line (a container repr?)" in msg
        assert "last line ends mid-line" not in msg

    def test_empty_and_whitespace(self, agent):
        for content in ("", "  \n\t\n"):
            msg = self._incomplete(agent, content)
            assert "no 'Acceptance Criteria' section" in msg
            assert "no 'Verification' section" in msg
            assert "last line ends mid-line: ''" in msg
            assert "single line" not in msg

    def test_short_valid_milestone_passes(self, agent):
        agent._raise_if_milestone_incomplete(1, "Acceptance Criteria\nVerification.\n")

    # --- retry loop ---
    @pytest.mark.parametrize(
        "exc",
        [
            httpx.RemoteProtocolError("Server disconnected without sending a response."),
            httpx.ReadTimeout("slow"),
            httpx.ConnectError("refused"),
            ConnectionError("reset"),
            TimeoutError("timed out"),
        ],
    )
    async def test_transport_error_then_success(self, agent, caplog, exc):
        gen = _gen(agent, exc, _res())
        with caplog.at_level(logging.WARNING, logger="app.core.agents.engineering"):
            out = await agent._generate_with_retry(PROMPT, 4)
        assert out == VALID_MILESTONE
        assert gen.await_count == 2
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(msgs) == 1
        assert msgs[0].startswith("Milestone 4 generation attempt 1 of 3 failed:")

    async def test_transport_error_every_attempt(self, agent, caplog):
        err = httpx.RemoteProtocolError("Server disconnected without sending a response.")
        gen = _gen(agent, err, err, err)
        with caplog.at_level(logging.WARNING, logger="app.core.agents.engineering"):
            with pytest.raises(RuntimeError) as ei:
                await agent._generate_with_retry(PROMPT, 9)
        assert str(ei.value) == (
            "Milestone 9 generation failed on all 3 attempts. "
            "Last error: Server disconnected without sending a response."
        )
        assert gen.await_count == 3
        assert sum(r.levelno == logging.WARNING for r in caplog.records) == 3

    async def test_key_error_propagates_immediately(self, agent):
        gen = _gen(agent, KeyError("k"), _res())
        with pytest.raises(KeyError):
            await agent._generate_with_retry(PROMPT, 1)
        assert gen.await_count == 1

    async def test_transport_then_max_tokens_is_no_retry(self, agent):
        gen = _gen(agent, httpx.ConnectError("x"), _res(finish_reason="MAX_TOKENS"), _res())
        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(PROMPT, 1)
        assert gen.await_count == 2

    async def test_strip_failure_is_retried_even_on_max_tokens(self, agent, monkeypatch):
        bad = "BAD-FENCE"

        def fake_strip(text):
            if text == bad:
                raise ValueError("fence")
            return text

        monkeypatch.setattr(engineering, "strip_markdown_fences", fake_strip)
        gen = _gen(agent, _res(text=bad, finish_reason="MAX_TOKENS"), _res())
        out = await agent._generate_with_retry(PROMPT, 2)
        assert out == VALID_MILESTONE
        assert gen.await_count == 2

    async def test_stop_flake_retry_to_recovery(self, agent):
        gen = _gen(agent, _res(text="short"), _res(text="short"), _res())
        out = await agent._generate_with_retry(PROMPT, 2)
        assert out == VALID_MILESTONE
        assert gen.await_count == 3

    async def test_terminal_failure_and_warning_arithmetic(self, agent, caplog):
        gen = _gen(agent, _res(text="short"), _res(text="short"), _res(text="short"))
        with caplog.at_level(logging.WARNING, logger="app.core.agents.engineering"):
            with pytest.raises(RuntimeError) as ei:
                await agent._generate_with_retry(PROMPT, 6)
        assert gen.await_count == 3
        assert "attempt 1 of 3 failed:" in caplog.text
        assert "attempt 3 of 3 failed:" in caplog.text
        assert str(ei.value).startswith("Milestone 6 generation failed on all 3 attempts. Last error: ")
        assert _MILESTONE_TRUNCATION_REMEDY in str(ei.value)
        assert "truncat" not in str(ei.value).split("Last error:")[0]

    async def test_general_runtime_error_is_preserved(self, agent):
        gen = _gen(agent, *[RuntimeError("boom")] * 3)
        with pytest.raises(RuntimeError) as ei:
            await agent._generate_with_retry(PROMPT, 8)
        assert "Last error: boom" in str(ei.value)
        assert gen.await_count == 3


# ---------------------------------------------------------------------------
# M17: run-level warning sweeps and the carried directive text
# ---------------------------------------------------------------------------

MARK = "@" + "produces"  # the marker alone; TAG (above) is marker plus colon
CARRY_HEAD = "\n## Carried from the directive\n\n"


def _write_window(root: Path, start: int, texts) -> list:
    """Write MILESTONE_<start+i>.md for each non-None text; return the plan entries."""
    folder = _milestones(root)
    folder.mkdir(parents=True, exist_ok=True)
    for i, text in enumerate(texts):
        if text is not None:
            (folder / f"MILESTONE_{start + i}.md").write_text(text, encoding="utf-8")
    return [(start + i, "T", "d") for i in range(len(texts))]


class TestRunMilestonePaths:
    def test_projects_unresolved_paths(self, agent):
        paths = agent._run_milestone_paths([1, 2, 3], 5, "proj")
        assert paths == [
            Path("proj") / ".ai" / "milestones" / f"MILESTONE_{n}.md" for n in (5, 6, 7)
        ]
        assert agent._run_milestone_paths([], 5, "proj") == []


class TestStripSurvival:
    def test_strip_casualties_names_a_regex_literal_the_strip_would_cut(self):
        literal = 're.compile(r"' + TAG + r'\s*foo"'
        text = f"x = {literal})\n"
        assert engineering._strip_casualties(text) == [literal]
        assert engineering._strip_casualties("x = re.compile(r\"abc\")\n") == []

    def test_a_real_tag_after_a_literal_is_not_a_casualty(self):
        text = f'p = re.compile(r"abc") `{TAG} m.py`\n- `{TAG} other.py`\n'
        assert engineering._strip_casualties(text) == []

    def test_the_split_literal_compiles_to_the_parents_pattern(self):
        split = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
        assert split.pattern == engineering._PRODUCES_TAG_RE.pattern
        text = 'p = re.compile(r"@" r"produces:\\s*x")\n' + f"`{TAG} a.py`\n"
        assert engineering._strip_casualties(text) == []

    def test_each_strip_casualty_is_warned_once(self, agent, caplog):
        literal = 're.compile(r"' + TAG + r'\s*foo"'
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_strip_casualties(f"a {literal}\n", f"b {literal}\n")
        assert _messages(caplog) == [
            "The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {literal}"
        ]

    def test_tag_wrapped_in_a_longer_span_is_a_casualty_declarations_are_not(self):
        wrapped = f"  Use ``{TAG} x.py`` here  "
        text = "\n".join([wrapped, f"declares `{TAG} a.py`", f"(see `{TAG} b.py`) ok"])
        assert engineering._span_casualties(text) == [wrapped.strip()]

    def test_span_with_words_beside_a_tag_is_a_casualty(self):
        line = f"emit `see {TAG} x.py now`"
        assert engineering._span_casualties(line) == [line]

    def test_line_with_two_altered_spans_is_named_once(self):
        line = f"``{TAG} a.py`` and `words {TAG} b.py`"
        assert engineering._span_casualties(line) == [line]

    def test_marker_without_tag_and_lines_without_marker_are_not_casualties(self):
        text = f"`the {MARK} marker`\nplain\nno marker `here`\n"
        assert engineering._span_casualties(text) == []
        assert engineering._span_casualties("nothing `here`") == []

    def test_casualty_line_in_both_texts_is_warned_once_in_full(self, agent, caplog):
        line = f"``{TAG} a.py``"
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_strip_casualties(line + "\n", "intro\n" + line + "\n")
        assert _messages(caplog) == [
            "The @produces strip alters a code span before the planner sees it "
            "(keep the tag outside the span, or split the marker into two adjacent "
            f"literals): {line}"
        ]


R1_LINES = [
    "- The module contains no stubs.",
    "`foo` does not declare `bar`",
    "No method `x` is declared in this file.",
    "The file does not contain any stubs",
]


class TestAbsenceDetectors:
    def test_absence_prescriptions_are_flagged(self):
        assert engineering._scan_absence_prescriptions("\n".join(R1_LINES)) == R1_LINES

    def test_guarded_or_ordinary_prohibitions_are_not_flagged(self):
        text = "The module contains no stubs (inspection-only).\nDo not add retries.\nIt contains data."
        assert engineering._scan_absence_prescriptions(text) == []

    def test_an_absence_verified_by_review_inspection_is_guarded(self):
        text = "The module contains no stubs, verified by review inspection."
        assert engineering._scan_absence_prescriptions(text) == []

    def test_no_stub_clause_flags_the_first_line_only_without_a_guard(self):
        a = "Do NOT declare `_alpha` here."
        b = "Do NOT declare `_beta` here."
        assert engineering._scan_absence_prescriptions(f"{a}\n{b}\n") == [a]
        assert engineering._scan_absence_prescriptions(f"{a}\n{b}\ninspection-only\n") == []

    def test_r2_is_appended_to_r1_hits(self):
        r1, r2 = R1_LINES[0], "You must not stub `execute()`."
        assert engineering._scan_absence_prescriptions(f"{r1}\nfiller\n{r2}\n") == [r1, r2]

    def test_r2_matches_a_whole_backticked_name_only(self):
        scan = engineering._scan_absence_prescriptions
        assert scan("Do not declare `_finalize_plan` yet.") != []
        assert scan("Do not declare `execute_command_in_container` yet.") == []
        assert scan("Do not declare `_finalize_plan(self, plan_entries)` yet.") == []

    def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged(self):
        line = "- A test asserts the stub raises NotImplementedError."
        assert engineering._scan_placeholder_pins(f"ok\n{line}\n") == [line]
        assert engineering._scan_placeholder_pins("pytest.raises(NotImplementedError)") != []

    def test_prescribing_a_placeholder_is_not_a_pin(self):
        assert engineering._scan_placeholder_pins("The body is `raise NotImplementedError(...)`.") == []

    def test_the_permanent_no_placeholder_scan_is_not_a_pin(self):
        text = (
            "Assert no body is a placeholder that raises NotImplementedError.\n"
            "`test_no_placeholder_function_bodies` asserts none raises NotImplementedError."
        )
        assert engineering._scan_placeholder_pins(text) == []

    def test_a_scoped_absence_phrased_as_a_verification_is_flagged(self):
        line = "Verify no `fetch` call exists for the retry path."
        assert engineering._scan_scoped_absences(line) == [line]

    def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged(self):
        assert engineering._scan_scoped_absences(
            "Verify no `fetch` call exists for the retry path, behaviourally."
        ) == []
        assert engineering._scan_scoped_absences("Verify no decoy value leaks for Y.") == []

    def test_warnings_render_in_full(self, agent, tmp_path, caplog):
        text = "\n".join(
            [
                "A test asserts it raises NotImplementedError.",
                "The module contains no stubs.",
                "Verify no `x` appears for the retry.",
                CARRY_HEAD.strip("\n"),
                "",
                "The module contains no stubs. (carried part is ignored)",
            ]
        )
        entries = _write_window(tmp_path, 4, [text])
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_absence_prescriptions(entries, 4, str(tmp_path))
        assert _messages(caplog) == [
            "Milestone 4 pins a placeholder body to NotImplementedError (the milestone that "
            "fills it in will break the test): A test asserts it raises NotImplementedError.",
            "Milestone 4 prescribes an absence without the inspection-only marker "
            "(a test may assert a later method is absent): The module contains no stubs.",
            "Milestone 4 verifies a scoped absence (test it behaviourally; a source grep "
            "breaks when a later milestone uses the name for another purpose): "
            "Verify no `x` appears for the retry.",
        ]

    def test_unreadable_window_is_skipped_and_still_reports_the_rest(self, agent, tmp_path, caplog):
        folder = _milestones(tmp_path)
        folder.mkdir(parents=True)
        (folder / "MILESTONE_1.md").write_bytes(b"\xff\xfe\x00bad")
        (folder / "MILESTONE_2.md").mkdir()
        (folder / "MILESTONE_3.md").write_text("The module contains no stubs.", encoding="utf-8")
        entries = [(1, "a", "a")] * 4
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            agent._warn_absence_prescriptions(entries, 1, str(tmp_path))
        msgs = _messages(caplog)
        assert sum(m.startswith("Could not read ") for m in msgs) == 2
        assert str(folder / "MILESTONE_1.md") in msgs[0]
        assert str(folder / "MILESTONE_2.md") in msgs[1]
        assert len(msgs) == 3 and msgs[2].startswith("Milestone 3 prescribes an absence")


GOLDEN_MC = (
    "**Global sections:** §1\n\n"
    "1. One (Covers Contract §1). `test_shared` and `test_only_one`.\n"
    "   REQUIRED `test_shared`.\n"
    "2. Two. `TestFoo::test_shared`\n"
    "   then bare `test_shared` and `test_two`.\n"
)


class TestMustCarry:
    def test_each_name_belongs_to_the_last_bullet_naming_it(self):
        text = (
            "1. One `test_x` `test_only_one`\n"
            "2. Two `TestFoo::test_x`\n"
        )
        assert engineering._golden_must_carry_tests(text) == {1: ["test_only_one"], 2: ["test_x"]}
        # A qualified citation followed by a bare one is attributed the same way.
        assert engineering._golden_must_carry_tests(GOLDEN_MC) == {
            1: ["test_only_one"],
            2: ["test_shared", "test_two"],
        }

    def test_no_golden_carries_nothing(self):
        assert engineering._golden_must_carry_tests("") == {}

    def test_indented_continuation_belongs_to_the_open_bullet(self):
        assert engineering._golden_must_carry_tests("1. One\n   cites `test_a`\n") == {1: ["test_a"]}

    def test_indented_nested_ordinal_does_not_open_a_bullet(self):
        assert engineering._golden_must_carry_tests("1. One\n   2. nested `test_n`\n") == {1: ["test_n"]}

    def test_a_bold_group_line_ends_the_open_bullet(self):
        text = "1. One `test_a`\n**[G]** `test_g`\n"
        assert engineering._golden_must_carry_tests(text) == {1: ["test_a"]}

    def test_a_heading_ends_the_open_bullet(self):
        assert engineering._golden_must_carry_tests("1. One\n# H\n`test_h`\n") == {}

    def test_shipped_golden_fixture(self):
        golden = Path(engineering.__file__).resolve()
        for parent in golden.parents:
            candidate = parent / "blueprints" / "fixtures" / "SD_90_Gate_Golden.golden.md"
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8")
                break
        else:
            candidate = Path("/app/blueprints/fixtures/SD_90_Gate_Golden.golden.md")
            text = candidate.read_text(encoding="utf-8")
        assert engineering._golden_must_carry_tests(text) == {
            1: ["test_double_of_three"],
            2: ["test_negate_of_four"],
        }

    def test_a_name_kept_only_as_a_prefix_is_still_warned(self, agent, tmp_path, caplog):
        entries = _write_window(tmp_path, 1, ["Add test_alpha_more."])
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            out = agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, 1, str(tmp_path))
        assert out == {0: ["test_alpha"]}
        assert _messages(caplog) == [
            "Milestone 1 drops a test its golden bullet names (a must-carry the planner "
            "did not keep): test_alpha"
        ]

    def test_a_name_mentioned_only_as_do_not_write_is_still_warned(self, agent, tmp_path):
        entries = _write_window(tmp_path, 1, ["Do NOT write `test_alpha`."])
        assert agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, 1, str(tmp_path)) == {
            0: ["test_alpha"]
        }

    def test_nothing_dropped_returns_empty_dict(self, agent, tmp_path):
        entries = _write_window(tmp_path, 1, ["Add test_alpha."])
        assert agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, 1, str(tmp_path)) == {}

    def test_carried_section_does_not_count_as_kept(self, agent, tmp_path):
        text = f"body{CARRY_HEAD}`test_alpha`\n"
        entries = _write_window(tmp_path, 1, [text])
        assert agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, 1, str(tmp_path)) == {
            0: ["test_alpha"]
        }

    def test_unreadable_files_are_skipped_never_recorded_as_dropped(self, agent, tmp_path, caplog):
        folder = _milestones(tmp_path)
        folder.mkdir(parents=True)
        (folder / "MILESTONE_1.md").write_bytes(b"\xff\xfe\x00bad")
        (folder / "MILESTONE_2.md").mkdir()
        (folder / "MILESTONE_3.md").write_text("nothing here", encoding="utf-8")
        entries = [(1, "a", "a")] * 4
        must = {i: [f"test_n{i}"] for i in range(4)}
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            out = agent._warn_dropped_must_carries(must, entries, 1, str(tmp_path))
        assert out == {2: ["test_n2"]}
        assert sum(m.startswith("Could not read ") for m in _messages(caplog)) == 2


class TestCarriesTestName:
    def test_cases(self):
        f = engineering._carries_test_name
        assert f("Add test_alpha to the suite.", "test_alpha")
        assert not f("Add test_alpha_more.", "test_alpha")
        assert not f("Do NOT write `test_alpha`.", "test_alpha")
        assert f("Do NOT write `test_alpha`.\nTests: test_alpha", "test_alpha")
        assert not f("Do not write\n`test_alpha`", "test_alpha")

    def test_whole_word_match(self):
        assert not engineering._carries_test_name("see test_alphab here", "test_alpha")
        assert not engineering._carries_test_name("see my_test_alpha here", "test_alpha")

    @pytest.mark.parametrize(
        "prefix", ["Do not write `", "you must not redefine the ", "Never re-declare "]
    )
    def test_negated_mention_is_not_a_carry(self, prefix):
        assert not engineering._carries_test_name(prefix + "test_alpha", "test_alpha")


CARRIED_BLOCK = (
    "*From the contract: §4.1 1–3*\n\n(1) a\n(2) b\n(3) c\n"
)


def _doc(body: str, carried: str) -> str:
    return body + CARRY_HEAD + carried


class TestFalseCarriedCitations:
    f = staticmethod(engineering._false_carried_citations)

    def test_held_vs_unheld_sections_flagged_with_line_numbers(self):
        carried = CARRIED_BLOCK
        text = _doc(
            "ok\nLiterals as carried §4.1.\nLiterals as carried §4.1 and §9.2.\n", carried
        )
        assert self.f(text) == [(3, "Literals as carried §4.1 and §9.2.")]

    def test_section_named_only_in_covers_header_is_not_held(self):
        carried = "17. Bullet (Covers Contract §4.3 + §4.4). Uses §4.5.\n\n" + CARRIED_BLOCK
        text = _doc("as carried §4.3\nas carried §4.5\n", carried)
        assert [n for n, _ in self.f(text)] == [1]

    def test_group_citation_matching(self):
        block = "*From the contract: §7.1 [Executor] 1*\n\n- **Executor** lead\n  (1) a\n"
        ok = _doc("see §7.1 [`Executor`]  now\n", block)
        assert self.f(ok) == []
        other = _doc("see §7.1 [Other] now\n", block)
        assert [n for n, _ in self.f(other)] == [1]
        groupless = _doc("see §4.1 [Anything] now\n", CARRIED_BLOCK)
        assert self.f(groupless) == []

    def test_code_spans_are_neither_claims_nor_citations(self):
        text = _doc("the `as carried` text beside §9.9\n`§9.9 [G]` as carried §4.1\n", CARRIED_BLOCK)
        assert self.f(text) == []

    def test_prescriptive_claim_checks_spans_against_the_carried_text(self):
        carried = CARRIED_BLOCK + "uses `alpha_value`\n"
        flagged = _doc("Use the value as stated in the carried section: `beta_value`\n", carried)
        assert [n for n, _ in self.f(flagged)] == [1]
        fine = _doc("Use the value as stated in the carried section: `alpha_value`\n", carried)
        assert self.f(fine) == []
        loose = _doc("the carried section is authoritative\n", carried)
        assert self.f(loose) == []

    def test_prescriptive_phrase_needs_no_as(self):
        carried = CARRIED_BLOCK + "has `present`\n"
        bad = _doc("Define the regexes specified in the carried section: `absent`\n", carried)
        assert [n for n, _ in self.f(bad)] == [1]
        ok = _doc("Replace `absent` with the regexes specified in the carried section: `present`\n", carried)
        assert self.f(ok) == []

    def test_no_carried_section_gives_empty(self):
        assert self.f("as carried §9.9\n") == []

    def test_contract_handoff_needs_a_block(self):
        mention = _doc("matching the literal in Contract §4.3.1.\n", "mentions §4.3.1 only\n")
        assert [n for n, _ in self.f(mention)] == [1]
        block = "*From the contract: §4.3 (1)*\n\n(1) x\n"
        assert [n for n, _ in self.f(_doc("matching the literal in Contract §4.3.1.\n", block))] == [1]
        assert self.f(_doc("matching the literal in Contract §4.3.1, item (1).\n", block)) == []
        assert [n for n, _ in self.f(_doc("matching the literal in Contract §4.3.1, item (1).\n", "mentions §4.3.1\n"))] == [1]
        assert self.f(_doc("as specified in Contract §4.3.1: `x`\n", "mentions §4.3.1\n")) == []
        assert self.f(_doc("per Contract §4.3.1\n", "mentions §4.3.1\n")) == []

    def test_value_by_kind_without_a_span(self):
        carried = CARRIED_BLOCK
        for line in (
            "emit the warning from the log-line register in the carried section",
            "logs the exact fallback warning from the carried section",
        ):
            assert [n for n, _ in self.f(_doc(line + "\n", carried))] == [1], line
        assert self.f(_doc("the project-name regex in the carried section (`x`)\n", carried)) == []
        assert self.f(_doc("the literal equality test cited in the carried section\n", carried)) == []

    def test_handoff_items_and_list_nouns(self):
        carried = CARRIED_BLOCK
        f = lambda line: [n for n, _ in self.f(_doc(line + "\n", carried))]  # noqa: E731
        assert f("Report missing items as prescribed in Contract §4.1.") == [1]
        assert f("as specified in Contract §4.1 item 2.") == []
        assert f("as specified in Contract §4.1 item 7.") == [1]
        assert f("Write all 3 REQUIRED tests defined in Contract §4.1.") == []
        assert f("as specified in Contract §4.1 for the tests.") == [1]
        assert f("tests " + "x" * 45 + " as specified in Contract §4.1.") == [1]
        unparsed = "*From the contract: §4.1 one to three*\n\n(1) a\n"
        assert [n for n, _ in self.f(_doc("as specified in Contract §4.1 item 2.\n", unparsed))] == [1]

    def test_warning_renders_in_full_with_position_mapping(self, agent, tmp_path, caplog):
        good = _doc("fine\n", CARRIED_BLOCK)
        bad = _doc("ok\n  as carried §9.9 here\n", CARRIED_BLOCK)
        entries = _write_window(tmp_path, 7, [good, bad, "no carried section as carried §9.9"])
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            out = agent._warn_false_carried_citations(entries, 7, str(tmp_path))
        assert out == {1: [2]}
        assert _messages(caplog) == [
            "Milestone 8 cites the carried section for text it does not hold "
            "(the coding agent never sees it): line 2: as carried §9.9 here"
        ]

    def test_unreadable_files_log_once_and_are_skipped(self, agent, tmp_path, caplog):
        folder = _milestones(tmp_path)
        folder.mkdir(parents=True)
        (folder / "MILESTONE_1.md").write_bytes(b"\xff\xfe\x00bad")
        (folder / "MILESTONE_2.md").mkdir()
        (folder / "MILESTONE_3.md").write_text(_doc("as carried §9.9\n", CARRIED_BLOCK), encoding="utf-8")
        entries = [(1, "a", "a")] * 4
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            out = agent._warn_false_carried_citations(entries, 1, str(tmp_path))
        assert out == {2: [1]}
        assert sum(m.startswith("Could not read ") for m in _messages(caplog)) == 2


CONTRACT = """\
## 4 Intro
text
## 7.1 Executor Rules
Intro paragraph.
- **Executor** lead line
  1. alpha
  2. beta
      a. sub one

      b. sub two
  3. gamma
- **Other** x
  1. other one
## 4.3 Items
Section intro, not copied.
(1) first
    continued
(2) second
Unindented paragraph.
(3) third

Paragraph after blank.
## 5 After
z
"""


class TestCarriedParsers:
    def test_contract_section_keeps_unnumbered_headings(self):
        text = "## 4 A\nx\n## Notes\ny\n## 5 B\nz\n"
        assert engineering._contract_section(text, "4") == "x\n## Notes\ny\n"
        assert engineering._contract_section(text, "9") is None
        assert engineering._contract_section("## 4 A\nx\n### 4.1 S\nq\n## 5 B\n", "4") == "x\n### 4.1 S\nq\n"

    def test_contract_group_ends_at_unindented_non_blank_line(self):
        text = "Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\nUnindented paragraph\n- **Other** x\n"
        assert engineering._contract_group(text, "Executor") == [
            "- **Executor** lead line", "  (1) alpha", "  (2) beta"
        ]

    def test_contract_group_raises_unless_exactly_one(self):
        text = "- **Executor** a\n- **Executor two** b\n"
        with pytest.raises(ValueError) as ei:
            engineering._contract_group(text, "Executor")
        assert str(ei.value) == "2 groups led by [Executor], not one"
        with pytest.raises(ValueError) as ei:
            engineering._contract_group(text, "Nope")
        assert str(ei.value) == "0 groups led by [Nope], not one"

    def test_tier_group_label_stops_at_word_characters(self):
        text = "- **Tier 1 extraction** a\n  (1) x\n- **Tier 1b extraction** b\n  (1) y\n"
        assert engineering._contract_group(text, "Tier 1") == ["- **Tier 1 extraction** a", "  (1) x"]
        with pytest.raises(ValueError):
            engineering._contract_group(text, "Tier")

    def test_parse_carry_items(self):
        p = engineering._parse_carry_items
        assert p("3, 1–3") == ([3, 1, 2, 3], False)
        assert p("(2)–(3)") == ([2, 3], True)
        for spec, msg in [
            ("two", "'two' is not an item number or range"),
            ("3-1", "'3-1' runs backwards"),
            ("1, (2)", "it mixes (n) and n items"),
        ]:
            with pytest.raises(ValueError) as ei:
                p(spec)
            assert str(ei.value) == msg

    def test_carry_items_depth_and_lead(self):
        assert engineering._carry_items(
            "lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n", True
        ) == (["lead", "  (1) deep one"], {2: "(2) shallow two", 3: "(3) shallow three"}, set())

    def test_carry_items_trailing_whitespace_and_first_wins(self):
        _, items, _ = engineering._carry_items("(1) alpha\n    more  \t\n(2) beta\n(1) again\n", True)
        assert items == {1: "(1) alpha\n    more", 2: "(2) beta"}

    def test_resolve_carry_ref_value(self):
        contract = "## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"
        assert engineering._resolve_carry_ref("§4.3 (1)", contract) == (
            "*From the contract: §4.3 (1)*\n\n(1) alpha\n    more", [(1, 2, False)]
        )

    def test_item_line_count_includes_blank_lines(self):
        assert engineering._resolve_carry_ref("§7.1 [Executor] 2", CONTRACT)[1] == [(2, 4, False)]

    def test_missing_items_message(self):
        with pytest.raises(ValueError) as ei:
            engineering._resolve_carry_ref("§7.1 [Executor] 3, 1–3, 8, 9", CONTRACT)
        assert str(ei.value) == "no item 8, 9 there"

    def test_resolver_messages(self):
        r = engineering._resolve_carry_ref
        with pytest.raises(ValueError) as ei:
            r("4.1 1", CONTRACT)
        assert str(ei.value) == "it is not of the form §<section> [<group>] <items>"
        with pytest.raises(ValueError) as ei:
            r("§99 1", CONTRACT)
        assert str(ei.value) == "the contract has no §99"

    def test_section_ref_keeps_continuation_and_skips_intro(self):
        text, items = engineering._resolve_carry_ref("§4.3 (1)", CONTRACT)
        assert text == "*From the contract: §4.3 (1)*\n\n(1) first\n    continued"
        assert items == [(1, 2, False)]

    def test_lazy_items(self):
        resolved = engineering._carry_resolutions("1. B\n   *Carry:* §4.3 (1)–(3)\n", CONTRACT)
        assert resolved[1][0][2] == [(1, 2, False), (2, 1, True), (3, 1, False)]
        text = resolved[1][0][1]
        assert "Section intro" not in text and "Paragraph after blank" not in text
        _, _, lazy = engineering._carry_items("(1) a\n(2) b\nplain\n", True)
        assert lazy == {2}

    def test_carry_resolutions_empty_for_bullets_routing_nothing(self):
        assert engineering._carry_resolutions("1. One\n2. Two\n", CONTRACT) == {1: [], 2: []}


GOLDEN_A = (
    "1. **M1 (Covers Contract §7.1) (Amendment #12).** Do it.\n"
    "   *Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)\n"
)
CONTRACT_A = """\
## 7.1 Executor
- **Executor** lead
  1. alpha
  2. beta
      a. one

      b. two
  3. gamma
## 4.3 Other
(1) x
(2) y
(3) z
"""


class TestCarriedAppendices:
    def test_appendix_bytes(self):
        out = engineering._carry_appendices(GOLDEN_A.replace(" (Amendment #12)", ""), CONTRACT_A)
        bullet = GOLDEN_A.replace(" (Amendment #12)", "").rstrip("\n")
        assert out == {
            1: bullet
            + "\n\n*From the contract: §7.1 [Executor] 3, 1–3*"
            + "\n\n- **Executor** lead"
            + "\n\n  3. gamma\n  1. alpha\n  2. beta\n      a. one\n\n      b. two"
            + "\n\n*From the contract: §4.3 (2)–(3)*"
            + "\n\n(2) y\n(3) z"
        }

    def test_history_labels_and_tags_are_stripped(self):
        golden = f"1. Bullet (Amendment #12) `{TAG} a.py` (amendments #3, #4)\n"
        assert engineering._carry_appendices(golden, CONTRACT_A) == {1: "1. Bullet"}

    @pytest.mark.parametrize(
        "ref",
        [
            "§99 1",
            "§7.1 [Missing] 1",
            "§7.1 [Exec] 1",
            "§7.1 [Executor] 9",
            "§4.3 1, (2)",
            "§4.3 3–1",
            "§4.3 two",
            "4.3 1",
        ],
    )
    def test_unresolvable_references_raise_with_the_resolvers_message(self, ref):
        contract = CONTRACT_A + "## 8 Tiers\n- **Tier 1 extraction** a\n  1. x\n- **Tier 1b extraction** b\n  1. y\n"
        if ref.startswith("§7.1 [Exec]"):
            ref = "§8 [Tier] 1"
        golden = f"1. One\n   *Carry:* {ref}\n"
        with pytest.raises(RuntimeError) as ei:
            engineering._carry_appendices(golden, contract)
        try:
            engineering._resolve_carry_ref(ref, contract)
        except ValueError as exc:
            expected = str(exc)
        assert str(ei.value) == f"Golden bullet 1 carries an unresolvable reference {ref!r}: {expected}."

    def test_tier_group_copies_only_its_own(self):
        contract = "## 8 T\n- **Tier 1 extraction** a\n  1. x\n- **Tier 1b extraction** b\n  1. y\n"
        text, _ = engineering._resolve_carry_ref("§8 [Tier 1] 1", contract)
        assert "Tier 1 extraction" in text and "Tier 1b" not in text

    def test_two_executor_groups_raise(self):
        contract = "## 8 T\n- **Executor** a\n  (1) x\n- **Executor** b\n  (1) y\n"
        with pytest.raises(ValueError):
            engineering._resolve_carry_ref("§8 [Executor] 1", contract)


class TestAppendCarries:
    def test_appends_exact_bytes_and_logs(self, agent, tmp_path, caplog):
        entries = _write_window(tmp_path, 3, ["one\n\n\n", None, "three\n"])
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            n = agent._append_carries({0: "A", 1: "B", 2: "C", 3: "D"}, entries, 3, str(tmp_path))
        assert n == 2
        folder = _milestones(tmp_path)
        assert (folder / "MILESTONE_3.md").read_text(encoding="utf-8") == (
            f"one\n\n{engineering._CARRY_HEADING}\n\n{engineering._CARRY_PREAMBLE}\n\nA\n"
        )
        assert not (folder / "MILESTONE_4.md").exists()
        assert _messages(caplog) == [
            "Appended the directive's own text to 2 milestone file(s) under "
            "'## Carried from the directive'."
        ]

    def test_empty_text_appends_nothing_and_logs_nothing(self, agent, tmp_path, caplog):
        entries = _write_window(tmp_path, 1, ["x\n"])
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            assert agent._append_carries({0: ""}, entries, 1, str(tmp_path)) == 0
        assert _messages(caplog) == []
        assert (_milestones(tmp_path) / "MILESTONE_1.md").read_text(encoding="utf-8") == "x\n"

    @pytest.mark.parametrize("exc", [OSError("disk"), KeyboardInterrupt()])
    def test_failure_is_atomic(self, agent, tmp_path, monkeypatch, exc):
        entries = _write_window(tmp_path, 2, ["two", "three"])
        (_milestones(tmp_path) / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        real = Path.write_text

        def flaky(self, *a, **k):
            if self.name == "MILESTONE_3.md":
                raise exc
            return real(self, *a, **k)

        monkeypatch.setattr(Path, "write_text", flaky)
        with pytest.raises(type(exc)):
            agent._append_carries({0: "A", 1: "B"}, entries, 2, str(tmp_path))
        monkeypatch.undo()
        folder = _milestones(tmp_path)
        assert not (folder / "MILESTONE_2.md").exists()
        assert not (folder / "MILESTONE_3.md").exists()
        assert (folder / "MILESTONE_1.md").read_text(encoding="utf-8") == "keep"


# ---------------------------------------------------------------------------
# M18: execute() single-owner and generation orchestration
# ---------------------------------------------------------------------------

CARRIED_HEADING = "## Carried from the directive"


def _body(n, extra=""):
    return (
        f"### Milestone {n}: Title {n}\n\n### Acceptance Criteria:\n1. It works.\n\n"
        f"### Verification:\n* Run the tests.\n{extra}"
    )


def _project(tmp_path, golden=None, contract=None, directive=EMBEDDED_DIRECTIVE):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    path = src / "directive.md"
    if golden is not None:
        (src / "directive.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (src / "directive.contract.md").write_text(contract, encoding="utf-8")
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    state = {
        "agent_name": "",
        "directive": directive,
        "project_context": str(root),
        "metadata": {"directive_path": str(path)},
    }
    return state, root


def _existing(root, *numbers, text="keep"):
    folder = _milestones(root)
    folder.mkdir(parents=True, exist_ok=True)
    for n in numbers:
        (folder / f"MILESTONE_{n}.md").write_text(text, encoding="utf-8")


def _read(root, n):
    return (_milestones(root) / f"MILESTONE_{n}.md").read_text(encoding="utf-8")


def _primitive(agent, make=_body):
    mock = AsyncMock(side_effect=lambda prompt, n: make(n))
    agent._generate_with_retry = mock
    return mock


def _composer(agent, make=_body):
    seen = {}

    async def fake(num, title, description, plan_text, contract_excerpt=""):
        seen[num] = contract_excerpt
        return (num, make(num))

    agent._generate_milestone = fake
    return seen


def _warnings(caplog):
    return _messages(caplog, logging.WARNING)


class TestExecuteValidation:
    @pytest.mark.parametrize("key", ["directive", "project_context"])
    @pytest.mark.parametrize("value", [None, "", "absent"])
    async def test_missing_or_empty_required_key_raises(self, agent, tmp_path, key, value):
        state, _ = _project(tmp_path)
        if value == "absent":
            del state[key]
        else:
            state[key] = value
        agent._derive_stage65_sidecars = AsyncMock()
        with pytest.raises(ValueError) as ei:
            await agent.execute(state)
        assert str(ei.value).startswith(f"LSEAgent.execute requires state['{key}']")
        agent._derive_stage65_sidecars.assert_not_called()

    async def test_execute_binds_directive_path_fail_loud_before_any_sibling(self, agent):
        agent._derive_stage65_sidecars = AsyncMock()
        state = {"directive": "d", "project_context": "p", "metadata": {}, "agent_name": ""}
        with pytest.raises(KeyError):
            await agent.execute(state)
        agent._derive_stage65_sidecars.assert_not_called()

    async def test_duplicate_ordinal_raises_before_generation(self, agent, monkeypatch):
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", "plan"))
        monkeypatch.setattr(
            engineering, "_parse_plan", lambda text: [(1, "A", "a"), (1, "B", "b")]
        )
        agent._compute_scope_map = MagicMock()
        agent._finalize_plan = MagicMock()
        agent._run_phase2_generation = AsyncMock()
        agent._generate_milestone = AsyncMock()
        state = {
            "directive": "d",
            "project_context": "p",
            "metadata": {"directive_path": "x/d.md"},
            "agent_name": "",
        }
        with pytest.raises(RuntimeError) as ei:
            await agent.execute(state)
        assert str(ei.value).startswith("Duplicate milestone ordinal 1 in the parsed plan. ")
        assert agent._generate_milestone.call_count == 0
        assert agent._run_phase2_generation.call_count == 0
        agent._finalize_plan.assert_not_called()
        agent._compute_scope_map.assert_not_called()


class TestExecuteWiring:
    async def test_check_is_called_once_with_the_values_it_needs(self, agent):
        agent._derive_stage65_sidecars = AsyncMock(
            return_value=("c", "g", "1. A — a\n2. B — b")
        )
        agent._compute_scope_map = MagicMock(return_value={})
        agent._slice_to_excerpts = MagicMock(return_value={})
        agent._finalize_plan = MagicMock(return_value=9)
        agent._run_phase2_generation = AsyncMock(return_value="RESULTS")
        agent._check_phase2_results = MagicMock()
        agent._append_carries = MagicMock()
        agent._warn_dropped_must_carries = MagicMock()
        agent._warn_absence_prescriptions = MagicMock()
        agent._warn_false_carried_citations = MagicMock()
        state = {
            "directive": "d",
            "project_context": "proj",
            "metadata": {"directive_path": "x/d.md"},
            "agent_name": "",
        }
        out = await agent.execute(state)
        assert out is state
        assert state["agent_name"] == "lead_systems_engineer"
        agent._run_phase2_generation.assert_awaited_once()
        gen_args = agent._run_phase2_generation.call_args.args
        assert gen_args[4] == "proj" and gen_args[3] == 9
        agent._check_phase2_results.assert_called_once()
        check_args = agent._check_phase2_results.call_args.args
        assert check_args[0] == "RESULTS"
        assert check_args[1] is gen_args[0]
        assert check_args[2] == 9
        assert check_args[3] == "proj"
        assert state["milestones_content"] == [
            str((Path("proj") / ".ai" / "milestones" / f"MILESTONE_{n}.md").resolve())
            for n in (9, 10)
        ]


OFFSET_CONTRACT = (
    "## 1 Global\nGLOBAL-MARK\n\n## 2 Alpha\nALPHA-MARK\n\n## 3 Beta\nBETA-MARK\n\n"
    "## 4 Unmapped\nUNMAPPED-MARK\n"
)
OFFSET_GOLDEN = (
    "**Global sections:** §1\n\n"
    "20. Alpha (Covers Contract §2)\n21. Beta (Covers Contract §3)\n"
)


class TestExecuteRouting:
    async def test_execute_renumbering_really_ran_on_the_offset_golden(self, agent, tmp_path):
        state, root = _project(tmp_path, OFFSET_GOLDEN, OFFSET_CONTRACT)
        _existing(root, 5)
        seen = _composer(agent)
        await agent.execute(state)
        assert sorted(seen) == [6, 7]
        assert "ALPHA-MARK" in seen[6] and "BETA-MARK" not in seen[6]
        assert "BETA-MARK" in seen[7] and "ALPHA-MARK" not in seen[7]
        assert "GLOBAL-MARK" in seen[6] and "GLOBAL-MARK" in seen[7]
        assert "UNMAPPED-MARK" not in seen[6] and "UNMAPPED-MARK" not in seen[7]
        assert _read(root, 5) == "keep"
        assert state["milestones_content"] == [
            str((_milestones(root) / f"MILESTONE_{n}.md").resolve()) for n in (6, 7)
        ]

    async def test_a_bullet_with_no_coverage_map_shifts_nothing(self, agent, tmp_path):
        contract = "## 1 G\nG-MARK\n\n## 2 One\nONE-MARK\n\n## 3 Three\nTHREE-MARK\n"
        golden = (
            "**Global sections:** §1\n\n1. A (Covers Contract §2)\n2. B\n"
            "3. C (Covers Contract §3)\n"
        )
        state, _ = _project(tmp_path, golden, contract)
        seen = _composer(agent)
        await agent.execute(state)
        assert "ONE-MARK" in seen[1]
        assert seen[2] == ""
        assert "THREE-MARK" in seen[3] and "ONE-MARK" not in seen[3]

    async def test_one_response_per_milestone_is_written_byte_for_byte(self, agent, tmp_path):
        state, root = _project(tmp_path)

        def make(n):
            return _body(n, f"\n### Milestone 99: decoy {n}\n* Kept.\n")

        primitive = _primitive(agent, make)
        await agent.execute(state)
        assert primitive.call_count == 2
        for n in (1, 2):
            assert _read(root, n) == make(n)


class TestComposer:
    async def test_generate_milestone_is_a_thin_composer(self, agent):
        agent._render_milestone_prompt = MagicMock(return_value=("s", "h"))
        agent._generate_with_retry = AsyncMock(return_value="C")
        out = await agent._generate_milestone(7, "T", "d", "plan", contract_excerpt="X")
        assert out == (7, "C")
        agent._render_milestone_prompt.assert_called_once_with(
            7, "T", "d", "plan", contract_excerpt="X"
        )
        agent._generate_with_retry.assert_awaited_once_with(("s", "h"), 7)


GATE_CONTRACT = (
    "## 1 Global\ng\n\n## 4 Four\nf\n\n### 4.1 A\na\n\n#### 4.1.1 Aa\naa\n\n### 4.2 B\nb\n"
)
COVERAGE_MSG = "contract sections in no milestone slice: {} — prescription the LSE will never see"


def _dark(caplog):
    return [m for m in _warnings(caplog) if m.startswith("contract sections in no milestone")]


class TestCoverageSweep:
    async def test_uncovered_sections_use_ancestor_and_descendant_closure(
        self, agent, tmp_path, caplog
    ):
        golden = "**Global sections:** §1\n\n1. A (Covers Contract §4.1)\n"
        state, _ = _project(tmp_path, golden, GATE_CONTRACT)
        _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        assert _dark(caplog) == [COVERAGE_MSG.format("['4.2']")]

    async def test_uncovered_sections_skipped_when_nothing_was_sliced(
        self, agent, tmp_path, caplog
    ):
        state, _ = _project(tmp_path, "1. A\n", GATE_CONTRACT)
        _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        assert _dark(caplog) == []

    async def test_a_fully_covered_contract_logs_no_uncovered_sections(
        self, agent, tmp_path, caplog
    ):
        golden = "**Global sections:** §1\n\n1. A (Covers Contract §4)\n"
        state, _ = _project(tmp_path, golden, GATE_CONTRACT)
        _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        assert _dark(caplog) == []

    async def test_a_gate_exempts_itself_and_its_descendants_only(self, agent, tmp_path, caplog):
        golden = (
            "**Global sections:** §1\n**Gate sections:** §4.1\n\n"
            "1. A (Covers Contract §1)\n"
        )
        state, _ = _project(tmp_path, golden, GATE_CONTRACT)
        _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        assert _dark(caplog) == [COVERAGE_MSG.format("['4', '4.2']")]

    async def test_a_gate_range_is_expanded(self, agent, tmp_path, caplog):
        contract = "## 1 G\ng\n\n## 7 S\ns\n" + "".join(
            f"\n### 7.{i} X\nx{i}\n" for i in (1, 2, 3, 4)
        )
        golden = (
            "**Global sections:** §1\n**Gate sections:** §7.1–7.3\n\n"
            "1. A (Covers Contract §1)\n"
        )
        state, _ = _project(tmp_path, golden, contract)
        _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        assert _dark(caplog) == [COVERAGE_MSG.format("['7', '7.4']")]

    async def test_a_gate_is_never_added_to_a_slice(self, agent, tmp_path, caplog):
        contract = (
            "## 7 S\ns\n\n### 7.1 One\nP71\n\n### 7.2 Two\nP72\n\n#### 7.2.1 Deep\nP721\n"
        )
        golden = (
            "**Global sections:** §7\n**Gate sections:** §7.2\n\n"
            "1. A (Covers Contract §7.1)\n"
        )
        golden = golden.replace("§7\n", "§7.1\n", 1)
        state, _ = _project(tmp_path, golden, contract)
        seen = _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        assert _dark(caplog) == []
        assert "P71" in seen[1]
        assert "P72" not in seen[1] and "P721" not in seen[1]


def _index_cells(root):
    lines = (root / ".ai" / "synthesis" / "INDEX.md").read_text(encoding="utf-8").splitlines()
    return lines, [[c.strip() for c in line.strip("|").split("|")] for line in lines[2:]]


class TestArchive:
    HEADER = "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"

    def test_writes_system_prompts_and_index(self, agent, tmp_path, caplog):
        entries = [(4, "Alpha", "a"), (5, "Beta", "b")]
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            agent._archive_lse_inputs(entries, "plan", {0: "## 1 x\nbody\n"}, 4, str(tmp_path))
        folder = tmp_path / ".ai" / "synthesis"
        assert (folder / "SYSTEM.md").read_text(encoding="utf-8") == PERSONA_TEXT
        human = agent._render_milestone_prompt(
            4, "Alpha", "a", "plan", contract_excerpt="## 1 x\nbody\n"
        )[1]
        assert (folder / "MILESTONE_4.prompt.md").read_text(encoding="utf-8") == human
        assert (folder / "MILESTONE_5.prompt.md").is_file()
        lines, cells = _index_cells(tmp_path)
        assert lines[0] == self.HEADER
        assert lines[1] == "|---|---|---|---|---|---|"
        assert cells[0] == ["4", "Alpha", "gemini-test", f"{len(human):,}", "12", "1"]
        assert cells[1][5] == "—"
        assert f"LSE synthesis inputs archived: 2 prompts → {folder}" in _messages(caplog)

    def test_a_later_plan_appends_to_the_index(self, agent, tmp_path):
        agent._archive_lse_inputs([(4, "Alpha", ""), (5, "Beta", "")], "p", {}, 4, str(tmp_path))
        agent._archive_lse_inputs([(6, "Gamma", "")], "p", {}, 6, str(tmp_path))
        lines, cells = _index_cells(tmp_path)
        assert lines[0] == self.HEADER and lines[1] == "|---|---|---|---|---|---|"
        assert [c[1] for c in cells] == ["Alpha", "Beta", "Gamma"]

    def test_a_replanned_milestone_replaces_its_row(self, agent, tmp_path):
        agent._archive_lse_inputs([(4, "Alpha", ""), (5, "Beta", "")], "p", {}, 4, str(tmp_path))
        agent._archive_lse_inputs([(5, "Beta again", "")], "p", {}, 5, str(tmp_path))
        _, cells = _index_cells(tmp_path)
        assert [(c[0], c[1]) for c in cells] == [("4", "Alpha"), ("5", "Beta again")]

    def test_the_model_column_is_the_configured_model(self, blueprints, factory, monkeypatch, tmp_path):
        monkeypatch.setattr(engineering, "get_default_gemini_model", lambda: "gemini-other")
        other = LSEAgent()
        other._archive_lse_inputs([(1, "A", "")], "p", {}, 1, str(tmp_path))
        _, cells = _index_cells(tmp_path)
        assert cells[0][2] == "gemini-other"

    def test_synthesis_index_keeps_a_letter_suffixed_section_distinct(self, agent, tmp_path):
        agent._archive_lse_inputs(
            [(1, "A", "")], "p", {0: "## 5.3 a\nx\n\n### 5.3b b\ny\n"}, 1, str(tmp_path)
        )
        _, cells = _index_cells(tmp_path)
        assert cells[0][5] == "5.3, 5.3b"

    def test_synthesis_index_reports_the_sections_in_each_slice(self, agent, tmp_path):
        excerpt = "## 1 a\n\n### 1.1 b\n\n## 1 again\n\n```\n## 9 fenced\n```\n"
        agent._archive_lse_inputs(
            [(1, "A", ""), (2, "B", "")], "p", {0: excerpt}, 1, str(tmp_path)
        )
        _, cells = _index_cells(tmp_path)
        assert cells[0][5] == "1, 1.1"
        assert cells[1][5] == "—"

    async def test_archive_runs_before_any_generation(self, agent, tmp_path):
        events = []
        agent._archive_lse_inputs = MagicMock(side_effect=lambda *a: events.append("archive"))

        async def fake(num, title, description, plan_text, contract_excerpt=""):
            events.append("generate")
            return (num, _body(num))

        agent._generate_milestone = fake
        entries = [(1, "A", "a"), (2, "B", "b")]
        excerpts = {0: "x"}
        await agent._run_phase2_generation(entries, "plan", excerpts, 1, str(tmp_path))
        assert events == ["archive", "generate", "generate"]
        agent._archive_lse_inputs.assert_called_once_with(
            entries, "plan", excerpts, 1, str(tmp_path)
        )


class TestGatherAndAtomicity:
    async def test_gather_cancellation_removes_the_window_and_keeps_synthesis(
        self, agent, tmp_path, caplog
    ):
        state, root = _project(tmp_path, "1. A\n2. B\n")
        _existing(root, 1)

        async def fake(num, title, description, plan_text, contract_excerpt=""):
            if num == 3:
                raise asyncio.CancelledError()
            return (num, _body(num))

        agent._generate_milestone = fake
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            with pytest.raises(RuntimeError) as ei:
                await agent.execute(state)
        assert str(ei.value) == (
            "Incomplete milestone generation: 1/2 succeeded. Missing milestones: [3]. "
            "Errors: ['CancelledError: ']"
        )
        folder = _milestones(root)
        assert not (folder / "MILESTONE_2.md").exists()
        assert not (folder / "MILESTONE_3.md").exists()
        assert _read(root, 1) == "keep"
        synthesis = root / ".ai" / "synthesis"
        assert (synthesis / "SYSTEM.md").is_file() and (synthesis / "INDEX.md").is_file()
        assert (synthesis / "MILESTONE_2.prompt.md").is_file()
        assert not any(m.startswith("LSE wrote") for m in _messages(caplog))

    async def test_an_incomplete_generation_writes_nothing(self, agent, tmp_path):
        agent._write_milestone = MagicMock()

        async def fake(num, title, description, plan_text, contract_excerpt=""):
            if num == 2:
                raise ValueError("boom")
            return (num, _body(num))

        agent._generate_milestone = fake
        with pytest.raises(RuntimeError) as ei:
            await agent._run_phase2_generation(
                [(1, "A", "a"), (2, "B", "b")], "plan", {}, 1, str(tmp_path)
            )
        assert str(ei.value) == (
            "Incomplete milestone generation: 1/2 succeeded. Missing milestones: [2]. "
            "Errors: ['ValueError: boom']"
        )
        agent._write_milestone.assert_not_called()

    async def test_a_malformed_result_is_reported_by_shape(self, agent, tmp_path):
        agent._generate_milestone = AsyncMock(side_effect=[(1, "x"), "bad"])
        with pytest.raises(RuntimeError) as ei:
            await agent._run_phase2_generation(
                [(1, "A", "a"), (2, "B", "b")], "plan", {}, 1, str(tmp_path)
            )
        assert "Errors: [\"invalid result shape: 'bad'\"]" in str(ei.value)

    @pytest.mark.parametrize("exc", [OSError("disk"), KeyboardInterrupt()])
    def test_a_failing_write_removes_the_window_and_keeps_earlier_files(
        self, agent, tmp_path, monkeypatch, exc
    ):
        state, root = _project(tmp_path, "1. A\n2. B\n3. C\n")
        _existing(root, 1)
        _primitive(agent)
        real = Path.write_text

        def flaky(self, *a, **k):
            if self.name == "MILESTONE_3.md":
                raise exc
            return real(self, *a, **k)

        monkeypatch.setattr(Path, "write_text", flaky)
        with pytest.raises(type(exc)):
            asyncio.run(agent.execute(state))
        monkeypatch.undo()
        for n in (2, 3, 4):
            assert not (_milestones(root) / f"MILESTONE_{n}.md").exists()
        assert _read(root, 1) == "keep"

    async def test_a_failed_check_removes_the_window(self, agent, tmp_path, caplog):
        state, root = _project(tmp_path, "1. A\n2. B\n")
        _existing(root, 1)
        _primitive(agent)

        def partial(num, content, project_context):
            if num == 2:
                path = _milestones(root) / f"MILESTONE_{num}.md"
                path.write_text(content, encoding="utf-8")
                return path
            return None

        agent._write_milestone = partial
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            with pytest.raises(RuntimeError) as ei:
                await agent.execute(state)
        assert str(ei.value) == "Missing expected milestone files: {3}"
        assert not (_milestones(root) / "MILESTONE_2.md").exists()
        assert _read(root, 1) == "keep"
        assert not any(m.startswith("LSE wrote") for m in _messages(caplog))

    async def test_a_failed_append_logs_no_summary(self, agent, tmp_path, caplog):
        state, _ = _project(tmp_path, "1. A\n")
        _primitive(agent)
        agent._append_carries = MagicMock(side_effect=OSError("disk"))
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            with pytest.raises(OSError):
                await agent.execute(state)
        assert not any(m.startswith("LSE wrote") for m in _messages(caplog))


class TestCheckPhase2Results:
    def test_near_miss_names_do_not_count(self, agent, tmp_path):
        folder = _milestones(tmp_path)
        folder.mkdir(parents=True)
        for name in (
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        ):
            (folder / name).write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError, match=r"^Missing expected milestone files: \{3\}$"):
            agent._check_phase2_results([], [(3, "T", "d")], 3, str(tmp_path))

    def test_a_complete_window_passes_and_is_kept(self, agent, tmp_path):
        entries = _write_window(tmp_path, 2, ["a", "b"])
        assert agent._check_phase2_results([], entries, 2, str(tmp_path)) is None
        assert _read(tmp_path, 2) == "a"


class TestWriteMilestone:
    def test_heading_is_stamped_with_the_file_number(self, agent, tmp_path):
        path = agent._write_milestone(6, "### Milestone 1: Foo\nbody\n", str(tmp_path))
        assert path == tmp_path / ".ai" / "milestones" / "MILESTONE_6.md"
        assert path.read_text(encoding="utf-8") == "### Milestone 6: Foo\nbody\n"

    def test_missing_heading_warns_and_keeps_content(self, agent, tmp_path, caplog):
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            path = agent._write_milestone(6, "just a body\n", str(tmp_path))
        assert path.read_text(encoding="utf-8") == "just a body\n"
        assert _warnings(caplog) == [
            "No '### Milestone' heading found to normalize in milestone 6"
        ]

    @pytest.mark.parametrize("sep", ["-", "–", "—", ":"])
    def test_a_leading_local_label_is_stripped(self, sep):
        joiner = f"M1{sep} " if sep == ":" else f"M1 {sep} "
        text = f"### Milestone 10: {joiner}Timing\nM1 - body\n### Milestone 11: M2 - Later\n"
        assert engineering._strip_local_label(text) == (
            "### Milestone 10: Timing\nM1 - body\n### Milestone 11: M2 - Later\n"
        )

    def test_a_trailing_local_label_is_stripped(self):
        text = "### Milestone 10: Report (M6)\nbody (M6)\n"
        assert engineering._strip_local_label(text) == "### Milestone 10: Report\nbody (M6)\n"

    @pytest.mark.parametrize(
        "title", ["M2M Bridge", "M2-Bridge", "M2", "(M6)", "M1 - ", "Retry M2 - later"]
    )
    def test_kept_titles_are_written_unchanged(self, agent, tmp_path, title):
        text = f"### Milestone 10: {title}\nbody\n"
        path = agent._write_milestone(10, text, str(tmp_path))
        assert path.read_text(encoding="utf-8") == text

    def test_a_blank_remaining_title_leaves_the_content_unchanged(self, monkeypatch):
        monkeypatch.setattr(
            engineering,
            "_LOCAL_LABEL_LEAD_RE",
            re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+"),
        )
        text = "### Milestone 10: M1 - \nbody\n"
        assert engineering._strip_local_label(text) == text


def _spy_sweeps(agent, caplog_logger=engineering.logger):
    calls = []
    for name in (
        "_append_carries",
        "_warn_dropped_must_carries",
        "_warn_absence_prescriptions",
        "_warn_false_carried_citations",
    ):
        real = getattr(agent, name)

        def make(name, real):
            def spy(*a, **k):
                calls.append(name)
                result = real(*a, **k)
                if name == "_warn_false_carried_citations":
                    caplog_logger.info("SPY-DONE")
                return result

            return spy

        setattr(agent, name, make(name, real))
    return calls


class TestSweepsThroughExecute:
    async def test_post_step_9_sweeps_run_in_order_before_the_summary(
        self, agent, tmp_path, caplog
    ):
        state, root = _project(tmp_path, "1. A\n2. B\n")
        _primitive(agent)
        calls = _spy_sweeps(agent)
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await agent.execute(state)
        assert calls == [
            "_append_carries",
            "_warn_dropped_must_carries",
            "_warn_absence_prescriptions",
            "_warn_false_carried_citations",
        ]
        messages = _messages(caplog)
        summary = "LSE wrote 2 milestone file(s) starting at MILESTONE_1.md."
        assert messages.count(summary) == 1
        assert messages.index("SPY-DONE") < messages.index(summary)

    @pytest.mark.parametrize(
        "line, template",
        [
            (
                "- A test asserts the stub raises NotImplementedError.",
                "Milestone 6 pins a placeholder body to NotImplementedError (the milestone "
                "that fills it in will break the test): {}",
            ),
            (
                "- The module contains no stubs.",
                "Milestone 6 prescribes an absence without the inspection-only marker (a "
                "test may assert a later method is absent): {}",
            ),
            (
                "Verify no `foo` remains for the module.",
                "Milestone 6 verifies a scoped absence (test it behaviourally; a source grep "
                "breaks when a later milestone uses the name for another purpose): {}",
            ),
        ],
    )
    async def test_each_absence_scan_warns_through_execute(
        self, agent, tmp_path, caplog, line, template
    ):
        state, root = _project(tmp_path, "1. A\n")
        _existing(root, 1, 2, 3, 4, 5)
        _primitive(agent, lambda n: _body(n, f"{line}\n"))
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        assert _warnings(caplog).count(template.format(line)) == 1

    async def test_drop_warnings_carry_the_file_number(self, agent, tmp_path, caplog):
        golden = "1. First `test_one`.\n2. Second.\n3. Third `test_three`.\n"
        state, root = _project(tmp_path, golden)
        _existing(root, 1, 2, 3, 4, 5)
        primitive = _primitive(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        drops = [m for m in _warnings(caplog) if "drops a test" in m]
        tail = "(a must-carry the planner did not keep): "
        assert drops == [
            f"Milestone 6 drops a test its golden bullet names {tail}test_one",
            f"Milestone 8 drops a test its golden bullet names {tail}test_three",
        ]
        assert primitive.call_count == 3
        assert _read(root, 6).startswith(_body(6).rstrip("\n"))

    async def test_the_must_carry_map_is_keyed_before_renumbering(self, agent, tmp_path, caplog):
        golden = "7. A `test_one`.\n8. B\n9. C `test_three`.\n"
        state, _ = _project(tmp_path, golden)
        _primitive(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        drops = [m for m in _warnings(caplog) if "drops a test" in m]
        assert [m.split(":")[0].split(" drops")[0] for m in drops] == ["Milestone 1", "Milestone 3"]

    async def test_a_name_is_checked_against_its_own_milestone_only(
        self, agent, tmp_path, caplog
    ):
        golden = "1. A `test_one`.\n2. B\n3. C `test_three`.\n"
        state, _ = _project(tmp_path, golden)
        _primitive(agent, lambda n: _body(n, {1: "test_one.\n", 3: "test_three.\n"}.get(n, "")))
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        assert [m for m in _warnings(caplog) if "drops a test" in m] == []

    async def test_a_name_on_the_wrong_milestone_is_still_a_drop(self, agent, tmp_path, caplog):
        golden = "1. A `test_one`.\n2. B\n3. C `test_three`.\n"
        state, _ = _project(tmp_path, golden)
        _primitive(agent, lambda n: _body(n, "test_three.\n" if n == 1 else ""))
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        drops = [m for m in _warnings(caplog) if "drops a test" in m]
        assert [m.rsplit(": ", 1)[1] for m in drops] == ["test_one", "test_three"]
        assert drops[1].startswith("Milestone 3 ")

    async def test_a_regex_literal_in_the_contract_is_warned_once(self, agent, tmp_path, caplog):
        literal = 're.compile(r"' + TAG + r'\s*foo"'
        contract = f"## 1 G\nx = {literal})\n"
        state, _ = _project(tmp_path, "1. A\n", contract)
        _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        expected = (
            "The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {literal}"
        )
        assert _warnings(caplog).count(expected) == 1

    async def test_a_code_span_the_strip_alters_is_warned_once_in_full(
        self, agent, tmp_path, caplog
    ):
        line = f"- `run {TAG} a.py now`"
        contract = f"## 1 G\ng\n\n## 2 Unsliced\n{line}\n"
        golden = "**Global sections:** §1\n\n1. A (Covers Contract §1)\n"
        state, _ = _project(tmp_path, golden, contract)
        _composer(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        expected = (
            "The @produces strip alters a code span before the planner sees it (keep the "
            f"tag outside the span, or split the marker into two adjacent literals): {line}"
        )
        assert _warnings(caplog).count(expected) == 1


class TestCarriedTextThroughExecute:
    PREAMBLE = engineering._CARRY_PREAMBLE

    async def test_the_carried_text_is_appended_after_generation(self, agent, tmp_path):
        golden = (
            f"1. First *Must-carry (amendment #12):* keep it. `{TAG} a.py`\n"
            "2. Second.\n"
        )
        state, root = _project(tmp_path, golden)
        _existing(root, 1, 2, 3, 4, 5)
        _primitive(agent)
        await agent.execute(state)
        appendices = engineering._carry_appendices(golden, "")
        assert "amendment #12" not in appendices[1] and TAG not in appendices[1]
        for n, ordinal in ((6, 1), (7, 2)):
            assert _read(root, n) == (
                _body(n).rstrip("\n")
                + f"\n\n{CARRIED_HEADING}\n\n{self.PREAMBLE}\n\n{appendices[ordinal]}\n"
            )
        assert _read(root, 5) == "keep"

    async def test_a_plan_with_no_golden_appends_nothing(self, agent, tmp_path):
        state, root = _project(tmp_path)
        _primitive(agent)
        await agent.execute(state)
        assert _read(root, 1) == _body(1)

    async def test_an_unresolvable_reference_raises_before_any_generation(
        self, agent, tmp_path
    ):
        golden = "1. One\n   *Carry:* §99 1\n"
        state, root = _project(tmp_path, golden, "## 1 X\nx\n")
        primitive = _primitive(agent)
        with pytest.raises(RuntimeError):
            await agent.execute(state)
        assert primitive.call_count == 0
        assert not (root / ".ai" / "milestones").exists()

    async def test_the_drop_sweep_reads_the_generation_not_the_appendix(
        self, agent, tmp_path, caplog
    ):
        golden = "1. Bullet `test_gone`. The module contains no stubs.\n"
        state, root = _project(tmp_path, golden)
        _primitive(agent)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            await agent.execute(state)
        warnings = _warnings(caplog)
        assert any("drops a test" in m and m.endswith("test_gone") for m in warnings)
        assert not any("prescribes an absence" in m for m in warnings)
        assert "test_gone" in _read(root, 1)

    async def test_the_archived_prompt_lacks_the_heading_and_the_file_has_it(
        self, agent, tmp_path
    ):
        state, root = _project(tmp_path, "1. One.\n")
        _primitive(agent)
        await agent.execute(state)
        prompt = (root / ".ai" / "synthesis" / "MILESTONE_1.prompt.md").read_text(
            encoding="utf-8"
        )
        assert CARRIED_HEADING not in prompt
        assert CARRIED_HEADING in _read(root, 1)

    async def test_a_clean_three_bullet_run_logs_the_append_count(self, agent, tmp_path, caplog):
        state, _ = _project(tmp_path, "1. A.\n2. B.\n3. C.\n")
        _primitive(agent)
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await agent.execute(state)
        assert (
            "Appended the directive's own text to 3 milestone file(s) under "
            "'## Carried from the directive'."
        ) in _messages(caplog)
