"""Tests for ``app.core.agents.engineering``. The LLM factory is always mocked."""
import ast
import asyncio
import inspect
import logging
import re
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core import LSEAgent
from app.core.agents import engineering
from app.core.agents.engineering import (
    _extract_golden_path,
    _load_lse_persona,
    _normalize_section_id,
    _parse_plan,
)
from app.core.llm_factory import LLMResult

EM = "\N{EM DASH}"
EN = "\N{EN DASH}"
PERSONA_TEXT = "persona \N{EM DASH} text\n"


@pytest.fixture
def blueprints(tmp_path, monkeypatch):
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text(PERSONA_TEXT, encoding="utf-8")
    (personas / "workflow.yaml").write_text(
        "defaults:\n  gemini_model: test-gemini-model\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def factory():
    with patch("app.core.llm_factory.create_llm_client") as mocked:
        mocked.return_value.generate = AsyncMock(
            return_value=LLMResult(
                text="  1. **M1 - A**: a\n",
                finish_reason="STOP",
                output_tokens=1,
                reasoning_tokens=0,
            )
        )
        yield mocked


@pytest.fixture
def agent(blueprints, factory):
    return LSEAgent()


def _state(**extra):
    return {"agent_name": "lse", "metadata": {}, **extra}


# Construction and persona loading


def test_missing_persona_raises_naming_path(tmp_path, monkeypatch, factory):
    monkeypatch.setattr(engineering, "resolve_blueprints_dir", lambda: tmp_path)
    expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"

    with pytest.raises(RuntimeError) as excinfo:
        LSEAgent()

    assert str(excinfo.value).startswith(f"LSE persona file not found: {expected}")
    factory.assert_not_called()


def test_persona_is_loaded_once_from_the_blueprints_dir(blueprints, factory):
    with patch.object(engineering, "_load_lse_persona", wraps=_load_lse_persona) as load:
        agent = LSEAgent()

    load.assert_called_once_with()
    assert agent._persona == PERSONA_TEXT


def test_load_lse_persona_ast_single_exit():
    tree = ast.parse(textwrap.dedent(inspect.getsource(_load_lse_persona)))
    nodes = list(ast.walk(tree))

    assert sum(isinstance(node, ast.Return) for node in nodes) == 1
    assert sum(isinstance(node, ast.Raise) for node in nodes) == 1


def test_llm_client_factory_call_contract(agent, factory):
    assert agent._model == "test-gemini-model"
    factory.assert_called_once_with(
        provider="google", model=agent._model, max_output_tokens=65536
    )


def test_missing_gemini_model_raises_value_error(blueprints, factory, monkeypatch):
    def missing():
        raise ValueError("no model")

    monkeypatch.setattr(engineering, "get_default_gemini_model", missing)
    agent = LSEAgent.__new__(LSEAgent)

    with pytest.raises(ValueError, match="no model"):
        agent.__init__()

    assert not hasattr(agent, "_model")
    factory.assert_not_called()


def _is_placeholder(node: ast.stmt) -> bool:
    if isinstance(node, ast.Pass):
        return True
    if isinstance(node, ast.Expr):
        return isinstance(node.value, ast.Constant) and node.value.value is Ellipsis
    if isinstance(node, ast.Raise):
        exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
    return False


def _placeholder_functions(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = node.body[1:] if ast.get_docstring(node) is not None else node.body
        if all(_is_placeholder(statement) for statement in body):
            found.append(node.name)
    return found


def test_no_placeholder_function_bodies():
    source = Path(engineering.__file__).read_text(encoding="utf-8")

    assert _placeholder_functions(source) == []


def test_placeholder_scan_detects_each_form():
    source = (
        "def a():\n    pass\n"
        "def b():\n    ...\n"
        "async def c():\n    raise NotImplementedError\n"
        "def d():\n    '''Doc.'''\n    raise NotImplementedError('later')\n"
        "def e():\n    '''Doc only.'''\n"
        "class F:\n    pass\n"
        "def g():\n    return 1\n"
    )

    assert sorted(_placeholder_functions(source)) == ["a", "b", "c", "d", "e"]


def test_module_logger_is_named_after_the_module():
    assert engineering.logger is logging.getLogger("app.core.agents.engineering")


# Shared helpers


class TestSharedHelpers:
    def test_directive_path(self, agent):
        state = _state()
        state["metadata"]["directive_path"] = "/dir/spec.md"

        assert agent._directive_path(state) == Path("/dir/spec.md")

    def test_sidecar(self, agent):
        assert agent._sidecar(Path("/dir/spec.md"), ".golden.md") == Path(
            "/dir/spec.golden.md"
        )


def test_normalize_section_id_strips_section_and_whitespace():
    assert _normalize_section_id(" \N{SECTION SIGN} 4.7.1 ") == "4.7.1"
    assert _normalize_section_id("4.7.1") == "4.7.1"


# Golden Path extraction


class TestExtractGoldenPath:
    def test_extracts_golden_path(self):
        text = (
            "# Title\n\n## Distilled Wisdom (v2)\n\nintro\n\n### Golden Path (M1)\n"
            "1. one\n2. two\n\n### Other\nnot this\n\n## Next\nnor this\n"
        )

        assert _extract_golden_path(text) == "1. one\n2. two"

    def test_h2_terminates_golden_path(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n## Next\nmore\n"

        assert _extract_golden_path(text) == "body"

    def test_missing_wisdom(self):
        assert _extract_golden_path("## Other\n### Golden Path\nbody\n") is None

    def test_missing_golden_path(self):
        assert _extract_golden_path("## Distilled Wisdom\nbody\n") is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Next\n### Golden Path\nbody\n"

        assert _extract_golden_path(text) is None

    def test_h1_terminates_golden_path(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n"

        assert _extract_golden_path(text) == "body"

    def test_h4_does_not_terminate_golden_path(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n"

        assert _extract_golden_path(text) == "body\n#### Sub\nmore"

    def test_empty_or_whitespace_body_returns_none(self):
        assert _extract_golden_path("## Distilled Wisdom\n### Golden Path\n  \n\t\n") is None
        assert _extract_golden_path("## Distilled Wisdom\n### Golden Path\n# Top\n") is None


# Plan parsing


class TestParsePlan:
    def test_standard_entries(self):
        assert _parse_plan("1. **M1 - A**: a") == [(1, "M1 - A", "a")]

    def test_bold_wrapping_separator(self):
        assert _parse_plan("12. **M12 - Derive: Sidecars and routing.**") == [
            (12, "M12 - Derive", "Sidecars and routing.")
        ]

    def test_em_dash(self):
        assert _parse_plan(f"1. Title {EM} Scope") == [(1, "Title", "Scope")]

    def test_en_dash(self):
        assert _parse_plan(f"1. Title {EN} Scope") == [(1, "Title", "Scope")]

    def test_first_separator_only(self):
        assert _parse_plan(f"1. A: b: c {EM} d") == [(1, "A", f"b: c {EM} d")]

    def test_leading_list_marker_strip(self):
        text = f"-1. A {EM} a\n**2. B** {EM} b\n- 3. C {EM} c"

        assert _parse_plan(text) == [(3, "C", "c")]
        assert _parse_plan(f"* 5. E {EM} e") == [(5, "E", "e")]

    def test_skips_indented_sublists_and_non_entry_lines(self):
        text = (
            "Here is the plan:\n\n"
            "1. **M1 - A**: a\n"
            "   1. nested: no\n"
            "\t2. tabbed: no\n"
            "  - 3. marked: no\n"
            "continuation text\n"
            "\nThat is all.\n"
        )

        assert _parse_plan(text) == [(1, "M1 - A", "a")]

    def test_entry_without_separator(self):
        assert _parse_plan("1. Standalone Title") == [(1, "Standalone Title", "")]

    def test_bare_hyphen_is_not_a_separator(self):
        assert _parse_plan("1. M1 - Title") == [(1, "M1 - Title", "")]


# Plan generation


async def test_prompt_assembly_three_sections_in_order(agent):
    await agent._generate_plan(_state(directive="BUILD THE THING"))

    system, human_content = agent._llm.generate.await_args.args
    assert system == PERSONA_TEXT
    assert human_content == (
        "# Directive Content\n\n"
        "BUILD THE THING\n\n"
        "# Supplementary Context\n\n"
        "For this planning step ONLY, output a brief numbered list. "
        "Do NOT generate full milestone specifications.\n\n"
        "# Output Instructions\n\n"
        "List each milestone as: N. **MN - Title**: Brief description of scope."
    )


async def test_generate_plan_returns_the_result_text_unchanged(agent):
    assert await agent._generate_plan(_state(directive="d")) == "  1. **M1 - A**: a\n"


async def test_logs_planning_mode_at_info(agent, caplog):
    message = "Generating milestone plan in planning mode."
    logged_before_call = []

    async def generate(system, prompt):
        logged_before_call.append(message in caplog.messages)
        return LLMResult(text="", finish_reason="STOP", output_tokens=0, reasoning_tokens=0)

    agent._llm.generate = generate
    with caplog.at_level(logging.INFO, logger=engineering.logger.name):
        await agent._generate_plan(_state(directive="d"))

    assert (engineering.logger.name, logging.INFO, message) in caplog.record_tuples
    assert logged_before_call == [True]


# Milestone prompt rendering

# This file's own copies of the prompt literals, so a drift in the module is caught.
PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)
PROMPT_CONTRACT = (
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
    "- Acceptance-criteria lists (\N{SECTION SIGN}7.1): carry the contract's acceptance "
    "criteria; do NOT rewrite them into new per-milestone criteria.\n"
    "- Numbered case-ladders: render every path; do NOT merge branches whose outcomes "
    "coincide.\n"
    '- Test-coverage enumerations: an N-case "Tests must cover" list reaches the '
    "milestone as N cases; do NOT compress it to a sentence.\n"
    "- Tables and file inventories: a markdown TABLE is an enumeration; reproduce EVERY "
    "ROW, even when only VERIFYING the listed items.\n"
)
ARITY_SURFACES = [
    (
        "Acceptance-criteria lists (\N{SECTION SIGN}7.1)",
        "do NOT rewrite them into new per-milestone criteria",
    ),
    ("Numbered case-ladders", "do NOT merge branches whose outcomes coincide"),
    ("Test-coverage enumerations", "do NOT compress it to a sentence"),
    (
        "Tables and file inventories",
        "reproduce EVERY ROW, even when only VERIFYING the listed items",
    ),
]
# Tags are spelled as two literals so that tag stripping never rewrites these fixtures.
TAG = "@" "produces:"


def _plan_section(content: str) -> str:
    start = content.index("# Directive Content\n\n") + len("# Directive Content\n\n")
    return content[start : content.index("\n\n# Supplementary Context")]


def test_prompt_contract_equals_the_literal():
    assert engineering._PROMPT_CONTRACT == PROMPT_CONTRACT
    assert engineering._PRECEDENCE_RULE == PRECEDENCE_RULE


@pytest.mark.parametrize("surface, second_half", ARITY_SURFACES)
def test_prompt_contract_arity_surface_carries_its_prohibition(surface, second_half):
    lines = [
        line
        for line in engineering._PROMPT_CONTRACT.split("\n")
        if line.startswith("- ") and surface in line
    ]

    assert len(lines) == 1
    assert second_half in lines[0]


def test_rendered_prompt_carries_the_four_blocks_and_their_bodies(agent):
    _, content = agent._render_milestone_prompt(1, "T", "D", "PLAN")

    for header in (
        "VERBATIM FIDELITY",
        "AMENDMENT-BLOCK PRESERVATION",
        "BINARY PROHIBITION SURFACES",
        "ENUMERATION-ARITY PRESERVATION",
    ):
        assert f"## {header} (CRITICAL)" in content
    for body in ("exception class names", "amendment provenance", "rejected alternative"):
        assert body in content
    for surface, second_half in ARITY_SURFACES:
        assert surface in content
        assert second_half in content
    assert content.endswith(engineering._PROMPT_CONTRACT)


def test_rendered_prompt_with_excerpt_is_the_assembled_literal(agent):
    system, content = agent._render_milestone_prompt(3, "T", "D", "PLAN", "EXCERPT")

    assert system is agent._persona
    assert system == PERSONA_TEXT
    assert content == (
        "# Directive Content\n\n"
        "PLAN\n\n"
        "# Supplementary Context\n\n"
        "Milestone Number: 3\n"
        "Milestone Title: T\n"
        "Milestone Description: D\n"
        "\n## Contract\n\n"
        "In-scope Contract Excerpt \N{EM DASH} the authoritative source for every "
        "prescription below:\n\n"
        "```markdown\n"
        "EXCERPT\n"
        "```\n\n"
        f"{PRECEDENCE_RULE}\n"
        "\n"
        "# Output Instructions\n\n"
        "Generate the complete technical specification for Milestone 3 (T).\n\n"
        f"{PROMPT_CONTRACT}"
    )


def test_rendered_prompt_without_excerpt_is_the_assembled_literal(agent):
    system, content = agent._render_milestone_prompt(3, "T", "D", "PLAN", "")

    assert system == PERSONA_TEXT
    assert content == (
        "# Directive Content\n\n"
        "PLAN\n\n"
        "# Supplementary Context\n\n"
        "Milestone Number: 3\n"
        "Milestone Title: T\n"
        "Milestone Description: D\n"
        "\n"
        "# Output Instructions\n\n"
        "Generate the complete technical specification for Milestone 3 (T).\n\n"
        f"{PROMPT_CONTRACT}"
    )
    assert agent._render_milestone_prompt(3, "T", "D", "PLAN") == (system, content)


def test_render_is_pure(agent):
    failure = AssertionError("I/O is not allowed")
    with patch.object(Path, "read_text", side_effect=failure), patch.object(
        Path, "write_text", side_effect=failure
    ), patch("builtins.open", side_effect=failure):
        result = agent._render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")

    assert isinstance(result, tuple) and len(result) == 2
    agent._llm.generate.assert_not_called()


def test_plan_header_stays_single_in_the_plan_section(agent):
    header = "## VERBATIM FIDELITY (CRITICAL)"

    _, content = agent._render_milestone_prompt(1, "T", "D", f"{header}\nbody")

    assert content[: content.index("# Supplementary Context")].count(header) == 1


def test_render_strips_tags_from_plan_and_excerpt_and_keeps_incidents(agent):
    plan = (
        f"Keep the plan guard. {TAG} SD-01/plan.guard (`@incident: cde-1-1`)\n"
        f"Plan rule two (`{TAG} SD-01/two`) holds.\n"
    )
    excerpt = (
        f"Raise on a missing file. `{TAG} SD-02/raise` `@incident: cde-2-2`\n"
        f"- (`@incident: cde-3-3`) Excerpt rule three. {TAG} SD-02/three\n"
    )

    _, content = agent._render_milestone_prompt(1, "T", "D", plan, excerpt)

    assert "@" "produces" not in content
    assert "Keep the plan guard. (`@incident: cde-1-1`)\n" in content
    assert "Plan rule two holds.\n" in content
    assert "Raise on a missing file. `@incident: cde-2-2`\n" in content
    assert "- (`@incident: cde-3-3`) Excerpt rule three.\n" in content


def test_render_strips_a_wrapped_tag(agent):
    wrapped = f"Annotated prescription. {TAG} \n   SD-03/wrapped.id\nAfter.\n"

    _, content = agent._render_milestone_prompt(1, "T", "D", wrapped, wrapped)

    assert "@" "produces" not in content
    assert "SD-03/wrapped.id" not in content
    assert content.count("Annotated prescription.\n\nAfter.\n") == 2


@pytest.mark.parametrize(
    "mention",
    [
        f"The syntax is `{TAG}`\nfollowed by prose.\n",
        f"A hard break after `{TAG}`  \nfollowed by prose.\n",
        f"- `{TAG}`\nfollowed by prose.\n",
    ],
)
def test_strip_keeps_a_syntax_mention(mention):
    assert engineering._strip_produces_tags(mention) == mention


def test_untagged_lines_come_back_byte_for_byte(agent):
    untagged = (
        "```python\n"
        "def f():   \n"
        "        return 1   \n"
        "\t\tx = 2\t\n"
        "```\n"
        "Windows line\r\n"
        "- \n"
        "end  "
    )
    plan = f"Tagged prose. {TAG} SD-04/x\n{untagged}"

    _, content = agent._render_milestone_prompt(1, "T", "D", plan)

    assert _plan_section(content) == f"Tagged prose.\n{untagged}"


def test_strip_returns_untagged_text_unchanged():
    text = "trailing   \n\n- \n`@incident: x`\t\n"

    assert engineering._strip_produces_tags(text) == text


def test_single_line_tag_pattern():
    assert engineering._PRODUCES_TAG_RE.pattern == (
        "`?@" r"produces:\s*[^\s`]+`?[ \t]?"
    )
    assert engineering._PRODUCES_TAG_RE.sub("", f"x {TAG} SD-03/x[1] y") == "x y"


@pytest.mark.parametrize(
    "text, expected",
    [
        (f"a guard ({TAG} SD-01/x). A default\n", "a guard. A default\n"),
        (f"call ({TAG} A/b {TAG} C/d), then\n", "call, then\n"),
        (f"x ({TAG} A/b and more)\n", "x (and more)\n"),
        (f"f() (see 4) {TAG} A/b\n", "f() (see 4)\n"),
        (f"keep\n   ({TAG} A/b)\nend\n", "keep\nend\n"),
    ],
)
def test_strip_parenthesized_tags(text, expected):
    assert engineering._strip_produces_tags(text) == expected


def test_strip_drops_emptied_list_items():
    text = f"keep\n- {TAG} SD-01/a\n1. {TAG} SD-02/b\nend"

    assert engineering._strip_produces_tags(text) == "keep\nend"


@pytest.mark.parametrize(
    "text, expected",
    [
        (f"text\n{TAG}\nSD-03/x.y\nmore", "text\n\n\nmore"),
        (f"- {TAG}\nSD-03/x.y\nnext\n", "-\n\nnext\n"),
    ],
)
def test_strip_wrapped_tag_spacing(text, expected):
    assert engineering._strip_produces_tags(text) == expected


# Stage 6.5 sidecar derivation and routing

EMBEDDED_BODY = "1. **M1 - Embedded**: from the directive"
EMBEDDED_DIRECTIVE = (
    f"# Directive\n\n## Distilled Wisdom\n\n### Golden Path\n{EMBEDDED_BODY}\n"
)
PLAIN_DIRECTIVE = "# Directive\n\nBuild the thing.\n"
# Non-ASCII text, so a read in another encoding changes the value.
CONTRACT_TEXT = "contract \N{EM DASH} text\n"
GOLDEN_TEXT = "golden \N{EM DASH} text\n"
GENERATED_PLAN = "1. **M1 - Generated**: by the model"


class TestDeriveStage65Sidecars:
    @pytest.fixture
    def generate_plan(self, agent):
        with patch.object(
            agent, "_generate_plan", AsyncMock(return_value=GENERATED_PLAN)
        ) as mocked:
            yield mocked

    @staticmethod
    def _directive_state(directive_path, directive=PLAIN_DIRECTIVE):
        return {
            "directive": directive,
            "metadata": {"directive_path": str(directive_path)},
        }

    @staticmethod
    def _write(path, text):
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    async def _derive_logged(agent, state, caplog):
        with caplog.at_level(logging.INFO, logger=engineering.logger.name):
            return await agent._derive_stage65_sidecars(state)

    @staticmethod
    def _stage_lines(caplog):
        return [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Stage 6.5")
        ]

    def test_is_a_coroutine_method(self):
        assert inspect.iscoroutinefunction(LSEAgent._derive_stage65_sidecars)

    async def test_missing_metadata_key_raises_value_error(self, agent, generate_plan):
        with pytest.raises(ValueError, match="empty name"):
            await agent._derive_stage65_sidecars({"directive": "content"})

        generate_plan.assert_not_called()

    @pytest.mark.parametrize("metadata", [{"directive_path": ""}, {}])
    async def test_an_absent_directive_path_raises_before_any_tier(
        self, agent, generate_plan, metadata
    ):
        state = {"directive": EMBEDDED_DIRECTIVE, "metadata": metadata}

        with patch.object(Path, "exists") as exists, patch.object(
            Path, "read_text"
        ) as read_text, patch.object(engineering, "_extract_golden_path") as extract:
            with pytest.raises(ValueError, match="empty name"):
                await agent._derive_stage65_sidecars(state)

        exists.assert_not_called()
        read_text.assert_not_called()
        extract.assert_not_called()
        generate_plan.assert_not_called()

    async def test_missing_directive_raises_key_error(self, agent):
        with pytest.raises(KeyError, match="directive"):
            await agent._derive_stage65_sidecars(
                {"metadata": {"directive_path": "/path/to/directive.md"}}
            )

    async def test_missing_directive_is_read_before_the_path(self, agent):
        with pytest.raises(KeyError, match="directive"):
            await agent._derive_stage65_sidecars({})

    @pytest.mark.parametrize("directive", [PLAIN_DIRECTIVE, EMBEDDED_DIRECTIVE])
    @pytest.mark.parametrize("stray_suffixes", [(), (".frozen.md", ".contract.md")])
    async def test_sd_class_without_golden_sidecar_fails_loud(
        self, agent, generate_plan, tmp_path, directive, stray_suffixes
    ):
        path = self._write(tmp_path / "SD_03a_Test.md", directive)
        for suffix in stray_suffixes:
            self._write(tmp_path / f"SD_03a_Test{suffix}", "stray")

        with pytest.raises(RuntimeError) as excinfo:
            await agent._derive_stage65_sidecars(self._directive_state(path, directive))

        assert "SD_03a_Test.golden.md" in str(excinfo.value)
        assert "Framework Architect close packet" in str(excinfo.value)
        generate_plan.assert_not_called()

    async def test_sd_class_with_golden_sidecar_routes_on_it(
        self, agent, generate_plan, tmp_path
    ):
        self._write(tmp_path / "SD_03a_Test.golden.md", GOLDEN_TEXT)
        state = self._directive_state(tmp_path / "SD_03a_Test.md")

        result = await agent._derive_stage65_sidecars(state)

        assert result == ("", GOLDEN_TEXT, GOLDEN_TEXT)
        generate_plan.assert_not_called()

    @pytest.mark.parametrize(
        "name", ["SD-DOCS.md", "CUSTOM_DIRECTIVE.md", "SD_DOCS.md", "OLD_SD_03.md"]
    )
    async def test_non_sd_class_falls_through_to_tier_5(
        self, agent, generate_plan, tmp_path, name
    ):
        state = self._directive_state(tmp_path / name)

        result = await agent._derive_stage65_sidecars(state)

        assert result == ("", "", GENERATED_PLAN)
        generate_plan.assert_awaited_once_with(state)

    async def test_tier_3_log_lines_and_contract(
        self, agent, generate_plan, tmp_path, caplog
    ):
        path = tmp_path / "spec.md"
        contract_path = self._write(tmp_path / "spec.contract.md", CONTRACT_TEXT)
        golden_path_file = self._write(tmp_path / "spec.golden.md", GOLDEN_TEXT)

        result = await self._derive_logged(agent, self._directive_state(path), caplog)

        assert result == (CONTRACT_TEXT, GOLDEN_TEXT, GOLDEN_TEXT)
        assert self._stage_lines(caplog) == [
            f"Stage 6.5: loaded contract sidecar {contract_path}.",
            f"Stage 6.5 Tier 3: routing on golden path sidecar {golden_path_file}.",
        ]
        assert {record.levelno for record in caplog.records} == {logging.INFO}
        generate_plan.assert_not_called()

    async def test_tier_3_wins_over_an_embedded_golden_path(
        self, agent, generate_plan, tmp_path
    ):
        self._write(tmp_path / "spec.golden.md", GOLDEN_TEXT)
        state = self._directive_state(tmp_path / "spec.md", EMBEDDED_DIRECTIVE)

        result = await agent._derive_stage65_sidecars(state)

        assert result == ("", GOLDEN_TEXT, GOLDEN_TEXT)
        generate_plan.assert_not_called()

    async def test_tier_4_log_line_without_a_contract(
        self, agent, generate_plan, tmp_path, caplog
    ):
        state = self._directive_state(tmp_path / "spec.md", EMBEDDED_DIRECTIVE)

        result = await self._derive_logged(agent, state, caplog)

        assert result == ("", "", EMBEDDED_BODY)
        assert self._stage_lines(caplog) == [
            "Stage 6.5 Tier 4: routing on the embedded Golden Path in spec.md."
        ]
        generate_plan.assert_not_called()

    async def test_tier_4_keeps_the_contract(self, agent, generate_plan, tmp_path):
        self._write(tmp_path / "spec.contract.md", CONTRACT_TEXT)
        state = self._directive_state(tmp_path / "spec.md", EMBEDDED_DIRECTIVE)

        result = await agent._derive_stage65_sidecars(state)

        assert result == (CONTRACT_TEXT, "", EMBEDDED_BODY)
        generate_plan.assert_not_called()
        agent._llm.generate.assert_not_called()

    async def test_tier_5_log_line_without_a_contract(
        self, agent, generate_plan, tmp_path, caplog
    ):
        state = self._directive_state(tmp_path / "spec.md")

        result = await self._derive_logged(agent, state, caplog)

        assert result == ("", "", GENERATED_PLAN)
        assert self._stage_lines(caplog) == [
            "Stage 6.5 Tier 5: no golden path for spec.md; generating a plan."
        ]
        generate_plan.assert_awaited_once_with(state)

    async def test_tier_5_keeps_the_contract(self, agent, tmp_path):
        self._write(tmp_path / "spec.contract.md", CONTRACT_TEXT)
        state = self._directive_state(tmp_path / "spec.md")

        result = await agent._derive_stage65_sidecars(state)

        assert result == (CONTRACT_TEXT, "", "  1. **M1 - A**: a\n")
        agent._llm.generate.assert_awaited_once()

    async def test_sidecar_reads_are_utf_8(self, agent, tmp_path):
        self._write(tmp_path / "spec.contract.md", CONTRACT_TEXT)
        self._write(tmp_path / "spec.golden.md", GOLDEN_TEXT)
        state = self._directive_state(tmp_path / "spec.md")

        with patch.object(
            Path, "read_text", autospec=True, side_effect=Path.read_text
        ) as read_text:
            await agent._derive_stage65_sidecars(state)

        assert [(call.args, call.kwargs) for call in read_text.call_args_list] == [
            ((tmp_path / "spec.contract.md",), {"encoding": "utf-8"}),
            ((tmp_path / "spec.golden.md",), {"encoding": "utf-8"}),
        ]

    async def test_directive_content_is_consumed_without_filesystem_access(
        self, agent, generate_plan, tmp_path
    ):
        path = self._write(tmp_path / "spec.md", PLAIN_DIRECTIVE)
        state = self._directive_state(path, EMBEDDED_DIRECTIVE)

        with patch.object(engineering, "Path", wraps=Path) as path_class, patch.object(
            Path, "read_text"
        ) as read_text, patch("builtins.open") as opened:
            result = await agent._derive_stage65_sidecars(state)

        assert result == ("", "", EMBEDDED_BODY)
        path_class.assert_called_once_with(str(path))
        read_text.assert_not_called()
        opened.assert_not_called()

    async def test_directive_string_naming_a_file_is_still_content(
        self, agent, generate_plan, tmp_path
    ):
        other = self._write(tmp_path / "other.md", EMBEDDED_DIRECTIVE)
        metadata_path = tmp_path / "spec.md"
        state = self._directive_state(metadata_path, str(other))

        with patch.object(engineering, "Path", wraps=Path) as path_class, patch.object(
            Path, "read_text"
        ) as read_text, patch("builtins.open") as opened:
            result = await agent._derive_stage65_sidecars(state)

        assert result == ("", "", GENERATED_PLAN)
        path_class.assert_called_once_with(str(metadata_path))
        read_text.assert_not_called()
        opened.assert_not_called()

    async def test_the_metadata_file_is_not_read_for_the_directive(
        self, agent, generate_plan, tmp_path
    ):
        path = self._write(tmp_path / "spec.md", PLAIN_DIRECTIVE)
        state = self._directive_state(path, EMBEDDED_DIRECTIVE)

        result = await agent._derive_stage65_sidecars(state)

        assert result == ("", "", EMBEDDED_BODY)
        generate_plan.assert_not_called()
        agent._llm.generate.assert_not_called()


# Stage 6.5 code masking

FENCE = "```"
S = "\N{SECTION SIGN}"
SHIPPED_GOLDEN = (
    Path(__file__).resolve().parents[3]
    / "blueprints"
    / "fixtures"
    / "SD_90_Gate_Golden.golden.md"
)


class TestMaskCode:
    def test_fence_lines_are_blanked_too(self):
        text = f"## 1 A\n{FENCE}\n## 2 B\n{FENCE}\n"

        assert engineering._mask_code(text) == "## 1 A\n   \n      \n   \n"

    def test_unterminated_fence_masks_to_the_end(self):
        text = f"## 1 A\n{FENCE}\n## 2 B\n"

        assert engineering._mask_code(text) == "## 1 A\n   \n      \n"

    def test_indented_fence_with_info_string_toggles(self):
        text = f"a\n  {FENCE}`python\nb\n  {FENCE}\nc"

        assert engineering._mask_code(text) == f"a\n{' ' * 12}\n \n     \nc"

    def test_tildes_are_not_a_fence(self):
        text = "~~~\nkept\n~~~\n"

        assert engineering._mask_code(text) == text

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("a `bc` d", "a      d"),
            ("a ``bc`` d", "a        d"),
            ("`x` y `z`", "    y    "),
            ("lone ` tick\nkeep `me`", "lone ` tick\nkeep     "),
            ("open `\nkeep\n` close", "open `\nkeep\n` close"),
        ],
    )
    def test_inline_spans_are_blanked_within_a_line(self, text, expected):
        assert engineering._mask_code(text) == expected

    def test_length_and_line_breaks_are_preserved(self):
        text = f"a `b`\r\n{FENCE}\r\nc\r\n{FENCE}\r\nd \N{EM DASH} e"

        masked = engineering._mask_code(text)

        assert len(masked) == len(text)
        assert masked == "a    \r\n   \r\n \r\n   \r\nd \N{EM DASH} e"

    def test_empty_text(self):
        assert engineering._mask_code("") == ""


# Stage 6.5 scoping and partition

FALLBACK_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one \N{EM DASH} add coverage maps to the golden path to "
    "enable scoping."
)


def _golden(*payloads: str, globals_payload: str = f"{S}1") -> str:
    """Return a golden path with one mapped bullet per payload."""
    bullets = "".join(
        f"{number}. **M{number}** (Covers Contract {payload}).\n"
        for number, payload in enumerate(payloads, start=1)
    )
    return f"**Global sections:** {globals_payload}\n\n{bullets}"


class TestComputeScopeMap:
    @pytest.fixture
    def compute(self, agent, caplog):
        def run(golden, plan_entries=(), contract="contract"):
            with caplog.at_level(logging.DEBUG, logger=engineering.logger.name):
                return agent._compute_scope_map(list(plan_entries), contract, golden)

        return run

    @staticmethod
    def _logged(caplog):
        return [(record.levelno, record.getMessage()) for record in caplog.records]

    # Activation predicate

    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(
        self, compute, caplog, contract
    ):
        caplog.clear()

        assert compute(_golden(f"{S}2"), contract=contract) == {}
        assert self._logged(caplog) == []

    def test_empty_contract_never_demands_the_globals_header(self, compute):
        golden = f"1. A (Covers Contract {S}2)"

        assert compute(golden, contract="") == {}

    def test_no_coverage_maps_falls_back_with_verbatim_warning(self, compute, caplog):
        assert compute("1. **M1**: no marker here\n") == {}

        assert self._logged(caplog) == [(logging.WARNING, FALLBACK_WARNING)]
        assert caplog.records[0].name == engineering.logger.name

    def test_maps_without_a_globals_header_raise(self, compute):
        with pytest.raises(RuntimeError) as excinfo:
            compute(f"1. A (Covers Contract {S}2)")

        assert str(excinfo.value) == (
            "No '**Global sections:**' header found in golden path."
        )

    def test_a_marker_without_a_payload_is_not_a_map(self, compute, caplog):
        assert compute("1. A (Covers Contract )") == {}

        assert self._logged(caplog) == [(logging.WARNING, FALLBACK_WARNING)]

    def test_a_marker_without_section_ids_yields_globals_only(self, compute):
        assert compute(_golden("see note")) == {1: ["1"]}

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(
        self, compute
    ):
        golden = f"**Global sections:** {S}1\n1. A (Covers Contract {S}2 +\n   {S}3)\n"

        assert engineering._COVERAGE_MAP_RE.search(golden) is not None
        assert compute(golden) == {}

    # Scope lists

    def test_per_milestone_scope_sets_are_isolated(self, compute):
        golden = _golden(f"{S}4.1 + {S}4.2", f"{S}5.1", globals_payload=f"{S}1")

        assert compute(golden) == {1: ["1", "4.1", "4.2"], 2: ["1", "5.1"]}

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(
        self, compute
    ):
        golden = _golden(
            f"{S}9, {S}2, {S}3, {S}9", globals_payload=f"{S}3 + {S}1 + {S}3"
        )

        assert compute(golden) == {1: ["3", "1", "9", "2"]}

    def test_globals_plus_separator_leads_every_list(self, compute):
        golden = _golden(f"{S}7", f"{S}8", globals_payload=f"{S}1 + {S}2")

        assert compute(golden) == {1: ["1", "2", "7"], 2: ["1", "2", "8"]}

    def test_coverage_map_plus_and_comma_separators(self, compute):
        golden = _golden(f"{S}4.8.1 + {S}4.8.2, {S}4.10")

        assert compute(golden) == {1: ["1", "4.8.1", "4.8.2", "4.10"]}

    def test_plus_joining_a_plain_id_and_a_range(self, compute):
        golden = _golden(f"{S}4.6 + {S}4.7.1-4.7.3")

        assert compute(golden) == {1: ["1", "4.6", "4.7.1", "4.7.2", "4.7.3"]}

    def test_ranged_globals_lead_every_list(self, compute):
        golden = _golden(f"{S}7", f"{S}8", globals_payload=f"{S}1-{S}3 + {S}6")

        assert compute(golden) == {
            1: ["1", "2", "3", "6", "7"],
            2: ["1", "2", "3", "6", "8"],
        }

    # Ranges

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (f"{S}1-{S}3", ["1", "2", "3"]),
            (f"{S}4{EN}6", ["4", "5", "6"]),
            (f"{S}4.7.1-3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{S}4.7.1-4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{S}4.7.1{EN}4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{S}4.7.1{EM}4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{S}4.9-{S}4.11", ["4.9", "4.10", "4.11"]),
        ],
    )
    def test_range_expansion(self, compute, payload, expected):
        golden = _golden(payload, globals_payload=f"{S}99")

        assert compute(golden) == {1: ["99", *expected]}

    def test_en_dash_separator(self, compute):
        golden = _golden(f"{S}4{EN}6", globals_payload=f"{S}5")

        assert compute(golden) == {1: ["5", "4", "6"]}

    def test_em_dash_separator(self, compute):
        golden = _golden(f"{S}4.7.1{EM}4.7.3")

        assert compute(golden) == {1: ["1", "4.7.1", "4.7.2", "4.7.3"]}

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (f"{S}4.7-{S}5.2", ["4.7", "5.2"]),
            (f"{S}4-5.2", ["4", "5.2"]),
            (f"{S}4.7.3-4.7.1", ["4.7.3", "4.7.1"]),
            (f"{S}4.3.1-4.4", ["4.3.1", "4.4"]),
            (f"{S}4.1-4.x", ["4.1", "4.x"]),
            (f"{S}4.1-4.2-4.3", ["4.1", "4.2", "4.3"]),
            (f"{S}4-", ["4"]),
            (f"{S}2 {EM} always in scope", ["2", "always in scope"]),
            (f"see note {EM} later", ["see note", "later"]),
            (f"{S}4.1 re-run", ["4.1 re", "run"]),
        ],
    )
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(
        self, compute, payload, expected
    ):
        golden = _golden(payload, globals_payload=f"{S}99")

        assert compute(golden) == {1: ["99", *expected]}

    def test_a_bare_section_sign_end_is_kept_as_an_empty_token(self, compute):
        assert compute(_golden(f"{S}4.1{EN}{S}")) == {1: ["1", "4.1", ""]}

    # Line-by-line parsing

    def test_indented_numbered_lines_are_continuations(self, compute):
        golden = (
            f"**Global sections:** {S}1\n"
            "1. **M1**\n"
            f"   continuation (Covers Contract {S}4.1)\n"
            f"   2. indented (Covers Contract {S}4.2)\n"
        )

        assert compute(golden) == {1: ["1", "4.1", "4.2"]}

    def test_only_bullet_lines_change_the_owner(self, compute):
        golden = (
            f"**Global sections:** {S}1\n(Covers Contract {S}9)\n1. First\n"
            f"   continued (Covers Contract {S}2)\n## Heading\n"
            f"   more (Covers Contract {S}3)\n2. No marker here\n"
            f"3. Third (Covers Contract {S}4)\n"
        )

        assert compute(golden) == {1: ["1", "2", "3"], 3: ["1", "4"]}

    def test_only_the_first_globals_header_is_read(self, compute):
        golden = (
            f"**Global sections:** {S}1\n**Global sections:** {S}9\n"
            f"1. B (Covers Contract {S}2)"
        )

        assert compute(golden) == {1: ["1", "2"]}

    def test_shipped_golden_fixture(self, compute):
        golden = SHIPPED_GOLDEN.read_text(encoding="utf-8")

        assert compute(golden) == {1: ["1", "2", "4.1"], 2: ["1", "2", "4.2"]}

    # Code is masked before anything is read

    def test_a_bullet_quoted_in_backticks_adds_nothing(self, compute):
        golden = (
            f"**Global sections:** {S}1\n"
            f"1. A (Covers Contract {S}4.3) quotes "
            f"`   2. indented (Covers Contract {S}4.2)`\n"
        )

        assert compute(golden) == {1: ["1", "4.3"]}

    def test_a_map_only_in_backticks_is_no_map(self, compute, caplog):
        golden = f"1. A `(Covers Contract {S}4.2)`\n"

        assert compute(golden) == {}
        assert self._logged(caplog) == [(logging.WARNING, FALLBACK_WARNING)]

    def test_a_fenced_block_opens_no_bullet(self, compute):
        golden = (
            f"**Global sections:** {S}1\n1. A\n{FENCE}\n"
            f"2. example (Covers Contract {S}4.2)\n{FENCE}\n"
            f"   after (Covers Contract {S}4.5)\n"
        )

        assert compute(golden) == {1: ["1", "4.5"]}

    def test_a_fenced_globals_line_is_not_the_header(self, compute):
        golden = (
            f"{FENCE}\n**Global sections:** {S}9\n{FENCE}\n"
            f"**Global sections:** {S}1\n1. A (Covers Contract {S}2)\n"
        )

        assert compute(golden) == {1: ["1", "2"]}

    def test_an_unpaired_backtick_does_not_reach_the_next_line(self, compute):
        golden = (
            f"**Global sections:** {S}1\n"
            f"1. A ` (Covers Contract {S}2)\n"
            f"2. B `code` (Covers Contract {S}3)\n"
        )

        assert compute(golden) == {1: ["1", "2"], 2: ["1", "3"]}

    # plan_entries and logging

    @pytest.mark.parametrize(
        "plan_entries",
        [None, [7, (1, "a", "b")], [("x", "a", "b"), (), [1]]],
    )
    def test_plan_entries_are_read_tolerantly(self, agent, plan_entries):
        golden = _golden(f"{S}2", f"{S}3")

        assert agent._compute_scope_map(plan_entries, "contract", golden) == {
            1: ["1", "2"],
            2: ["1", "3"],
        }

    def test_logs_uncovered_plan_ordinals_in_plan_order(self, compute, caplog):
        plan = [(9, "i", ""), (1, "a", ""), (4, "d", "")]

        result = compute(_golden(f"{S}2", f"{S}3"), plan_entries=plan)

        assert list(result) == [1, 2]
        assert (
            logging.DEBUG,
            "Stage 6.5: plan entries [9, 4] carry no coverage map and are generated "
            "from plan context alone.",
        ) in self._logged(caplog)

    def test_a_fully_covered_plan_logs_no_uncovered_line(self, compute, caplog):
        compute(_golden(f"{S}2", f"{S}3"), plan_entries=[(1, "a", ""), (2, "b", "")])

        assert not [m for m in caplog.messages if "carry no coverage map" in m]

    def test_logs_scope_map_summary(self, compute, caplog):
        golden = (
            f"**Global sections:** {S}1-{S}3\n"
            f"1. A (Covers Contract {S}4)\n2. B (Covers Contract {S}5)\n3. C\n"
        )

        compute(golden)

        assert self._logged(caplog) == [
            (
                logging.INFO,
                "Stage 6.5: computed a scope map for 2 milestone(s) over 3 global "
                "section(s).",
            )
        ]


EIGHT_HEADINGS = (
    "## 1 One\none-marker\n"
    "## 2 Two\ntwo-marker\n"
    "## 3 Three\nc\n"
    "### 3.1 D\nd\n"
    "### 3.2 E\ne\n"
    "#### 3.2.1 F\nf\n"
    "## 4 G\ng\n"
    "## 5 H\nh\n"
)


class TestSliceToExcerpts:
    @pytest.fixture
    def slice_(self, agent, caplog):
        caplog.set_level(logging.INFO, logger=engineering.__name__)
        return agent._slice_to_excerpts

    @staticmethod
    def _logged(caplog):
        return [
            (record.levelno, record.getMessage())
            for record in caplog.records
            if record.name == engineering.__name__
        ]

    # Heading grammar

    def test_contract_heading_regex_is_the_literal_with_multiline(self):
        regex = engineering._CONTRACT_HEADING_RE

        assert regex.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
        assert regex.flags & re.MULTILINE

    @pytest.mark.parametrize("hashes", ["##", "###", "####"])
    def test_levels_two_to_four_are_headings(self, slice_, hashes):
        contract = f"lead\n{hashes} 1 A\na\n"

        assert slice_({1: ["1"]}, contract) == {1: f"{hashes} 1 A\na"}

    @pytest.mark.parametrize("hashes", ["#", "#####"])
    def test_other_levels_are_not_headings(self, slice_, hashes):
        with pytest.raises(RuntimeError):
            slice_({1: ["1"]}, f"lead\n{hashes} 1 A\na\n")

    def test_an_unnumbered_heading_is_not_a_span_boundary(self, slice_):
        contract = "## 1 A\na\n## Appendix\nb\n### Notes\nc\n## 2 B\nd\n"

        assert slice_({1: ["1"]}, contract) == {
            1: "## 1 A\na\n## Appendix\nb\n### Notes\nc"
        }

    # Code is masked before headings are found

    def test_a_fenced_heading_is_not_a_heading(self, slice_, caplog):
        contract = (
            f"## 1 A\n`## 9 inline`\n{FENCE}\n## 2 fenced\n{FENCE}\ntail\n## 3 C\nc\n"
        )

        assert slice_({1: ["1"]}, contract) == {
            1: f"## 1 A\n`## 9 inline`\n{FENCE}\n## 2 fenced\n{FENCE}\ntail"
        }
        assert caplog.messages[-1].endswith("from a 2-heading contract.")
        for token in ("2", "9"):
            with pytest.raises(RuntimeError):
                slice_({1: [token]}, contract)

    def test_a_section_quoted_only_in_code_is_not_needed(self, slice_):
        contract = f"{FENCE}\n## 4.2 quoted\n{FENCE}\n### 4.3 Real\nr\n"

        assert slice_({1: ["4.3"]}, contract) == {1: "### 4.3 Real\nr"}

    # Spans, ancestors and assembly

    def test_ancestor_intro_included_without_unlisted_siblings(self, slice_):
        contract = (
            "## 4 Design\nfour intro\n"
            "### 4.1 Uncle\nuncle body\n"
            "### 4.3 Stage\nstage intro\n"
            "#### 4.3.1 Great uncle\nother body\n"
            "#### 4.3.4 Slicing\nslicing intro\n### Notes\nnotes body\n"
            "#### 4.3.4.1 Masking\nmasking body\n"
            "#### 4.3.4.2 Excerpts\nleaf body\n"
            "#### 4.3.4.3 Later\nlater body\n"
            "## 5 Gate\ngate body\n"
        )

        assert slice_({1: [f"{S}4.3.4.2"]}, contract) == {
            1: (
                "## 4 Design\nfour intro\n\n"
                "### 4.3 Stage\nstage intro\n\n"
                "#### 4.3.4 Slicing\nslicing intro\n### Notes\nnotes body\n\n"
                "#### 4.3.4.2 Excerpts\nleaf body"
            )
        }

    def test_an_ancestor_without_a_heading_contributes_nothing(self, slice_):
        contract = "## 1 A\na\n#### 4.3.4.2 L\nl\n"

        assert slice_({1: ["4.3.4.2"]}, contract) == {1: "#### 4.3.4.2 L\nl"}

    def test_a_same_level_child_ends_a_span(self, slice_):
        contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"

        assert slice_({1: ["4.3.4"]}, contract) == {1: "#### 4.3.4 A\na"}

    def test_a_chunk_loses_only_the_newlines_at_its_ends(self, slice_):
        contract = "## 1 A\n    indented line\n\n\n## 2 B\nb\n"

        assert slice_({1: ["1"]}, contract) == {1: "## 1 A\n    indented line"}

    def test_overlapping_spans_merge_to_the_larger_end(self, slice_):
        contract = (
            "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n"
            "#### 4.3.4.2 L\nl\n## 7 G\ng\n"
        )

        assert slice_({1: ["4.3", "4.3.4.2"]}, contract) == {
            1: (
                "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n#### 4.3.4.1 M\nm\n"
                "#### 4.3.4.2 L\nl"
            )
        }

    def test_abutting_spans_merge_and_document_order_wins(self, slice_):
        contract = "## 1 A\na\n## 2 B\nb\n"

        assert slice_({1: ["2", "1", "2"]}, contract) == {1: "## 1 A\na\n## 2 B\nb"}

    def test_duplicate_heading_ids_keep_both_runs(self, slice_):
        contract = "## 1 First\na\n## 2 B\nb\n## 1 Second\nc\n"

        assert slice_({1: ["1"]}, contract) == {
            1: "## 1 First\na\n\n## 1 Second\nc"
        }

    def test_per_milestone_excerpts_are_isolated(self, slice_):
        excerpts = slice_({1: ["1"], 2: ["2"]}, EIGHT_HEADINGS)

        assert "one-marker" in excerpts[1] and "two-marker" not in excerpts[1]
        assert "two-marker" in excerpts[2] and "one-marker" not in excerpts[2]

    # Fail-loud and empty inputs

    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", S]])
    def test_an_unresolvable_token_raises(self, slice_, tokens):
        contract = "## 1 A\na\n## 4.9 B\nb\n"

        with pytest.raises(RuntimeError):
            slice_({1: ["1"], 2: tokens}, contract)

    def test_an_empty_token_list_maps_to_empty_even_without_headings(self, slice_):
        assert slice_({1: []}, "no headings here\n") == {1: ""}

    def test_no_coverage_maps_yield_no_excerpt(self, agent, slice_):
        scope_map = agent._compute_scope_map(
            [(1, "a", "")], EIGHT_HEADINGS, "1. **M1**: no maps\n"
        )

        excerpts = slice_(scope_map, EIGHT_HEADINGS)

        assert excerpts == {}
        assert excerpts.get(1, "") == ""

    # Logging

    def test_an_empty_scope_map_still_logs_the_slice_count(self, slice_, caplog):
        assert slice_({}, EIGHT_HEADINGS) == {}
        assert self._logged(caplog) == [
            (
                logging.INFO,
                "Stage 6.5: sliced 0 scoped contract excerpt(s) from a 8-heading "
                "contract.",
            )
        ]

    def test_logs_slice_summary(self, slice_, caplog):
        slice_({1: ["1"], 2: ["2"], 3: []}, EIGHT_HEADINGS)

        assert self._logged(caplog) == [
            (
                logging.INFO,
                "Stage 6.5: sliced 3 scoped contract excerpt(s) from a 8-heading "
                "contract.",
            )
        ]


class TestLSEAgent_finalize_plan:
    DIRECTIVE = "path/to/SD_03a_Planning_Engine.md"
    PLAN = "1. **M1 - A**: a\n2. **M2 - B**: b\n"
    LOG_FORMAT = (
        "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s."
    )

    @staticmethod
    def _milestones(project):
        return project / ".ai" / "milestones"

    def _seed(self, project, *names):
        directory = self._milestones(project)
        directory.mkdir(parents=True, exist_ok=True)
        for name in names:
            (directory / name).write_text("seed", encoding="utf-8")
        return directory

    def _finalize(self, agent, project, entries=None, plan_text=PLAN):
        if entries is None:
            entries = [(1, "A", "a"), (2, "B", "b")]
        return agent._finalize_plan(entries, plan_text, project, self.DIRECTIVE)

    def test_signature_is_synchronous(self):
        signature = inspect.signature(LSEAgent._finalize_plan)

        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)
        assert list(signature.parameters) == [
            "self",
            "plan_entries",
            "plan_text",
            "project_context",
            "directive_path",
        ]
        assert signature.return_annotation is int

    @pytest.mark.parametrize("as_type", [str, Path])
    def test_returns_a_bare_int_for_a_new_project(self, agent, tmp_path, as_type):
        result = agent._finalize_plan(
            [(7, "A", "a")], self.PLAN, as_type(tmp_path), as_type(self.DIRECTIVE)
        )

        assert type(result) is int
        assert result == 1

    # Empty-plan guard

    def test_empty_plan_raises_and_creates_no_directory(self, agent, tmp_path):
        plan_text = "h" * 500 + "TAIL"

        with pytest.raises(RuntimeError) as excinfo:
            self._finalize(agent, tmp_path, entries=[], plan_text=plan_text)

        assert str(excinfo.value) == (
            "Milestone plan parsing produced zero entries. Plan text may not match "
            "expected format. Raw plan text: " + "h" * 500
        )
        assert not (tmp_path / ".ai").exists()

    # Scan and renumbering

    def test_a_directory_named_like_a_milestone_still_moves_the_window(
        self, agent, tmp_path
    ):
        (self._seed(tmp_path) / "MILESTONE_7.md").mkdir()

        assert self._finalize(agent, tmp_path) == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(
        self, agent, tmp_path
    ):
        link = self._seed(tmp_path) / "MILESTONE_7.md"
        link.symlink_to(tmp_path / "missing")
        assert link.is_symlink() and not link.exists()

        assert self._finalize(agent, tmp_path) == 8

    def test_near_miss_milestone_filenames_ignored(self, agent, tmp_path):
        self._seed(
            tmp_path,
            "MILESTONE_1.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
        )

        assert self._finalize(agent, tmp_path) == 2

    @pytest.mark.parametrize(
        "names, expected",
        [
            (["MILESTONE_42.md"], 43),
            (["MILESTONE_1.md", "MILESTONE_12.md"], 13),
        ],
    )
    def test_whole_digit_run_matched(self, agent, tmp_path, names, expected):
        self._seed(tmp_path, *names)

        assert engineering._MILESTONE_FILE_RE.match("MILESTONE_42.md").group(1) == "42"
        assert self._finalize(agent, tmp_path) == expected

    def test_real_milestone_beside_near_miss(self, agent, tmp_path):
        self._seed(tmp_path, "MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3.md")

        assert self._finalize(agent, tmp_path) == 4

    def test_decoy_directories_ignored(self, agent, tmp_path):
        self._seed(tmp_path)
        (tmp_path / "milestones").mkdir()
        (tmp_path / ".ai" / "MILESTONE_9.md").write_text("decoy", encoding="utf-8")
        (tmp_path / "milestones" / "MILESTONE_9.md").write_text(
            "decoy", encoding="utf-8"
        )

        assert self._finalize(agent, tmp_path) == 1

    def test_preexisting_plan_file_ignored(self, agent, tmp_path):
        self._seed(
            tmp_path,
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
            "MILESTONE_PLAN_9.md",
        )

        assert self._finalize(agent, tmp_path) == 1

    def test_defensive_renumbering_gap_handling(self, agent, tmp_path):
        self._seed(tmp_path, "MILESTONE_1.md", "MILESTONE_2.md", "MILESTONE_4.md")

        assert self._finalize(agent, tmp_path) == 5

    # In-place mutation

    def test_entries_are_renumbered_in_place_as_tuples(self, agent, tmp_path):
        self._seed(tmp_path, "MILESTONE_4.md")
        entries = [(10, "Title A", "Scope A"), [11, "Title B", "Scope B"]]
        original = entries

        assert self._finalize(agent, tmp_path, entries=entries) == 5

        assert entries is original
        assert entries == [(5, "Title A", "Scope A"), (6, "Title B", "Scope B")]
        assert all(type(entry) is tuple for entry in entries)

    # Plan file

    def test_plan_file_holds_the_original_plan_text(self, agent, tmp_path):
        directory = self._seed(tmp_path, "MILESTONE_4.md")
        plan_text = "10. **M10 - A**: \N{EM DASH} a\n\n11. **M11 - B**: b"

        self._finalize(agent, tmp_path, plan_text=plan_text)

        plan_file = directory / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        assert plan_file.read_bytes() == plan_text.encode("utf-8")

    def test_replanning_overwrites_the_plan_file(self, agent, tmp_path):
        self._finalize(agent, tmp_path, plan_text="first plan, the longer one\n")
        self._finalize(agent, tmp_path, plan_text="second\n")

        directory = self._milestones(tmp_path)
        assert [path.name for path in directory.iterdir()] == [
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        ]
        assert next(directory.iterdir()).read_text(encoding="utf-8") == "second\n"

    # Logging and LLM use

    def test_logs_one_info_line(self, agent, tmp_path, caplog):
        self._seed(tmp_path, "MILESTONE_4.md")
        plan_file = (
            self._milestones(tmp_path) / "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
        )

        with caplog.at_level(logging.INFO, logger=engineering.__name__):
            self._finalize(agent, tmp_path)

        records = [r for r in caplog.records if r.name == engineering.__name__]
        assert [(r.levelno, r.msg, r.args) for r in records] == [
            (logging.INFO, self.LOG_FORMAT, (2, 5, plan_file))
        ]

    def test_makes_no_llm_call(self, agent, tmp_path):
        with patch.object(agent._llm, "generate") as generate:
            self._finalize(agent, tmp_path)

        assert generate.call_count == 0


# Reliable generation

REMEDY = "re-roll; if it truncates again the section is over-capacity and must be split"
VALID_BODY = "# T\n\nAcceptance Criteria\nVerification.\n"
DISCONNECT = "Server disconnected without sending a response."


def _result(text=VALID_BODY, finish_reason="STOP", out=10, reasoning=4):
    return LLMResult(
        text=text,
        finish_reason=finish_reason,
        output_tokens=out,
        reasoning_tokens=reasoning,
    )


def _budget_message(number, reason, out, reasoning, content):
    return (
        f"Milestone {number} generation exhausted the output budget "
        f"(finish_reason={reason}): {out} output tokens = {reasoning} reasoning + "
        f"{content} content, against max_output_tokens=65536"
    )


def _incomplete_message(number, problems):
    return (
        f"Milestone {number} generation is structurally incomplete ({problems}). "
        f"Remedy: {REMEDY}."
    )


def _warnings(caplog):
    return [
        r
        for r in caplog.records
        if r.name == engineering.__name__ and r.levelno == logging.WARNING
    ]


class TestGenerateWithRetry:
    PROMPT = ("system text", "human text")

    @pytest.fixture
    def generate(self, agent):
        agent._llm.generate = AsyncMock(return_value=_result())
        return agent._llm.generate

    def test_no_retry_error_is_a_module_level_runtime_error(self):
        assert engineering._NoRetryError.__qualname__ == "_NoRetryError"
        assert engineering._NoRetryError.__module__ == engineering.__name__
        assert issubclass(engineering._NoRetryError, RuntimeError)

    def test_constants(self):
        assert engineering._MILESTONE_GEN_ATTEMPTS == 3
        assert engineering._MILESTONE_TRUNCATION_REMEDY == REMEDY
        assert engineering._COMPLETE_LINE_ENDINGS == (
            ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|"
        )

    async def test_returns_stripped_content_and_passes_the_prompt_pair(
        self, agent, generate
    ):
        generate.return_value = _result(text=f"```markdown\n{VALID_BODY}```")

        content = await agent._generate_with_retry(self.PROMPT, 3)

        assert content == VALID_BODY.strip()
        generate.assert_awaited_once_with("system text", "human text")

    @pytest.mark.parametrize("reason", ["MAX_TOKENS", "LENGTH", "max_tokens"])
    async def test_output_ceiling_is_not_retried(self, agent, generate, reason):
        generate.return_value = _result(finish_reason=reason, out=100, reasoning=70)

        with pytest.raises(engineering._NoRetryError) as excinfo:
            await agent._generate_with_retry(self.PROMPT, 14)

        assert str(excinfo.value) == _budget_message(14, reason.upper(), 100, 70, 30)
        assert generate.call_count == 1

    async def test_output_budget_precedes_the_structural_check(self, agent, generate):
        generate.return_value = _result(text="cut off", finish_reason="MAX_TOKENS")

        with pytest.raises(engineering._NoRetryError):
            await agent._generate_with_retry(self.PROMPT, 14)

        assert generate.call_count == 1

    async def test_strip_failure_is_retried_before_the_budget_guard(
        self, agent, generate, monkeypatch
    ):
        real_strip = engineering.strip_markdown_fences

        def strip(text):
            if text == "unstrippable":
                raise ValueError("bad fence")
            return real_strip(text)

        monkeypatch.setattr(engineering, "strip_markdown_fences", strip)
        generate.side_effect = [
            _result(text="unstrippable", finish_reason="MAX_TOKENS"),
            _result(),
        ]

        assert await agent._generate_with_retry(self.PROMPT, 3) == VALID_BODY
        assert generate.call_count == 2

    async def test_stop_flake_recovers_on_the_third_attempt(self, agent, generate):
        generate.side_effect = [
            _result(text="cut off"),
            _result(text="cut off"),
            _result(),
        ]

        assert await agent._generate_with_retry(self.PROMPT, 3) == VALID_BODY
        assert generate.call_count == 3

    async def test_terminal_failure_and_warning_arithmetic(
        self, agent, generate, caplog
    ):
        generate.return_value = _result(text="cut off")
        problems = (
            "no 'Acceptance Criteria' section; no 'Verification' section; "
            "last line ends mid-line: 'cut off'; "
            "entire body is a single line (a container repr?)"
        )
        last_error = _incomplete_message(7, problems)

        with pytest.raises(RuntimeError) as excinfo:
            await agent._generate_with_retry(self.PROMPT, 7)

        assert type(excinfo.value) is RuntimeError
        assert str(excinfo.value) == (
            f"Milestone 7 generation failed on all 3 attempts. Last error: {last_error}"
        )
        assert REMEDY in str(excinfo.value)
        assert generate.call_count == 3
        records = _warnings(caplog)
        assert [r.msg for r in records] == [
            "Milestone %d generation attempt %d of %d failed: %s"
        ] * 3
        assert [r.args[:3] for r in records] == [(7, 1, 3), (7, 2, 3), (7, 3, 3)]
        assert "attempt 1 of 3 failed:" in caplog.text

    async def test_general_runtime_error_is_preserved(self, agent, generate, caplog):
        generate.side_effect = RuntimeError("boom")

        with pytest.raises(RuntimeError) as excinfo:
            await agent._generate_with_retry(self.PROMPT, 7)

        assert str(excinfo.value) == (
            "Milestone 7 generation failed on all 3 attempts. Last error: boom"
        )
        assert "attempt 1 of 3 failed:" in caplog.text

    @pytest.mark.parametrize(
        "error",
        [
            httpx.RemoteProtocolError(DISCONNECT),
            httpx.ReadTimeout("read timed out"),
            httpx.ConnectError("connect failed"),
            ConnectionError("reset"),
            TimeoutError("slow"),
        ],
        ids=lambda error: type(error).__name__,
    )
    async def test_transport_error_then_success(
        self, agent, generate, caplog, error
    ):
        generate.side_effect = [error, _result()]

        assert await agent._generate_with_retry(self.PROMPT, 3) == VALID_BODY
        assert generate.call_count == 2
        assert len(_warnings(caplog)) == 1

    async def test_terminal_transport_error(self, agent, generate, caplog):
        generate.side_effect = httpx.RemoteProtocolError(DISCONNECT)

        with pytest.raises(RuntimeError) as excinfo:
            await agent._generate_with_retry(self.PROMPT, 3)

        assert str(excinfo.value).endswith(f"Last error: {DISCONNECT}")
        assert generate.call_count == 3
        assert len(_warnings(caplog)) == 3

    async def test_unexpected_error_propagates_at_once(self, agent, generate, caplog):
        generate.side_effect = KeyError("nope")

        with pytest.raises(KeyError):
            await agent._generate_with_retry(self.PROMPT, 3)

        assert generate.call_count == 1
        assert _warnings(caplog) == []

    async def test_transport_error_does_not_reopen_the_ceiling(self, agent, generate):
        generate.side_effect = [
            httpx.ConnectError("connect failed"),
            _result(finish_reason="MAX_TOKENS"),
        ]

        with pytest.raises(engineering._NoRetryError):
            await agent._generate_with_retry(self.PROMPT, 3)

        assert generate.call_count == 2

    async def test_leaves_the_working_directory_empty(
        self, agent, generate, tmp_path, monkeypatch
    ):
        workdir = tmp_path / "empty"
        workdir.mkdir()
        monkeypatch.chdir(workdir)

        assert await agent._generate_with_retry(self.PROMPT, 3) == VALID_BODY
        assert list(workdir.iterdir()) == []


class TestRaiseIfOutputBudgetExhausted:
    def test_no_finish_reason_returns_none(self, agent):
        result = _result(finish_reason=None, out=1, reasoning=0)

        assert agent._raise_if_output_budget_exhausted(12, result) is None

    def test_stop_returns_none(self, agent):
        assert agent._raise_if_output_budget_exhausted(12, _result()) is None

    def test_zero_usage(self, agent):
        result = _result(finish_reason="MAX_TOKENS", out=0, reasoning=0)

        with pytest.raises(engineering._NoRetryError) as excinfo:
            agent._raise_if_output_budget_exhausted(12, result)

        assert "0 output tokens = 0 reasoning + 0 content" in str(excinfo.value)
        assert str(excinfo.value) == _budget_message(12, "MAX_TOKENS", 0, 0, 0)


class TestRaiseIfMilestoneIncomplete:
    def _message(self, agent, content, number=4):
        with pytest.raises(RuntimeError) as excinfo:
            agent._raise_if_milestone_incomplete(number, content)
        return str(excinfo.value)

    def test_single_missing_section(self, agent):
        message = self._message(agent, "# T\nAcceptance Criteria\nDone.\n", 14)

        assert message == _incomplete_message(14, "no 'Verification' section")

    def test_all_problems_in_order(self, agent):
        assert self._message(agent, "cut off") == (
            "Milestone 4 generation is structurally incomplete (no 'Acceptance "
            "Criteria' section; no 'Verification' section; last line ends mid-line: "
            "'cut off'; entire body is a single line (a container repr?)). Remedy: "
            "re-roll; if it truncates again the section is over-capacity and must be "
            "split."
        )

    def test_section_checks_are_exact_case(self, agent):
        message = self._message(agent, "# T\nacceptance criteria\nverification.\n")

        assert message == _incomplete_message(
            4, "no 'Acceptance Criteria' section; no 'Verification' section"
        )

    def test_two_line_minimal_body_passes(self, agent):
        content = "Acceptance Criteria\nVerification.\n"

        assert agent._raise_if_milestone_incomplete(4, content) is None

    def test_single_complete_line_is_rejected(self, agent):
        message = self._message(agent, "['Acceptance Criteria', 'Verification']")

        assert message == _incomplete_message(
            4, "entire body is a single line (a container repr?)"
        )

    @pytest.mark.parametrize("content", ["", "  \n\t\n"])
    def test_empty_content(self, agent, content):
        assert self._message(agent, content) == _incomplete_message(
            4,
            "no 'Acceptance Criteria' section; no 'Verification' section; "
            "last line ends mid-line: ''",
        )

    def test_long_tail_is_cut_to_sixty_characters(self, agent):
        tail = "x" * 70 + " and then"

        message = self._message(
            agent, f"Acceptance Criteria\nVerification\n{tail}  \n\n"
        )

        assert f"last line ends mid-line: {tail[-60:]!r}" in message

    def test_table_row_without_a_closing_bar_fails(self, agent):
        body = "Acceptance Criteria\nVerification\n| a.py | engi"

        assert "last line ends mid-line" in self._message(agent, body)

    def test_closed_table_row_passes(self, agent):
        body = "Acceptance Criteria\nVerification\n| a.py | engine |  \n"

        assert agent._raise_if_milestone_incomplete(4, body) is None


# Run-level warning sweeps and the carried text

TAG = "@" + "produces:"
CONTRACT_FROM = "*From the contract: "
HEADING = "## Carried from the directive"
UNREADABLE = "Could not read "
FENCE = "`" * 3


def _window(root, *bodies, start=1):
    """Write ``bodies`` as consecutive milestone files; ``None`` skips one."""
    milestones = root / ".ai" / "milestones"
    milestones.mkdir(parents=True, exist_ok=True)
    paths = []
    for offset, body in enumerate(bodies):
        path = milestones / f"MILESTONE_{start + offset}.md"
        if body is not None:
            path.write_text(body, encoding="utf-8")
        paths.append(path)
    return paths


def _broken_window(root, third, start=1):
    """A four-file window: bad UTF-8, a directory, ``third``, then nothing."""
    paths = _window(root, None, None, third, None, start=start)
    paths[0].write_bytes(b"\xff\xfe\xff")
    paths[1].mkdir()
    return paths


def _with_carried(synthesized, carried):
    return f"{synthesized}\n\n{HEADING}\n\n{carried}\n"


def _engine_warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == engineering.__name__
    ]


def test_run_milestone_paths_projects_the_unresolved_window(agent):
    paths = agent._run_milestone_paths([1, 2], 7, "relative/root")

    assert paths == [
        Path("relative/root/.ai/milestones/MILESTONE_7.md"),
        Path("relative/root/.ai/milestones/MILESTONE_8.md"),
    ]


def test_read_for_sweep_drops_the_carried_section_and_the_twin_keeps_it(tmp_path):
    path = tmp_path / "m.md"
    path.write_text(_with_carried("body", "own text"), encoding="utf-8")

    assert engineering._read_for_sweep(path) == "body\n"
    assert engineering._read_whole_for_sweep(path) == _with_carried("body", "own text")


@pytest.mark.parametrize(
    "read", [engineering._read_for_sweep, engineering._read_whole_for_sweep]
)
def test_guarded_reads_warn_and_return_none(read, tmp_path, caplog):
    directory = tmp_path / "d.md"
    directory.mkdir()

    assert read(directory) is None

    assert _engine_warnings(caplog)[0].startswith(
        f"Could not read {directory} for the warning sweep: "
    )


# Strip survival

LITERAL = 're.compile(r"`?' + TAG + '")'
LITERAL_WARNING = (
    "The @produces strip alters a regex literal before the planner sees it (write it "
    "as two adjacent literals): "
)
SPAN_WARNING = (
    "The @produces strip alters a code span before the planner sees it (keep the tag "
    "outside the span, or split the marker into two adjacent literals): "
)


def test_strip_casualties_names_a_regex_literal_the_strip_would_cut():
    literal = 're.compile(r"`?' + TAG + r'\s*x")'

    assert engineering._strip_casualties(f"X = {literal}\n") == [literal.removesuffix(")")]


def test_a_real_tag_after_a_literal_is_not_a_casualty():
    text = f'X = re.compile(r"abc")  `{TAG} core/thing`\n'

    assert engineering._strip_casualties(text) == []
    assert engineering._strip_casualties('X = re.compile(r"abc")') == []


def test_the_split_literal_compiles_to_the_parents_pattern():
    source = Path(engineering.__file__).read_text(encoding="utf-8")

    assert engineering._PRODUCES_TAG_RE.pattern == (
        "`?" + TAG + r"\s*[^\s`]+`?[ \t]?"
    )
    assert engineering._strip_casualties(source) == []


def test_each_strip_casualty_is_warned_once(agent, caplog):
    text = f"A = {LITERAL}\nB = {LITERAL}\n"

    agent._warn_strip_casualties(text, text)

    assert _engine_warnings(caplog) == [LITERAL_WARNING + 're.compile(r"`?' + TAG + '"']


def test_a_longer_span_around_a_tag_is_a_casualty_and_declarations_are_not():
    casualty = f"  See ``the `{TAG} a/b` tag`` here.  "
    text = (
        f"{casualty}\n"
        f"- At the end `{TAG} a/b`\n"
        f"- In parentheses (`{TAG} a/b`) here\n"
    )

    assert engineering._span_casualties(text) == [casualty.strip()]


def test_a_span_of_words_beside_a_tag_is_a_casualty_and_named_once():
    one = f"Use `emit {TAG} a/b` now."
    two = f"Both `x {TAG} a` and `y {TAG} b`."

    assert engineering._span_casualties(f"{one}\n{two}") == [one, two]


def test_a_bare_marker_and_an_unmarked_line_are_not_casualties():
    text = f"The `{TAG}` marker.\nPlain `code span` line.\n"

    assert engineering._span_casualties(text) == []
    assert engineering._span_casualties("Plain `code` only.") == []


def test_a_casualty_line_in_both_texts_is_warned_once(agent, caplog):
    line = f"Use `emit {TAG} a/b` now."

    agent._warn_strip_casualties(line, line)

    assert _engine_warnings(caplog) == [SPAN_WARNING + line]


def test_literal_casualties_are_warned_before_span_casualties(agent, caplog):
    span_line = f"Use `emit {TAG} a/b` now."
    literal_line = f"A = {LITERAL}"

    agent._warn_strip_casualties(f"{span_line}\n{literal_line}\n", "")

    assert _engine_warnings(caplog) == [
        LITERAL_WARNING + 're.compile(r"`?' + TAG + '"',
        SPAN_WARNING + span_line,
    ]


# Absence and placeholder detectors

ABSENCE_WARNING = (
    "Milestone {} prescribes an absence without the inspection-only marker (a test "
    "may assert a later method is absent): {}"
)
PIN_WARNING = (
    "Milestone {} pins a placeholder body to NotImplementedError (the milestone that "
    "fills it in will break the test): {}"
)
SCOPED_WARNING = (
    "Milestone {} verifies a scoped absence (test it behaviourally; a source grep "
    "breaks when a later milestone uses the name for another purpose): {}"
)


@pytest.mark.parametrize(
    "line",
    [
        "- The class contains no `execute()` stubs or declarations.",
        "- `engineering.py` does not declare `_finalize_plan`.",
        "- No `_helper` method or stub is declared in this class.",
        "- The module does not contain any placeholder stubs.",
    ],
)
def test_absence_prescriptions_are_flagged(line):
    assert engineering._scan_absence_prescriptions(line) == [line]


@pytest.mark.parametrize(
    "text",
    [
        "- Contains no `execute` stubs (inspection-only).",
        "- Does not declare `x`; no test asserts absence.",
        "- Do NOT write a test that asserts these methods are absent: no stubs "
        "are declared.",
        "- Do not log the password.",
        "- MUST NOT declare `_x`.\nVerified by inspection-only.",
    ],
)
def test_guarded_or_ordinary_prohibitions_are_not_flagged(text):
    assert engineering._scan_absence_prescriptions(text) == []


def test_an_absence_verified_by_review_inspection_is_guarded():
    text = "- Contains no `execute` stubs, verified by review inspection."

    assert engineering._scan_absence_prescriptions(text) == []


def test_no_stub_clause_flags_the_first_line_only_without_a_guard():
    first, second = "Do NOT declare `_a`.", "MUST NOT stub `execute()`."

    assert engineering._scan_absence_prescriptions(f"{first}\n{second}") == [first]
    guarded = f"{first}\n{second}\nx is inspection-only"
    assert engineering._scan_absence_prescriptions(guarded) == []


def test_the_no_stub_line_is_appended_after_the_criterion_hits():
    criterion = "It does not define `thing`."
    clause = "Do NOT declare `_later`."

    text = f"{criterion}\n{clause}"

    assert engineering._scan_absence_prescriptions(text) == [criterion, clause]


def test_the_no_stub_clause_matches_a_whole_backticked_name_only():
    hit = "Do NOT declare `_finalize_plan`."

    assert engineering._scan_absence_prescriptions(hit) == [hit]
    for miss in (
        "Do NOT declare `execute_command_in_container`.",
        "Do NOT declare `_finalize_plan(self, plan_entries)`.",
    ):
        assert engineering._scan_absence_prescriptions(miss) == []


@pytest.mark.parametrize(
    "line",
    [
        "Test asserts `execute` raises NotImplementedError.",
        "Use pytest.raises(NotImplementedError) on the seam.",
    ],
)
def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged(line):
    assert engineering._scan_placeholder_pins(line) == [line]


def test_prescribing_a_placeholder_is_not_a_pin():
    text = "Declare `execute` with the body `raise NotImplementedError`."

    assert engineering._scan_placeholder_pins(text) == []


def test_the_permanent_no_placeholder_scan_is_not_a_pin():
    text = "Assert no function body is a placeholder of NotImplementedError."

    assert engineering._scan_placeholder_pins(text) == []


def test_citing_the_placeholder_scan_test_by_name_is_not_a_pin():
    text = (
        "`test_no_placeholder_function_bodies` asserts none raises "
        "NotImplementedError."
    )

    assert engineering._scan_placeholder_pins(text) == []


def test_a_scoped_absence_phrased_as_a_verification_is_flagged():
    line = "Verify no `os.environ` read for routing."

    assert engineering._scan_scoped_absences(line) == [line]


def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged():
    text = (
        "Verify no `x` read for routing, behaviourally.\n"
        "Verify no `y` use for output with a decoy value."
    )

    assert engineering._scan_scoped_absences(text) == []


def test_absence_sweep_warns_in_order_with_full_messages(agent, tmp_path, caplog):
    scoped = "Verify no `x` read for routing."
    absence = "It does not define `thing`."
    pin = "A test asserts NotImplementedError."
    carried = "It does not define `carried_only`."
    _window(
        tmp_path,
        _with_carried(f"{scoped}\n{absence}\n{pin}", carried),
        start=4,
    )

    agent._warn_absence_prescriptions([1], 4, str(tmp_path))

    assert _engine_warnings(caplog) == [
        PIN_WARNING.format(4, pin),
        ABSENCE_WARNING.format(4, absence),
        SCOPED_WARNING.format(4, scoped),
    ]


def test_absence_sweep_skips_what_it_cannot_read(agent, tmp_path, caplog):
    line = "It does not define `thing`."
    paths = _broken_window(tmp_path, line)
    before = paths[2].read_bytes()

    agent._warn_absence_prescriptions([1, 2, 3, 4], 1, str(tmp_path))

    messages = _engine_warnings(caplog)
    assert [m.startswith(UNREADABLE) for m in messages] == [True, True, False]
    assert messages[2] == ABSENCE_WARNING.format(3, line)
    assert paths[2].read_bytes() == before


# Carried text: parsing

SECT = "\N{SECTION SIGN}"
RANGE = "\N{EN DASH}"


def test_synthesized_part_cuts_at_the_heading_line():
    assert engineering._synthesized_part(_with_carried("a", "b")) == "a\n"
    assert engineering._synthesized_part(f"see {HEADING}") == f"see {HEADING}"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1. One\n   continues\n", {1: "1. One\n   continues"}),
        ("1. One\n  2. nested\n", {1: "1. One\n  2. nested"}),
        ("1. One\n**[G]** g\n", {1: "1. One"}),
        ("1. One\n## H\nafter\n2. Two\nflush\n", {1: "1. One", 2: "2. Two\nflush"}),
        ("", {}),
    ],
)
def test_golden_bullets(text, expected):
    assert engineering._golden_bullets(text) == expected


def test_contract_section_ends_at_a_numbered_heading_of_its_level():
    text = "## 4 A\nx\n## Notes\ny\n## 5 B\nz\n"

    assert engineering._contract_section(text, "4") == "x\n## Notes\ny\n"
    assert engineering._contract_section(text, "6") is None
    assert engineering._contract_section("## 4 A\n### 4.1 B\nq\n", "4") == (
        "### 4.1 B\nq\n"
    )


def test_contract_group_label_followed_by_a_hyphen_does_not_match():
    text = "- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n"

    group = engineering._contract_group(text, "Executor")

    assert group[:2] == ["- **Executor** two.", "  1. b"]


def test_contract_group_ends_at_the_first_unindented_line():
    text = (
        "Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\n"
        "Unindented paragraph\n- **Other** x\n"
    )

    assert engineering._contract_group(text, "Executor") == [
        "- **Executor** lead line",
        "  (1) alpha",
        "  (2) beta",
    ]


@pytest.mark.parametrize(
    "spec, expected",
    [
        (f"3, 1{RANGE}3", ([3, 1, 2, 3], False)),
        (f"(2){RANGE}(3)", ([2, 3], True)),
        ("4", ([4], False)),
    ],
)
def test_parse_carry_items(spec, expected):
    assert engineering._parse_carry_items(spec) == expected


@pytest.mark.parametrize(
    "spec, message",
    [
        ("one", "'one' is not an item number or range"),
        ("1-2-3", "'1-2-3' is not an item number or range"),
        ("3-1", "'3-1' runs backwards"),
        ("(1), 2", "it mixes (n) and n items"),
    ],
)
def test_parse_carry_items_errors(spec, message):
    with pytest.raises(ValueError) as excinfo:
        engineering._parse_carry_items(spec)

    assert str(excinfo.value) == message


def test_carry_items_takes_only_the_shallowest_markers():
    block = "lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n"

    assert engineering._carry_items(block, True) == (
        ["lead", "  (1) deep one"],
        {2: "(2) shallow two", 3: "(3) shallow three"},
        set(),
    )


def test_carry_item_text_is_right_stripped_and_the_first_number_wins():
    contract = "## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"

    assert engineering._resolve_carry_ref(f"{SECT}4.3 (1)", contract) == (
        f"{CONTRACT_FROM}{SECT}4.3 (1)*\n\n(1) alpha\n    more",
        [(1, 2, False)],
    )


def test_an_item_line_count_includes_blank_lines():
    contract = (
        "## 7.1 S\n- **Executor** lead\n  1. one\n  2. two\n     a. sub\n\n"
        "     b. sub\n"
    )

    _, items = engineering._resolve_carry_ref(f"{SECT}7.1 [Executor] 2", contract)

    assert items == [(2, 4, False)]


def test_missing_items_are_listed_by_number():
    contract = "## 7.1 S\n1. a\n2. b\n3. c\n"

    with pytest.raises(ValueError) as excinfo:
        engineering._resolve_carry_ref(f"{SECT}7.1 3, 8, 9, 8", contract)

    assert str(excinfo.value) == "no item 8, 9 there"


@pytest.mark.parametrize(
    "ref, message",
    [
        ("7.1 1", f"it is not of the form {SECT}<section> [<group>] <items>"),
        (f"{SECT}9 1", f"the contract has no {SECT}9"),
        (f"{SECT}7.1 [Nope] 1", "0 groups led by [Nope], not one"),
    ],
)
def test_resolve_carry_ref_errors(ref, message):
    with pytest.raises(ValueError) as excinfo:
        engineering._resolve_carry_ref(ref, "## 7.1 S\n1. a\n")

    assert str(excinfo.value) == message


def test_lazy_items_are_reported():
    contract = (
        "## 4.3 S\n(1) a\n(2) b\nunindented\n(3) c\n\nA paragraph.\n"
    )
    golden = f"1. One\n   *Carry:* {SECT}4.3 (1){RANGE}(3)\n"

    ((_, _, items),) = engineering._carry_resolutions(golden, contract)[1]

    assert items == [(1, 1, False), (2, 1, True), (3, 1, False)]


def test_bullets_that_route_nothing_resolve_to_an_empty_list():
    assert engineering._carry_resolutions("1. One\n2. Two\n", "") == {1: [], 2: []}


CARRY_CONTRACT = (
    "## 4 Top\n"
    "### 4.3 Second\n"
    "Section intro.\n\n"
    "(1) not wanted\n"
    "(2) second\n"
    "    continued\n"
    "(3) third\n"
    "Trailing paragraph.\n"
    "## 7 Acceptance\n"
    "### 7.1 Criteria\n"
    "- **Executor** criteria:\n"
    "  1. one\n"
    "  2. two\n"
    "     a. sub a\n\n"
    "     b. sub b\n"
    "  3. three\n"
    "  4. four\n"
    "- **Planner** other:\n"
    "  1. not this\n"
)


def test_carry_appendix_is_byte_for_byte():
    bullet = (
        f"1. **M1** (amendment #5)\n"
        f"   *Carry:* {SECT}7.1 [Executor] 3, 1{RANGE}3; {SECT}4.3 (2){RANGE}(3)"
    )

    appendix = engineering._carry_appendices(f"{bullet}\n", CARRY_CONTRACT)[1]

    assert appendix == (
        f"1. **M1**\n"
        f"   *Carry:* {SECT}7.1 [Executor] 3, 1{RANGE}3; {SECT}4.3 (2){RANGE}(3)\n\n"
        f"{CONTRACT_FROM}{SECT}7.1 [Executor] 3, 1{RANGE}3*\n\n"
        "- **Executor** criteria:\n\n"
        "  3. three\n"
        "  1. one\n"
        "  2. two\n     a. sub a\n\n     b. sub b\n\n"
        f"{CONTRACT_FROM}{SECT}4.3 (2){RANGE}(3)*\n\n"
        "(2) second\n    continued\n(3) third"
    )


def test_carry_appendix_strips_tags():
    appendix = engineering._carry_appendices(f"1. One `{TAG} a/b`\n", "")[1]

    assert appendix == "1. One"


TIER_CONTRACT = (
    "## 7.1 S\n- **Tier 1 extraction**\n  1. first\n- **Tier 1b extraction**\n"
    "  1. other\n- **Executor** a\n  1. x\n- **Executor** b\n  1. y\n"
)


def test_a_tier_label_copies_its_own_group_only():
    golden = f"1. One\n   *Carry:* {SECT}7.1 [Tier 1] 1\n"

    appendix = engineering._carry_appendices(golden, TIER_CONTRACT)[1]

    assert "Tier 1 extraction" in appendix and "1. first" in appendix
    assert "Tier 1b" not in appendix and "other" not in appendix
    with pytest.raises(ValueError, match="^2 groups led by"):
        engineering._contract_group(TIER_CONTRACT, "Executor")


@pytest.mark.parametrize(
    "ref, reason",
    [
        (f"{SECT}9 1", f"the contract has no {SECT}9"),
        (f"{SECT}7.1 [Nope] 1", "0 groups led by [Nope], not one"),
        (f"{SECT}7.1 [Tier] 1", "2 groups led by [Tier], not one"),
        (f"{SECT}7.1 [Tier 1] 4", "no item 4 there"),
        (f"{SECT}7.1 [Tier 1] (1), 1", "it mixes (n) and n items"),
        (f"{SECT}7.1 [Tier 1] 2-1", "'2-1' runs backwards"),
        (f"{SECT}7.1 [Tier 1] one", "'one' is not an item number or range"),
        ("7.1 1", f"it is not of the form {SECT}<section> [<group>] <items>"),
    ],
)
def test_unresolvable_references_fail_loud(ref, reason):
    golden = f"1. One\n   *Carry:* {ref}\n"

    with pytest.raises(RuntimeError) as excinfo:
        engineering._carry_appendices(golden, TIER_CONTRACT)

    assert str(excinfo.value) == (
        f"Golden bullet 1 carries an unresolvable reference {ref!r}: {reason}."
    )


# Carried text: append


def test_append_carries_writes_the_heading_and_preamble(agent, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    paths = _window(tmp_path, "  body \t\n\n\n", "untouched\n", None)

    count = agent._append_carries(
        {0: "own text", 1: "", 2: "no file"}, [1, 2, 3], 1, str(tmp_path)
    )

    assert count == 1
    assert paths[0].read_text(encoding="utf-8") == (
        f"  body \t\n\n{HEADING}\n\n"
        "The text below is the directive's own, copied verbatim. Where it and the "
        "specification above differ, the text below governs. Each numbered case "
        "below is a test of every clause it states; a line above that names a case "
        "by number points to it and does not restate it.\n\nown text\n"
    )
    assert paths[1].read_text(encoding="utf-8") == "untouched\n"
    assert not paths[2].exists()
    assert (
        "Appended the directive's own text to 1 milestone file(s) under "
        f"'{HEADING}'."
    ) in caplog.messages


def _failing_write(monkeypatch, name, error):
    real = Path.write_text

    def write(self, *args, **kwargs):
        if self.name == name:
            raise error
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)


@pytest.mark.parametrize("error", [OSError("disk"), KeyboardInterrupt()])
def test_append_carries_removes_the_window_on_failure(
    agent, tmp_path, monkeypatch, error
):
    kept, first, second = _window(tmp_path, "keep", "a", "b")
    _failing_write(monkeypatch, second.name, error)

    with pytest.raises(type(error)) as excinfo:
        agent._append_carries({0: "x", 1: "y"}, [1, 2], 2, str(tmp_path))

    assert excinfo.value is error
    assert not first.exists() and not second.exists()
    assert kept.read_text(encoding="utf-8") == "keep"


def test_append_carries_keeps_the_original_error_when_unlink_fails(
    agent, tmp_path, monkeypatch, caplog
):
    first, second, third = _window(tmp_path, "a", "b", "c")
    _failing_write(monkeypatch, third.name, KeyboardInterrupt())
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == first.name:
            raise OSError("busy")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    with pytest.raises(KeyboardInterrupt):
        agent._append_carries({0: "x", 1: "y", 2: "z"}, [1, 2, 3], 1, str(tmp_path))

    assert not second.exists() and not third.exists()
    assert _engine_warnings(caplog) == []


# Carried-citation check

HELD = f"{CONTRACT_FROM}{SECT}4.1 1{RANGE}3*"


def _flagged(synthesized, carried=HELD):
    text = _with_carried(synthesized, carried)
    return [number for number, _ in engineering._false_carried_citations(text)]


def test_citation_1_a_claim_citing_an_unheld_section():
    assert _flagged(f"Intro.\nSee the carried section {SECT}4.1 and {SECT}5.") == [2]
    assert _flagged(f"As carried {SECT}4.1.") == []


def test_citation_2_the_covers_header_holds_nothing():
    carried = f"1. M (Covers Contract {SECT}4.6). See {SECT}4.7."

    assert _flagged(f"As carried {SECT}4.6.", carried) == [1]
    assert _flagged(f"As carried {SECT}4.7.", carried) == []


@pytest.mark.parametrize(
    "carried, flagged",
    [
        (f"{CONTRACT_FROM}{SECT}4.3 [`Tier1`] 1*", []),
        (f"{CONTRACT_FROM}{SECT}4.3 (1)*", []),
        (f"{CONTRACT_FROM}{SECT}4.3 [Tier 2] 1*", [1]),
        (f"A sentence about {SECT}4.3 here.", [1]),
    ],
)
def test_citation_3_groups(carried, flagged):
    assert _flagged(f"see {SECT}4.3 [Tier 1].", carried) == flagged
    assert _flagged(f"see {SECT}4.3 [` Tier 1 `].", carried) == flagged


def test_citation_4_code_is_neither_claim_nor_citation():
    assert _flagged(f"`as carried` and {SECT}9.") == []
    assert _flagged(f"{FENCE}\nAs carried {SECT}9.\n{FENCE}") == []


def test_citation_5_and_11_prescriptive_claims_read_values():
    carried = "Use `alpha` and `beta`."

    assert _flagged("Names as given in the carried section: `gamma`.", carried) == [1]
    assert _flagged("See the carried section for `alpha` and `beta`.", carried) == []
    assert _flagged("The carried section mentions `gamma`.", carried) == []
    assert (
        _flagged("Define the regexes specified in the carried section: `zzz`", carried)
        == [1]
    )
    assert (
        _flagged("`zzz` is named; see the carried section on `alpha`.", carried) == []
    )


def test_citation_6_no_carried_section():
    assert engineering._false_carried_citations(f"As carried {SECT}9.") == []


def test_citation_7_and_8_warning_and_return_map(agent, tmp_path, caplog):
    line = f"  As carried {SECT}9.  "
    _broken_window(tmp_path, _with_carried(f"x\n{line}", HELD), start=6)

    result = agent._warn_false_carried_citations([1, 2, 3, 4], 6, str(tmp_path))

    assert result == {2: [2]}
    messages = _engine_warnings(caplog)
    assert [m.startswith(UNREADABLE) for m in messages] == [True, True, False]
    assert messages[2] == (
        "Milestone 8 cites the carried section for text it does not hold (the coding "
        f"agent never sees it): line 2: {line.strip()}"
    )


@pytest.mark.parametrize(
    "carried, line, flagged",
    [
        (
            f"Mentions {SECT}4.3.1.",
            f"matching the literal in Contract {SECT}4.3.1.",
            [1],
        ),
        (
            f"{CONTRACT_FROM}{SECT}4.3 (1)*",
            f"matching the literal in Contract {SECT}4.3.1.",
            [1],
        ),
        (
            f"Mentions {SECT}4.3.1.",
            f"matching the literal in Contract {SECT}4.3.1, item (1).",
            [1],
        ),
        (
            f"{CONTRACT_FROM}{SECT}4.3 (1)*",
            f"matching the literal in Contract {SECT}4.3.1, item (1).",
            [],
        ),
        ("", f"as specified in Contract {SECT}4.3.1: `x`", []),
        ("", f"per Contract {SECT}4.3.1", []),
    ],
)
def test_citation_12_hand_offs(carried, line, flagged):
    assert _flagged(line, carried) == flagged


@pytest.mark.parametrize(
    "line, flagged",
    [
        ("emit the warning from the log-line register in the carried section", [1]),
        ("logs the exact fallback warning from the carried section", [1]),
        ("the project-name regex in the carried section (`^a$`)", []),
        ("the literal equality test cited in the carried section", []),
        ("Emit the coverage warning from the carried log-line register.", [1]),
        ("Emit the coverage warning from the carried log-line register: `w`", []),
        ("The carried section lists `zzz`", []),
        ("Use the name as given in the carried section: `zzz`", [1]),
        (
            "It logs the exact fallback warning from the carried section and "
            "returns `x`",
            [1],
        ),
        (f"matching the literal in Contract {SECT}4.3.1 and returns `x`", [1]),
        (f"as specified in Contract {SECT}4.3.1: `x`", []),
    ],
)
def test_citation_13_16_17_20_values_by_kind(line, flagged):
    assert _flagged(line) == flagged


@pytest.mark.parametrize(
    "line, flagged",
    [
        (f"Report missing items as prescribed in Contract {SECT}4.1.", [1]),
        (f"as specified in Contract {SECT}4.1 item 2.", []),
        (f"as specified in Contract {SECT}4.1 item 7.", [1]),
        (f"Write all 3 REQUIRED tests defined in Contract {SECT}4.1.", []),
        (f"as specified in Contract {SECT}4.1 for the tests.", [1]),
        (f"The tests are many and various and long, so: from Contract {SECT}4.1.", [1]),
        (f"All required property tests from Contract {SECT}7.1 are implemented.", [1]),
        (
            "verify the properties specified in the carried golden bullet and "
            f"Contract {SECT}4.3.4.1.",
            [1],
        ),
        (f"(From Contract {SECT}7.1 AC #17, #18 and Section 4 constraints)", []),
        (f"Rule (2) (see above) holds from Contract {SECT}7.1 onward.", [1]),
        (f"Run the check from Contract {SECT}4.1 (2) across every command.", []),
        (f"Run the check from Contract {SECT}4.1 (7) across every command.", [1]),
        (f"Literal rendering from Contract {SECT}4.1 [Any group] 3 passes.", []),
        (f"It passes the binding assertion from Contract {SECT}4.1 Test 1.", []),
        (
            "Author tests covering all 30 Integrate core acceptance criteria from "
            f"Contract {SECT}4.1.",
            [],
        ),
    ],
)
def test_citation_14_18_19_numbered_blocks(line, flagged):
    assert _flagged(line) == flagged


def test_citation_14_an_unparsable_item_list_carries_nothing():
    carried = f"{CONTRACT_FROM}{SECT}4.1 one to three*"

    assert _flagged(f"as specified in Contract {SECT}4.1 item 2.", carried) == [1]


@pytest.mark.parametrize("closed", [False, True])
def test_citation_15_unterminated_fence(agent, tmp_path, caplog, closed):
    lines = ["a", f"As carried {SECT}9.", "b", FENCE, FENCE if closed else "c"]
    lines.append(f"As carried {SECT}8.")
    _window(tmp_path, _with_carried("\n".join(lines), HELD), start=3)

    result = agent._warn_false_carried_citations([1], 3, str(tmp_path))

    fence = (
        "Milestone 3 has an unterminated code fence at line 4: the carried-citation "
        "check reads nothing after it"
    )
    assert result == {0: [2, 6] if closed else [2]}
    assert (fence in _engine_warnings(caplog)) is not closed
    assert len(_engine_warnings(caplog)) == 2


def test_citation_15_open_fence_line():
    assert engineering._open_fence_line("a\nb") is None
    assert engineering._open_fence_line("a\n```\nb\n```\nc\n```\nd\n") == 6


@pytest.mark.parametrize(
    "line, flagged",
    [
        ("`f` raises `RuntimeError` with exact wording on missing sections.", [1]),
        ("It fails with the exact message on a bad spec.", [1]),
        ("It fails with the exact message `boom`", []),
        ("Each level returns the exact string.", []),
        ("- It raises `ValueError` with exact wording:\n    `boom`", []),
    ],
)
def test_citation_21_promised_exact_values(line, flagged):
    assert _flagged(line) == flagged


@pytest.mark.parametrize(
    "text, flagged",
    [
        (f"- specified in Contract {SECT}4.3:\n    deeper", []),
        (f"- specified in Contract {SECT}4.3:\n{FENCE}\nv\n{FENCE}", []),
        (f"- specified in Contract {SECT}4.3:\n- next", [1]),
        (f"- specified in Contract {SECT}4.3:", [1]),
        (f"Carried verbatim from Contract {SECT}4.3 and {SECT}5.4:\n\n1. one", []),
        (f"exactly as specified in Contract {SECT}4.3 (fields: `a`", []),
        (
            f"Match the literal in Contract {SECT}4.3. It has four parts:\n    one",
            [1],
        ),
    ],
)
def test_citation_22_values_introduced_below(text, flagged):
    assert _flagged(text) == flagged


def test_citation_9_a_resolved_block_opens_with_prefix_ref_and_star():
    ref = f"{SECT}4.3 (2)"

    block, _ = engineering._resolve_carry_ref(ref, CARRY_CONTRACT)

    assert block.startswith(f"{CONTRACT_FROM}{ref}*")


def test_a_section_sign_in_a_code_span_is_no_citation():
    assert _flagged(f"`{SECT}9.9 [G]` as carried {SECT}4.1") == []


# Negated phrases


def test_negated_phrases_takes_three_words_once_each():
    text = (
        "a NOT the earliest of the three) b\nc NEVER by file order. d (not two) "
        "e (not its earliest prompt)\nNOT The Earliest of x; not the lower case one; "
        "NOTHING here at all\nNOT one two - three four\n"
    )

    assert engineering._negated_phrases(text) == [
        "the earliest of",
        "by file order",
        "its earliest prompt",
    ]


def test_phrase_re_boundaries():
    pattern = engineering._phrase_re("the earliest of")

    assert pattern.search("to The  earliest\tof: x")
    for miss in (
        "x the earliest ofy",
        "x `the earliest of` y",
        "xthe earliest of y",
    ):
        assert not pattern.search(miss)


def test_unnegated_lines():
    text = (
        "runs to the earliest of: a\nNOT the earliest of\n"
        "it is not by design the earliest of\nnot here. Then the earliest of y\n"
        "never mind; the earliest of z\nwithout it, the earliest of w\n"
    )
    pattern = engineering._phrase_re("the earliest of")

    assert engineering._unnegated_lines(text, pattern) == [1, 4, 5]


@pytest.mark.parametrize(
    "synthesized, carried, excerpt, expected",
    [
        (
            "Intro.\nIts interval runs to the earliest of: a, b.",
            "NOT the earliest of the three.",
            "",
            [(2, "the earliest of")],
        ),
        (
            "Its interval ends at the first, NOT the earliest of them.",
            "NOT the earliest of the three.",
            "",
            [],
        ),
        (
            "the earliest of",
            "NOT the earliest of x.\nTake the earliest of a and b.",
            "",
            [],
        ),
        ("the earliest of", "NOT the earliest of x.", "Use the earliest of x.", []),
        (
            "the earliest of",
            "NOT the earliest of x.",
            "NOT the earliest of x.",
            [(1, "the earliest of")],
        ),
        (
            "by file order here\nthe earliest of a",
            "NOT the earliest of x.\nNEVER by file order.",
            "",
            [(1, "by file order"), (2, "the earliest of")],
        ),
    ],
)
def test_unnegated_phrases(synthesized, carried, excerpt, expected):
    text = _with_carried(synthesized, carried)

    assert engineering._unnegated_phrases(text, excerpt) == expected


def test_unnegated_phrases_without_a_carried_section():
    assert engineering._unnegated_phrases("NOT the earliest of x.", "") == []


NEGATED_FILE = _with_carried("x\nthe earliest of a", "NOT the earliest of x.")


def test_negated_sweep_warns_in_full(agent, tmp_path, caplog):
    _window(tmp_path, "clean\n", NEGATED_FILE, start=6)

    assert agent._warn_negated_phrases([1, 2], 6, str(tmp_path), {}) == {1: [2]}

    assert _engine_warnings(caplog) == [
        "Milestone 7 states un-negated a phrase its directive text states only after "
        "NOT, NEVER or (not (check the line keeps the directive's polarity): line 2: "
        "the earliest of"
    ]


def test_negated_sweep_exempts_by_position(agent, tmp_path):
    _window(tmp_path, NEGATED_FILE, NEGATED_FILE)

    result = agent._warn_negated_phrases(
        [1, 2], 1, str(tmp_path), {0: "the earliest of b"}
    )

    assert result == {1: [2]}


def test_negated_sweep_skips_what_it_cannot_read(agent, tmp_path, caplog):
    _broken_window(tmp_path, NEGATED_FILE)

    result = agent._warn_negated_phrases([1, 2, 3, 4], 1, str(tmp_path), {})

    assert result == {2: [2]}
    assert [m.startswith(UNREADABLE) for m in _engine_warnings(caplog)] == [
        True,
        True,
        False,
    ]


# Contradicted signatures


@pytest.mark.parametrize(
    "text, expected",
    [
        ("f(a, (b)) -> T", 8),
        ("f(a`b) -> T", -1),
        ("f(a, b -> T", -1),
        ("f(" + "a" * 598 + ")", 600),
        ("f(" + "a" * 599 + ")", -1),
    ],
)
def test_close_paren(text, expected):
    assert engineering._close_paren(text, 1) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        (") -> Dict[str, Any]: x", "Dict[str, Any]"),
        (")->str | None.", "str | None"),
        (") -> logging.Logger and", "logging.Logger"),
        (") -> Tuple[int, str] | None`", "Tuple[int, str] | None"),
        (") -> str |", "str"),
        (") -> None. Then", "None"),
        (") x", None),
        (") -> `", None),
        (") -> ...", None),
        (") -> list[\nstr]", None),
        (") -> list[str", None),
        (") -> list[`str`]", None),
    ],
)
def test_return_type(text, expected):
    assert engineering._return_type(text, 1) == expected


def test_signatures():
    text = (
        "Call `def f(x) -> int` and\ng(a,\n b) -> str | None, self.h(y) -> T, "
        "obj.m() -> X, k(`v`) -> int, n(x) no\n"
    )

    assert engineering._signatures(text) == [(1, "f", "int"), (2, "g", "str | None")]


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
        ("None", {"None"}),
        ("grade_fn", None),
        ("T", None),
        ("int | grade_fn", None),
        ("Optional[x_y]", None),
    ],
)
def test_type_origins(annotation, expected):
    assert engineering._type_origins(annotation) == (
        None if expected is None else frozenset(expected)
    )


def test_a_contradicted_return_type_is_reported():
    text = _with_carried(
        "x\nAdd `async def execute(self, state: GraphState) -> Dict[str, Any]`.", "c"
    )
    contract = "`async def execute(self, state: GraphState) -> GraphState`"

    assert engineering._contradicted_signatures(text, contract) == [
        (2, "execute", "Dict[str, Any]", ["GraphState"])
    ]


@pytest.mark.parametrize(
    "synthesized, contract",
    [
        ("`def f() -> dict[str, str]`", "`def f() -> dict`"),
        ("`def f() -> logging.Logger`", "`def f() -> Logger`"),
        ("`def f() -> Path | None`", "`def f() -> Optional[Path]`"),
        (
            "`def f() -> str`",
            "class A: `def f() -> int`\nclass B: `def f() -> str`",
        ),
        ("`def f() -> str`", "`def other() -> int`"),
        ("`def f() -> Callable[[Path], Graded]`", "`f(root) -> grade_fn`"),
        ("`def f() -> plan_entries`", "`def f() -> list[str]`"),
        ("`def f() -> R`", "`def f() -> T`"),
    ],
)
def test_compatible_signatures_are_not_reported(synthesized, contract):
    text = _with_carried(synthesized, "c")

    assert engineering._contradicted_signatures(text, contract) == []


def test_the_carried_text_states_types_too():
    synthesized = "`def f() -> str`"
    text = _with_carried(synthesized, "`def f() -> int`")

    assert engineering._contradicted_signatures(text, "") == [
        (1, "f", "str", ["int"])
    ]
    assert engineering._contradicted_signatures(synthesized, "`f() -> int`") == []


def test_stated_types_keep_the_first_annotation_of_each_origin():
    contract = (
        "`f() -> str` `f() -> Dict[str, int]` `f() -> dict` `f() -> int`"
    )
    text = _with_carried("`def f() -> bytes`", "c")

    ((_, _, _, stated),) = engineering._contradicted_signatures(text, contract)

    assert stated == ["Dict[str, int]", "int", "str"]


def test_signature_sweep_warns_in_full_and_skips_unreadable(agent, tmp_path, caplog):
    flagged = _with_carried("x\n`def f() -> bytes`", "c")
    contract = "`f() -> int` `f() -> str`"
    _window(tmp_path, "clean\n", flagged, start=6)

    result = agent._warn_contradicted_signatures([1, 2], 6, str(tmp_path), contract)

    assert result == {1: [2]}
    assert _engine_warnings(caplog) == [
        "Milestone 7 gives f a return type the directive text never states for it "
        "(it states int or str): line 2: -> bytes"
    ]

    caplog.clear()
    other = tmp_path / "other"
    _broken_window(other, flagged)

    result = agent._warn_contradicted_signatures(
        [1, 2, 3, 4], 1, str(other), contract
    )

    assert result == {2: [2]}
    assert [m.startswith(UNREADABLE) for m in _engine_warnings(caplog)] == [
        True,
        True,
        False,
    ]


# execute() and Phase-2 orchestration


DARK_PREFIX = "contract sections in no milestone slice: "
DARK_SUFFIX = f" {EM} prescription the LSE will never see"
NO_HEADING = "No '### Milestone' heading found to normalize in milestone "
TWO_BULLETS = "1. **M1 - Alpha**: first\n2. **M2 - Beta**: second\n"
THREE_BULLETS = TWO_BULLETS + "3. **M3 - Gamma**: third\n"


def _project(tmp_path):
    return tmp_path / "project"


def _milestone(tmp_path, number):
    return _project(tmp_path) / ".ai" / "milestones" / f"MILESTONE_{number}.md"


def _synthesis(tmp_path):
    return _project(tmp_path) / ".ai" / "synthesis"


def _run_state(
    tmp_path, golden=TWO_BULLETS, contract="", name="SD_01_X.md", directive="# D\n"
):
    """Write the directive's sidecars and return a state for ``execute``."""
    folder = tmp_path / "directives"
    folder.mkdir(exist_ok=True)
    path = folder / name
    if golden is not None:
        path.with_suffix(".golden.md").write_text(golden, encoding="utf-8")
    if contract:
        path.with_suffix(".contract.md").write_text(contract, encoding="utf-8")
    return {
        "agent_name": "lse",
        "metadata": {"directive_path": str(path)},
        "directive": directive,
        "project_context": str(_project(tmp_path)),
    }


def _body(number, extra=""):
    return f"### Milestone {number}: Title\n\nbody {number}{extra}"


def _fake_composer(agent, monkeypatch, extra="", before=None):
    """Replace the composer; return its ``{number: contract_excerpt}`` record."""
    received = {}

    async def compose(number, title, description, plan_text, contract_excerpt=""):
        if before is not None:
            before(number)
        received[number] = contract_excerpt
        return (number, _body(number, extra))

    monkeypatch.setattr(agent, "_generate_milestone", AsyncMock(side_effect=compose))
    return received


def _existing(tmp_path, *numbers, text="old"):
    for number in numbers:
        path = _milestone(tmp_path, number)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _wrote_lines(caplog):
    return [m for m in caplog.messages if m.startswith("LSE wrote ")]


def _dark_warnings(caplog):
    return [m for m in _engine_warnings(caplog) if m.startswith(DARK_PREFIX)]


# Input validation


@pytest.mark.parametrize("key", ["directive", "project_context"])
@pytest.mark.parametrize("value", [None, "", "absent"])
async def test_missing_or_empty_required_key_raises(agent, tmp_path, key, value):
    state = _run_state(tmp_path)
    if value == "absent":
        del state[key]
    else:
        state[key] = value

    with pytest.raises(ValueError) as excinfo:
        await agent.execute(state)

    assert str(excinfo.value) == f"LSEAgent.execute requires state['{key}']"
    assert not (_project(tmp_path) / ".ai").exists()


async def test_execute_binds_directive_path_fail_loud_before_any_sibling(
    agent, tmp_path, monkeypatch
):
    state = _run_state(tmp_path)
    state["metadata"] = {}
    derive = AsyncMock()
    monkeypatch.setattr(agent, "_derive_stage65_sidecars", derive)

    with pytest.raises(KeyError):
        await agent.execute(state)

    derive.assert_not_called()
    assert not (_project(tmp_path) / ".ai").exists()


# The warnings record


def _warnings_text(tmp_path):
    return (_synthesis(tmp_path) / "WARNINGS.md").read_text(encoding="utf-8")


def _sweep_logs(agent, monkeypatch, *calls):
    """Make the step-6c sweep log ``(level, message, *args)`` for each call."""

    def sweep(plan_text, contract_text):
        for level, *message in calls:
            engineering.logger.log(level, *message)

    monkeypatch.setattr(agent, "_warn_strip_casualties", sweep)


async def test_warnings_record_holds_warning_and_above_only(
    agent, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=engineering.__name__)
    _fake_composer(agent, monkeypatch)
    _sweep_logs(
        agent,
        monkeypatch,
        (logging.INFO, "quiet"),
        (logging.WARNING, "first %s", "one"),
        (logging.ERROR, "second\nline"),
    )

    await agent.execute(_run_state(tmp_path))

    assert _warnings_text(tmp_path) == (
        "## SD_01_X.md\n\n- first one\n- second\n  line\n\n2 warning(s).\n\n"
    )
    assert {"quiet", "first one", "second\nline"} <= set(caplog.messages)


async def test_a_warning_is_in_the_record_before_the_run_ends(
    agent, tmp_path, monkeypatch
):
    seen = []
    _fake_composer(
        agent, monkeypatch, before=lambda _: seen.append(_warnings_text(tmp_path))
    )
    _sweep_logs(agent, monkeypatch, (logging.WARNING, "early"))

    await agent.execute(_run_state(tmp_path))

    assert seen == ["## SD_01_X.md\n\n- early\n"] * 2


async def test_a_clean_run_records_no_warnings(agent, tmp_path, monkeypatch):
    _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path))

    assert _warnings_text(tmp_path) == "## SD_01_X.md\n\n0 warning(s).\n\n"


@pytest.mark.parametrize(
    "sibling, error, warnings, expected",
    [
        (
            "_finalize_plan",
            RuntimeError("stop"),
            [(logging.WARNING, "w")],
            "- w\n\nStopped by RuntimeError after 1 warning(s).\n\n",
        ),
        (
            "_finalize_plan",
            asyncio.CancelledError(),
            [],
            "Stopped by CancelledError after 0 warning(s).\n\n",
        ),
        (
            "_derive_stage65_sidecars",
            RuntimeError("early stop"),
            [],
            "Stopped by RuntimeError after 0 warning(s).\n\n",
        ),
    ],
)
async def test_a_stopped_run_names_what_stopped_it(
    agent, tmp_path, monkeypatch, sibling, error, warnings, expected
):
    _sweep_logs(agent, monkeypatch, *warnings)
    mock = AsyncMock if sibling == "_derive_stage65_sidecars" else MagicMock
    monkeypatch.setattr(agent, sibling, mock(side_effect=error))

    with pytest.raises(type(error)) as excinfo:
        await agent.execute(_run_state(tmp_path))

    assert excinfo.value is error
    assert _warnings_text(tmp_path) == f"## SD_01_X.md\n\n{expected}"


async def test_a_second_run_appends_its_own_section(agent, tmp_path, monkeypatch):
    _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path))
    await agent.execute(_run_state(tmp_path, name="SD_02_Y.md"))

    assert _warnings_text(tmp_path) == (
        "## SD_01_X.md\n\n0 warning(s).\n\n## SD_02_Y.md\n\n0 warning(s).\n\n"
    )


@pytest.mark.parametrize("error", [None, RuntimeError("stop")])
async def test_the_record_is_removed_after_the_run(
    agent, tmp_path, monkeypatch, error
):
    _fake_composer(agent, monkeypatch)
    if error:
        monkeypatch.setattr(agent, "_finalize_plan", MagicMock(side_effect=error))
        with pytest.raises(RuntimeError):
            await agent.execute(_run_state(tmp_path))
    else:
        await agent.execute(_run_state(tmp_path))
    before = _warnings_text(tmp_path)

    engineering.logger.warning("afterwards")

    assert _warnings_text(tmp_path) == before
    assert not [
        item
        for item in engineering.logger.filters
        if isinstance(item, engineering._WarningsRecord)
    ]


async def test_an_unwritable_record_does_not_change_the_run(
    agent, tmp_path, monkeypatch, caplog
):
    (_synthesis(tmp_path) / "WARNINGS.md").mkdir(parents=True)
    _fake_composer(agent, monkeypatch)
    _sweep_logs(agent, monkeypatch, (logging.WARNING, "still seen"))

    result = await agent.execute(_run_state(tmp_path))

    assert result["milestones_content"] == [
        str(_milestone(tmp_path, number).resolve()) for number in (1, 2)
    ]
    assert "still seen" in caplog.messages


def test_an_unrenderable_warning_is_recorded_as_its_msg(tmp_path):
    record = engineering._WarningsRecord(str(_project(tmp_path)), "SD_01_X.md")
    log_record = logging.LogRecord(
        "x", logging.WARNING, __file__, 1, "x %d", ("not a number",), None
    )

    assert record.filter(log_record) is True

    assert _warnings_text(tmp_path) == "## SD_01_X.md\n\n- x %d\n"


@pytest.mark.parametrize("refusal", ["directive_path", "directive"])
async def test_a_run_refused_at_step_1_creates_nothing(agent, tmp_path, refusal):
    state = _run_state(tmp_path)
    if refusal == "directive":
        state["directive"] = ""
        error = ValueError
    else:
        state["metadata"] = {}
        error = KeyError

    with pytest.raises(error):
        await agent.execute(state)

    assert not (_project(tmp_path) / ".ai").exists()


# Ordinals, excerpt re-keying and coverage


async def test_duplicate_ordinal_raises_before_generation(
    agent, tmp_path, monkeypatch
):
    entries = [(1, "Milestone 1", "a"), (1, "Milestone 1", "b")]
    monkeypatch.setattr(engineering, "_parse_plan", lambda _: entries)
    _fake_composer(agent, monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await agent.execute(_run_state(tmp_path))

    assert str(excinfo.value) == (
        "Duplicate milestone ordinal 1 in the parsed plan. Golden ordinals must be "
        "distinct."
    )
    assert agent._generate_milestone.call_count == 0
    assert not (_project(tmp_path) / ".ai" / "milestones").exists()


async def test_execute_renumbering_really_ran_on_the_offset_golden(
    agent, tmp_path, monkeypatch
):
    contract = (
        f"## 1 Global\nGLOBAL-MARK\n## 2 Alpha\nALPHA-MARK\n"
        f"## 3 Beta\nBETA-MARK\n## 4 Unmapped\nUNMAPPED-MARK\n"
    )
    golden = (
        f"**Global sections:** {SECT}1\n\n"
        f"20. **M20 - Alpha**: a (Covers Contract {SECT}2)\n"
        f"21. **M21 - Beta**: b (Covers Contract {SECT}3)\n"
    )
    _existing(tmp_path, 5)
    monkeypatch.setattr(
        agent,
        "_derive_stage65_sidecars",
        AsyncMock(return_value=(contract, golden, golden)),
    )
    received = _fake_composer(agent, monkeypatch)

    result = await agent.execute(_run_state(tmp_path))

    assert sorted(received) == [6, 7]
    assert "ALPHA-MARK" in received[6] and "BETA-MARK" not in received[6]
    assert "BETA-MARK" in received[7] and "ALPHA-MARK" not in received[7]
    for excerpt in received.values():
        assert "GLOBAL-MARK" in excerpt and "UNMAPPED-MARK" not in excerpt
    assert result["milestones_content"] == [
        str(_milestone(tmp_path, number).resolve()) for number in (6, 7)
    ]


async def test_a_bullet_without_a_coverage_map_shifts_no_excerpt(
    agent, tmp_path, monkeypatch
):
    contract = "## 1 G\nG-MARK\n## 2 One\nONE-MARK\n## 3 Three\nTHREE-MARK\n"
    golden = (
        f"**Global sections:** {SECT}1\n\n"
        f"1. **M1 - A**: a (Covers Contract {SECT}2)\n"
        "2. **M2 - B**: b\n"
        f"3. **M3 - C**: c (Covers Contract {SECT}3)\n"
    )
    received = _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path, golden=golden, contract=contract))

    assert received[2] == ""
    assert "THREE-MARK" in received[3] and "ONE-MARK" not in received[3]


NESTED_CONTRACT = (
    "## 1 G\ng\n## 4 Top\nt\n### 4.1 Mid\nm\n#### 4.1.1 Leaf\nl\n"
    "### 4.2 Other\no\n"
)


def _covering(*sections, globals_payload=f"{SECT}1", gates=None):
    header = f"**Global sections:** {globals_payload}\n"
    if gates:
        header += f"**Gate sections:** {gates}\n"
    bullets = "".join(
        f"{number}. **M{number} - T**: d (Covers Contract {payload})\n"
        for number, payload in enumerate(sections, start=1)
    )
    return f"{header}\n{bullets}"


async def _run_coverage(agent, tmp_path, monkeypatch, golden, contract):
    received = _fake_composer(agent, monkeypatch)
    await agent.execute(_run_state(tmp_path, golden=golden, contract=contract))
    return received


async def test_uncovered_sections_use_ancestor_and_descendant_closure(
    agent, tmp_path, monkeypatch, caplog
):
    golden = _covering(f"{SECT}4.1")

    await _run_coverage(agent, tmp_path, monkeypatch, golden, NESTED_CONTRACT)

    assert _dark_warnings(caplog) == [f"{DARK_PREFIX}['4.2']{DARK_SUFFIX}"]


async def test_uncovered_sections_skipped_when_nothing_was_sliced(
    agent, tmp_path, monkeypatch, caplog
):
    await _run_coverage(agent, tmp_path, monkeypatch, TWO_BULLETS, NESTED_CONTRACT)

    assert _dark_warnings(caplog) == []


async def test_a_fully_covered_contract_logs_no_uncovered_sections(
    agent, tmp_path, monkeypatch, caplog
):
    golden = _covering(f"{SECT}4")

    await _run_coverage(agent, tmp_path, monkeypatch, golden, NESTED_CONTRACT)

    assert _dark_warnings(caplog) == []


async def test_a_gate_exempts_itself_and_its_descendants_only(
    agent, tmp_path, monkeypatch, caplog
):
    golden = _covering(f"{SECT}1", gates=f"{SECT}4.1")

    await _run_coverage(agent, tmp_path, monkeypatch, golden, NESTED_CONTRACT)

    assert _dark_warnings(caplog) == [f"{DARK_PREFIX}['4', '4.2']{DARK_SUFFIX}"]


async def test_a_gate_is_added_to_no_slice(agent, tmp_path, monkeypatch, caplog):
    contract = (
        "## 7 Seven\n### 7.1 One\nONE-MARK\n### 7.2 Two\nTWO-MARK\n"
        "#### 7.2.1 Deep\nDEEP-MARK\n"
    )
    golden = _covering(f"{SECT}7.1", globals_payload=f"{SECT}7.1", gates=f"{SECT}7.2")

    received = await _run_coverage(agent, tmp_path, monkeypatch, golden, contract)

    assert _dark_warnings(caplog) == []
    assert "ONE-MARK" in received[1]
    assert "TWO-MARK" not in received[1] and "DEEP-MARK" not in received[1]


async def test_a_gate_range_is_expanded(agent, tmp_path, monkeypatch, caplog):
    contract = "## 1 G\ng\n## 7 S\ns\n" + "".join(
        f"### 7.{n} T\nt\n" for n in range(1, 5)
    )
    golden = _covering(f"{SECT}1", gates=f"{SECT}7.1{RANGE}7.3")

    await _run_coverage(agent, tmp_path, monkeypatch, golden, contract)

    assert _dark_warnings(caplog) == [f"{DARK_PREFIX}['7', '7.4']{DARK_SUFFIX}"]


# Strip survival through execute()


async def test_execute_reads_the_whole_contract_for_a_cut_literal(
    agent, tmp_path, monkeypatch, caplog
):
    _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path, contract=f"X = {LITERAL}\n"))

    assert [m for m in _engine_warnings(caplog) if m.startswith(LITERAL_WARNING)] == [
        LITERAL_WARNING + 're.compile(r"`?' + TAG + '"'
    ]


async def test_execute_warns_for_a_span_in_an_unsliced_section(
    agent, tmp_path, monkeypatch, caplog
):
    line = f"Use `emit {TAG} a/b` now."
    contract = f"## 1 G\ng\n## 2 Dark\n{line}\n"
    _fake_composer(agent, monkeypatch)

    await agent.execute(
        _run_state(tmp_path, golden=_covering(f"{SECT}1"), contract=contract)
    )

    assert [m for m in _engine_warnings(caplog) if m.startswith(SPAN_WARNING)] == [
        SPAN_WARNING + line
    ]


# Carried text through execute()


CARRY_GOLDEN = (
    "1. **M1 - A**: a\n"
    f"   *Must-carry (amendment #7):* keep `{TAG} core/a`\n"
    "2. **M2 - B**: second bullet\n"
)


def _carried_block(addition):
    return f"\n\n{HEADING}\n\n{engineering._CARRY_PREAMBLE}\n\n{addition}\n"


async def test_each_file_gets_its_own_bullet_appended(agent, tmp_path, monkeypatch):
    _existing(tmp_path, 1, 2, 3, 4, 5)
    _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path, golden=CARRY_GOLDEN))

    assert _milestone(tmp_path, 6).read_text(encoding="utf-8") == _body(
        6
    ) + _carried_block("1. **M1 - A**: a\n   *Must-carry:* keep")
    assert _milestone(tmp_path, 7).read_text(encoding="utf-8").endswith(
        _carried_block("2. **M2 - B**: second bullet")
    )
    assert _milestone(tmp_path, 5).read_text(encoding="utf-8") == "old"


async def test_a_plan_without_a_golden_appends_nothing(agent, tmp_path, monkeypatch):
    directive = f"## Distilled Wisdom\n### Golden Path\n{TWO_BULLETS}"
    _fake_composer(agent, monkeypatch)

    await agent.execute(
        _run_state(tmp_path, golden=None, name="plain.md", directive=directive)
    )

    assert _milestone(tmp_path, 1).read_text(encoding="utf-8") == _body(1)


async def test_an_unresolvable_carry_stops_before_the_lse_and_the_plan(
    agent, tmp_path, monkeypatch
):
    golden = f"1. **M1 - A**: a\n   *Carry:* {SECT}7.1 9\n"
    _fake_composer(agent, monkeypatch)

    with pytest.raises(RuntimeError, match="unresolvable reference"):
        await agent.execute(_run_state(tmp_path, golden=golden))

    agent._generate_milestone.assert_not_called()
    agent._llm.generate.assert_not_called()
    assert not (_project(tmp_path) / ".ai" / "milestones").exists()


async def test_the_absence_sweep_does_not_read_the_carried_text(
    agent, tmp_path, monkeypatch, caplog
):
    golden = "1. **M1 - A**: a\n   The module contains no stubs.\n"
    _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path, golden=golden))

    assert "contains no stubs" in _milestone(tmp_path, 1).read_text(encoding="utf-8")
    assert not [m for m in _engine_warnings(caplog) if "absence" in m]


async def test_the_archived_prompt_precedes_the_carried_text(
    agent, tmp_path, monkeypatch
):
    _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path))

    prompt = _synthesis(tmp_path) / "MILESTONE_1.prompt.md"
    assert HEADING not in prompt.read_text(encoding="utf-8")
    assert HEADING in _milestone(tmp_path, 1).read_text(encoding="utf-8")


async def test_a_run_logs_how_many_files_got_the_carried_text(
    agent, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path, golden=THREE_BULLETS))

    assert (
        "Appended the directive's own text to 3 milestone file(s) under "
        f"'{HEADING}'."
    ) in caplog.messages


# The archive


def _index_rows(tmp_path):
    text = (_synthesis(tmp_path) / "INDEX.md").read_text(encoding="utf-8")
    return text.splitlines()


def _cells(line):
    return [cell.strip() for cell in line.split("|")[1:-1]]


def _archive(agent, tmp_path, titles, start, excerpts=None):
    entries = [(start + i, title, "d") for i, title in enumerate(titles)]
    agent._archive_lse_inputs(
        entries, "plan", excerpts or {}, start, str(_project(tmp_path))
    )


def test_archive_writes_the_persona_prompts_and_log_line(agent, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    plan = f"1. plan `{TAG} a/b`"

    agent._archive_lse_inputs(
        [(3, "T", "D")], plan, {0: "## 1 A\n"}, 3, str(_project(tmp_path))
    )

    folder = _synthesis(tmp_path)
    assert (folder / "SYSTEM.md").read_text(encoding="utf-8") == PERSONA_TEXT
    _, human = agent._render_milestone_prompt(3, "T", "D", plan, "## 1 A\n")
    assert (folder / "MILESTONE_3.prompt.md").read_text(encoding="utf-8") == human
    assert (
        f"LSE synthesis inputs archived: 1 prompts \N{RIGHTWARDS ARROW} {folder}"
    ) in caplog.messages


def test_a_later_plan_appends_to_the_index(agent, tmp_path):
    _archive(agent, tmp_path, ["Alpha", "Beta"], 4)
    _archive(agent, tmp_path, ["Gamma"], 6)

    lines = _index_rows(tmp_path)
    assert lines[0] == (
        "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
    )
    assert lines[1] == "|---|---|---|---|---|---|"
    assert [_cells(line)[1] for line in lines[2:]] == ["Alpha", "Beta", "Gamma"]
    assert [_cells(line)[2] for line in lines[2:]] == ["test-gemini-model"] * 3


def test_a_replanned_milestone_replaces_its_row(agent, tmp_path):
    _archive(agent, tmp_path, ["Alpha", "Beta"], 4)
    _archive(agent, tmp_path, ["Beta again"], 5)

    rows = [_cells(line)[:2] for line in _index_rows(tmp_path)[2:]]
    assert rows == [["4", "Alpha"], ["5", "Beta again"]]


def test_index_rows_sort_by_number(agent, tmp_path):
    _archive(agent, tmp_path, ["Ten"], 10)
    _archive(agent, tmp_path, ["Nine"], 9)

    assert [_cells(line)[0] for line in _index_rows(tmp_path)[2:]] == ["9", "10"]


def test_index_model_cell_is_the_bound_model(blueprints, factory, tmp_path):
    with patch.object(
        engineering, "get_default_gemini_model", return_value="gemini-test"
    ):
        lse = LSEAgent()

    _archive(lse, tmp_path, ["A"], 1)

    assert _cells(_index_rows(tmp_path)[2])[2] == "gemini-test"


def test_index_counts_are_grouped(agent, tmp_path, monkeypatch):
    monkeypatch.setattr(
        agent,
        "_render_milestone_prompt",
        MagicMock(return_value=("s", "x" * 1234)),
    )

    _archive(agent, tmp_path, ["A"], 1, {0: "y" * 1500})

    assert _cells(_index_rows(tmp_path)[2])[3:5] == ["1,234", "1,500"]


def test_synthesis_index_keeps_a_letter_suffixed_section_distinct(agent, tmp_path):
    _archive(agent, tmp_path, ["A"], 1, {0: "## 5.3 A\n### 5.3b B\n"})

    assert _cells(_index_rows(tmp_path)[2])[5] == "5.3, 5.3b"


def test_synthesis_index_reports_the_sections_in_each_slice(agent, tmp_path):
    excerpt = f"## 1 A\n## 1 A\n### 1.1 B\n{FENCE}\n## 9 quoted\n{FENCE}\n"

    _archive(agent, tmp_path, ["A", "B"], 1, {0: excerpt})

    assert [_cells(line)[5] for line in _index_rows(tmp_path)[2:]] == ["1, 1.1", EM]


async def test_archive_runs_before_any_generation(agent, tmp_path, monkeypatch):
    _existing(tmp_path, 1)
    archive = MagicMock(wraps=agent._archive_lse_inputs)
    monkeypatch.setattr(agent, "_archive_lse_inputs", archive)
    order = []
    _fake_composer(
        agent, monkeypatch, before=lambda _: order.append(archive.call_count)
    )
    entries, excerpts = [(2, "A", "a"), (3, "B", "b")], {0: "x", 1: ""}
    project = str(_project(tmp_path))

    await agent._run_phase2_generation(entries, "plan", excerpts, 2, project)

    assert order == [1, 1]
    archive.assert_called_once_with(entries, "plan", excerpts, 2, project)


# Composer, writing and headings


async def test_generate_milestone_is_a_thin_composer(agent, monkeypatch):
    prompt = ("system", "human")
    render = MagicMock(return_value=prompt)
    primitive = AsyncMock(return_value="content")
    monkeypatch.setattr(agent, "_render_milestone_prompt", render)
    monkeypatch.setattr(agent, "_generate_with_retry", primitive)

    assert await agent._generate_milestone(4, "T", "D", "P", "X") == (4, "content")
    render.assert_called_once_with(4, "T", "D", "P", contract_excerpt="X")
    primitive.assert_awaited_once_with(prompt, 4)

    render.reset_mock()
    await agent._generate_milestone(1, "T", "D", "P")
    render.assert_called_once_with(1, "T", "D", "P", contract_excerpt="")


async def test_one_response_per_milestone_is_written_byte_for_byte(
    agent, tmp_path, monkeypatch
):
    _existing(tmp_path, 1)
    returned = {}

    async def primitive(prompt, number):
        returned[number] = (
            f"### Milestone {number}: T\n\n<<<MILESTONE_BOUNDARY>>>\n"
            '```json\n{"a": 1}\n```\n### Milestone 99: decoy\n'
        )
        return returned[number]

    mock = AsyncMock(side_effect=primitive)
    monkeypatch.setattr(agent, "_generate_with_retry", mock)
    entries = [(n, f"T{n}", "d") for n in (2, 3, 4)]

    await agent._run_phase2_generation(
        entries, "plan", {}, 2, str(_project(tmp_path))
    )

    assert mock.await_count == 3
    for number in (2, 3, 4):
        assert _milestone(tmp_path, number).read_bytes() == returned[number].encode()


def _written(agent, tmp_path, content, number=10):
    _milestone(tmp_path, number).parent.mkdir(parents=True, exist_ok=True)
    path = agent._write_milestone(number, content, str(_project(tmp_path)))
    assert path == _milestone(tmp_path, number)
    return path.read_text(encoding="utf-8")


def test_heading_is_stamped_with_the_file_number(agent, tmp_path):
    text = _written(agent, tmp_path, "### Milestone 1: Timing\nbody\n")

    assert text == "### Milestone 10: Timing\nbody\n"


def test_missing_heading_warns_and_keeps_content(agent, tmp_path, caplog):
    assert _written(agent, tmp_path, "no heading\n", number=7) == "no heading\n"
    assert _engine_warnings(caplog) == [f"{NO_HEADING}7"]


LATER = "\nbody M3 - x (M3)\n### Milestone 2: M2 - later (M2)\n"


@pytest.mark.parametrize(
    "title, expected",
    [
        ("M1 - Timing", "Timing"),
        (f"M1 {EN} Timing", "Timing"),
        (f"M1 {EM} Timing", "Timing"),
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
def test_local_labels_are_stripped_from_the_title_only(
    agent, tmp_path, title, expected
):
    text = _written(agent, tmp_path, f"### Milestone 3: {title}{LATER}")

    assert text == f"### Milestone 10: {expected}{LATER}"


def test_a_title_left_blank_is_returned_unchanged(monkeypatch):
    monkeypatch.setattr(
        engineering,
        "_LOCAL_LABEL_LEAD_RE",
        re.compile(r"^[ \t]*M\d+(?:[ \t]+[-" + EN + EM + r"]|:)[ \t]+"),
    )
    content = "### Milestone 10: M1 - \nbody\n"

    assert engineering._strip_local_label(content) == content


# Atomic delivery and the realized-file check


def _phase2(agent, tmp_path, count, start):
    entries = [(start + i, "T", "d") for i in range(count)]
    return agent._run_phase2_generation(
        entries, "plan", {}, start, str(_project(tmp_path))
    )


async def test_a_seventh_failure_removes_the_six_others(
    agent, tmp_path, monkeypatch
):
    _existing(tmp_path, 1, 2, 3, 4, 5, 6)
    _fake_composer(agent, monkeypatch)
    _failing_write(monkeypatch, "MILESTONE_7.md", OSError("disk"))

    with pytest.raises(OSError, match="disk"):
        await _phase2(agent, tmp_path, 7, 1)

    assert not list(_milestone(tmp_path, 1).parent.glob("MILESTONE_*.md"))


async def test_a_failed_generation_writes_nothing(agent, tmp_path, monkeypatch):
    async def compose(number, *args, **kwargs):
        if number == 2:
            raise RuntimeError("boom")
        return (number, "x")

    monkeypatch.setattr(agent, "_generate_milestone", compose)
    write = MagicMock()
    monkeypatch.setattr(agent, "_write_milestone", write)

    with pytest.raises(RuntimeError) as excinfo:
        await _phase2(agent, tmp_path, 2, 1)

    assert str(excinfo.value) == (
        "Incomplete milestone generation: 1/2 succeeded. Missing milestones: [2]. "
        "Errors: ['RuntimeError: boom']"
    )
    write.assert_not_called()


@pytest.mark.parametrize("result", ["oops", (1, "a", "b"), [1, "a"]])
async def test_an_invalid_result_shape_is_a_failure(
    agent, tmp_path, monkeypatch, result
):
    monkeypatch.setattr(agent, "_generate_milestone", AsyncMock(return_value=result))

    with pytest.raises(RuntimeError) as excinfo:
        await _phase2(agent, tmp_path, 1, 1)

    assert str(excinfo.value) == (
        "Incomplete milestone generation: 0/1 succeeded. Missing milestones: [1]. "
        f"""Errors: {[f"invalid result shape: {result!r}"]}"""
    )


async def test_gather_cancellation_removes_the_window_and_keeps_synthesis(
    agent, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)

    async def compose(number, *args, **kwargs):
        if number == 2:
            raise asyncio.CancelledError
        return (number, _body(number))

    monkeypatch.setattr(agent, "_generate_milestone", compose)

    with pytest.raises(RuntimeError) as excinfo:
        await agent.execute(_run_state(tmp_path))

    assert str(excinfo.value) == (
        "Incomplete milestone generation: 1/2 succeeded. Missing milestones: [2]. "
        "Errors: ['CancelledError: ']"
    )
    assert not _milestone(tmp_path, 1).exists()
    assert not _milestone(tmp_path, 2).exists()
    assert (_synthesis(tmp_path) / "MILESTONE_2.prompt.md").is_file()
    assert (_synthesis(tmp_path) / "INDEX.md").is_file()
    assert _wrote_lines(caplog) == []


@pytest.mark.parametrize("error", [OSError("disk"), KeyboardInterrupt()])
async def test_a_failed_write_removes_the_window_only(
    agent, tmp_path, monkeypatch, error
):
    _existing(tmp_path, 1, text="keep")
    _fake_composer(agent, monkeypatch)
    _failing_write(monkeypatch, "MILESTONE_3.md", error)

    with pytest.raises(type(error)) as excinfo:
        await agent.execute(_run_state(tmp_path, golden=THREE_BULLETS))

    assert excinfo.value is error
    assert not any(_milestone(tmp_path, n).exists() for n in (2, 3, 4))
    assert _milestone(tmp_path, 1).read_text(encoding="utf-8") == "keep"


async def test_a_failed_unlink_keeps_the_original_error(
    agent, tmp_path, monkeypatch, caplog
):
    _fake_composer(agent, monkeypatch)
    _failing_write(monkeypatch, "MILESTONE_3.md", KeyboardInterrupt())
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == "MILESTONE_1.md":
            raise OSError("busy")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    with pytest.raises(KeyboardInterrupt):
        await agent.execute(_run_state(tmp_path, golden=THREE_BULLETS))

    assert not _milestone(tmp_path, 2).exists()
    assert _engine_warnings(caplog) == []


def test_check_phase2_results_ignores_near_misses(agent, tmp_path):
    folder = _milestone(tmp_path, 3).parent
    folder.mkdir(parents=True)
    for name in (
        "MILESTONE_3_old.md",
        "MILESTONE_3x.md",
        "MILESTONE_3.md.bak",
        "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
    ):
        (folder / name).write_text("x", encoding="utf-8")

    with pytest.raises(RuntimeError) as excinfo:
        agent._check_phase2_results([], [(3, "T", "d")], 3, str(_project(tmp_path)))

    assert str(excinfo.value) == "Missing expected milestone files: {3}"


def test_check_phase2_results_removes_a_partial_window(agent, tmp_path):
    _existing(tmp_path, 1, 2)

    with pytest.raises(RuntimeError, match=r"files: \{3\}$"):
        agent._check_phase2_results([], [1, 2], 2, str(_project(tmp_path)))

    assert _milestone(tmp_path, 1).exists()
    assert not _milestone(tmp_path, 2).exists()


def test_check_phase2_results_accepts_a_complete_window(agent, tmp_path):
    _existing(tmp_path, 1, 2, 3, 9)

    agent._check_phase2_results([], [1, 2], 2, str(_project(tmp_path)))

    assert all(_milestone(tmp_path, n).exists() for n in (1, 2, 3, 9))


async def test_execute_checks_the_results_with_the_run_values(
    agent, tmp_path, monkeypatch
):
    results = [(6, "a"), (7, "b")]
    generate = AsyncMock(return_value=results)
    check = MagicMock()
    mocks = {
        "_derive_stage65_sidecars": AsyncMock(return_value=("", "", TWO_BULLETS)),
        "_compute_scope_map": MagicMock(return_value={}),
        "_slice_to_excerpts": MagicMock(return_value={}),
        "_finalize_plan": MagicMock(return_value=6),
        "_run_phase2_generation": generate,
        "_check_phase2_results": check,
        "_append_carries": MagicMock(),
        "_warn_strip_casualties": MagicMock(),
        "_warn_absence_prescriptions": MagicMock(),
        "_warn_false_carried_citations": MagicMock(),
        "_warn_negated_phrases": MagicMock(),
        "_warn_contradicted_signatures": MagicMock(),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(agent, name, mock)
    state = _run_state(tmp_path)

    await agent.execute(state)

    plan_entries = generate.call_args.args[0]
    check.assert_called_once_with(results, plan_entries, 6, state["project_context"])
    assert check.call_args.args[0] is results
    assert check.call_args.args[1] is plan_entries


# The success line, sweeps and return contract


async def test_a_failed_gather_logs_no_success_line(
    agent, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(
        agent, "_generate_milestone", AsyncMock(side_effect=RuntimeError("x"))
    )

    with pytest.raises(RuntimeError, match="Incomplete"):
        await agent.execute(_run_state(tmp_path))

    assert _wrote_lines(caplog) == []


async def test_a_missing_file_logs_no_success_line(
    agent, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    _fake_composer(agent, monkeypatch)
    real = agent._write_milestone

    def write(number, content, project_context):
        if number != 2:
            real(number, content, project_context)

    monkeypatch.setattr(agent, "_write_milestone", write)

    with pytest.raises(RuntimeError, match="Missing expected milestone files"):
        await agent.execute(_run_state(tmp_path))

    assert _wrote_lines(caplog) == []


async def test_a_failed_append_logs_no_success_line(
    agent, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    _fake_composer(agent, monkeypatch)
    monkeypatch.setattr(
        agent, "_append_carries", MagicMock(side_effect=OSError("disk"))
    )

    with pytest.raises(OSError):
        await agent.execute(_run_state(tmp_path))

    assert _wrote_lines(caplog) == []


async def test_a_clean_run_logs_the_success_line(
    agent, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    _fake_composer(agent, monkeypatch)

    await agent.execute(_run_state(tmp_path))

    assert _wrote_lines(caplog) == [
        "LSE wrote 2 milestone file(s) starting at MILESTONE_1.md."
    ]


async def test_the_post_generation_steps_run_in_order(
    agent, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    _fake_composer(agent, monkeypatch)
    names = [
        "_append_carries",
        "_warn_absence_prescriptions",
        "_warn_false_carried_citations",
        "_warn_negated_phrases",
        "_warn_contradicted_signatures",
    ]
    events = []

    def spy(name, real):
        def call(*args):
            events.append(name)
            return real(*args)

        return call

    for name in names:
        monkeypatch.setattr(agent, name, spy(name, getattr(agent, name)))
    real_info = engineering.logger.info

    def info(message, *args):
        if message.startswith("LSE wrote "):
            events.append("LSE wrote")
        real_info(message, *args)

    monkeypatch.setattr(engineering.logger, "info", info)

    await agent.execute(_run_state(tmp_path))

    assert events == [*names, "LSE wrote"]


@pytest.mark.parametrize(
    "line, warning",
    [
        ("- The module contains no stubs.", ABSENCE_WARNING),
        ("- The test asserts it raises NotImplementedError.", PIN_WARNING),
        ("- Verify no json.loads call for parsing.", SCOPED_WARNING),
    ],
)
async def test_execute_runs_each_absence_scan(
    agent, tmp_path, monkeypatch, caplog, line, warning
):
    _fake_composer(agent, monkeypatch, extra=f"\n{line}")

    await agent.execute(_run_state(tmp_path, golden="1. **M1 - A**: a\n"))

    assert warning.format(1, line) in _engine_warnings(caplog)


async def test_execute_warns_for_a_negation_that_was_dropped(
    agent, tmp_path, monkeypatch, caplog
):
    golden = "1. **M1 - A**: NOT the earliest of the three.\n"
    _fake_composer(agent, monkeypatch, extra="\nIt runs to the earliest of: a.")

    await agent.execute(_run_state(tmp_path, golden=golden))

    assert (
        "Milestone 1 states un-negated a phrase its directive text states only after "
        "NOT, NEVER or (not (check the line keeps the directive's polarity): line 4: "
        "the earliest of"
    ) in _engine_warnings(caplog)


async def test_execute_warns_for_a_contradicted_signature(
    agent, tmp_path, monkeypatch, caplog
):
    contract = "`def run_it(x) -> int`\n"
    _fake_composer(agent, monkeypatch, extra="\nWrite `def run_it(x) -> str`.")
    sweep = MagicMock(wraps=agent._warn_contradicted_signatures)
    monkeypatch.setattr(agent, "_warn_contradicted_signatures", sweep)

    await agent.execute(_run_state(tmp_path, contract=contract))

    assert sweep.call_args.args[3] == contract
    assert (
        "Milestone 1 gives run_it a return type the directive text never states for "
        "it (it states int): line 4: -> str"
    ) in _engine_warnings(caplog)


@pytest.mark.parametrize("tier", [3, 4, 5])
async def test_execute_returns_two_keys_and_leaves_state_alone(
    agent, tmp_path, monkeypatch, tier
):
    _existing(tmp_path, 5)
    _fake_composer(agent, monkeypatch)
    if tier == 3:
        state = _run_state(tmp_path)
    else:
        directive = "# D\n"
        if tier == 4:
            directive = f"## Distilled Wisdom\n### Golden Path\n{TWO_BULLETS}"
        monkeypatch.setattr(
            agent, "_generate_plan", AsyncMock(return_value=TWO_BULLETS)
        )
        state = _run_state(
            tmp_path, golden=None, name="plain.md", directive=directive
        )
    before = {**state, "metadata": dict(state["metadata"])}

    result = await agent.execute(state)

    assert result == {
        "agent_name": "lead_systems_engineer",
        "milestones_content": [
            str(_milestone(tmp_path, number).resolve()) for number in (6, 7)
        ],
    }
    assert state == before
    assert "milestones_content" not in state
