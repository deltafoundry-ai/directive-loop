import ast
import inspect
import logging
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import app.core.agents.engineering as engineering
from app.core.llm_factory import LLMResult
from app.core.agents.engineering import (
    LSEAgent,
    _NoRetryError,
    _extract_golden_path,
    _load_lse_persona,
    _normalize_section_id,
    _parse_plan,
)


@pytest.fixture
def persona_dir(tmp_path, monkeypatch):
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text("PERSONA TEXT é", encoding="utf-8")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    monkeypatch.setattr(engineering, "get_default_gemini_model", lambda: "test-model")
    return tmp_path


@pytest.fixture
def agent(persona_dir):
    with patch.object(engineering.llm_factory, "create_llm_client") as factory:
        factory.return_value.generate = AsyncMock()
        yield LSEAgent()


class TestConstruction:
    def test_factory_called_once_with_exact_kwargs(self, persona_dir):
        with patch.object(engineering.llm_factory, "create_llm_client") as factory:
            a = LSEAgent()
        factory.assert_called_once_with(
            provider="google", model=a._model, max_output_tokens=65536
        )
        assert a._llm is factory.return_value

    def test_model_from_config_loader(self, persona_dir):
        with patch.object(engineering, "get_default_gemini_model", return_value="m-x") as g, \
                patch.object(engineering.llm_factory, "create_llm_client") as factory:
            a = LSEAgent()
        g.assert_called_once_with()
        assert a._model == "m-x"
        assert factory.call_args.kwargs["model"] == "m-x"

    def test_persona_loaded_once_as_str(self, persona_dir):
        with patch.object(engineering.llm_factory, "create_llm_client"):
            a = LSEAgent()
        assert a._persona == "PERSONA TEXT é"

    def test_llm_config_not_forwarded(self, persona_dir):
        with patch.object(engineering.llm_factory, "create_llm_client") as factory:
            LSEAgent(llm_config={"model": "other", "timeout": 1})
        assert set(factory.call_args.kwargs) == {"provider", "model", "max_output_tokens"}
        assert factory.call_args.kwargs["model"] != "other"

    def test_missing_persona_raises_naming_path(self, tmp_path):
        with patch.object(engineering, "resolve_blueprints_dir", return_value=tmp_path), \
                patch.object(engineering.llm_factory, "create_llm_client") as factory:
            with pytest.raises(RuntimeError) as exc:
                LSEAgent()
        expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"
        assert str(exc.value).startswith(f"LSE persona file not found: {expected}")
        factory.assert_not_called()

    def test_persona_resolution_honours_blueprints_env(self, persona_dir):
        assert _load_lse_persona() == "PERSONA TEXT é"

    def test_load_persona_single_return_and_raise(self):
        tree = ast.parse(textwrap.dedent(inspect.getsource(_load_lse_persona)))
        nodes = list(ast.walk(tree))
        assert sum(isinstance(n, ast.Return) for n in nodes) == 1
        assert sum(isinstance(n, ast.Raise) for n in nodes) == 1

    def test_module_logger_is_name_derived(self):
        assert engineering.logger is logging.getLogger("app.core.agents.engineering")


def test_no_placeholder_function_bodies():
    tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))

    def is_placeholder(body):
        stmts = [
            s for s in body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                    and isinstance(s.value.value, str))
        ]
        if len(stmts) != 1:
            return not stmts
        s = stmts[0]
        if isinstance(s, ast.Pass):
            return True
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) \
                and s.value.value is Ellipsis:
            return True
        if isinstance(s, ast.Raise):
            exc = s.exc.func if isinstance(s.exc, ast.Call) else s.exc
            return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
        return False

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert not is_placeholder(node.body), node.name


class TestSharedHelpers:
    def test_directive_path(self, agent):
        state = {"agent_name": "x", "metadata": {"directive_path": "a/b/d.md"}}
        assert agent._directive_path(state) == Path("a/b/d.md")

    def test_sidecar(self, agent):
        assert agent._sidecar(Path("a/b/d.md"), ".contract.md") == Path("a/b/d.contract.md")

    def test_normalize_section_id(self):
        assert _normalize_section_id(" § 4.7.1 ") == "4.7.1"
        assert _normalize_section_id("4.7") == "4.7"
        assert _normalize_section_id("§4.3") == "4.3"


class TestGeneratePlan:
    async def test_logs_planning_mode_at_info(self, agent, caplog):
        agent._llm.generate.return_value = MagicMock(text="1. A")
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            await agent._generate_plan({"agent_name": "x", "metadata": {}, "directive": "D"})
        records = [r for r in caplog.records if r.getMessage() == "Generating milestone plan in planning mode."]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO

    async def test_log_precedes_generate(self, agent, caplog):
        order = []

        async def gen(system, prompt):
            order.append("generate")
            return MagicMock(text="t")

        agent._llm.generate.side_effect = gen
        handler = logging.Handler()
        handler.emit = lambda r: order.append("log")
        engineering.logger.addHandler(handler)
        old = engineering.logger.level
        engineering.logger.setLevel(logging.INFO)
        try:
            await agent._generate_plan({"agent_name": "x", "metadata": {}, "directive": "D"})
        finally:
            engineering.logger.removeHandler(handler)
            engineering.logger.setLevel(old)
        assert order == ["log", "generate"]

    async def test_prompt_assembly_three_sections_in_order(self, agent):
        agent._llm.generate.return_value = MagicMock(text="plan text")
        out = await agent._generate_plan(
            {"agent_name": "x", "metadata": {}, "directive": "MY DIRECTIVE"}
        )
        assert out == "plan text"
        system, human = agent._llm.generate.call_args.args
        assert system == agent._persona
        a = human.index("# Directive Content")
        b = human.index("# Supplementary Context")
        c = human.index("# Output Instructions")
        assert a < b < c
        assert "MY DIRECTIVE" in human[a:b]
        assert engineering._PLANNING_FORMAT_OVERRIDE in human[b:c]
        assert "List each milestone as: N. **MN - Title**: Brief description of scope." in human[c:]
        assert "# Directive\n" not in human


class TestExtractGoldenPath:
    def test_missing_wisdom(self):
        assert _extract_golden_path("# D\n### Golden Path\nbody\n") is None

    def test_missing_golden_path(self):
        assert _extract_golden_path("## Distilled Wisdom\nfoo\n") is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Other\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_golden_path_after_next_section_not_found(self):
        text = "## Distilled Wisdom\nx\n## Other\n### Golden Path\nbody\n"
        assert _extract_golden_path(text) is None

    def test_prefix_heading_match(self):
        text = "## Distilled Wisdom (v2)\n### Golden Path: steps\nbody\n"
        assert _extract_golden_path(text) == "body"

    def test_h1_ends_body(self):
        assert _extract_golden_path("## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n") == "body"

    def test_h4_does_not_end_body(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n"
        assert _extract_golden_path(text) == "body\n#### Sub\nmore"

    def test_empty_body_is_none(self):
        assert _extract_golden_path("## Distilled Wisdom\n### Golden Path\n### Pitfalls\n...") is None

    def test_h2_ends_body(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n## Next\nmore\n"
        assert _extract_golden_path(text) == "body"


class TestParsePlan:
    def test_em_dash(self):
        assert _parse_plan("1. Title — Scope") == [(1, "Title", "Scope")]

    def test_en_dash(self):
        assert _parse_plan("1. Title – Scope") == [(1, "Title", "Scope")]

    def test_bold_then_split(self):
        assert _parse_plan("12. **M12 - Derive: Sidecars and routing.**") == [
            (12, "M12 - Derive", "Sidecars and routing.")
        ]

    def test_first_separator_only(self):
        assert _parse_plan("1. A: b: c — d") == [(1, "A", "b: c — d")]

    def test_no_separator(self):
        assert _parse_plan("1. Just a title") == [(1, "Just a title", "")]

    def test_single_marker_strip(self):
        assert _parse_plan("-1. A — a\n**2. B** — b\n- 3. C — c") == [(3, "C", "c")]

    def test_prose_lines_skipped(self):
        text = "Here is the plan:\n\n1. **M1 - A**: a\n\nThat is all.\n"
        assert _parse_plan(text) == [(1, "M1 - A", "a")]

    def test_indented_lines_skipped(self):
        text = "1. **M1 - A**: a\n   2. nested — x\n\t3. tabbed — y\n2. **M2 - B**: b"
        assert _parse_plan(text) == [(1, "M1 - A", "a"), (2, "M2 - B", "b")]

    def test_continuation_not_joined(self):
        assert _parse_plan("1. A: scope\ncontinued text\n") == [(1, "A", "scope")]

    def test_empty(self):
        assert _parse_plan("") == []


# ---------------------------------------------------------------------------
# Milestone 11: _render_milestone_prompt, _PROMPT_CONTRACT, tag stripping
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
EXPECTED_PRECEDENCE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)
TAG = "@" "produces:"


class TestPromptContract:
    def test_prompt_contract_equals_literal(self):
        assert engineering._PROMPT_CONTRACT == EXPECTED_PROMPT_CONTRACT

    def test_precedence_rule_literal(self):
        assert engineering._PRECEDENCE_RULE == EXPECTED_PRECEDENCE

    @pytest.mark.parametrize(
        "surface,negation",
        [
            ("Acceptance-criteria lists (§7.1)", "do NOT rewrite them into new per-milestone criteria"),
            ("Numbered case-ladders", "do NOT merge branches whose outcomes coincide"),
            ("Test-coverage enumerations", "do NOT compress it to a sentence"),
            ("Tables and file inventories", "reproduce EVERY ROW, even when only VERIFYING the listed items"),
        ],
    )
    def test_arity_surface_line(self, surface, negation):
        lines = [
            ln for ln in engineering._PROMPT_CONTRACT.splitlines()
            if ln.startswith("- ") and surface in ln
        ]
        assert len(lines) == 1
        assert negation in lines[0]

    def test_headers_and_body_substrings_in_rendered(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "PLAN")
        for header in (
            "## VERBATIM FIDELITY (CRITICAL)",
            "## AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
            "## BINARY PROHIBITION SURFACES (CRITICAL)",
            "## ENUMERATION-ARITY PRESERVATION (CRITICAL)",
        ):
            assert header in content
        for sub in ("exception class names", "amendment provenance", "rejected alternative"):
            assert sub in content

    def test_human_content_ends_with_prompt_contract(self, agent):
        _, content = agent._render_milestone_prompt(1, "T", "D", "PLAN", "EX")
        assert content.endswith(EXPECTED_PROMPT_CONTRACT)


class TestRenderMilestonePrompt:
    def test_non_empty_excerpt_assembled_literal(self, agent):
        system, content = agent._render_milestone_prompt(3, "T", "D", "PLAN", "EXCERPT")
        assert system == agent._persona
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
            "```markdown\nEXCERPT\n```\n\n"
            f"{EXPECTED_PRECEDENCE}\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (T).\n\n"
            + EXPECTED_PROMPT_CONTRACT
        )
        assert content == expected

    def test_empty_excerpt_assembled_literal(self, agent):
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
            + EXPECTED_PROMPT_CONTRACT
        )
        assert content == expected
        assert "## Contract" not in content
        assert "Precedence Rule" not in content
        assert "```markdown" not in content

    def test_default_excerpt_is_empty(self, agent):
        assert agent._render_milestone_prompt(3, "T", "D", "PLAN") == \
            agent._render_milestone_prompt(3, "T", "D", "PLAN", "")

    def test_plan_text_verbatim_header_counts(self, agent):
        plan = "## VERBATIM FIDELITY (CRITICAL)\nbody"
        _, content = agent._render_milestone_prompt(1, "T", "D", plan, "EX")
        head = content[: content.index("# Supplementary Context")]
        assert head.count("## VERBATIM FIDELITY (CRITICAL)") == 1
        assert content.count("## VERBATIM FIDELITY (CRITICAL)") == 2

    def test_pure_no_io_no_llm(self, agent):
        boom = MagicMock(side_effect=OSError("io forbidden"))
        with patch.object(Path, "read_text", boom), \
                patch.object(Path, "write_text", boom), \
                patch("builtins.open", boom):
            result = agent._render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")
        assert isinstance(result, tuple) and len(result) == 2
        assert all(isinstance(x, str) for x in result)
        agent._llm.generate.assert_not_called()

    def test_tags_stripped_from_both_inputs(self, agent):
        plan = f"- keep this {TAG} SD-01/a rule\n@incident: cde-1-1 x\n"
        excerpt = f"line {TAG} SD-02/b stays\n@incident: cde-2-2 y"
        _, content = agent._render_milestone_prompt(1, "T", "D", plan, excerpt)
        assert "@" "produces" not in content
        assert "SD-01/a" not in content and "SD-02/b" not in content
        assert "- keep this rule\n" in content
        assert "line stays\n" in content
        assert "@incident: cde-1-1 x" in content
        assert "@incident: cde-2-2 y" in content

    def test_wrapped_tag_in_excerpt(self, agent):
        excerpt = f"Rule one {TAG}\nSD-09/z\nnext prescription"
        _, content = agent._render_milestone_prompt(1, "T", "D", "P", excerpt)
        assert "@" "produces" not in content
        assert "SD-09/z" not in content
        assert "next prescription" in content
        assert "Rule one" in content

    def test_prescription_naming_token_survives(self, agent):
        excerpt = f"The tag is `{TAG}`\nprose after it"
        _, content = agent._render_milestone_prompt(1, "T", "D", "P", excerpt)
        assert f"`{TAG}`\nprose after it" in content


class TestStripProducesTags:
    def test_no_tag_returns_same_object(self):
        text = "abc  \n\tdef \n"
        assert engineering._strip_produces_tags(text) is text

    def test_single_line_regex_pattern_and_sub(self):
        assert engineering._PRODUCES_TAG_RE.pattern == (
            r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"
        )
        assert engineering._PRODUCES_TAG_RE.sub("", "x @" "produces: SD-03/x[1] y") == "x y"

    def test_wrapped_regex_pattern(self):
        assert engineering._WRAPPED_PRODUCES_TAG_RE.pattern == (
            r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
        )

    def test_wrapped_own_line(self):
        assert engineering._strip_produces_tags("- " + TAG + "\nSD-03/x.y\nnext\n") == "-\n\nnext\n"

    def test_own_line_tag_leaves_two_blank_lines(self):
        assert engineering._strip_produces_tags("text\n" + TAG + "\nSD-03/x\nmore") == "text\n\n\nmore"

    def test_orphaned_bullets_dropped(self):
        text = f"keep\n- {TAG} SD-01/a\n1. {TAG} SD-02/b\nend"
        assert engineering._strip_produces_tags(text) == "keep\nend"

    @pytest.mark.parametrize("marker", ["*", "+", "-", "12."])
    def test_orphaned_marker_variants(self, marker):
        text = f"a\n{marker} {TAG} SD-01/a\nb"
        assert engineering._strip_produces_tags(text) == "a\nb"

    def test_tagged_line_keeps_prescription_and_eol(self):
        text = f"- Do the thing {TAG} SD-01/a  \nnext\n"
        assert engineering._strip_produces_tags(text) == "- Do the thing\nnext\n"

    def test_incident_not_stripped(self):
        text = f"@incident: cde-1-1 foo\n- x {TAG} SD-01/a\n"
        assert engineering._strip_produces_tags(text) == "@incident: cde-1-1 foo\n- x\n"

    def test_untagged_whitespace_preserved(self, agent):
        fenced = "```\ncode  \n\tindented\t\n```\n"
        plan = f"Prose line {TAG} SD-01/a here\n{fenced}tail \t\n"
        _, content = agent._render_milestone_prompt(1, "T", "D", plan)
        assert "Prose line here\n" in content
        assert fenced + "tail \t\n" in content

    def test_fixture_c_line_survives_in_strip(self):
        text = f"uses `{TAG}`\nprose\n"
        assert engineering._strip_produces_tags(text) == text


class TestNoPlaceholderBodies:
    def test_no_placeholder_function_bodies(self):
        tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = [
                s for s in node.body
                if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                        and isinstance(s.value.value, str))
            ]
            if len(body) != 1:
                continue
            stmt = body[0]
            placeholder = (
                isinstance(stmt, ast.Pass)
                or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                    and stmt.value.value is Ellipsis)
                or (isinstance(stmt, ast.Raise) and (
                    (isinstance(stmt.exc, ast.Name) and stmt.exc.id == "NotImplementedError")
                    or (isinstance(stmt.exc, ast.Call) and isinstance(stmt.exc.func, ast.Name)
                        and stmt.exc.func.id == "NotImplementedError")))
            )
            assert not placeholder, node.name


GOLDEN_DIRECTIVE = (
    "# Title\n\n## Distilled Wisdom\n### Golden Path\n1. **M1 - A**: do a\n2. **M2 - B**: do b\n"
)
EMBEDDED_BODY = "1. **M1 - A**: do a\n2. **M2 - B**: do b"


def _state(directive_path, directive="# Plain directive\n\nNo golden path here.\n"):
    return {"directive": directive, "metadata": {"directive_path": str(directive_path)}}


def _records(caplog, startswith):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(startswith)]


class TestDeriveStage65Sidecars:
    async def test_d3_sd_class_without_golden_raises(self, agent, tmp_path):
        path = tmp_path / "SD_03a_Planning_Engine.md"
        path.write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError) as exc:
            await agent._derive_stage65_sidecars(_state(path, GOLDEN_DIRECTIVE))
        assert "SD_03a_Planning_Engine.golden.md" in str(exc.value)
        assert "Framework Architect close packet" in str(exc.value)

    async def test_d3_raises_even_with_frozen_sidecar_and_does_not_plan(self, agent, tmp_path):
        path = tmp_path / "SD_01_Foundation.md"
        path.write_text("x", encoding="utf-8")
        (tmp_path / "SD_01_Foundation.frozen.md").write_text("frozen", encoding="utf-8")
        with pytest.raises(RuntimeError) as exc:
            await agent._derive_stage65_sidecars(_state(path, GOLDEN_DIRECTIVE))
        assert "SD_01_Foundation.golden.md" in str(exc.value)
        assert "Framework Architect close packet" in str(exc.value)
        agent._llm.generate.assert_not_called()

    async def test_sd_class_with_golden_does_not_raise(self, agent, tmp_path):
        path = tmp_path / "SD_01_Foundation.md"
        (tmp_path / "SD_01_Foundation.golden.md").write_text("G", encoding="utf-8")
        assert await agent._derive_stage65_sidecars(_state(path)) == ("", "G", "G")

    @pytest.mark.parametrize("stem", ["SD-DOCS", "CUSTOM_TASK", "FEATURE_X"])
    async def test_non_sd_class_falls_through_to_tier5(self, agent, tmp_path, stem):
        agent._llm.generate.return_value = MagicMock(text="1. **M1 - X**: y")
        out = await agent._derive_stage65_sidecars(_state(tmp_path / f"{stem}.md"))
        assert out == ("", "", "1. **M1 - X**: y")

    async def test_non_sd_class_falls_through_to_tier4(self, agent, tmp_path):
        out = await agent._derive_stage65_sidecars(
            _state(tmp_path / "SD-DOCS.md", GOLDEN_DIRECTIVE)
        )
        assert out == ("", "", EMBEDDED_BODY)

    async def test_tier3_triple_and_log_equality(self, agent, tmp_path, caplog):
        path = tmp_path / "CUSTOM_TASK.md"
        contract_path = tmp_path / "CUSTOM_TASK.contract.md"
        golden_path = tmp_path / "CUSTOM_TASK.golden.md"
        contract_path.write_text("CONTRACT é", encoding="utf-8")
        golden_path.write_text("GOLDEN é", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            out = await agent._derive_stage65_sidecars(_state(path, GOLDEN_DIRECTIVE))
        assert out == ("CONTRACT é", "GOLDEN é", "GOLDEN é")
        assert _records(caplog, "Stage 6.5 Tier 3") == [
            f"Stage 6.5 Tier 3: routing on golden path sidecar {golden_path}."
        ]
        assert _records(caplog, "Stage 6.5: loaded") == [
            f"Stage 6.5: loaded contract sidecar {contract_path}."
        ]
        assert _records(caplog, "Stage 6.5 Tier 4") == []
        assert _records(caplog, "Stage 6.5 Tier 5") == []
        agent._llm.generate.assert_not_called()

    async def test_tier3_wins_over_embedded_golden(self, agent, tmp_path):
        path = tmp_path / "CUSTOM_TASK.md"
        (tmp_path / "CUSTOM_TASK.golden.md").write_text("SIDECAR", encoding="utf-8")
        out = await agent._derive_stage65_sidecars(_state(path, GOLDEN_DIRECTIVE))
        assert out == ("", "SIDECAR", "SIDECAR")

    async def test_tier4_keeps_contract_and_logs(self, agent, tmp_path, caplog):
        path = tmp_path / "CUSTOM_TASK.md"
        (tmp_path / "CUSTOM_TASK.contract.md").write_text("CONTRACT", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            out = await agent._derive_stage65_sidecars(_state(path, GOLDEN_DIRECTIVE))
        assert out == ("CONTRACT", "", EMBEDDED_BODY)
        agent._llm.generate.assert_not_called()
        assert _records(caplog, "Stage 6.5 Tier 4") == [
            "Stage 6.5 Tier 4: routing on the embedded Golden Path in CUSTOM_TASK.md."
        ]
        assert _records(caplog, "Stage 6.5 Tier 5") == []

    async def test_tier5_keeps_contract_and_logs(self, agent, tmp_path, caplog):
        path = tmp_path / "CUSTOM_TASK.md"
        (tmp_path / "CUSTOM_TASK.contract.md").write_text("CONTRACT", encoding="utf-8")
        with patch.object(
            LSEAgent, "_generate_plan", new=AsyncMock(return_value="PLAN")
        ) as gen, caplog.at_level(logging.INFO, logger=engineering.__name__):
            state = _state(path)
            out = await agent._derive_stage65_sidecars(state)
        gen.assert_awaited_once_with(state)
        assert out == ("CONTRACT", "", "PLAN")
        assert out[0] != ""
        assert _records(caplog, "Stage 6.5 Tier 5") == [
            "Stage 6.5 Tier 5: no golden path for CUSTOM_TASK.md; generating a plan."
        ]
        assert _records(caplog, "Stage 6.5 Tier 4") == []

    async def test_missing_contract_returns_empty_and_no_log(self, agent, tmp_path, caplog):
        path = tmp_path / "CUSTOM_TASK.md"
        (tmp_path / "CUSTOM_TASK.golden.md").write_text("G", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            out = await agent._derive_stage65_sidecars(_state(path))
        assert out[0] == ""
        assert "Stage 6.5: loaded contract sidecar" not in caplog.text

    async def test_directive_is_content_never_a_path(self, agent, tmp_path, monkeypatch):
        decoy = tmp_path / "decoy.md"
        decoy.write_text(GOLDEN_DIRECTIVE, encoding="utf-8")
        directive_str = str(decoy)
        path = tmp_path / "CUSTOM_TASK.md"
        agent._llm.generate.return_value = MagicMock(text="LLM PLAN")
        built: list = []
        real_path = engineering.Path

        class SpyPath(type(real_path())):
            def __new__(cls, *args, **kwargs):
                built.append(args)
                return real_path(*args, **kwargs)

        monkeypatch.setattr(engineering, "Path", SpyPath)
        out = await agent._derive_stage65_sidecars(_state(path, directive_str))
        assert out == ("", "", "LLM PLAN")
        assert all(directive_str not in map(str, args) for args in built)
        assert built
        sent = agent._llm.generate.call_args.args[1]
        assert directive_str in sent
        assert "do a" not in sent

    async def test_missing_metadata_key_raises_value_error(self, agent):
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars({"directive": "text"})

    @pytest.mark.parametrize("metadata", [{}, {"directive_path": ""}])
    async def test_an_absent_directive_path_raises_before_any_tier(self, agent, metadata):
        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars(
                {"directive": GOLDEN_DIRECTIVE, "metadata": metadata}
            )
        agent._llm.generate.assert_not_called()

    async def test_missing_directive_key_raises_key_error(self, agent, tmp_path):
        with pytest.raises(KeyError):
            await agent._derive_stage65_sidecars(
                {"metadata": {"directive_path": str(tmp_path / "X.md")}}
            )
        with pytest.raises(KeyError):
            await agent._derive_stage65_sidecars({})

    async def test_empty_golden_body_falls_to_tier5(self, agent, tmp_path, caplog):
        directive = "## Distilled Wisdom\n### Golden Path\n   \n"
        assert _extract_golden_path(directive) is None
        agent._llm.generate.return_value = MagicMock(text="PLAN")
        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            out = await agent._derive_stage65_sidecars(
                _state(tmp_path / "CUSTOM_TASK.md", directive)
            )
        assert out == ("", "", "PLAN")
        assert _records(caplog, "Stage 6.5 Tier 4") == []
        assert len(_records(caplog, "Stage 6.5 Tier 5")) == 1


# ---------------------------------------------------------------------------
# M13: _compute_scope_map / _mask_code
# ---------------------------------------------------------------------------

_FALLBACK_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one — add coverage maps to the golden path to enable scoping."
)
_NS = engineering.__name__


def _golden(globals_line="**Global sections:** §1", *bullets):
    lines = []
    if globals_line is not None:
        lines.append(globals_line)
        lines.append("")
    for i, b in enumerate(bullets, 1):
        lines.append(f"{i}. **M{i}** {b}")
    return "\n".join(lines) + "\n"


def _scope(agent, golden, plan=None, contract="contract"):
    return agent._compute_scope_map(plan, contract, golden)


class TestMaskCode:
    def test_fence_masks_following_heading(self):
        text = "## 1 A\n```\n## 2 B\n"
        out = engineering._mask_code(text)
        assert out.splitlines()[0] == "## 1 A"
        assert out.splitlines()[2].strip() == ""
        assert len(out) == len(text)
        assert out.count("\n") == text.count("\n")

    def test_tilde_is_not_a_fence(self):
        text = "~~~\nkeep\n~~~\n"
        assert engineering._mask_code(text) == text

    def test_inline_span_blanked_offsets_preserved(self):
        text = "a `b c` d ``x y`` e\n"
        out = engineering._mask_code(text)
        assert len(out) == len(text)
        assert out == "a       d         e\n"

    def test_unpaired_backtick_does_not_pair_across_lines(self):
        text = "one ` tick\ntwo `span` here\n"
        out = engineering._mask_code(text)
        assert out.splitlines()[0] == "one ` tick"
        assert out.splitlines()[1] == "two        here"


class TestComputeScopeMap:
    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(self, agent, caplog, contract):
        with caplog.at_level(logging.DEBUG, logger=_NS):
            assert agent._compute_scope_map(None, contract, "no maps") == {}
        assert caplog.records == []

    def test_no_coverage_maps_falls_back_with_verbatim_warning(self, agent, caplog):
        with caplog.at_level(logging.DEBUG, logger=_NS):
            out = _scope(agent, "**Global sections:** §1\n1. **M1** nothing\n")
        assert out == {}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [r.getMessage() for r in warnings] == [_FALLBACK_WARNING]

    def test_missing_global_sections_raises_runtime_error(self, agent):
        with pytest.raises(RuntimeError) as exc:
            _scope(agent, "1. **M1** (Covers Contract §4.1)\n")
        assert str(exc.value) == (
            "Stage 6.5 golden path carries coverage maps but no "
            "'**Global sections:**' header."
        )

    def test_per_milestone_scope_isolation(self, agent):
        golden = _golden(
            "**Global sections:** §1 + §2",
            "(Covers Contract §4.1 + §4.2)",
            "(Covers Contract §5.1)",
        )
        out = _scope(agent, golden)
        assert out == {1: ["1", "2", "4.1", "4.2"], 2: ["1", "2", "5.1"]}
        assert not set(out[1]) & {"5.1"}
        assert not set(out[2]) & {"4.1", "4.2"}

    def test_range_expansion(self, agent):
        golden = _golden("**Global sections:** §1-§3", "(Covers Contract §4.7.1-4.7.3)")
        assert _scope(agent, golden) == {
            1: ["1", "2", "3", "4.7.1", "4.7.2", "4.7.3"]
        }

    @pytest.mark.parametrize(
        "payload,expected",
        [
            ("§4.7.1–4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4–6", ["4", "5", "6"]),
            ("§4.7.1—4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4.7.1-3", ["4.7.1", "4.7.2", "4.7.3"]),
            ("§4-6", ["4", "5", "6"]),
        ],
    )
    def test_dash_forms(self, agent, payload, expected):
        out = _scope(agent, _golden("**Global sections:** §1", f"(Covers Contract {payload})"))
        assert out == {1: ["1"] + expected}

    def test_en_dash_separator(self, agent):
        en = _scope(agent, _golden("**Global sections:** §1", "(Covers Contract §4.7.1–4.7.3)"))
        hy = _scope(agent, _golden("**Global sections:** §1", "(Covers Contract §4.7.1-4.7.3)"))
        assert en == hy == {1: ["1", "4.7.1", "4.7.2", "4.7.3"]}
        assert _scope(agent, _golden("**Global sections:** §1", "(Covers Contract §4–6)")) == {
            1: ["1", "4", "5", "6"]
        }

    def test_em_dash_separator(self, agent):
        out = _scope(agent, _golden("**Global sections:** §1", "(Covers Contract §4.7.1—4.7.3)"))
        assert out == {1: ["1", "4.7.1", "4.7.2", "4.7.3"]}

    def test_globals_plus_separator_leads_every_list(self, agent):
        golden = _golden(
            "**Global sections:** §1 + §2",
            "(Covers Contract §4.1)",
            "(Covers Contract §5.1)",
        )
        out = _scope(agent, golden)
        assert out[1][:2] == ["1", "2"] and out[2][:2] == ["1", "2"]

    def test_coverage_map_plus_and_comma_separators(self, agent):
        golden = _golden("**Global sections:** §1", "(Covers Contract §4.8.1 + §4.8.2, §4.10)")
        assert _scope(agent, golden) == {1: ["1", "4.8.1", "4.8.2", "4.10"]}

    def test_plus_joining_id_and_range(self, agent):
        golden = _golden("**Global sections:** §1", "(Covers Contract §4.6 + §4.7.1-4.7.3)")
        assert _scope(agent, golden)[1][1:] == ["4.6", "4.7.1", "4.7.2", "4.7.3"]

    def test_ranged_globals_header(self, agent):
        golden = _golden(
            "**Global sections:** §1-§3 + §6",
            "(Covers Contract §4.1)",
            "(Covers Contract §4.2)",
        )
        out = _scope(agent, golden)
        assert out[1][:4] == ["1", "2", "3", "6"]
        assert out[2][:4] == ["1", "2", "3", "6"]

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(self, agent):
        golden = _golden(
            "**Global sections:** §9 + §2 + §9",
            "(Covers Contract §7, §2, §4.1, §7, §3)",
        )
        assert _scope(agent, golden) == {1: ["9", "2", "7", "4.1", "3"]}

    @pytest.mark.parametrize(
        "payload,expected",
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
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(self, agent, payload, expected):
        out = _scope(agent, _golden("**Global sections:** §1", f"(Covers Contract {payload})"))
        assert out == {1: ["1"] + expected}

    def test_empty_range_part_kept(self, agent):
        out = _scope(agent, _golden("**Global sections:** §1", "(Covers Contract §4.1–§)"))
        assert out == {1: ["1", "4.1", ""]}

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(self, agent):
        golden = "**Global sections:** §1\n\n1. **M1** text (Covers Contract §4.1\n   + §4.2)\n"
        assert engineering._COVERAGE_MAP_RE.search(golden) is not None
        assert _scope(agent, golden, plan=[]) == {}

    def test_marker_with_no_payload_gives_fallback(self, agent, caplog):
        with caplog.at_level(logging.WARNING, logger=_NS):
            out = _scope(agent, "1. **M1** x (Covers Contract )\n")
        assert out == {}
        assert [r.getMessage() for r in caplog.records] == [_FALLBACK_WARNING]

    def test_marker_with_non_id_payload_present_with_globals(self, agent):
        out = _scope(agent, _golden("**Global sections:** §1", "(Covers Contract see note)"))
        assert out == {1: ["1"]}

    def test_unmapped_bullet_absent_and_pre_bullet_map_ignored(self, agent):
        golden = (
            "**Global sections:** §1\n"
            "preamble (Covers Contract §9)\n"
            "1. **M1** no map\n"
            "## Heading\n"
            "2. **M2** (Covers Contract §4.1)\n"
            "Unindented note (Covers Contract §4.2)\n"
        )
        assert _scope(agent, golden) == {2: ["1", "4.1", "4.2"]}

    def test_indented_continuation_and_indented_number_attribute_to_parent(self, agent):
        golden = (
            "**Global sections:** §1\n"
            "1. **M1**\n"
            "   continuation (Covers Contract §4.1)\n"
            "   2. indented (Covers Contract §4.2)\n"
        )
        out = _scope(agent, golden)
        assert out == {1: ["1", "4.1", "4.2"]}
        assert 2 not in out

    def test_tolerant_plan_entries(self, agent):
        golden = _golden("**Global sections:** §1", "(Covers Contract §4.1)")
        expected = {1: ["1", "4.1"]}
        assert _scope(agent, golden, plan=None) == expected
        bad = [5, None, ("x", "t", "s"), (), (1, "t", "s"), ("2", "t", "s")]
        assert _scope(agent, golden, plan=bad) == expected

    def test_logs_scope_map_summary(self, agent, caplog):
        golden = (
            "**Global sections:** §1-§3\n"
            "1. **M1** (Covers Contract §4.1)\n"
            "2. **M2** unmapped\n"
            "3. **M3** (Covers Contract §4.2)\n"
        )
        with caplog.at_level(logging.INFO, logger=_NS):
            out = _scope(agent, golden)
        assert sorted(out) == [1, 3]
        infos = [r for r in caplog.records if r.levelno == logging.INFO]
        assert [r.getMessage() for r in infos] == [
            "Stage 6.5: computed a scope map for 2 milestone(s) over 3 global section(s)."
        ]

    def test_logs_uncovered_plan_ordinals_in_plan_order(self, agent, caplog):
        golden = _golden("**Global sections:** §1", "(Covers Contract §4.1)")
        plan = [(3, "c", ""), (1, "a", ""), (2, "b", "")]
        with caplog.at_level(logging.DEBUG, logger=_NS):
            _scope(agent, golden, plan=plan)
        debugs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
        assert debugs == [
            "Stage 6.5: plan entries [3, 2] carry no coverage map and are generated "
            "from plan context alone."
        ]
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=_NS):
            _scope(agent, golden, plan=[(1, "a", "")])
        assert not [r for r in caplog.records if "carry no coverage map" in r.getMessage()]

    def test_code_masking_properties(self, agent, caplog):
        # (1) quoted indented line in backticks is an example, not structure
        golden = (
            "**Global sections:** §1\n"
            "1. **M1** (Covers Contract §4.3) quotes `   2. indented (Covers Contract §4.2)`\n"
        )
        assert _scope(agent, golden) == {1: ["1", "4.3"]}
        # (2) only map is in backticks, no globals -> fallback warning, not RuntimeError
        with caplog.at_level(logging.WARNING, logger=_NS):
            assert _scope(agent, "1. **M1** `(Covers Contract §4.1)`\n") == {}
        assert [r.getMessage() for r in caplog.records] == [_FALLBACK_WARNING]
        # (3) fenced example opens no bullet; indented map after fence goes to bullet 1
        golden = (
            "**Global sections:** §1\n"
            "1. **M1** (Covers Contract §4.1)\n"
            "```\n"
            "2. example (Covers Contract §4.2)\n"
            "```\n"
            "   after fence (Covers Contract §4.4)\n"
        )
        assert _scope(agent, golden) == {1: ["1", "4.1", "4.4"]}
        # (4) globals header inside a fence is not the header
        golden = (
            "```\n**Global sections:** §9\n```\n"
            "**Global sections:** §1\n"
            "1. **M1** (Covers Contract §4.1)\n"
        )
        assert _scope(agent, golden) == {1: ["1", "4.1"]}
        # (5) an unpaired backtick does not break the next line's span masking
        golden = (
            "**Global sections:** §1\n"
            "1. **M1** has one ` tick (Covers Contract §4.1)\n"
            "2. **M2** with `span` (Covers Contract §4.2)\n"
        )
        assert _scope(agent, golden) == {1: ["1", "4.1"], 2: ["1", "4.2"]}

    def test_unterminated_fence_masks_to_end(self, agent):
        golden = (
            "**Global sections:** §1\n"
            "1. **M1** (Covers Contract §4.1)\n"
            "```\n"
            "   (Covers Contract §4.2)\n"
        )
        assert _scope(agent, golden) == {1: ["1", "4.1"]}

    def test_empty_contract_with_no_globals_returns_empty(self, agent):
        assert agent._compute_scope_map(None, "", "1. **M1** (Covers Contract §4.1)\n") == {}


# ---------------------------------------------------------------------------
# M14: _slice_to_excerpts
# ---------------------------------------------------------------------------

_SLICE_LOG = "Stage 6.5: sliced %d scoped contract excerpt(s) from a %d-heading contract."

_EIGHT_HEADINGS = (
    "## 1 One\none\n"
    "## 2 Two\ntwo\n"
    "### 2.1 TwoOne\ntwo-one\n"
    "## 3 Three\nthree\n"
    "## 4 Four\nfour\n"
    "### 4.1 FourOne\nfour-one\n"
    "### 4.2 FourTwo\nfour-two\n"
    "## 5 Five\nfive\n"
)


def _slice(agent, scope_map, contract):
    return agent._slice_to_excerpts(scope_map, contract)


class TestSliceToExcerpts:
    def test_heading_regex_literal_and_multiline(self):
        import re

        assert engineering._CONTRACT_HEADING_RE.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
        assert engineering._CONTRACT_HEADING_RE.flags & re.MULTILINE

    def test_single_mask_code_definition(self):
        tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
        defs = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_mask_code"
        ]
        assert len(defs) == 1

    def test_hash_inside_fence_is_not_a_heading(self, agent):
        contract = "## 1 A\na\n```\n## 2 B\nfenced\n```\ntail\n## 3 C\nc\n"
        assert _slice(agent, {1: ["1"]}, contract) == {
            1: "## 1 A\na\n```\n## 2 B\nfenced\n```\ntail"
        }
        with pytest.raises(RuntimeError):
            _slice(agent, {1: ["2"]}, contract)

    def test_masked_heading_case_slice_half(self, agent):
        contract = "## 4 E\ne\n### 4.3 S\ns\n```\n### 4.2 X\n```\n"
        out = _slice(agent, {1: ["4.3"]}, contract)
        assert "### 4.3 S" in out[1]

    def test_an_unnumbered_heading_is_not_a_span_boundary(self, agent):
        contract = "## 1 A\na\n## Appendix\nappx\n### Notes\nn\n## 2 B\nb\n"
        assert _slice(agent, {1: ["1"]}, contract) == {
            1: "## 1 A\na\n## Appendix\nappx\n### Notes\nn"
        }

    def test_an_empty_scope_map_still_logs_the_slice_count(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=_NS):
            assert _slice(agent, {}, _EIGHT_HEADINGS) == {}
        assert [r.getMessage() for r in caplog.records if r.name == _NS] == [
            _SLICE_LOG % (0, 8)
        ]

    def test_logs_slice_summary(self, agent, caplog):
        with caplog.at_level(logging.INFO, logger=_NS):
            out = _slice(agent, {1: ["1"], 2: ["2"], 3: []}, _EIGHT_HEADINGS)
        assert set(out) == {1, 2, 3}
        assert [r.getMessage() for r in caplog.records if r.name == _NS] == [
            _SLICE_LOG % (3, 8)
        ]

    def test_ancestor_intro_included_without_unlisted_siblings(self, agent):
        contract = (
            "## 4 Top\n"
            "top intro\n"
            "### 4.3 Mid\n"
            "mid intro\n"
            "#### 4.3.4 Sub\n"
            "### Notes\n"
            "notes body\n"
            "#### 4.3.4.1 Sib\n"
            "sibling body\n"
            "#### 4.3.4.2 Leaf\n"
            "leaf body\n"
            "#### 4.3.4.3 Sib2\n"
            "sib2 body\n"
            "### 4.4 Other\n"
            "other body\n"
            "## 7 Gate\n"
            "gate\n"
        )
        out = _slice(agent, {1: ["4.3.4.2"]}, contract)
        assert out[1] == (
            "## 4 Top\ntop intro\n"
            "### 4.3 Mid\nmid intro\n"
            "#### 4.3.4 Sub\n### Notes\nnotes body"
            "\n\n#### 4.3.4.2 Leaf\nleaf body"
        )

    def test_same_level_child_ends_span(self, agent):
        contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"
        assert _slice(agent, {1: ["4.3.4"]}, contract) == {1: "#### 4.3.4 A\na"}

    def test_strip_only_newlines(self, agent):
        contract = "## 1 A\n    indented line\n\n\n## 2 B\nb\n"
        assert _slice(agent, {1: ["1"]}, contract) == {1: "## 1 A\n    indented line"}

    def test_overlapping_spans_merge_to_larger_end(self, agent):
        contract = (
            "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n"
            "#### 4.3.4.2 L\nl\n## 7 G\ng\n"
        )
        assert _slice(agent, {1: ["4.3", "4.3.4.2"]}, contract) == {
            1: "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n"
               "#### 4.3.4.2 L\nl"
        }

    def test_duplicate_headings_both_reach_excerpt(self, agent):
        contract = "## 1 First\nalpha\n## 2 Mid\nmid\n## 1 Again\nbeta\n"
        out = _slice(agent, {1: ["1"]}, contract)[1]
        assert out == "## 1 First\nalpha\n\n## 1 Again\nbeta"

    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", "§"]])
    def test_unresolvable_token_raises(self, agent, tokens):
        with pytest.raises(RuntimeError):
            _slice(agent, {1: tokens}, "## 1 A\na\n## 4 B\nb\n")

    def test_section_sign_is_stripped(self, agent):
        assert _slice(agent, {1: ["§1"]}, "## 1 A\na\n## 2 B\nb\n") == {1: "## 1 A\na"}

    def test_an_empty_token_list_maps_to_empty_even_without_headings(self, agent):
        assert _slice(agent, {1: []}, "no headings at all\n") == {1: ""}

    def test_ancestor_without_headings_contributes_nothing(self, agent):
        contract = "## 4 Top\ntop\n#### 4.3.4.2 Leaf\nleaf\n## 5 X\nx\n"
        assert _slice(agent, {1: ["4.3.4.2"]}, contract) == {
            1: "## 4 Top\ntop\n#### 4.3.4.2 Leaf\nleaf"
        }

    def test_per_milestone_section_isolation(self, agent):
        contract = "## 1 A\nMARK-A\n## 2 B\nMARK-B\n## 7 Gate\nOPERATOR-GATE\n"
        out = _slice(agent, {1: ["1"], 2: ["2"]}, contract)
        assert "MARK-A" in out[1] and "MARK-B" not in out[1]
        assert "MARK-B" in out[2] and "MARK-A" not in out[2]
        assert "OPERATOR-GATE" not in out[1] + out[2]

    def test_no_coverage_map_backward_compat(self, agent):
        assert _slice(agent, {1: []}, "## 1 A\na\n") == {1: ""}


def _finalize(agent, project, entries=None, plan_text="1. **M1 - A**: a\n", directive="path/to/SD_03a_Planning_Engine.md"):
    if entries is None:
        entries = [(1, "A", "a")]
    return agent._finalize_plan(entries, plan_text, str(project), directive)


def _mdir(project):
    d = project / ".ai" / "milestones"
    d.mkdir(parents=True, exist_ok=True)
    return d


class TestLSEAgent_finalize_plan:
    def test_empty_plan_raises_with_head_and_creates_nothing(self, agent, tmp_path):
        text = "HEAD-OF-PLAN " + "x" * 600
        with pytest.raises(RuntimeError) as exc:
            agent._finalize_plan([], text, str(tmp_path), "d.md")
        assert text[:500] in str(exc.value)
        assert text[:501] not in str(exc.value)
        assert not (tmp_path / ".ai" / "milestones").exists()

    def test_no_existing_files_starts_at_one(self, agent, tmp_path):
        assert _finalize(agent, tmp_path) == 1

    def test_returns_bare_int(self, agent, tmp_path):
        result = _finalize(agent, tmp_path)
        assert type(result) is int
        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)

    def test_gap_case_uses_max_plus_one(self, agent, tmp_path):
        d = _mdir(tmp_path)
        for n in (1, 2, 4):
            (d / f"MILESTONE_{n}.md").write_text("x")
        assert _finalize(agent, tmp_path) == 5

    def test_near_misses_and_plan_files_are_ignored(self, agent, tmp_path):
        d = _mdir(tmp_path)
        (d / "MILESTONE_1.md").write_text("x")
        for name in ("MILESTONE_3_old.md", "MILESTONE_3x.md", "MILESTONE_3.md.bak",
                     "MILESTONE_PLAN_SD_03a_Planning_Engine.md"):
            (d / name).write_text("x")
        assert _finalize(agent, tmp_path) == 2

    def test_real_milestone_beside_its_near_miss_counts(self, agent, tmp_path):
        d = _mdir(tmp_path)
        for name in ("MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3.md"):
            (d / name).write_text("x")
        assert _finalize(agent, tmp_path) == 4

    def test_multi_digit_numbers_use_whole_digit_run(self, agent, tmp_path):
        assert engineering._MILESTONE_FILE_RE.match("MILESTONE_42.md").group(1) == "42"
        d = _mdir(tmp_path)
        for name in ("MILESTONE_1.md", "MILESTONE_12.md"):
            (d / name).write_text("x")
        assert _finalize(agent, tmp_path) == 13

    def test_only_the_canonical_directory_is_scanned(self, agent, tmp_path):
        _mdir(tmp_path)
        (tmp_path / ".ai" / "MILESTONE_9.md").write_text("x")
        (tmp_path / "milestones").mkdir()
        (tmp_path / "milestones" / "MILESTONE_9.md").write_text("x")
        assert _finalize(agent, tmp_path) == 1

    def test_a_directory_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        (_mdir(tmp_path) / "MILESTONE_7.md").mkdir()
        assert _finalize(agent, tmp_path) == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        link = _mdir(tmp_path) / "MILESTONE_7.md"
        link.symlink_to(tmp_path / "does-not-exist")
        assert not link.exists()
        assert _finalize(agent, tmp_path) == 8

    def test_entries_are_renumbered_in_place_as_tuples(self, agent, tmp_path):
        d = _mdir(tmp_path)
        (d / "MILESTONE_4.md").write_text("x")
        entries = [(1, "A", "a"), [9, "B", "b"], (3, "C", "c")]
        same = entries
        start = _finalize(agent, tmp_path, entries)
        assert start == 5
        assert entries is same
        assert entries == [(5, "A", "a"), (6, "B", "b"), (7, "C", "c")]
        assert all(type(e) is tuple for e in entries)

    def test_plan_file_holds_original_text_and_is_overwritten(self, agent, tmp_path):
        text = "1. **M1 - A**: a\n2. **M2 - B**: b\n"
        _finalize(agent, tmp_path, [(1, "A", "a"), (2, "B", "b")], text)
        plan_file = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        assert plan_file.read_text(encoding="utf-8") == text
        _finalize(agent, tmp_path, [(1, "A", "a")], "second plan")
        assert plan_file.read_text(encoding="utf-8") == "second plan"
        names = sorted(p.name for p in plan_file.parent.iterdir())
        assert names == ["MILESTONE_PLAN_SD_03a_Planning_Engine.md"]

    def test_plan_file_does_not_count_toward_the_window(self, agent, tmp_path):
        assert _finalize(agent, tmp_path) == 1
        assert _finalize(agent, tmp_path) == 1

    def test_logs_exactly_one_info_record(self, agent, tmp_path, caplog):
        with caplog.at_level(logging.DEBUG, logger=engineering.__name__):
            _finalize(agent, tmp_path, [(1, "A", "a"), (2, "B", "b")])
        plan_file = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        records = [r for r in caplog.records if r.name == engineering.__name__]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].msg == "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s."
        assert records[0].getMessage() == (
            f"Finalized a 2-milestone plan renumbered from 1; wrote the plan to {plan_file}."
        )

    def test_makes_no_llm_call(self, agent, tmp_path):
        _finalize(agent, tmp_path)
        agent._llm.generate.assert_not_called()


VALID_MILESTONE = (
    "### Milestone 3: X\n\nBody text.\n\n**Acceptance Criteria:**\n1. It works.\n\n"
    "**Verification:**\n* Run the tests.\n"
)
REMEDY = "re-roll; if it truncates again the section is over-capacity and must be split"


def _res(text=VALID_MILESTONE, finish_reason="STOP", out=10, reasoning=0):
    return LLMResult(text=text, finish_reason=finish_reason, output_tokens=out,
                     reasoning_tokens=reasoning)


class TestGenerateWithRetry:
    def test_no_retry_error_is_a_module_level_runtime_error(self):
        tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
        names = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
        assert "_NoRetryError" in names
        assert issubclass(_NoRetryError, RuntimeError)
        assert _NoRetryError.__bases__ == (RuntimeError,)

    def test_constants(self):
        assert engineering._MILESTONE_GEN_ATTEMPTS == 3
        assert engineering._MILESTONE_TRUNCATION_REMEDY == REMEDY
        assert engineering._COMPLETE_LINE_ENDINGS == (
            ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|")

    # --- budget detector ---
    def test_budget_none_finish_reason_is_noop(self, agent):
        r = _res(finish_reason=None, out=1, reasoning=0)
        assert agent._raise_if_output_budget_exhausted(12, r) is None

    def test_budget_stop_is_noop(self, agent):
        assert agent._raise_if_output_budget_exhausted(1, _res("x", "STOP")) is None
        assert agent._raise_if_output_budget_exhausted(1, _res("x", "stop")) is None

    def test_budget_zero_counts(self, agent):
        with pytest.raises(_NoRetryError, match="0 output tokens = 0 reasoning \\+ 0 content"):
            agent._raise_if_output_budget_exhausted(2, _res("x", "MAX_TOKENS", 0, 0))

    @pytest.mark.parametrize("fr", ["MAX_TOKENS", "LENGTH", "max_tokens", "length"])
    def test_budget_message_equality(self, agent, fr):
        with pytest.raises(_NoRetryError) as exc:
            agent._raise_if_output_budget_exhausted(7, _res("x", fr, 1000, 900))
        assert str(exc.value) == (
            f"Milestone 7 generation exhausted the output budget (finish_reason={fr.upper()}): "
            f"1000 output tokens = 900 reasoning + 100 content, "
            f"against max_output_tokens={engineering._MAX_OUTPUT_TOKENS}"
        )

    # --- completeness guard ---
    def test_incomplete_cut_off_equality(self, agent):
        with pytest.raises(RuntimeError) as exc:
            agent._raise_if_milestone_incomplete(4, "cut off")
        assert str(exc.value) == (
            "Milestone 4 generation is structurally incomplete (no 'Acceptance Criteria' "
            "section; no 'Verification' section; last line ends mid-line: 'cut off'; entire "
            "body is a single line (a container repr?)). Remedy: re-roll; if it truncates "
            "again the section is over-capacity and must be split."
        )

    def test_missing_only_verification_equality(self, agent):
        text = "Intro line.\n\n**Acceptance Criteria:**\n1. Done.\n"
        with pytest.raises(RuntimeError) as exc:
            agent._raise_if_milestone_incomplete(14, text)
        assert str(exc.value) == (
            "Milestone 14 generation is structurally incomplete (no 'Verification' section). "
            "Remedy: re-roll; if it truncates again the section is over-capacity and must be split."
        )

    def test_missing_only_acceptance(self, agent):
        with pytest.raises(RuntimeError, match=r"\(no 'Acceptance Criteria' section\)"):
            agent._raise_if_milestone_incomplete(1, "Intro.\n\nVerification:\n* ok.\n")

    def test_valid_passes(self, agent):
        assert agent._raise_if_milestone_incomplete(1, VALID_MILESTONE) is None

    def test_trailing_table_row_passes_and_truncated_row_fails(self, agent):
        base = VALID_MILESTONE + "\n| File | Role |\n| a.py | engine |"
        assert agent._raise_if_milestone_incomplete(1, base) is None
        with pytest.raises(RuntimeError, match="last line ends mid-line"):
            agent._raise_if_milestone_incomplete(1, VALID_MILESTONE + "\n| a.py | engi")

    def test_whitespace_only_content(self, agent):
        with pytest.raises(RuntimeError, match=r"last line ends mid-line: ''"):
            agent._raise_if_milestone_incomplete(1, "  \n\n")

    def test_single_line_container_repr(self, agent):
        text = "['Acceptance Criteria', 'Verification']"
        with pytest.raises(RuntimeError) as exc:
            agent._raise_if_milestone_incomplete(1, text)
        assert str(exc.value) == (
            "Milestone 1 generation is structurally incomplete (entire body is a single "
            "line (a container repr?)). Remedy: " + REMEDY + "."
        )

    def test_trailing_whitespace_is_ignored(self, agent):
        assert agent._raise_if_milestone_incomplete(1, VALID_MILESTONE + "\n  \n\n") is None

    # --- loop ---
    async def test_returns_content_and_calls_once(self, agent):
        agent._llm.generate.return_value = _res("```markdown\n" + VALID_MILESTONE + "```\n")
        out = await agent._generate_with_retry(("sys", "human"), 3)
        assert out == VALID_MILESTONE.strip()
        agent._llm.generate.assert_awaited_once_with("sys", "human")

    async def test_max_tokens_fails_fast(self, agent):
        agent._llm.generate.return_value = _res(VALID_MILESTONE, "MAX_TOKENS", 500, 400)
        with pytest.raises(_NoRetryError, match="400 reasoning \\+ 100 content"):
            await agent._generate_with_retry(("s", "h"), 3)
        assert agent._llm.generate.await_count == 1

    async def test_check_order_budget_before_completeness(self, agent):
        agent._llm.generate.return_value = _res("cut off", "MAX_TOKENS", 5, 0)
        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(("s", "h"), 3)
        assert agent._llm.generate.await_count == 1

    async def test_strip_first_order(self, agent):
        agent._llm.generate.side_effect = [
            _res("BAD-FENCE", "MAX_TOKENS", 9, 3),
            _res(VALID_MILESTONE, "STOP"),
        ]
        real = engineering.strip_markdown_fences

        def fake(text):
            if text == "BAD-FENCE":
                raise ValueError("bad fence")
            return real(text)

        with patch.object(engineering, "strip_markdown_fences", side_effect=fake):
            out = await agent._generate_with_retry(("s", "h"), 3)
        assert out == VALID_MILESTONE
        assert agent._llm.generate.await_count == 2

    async def test_terminal_failure_and_warning_arithmetic(self, agent, caplog):
        agent._llm.generate.return_value = _res("cut off", "STOP")
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            with pytest.raises(RuntimeError) as exc:
                await agent._generate_with_retry(("s", "h"), 5)
        assert agent._llm.generate.await_count == 3
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(msgs) == 3
        for i in (1, 2, 3):
            assert f"attempt {i} of 3 failed:" in msgs[i - 1]
            assert msgs[i - 1].startswith("Milestone 5 generation attempt")
        assert "failed on all 3 attempts" in str(exc.value)
        assert REMEDY in str(exc.value)

    async def test_general_runtime_error_is_preserved(self, agent):
        agent._llm.generate.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError) as exc:
            await agent._generate_with_retry(("s", "h"), 2)
        assert str(exc.value) == "Milestone 2 generation failed on all 3 attempts. Last error: boom"
        assert str(exc.value).endswith("Last error: boom")
        assert agent._llm.generate.await_count == 3

    @pytest.mark.parametrize("err", [
        httpx.RemoteProtocolError("x"),
        httpx.ReadTimeout("x"),
        httpx.ConnectError("x"),
        ConnectionError("x"),
        TimeoutError("x"),
    ])
    async def test_transport_error_recovers(self, agent, caplog, err):
        agent._llm.generate.side_effect = [err, _res(VALID_MILESTONE)]
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            out = await agent._generate_with_retry(("s", "h"), 3)
        assert out == VALID_MILESTONE
        assert agent._llm.generate.await_count == 2
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1

    async def test_transport_error_on_all_attempts(self, agent, caplog):
        msg = "Server disconnected without sending a response."
        agent._llm.generate.side_effect = httpx.RemoteProtocolError(msg)
        with caplog.at_level(logging.WARNING, logger=engineering.logger.name):
            with pytest.raises(RuntimeError) as exc:
                await agent._generate_with_retry(("s", "h"), 3)
        assert str(exc.value).endswith(f"Last error: {msg}")
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3

    async def test_transport_then_max_tokens_does_not_reopen_ceiling(self, agent):
        agent._llm.generate.side_effect = [
            httpx.ReadTimeout("t"), _res(VALID_MILESTONE, "MAX_TOKENS", 10, 4)]
        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(("s", "h"), 3)
        assert agent._llm.generate.await_count == 2

    async def test_key_error_propagates_immediately(self, agent):
        agent._llm.generate.side_effect = KeyError("k")
        with pytest.raises(KeyError):
            await agent._generate_with_retry(("s", "h"), 3)
        assert agent._llm.generate.await_count == 1

    async def test_no_files_written(self, agent, tmp_path, monkeypatch):
        work = tmp_path / "empty"
        work.mkdir()
        monkeypatch.chdir(work)
        agent._llm.generate.return_value = _res(VALID_MILESTONE)
        await agent._generate_with_retry(("s", "h"), 3)
        assert list(work.iterdir()) == []


# ---------------------------------------------------------------------------
# Milestone 17: run-level warning sweeps and the carried text
# ---------------------------------------------------------------------------
import re  # noqa: E402

MARK = "@" + "produces"
HEADING = "## Carried from the directive"
PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs. Each numbered case below is a "
    "test of every clause it states; a line above that names a case by number points to "
    "it and does not restate it."
)
REPO_ROOT = Path(engineering.__file__).parents[6]


def _win(tmp_path, texts, start=1):
    """Write a milestone window: str -> file, bytes -> raw file, 'DIR' -> directory,
    None -> absent. Returns ``(plan_entries, start, project_context)``."""
    mdir = _mdir(tmp_path)
    for i, text in enumerate(texts):
        path = mdir / f"MILESTONE_{start + i}.md"
        if text is None:
            continue
        if text == "DIR":
            path.mkdir()
        elif isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
    entries = [(start + i, "T", "s") for i in range(len(texts))]
    return entries, start, str(tmp_path)


def _msgs(caplog, startswith=""):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(startswith)]


class TestRunMilestonePaths:
    def test_projection_is_unresolved_and_numbered_from_start(self, agent):
        paths = agent._run_milestone_paths([1, 2, 3], 5, "proj")
        assert paths == [
            Path("proj") / ".ai" / "milestones" / f"MILESTONE_{n}.md" for n in (5, 6, 7)
        ]
        assert all(isinstance(p, Path) for p in paths)

    def test_empty_plan_is_empty_window(self, agent):
        assert agent._run_milestone_paths([], 3, "p") == []

    def test_synthesized_part_cuts_at_the_heading(self):
        sp = engineering._synthesized_part
        assert sp(f"a\nb\n{HEADING}\n\nc\n") == "a\nb"
        assert sp("no heading\n") == "no heading\n"
        assert sp(f"{HEADING}\nx") == f"{HEADING}\nx"


class TestSweepReads:
    def test_read_for_sweep_keeps_synthesized_part_and_whole_keeps_all(self, tmp_path):
        p = tmp_path / "m.md"
        p.write_text(f"one\n\n{HEADING}\n\ncarried\n", encoding="utf-8")
        assert engineering._read_for_sweep(p) == "one\n"
        assert engineering._read_whole_for_sweep(p) == f"one\n\n{HEADING}\n\ncarried\n"

    def test_unreadable_paths_log_and_return_none(self, tmp_path, caplog):
        bad = tmp_path / "bad.md"
        bad.write_bytes(b"\xff\xfe\xfa")
        d = tmp_path / "dir"
        d.mkdir()
        assert engineering._read_for_sweep(bad) is None
        assert engineering._read_whole_for_sweep(d) is None
        msgs = _msgs(caplog, "Could not read")
        assert len(msgs) == 2
        assert msgs[0].startswith(f"Could not read {bad} for the warning sweep: ")
        assert msgs[1].startswith(f"Could not read {d} for the warning sweep: ")


# --- step 6c: strip survival ---

def test_strip_casualties_names_a_regex_literal_the_strip_would_cut():
    text = f'x = re.compile(r"foo {MARK}: bar")\n'
    assert engineering._strip_casualties(text) == [f're.compile(r"foo {MARK}: bar"']
    assert engineering._strip_casualties('x = re.compile(r"foo")\n') == []
    assert engineering._strip_casualties(f"{MARK}: nothing here\n") == []


def test_a_real_tag_after_a_literal_is_not_a_casualty():
    text = f'x = re.compile(r"abc")  {MARK}: mod.py\n'
    assert engineering._strip_casualties(text) == []


def test_the_split_literal_compiles_to_the_parents_pattern():
    split = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
    assert engineering._PRODUCES_TAG_RE.pattern == split.pattern
    assert engineering._PRODUCES_TAG_RE.pattern == "`?" + MARK + r":\s*[^\s`]+`?[ \t]?"
    own = Path(engineering.__file__).read_text(encoding="utf-8")
    assert engineering._strip_casualties(own) == []


def test_each_strip_casualty_is_warned_once(agent, caplog):
    literal = f're.compile(r"foo {MARK}: bar"'
    plan = f'a = {literal}\nb = {literal}\n'
    agent._warn_strip_casualties(plan, f"c = {literal}\n")
    assert _msgs(caplog, "The " + MARK) == [
        f"The {MARK} strip alters a regex literal before the planner sees it "
        f"(write it as two adjacent literals): {literal}"
    ]


class TestSpanCasualties:
    def test_wrapped_in_a_longer_span_is_a_casualty_but_declarations_are_not(self):
        bad = f"A ``{MARK}: x.py`` span"
        text = f"{bad}\nB (`{MARK}: y.py`)\nC ends `{MARK}: z.py`\n"
        assert engineering._span_casualties(text) == [bad]

    def test_a_span_with_words_beside_a_tag_is_a_casualty(self):
        line = f"see `use {MARK}: x.py here` now"
        assert engineering._span_casualties(f"  {line}  \n") == [line]

    def test_a_line_with_two_altered_spans_is_named_once(self):
        line = f"`a {MARK}: x.py` and `b {MARK}: y.py`"
        assert engineering._span_casualties(line + "\n") == [line]

    def test_marker_without_a_tag_and_unmarked_lines_are_not_casualties(self):
        assert engineering._span_casualties(f"the ``{MARK}`` marker\n`x` y\n") == []
        assert engineering._span_casualties("`plain` text\n") == []

    def test_a_casualty_in_both_texts_is_warned_once_by_full_message(self, agent, caplog):
        line = f"see `use {MARK}: x.py here` now"
        agent._warn_strip_casualties(line + "\n", f"intro\n{line}\n")
        assert _msgs(caplog, "The " + MARK) == [
            f"The {MARK} strip alters a code span before the planner sees it (keep the "
            f"tag outside the span, or split the marker into two adjacent literals): {line}"
        ]

    def test_a_texts_literal_warnings_come_before_its_span_warnings(self, agent, caplog):
        span_line = f"see `use {MARK}: x.py here` now"
        literal = f're.compile(r"foo {MARK}: bar"'
        agent._warn_strip_casualties(f"{span_line}\nlater {literal}\n", "")
        assert _msgs(caplog, "The " + MARK) == [
            f"The {MARK} strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {literal}",
            f"The {MARK} strip alters a code span before the planner sees it (keep the "
            f"tag outside the span, or split the marker into two adjacent literals): "
            f"{span_line}",
        ]


# --- step 9a: absence detectors ---

R1_LINES = [
    "The module contains no stubs.",
    "The milestone does not declare `execute` here.",
    "No stub for execute is declared.",
    "The file does not contain any stubs.",
]


def test_absence_prescriptions_are_flagged():
    assert engineering._scan_absence_prescriptions("\n".join(R1_LINES) + "\n") == R1_LINES


def test_guarded_or_ordinary_prohibitions_are_not_flagged():
    text = (
        "The module contains no stubs (inspection-only).\n"
        "Do not write tests for the parser.\n"
        "You must not mention the sidecar.\n"
        "This file does not contain any stubs; no test asserts absence.\n"
    )
    assert engineering._scan_absence_prescriptions(text) == []


def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged():
    line = "A test asserts that the method raises NotImplementedError."
    assert engineering._scan_placeholder_pins(f"ok\n{line}\n") == [line]
    assert engineering._scan_placeholder_pins("pytest.raises(NotImplementedError) here") != []


def test_prescribing_a_placeholder_is_not_a_pin():
    assert engineering._scan_placeholder_pins(
        "Declare the seam as a body that raises NotImplementedError.\n"
    ) == []


def test_the_permanent_no_placeholder_scan_is_not_a_pin():
    assert engineering._scan_placeholder_pins(
        "A test asserts there is no placeholder body that raises NotImplementedError.\n"
    ) == []


def test_a_line_citing_the_placeholder_scan_test_is_not_a_pin():
    line = "`test_no_placeholder_function_bodies` asserts none raises NotImplementedError."
    assert engineering._scan_placeholder_pins(line) == []


def test_no_stub_clause_flags_the_first_line_only_without_a_guard():
    two = "Do not declare `_foo`.\nDo NOT stub `_bar()`.\n"
    assert engineering._scan_absence_prescriptions(two) == ["Do not declare `_foo`."]
    assert engineering._scan_absence_prescriptions(two + "no test asserts absence\n") == []


def test_the_first_no_stub_line_is_appended_after_the_absence_hits():
    text = "intro\nThe module contains no stubs.\nmid\nDo not declare `_finalize_plan`.\n"
    assert engineering._scan_absence_prescriptions(text) == [
        "The module contains no stubs.",
        "Do not declare `_finalize_plan`.",
    ]


@pytest.mark.parametrize("line,hit", [
    ("Do not declare `_finalize_plan`.", True),
    ("Do not declare `execute_command_in_container`.", False),
    ("Do not declare `_finalize_plan(self, plan_entries)`.", False),
    ("Do not declare `execute`.", True),
])
def test_no_stub_clause_matches_a_whole_backticked_name_only(line, hit):
    assert (engineering._scan_absence_prescriptions(line) == [line]) is hit


def test_an_absence_verified_by_review_inspection_is_guarded():
    line = "The module contains no stubs, verified by review inspection."
    assert engineering._scan_absence_prescriptions(line + "\nDo not declare `_x`.\n") == []


def test_a_scoped_absence_phrased_as_a_verification_is_flagged():
    line = "Verify no `execute` appears in the file for the retired path."
    assert engineering._scan_scoped_absences(f"a\n{line}\n") == [line]


def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged():
    assert engineering._scan_scoped_absences(
        "Verify no `execute` appears for the retired path, checked behaviourally.\n"
        "Verify no X leaks for Y using a decoy value.\n"
    ) == []


class TestWarnAbsencePrescriptions:
    def test_full_rendered_messages_per_step(self, agent, tmp_path, caplog):
        pin = "A test asserts the method raises NotImplementedError."
        absence = "The module contains no stubs."
        scoped = "Verify no `execute` appears for the retired path."
        entries, start, ctx = _win(tmp_path, ["x\n", f"{pin}\n{absence}\n{scoped}\n"], start=4)
        assert agent._warn_absence_prescriptions(entries, start, ctx) is None
        assert _msgs(caplog, "Milestone") == [
            "Milestone 5 pins a placeholder body to NotImplementedError (the milestone "
            f"that fills it in will break the test): {pin}",
            "Milestone 5 prescribes an absence without the inspection-only marker (a test "
            f"may assert a later method is absent): {absence}",
            "Milestone 5 verifies a scoped absence (test it behaviourally; a source grep "
            "breaks when a later milestone uses the name for another purpose): "
            f"{scoped}",
        ]

    def test_only_the_synthesized_part_is_scanned(self, agent, tmp_path, caplog):
        text = f"fine\n\n{HEADING}\n\nThe module contains no stubs.\n"
        entries, start, ctx = _win(tmp_path, [text])
        agent._warn_absence_prescriptions(entries, start, ctx)
        assert _msgs(caplog, "Milestone") == []

    def test_unreadable_files_are_logged_skipped_and_never_raise(self, agent, tmp_path, caplog):
        pin = "A test asserts the method raises NotImplementedError."
        entries, start, ctx = _win(tmp_path, [b"\xff\xfe\xfa", "DIR", f"{pin}\n", None])
        agent._warn_absence_prescriptions(entries, start, ctx)
        mdir = tmp_path / ".ai" / "milestones"
        assert len(_msgs(caplog, "Could not read")) == 2
        assert _msgs(caplog, f"Could not read {mdir / 'MILESTONE_1.md'} ")
        assert _msgs(caplog, f"Could not read {mdir / 'MILESTONE_2.md'} ")
        assert not _msgs(caplog, f"Could not read {mdir / 'MILESTONE_4.md'}")
        assert len(_msgs(caplog, "Milestone 3 pins")) == 1


# --- step 9b: must-carry survival ---

def test_each_name_belongs_to_the_last_bullet_naming_it():
    golden = (
        "1. **One.**\n"
        "   REQUIRED `test_a` and `test_b`\n"
        "2. **Two.**\n"
        "   REQUIRED `TestFoo::test_a`, `test_c`\n"
        "3. **Three** `test_b`\n"
    )
    assert engineering._golden_must_carry_tests(golden) == {
        2: ["test_a", "test_c"],
        3: ["test_b"],
    }


def test_no_golden_carries_nothing():
    assert engineering._golden_must_carry_tests("") == {}
    assert engineering._golden_must_carry_tests("1. **One.** nothing\n2. **Two.**\n") == {}


class TestGoldenMustCarryTests:
    def test_indented_continuation_names_belong_to_the_open_bullet(self):
        assert engineering._golden_must_carry_tests(
            "1. One\n   REQUIRED `test_a` here\n"
        ) == {1: ["test_a"]}

    def test_an_indented_numbered_line_does_not_open_a_bullet(self):
        assert engineering._golden_must_carry_tests(
            "1. One\n   2. nested `test_n`\n"
        ) == {1: ["test_n"]}

    def test_a_bold_bracket_line_closes_the_open_bullet(self):
        assert engineering._golden_must_carry_tests(
            "1. One `test_a`\n**[G]** `test_g`\n"
        ) == {1: ["test_a"]}

    def test_a_heading_closes_the_open_bullet(self):
        assert engineering._golden_must_carry_tests(
            "1. One `test_a`\n# Head\n   `test_h`\n"
        ) == {1: ["test_a"]}

    def test_the_shipped_gate_golden(self):
        golden = (REPO_ROOT / "blueprints" / "fixtures" / "SD_90_Gate_Golden.golden.md")
        assert engineering._golden_must_carry_tests(
            golden.read_text(encoding="utf-8")
        ) == {1: ["test_double_of_three"], 2: ["test_negate_of_four"]}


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
        assert engineering._carries_test_name("see test_alpha here", "test_alpha")

    @pytest.mark.parametrize("prefix", [
        "Do not write `", "you must not redefine the ", "Never re-declare ",
    ])
    def test_negated_mention_is_not_a_carry(self, prefix):
        assert not engineering._carries_test_name(prefix + "test_alpha", "test_alpha")


class TestWarnDroppedMustCarries:
    def test_a_name_mentioned_only_as_do_not_write_is_still_warned(self, agent, tmp_path, caplog):
        entries, start, ctx = _win(tmp_path, ["Do NOT write `test_alpha`.\n"])
        assert agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, start, ctx) == {
            0: ["test_alpha"]
        }
        assert _msgs(caplog, "Milestone") == [
            "Milestone 1 drops a test its golden bullet names (a must-carry the planner "
            "did not keep): test_alpha"
        ]

    def test_a_name_kept_only_as_a_prefix_is_still_warned(self, agent, tmp_path, caplog):
        entries, start, ctx = _win(tmp_path, ["Add test_alpha_more.\n"], start=7)
        assert agent._warn_dropped_must_carries({0: ["test_alpha"]}, entries, start, ctx) == {
            0: ["test_alpha"]
        }
        assert _msgs(caplog, "Milestone 7 drops") != []

    def test_carried_names_give_an_empty_map_and_no_warning(self, agent, tmp_path, caplog):
        entries, start, ctx = _win(tmp_path, ["Add test_a and test_b.\n", "test_c\n"])
        assert agent._warn_dropped_must_carries(
            {0: ["test_a", "test_b"], 1: ["test_c"]}, entries, start, ctx
        ) == {}
        assert _msgs(caplog, "Milestone") == []

    def test_each_missing_name_is_warned_once_and_keyed_by_position(self, agent, tmp_path, caplog):
        entries, start, ctx = _win(tmp_path, ["test_a\n", "nothing\n"], start=2)
        got = agent._warn_dropped_must_carries(
            {0: ["test_a"], 1: ["test_x", "test_y"]}, entries, start, ctx
        )
        assert got == {1: ["test_x", "test_y"]}
        assert len(_msgs(caplog, "Milestone 3 drops")) == 2

    def test_the_carried_section_is_not_read_as_the_milestone(self, agent, tmp_path):
        entries, start, ctx = _win(tmp_path, [f"nothing\n\n{HEADING}\n\ntest_a\n"])
        assert agent._warn_dropped_must_carries({0: ["test_a"]}, entries, start, ctx) == {
            0: ["test_a"]
        }

    def test_unreadable_files_are_skipped_never_recorded_as_dropped(self, agent, tmp_path, caplog):
        entries, start, ctx = _win(tmp_path, [b"\xff\xfe\xfa", "DIR", "nothing\n", None])
        expected = {i: ["test_n"] for i in range(4)}
        before = {p.name: p.is_file() for p in (tmp_path / ".ai" / "milestones").iterdir()}
        assert agent._warn_dropped_must_carries(expected, entries, start, ctx) == {
            2: ["test_n"]
        }
        assert len(_msgs(caplog, "Could not read")) == 2
        assert len(_msgs(caplog, "Milestone 3 drops")) == 1
        assert not _msgs(caplog, "Milestone 4")
        after = {p.name: p.is_file() for p in (tmp_path / ".ai" / "milestones").iterdir()}
        assert before == after


# --- carried text ---

CONTRACT = (
    "## 7.1 Executor stuff\n"
    "intro text, not copied\n"
    "- **Executor** lead line\n"
    "  1. first\n"
    "  2. second\n"
    "     a. sub a\n"
    "\n"
    "     b. sub b\n"
    "  3. third\n"
    "- **Other** x\n"
    "  1. other\n"
    "\n"
    "## 4.3 Plain\n"
    "intro\n"
    "(1) p1\n"
    "(2) p2\n"
    "(3) p3\n"
)


class TestCarriedConstants:
    def test_literals(self):
        assert engineering._CARRY_HEADING == HEADING
        assert engineering._CARRY_PREAMBLE == PREAMBLE
        assert engineering._CARRIED_FROM_PREFIX == "*From the contract: "
        assert engineering._HANDOFF_LIST_WINDOW == 40


class TestGoldenBullets:
    def test_maps_ordinals_to_full_text(self):
        golden = "intro\n1. **A**\n   more\n\n2. **B**\n# H\nafter\n"
        assert engineering._golden_bullets(golden) == {
            1: "1. **A**\n   more",
            2: "2. **B**",
        }


class TestContractSection:
    def test_unnumbered_heading_stays_inside(self):
        c = "## 4 A\nx\n## Notes\ny\n## 5 B\nz\n"
        assert engineering._contract_section(c, "4") == "x\n## Notes\ny\n"
        assert engineering._contract_section(c, "5") == "z\n"
        assert engineering._contract_section(c, "6") is None

    def test_deeper_numbered_headings_stay_inside_and_higher_ones_end_it(self):
        c = "### 4.1 A\nx\n#### 4.1.1 B\ny\n### 4.2 C\nz\n"
        assert engineering._contract_section(c, "4.1") == "x\n#### 4.1.1 B\ny\n"
        assert engineering._contract_section(c, "4.1.1") == "y\n"

    def test_headings_inside_a_fence_are_not_headings(self):
        c = "## 4 A\nx\n```\n## 5 B\n```\ny\n"
        assert engineering._contract_section(c, "5") is None
        assert engineering._contract_section(c, "4") == "x\n```\n## 5 B\n```\ny\n"


class TestContractGroup:
    def test_a_label_followed_by_a_dash_is_not_a_match(self):
        got = engineering._contract_group(
            "- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n", "Executor"
        )
        assert got[:2] == ["- **Executor** two.", "  1. b"]

    def test_group_ends_at_the_first_unindented_non_blank_line(self):
        text = (
            "Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\n"
            "Unindented paragraph\n- **Other** x\n"
        )
        assert engineering._contract_group(text, "Executor") == [
            "- **Executor** lead line", "  (1) alpha", "  (2) beta"
        ]

    def test_blank_lines_stay_inside_the_group(self):
        assert engineering._contract_group("- **G** l\n\n  (1) a\nstop\n", "G") == [
            "- **G** l", "", "  (1) a"
        ]

    def test_zero_or_two_matches_raise_with_the_count(self):
        with pytest.raises(ValueError) as none:
            engineering._contract_group("- **A** x\n", "B")
        assert str(none.value) == "0 groups led by [B], not one"
        with pytest.raises(ValueError) as two:
            engineering._contract_group("- **Executor** a\n- **Executor** b\n", "Executor")
        assert str(two.value) == "2 groups led by [Executor], not one"


class TestParseCarryItems:
    def test_values(self):
        assert engineering._parse_carry_items("3, 1–3") == ([3, 1, 2, 3], False)
        assert engineering._parse_carry_items("(2)–(3)") == ([2, 3], True)
        assert engineering._parse_carry_items("(1), (4)-(5)") == ([1, 4, 5], True)
        assert engineering._parse_carry_items("7") == ([7], False)

    @pytest.mark.parametrize("spec,message", [
        ("one", "'one' is not an item number or range"),
        ("1, two", "'two' is not an item number or range"),
        ("1–2–3", "'1–2–3' is not an item number or range"),
        ("3-1", "'3-1' runs backwards"),
        ("(1), 2", "it mixes (n) and n items"),
    ])
    def test_errors_by_value(self, spec, message):
        with pytest.raises(ValueError) as exc:
            engineering._parse_carry_items(spec)
        assert str(exc.value) == message


class TestCarryItems:
    def test_depth_is_the_shallowest_requested_marker(self):
        got = engineering._carry_items(
            "lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n", True
        )
        assert got == (
            ["lead", "  (1) deep one"],
            {2: "(2) shallow two", 3: "(3) shallow three"},
            set(),
        )

    def test_only_the_requested_style_opens_items(self):
        lead, items, _ = engineering._carry_items("1. one\n(2) two\n", False)
        assert items == {1: "1. one"}
        assert engineering._carry_items("1. one\n(2) two\n", True)[:2] == (["1. one"], {2: "(2) two"})

    def test_the_first_item_with_a_number_wins_and_trailing_whitespace_goes(self):
        _, items, _ = engineering._carry_items("(1) alpha\n    more  \t\n(2) b\n(1) again\n", True)
        assert items == {1: "(1) alpha\n    more", 2: "(2) b"}

    def test_no_markers_means_everything_is_lead(self):
        assert engineering._carry_items("a\nb\n", False) == (["a", "b"], {}, set())


class TestResolveCarryRef:
    def test_block_begins_with_the_prefix_the_ref_and_a_star(self):
        text, _ = engineering._resolve_carry_ref("§4.3 (2)", CONTRACT)
        assert text.startswith(engineering._CARRIED_FROM_PREFIX + "§4.3 (2)" + "*")

    def test_first_item_with_a_number_wins_value(self):
        c = "## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"
        assert engineering._resolve_carry_ref("§4.3 (1)", c) == (
            "*From the contract: §4.3 (1)*\n\n(1) alpha\n    more", [(1, 2, False)]
        )

    def test_section_item_keeps_its_continuation_and_stops_at_a_paragraph(self):
        c = "## 4.3 S\nthe intro\n(1) alpha\n    cont\nUnindented para\n(2) beta\n"
        text, items = engineering._resolve_carry_ref("§4.3 (1)", c)
        assert text == "*From the contract: §4.3 (1)*\n\n(1) alpha\n    cont"
        assert "intro" not in text
        assert items == [(1, 2, True)]

    def test_line_count_counts_a_blank_line_inside_the_item(self):
        c = (
            "## 7.1 X\n- **Executor** lead\n  1. a\n  2. two\n     (a) s1\n\n     (b) s2\n"
        )
        assert engineering._resolve_carry_ref("§7.1 [Executor] 2", c)[1] == [(2, 4, False)]

    def test_items_are_joined_once_each_in_the_order_written(self):
        text, items = engineering._resolve_carry_ref("§7.1 [Executor] 3, 1–3", CONTRACT)
        assert text == (
            "*From the contract: §7.1 [Executor] 3, 1–3*\n\n"
            "- **Executor** lead line\n\n"
            "  3. third\n  1. first\n  2. second\n     a. sub a\n\n     b. sub b"
        )
        assert [n for n, _, _ in items] == [3, 1, 2]

    def test_missing_items_are_joined_with_commas(self):
        c = "## 7.1 X\n- **G** lead\n  1. a\n  2. b\n  3. c\n"
        with pytest.raises(ValueError) as exc:
            engineering._resolve_carry_ref("§7.1 [G] 3, 8, 9", c)
        assert str(exc.value) == "no item 8, 9 there"

    def test_group_copies_only_its_own_group(self):
        c = (
            "## 5.1 T\n- **Tier 1 extraction** lead\n  1. a1\n"
            "- **Tier 1b extraction** lead\n  1. b1\n"
        )
        text, _ = engineering._resolve_carry_ref("§5.1 [Tier 1] 1", c)
        assert "a1" in text and "b1" not in text and "Tier 1b" not in text

    def test_syntax_and_section_errors_by_value(self):
        with pytest.raises(ValueError) as bad:
            engineering._resolve_carry_ref("7.1 1", CONTRACT)
        assert str(bad.value) == "it is not of the form §<section> [<group>] <items>"
        with pytest.raises(ValueError) as nosec:
            engineering._resolve_carry_ref("§9.9 1", CONTRACT)
        assert str(nosec.value) == "the contract has no §9.9"


def _golden_with(*refs):
    return "1. **M1 - Foo.**\n   *Carry:* " + "; ".join(refs) + "\n"


class TestCarryResolutionsAndAppendices:
    def test_a_bullet_with_two_refs_appends_byte_for_byte(self):
        golden = _golden_with("§7.1 [Executor] 3, 1–3", "§4.3 (2)–(3)")
        bullet = "1. **M1 - Foo.**\n   *Carry:* §7.1 [Executor] 3, 1–3; §4.3 (2)–(3)"
        expected = (
            bullet + "\n\n"
            "*From the contract: §7.1 [Executor] 3, 1–3*\n\n"
            "- **Executor** lead line\n\n"
            "  3. third\n  1. first\n  2. second\n     a. sub a\n\n     b. sub b\n\n"
            "*From the contract: §4.3 (2)–(3)*\n\n"
            "(2) p2\n(3) p3"
        )
        assert engineering._carry_appendices(golden, CONTRACT) == {1: expected}

    @pytest.mark.parametrize("ref,message", [
        ("§9.9 1", "the contract has no §9.9"),
        ("§7.1 [Nope] 1", "0 groups led by [Nope], not one"),
        ("§5.1 [Tier] 1", "2 groups led by [Tier], not one"),
        ("§7.1 [Executor] 9", "no item 9 there"),
        ("§4.3 (1), 2", "it mixes (n) and n items"),
        ("§4.3 3-1", "'3-1' runs backwards"),
        ("§4.3 one", "'one' is not an item number or range"),
        ("4.3 1", "it is not of the form §<section> [<group>] <items>"),
    ])
    def test_unresolvable_references_raise_with_the_resolvers_message(self, ref, message):
        contract = CONTRACT + (
            "\n## 5.1 T\n- **Tier 1 a** x\n  1. a\n- **Tier 1b a** x\n  1. b\n"
        )
        with pytest.raises(RuntimeError) as exc:
            engineering._carry_appendices(_golden_with(ref), contract)
        assert str(exc.value) == (
            f"Golden bullet 1 carries an unresolvable reference {ref!r}: {message}."
        )

    def test_two_executor_groups_raise(self):
        c = "## 7.1 X\n- **Executor** a\n  1. a\n- **Executor** b\n  1. b\n"
        with pytest.raises(RuntimeError, match="2 groups led by \\[Executor\\], not one"):
            engineering._carry_appendices(_golden_with("§7.1 [Executor] 1"), c)

    def test_resolutions_map_every_bullet_and_carry_lazy_flags(self):
        contract = (
            "## 4.3 S\nintro\n(1) one\n(2) two\nunindented\n(3) three\n\nparagraph\n(4) four\n"
        )
        golden = _golden_with("§4.3 (1)–(4)") + "\n2. **M2 - Bar.** nothing routed\n"
        got = engineering._carry_resolutions(golden, contract)
        assert set(got) == {1, 2}
        assert got[2] == []
        ref, text, items = got[1][0]
        assert ref == "§4.3 (1)–(4)"
        assert text.startswith("*From the contract: §4.3 (1)–(4)*")
        assert items == [(1, 1, False), (2, 1, True), (3, 1, False), (4, 1, False)]

    def test_a_bullet_routing_nothing_appends_its_own_text_only(self):
        golden = "1. **M1.** plain\n   more\n"
        assert engineering._carry_appendices(golden, "") == {1: "1. **M1.** plain\n   more"}

    def test_appendix_drops_the_tag_and_history_labels(self):
        golden = f"1. **M1 - X (amendment #12).** body `{MARK}: foo.py`\n"
        out = engineering._carry_appendices(golden, "")[1]
        assert out == "1. **M1 - X.** body"
        assert MARK not in out and "amendment" not in out


class TestAppendCarries:
    def test_file_equals_content_heading_preamble_and_carried_text(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        entries, start, ctx = _win(tmp_path, ["one\n"])
        assert agent._append_carries({0: "A"}, entries, start, ctx) == 1
        path = tmp_path / ".ai" / "milestones" / "MILESTONE_1.md"
        assert path.read_text(encoding="utf-8") == (
            "one\n\n## Carried from the directive\n\n" + PREAMBLE + "\n\nA\n"
        )
        assert _msgs(caplog, "Appended") == [
            "Appended the directive's own text to 1 milestone file(s) under "
            "'## Carried from the directive'."
        ]

    def test_empty_missing_and_unmapped_positions_are_skipped(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        entries, start, ctx = _win(tmp_path, ["a\n", "b\n", None, "d\n"])
        assert agent._append_carries({0: "", 2: "X", 3: "D"}, entries, start, ctx) == 1
        mdir = tmp_path / ".ai" / "milestones"
        assert (mdir / "MILESTONE_1.md").read_text(encoding="utf-8") == "a\n"
        assert (mdir / "MILESTONE_2.md").read_text(encoding="utf-8") == "b\n"
        assert not (mdir / "MILESTONE_3.md").exists()
        assert (mdir / "MILESTONE_4.md").read_text(encoding="utf-8").endswith("\n\nD\n")

    def test_nothing_appended_logs_nothing(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        entries, start, ctx = _win(tmp_path, ["a\n"])
        assert agent._append_carries({}, entries, start, ctx) == 0
        assert _msgs(caplog, "Appended") == []

    @pytest.mark.parametrize("exc", [OSError("disk"), KeyboardInterrupt()])
    def test_a_failed_write_unlinks_the_whole_window_and_reraises(
        self, agent, tmp_path, monkeypatch, exc
    ):
        entries, start, ctx = _win(tmp_path, ["two\n", "three\n"], start=2)
        mdir = tmp_path / ".ai" / "milestones"
        (mdir / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        real = Path.write_text

        def fake(self, *a, **k):
            if self.name == "MILESTONE_3.md":
                raise exc
            return real(self, *a, **k)

        monkeypatch.setattr(Path, "write_text", fake)
        with pytest.raises(type(exc)):
            agent._append_carries({0: "A", 1: "B"}, entries, start, ctx)
        assert not (mdir / "MILESTONE_2.md").exists()
        assert not (mdir / "MILESTONE_3.md").exists()
        assert (mdir / "MILESTONE_1.md").read_text(encoding="utf-8") == "keep"

    def test_an_unlink_oserror_is_swallowed_and_the_original_is_reraised(
        self, agent, tmp_path, monkeypatch, caplog
    ):
        entries, start, ctx = _win(tmp_path, ["1\n", "2\n", "3\n"])
        mdir = tmp_path / ".ai" / "milestones"
        real_write, real_unlink = Path.write_text, Path.unlink

        def fake_write(self, *a, **k):
            if self.name == "MILESTONE_3.md":
                raise KeyboardInterrupt()
            return real_write(self, *a, **k)

        def fake_unlink(self, *a, **k):
            if self.name == "MILESTONE_1.md":
                raise OSError("locked")
            return real_unlink(self, *a, **k)

        monkeypatch.setattr(Path, "write_text", fake_write)
        monkeypatch.setattr(Path, "unlink", fake_unlink)
        with pytest.raises(KeyboardInterrupt):
            agent._append_carries({0: "A", 1: "B", 2: "C"}, entries, start, ctx)
        assert (mdir / "MILESTONE_1.md").exists()
        assert not (mdir / "MILESTONE_2.md").exists()
        assert not (mdir / "MILESTONE_3.md").exists()
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# --- step 9d: the carried-citation check ---

def _carried_file(synth, carried):
    return synth.rstrip("\n") + "\n\n" + HEADING + "\n\n" + carried


def _flag(synth, carried):
    return engineering._false_carried_citations(_carried_file(synth, carried))


B41 = "*From the contract: §4.1 1–3*\n\n1. a\n2. b\n3. c\n"
B43 = "*From the contract: §4.3 (1)*\n\n(1) x\n"
NOTHING = "Nothing relevant here.\n"


class TestFalseCarriedCitations:
    def test_a_claim_citing_a_held_and_an_unheld_section_is_flagged_with_its_line(self):
        synth = (
            "Intro.\n"
            "See the carried section §4.1 and §9.9 for it.\n"
            "See the carried section §4.1 only.\n"
        )
        assert _flag(synth, B41) == [(2, "See the carried section §4.1 and §9.9 for it.")]

    def test_covers_header_does_not_hold_a_section_but_the_bullets_own_text_does(self):
        synth = "See the carried section §5.5.\n"
        assert _flag(synth, "17. **M - A (Covers Contract §5.5).** text\n") == [
            (1, "See the carried section §5.5.")
        ]
        assert _flag(synth, "17. **M - A (Covers Contract §5.5).** cites §5.5 here\n") == []

    def test_group_citations(self):
        line = "see §4.3 [Tier 1]."
        assert _flag(line, "A sentence about §4.3 only.\n") == [(1, line)]
        assert _flag(line, B43) == []
        assert _flag("see §4.3 [`Tier   1`].", "*From the contract: §4.3 [Tier 1] 1*\n\n1. a\n") == []
        assert _flag(line, "*From the contract: §4.3 [Tier 2] 1*\n\n1. a\n") == [(1, line)]

    def test_code_spans_and_fences_are_neither_claims_nor_citations(self):
        assert _flag("Use `the carried section` and §9.9 here.\n", NOTHING) == []
        assert _flag("```\nsee the carried section §9.9\n```\n", NOTHING) == []

    def test_prescriptive_claim_without_a_section_reads_its_spans(self):
        carried = "The text has `alpha_value` and `beta_value`.\n"
        ok = "Use the name as given in the carried section: `alpha_value`.\n"
        bad = "Use the name as given in the carried section: `gamma_value`.\n"
        assert _flag(ok, carried) == []
        assert _flag(bad, carried) == [(1, bad.strip())]
        assert _flag("The carried section covers it.\n", carried) == []

    def test_no_carried_section_gives_nothing(self):
        assert engineering._false_carried_citations("See the carried section §9.9.\n") == []
        assert engineering._false_carried_citations(f"x\n{HEADING}") == []

    def test_the_prescriptive_phrase_needs_no_as(self):
        carried = "The text has `present_one`.\n"
        bad = "Define the regexes specified in the carried section: `abc_missing`.\n"
        assert _flag(bad, carried) == [(1, bad.strip())]
        good = "Keep `zzzmissing` and use as given in the carried section `present_one`.\n"
        assert _flag(good, carried) == []

    def test_only_a_prescriptive_phrase_reads_values(self):
        assert _flag("The carried section lists `zzzabc`.\n", NOTHING) == []
        bad = "Use the name as given in the carried section: `zzzabc`.\n"
        assert _flag(bad, NOTHING) == [(1, bad.strip())]

    @pytest.mark.parametrize("line,carried,flagged", [
        ("matching the literal in Contract §4.3.1.", "Mentions §4.3.1 only.\n", True),
        ("matching the literal in Contract §4.3.1.", B43, True),
        ("matching the literal in Contract §4.3.1, item (1).", "Mentions §4.3.1 only.\n", True),
        ("matching the literal in Contract §4.3.1, item (1).", B43, False),
        ("as specified in Contract §4.3.1: `x`", NOTHING, False),
        ("per Contract §4.3.1", NOTHING, False),
    ])
    def test_contract_handoffs_need_a_block_holding_them(self, line, carried, flagged):
        assert (_flag(line, carried) != []) is flagged

    @pytest.mark.parametrize("line,flagged", [
        ("emit the warning from the log-line register in the carried section", True),
        ("logs the exact fallback warning from the carried section", True),
        ("the project-name regex in the carried section (`^[a-z]+$`)", False),
        ("the literal equality test cited in the carried section", False),
        ("Emit the coverage warning from the carried log-line register.", True),
        ("Emit the coverage warning from the carried log-line register: `x`", False),
    ])
    def test_value_kinds_named_in_the_carried_section(self, line, flagged):
        assert (_flag(line + "\n", NOTHING) != []) is flagged

    @pytest.mark.parametrize("line,flagged", [
        ("Report missing items as prescribed in Contract §4.1.", True),
        ("as specified in Contract §4.1 item 2.", False),
        ("as specified in Contract §4.1 item 7.", True),
        ("Write all 3 REQUIRED tests defined in Contract §4.1.", False),
        ("as specified in Contract §4.1 for the tests.", True),
        ("REQUIRED tests are " + "x" * 60 + " as specified in Contract §4.1.", True),
        ("Run the check from Contract §4.1 (2) across every command.", False),
        ("Literal rendering from Contract §4.1 [Any group] 3 passes.", False),
        ("It passes the binding assertion from Contract §4.1 Test 1.", False),
        ("Author tests covering all 30 Integrate core acceptance criteria from Contract §4.1.", False),
        ("Run the check from Contract §4.1 (7) across every command.", True),
        ("All required property tests from Contract §7.1 are implemented and pass.", True),
        ("verify the properties specified in the carried golden bullet and Contract §4.3.4.1.", True),
        ("(From Contract §7.1 AC #17, #18 and Section 4 constraints)", False),
        ("Rule (2) (see above) holds from Contract §7.1 onward.", True),
    ])
    def test_handoffs_over_a_block_of_items(self, line, flagged):
        assert (_flag(line + "\n", B41) != []) is flagged

    def test_a_block_whose_items_do_not_parse_carries_none_and_never_raises(self):
        carried = "*From the contract: §4.1 one to three*\n\n1. a\n"
        line = "as specified in Contract §4.1 item 2.\n"
        assert _flag(line, carried) == [(1, line.strip())]

    @pytest.mark.parametrize("synth,flagged", [
        ("`f` raises `RuntimeError` with exact wording on missing sections.\n", True),
        ("It fails with the exact message on a bad spec.\n", True),
        ("It fails with the exact message `bad spec`.\n", False),
        ("Each level returns the exact string.\n", False),
        ("- It raises `ValueError` with exact wording:\n      `msg`\n", False),
        ("It fails with the exact fallback warning from the carried section and returns `x`\n", True),
        ("matching the literal in Contract §4.3.1 and returns `x`\n", True),
    ])
    def test_exact_values_and_where_a_value_may_follow(self, synth, flagged):
        assert (_flag(synth, NOTHING) != []) is flagged

    @pytest.mark.parametrize("synth,flagged", [
        ("- as specified in Contract §4.3:\n  `x`\n", False),
        ("- as specified in Contract §4.3:\n```\nx\n```\n", False),
        ("- as specified in Contract §4.3:\n- another item\n", True),
        ("- as specified in Contract §4.3:\n", True),
        ("Carried verbatim from Contract §4.3 and §5.4:\n\n1. item\n", False),
        ("exactly as specified in Contract §4.3 (fields: `x`, `y`)\n", False),
        ("Match the literal in Contract §4.3. It has four parts:\n  1. item\n", True),
    ])
    def test_a_colon_introduces_a_value_only_when_a_block_follows(self, synth, flagged):
        assert (_flag(synth, NOTHING) != []) is flagged

    def test_introduces_value_helper(self):
        f = engineering._introduces_value
        assert f(["a:", "  b"], 0, 2)
        assert f(["a:", "", "```"], 0, 2)
        assert f(["a:", "- b"], 0, 2)
        assert not f(["- a:", "- b"], 0, 3)
        assert not f(["a:"], 0, 2)
        assert not f(["a:", "b"], 0, 2)

    def test_open_fence_line(self):
        f = engineering._open_fence_line
        assert f("no fence\n") is None
        assert f("a\n```\nb\n```\nc\n") is None
        assert f("a\n```\nb\n```\nc\n```\nd\n") == 6
        assert f("a\n```\nb\n") == 2

    def test_citation_group_normalizes(self):
        assert engineering._citation_group("`Tier   1`") == "tier 1"
        assert engineering._citation_group("EXECUTOR") == "executor"


class TestWarnFalseCarriedCitations:
    CLAIM = "See the carried section §9.9 here."

    def test_warning_renders_in_full_and_the_map_holds_plan_positions(self, agent, tmp_path, caplog):
        text = _carried_file(f"ok\n{self.CLAIM}\n", NOTHING)
        entries, start, ctx = _win(tmp_path, ["fine\n", text], start=4)
        assert agent._warn_false_carried_citations(entries, start, ctx) == {1: [2]}
        assert _msgs(caplog, "Milestone") == [
            "Milestone 5 cites the carried section for text it does not hold (the coding "
            f"agent never sees it): line 2: {self.CLAIM}"
        ]

    def test_an_unterminated_fence_is_warned_once_and_hides_what_follows(self, agent, tmp_path, caplog):
        synth = f"intro\n{self.CLAIM}\nmid\n```\nx\n{self.CLAIM}\n"
        entries, start, ctx = _win(tmp_path, [_carried_file(synth, NOTHING)], start=3)
        assert agent._warn_false_carried_citations(entries, start, ctx) == {0: [2]}
        assert _msgs(caplog, "Milestone 3 has an unterminated") == [
            "Milestone 3 has an unterminated code fence at line 4: the carried-citation "
            "check reads nothing after it"
        ]
        assert len(_msgs(caplog, "Milestone 3 cites")) == 1

    def test_a_closed_fence_draws_no_fence_warning(self, agent, tmp_path, caplog):
        synth = f"intro\n{self.CLAIM}\nmid\n```\n```\n"
        entries, start, ctx = _win(tmp_path, [_carried_file(synth, NOTHING)])
        agent._warn_false_carried_citations(entries, start, ctx)
        assert _msgs(caplog, "Milestone 1 has an unterminated") == []

    def test_unreadable_files_log_once_each_and_are_skipped(self, agent, tmp_path, caplog):
        text = _carried_file(f"{self.CLAIM}\n", NOTHING)
        entries, start, ctx = _win(tmp_path, [b"\xff\xfe\xfa", "DIR", text, None])
        assert agent._warn_false_carried_citations(entries, start, ctx) == {2: [1]}
        assert len(_msgs(caplog, "Could not read")) == 2
        assert len(_msgs(caplog, "Milestone 3 cites")) == 1

    def test_files_without_a_carried_section_give_an_empty_map(self, agent, tmp_path):
        entries, start, ctx = _win(tmp_path, [self.CLAIM + "\n"])
        assert agent._warn_false_carried_citations(entries, start, ctx) == {}

    def test_an_appended_file_is_checked_against_what_was_appended(self, agent, tmp_path, caplog):
        entries, start, ctx = _win(tmp_path, [f"{self.CLAIM}\nSee the carried section §4.1.\n"])
        assert agent._append_carries({0: B41.rstrip("\n")}, entries, start, ctx) == 1
        assert agent._warn_false_carried_citations(entries, start, ctx) == {0: [1]}


# === Milestone 18: execute(), the composer, the Phase-2 gather, the re-glob ===

import asyncio
import re

MS_TAIL = "\n**Acceptance Criteria:**\n1. ok.\n\n**Verification:**\n* run.\n"
CARRY_PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs. Each numbered case below is a "
    "test of every clause it states; a line above that names a case by number points to "
    "it and does not restate it."
)


def _exec_state(tmp_path, **over):
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    state = {
        "directive": "D",
        "project_context": str(project),
        "metadata": {"directive_path": str(tmp_path / "dir" / "SD_01_X.md")},
    }
    state.update(over)
    return state


def _project_dir(tmp_path):
    return tmp_path / "proj" / ".ai" / "milestones"


def _prior(tmp_path, *numbers):
    mdir = _project_dir(tmp_path)
    mdir.mkdir(parents=True, exist_ok=True)
    for n in numbers:
        (mdir / f"MILESTONE_{n}.md").write_text(f"prior {n}\n", encoding="utf-8")


def _wire(agent, contract="", golden="", plan=None, extra=None, body=None):
    """Mock the sidecar derivation and the composer; return the composer's call log."""
    calls = []
    agent._derive_stage65_sidecars = AsyncMock(
        return_value=(contract, golden, golden if plan is None else plan)
    )

    async def gen(num, title, desc, plan_text, contract_excerpt=""):
        calls.append({"num": num, "title": title, "excerpt": contract_excerpt})
        if body is not None:
            return (num, body(num))
        add = extra(num) if extra else ""
        return (num, f"### Milestone {num}: {title}\n{add}{MS_TAIL}")

    agent._generate_milestone = AsyncMock(side_effect=gen)
    return calls


def _read(tmp_path, n):
    return (_project_dir(tmp_path) / f"MILESTONE_{n}.md").read_text(encoding="utf-8")


def _g(*lines, glob="**Global sections:** §1", extra_header=()):
    out = [glob, *extra_header, ""] if glob else []
    return "\n".join(out + list(lines)) + "\n"


class TestExecuteValidation:
    @pytest.mark.parametrize("key", ["directive", "project_context"])
    @pytest.mark.parametrize("bad", ["ABSENT", None, ""])
    async def test_missing_or_empty_required_key_raises(self, agent, tmp_path, key, bad):
        state = _exec_state(tmp_path)
        if bad == "ABSENT":
            del state[key]
        else:
            state[key] = bad
        agent._derive_stage65_sidecars = AsyncMock()
        with pytest.raises(ValueError) as exc:
            await agent.execute(state)
        assert str(exc.value).startswith(f"LSEAgent.execute requires state['{key}']")
        agent._derive_stage65_sidecars.assert_not_called()

    async def test_both_keys_empty_raises(self, agent):
        with pytest.raises(ValueError, match=r"requires state\['directive'\]"):
            await agent.execute({"directive": "", "project_context": ""})
        with pytest.raises(ValueError, match=r"requires state\['directive'\]"):
            await agent.execute({})

    async def test_execute_binds_directive_path_fail_loud_before_any_sibling(self, agent):
        agent._derive_stage65_sidecars = AsyncMock()
        agent._finalize_plan = MagicMock()
        with pytest.raises(KeyError):
            await agent.execute({"directive": "D", "project_context": "/x"})
        agent._derive_stage65_sidecars.assert_not_called()
        agent._finalize_plan.assert_not_called()


class TestDuplicateOrdinal:
    async def test_duplicate_ordinal_raises_before_generation(self, agent, tmp_path):
        calls = _wire(agent, golden="x")
        agent._run_phase2_generation = AsyncMock()
        agent._finalize_plan = MagicMock()
        dupes = [(1, "A", "a"), (1, "B", "b")]
        with patch.object(engineering, "_parse_plan", return_value=dupes):
            with pytest.raises(RuntimeError) as exc:
                await agent.execute(_exec_state(tmp_path))
        assert str(exc.value).startswith("Duplicate milestone ordinal 1 in the parsed plan. ")
        assert agent._generate_milestone.call_count == 0
        assert agent._run_phase2_generation.call_count == 0
        agent._finalize_plan.assert_not_called()
        assert calls == []

    async def test_unique_ordinals_pass_the_assert(self):
        engineering._assert_unique_ordinals([(1, "a", ""), (2, "b", "")])


class TestComposer:
    async def test_generate_milestone_is_a_thin_composer(self, agent):
        agent._render_milestone_prompt = MagicMock(return_value=("S", "H"))
        agent._generate_with_retry = AsyncMock(return_value="BODY")
        out = await agent._generate_milestone(4, "T", "D", "P", contract_excerpt="EX")
        assert out == (4, "BODY")
        agent._render_milestone_prompt.assert_called_once_with(4, "T", "D", "P", contract_excerpt="EX")
        agent._generate_with_retry.assert_awaited_once_with(("S", "H"), 4)

    async def test_the_excerpt_defaults_to_an_empty_string_never_none(self, agent):
        agent._render_milestone_prompt = MagicMock(return_value=("S", "H"))
        agent._generate_with_retry = AsyncMock(return_value="B")
        await agent._generate_milestone(1, "T", "D", "P")
        assert agent._render_milestone_prompt.call_args.kwargs == {"contract_excerpt": ""}

    async def test_one_response_per_milestone_is_written_byte_for_byte(self, agent, tmp_path):
        golden = _g("1. **Alpha** a", "2. **Beta** b", "3. **Gamma** c")
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", "", golden))
        bodies = {}

        async def prim(prompt, num):
            text = f"### Milestone {num}: T{num}\nbody\n### Milestone 99: decoy\n{MS_TAIL}"
            bodies[num] = text
            return text

        agent._generate_with_retry = AsyncMock(side_effect=prim)
        await agent.execute(_exec_state(tmp_path))
        assert agent._generate_with_retry.await_count == 3
        for n in (1, 2, 3):
            assert _read(tmp_path, n) == bodies[n]


class TestArchive:
    def _arch(self, agent, tmp_path, rows, excerpts=None):
        entries = [(n, t, "s") for n, t in rows]
        start = rows[0][0]
        agent._archive_lse_inputs(entries, "PLAN", excerpts or {}, start, str(tmp_path))
        return (tmp_path / ".ai" / "synthesis" / "INDEX.md").read_text(encoding="utf-8")

    def test_a_later_plan_appends_to_the_index(self, agent, tmp_path):
        self._arch(agent, tmp_path, [(4, "Alpha"), (5, "Beta")])
        text = self._arch(agent, tmp_path, [(6, "Gamma")])
        lines = text.splitlines()
        assert lines[0] == "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
        assert lines[1] == "|---|---|---|---|---|---|"
        assert [l.split("|")[2].strip() for l in lines[2:]] == ["Alpha", "Beta", "Gamma"]

    def test_a_replanned_milestone_replaces_its_row(self, agent, tmp_path):
        self._arch(agent, tmp_path, [(4, "Alpha"), (5, "Beta")])
        text = self._arch(agent, tmp_path, [(5, "Beta again")])
        rows = text.splitlines()[2:]
        assert [r.split("|")[1].strip() for r in rows] == ["4", "5"]
        assert [r.split("|")[2].strip() for r in rows] == ["Alpha", "Beta again"]

    def test_rows_sort_by_n_as_a_number(self, agent, tmp_path):
        self._arch(agent, tmp_path, [(10, "Ten")])
        text = self._arch(agent, tmp_path, [(9, "Nine")])
        assert [r.split("|")[1].strip() for r in text.splitlines()[2:]] == ["9", "10"]

    def test_the_model_cell_is_the_agents_configured_model(self, persona_dir, tmp_path, monkeypatch):
        monkeypatch.setattr(engineering, "get_default_gemini_model", lambda: "gemini-test")
        with patch.object(engineering.llm_factory, "create_llm_client"):
            a = LSEAgent()
        text = self._arch(a, tmp_path, [(1, "A")])
        assert text.splitlines()[2].split("|")[3].strip() == "gemini-test"

    def test_a_row_is_exactly_the_prescribed_shape(self, agent, tmp_path):
        excerpt = "## 1 Top\nx\n"
        text = self._arch(agent, tmp_path, [(3, "A")], {0: excerpt})
        human = (tmp_path / ".ai" / "synthesis" / "MILESTONE_3.prompt.md").read_text(encoding="utf-8")
        assert text.splitlines()[2] == (
            f"| 3 | A | test-model | {len(human):,} | {len(excerpt):,} | 1 |"
        )

    def test_synthesis_index_keeps_a_letter_suffixed_section_distinct(self, agent, tmp_path):
        text = self._arch(agent, tmp_path, [(1, "A")], {0: "## 5.3 a\nx\n## 5.3b b\ny\n"})
        assert text.splitlines()[2].endswith("| 5.3, 5.3b |")

    def test_synthesis_index_reports_the_sections_in_each_slice(self, agent, tmp_path):
        ex = "## 1 a\n### 1.1 b\n## 1 again\n```\n## 9 masked\n```\n"
        text = self._arch(agent, tmp_path, [(1, "A"), (2, "B")], {0: ex})
        rows = text.splitlines()[2:]
        assert rows[0].endswith("| 1, 1.1 |")
        assert rows[1].endswith("| — |")

    def test_system_and_prompt_files_are_written(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        self._arch(agent, tmp_path, [(2, "A"), (3, "B")])
        synth = tmp_path / ".ai" / "synthesis"
        assert (synth / "SYSTEM.md").read_text(encoding="utf-8") == "PERSONA TEXT é"
        for n in (2, 3):
            assert (synth / f"MILESTONE_{n}.prompt.md").read_text(encoding="utf-8").startswith(
                "# Directive Content"
            )
        assert f"LSE synthesis inputs archived: 2 prompts → {synth}" in _msgs(caplog)

    async def test_archive_runs_before_any_generation(self, agent, tmp_path):
        seen = {}
        entries = [(1, "A", "a"), (2, "B", "b")]

        async def gen(num, *a, **k):
            seen[num] = sorted(p.name for p in (tmp_path / ".ai" / "synthesis").iterdir())
            return (num, f"### Milestone {num}: T\n{MS_TAIL}")

        agent._generate_milestone = AsyncMock(side_effect=gen)
        spy = MagicMock(wraps=agent._archive_lse_inputs)
        agent._archive_lse_inputs = spy
        await agent._run_phase2_generation(entries, "P", {}, 1, str(tmp_path))
        spy.assert_called_once_with(entries, "P", {}, 1, str(tmp_path))
        for n in (1, 2):
            assert {"SYSTEM.md", "INDEX.md", "MILESTONE_1.prompt.md", "MILESTONE_2.prompt.md"} <= set(seen[n])


class TestWriteMilestone:
    def test_heading_is_stamped_with_the_file_number(self, agent, tmp_path):
        path = agent._write_milestone(7, "### Milestone 3: Thing\nbody\n### Milestone 4: later\n", str(tmp_path))
        assert path == tmp_path / ".ai" / "milestones" / "MILESTONE_7.md"
        assert path.read_text(encoding="utf-8") == (
            "### Milestone 7: Thing\nbody\n### Milestone 4: later\n"
        )

    def test_missing_heading_warns_and_keeps_content(self, agent, tmp_path, caplog):
        agent._write_milestone(7, "no heading\n", str(tmp_path))
        assert _msgs(caplog, "No '### Milestone'") == [
            "No '### Milestone' heading found to normalize in milestone 7"
        ]
        assert _read_ms(tmp_path, 7) == "no heading\n"

    @pytest.mark.parametrize("title,want", [
        ("M1 - Timing", "Timing"), ("M1 – Timing", "Timing"), ("M1 — Timing", "Timing"),
        ("M1: Timing", "Timing"), ("Report (M6)", "Report"),
    ])
    def test_local_labels_are_stripped_from_the_first_title_only(self, title, want):
        body = "body M1 - Timing (M6)\n### Milestone 11: M2 - later\n"
        out = engineering._strip_local_label(f"### Milestone 10: {title}\n{body}")
        assert out == f"### Milestone 10: {want}\n{body}"

    @pytest.mark.parametrize("title", [
        "M2M Bridge", "M2-Bridge", "M2", "(M6)", "M1 - ", "Retry M2 - later",
    ])
    def test_kept_titles_are_written_unchanged(self, agent, tmp_path, title):
        content = f"### Milestone 3: {title}\nbody\n"
        agent._write_milestone(10, content, str(tmp_path))
        assert _read_ms(tmp_path, 10) == f"### Milestone 10: {title}\nbody\n"

    def test_a_blank_title_returns_the_content_unchanged(self):
        content = "### Milestone 10: M1 - \nbody\n"
        lead = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+")
        with patch.object(engineering, "_LOCAL_LABEL_LEAD_RE", lead):
            assert engineering._strip_local_label(content) == content
        assert engineering._strip_local_label(content) == content


def _read_ms(tmp_path, n):
    return (tmp_path / ".ai" / "milestones" / f"MILESTONE_{n}.md").read_text(encoding="utf-8")


class TestGatherAndAtomicDelivery:
    def _entries(self, n, start=1):
        return [(start + i, f"T{i}", "s") for i in range(n)]

    async def test_gather_cancellation_removes_the_window_and_keeps_synthesis(self, agent, tmp_path):
        agent._generate_with_retry = AsyncMock(side_effect=asyncio.CancelledError())
        golden = _g("1. **Alpha** a")
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", golden, golden))
        with pytest.raises(RuntimeError) as exc:
            await agent.execute(_exec_state(tmp_path))
        assert str(exc.value) == (
            "Incomplete milestone generation: 0/1 succeeded. Missing milestones: [1]. "
            "Errors: ['CancelledError: ']"
        )
        assert not (_project_dir(tmp_path) / "MILESTONE_1.md").exists()
        assert (tmp_path / "proj" / ".ai" / "synthesis" / "SYSTEM.md").exists()

    async def test_a_failed_gather_logs_no_success_line(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        agent._generate_with_retry = AsyncMock(side_effect=asyncio.CancelledError())
        golden = _g("1. **Alpha** a")
        agent._derive_stage65_sidecars = AsyncMock(return_value=("", golden, golden))
        with pytest.raises(RuntimeError):
            await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "LSE wrote") == []

    async def test_a_bad_result_shape_is_reported_in_plan_order(self, agent, tmp_path):
        async def gen(num, *a, **k):
            if num == 1:
                return "not a tuple"
            if num == 2:
                raise ValueError("boom")
            return (num, "### Milestone 3: x\n")

        agent._generate_milestone = AsyncMock(side_effect=gen)
        with pytest.raises(RuntimeError) as exc:
            await agent._run_phase2_generation(self._entries(3), "P", {}, 1, str(tmp_path))
        assert str(exc.value) == (
            "Incomplete milestone generation: 1/3 succeeded. Missing milestones: [1, 2]. "
            "Errors: [\"invalid result shape: 'not a tuple'\", 'ValueError: boom']"
        )

    async def test_generation_failure_raises_before_any_write(self, agent, tmp_path):
        async def gen(num, *a, **k):
            if num == 2:
                raise RuntimeError("x")
            return (num, "### Milestone 1: x\n")

        agent._generate_milestone = AsyncMock(side_effect=gen)
        spy = MagicMock(wraps=agent._write_milestone)
        agent._write_milestone = spy
        with pytest.raises(RuntimeError, match="Incomplete milestone generation"):
            await agent._run_phase2_generation(self._entries(2), "P", {}, 1, str(tmp_path))
        spy.assert_not_called()

    @pytest.mark.parametrize("exc", [OSError("disk"), KeyboardInterrupt()])
    async def test_a_failed_write_unlinks_the_window_and_keeps_earlier_runs(
        self, agent, tmp_path, monkeypatch, exc
    ):
        golden = _g("1. **A** a", "2. **B** b", "3. **C** c")
        _wire(agent, golden=golden)
        _prior(tmp_path, 1)
        (_project_dir(tmp_path) / "MILESTONE_1.md").write_text("keep", encoding="utf-8")
        real = Path.write_text

        def fake(self, *a, **k):
            if self.name == "MILESTONE_3.md":
                raise exc
            return real(self, *a, **k)

        monkeypatch.setattr(Path, "write_text", fake)
        with pytest.raises(type(exc)):
            await agent.execute(_exec_state(tmp_path))
        for n in (2, 3, 4):
            assert not (_project_dir(tmp_path) / f"MILESTONE_{n}.md").exists()
        assert _read(tmp_path, 1) == "keep"
        assert (tmp_path / "proj" / ".ai" / "synthesis" / "INDEX.md").exists()

    async def test_an_unlink_oserror_is_swallowed_and_the_original_reraised(
        self, agent, tmp_path, monkeypatch, caplog
    ):
        golden = _g("1. **A** a", "2. **B** b", "3. **C** c")
        _wire(agent, golden=golden)
        real_write, real_unlink = Path.write_text, Path.unlink

        def fake_write(self, *a, **k):
            if self.name == "MILESTONE_3.md":
                raise KeyboardInterrupt()
            return real_write(self, *a, **k)

        def fake_unlink(self, *a, **k):
            if self.name == "MILESTONE_1.md":
                raise OSError("locked")
            return real_unlink(self, *a, **k)

        monkeypatch.setattr(Path, "write_text", fake_write)
        monkeypatch.setattr(Path, "unlink", fake_unlink)
        with pytest.raises(KeyboardInterrupt):
            await agent.execute(_exec_state(tmp_path))
        assert (_project_dir(tmp_path) / "MILESTONE_1.md").exists()
        assert not (_project_dir(tmp_path) / "MILESTONE_2.md").exists()
        assert not (_project_dir(tmp_path) / "MILESTONE_3.md").exists()
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


class TestCheckPhase2Results:
    def test_near_misses_are_ignored_and_the_missing_number_named(self, agent, tmp_path):
        mdir = _project_dir(tmp_path)
        mdir.mkdir(parents=True)
        for name in ("MILESTONE_3_old.md", "MILESTONE_3x.md", "MILESTONE_3.md.bak",
                     "MILESTONE_PLAN_SD_03a_Planning_Engine.md"):
            (mdir / name).write_text("x", encoding="utf-8")
        with pytest.raises(RuntimeError) as exc:
            agent._check_phase2_results([], [(3, "T", "s")], 3, str(tmp_path))
        assert str(exc.value) == "Missing expected milestone files: {3}"

    def test_files_outside_the_window_are_ignored_on_success(self, agent, tmp_path):
        _prior(tmp_path, 1, 2, 3, 9)
        agent._check_phase2_results([], [(2, "T", "s"), (3, "T", "s")], 2, str(tmp_path / "proj"))
        assert (_project_dir(tmp_path) / "MILESTONE_1.md").exists()

    def test_a_failed_reglob_unlinks_the_window_and_keeps_prior_files(self, agent, tmp_path):
        _prior(tmp_path, 1, 2)
        entries = [(2, "T", "s"), (3, "T", "s")]
        with pytest.raises(RuntimeError, match=r"Missing expected milestone files: \{3\}"):
            agent._check_phase2_results([], entries, 2, str(tmp_path / "proj"))
        assert not (_project_dir(tmp_path) / "MILESTONE_2.md").exists()
        assert (_project_dir(tmp_path) / "MILESTONE_1.md").exists()

    async def test_the_check_is_called_once_with_the_exact_values(self, agent, tmp_path):
        _wire(agent, golden=_g("1. **A** a", "2. **B** b"))
        _prior(tmp_path, 1, 2, 3)
        sentinel = [(4, "x"), (5, "y")]
        agent._run_phase2_generation = AsyncMock(return_value=sentinel)
        agent._check_phase2_results = MagicMock()
        agent._append_carries = MagicMock()
        state = _exec_state(tmp_path)
        await agent.execute(state)
        (args, kwargs), = [(c.args, c.kwargs) for c in agent._check_phase2_results.call_args_list]
        gather_entries = agent._run_phase2_generation.call_args.args[0]
        assert args[0] is sentinel
        assert args[1] is gather_entries
        assert args[2] == 4 and args[3] == state["project_context"] and kwargs == {}

    async def test_a_missing_window_file_raises_through_execute_and_logs_no_success(
        self, agent, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)
        _wire(agent, golden=_g("1. **A** a", "2. **B** b"))
        _prior(tmp_path, 1)
        agent._run_phase2_generation = AsyncMock(return_value=[])
        with pytest.raises(RuntimeError, match="Missing expected milestone files"):
            await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "LSE wrote") == []
        assert (_project_dir(tmp_path) / "MILESTONE_1.md").exists()

    async def test_an_append_failure_raises_and_logs_no_success(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        _wire(agent, golden=_g("1. **A** a"))
        agent._append_carries = MagicMock(side_effect=OSError("disk"))
        with pytest.raises(OSError):
            await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "LSE wrote") == []


class TestCoverageSweep:
    CONTRACT = (
        "## 1 Global\ng\n## 4 Four\nf\n### 4.1 One\no\n#### 4.1.1 Deep\nd\n### 4.2 Two\nt\n"
    )

    async def test_uncovered_sections_use_ancestor_and_descendant_closure(self, agent, tmp_path, caplog):
        _wire(agent, contract=self.CONTRACT, golden=_g("1. **A** (Covers Contract §4.1)"))
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "contract sections") == [
            "contract sections in no milestone slice: ['4.2'] — prescription the LSE will never see"
        ]

    async def test_uncovered_sections_skipped_when_nothing_was_sliced(self, agent, tmp_path, caplog):
        _wire(agent, contract=self.CONTRACT, golden=_g("1. **A** plain", glob=None))
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "contract sections") == []

    async def test_a_fully_covered_contract_logs_no_uncovered_sections(self, agent, tmp_path, caplog):
        _wire(agent, contract=self.CONTRACT, golden=_g("1. **A** (Covers Contract §4)"))
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "contract sections") == []

    async def test_gate_sections_and_subsections_are_not_reported(self, agent, tmp_path, caplog):
        golden = _g("1. **A** (Covers Contract §1)", extra_header=["**Gate sections:** §4.1"])
        _wire(agent, contract=self.CONTRACT, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "contract sections") == [
            "contract sections in no milestone slice: ['4', '4.2'] — prescription the LSE will never see"
        ]

    async def test_a_gate_is_not_added_to_the_slice(self, agent, tmp_path, caplog):
        contract = (
            "## 1 G\ng\n## 7 Seven\ni\n### 7.1 One\nS71-MARK\n### 7.2 Two\nS72-MARK\n"
            "#### 7.2.1 Deep\nS721-MARK\n"
        )
        golden = _g("1. **A** (Covers Contract §7.1)", extra_header=["**Gate sections:** §7.2"])
        calls = _wire(agent, contract=contract, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "contract sections") == []
        assert "S71-MARK" in calls[0]["excerpt"]
        assert "S72-MARK" not in calls[0]["excerpt"] and "S721-MARK" not in calls[0]["excerpt"]

    async def test_a_gate_range_expands(self, agent, tmp_path, caplog):
        contract = "## 1 G\ng\n## 7 S\ni\n### 7.1 a\na\n### 7.2 b\nb\n### 7.3 c\nc\n### 7.4 d\nd\n"
        golden = _g("1. **A** (Covers Contract §1)", extra_header=["**Gate sections:** §7.1–7.3"])
        _wire(agent, contract=contract, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "contract sections") == [
            "contract sections in no milestone slice: ['7', '7.4'] — prescription the LSE will never see"
        ]

    async def test_unlisted_siblings_and_ancestors_of_a_gate_are_reported(self, agent, tmp_path, caplog):
        contract = "## 1 G\ng\n## 7 S\ni\n### 7.1 a\na\n### 7.2 b\nb\n"
        golden = _g("1. **A** (Covers Contract §1)", extra_header=["**Gate sections:** §7.1"])
        _wire(agent, contract=contract, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "contract sections") == [
            "contract sections in no milestone slice: ['7', '7.2'] — prescription the LSE will never see"
        ]


OFFSET_CONTRACT = (
    "## 1 Global\nGLOBAL-MARK\n## 2 Alpha\nALPHA-MARK\n## 3 Beta\nBETA-MARK\n"
    "## 4 Unmapped\nUNMAPPED-MARK\n"
)


class TestOffsetGoldenRekey:
    async def test_execute_renumbering_really_ran_on_the_offset_golden(self, agent, tmp_path):
        golden = _g("20. **Alpha** (Covers Contract §2)", "21. **Beta** (Covers Contract §3)")
        calls = _wire(agent, contract=OFFSET_CONTRACT, golden=golden)
        _prior(tmp_path, 5)
        result = await agent.execute(_exec_state(tmp_path))
        by_num = {c["num"]: c["excerpt"] for c in calls}
        assert sorted(by_num) == [6, 7]
        assert "ALPHA-MARK" in by_num[6] and "BETA-MARK" not in by_num[6]
        assert "BETA-MARK" in by_num[7] and "ALPHA-MARK" not in by_num[7]
        assert "GLOBAL-MARK" in by_num[6] and "GLOBAL-MARK" in by_num[7]
        assert "UNMAPPED-MARK" not in by_num[6] and "UNMAPPED-MARK" not in by_num[7]
        mdir = _project_dir(tmp_path)
        assert result == {
            "agent_name": "lead_systems_engineer",
            "milestones_content": [
                str((mdir / "MILESTONE_6.md").resolve()),
                str((mdir / "MILESTONE_7.md").resolve()),
            ],
        }

    async def test_a_bullet_without_a_coverage_map_delivers_empty_and_does_not_shift(self, agent, tmp_path):
        contract = "## 1 G\nGLOBAL-MARK\n## 2 Two\nTWO-MARK\n## 3 Three\nTHREE-MARK\n"
        golden = _g(
            "1. **A** (Covers Contract §2)", "2. **B** no map", "3. **C** (Covers Contract §3)"
        )
        calls = _wire(agent, contract=contract, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        by_num = {c["num"]: c["excerpt"] for c in calls}
        assert by_num[2] == ""
        assert "THREE-MARK" in by_num[3] and "TWO-MARK" not in by_num[3]

    async def test_the_archive_holds_the_rekeyed_excerpt(self, agent, tmp_path):
        golden = _g("20. **Alpha** (Covers Contract §2)", "21. **Beta** (Covers Contract §3)")
        _wire(agent, contract=OFFSET_CONTRACT, golden=golden)
        _prior(tmp_path, 5)
        await agent.execute(_exec_state(tmp_path))
        synth = tmp_path / "proj" / ".ai" / "synthesis"
        assert "ALPHA-MARK" in (synth / "MILESTONE_6.prompt.md").read_text(encoding="utf-8")
        assert "ALPHA-MARK" not in (synth / "MILESTONE_7.prompt.md").read_text(encoding="utf-8")


class TestRunLevelSweepsThroughExecute:
    async def test_must_carries_are_keyed_by_position_across_a_gap(self, agent, tmp_path, caplog):
        golden = _g("1. **A** — keep `test_one`", "2. **B** no test", "3. **C** — keep `test_three`")
        _wire(agent, golden=golden, extra=lambda n: {1: "test_one\n", 3: "test_three\n"}.get(n, ""))
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "Milestone") == []

    async def test_a_dropped_name_warns_once_with_the_file_number(self, agent, tmp_path, caplog):
        golden = _g("1. **A** — keep `test_one`", "2. **B** no test", "3. **C** — keep `test_three`")
        _prior(tmp_path, 1, 2, 3, 4, 5)
        _wire(agent, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        warns = _msgs(caplog, "Milestone")
        assert warns == [
            "Milestone 6 drops a test its golden bullet names (a must-carry the planner did "
            "not keep): test_one",
            "Milestone 8 drops a test its golden bullet names (a must-carry the planner did "
            "not keep): test_three",
        ]
        assert agent._generate_milestone.await_count == 3

    async def test_a_golden_numbered_from_seven_is_keyed_before_renumbering(self, agent, tmp_path, caplog):
        golden = _g("7. **A** — keep `test_a`", "8. **B** x", "9. **C** — keep `test_c`")
        _wire(agent, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        assert [m.split(" drops")[0] for m in _msgs(caplog, "Milestone")] == ["Milestone 1", "Milestone 3"]

    async def test_a_name_carried_only_by_its_own_milestone_is_not_flagged_on_an_earlier_one(
        self, agent, tmp_path, caplog
    ):
        golden = _g("1. **A** x", "2. **B** x", "3. **C** — keep `test_three`")
        _wire(agent, golden=golden, extra=lambda n: "test_three\n" if n == 3 else "")
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "Milestone") == []

    async def test_a_drop_does_not_regenerate_or_raise_and_the_file_begins_with_its_generation(
        self, agent, tmp_path, caplog
    ):
        golden = _g("1. **A** — keep `test_gone`")
        calls = _wire(agent, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        assert len(calls) == 1
        gen = f"### Milestone 1: {calls[0]['title']}\n{MS_TAIL}"
        assert _read(tmp_path, 1).startswith(gen.rstrip("\n"))
        assert len(_msgs(caplog, "Milestone 1 drops")) == 1

    @pytest.mark.parametrize("line,message", [
        ("The module contains no stubs.",
         "Milestone 1 prescribes an absence without the inspection-only marker (a test may "
         "assert a later method is absent): The module contains no stubs."),
        ("Assert NotImplementedError is raised.",
         "Milestone 1 pins a placeholder body to NotImplementedError (the milestone that "
         "fills it in will break the test): Assert NotImplementedError is raised."),
        ("Verify no hits for the name.",
         "Milestone 1 verifies a scoped absence (test it behaviourally; a source grep breaks "
         "when a later milestone uses the name for another purpose): Verify no hits for the name."),
    ])
    async def test_each_absence_scan_logs_its_full_warning(self, agent, tmp_path, caplog, line, message):
        _wire(agent, golden=_g("1. **A** plain"), extra=lambda n: line + "\n")
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "Milestone 1 ") == [message]

    async def test_a_dropped_name_with_an_absence_line_in_the_carried_text_warns_only_the_drop(
        self, agent, tmp_path, caplog
    ):
        golden = _g("1. **A** — keep `test_gone` The module contains no stubs.")
        _wire(agent, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        warns = _msgs(caplog, "Milestone")
        assert len(warns) == 1 and warns[0].endswith("test_gone")
        assert "test_gone" in _read(tmp_path, 1).split("## Carried from the directive")[1]

    async def test_a_false_carried_citation_is_flagged_in_full(self, agent, tmp_path, caplog):
        _wire(agent, golden=_g("1. **A** plain"), extra=lambda n: "See the carried section §9.9 here.\n")
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "Milestone 1 cites") == [
            "Milestone 1 cites the carried section for text it does not hold (the coding "
            "agent never sees it): line 2: See the carried section §9.9 here."
        ]

    async def test_a_code_span_casualty_in_an_unlisted_section_warns_once_in_full(self, agent, tmp_path, caplog):
        line = "Use `the @" + "produces: x.py tag` inline."
        contract = f"## 1 G\ng\n## 2 Dark\n{line}\n"
        _wire(agent, contract=contract, golden=_g("1. **A** (Covers Contract §1)"))
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "The @produces strip alters") == [
            "The @produces strip alters a code span before the planner sees it (keep the "
            "tag outside the span, or split the marker into two adjacent literals): " + line
        ]

    async def test_a_regex_literal_in_the_contract_only_warns_exactly_once(self, agent, tmp_path, caplog):
        literal = 're.compile(r"^@' + 'produces: x")'
        contract = f"## 1 G\nbody {literal} more\n"
        _wire(agent, contract=contract, golden=_g("1. **A** (Covers Contract §1)"), plan="1. **A** a\n")
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "The @produces strip alters a regex literal") == [
            f"The @produces strip alters a regex literal before the planner sees it "
            f"(write it as two adjacent literals): {literal[:-1]}"
        ]

    async def test_carried_text_is_appended_verbatim(self, agent, tmp_path):
        golden = _g(
            "1. **A** — *Must-carry (amendment #5):* keep this `@" + "produces: x.py`",
            "2. **B** — second",
        )
        _prior(tmp_path, 1, 2, 3, 4, 5)
        calls = _wire(agent, golden=golden)
        await agent.execute(_exec_state(tmp_path))
        gen6 = f"### Milestone 6: {calls[0]['title']}\n{MS_TAIL}"
        text6 = _read(tmp_path, 6)
        assert text6.startswith(gen6.rstrip("\n") + "\n\n## Carried from the directive\n\n" + CARRY_PREAMBLE + "\n\n1. ")
        assert "@" + "produces" not in text6
        assert _read(tmp_path, 7).rstrip("\n").endswith("2. **B** — second")
        assert _read(tmp_path, 5) == "prior 5\n"

    async def test_the_archived_prompt_lacks_the_heading_and_the_file_has_it(self, agent, tmp_path):
        _wire(agent, golden=_g("1. **A** plain"))
        await agent.execute(_exec_state(tmp_path))
        prompt = (tmp_path / "proj" / ".ai" / "synthesis" / "MILESTONE_1.prompt.md").read_text(encoding="utf-8")
        assert "## Carried from the directive" not in prompt
        assert "## Carried from the directive" in _read(tmp_path, 1)

    async def test_a_plan_with_no_golden_appends_nothing(self, agent, tmp_path):
        calls = _wire(agent, golden="", plan="1. **A** plain\n")
        await agent.execute(_exec_state(tmp_path))
        assert _read(tmp_path, 1) == f"### Milestone 1: {calls[0]['title']}\n{MS_TAIL}"

    async def test_an_unresolvable_carry_raises_before_the_lse_or_any_directory(self, agent, tmp_path):
        golden = _g("1. **A** x", "   *Carry:* §9.9 1")
        _wire(agent, contract="## 1 G\ng\n", golden=golden)
        with pytest.raises(RuntimeError, match="unresolvable reference"):
            await agent.execute(_exec_state(tmp_path))
        assert agent._generate_milestone.call_count == 0
        assert not (tmp_path / "proj" / ".ai").exists()

    async def test_a_clean_run_logs_the_append_line_for_every_file(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        _wire(agent, golden=_g("1. **A** a", "2. **B** b", "3. **C** c"))
        await agent.execute(_exec_state(tmp_path))
        assert _msgs(caplog, "Appended") == [
            "Appended the directive's own text to 3 milestone file(s) under "
            "'## Carried from the directive'."
        ]

    async def test_sweep_order_and_the_success_line_come_last(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        _wire(agent, golden=_g("1. **A** a", "2. **B** b"))
        order = []
        for name in ("_append_carries", "_warn_dropped_must_carries",
                     "_warn_absence_prescriptions", "_warn_false_carried_citations"):
            real = getattr(agent, name)

            def spy(*a, _real=real, _name=name, **k):
                order.append(_name)
                return _real(*a, **k)

            setattr(agent, name, spy)
        await agent.execute(_exec_state(tmp_path))
        assert order == [
            "_append_carries", "_warn_dropped_must_carries",
            "_warn_absence_prescriptions", "_warn_false_carried_citations",
        ]
        assert _msgs(caplog, "LSE wrote") == ["LSE wrote 2 milestone file(s) starting at MILESTONE_1.md."]

    async def test_strip_casualties_receive_the_whole_contract(self, agent, tmp_path):
        _wire(agent, contract="## 1 G\nWHOLE\n## 2 H\nDARK\n", golden=_g("1. **A** (Covers Contract §1)"))
        agent._warn_strip_casualties = MagicMock()
        await agent.execute(_exec_state(tmp_path))
        plan, contract = agent._warn_strip_casualties.call_args.args
        assert "DARK" in contract and plan.startswith("**Global")

    async def test_the_step_9_sibling_seam_is_called_with_pinned_arguments(self, agent, tmp_path):
        _wire(agent, golden=_g("1. **A** a"))
        agent._finalize_plan = MagicMock(return_value=12)
        agent._run_phase2_generation = AsyncMock(return_value=["r"])
        agent._check_phase2_results = MagicMock()
        agent._append_carries = MagicMock()
        agent._warn_dropped_must_carries = MagicMock()
        agent._warn_absence_prescriptions = MagicMock()
        agent._warn_false_carried_citations = MagicMock()
        state = _exec_state(tmp_path)
        out = await agent.execute(state)
        ctx = state["project_context"]
        entries = agent._finalize_plan.call_args.args[0]
        agent._finalize_plan.assert_called_once()
        assert agent._finalize_plan.call_args.args[3] == state["metadata"]["directive_path"]
        agent._run_phase2_generation.assert_awaited_once()
        assert agent._run_phase2_generation.call_args.args[3:] == (12, ctx)
        agent._warn_dropped_must_carries.assert_called_once_with({0: []}, entries, 12, ctx)
        agent._warn_absence_prescriptions.assert_called_once_with(entries, 12, ctx)
        agent._warn_false_carried_citations.assert_called_once_with(entries, 12, ctx)
        assert out["milestones_content"] == [
            str((Path(ctx) / ".ai" / "milestones" / "MILESTONE_12.md").resolve())
        ]
