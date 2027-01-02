"""Tests for ``app.core.agents.engineering``. No test builds a real client."""

import ast
import asyncio
import inspect
import logging
import re
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import app.core
import app.core.agents.engineering as engineering
from app.core.agents.engineering import (
    LSEAgent,
    _extract_golden_path,
    _load_lse_persona,
    _NoRetryError,
    _normalize_section_id,
    _parse_plan,
    _strip_produces_tags,
)
from app.core.llm_factory import LLMResult

# Tag literals are split so that no strip of this file's text can cut them.
PRODUCES = "@" "produces:"
INCIDENT = "@" "incident:"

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
    "- Acceptance-criteria lists (\N{SECTION SIGN}7.1): carry the contract's "
    "acceptance criteria; do NOT rewrite them into new per-milestone criteria.\n"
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
PROMPT_HEAD = (
    "# Directive Content\n\n"
    "PLAN\n\n"
    "# Supplementary Context\n\n"
    "Milestone Number: 3\n"
    "Milestone Title: T\n"
    "Milestone Description: D\n"
)
CONTRACT_BLOCK = (
    "\n## Contract\n\n"
    "In-scope Contract Excerpt \N{EM DASH} the authoritative source for every "
    "prescription below:\n\n"
    "```markdown\n"
    "EXCERPT\n"
    "```\n\n"
    f"{PRECEDENCE_RULE}\n"
)
PROMPT_TAIL = (
    "\n"
    "# Output Instructions\n\n"
    "Generate the complete technical specification for Milestone 3 (T).\n\n"
    f"{PROMPT_CONTRACT}"
)

PERSONA_TEXT = "Persona body \N{EM DASH} lead systems engineer.\n"
OVERRIDE = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)
PARSE_FORMAT = (
    "List each milestone as: N. **MN - Title**: Brief description of scope."
)


@pytest.fixture(autouse=True)
def blueprints_dir(tmp_path, monkeypatch):
    """Point the persona loader at a temporary tree and fix the model name."""
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text(PERSONA_TEXT, encoding="utf-8")
    monkeypatch.setattr(engineering, "resolve_blueprints_dir", lambda: tmp_path)
    monkeypatch.setattr(
        engineering, "get_default_gemini_model", lambda: "model-from-config"
    )
    return tmp_path


@pytest.fixture(autouse=True)
def create_client(monkeypatch):
    """Replace the factory so that no client is ever built."""
    factory = MagicMock(name="create_llm_client")
    factory.return_value.generate = AsyncMock(
        return_value=SimpleNamespace(text="```\n1. **M1 - A**: a\n```\n")
    )
    monkeypatch.setattr("app.core.llm_factory.create_llm_client", factory)
    return factory


class TestConstructor:
    def test_factory_called_once_with_exact_kwargs(self, create_client):
        agent = LSEAgent()

        create_client.assert_called_once_with(
            provider="google", model="model-from-config", max_output_tokens=65536
        )
        assert create_client.call_args.args == ()
        assert agent._llm is create_client.return_value
        assert agent._model == "model-from-config"
        assert agent._persona == PERSONA_TEXT

    def test_llm_config_is_not_threaded_into_the_factory(self, create_client):
        LSEAgent(llm_config={"model": "ignored", "timeout": 1})

        create_client.assert_called_once_with(
            provider="google", model="model-from-config", max_output_tokens=65536
        )

    def test_missing_model_fails_loud(self, monkeypatch, create_client):
        def missing_model():
            raise ValueError("no defaults.gemini_model")

        monkeypatch.setattr(engineering, "get_default_gemini_model", missing_model)

        with pytest.raises(ValueError, match="no defaults.gemini_model"):
            LSEAgent()
        create_client.assert_not_called()

    def test_exported_from_app_core(self):
        assert app.core.LSEAgent is LSEAgent


class TestPersona:
    def test_missing_persona_raises_naming_path(self, blueprints_dir):
        persona_path = blueprints_dir / "personas" / "LEAD_SYSTEMS_ENGINEER.md"
        persona_path.unlink()

        with pytest.raises(RuntimeError) as raised:
            LSEAgent()

        assert str(raised.value).startswith(
            f"LSE persona file not found: {persona_path}"
        )

    def test_loader_returns_the_file_text(self):
        assert _load_lse_persona() == PERSONA_TEXT

    def test_loader_has_one_return_and_one_raise(self):
        tree = ast.parse(inspect.getsource(_load_lse_persona))
        nodes = list(ast.walk(tree))

        assert sum(isinstance(node, ast.Return) for node in nodes) == 1
        assert sum(isinstance(node, ast.Raise) for node in nodes) == 1


def test_no_placeholder_function_bodies():
    tree = ast.parse(Path(engineering.__file__).read_text(encoding="utf-8"))
    placeholders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = node.body
        if ast.get_docstring(node) is not None and len(body) > 1:
            body = body[1:]
        if len(body) != 1:
            continue
        statement = body[0]
        if isinstance(statement, ast.Pass):
            placeholders.append(node.name)
        elif isinstance(statement, ast.Expr):
            value = statement.value
            if isinstance(value, ast.Constant) and value.value is Ellipsis:
                placeholders.append(node.name)
        elif isinstance(statement, ast.Raise) and statement.exc is not None:
            exc = statement.exc
            if isinstance(exc, ast.Call):
                exc = exc.func
            if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
                placeholders.append(node.name)

    assert placeholders == []


class TestSharedHelpers:
    def test_directive_path(self):
        state = {"agent_name": "lse", "metadata": {"directive_path": "/d/SD-01.md"}}

        assert LSEAgent()._directive_path(state) == Path("/d/SD-01.md")

    def test_sidecar(self):
        agent = LSEAgent()

        assert agent._sidecar(Path("/d/SD-01.md"), ".golden.md") == Path(
            "/d/SD-01.golden.md"
        )
        assert agent._sidecar(Path("/d/SD-01.md"), ".contract.md") == Path(
            "/d/SD-01.contract.md"
        )

    @pytest.mark.parametrize(
        "token, expected",
        [
            (" \N{SECTION SIGN} 4.7.1 ", "4.7.1"),
            ("\N{SECTION SIGN}\N{SECTION SIGN}4.1", "4.1"),
            ("\N{SECTION SIGN} \N{SECTION SIGN} 4.1", "4.1"),
            ("4.7.1", "4.7.1"),
        ],
    )
    def test_normalize_section_id(self, token, expected):
        assert _normalize_section_id(token) == expected


class TestGeneratePlan:
    STATE = {
        "agent_name": "lse",
        "metadata": {},
        "directive": "Build the thing.",
    }

    async def test_prompt_assembly_three_sections_in_order(self):
        agent = LSEAgent()

        await agent._generate_plan(self.STATE)

        prompt = agent._llm.generate.call_args.args[1]
        assert prompt == (
            "# Directive Content\n\nBuild the thing.\n\n"
            f"# Supplementary Context\n\n{OVERRIDE}\n\n"
            f"# Output Instructions\n\n{PARSE_FORMAT}"
        )

    async def test_calls_generate_with_two_strings_and_returns_text(self):
        agent = LSEAgent()

        plan = await agent._generate_plan(self.STATE)

        agent._llm.generate.assert_awaited_once()
        call = agent._llm.generate.call_args
        assert call.kwargs == {}
        assert len(call.args) == 2
        assert call.args[0] == PERSONA_TEXT
        assert isinstance(call.args[1], str)
        # Fences are left in place.
        assert plan == "```\n1. **M1 - A**: a\n```\n"

    async def test_logs_planning_mode_at_info(self, caplog):
        message = "Generating milestone plan in planning mode."
        agent = LSEAgent()
        seen_before_call = []

        async def generate(system, prompt):
            seen_before_call.extend(caplog.record_tuples)
            return SimpleNamespace(text="")

        agent._llm.generate = generate
        with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
            await agent._generate_plan(self.STATE)

        assert (
            "app.core.agents.engineering",
            logging.INFO,
            message,
        ) in seen_before_call


class TestExtractGoldenPath:
    def test_missing_wisdom(self):
        assert _extract_golden_path("## Other\n### Golden Path\nbody\n") is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Other\n### Golden Path\nbody\n"

        assert _extract_golden_path(text) is None

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n", "body"),
            ("## Distilled Wisdom\n### Golden Path\nbody\n## Two\nmore\n", "body"),
            ("## Distilled Wisdom\n### Golden Path\nbody\n### Three\nmore\n", "body"),
            (
                "## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n",
                "body\n#### Sub\nmore",
            ),
            (
                "## Distilled Wisdom (notes)\nintro\n### Golden Path (M1-M3)\nbody\n",
                "body",
            ),
        ],
    )
    def test_body_boundaries(self, text, expected):
        assert _extract_golden_path(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "## Distilled Wisdom\n### Golden Path\n### Pitfalls\nx\n",
            "## Distilled Wisdom\nintro\n## Other\n### Golden Path\nbody\n",
            "## Distilled Wisdom\n### Golden Path\n",
            "## Distilled Wisdom\n### Golden Path\n \n\t\n",
            "## Distilled Wisdom\n### Pitfalls\nx\n",
        ],
    )
    def test_no_usable_golden_path(self, text):
        assert _extract_golden_path(text) is None


class TestParsePlan:
    def test_em_dash(self):
        assert _parse_plan("1. Title \N{EM DASH} Scope") == [(1, "Title", "Scope")]

    def test_en_dash_and_hyphenated_title(self):
        assert _parse_plan("2. Re-entry \N{EN DASH} Scope") == [
            (2, "Re-entry", "Scope")
        ]
        assert _parse_plan("3. Re-entry - Scope") == [(3, "Re-entry - Scope", "")]

    def test_bold_wrapping_the_separator(self):
        plan = "12. **M12 - Derive: Sidecars and routing.**"

        assert _parse_plan(plan) == [(12, "M12 - Derive", "Sidecars and routing.")]

    def test_italic_and_code_are_kept(self):
        assert _parse_plan("1. *A* `b`: c") == [(1, "*A* `b`", "c")]

    def test_splits_at_the_first_separator_only(self):
        assert _parse_plan("1. A: b: c \N{EM DASH} d") == [
            (1, "A", "b: c \N{EM DASH} d")
        ]

    def test_strips_one_dash_marker_with_a_space(self):
        plan = (
            "-1. A \N{EM DASH} a\n**2. B** \N{EM DASH} b\n- 3. C \N{EM DASH} c"
        )

        assert _parse_plan(plan) == [(3, "C", "c")]

    def test_strips_one_star_marker_with_a_space(self):
        assert _parse_plan("* 5. E \N{EM DASH} e") == [(5, "E", "e")]

    def test_non_entry_lines_are_skipped_and_never_joined(self):
        plan = "Here is the plan:\n\n1. **M1 - A**: a\n\nThat is all.\n"

        assert _parse_plan(plan) == [(1, "M1 - A", "a")]
        assert _parse_plan("1. A: a\n   more of a\n") == [(1, "A", "a")]

    def test_indented_numbered_lines_are_skipped(self):
        plan = "1. A: a\n  1. sub: s\n\t2. tab: t\n 3. one: o\n2. B: b\n"

        assert _parse_plan(plan) == [(1, "A", "a"), (2, "B", "b")]

    def test_entry_without_separator_or_text_is_kept(self):
        assert _parse_plan("4. Title only") == [(4, "Title only", "")]
        assert _parse_plan("5. ") == [(5, "", "")]

    def test_nothing_parseable(self):
        assert _parse_plan("") == []
        assert _parse_plan("No list here.") == []

    def test_ordinal_pattern(self):
        assert engineering._PLAN_ORDINAL_RE.pattern == r"^(\d+)\.\s+(.*)$"


def _render(plan_text="PLAN", contract_excerpt=""):
    """Return the human content rendered for one fixed milestone."""
    return LSEAgent()._render_milestone_prompt(
        3, "T", "D", plan_text, contract_excerpt
    )[1]


class TestPromptContract:
    def test_equals_the_contract_literal(self):
        assert engineering._PROMPT_CONTRACT == PROMPT_CONTRACT

    def test_precedence_rule_literal(self):
        assert engineering._PRECEDENCE_RULE == PRECEDENCE_RULE

    def test_rendered_content_carries_headers_and_bodies(self):
        content = _render()

        for header in (
            "VERBATIM FIDELITY (CRITICAL)",
            "AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
            "BINARY PROHIBITION SURFACES (CRITICAL)",
            "ENUMERATION-ARITY PRESERVATION (CRITICAL)",
        ):
            assert f"## {header}\n\n" in content
        for body in (
            "exception class names",
            "amendment provenance",
            "rejected alternative",
            *(surface for surface, _ in ARITY_SURFACES),
        ):
            assert body in content

    @pytest.mark.parametrize("surface, second_half", ARITY_SURFACES)
    def test_arity_surface_line(self, surface, second_half):
        lines = [
            line
            for line in engineering._PROMPT_CONTRACT.splitlines()
            if line.startswith("- ") and surface in line
        ]

        assert len(lines) == 1
        assert second_half in lines[0]

    def test_rendered_content_ends_with_the_contract(self):
        assert _render().endswith(engineering._PROMPT_CONTRACT)


class TestRenderMilestonePrompt:
    def test_signature(self):
        signature = inspect.signature(LSEAgent._render_milestone_prompt)

        assert list(signature.parameters) == [
            "self",
            "milestone_num",
            "title",
            "description",
            "plan_text",
            "contract_excerpt",
        ]
        assert signature.parameters["contract_excerpt"].default == ""

    def test_assembled_literal_with_excerpt(self):
        content = _render("PLAN", "EXCERPT")

        assert content == PROMPT_HEAD + CONTRACT_BLOCK + PROMPT_TAIL

    def test_assembled_literal_without_excerpt(self):
        content = _render("PLAN", "")

        assert content == PROMPT_HEAD + PROMPT_TAIL

    def test_plan_header_is_not_counted_against_the_contract_or_deduped(self):
        header = "## VERBATIM FIDELITY (CRITICAL)"

        content = _render(f"intro\n{header}\nbody")

        plan_section = content[: content.index("# Supplementary Context")]
        assert plan_section.count(header) == 1

    def test_system_element_is_the_loaded_persona(self):
        agent = LSEAgent()
        # A value no file holds: a lazy re-read could not return it.
        agent._persona = "sentinel persona"

        system, _ = agent._render_milestone_prompt(3, "T", "D", "PLAN")

        assert system == "sentinel persona"

    def test_no_file_access_and_no_llm_call(self):
        agent = LSEAgent()
        refuse = AssertionError("file access")

        with (
            patch.object(Path, "read_text", side_effect=refuse),
            patch.object(Path, "write_text", side_effect=refuse),
            patch("builtins.open", side_effect=refuse),
        ):
            result = agent._render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")

        assert isinstance(result, tuple)
        assert len(result) == 2
        agent._llm.generate.assert_not_called()


class TestTagPatterns:
    def test_produces_tag_pattern(self):
        pattern = engineering._PRODUCES_TAG_RE

        assert pattern.pattern == r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"
        assert pattern.sub("", "x @" "produces: SD-03/x[1] y") == "x y"

    def test_other_patterns(self):
        assert engineering._WRAPPED_PRODUCES_TAG_RE.pattern == (
            r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
        )
        assert engineering._PARENTHESIZED_TAGS_RE.pattern == (
            r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)"
        )
        assert engineering._EMPTY_LIST_ITEM_RE.pattern == (
            r"^\s*(?:[-*+]|\d+\.)?\s*$"
        )


class TestStripProducesTags:
    def test_text_without_a_tag_is_untouched(self):
        text = "-\n  keep  \n\n"

        assert _strip_produces_tags(text) == text

    def test_orphan_list_items_are_dropped(self):
        text = f"keep\n- {PRODUCES} SD-01/a\n1. {PRODUCES} SD-02/b\nend"

        assert _strip_produces_tags(text) == "keep\nend"

    def test_dropped_last_item_leaves_the_kept_line_ending(self):
        assert _strip_produces_tags(f"a\n- {PRODUCES} SD-01/a") == "a\n"

    def test_other_line_endings_are_kept(self):
        text = f"a {PRODUCES} SD-01/a\r\nb  \r\n"

        assert _strip_produces_tags(text) == "a\r\nb  \r\n"

    @pytest.mark.parametrize(
        "text, expected",
        [
            (f"a guard ({PRODUCES} SD-01/x). A default\n", "a guard. A default\n"),
            (f"call ({PRODUCES} A/b {PRODUCES} C/d), then\n", "call, then\n"),
            (f"x ({PRODUCES} A/b and more)\n", "x (and more)\n"),
            (f"f() (see 4) {PRODUCES} A/b\n", "f() (see 4)\n"),
            (f"keep\n   ({PRODUCES} A/b)\nend\n", "keep\nend\n"),
            (f"a guard ({PRODUCES} SD-01/x ). End\n", "a guard. End\n"),
            (
                f"a guard (\x60{PRODUCES} A/b\x60, \x60{PRODUCES} C/d\x60). End\n",
                "a guard. End\n",
            ),
        ],
    )
    def test_parenthesised_groups(self, text, expected):
        assert _strip_produces_tags(text) == expected

    def test_a_wrapped_tag_on_its_own_line_leaves_two_blank_lines(self):
        text = f"text\n{PRODUCES}\nSD-03/x.y\nmore"

        assert _strip_produces_tags(text) == "text\n\n\nmore"

    def test_the_list_marker_a_wrapped_tag_leaves_survives(self):
        text = f"- {PRODUCES}\nSD-03/x.y\nnext\n"

        assert _strip_produces_tags(text) == "-\n\nnext\n"

    def test_a_wrapped_tag_after_text_keeps_the_prescription(self):
        text = f"Keep the rule. {PRODUCES}\nSD-03/x.y\nnext\n"

        assert _strip_produces_tags(text) == "Keep the rule.\n\nnext\n"

    def test_a_closing_backtick_mention_survives(self):
        text = f"ends in \x60{PRODUCES}\x60\nNext words stay.\n"

        assert _strip_produces_tags(text) == text

    def test_a_mention_only_line_keeps_its_trailing_whitespace(self):
        text = f"ends in \x60{PRODUCES}\x60  \t\n{PRODUCES} SD-01/a\nend\n"

        assert _strip_produces_tags(text) == f"ends in \x60{PRODUCES}\x60  \t\nend\n"


class TestRenderStripsTags:
    def test_both_inputs_lose_produces_and_keep_incident(self):
        # Fixture A
        plan = (
            f"Plan rule stays. {PRODUCES} SD-01/plan-id {INCIDENT} cde-1-plan\n"
            f"{INCIDENT} cde-2-plan\n"
        )
        excerpt = (
            f"Contract rule stays. {PRODUCES} SD-02/excerpt-id "
            f"{INCIDENT} cde-3-excerpt\n"
        )

        content = _render(plan, excerpt)

        assert "@" "produces" not in content
        assert "SD-01/plan-id" not in content
        assert "SD-02/excerpt-id" not in content
        assert f"Plan rule stays. {INCIDENT} cde-1-plan\n" in content
        assert f"{INCIDENT} cde-2-plan\n" in content
        assert f"Contract rule stays. {INCIDENT} cde-3-excerpt\n" in content

    def test_wrapped_tag_in_the_excerpt_is_removed(self):
        # Fixture B
        excerpt = f"Wrapped rule stays. {PRODUCES}\nSD-03/wrapped-id\n"

        content = _render("PLAN", excerpt)

        assert "@" "produces" not in content
        assert "SD-03/wrapped-id" not in content
        assert "Wrapped rule stays." in content

    def test_closing_backtick_mention_in_the_excerpt_survives(self):
        # Fixture C
        mention = f"The marker is \x60{PRODUCES}\x60\nProse after it stays.\n"

        content = _render("PLAN", mention)

        assert mention in content

    def test_untagged_lines_keep_their_trailing_whitespace(self):
        # Fixture D
        fence = "```python\n        return 1   \n\t\tx = 2\t \n```\n"
        plan = f"Prose rule. {PRODUCES} SD-04/prose-id\n{fence}"

        content = _render(plan)

        assert content.startswith(f"# Directive Content\n\nProse rule.\n{fence}")


CONTRACT_TEXT = "Contract \N{SECTION SIGN}4.3.3 \N{EM DASH} a \N{RIGHTWARDS ARROW} b\n"
GOLDEN_TEXT = "1. **M1 - \N{SECTION SIGN}**: a \N{EM DASH} b \N{RIGHTWARDS ARROW} c\n"
EMBEDDED_BODY = "1. **M1 - Embedded**: the embedded scope"
EMBEDDED_DIRECTIVE = (
    "# Custom Task\n\n"
    "## Objective\n\nBuild the thing.\n\n"
    "## Distilled Wisdom (notes)\n\n"
    "### Golden Path\n\n"
    f"{EMBEDDED_BODY}\n\n"
    "### Pitfalls\n\nNone.\n"
)
PLAIN_DIRECTIVE = "# Custom Task\n\n## Objective\n\nBuild the thing.\n"
PLAN_TEXT = "1. **M1 - Generated**: a generated scope"


class TestDeriveStage65Sidecars:
    @staticmethod
    def _agent():
        agent = LSEAgent()
        agent._generate_plan = AsyncMock(return_value=PLAN_TEXT)
        return agent

    @staticmethod
    def _state(directive_path, directive=PLAIN_DIRECTIVE):
        return {
            "agent_name": "lse",
            "metadata": {"directive_path": str(directive_path)},
            "directive": directive,
        }

    @staticmethod
    def _sidecar(tmp_path, name, text):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    async def _derive(agent, state, caplog):
        with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
            return await agent._derive_stage65_sidecars(state)

    @staticmethod
    def _records(caplog):
        return [
            (record.levelno, record.getMessage())
            for record in caplog.records
            if record.name == "app.core.agents.engineering"
        ]

    def test_sd_class_pattern(self):
        assert engineering._SD_CLASS_RE.pattern == r"^SD_\d+"

    def test_signature(self):
        method = LSEAgent._derive_stage65_sidecars

        assert inspect.iscoroutinefunction(method)
        assert list(inspect.signature(method).parameters) == ["self", "state"]

    async def test_missing_metadata_key_raises_value_error(self):
        state = {"agent_name": "lse", "directive": EMBEDDED_DIRECTIVE}

        with pytest.raises(ValueError):
            await self._agent()._derive_stage65_sidecars(state)

    @pytest.mark.parametrize(
        "extra", [{}, {"metadata": {}}, {"metadata": {"directive_path": ""}}]
    )
    async def test_an_absent_directive_path_raises_before_any_tier(
        self, extra, caplog
    ):
        agent = self._agent()
        state = {"agent_name": "lse", "directive": EMBEDDED_DIRECTIVE, **extra}
        refuse = AssertionError("filesystem access")

        with (
            patch.object(Path, "exists", side_effect=refuse),
            patch.object(Path, "read_text", side_effect=refuse),
            pytest.raises(ValueError),
        ):
            await self._derive(agent, state, caplog)

        assert self._records(caplog) == []
        agent._generate_plan.assert_not_awaited()

    @pytest.mark.parametrize(
        "stem, sidecars",
        [
            ("SD_01", [".golden.md", ".contract.md"]),
            ("custom_task", [".golden.md"]),
            ("SD_01", [".contract.md"]),
            ("custom_task", [".contract.md"]),
            (None, []),
        ],
    )
    async def test_missing_directive_key_raises_key_error(
        self, tmp_path, stem, sidecars, caplog
    ):
        agent = self._agent()
        state = {"agent_name": "lse", "metadata": {}}
        if stem:
            state["metadata"]["directive_path"] = str(tmp_path / f"{stem}.md")
        for suffix in sidecars:
            self._sidecar(tmp_path, f"{stem}{suffix}", GOLDEN_TEXT)

        with pytest.raises(KeyError, match="directive"):
            await self._derive(agent, state, caplog)

        assert self._records(caplog) == []
        agent._generate_plan.assert_not_awaited()

    async def test_tier_3_returns_both_sidecars_read_as_utf_8(
        self, tmp_path, monkeypatch, caplog
    ):
        agent = self._agent()
        contract = self._sidecar(tmp_path, "SD_01.contract.md", CONTRACT_TEXT)
        golden = self._sidecar(tmp_path, "SD_01.golden.md", GOLDEN_TEXT)
        reads = []
        read_text = Path.read_text

        def spy(path, *args, **kwargs):
            reads.append((path, args, kwargs))
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", spy)

        result = await self._derive(
            agent, self._state(tmp_path / "SD_01.md"), caplog
        )

        assert result == (CONTRACT_TEXT, GOLDEN_TEXT, GOLDEN_TEXT)
        # The locale may already be UTF-8, so the argument itself is checked.
        assert reads == [
            (contract, (), {"encoding": "utf-8"}),
            (golden, (), {"encoding": "utf-8"}),
        ]
        assert self._records(caplog) == [
            (logging.INFO, f"Stage 6.5: loaded contract sidecar {contract}."),
            (
                logging.INFO,
                f"Stage 6.5 Tier 3: routing on golden path sidecar {golden}.",
            ),
        ]
        agent._generate_plan.assert_not_awaited()

    async def test_tier_3_without_a_contract_logs_no_contract_line(
        self, tmp_path, caplog
    ):
        agent = self._agent()
        golden = self._sidecar(tmp_path, "SD_01.golden.md", GOLDEN_TEXT)

        result = await self._derive(
            agent, self._state(tmp_path / "SD_01.md"), caplog
        )

        assert result == ("", GOLDEN_TEXT, GOLDEN_TEXT)
        assert self._records(caplog) == [
            (
                logging.INFO,
                f"Stage 6.5 Tier 3: routing on golden path sidecar {golden}.",
            )
        ]

    async def test_tier_3_wins_over_an_embedded_golden_path(self, tmp_path, caplog):
        agent = self._agent()
        golden = self._sidecar(tmp_path, "custom_task.golden.md", GOLDEN_TEXT)
        state = self._state(tmp_path / "custom_task.md", EMBEDDED_DIRECTIVE)

        result = await self._derive(agent, state, caplog)

        assert result == ("", GOLDEN_TEXT, GOLDEN_TEXT)
        assert self._records(caplog) == [
            (
                logging.INFO,
                f"Stage 6.5 Tier 3: routing on golden path sidecar {golden}.",
            )
        ]
        agent._generate_plan.assert_not_awaited()

    @pytest.mark.parametrize("stem", ["custom_task", "SD-DOCS"])
    async def test_tier_4_returns_the_embedded_golden_path(
        self, tmp_path, stem, caplog
    ):
        agent = self._agent()
        state = self._state(tmp_path / f"{stem}.md", EMBEDDED_DIRECTIVE)

        result = await self._derive(agent, state, caplog)

        assert result == ("", "", EMBEDDED_BODY)
        assert self._records(caplog) == [
            (
                logging.INFO,
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in "
                f"{stem}.md.",
            )
        ]
        agent._generate_plan.assert_not_awaited()

    async def test_tier_4_keeps_the_contract_sidecar(self, tmp_path, caplog):
        agent = self._agent()
        contract = self._sidecar(tmp_path, "custom_task.contract.md", CONTRACT_TEXT)
        state = self._state(tmp_path / "custom_task.md", EMBEDDED_DIRECTIVE)

        result = await self._derive(agent, state, caplog)

        assert result == (CONTRACT_TEXT, "", EMBEDDED_BODY)
        assert self._records(caplog)[0] == (
            logging.INFO,
            f"Stage 6.5: loaded contract sidecar {contract}.",
        )
        agent._generate_plan.assert_not_awaited()

    @pytest.mark.parametrize("stem", ["custom_task", "SD-DOCS"])
    async def test_tier_5_generates_a_plan(self, tmp_path, stem, caplog):
        agent = self._agent()
        state = self._state(tmp_path / f"{stem}.md")

        result = await self._derive(agent, state, caplog)

        assert result == ("", "", PLAN_TEXT)
        assert self._records(caplog) == [
            (
                logging.INFO,
                f"Stage 6.5 Tier 5: no golden path for {stem}.md; generating a plan.",
            )
        ]
        agent._generate_plan.assert_awaited_once_with(state)

    async def test_tier_5_keeps_the_contract_sidecar(self, tmp_path, caplog):
        agent = self._agent()
        contract = self._sidecar(tmp_path, "custom_task.contract.md", CONTRACT_TEXT)
        state = self._state(tmp_path / "custom_task.md")

        result = await self._derive(agent, state, caplog)

        assert result == (CONTRACT_TEXT, "", PLAN_TEXT)
        assert self._records(caplog)[0] == (
            logging.INFO,
            f"Stage 6.5: loaded contract sidecar {contract}.",
        )
        agent._generate_plan.assert_awaited_once_with(state)

    async def test_tier_5_line_is_logged_before_the_plan_is_generated(
        self, tmp_path, caplog
    ):
        agent = self._agent()
        seen_before_call = []

        async def generate_plan(state):
            seen_before_call.extend(self._records(caplog))
            return PLAN_TEXT

        agent._generate_plan = generate_plan

        await self._derive(agent, self._state(tmp_path / "custom_task.md"), caplog)

        assert seen_before_call == [
            (
                logging.INFO,
                "Stage 6.5 Tier 5: no golden path for custom_task.md; "
                "generating a plan.",
            )
        ]

    @pytest.mark.parametrize(
        "section",
        [
            "## Distilled Wisdom\n### Golden Path\n",
            "## Distilled Wisdom\n### Golden Path\n \n\t\n### Pitfalls\nx\n",
        ],
    )
    async def test_an_empty_golden_path_falls_through_to_tier_5(
        self, tmp_path, section
    ):
        agent = self._agent()
        state = self._state(tmp_path / "custom_task.md", PLAIN_DIRECTIVE + section)

        result = await agent._derive_stage65_sidecars(state)

        assert result == ("", "", PLAN_TEXT)
        agent._generate_plan.assert_awaited_once_with(state)

    async def test_d3_raises_after_the_contract_and_before_any_tier_line(
        self, tmp_path, caplog
    ):
        agent = self._agent()
        contract = self._sidecar(tmp_path, "SD_01.contract.md", CONTRACT_TEXT)
        state = self._state(tmp_path / "SD_01.md", EMBEDDED_DIRECTIVE)

        with pytest.raises(RuntimeError) as raised:
            await self._derive(agent, state, caplog)

        assert "SD_01.golden.md" in str(raised.value)
        assert "Framework Architect close packet" in str(raised.value)
        assert self._records(caplog) == [
            (logging.INFO, f"Stage 6.5: loaded contract sidecar {contract}.")
        ]
        agent._generate_plan.assert_not_awaited()

    async def test_d3_raises_with_neither_sidecar(self, tmp_path, caplog):
        agent = self._agent()

        with pytest.raises(RuntimeError) as raised:
            await self._derive(agent, self._state(tmp_path / "SD_01.md"), caplog)

        assert "SD_01.golden.md" in str(raised.value)
        assert "Framework Architect close packet" in str(raised.value)
        assert self._records(caplog) == []
        agent._generate_plan.assert_not_awaited()

    async def test_d3_ignores_a_stray_frozen_sidecar(self, tmp_path):
        agent = self._agent()
        self._sidecar(tmp_path, "SD_01.frozen.md", GOLDEN_TEXT)
        state = self._state(tmp_path / "SD_01.md", EMBEDDED_DIRECTIVE)

        with pytest.raises(RuntimeError) as raised:
            await agent._derive_stage65_sidecars(state)

        assert "SD_01.golden.md" in str(raised.value)
        assert "Framework Architect close packet" in str(raised.value)
        agent._generate_plan.assert_not_awaited()

    async def test_a_path_in_the_directive_key_is_read_as_content(
        self, tmp_path, monkeypatch
    ):
        agent = self._agent()
        other = self._sidecar(tmp_path, "other_task.md", EMBEDDED_DIRECTIVE)
        state = self._state(tmp_path / "custom_task.md", str(other))
        path_spy = MagicMock(side_effect=Path)
        monkeypatch.setattr(engineering, "Path", path_spy)

        result = await agent._derive_stage65_sidecars(state)

        assert result == ("", "", PLAN_TEXT)
        agent._generate_plan.assert_awaited_once_with(state)
        built_from = [arg for call in path_spy.call_args_list for arg in call.args]
        assert str(other) not in built_from

    async def test_the_directive_file_is_never_read_for_its_text(self, tmp_path):
        agent = self._agent()
        directive_path = self._sidecar(tmp_path, "custom_task.md", PLAIN_DIRECTIVE)
        state = self._state(directive_path, EMBEDDED_DIRECTIVE)

        with patch.object(
            Path, "read_text", side_effect=AssertionError("file read")
        ):
            result = await agent._derive_stage65_sidecars(state)

        assert result == ("", "", EMBEDDED_BODY)
        agent._generate_plan.assert_not_awaited()

    async def test_legacy_path_as_directive_routes_on_the_metadata_path(
        self, tmp_path
    ):
        agent = self._agent()
        directive_path = self._sidecar(
            tmp_path, "custom_task.md", EMBEDDED_DIRECTIVE
        )
        self._sidecar(tmp_path, "custom_task.golden.md", GOLDEN_TEXT)
        state = self._state(directive_path, str(directive_path))

        result = await agent._derive_stage65_sidecars(state)

        assert result == ("", GOLDEN_TEXT, GOLDEN_TEXT)
        agent._generate_plan.assert_not_awaited()


# --- Stage 6.5 scoping and partition -----------------------------------------

FALLBACK_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one \N{EM DASH} add coverage maps to the golden path "
    "to enable scoping."
)
UNCOVERED_DEBUG = (
    "Stage 6.5: plan entries {} carry no coverage map and are generated from plan "
    "context alone."
)
SECTION = "\N{SECTION SIGN}"
EN = "\N{EN DASH}"
EM = "\N{EM DASH}"


def _scope(golden, plan_entries=None, contract="contract"):
    return LSEAgent()._compute_scope_map(plan_entries, contract, golden)


def _scope_logged(caplog, golden, plan_entries=None, contract="contract"):
    """Return the scope map and the module's ``(level, message)`` records."""
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="app.core.agents.engineering"):
        result = _scope(golden, plan_entries, contract)
    records = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "app.core.agents.engineering"
    ]
    return result, records


def _bullet_ids(payload):
    """Return what ``payload`` adds after the one global section, 99."""
    golden = f"**Global sections:** {SECTION}99\n1. B (Covers Contract {payload})\n"
    head, *ids = _scope(golden)[1]
    assert head == "99"
    return ids


class TestMaskCode:
    def test_fence_lines_are_blanked(self):
        masked = engineering._mask_code("## 1 A\n```\n## 2 B\n```\n")

        assert masked == "## 1 A\n   \n      \n   \n"

    def test_unterminated_fence_masks_to_end_of_text(self):
        masked = engineering._mask_code("## 1 A\n```\n## 2 B\n")

        assert masked == "## 1 A\n   \n      \n"

    def test_indented_and_longer_fences_toggle(self):
        text = "  ````python\nx\n  ````\ny"

        assert engineering._mask_code(text) == " " * 12 + "\n \n" + " " * 6 + "\ny"

    def test_tilde_is_not_a_fence(self):
        text = "~~~\n## 2 B\n~~~\n"

        assert engineering._mask_code(text) == text

    def test_inline_spans_are_blanked_within_a_line_only(self):
        text = "a `b` c ``d`` e\r\nopen ` here\nthen ` there"

        masked = engineering._mask_code(text)

        assert masked == "a     c       e\r\nopen ` here\nthen ` there"
        assert len(masked) == len(text)


class TestSectionTokenizer:
    def test_ranges_are_expanded_and_repeats_kept(self):
        payload = f"{SECTION}2 + {SECTION}1-{SECTION}2, {SECTION}2"

        assert engineering._tokenize_section_list(payload) == ["2", "1", "2", "2"]

    def test_section_id_is_a_whole_match(self):
        assert engineering._SECTION_ID_RE.fullmatch("04")
        assert engineering._SECTION_ID_RE.fullmatch("4.1 re") is None
        assert engineering._SECTION_ID_RE.fullmatch("4.x") is None

    def test_prescribed_patterns(self):
        assert engineering._FENCE_RE.pattern == r"^\s*`{3,}"
        assert engineering._INLINE_CODE_RE.pattern == r"(`+)([^`]*)\1"
        assert (
            engineering._COVERAGE_MAP_RE.pattern
            == r"\(Covers Contract\s+([^)]+)\)"
        )
        assert engineering._GOLDEN_BULLET_RE.pattern == r"^(\d+)\.\s"
        assert (
            engineering._GLOBAL_SECTIONS_RE.pattern
            == r"^\*\*Global sections:\*\*[ \t]*(\S.*)$"
        )
        assert engineering._GLOBAL_SECTIONS_RE.flags & re.MULTILINE
        assert engineering._RANGE_DASH_RE.pattern == f"[-{EN}{EM}]"
        assert engineering._SECTION_SEPARATOR_RE.pattern == r"[+,]"
        assert (
            engineering._SECTION_TOKEN_RE.pattern == SECTION + r"?\d+(?:\.\d+)*"
        )
        assert engineering._SECTION_ID_RE.pattern == r"\d+(?:\.\d+)*"


class TestComputeScopeMapActivation:
    def test_signature(self):
        method = LSEAgent._compute_scope_map

        assert not inspect.iscoroutinefunction(method)
        assert list(inspect.signature(method).parameters) == [
            "self",
            "plan_entries",
            "contract_text",
            "golden_text",
        ]

    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(self, contract, caplog):
        golden = "**Global sections:** \N{SECTION SIGN}1\n1. A (Covers Contract 2)\n"

        result, records = _scope_logged(caplog, golden, [(5, "t", "d")], contract)

        assert result == {}
        assert records == []

    def test_empty_contract_with_a_map_and_no_header_does_not_raise(self):
        assert _scope("1. A (Covers Contract 2)\n", contract="") == {}

    def test_no_coverage_maps_falls_back_with_verbatim_warning(self, caplog):
        golden = "**Global sections:** 1\n1. A plain bullet\n"

        result, records = _scope_logged(caplog, golden, [(1, "t", "d")])

        assert result == {}
        assert records == [(logging.WARNING, FALLBACK_WARNING)]

    def test_a_marker_with_no_payload_is_no_coverage_map(self, caplog):
        result, records = _scope_logged(caplog, "1. A (Covers Contract )\n")

        assert result == {}
        assert records == [(logging.WARNING, FALLBACK_WARNING)]

    def test_missing_global_sections_header_raises(self):
        with pytest.raises(RuntimeError, match="Global sections"):
            _scope("1. A (Covers Contract 2)\n")

    @pytest.mark.parametrize(
        "header",
        [
            "**Global sections:**",
            "**Global sections:**  ",
            f"**Global sections:** `{SECTION}1`",
        ],
    )
    def test_a_header_without_a_payload_on_its_line_raises(self, header):
        with pytest.raises(RuntimeError, match="Global sections"):
            _scope(f"{header}\n1. A (Covers Contract {SECTION}2)\n")

    def test_an_unowned_map_activates_scoping(self, caplog):
        golden = (
            "**Global sections:** 1\n(Covers Contract 2)\n1. A plain bullet\n"
        )

        result, records = _scope_logged(caplog, golden)

        assert result == {}
        assert [level for level, _ in records] == [logging.INFO]

    def test_an_unowned_map_without_a_header_raises(self):
        with pytest.raises(RuntimeError, match="Global sections"):
            _scope("(Covers Contract 2)\n1. A plain bullet\n")


class TestComputeScopeMapPartition:
    def test_each_milestone_holds_only_its_own_sections_and_the_globals(self):
        golden = (
            "**Global sections:** 1\n"
            "1. A (Covers Contract 4.1 + 4.2)\n"
            "2. B (Covers Contract 5.1)\n"
        )

        assert _scope(golden) == {1: ["1", "4.1", "4.2"], 2: ["1", "5.1"]}

    def test_globals_plus_separator_leads_every_list(self):
        golden = (
            f"**Global sections:** {SECTION}1 + {SECTION}2\n"
            f"1. A (Covers Contract {SECTION}5)\n"
            f"2. B (Covers Contract {SECTION}6)\n"
        )

        assert _scope(golden) == {1: ["1", "2", "5"], 2: ["1", "2", "6"]}

    def test_coverage_map_plus_and_comma_separators(self):
        payload = f"{SECTION}4.8.1 + {SECTION}4.8.2, {SECTION}4.10"

        assert _bullet_ids(payload) == ["4.8.1", "4.8.2", "4.10"]

    def test_plus_joins_a_plain_id_and_a_dash_range(self):
        payload = f"{SECTION}4.6 + {SECTION}4.7.1-4.7.3"

        assert _bullet_ids(payload) == ["4.6", "4.7.1", "4.7.2", "4.7.3"]

    def test_ranged_globals_header_leads_every_list(self):
        golden = (
            f"**Global sections:** {SECTION}1-{SECTION}3 + {SECTION}6\n"
            "1. A (Covers Contract 7)\n"
            "2. B (Covers Contract 8)\n"
        )

        assert _scope(golden) == {
            1: ["1", "2", "3", "6", "7"],
            2: ["1", "2", "3", "6", "8"],
        }

    def test_empty_chunks_contribute_no_id(self):
        golden = (
            f"**Global sections:** {SECTION}1 ++ , {SECTION}2 ,\n"
            f"1. B (Covers Contract {SECTION}4.3 ++ ,)"
        )

        assert _scope(golden) == {1: ["1", "2", "4.3"]}

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (f"{SECTION}4.7.1-4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{SECTION}4.7.1{EN}4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{SECTION}1-{SECTION}3", ["1", "2", "3"]),
            (f"{SECTION}4{EN}6", ["4", "5", "6"]),
            (f"{SECTION}4.7.1-3", ["4.7.1", "4.7.2", "4.7.3"]),
        ],
    )
    def test_range_expansion(self, payload, expected):
        assert _bullet_ids(payload) == expected

    def test_en_dash_separator(self):
        assert _bullet_ids(f"{SECTION}4{EN}6") == ["4", "5", "6"]

    def test_em_dash_separator(self):
        payload = f"{SECTION}4.7.1{EM}4.7.3"

        assert _bullet_ids(payload) == ["4.7.1", "4.7.2", "4.7.3"]

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (f"{SECTION}4.7-{SECTION}5.2", ["4.7", "5.2"]),
            (f"{SECTION}4-5.2", ["4", "5.2"]),
            (f"{SECTION}4-5.7", ["4", "5.7"]),
            (f"{SECTION}4.7.3-4.7.1", ["4.7.3", "4.7.1"]),
            (f"{SECTION}4.3.1-4.4", ["4.3.1", "4.4"]),
            (f"{SECTION}4.1-4.2-4.3", ["4.1", "4.2", "4.3"]),
            (f"{SECTION}4-", ["4"]),
            (f"{SECTION}2 {EM} always in scope", ["2", "always in scope"]),
            (f"see note {EM} later", ["see note", "later"]),
            (f"{SECTION}4.1 re-run", ["4.1 re", "run"]),
            (f"{SECTION}4.1{EN}{SECTION}", ["4.1", ""]),
        ],
    )
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(
        self, payload, expected
    ):
        assert _bullet_ids(payload) == expected

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(self):
        golden = (
            "**Global sections:** 9 + 1\n"
            "1. A (Covers Contract 4 + 1 + 2 + 4) and (Covers Contract 3 + 2)\n"
        )

        assert _scope(golden) == {1: ["9", "1", "4", "2", "3"]}

    def test_a_present_but_empty_marker_keeps_the_ordinal(self):
        golden = f"**Global sections:** {SECTION}1\n1. A (Covers Contract see note)"

        assert _scope(golden) == {1: ["1"]}

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(self):
        golden = "**Global sections:** 1\n1. A (Covers Contract 2 +\n   3)\n"

        assert engineering._COVERAGE_MAP_RE.search(golden) is not None
        assert _scope(golden) == {}

    def test_an_indented_numbered_line_is_a_continuation(self):
        golden = (
            "**Global sections:** 1\n"
            "1. **M1**\n"
            f"   continuation (Covers Contract {SECTION}4.1)\n"
            f"   2. indented (Covers Contract {SECTION}4.2)\n"
        )

        assert _scope(golden) == {1: ["1", "4.1", "4.2"]}

    def test_only_a_bullet_line_changes_the_owning_ordinal(self):
        golden = (
            f"**Global sections:** {SECTION}1\n"
            f"(Covers Contract {SECTION}9)\n"
            "1. First\n"
            f"   continued (Covers Contract {SECTION}2)\n"
            "## Heading\n"
            f"   more (Covers Contract {SECTION}3)\n"
            "2. No marker here\n"
            f"3. Third (Covers Contract {SECTION}4)\n"
        )

        assert _scope(golden) == {1: ["1", "2", "3"], 3: ["1", "4"]}

    def test_only_the_first_globals_header_is_read(self):
        golden = (
            f"**Global sections:** {SECTION}1\n"
            f"**Global sections:** {SECTION}9\n"
            f"1. B (Covers Contract {SECTION}2)"
        )

        assert _scope(golden) == {1: ["1", "2"]}


class TestComputeScopeMapMasking:
    def test_a_quoted_indented_map_is_ignored(self):
        golden = (
            "**Global sections:** 1\n"
            "1. A (Covers Contract 4.3) quoting `   2. indented "
            "(Covers Contract 4.2)`\n"
        )

        assert _scope(golden) == {1: ["1", "4.3"]}

    def test_a_backticked_only_map_falls_back(self, caplog):
        result, records = _scope_logged(caplog, "1. A `(Covers Contract 4.2)`\n")

        assert result == {}
        assert records == [(logging.WARNING, FALLBACK_WARNING)]

    def test_a_fenced_numbered_line_opens_no_bullet(self):
        golden = (
            "**Global sections:** 1\n"
            "1. A\n"
            "```\n"
            "2. example (Covers Contract 4.2)\n"
            "```\n"
            "   after (Covers Contract 4.3)\n"
        )

        assert _scope(golden) == {1: ["1", "4.3"]}

    def test_a_fenced_globals_line_is_not_the_header(self):
        golden = (
            "```\n"
            "**Global sections:** 9\n"
            "```\n"
            "**Global sections:** 1\n"
            "1. A (Covers Contract 2)\n"
        )

        assert _scope(golden) == {1: ["1", "2"]}

    def test_an_unpaired_backtick_does_not_mask_the_next_bullet(self):
        golden = (
            "**Global sections:** 1\n"
            "1. A stray ` (Covers Contract 2)\n"
            "2. B `code` (Covers Contract 3)\n"
        )

        assert _scope(golden) == {1: ["1", "2"], 2: ["1", "3"]}


class TestComputeScopeMapLogging:
    def test_logs_scope_map_summary(self, caplog):
        golden = (
            f"**Global sections:** {SECTION}1-{SECTION}3\n"
            "1. A (Covers Contract 4)\n"
            "2. B (Covers Contract 5)\n"
            "3. C\n"
        )

        _, records = _scope_logged(caplog, golden)

        assert records == [
            (
                logging.INFO,
                "Stage 6.5: computed a scope map for 2 milestone(s) over 3 "
                "global section(s).",
            )
        ]

    def test_logs_uncovered_plan_ordinals_in_plan_order(self, caplog):
        golden = "**Global sections:** 1\n2. B (Covers Contract 2)\n"
        plan = [(3, "t", "d"), (2, "t", "d"), (1, "t", "d")]

        _, records = _scope_logged(caplog, golden, plan)

        assert (logging.DEBUG, UNCOVERED_DEBUG.format("[3, 1]")) in records

    def test_a_fully_covered_plan_logs_no_uncovered_line(self, caplog):
        golden = "**Global sections:** 1\n1. A (Covers Contract 2)\n"

        _, records = _scope_logged(caplog, golden, [(1, "t", "d")])

        assert records
        assert not any("carry no coverage map" in text for _, text in records)

    @pytest.mark.parametrize(
        "plan",
        [None, [7, None, {"a": 1}], [(), ("x", "t"), "text", [None]]],
    )
    def test_plan_entries_are_read_tolerantly(self, plan, caplog):
        golden = "**Global sections:** 1\n1. A (Covers Contract 2)\n"

        result, records = _scope_logged(caplog, golden, plan)

        assert result == {1: ["1", "2"]}
        assert not any("carry no coverage map" in text for _, text in records)

    def test_only_an_int_ordinal_counts(self, caplog):
        golden = "**Global sections:** 1\n1. A (Covers Contract 2)\n"
        plan = [("2", "t", "d"), (2.0, "t", "d"), (3, "t", "d")]

        _, records = _scope_logged(caplog, golden, plan)

        assert (logging.DEBUG, UNCOVERED_DEBUG.format("[3]")) in records

    def test_plan_entries_never_filter_the_scope_map(self):
        golden = (
            "**Global sections:** 1\n"
            "1. A (Covers Contract 2)\n"
            "4. D (Covers Contract 3)\n"
        )

        assert set(_scope(golden, [(1, "t", "d")])) == {1, 4}


def test_scope_map_of_the_shipped_gate_golden():
    root = next(p for p in Path(__file__).resolve().parents if p.name == "modules")
    fixtures = root.parent / "blueprints" / "fixtures"
    golden = (fixtures / "SD_90_Gate_Golden.golden.md").read_text(encoding="utf-8")
    contract = (fixtures / "SD_90_Gate_Golden.contract.md").read_text(encoding="utf-8")

    result = _scope(golden, [(1, "Alpha", "a"), (2, "Beta", "b")], contract)

    assert result == {1: ["1", "2", "4.1"], 2: ["1", "2", "4.2"]}


# --- Stage 6.5 contract slicing ----------------------------------------------

SLICE_LOG = (
    "Stage 6.5: sliced {} scoped contract excerpt(s) from a {}-heading contract."
)
# Eight numbered headings, and one more inside a fence that must not count.
EIGHT_HEADINGS = (
    "## 1 A\na\n## 2 B\nb\n## 3 C\nc\n## 4 D\nd\n"
    "### 4.1 E\ne\n### 4.2 F\nf\n#### 4.2.1 G\ng\n## 5 H\nh\n"
    "```\n## 6 fenced\n```\n"
)


def _slice(scope_map, contract):
    return LSEAgent()._slice_to_excerpts(scope_map, contract)


def _slice_logged(caplog, scope_map, contract):
    """Return the excerpts and the module's ``(level, message)`` records."""
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
        result = _slice(scope_map, contract)
    records = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "app.core.agents.engineering"
    ]
    return result, records


class TestContractHeadingPattern:
    def test_pattern_literal_and_multiline_flag(self):
        pattern = engineering._CONTRACT_HEADING_RE

        assert pattern.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
        assert pattern.flags & re.MULTILINE

    def test_only_levels_two_to_four_with_bare_numbers(self):
        text = (
            "# 1 A\n## 2 B\n### 3.1 C\n#### 4.1.1 D\n##### 5 E\n"
            f"## {SECTION}6 F\n## Appendix\n"
        )

        matches = engineering._CONTRACT_HEADING_RE.findall(text)

        assert matches == [("##", "2"), ("###", "3.1"), ("####", "4.1.1")]


class TestSliceSpans:
    def test_an_empty_token_list_maps_to_empty_even_without_headings(self):
        assert _slice({7: []}, "Only prose, no numbered heading.\n") == {7: ""}

    def test_both_runs_of_a_duplicated_heading_id_are_kept(self):
        contract = "## 1 A\nfirst\n## 2 B\nb\n## 1 C\nsecond\n"

        assert _slice({1: ["1"]}, contract) == {
            1: "## 1 A\nfirst\n\n## 1 C\nsecond"
        }

    def test_an_unnumbered_heading_is_not_a_span_boundary(self):
        contract = (
            "## 4 E\ne\n## Appendix\nappendix body\n"
            "### Notes\nnotes body\n## 5 N\nn\n"
        )

        assert _slice({1: ["4"]}, contract) == {
            1: "## 4 E\ne\n## Appendix\nappendix body\n### Notes\nnotes body"
        }

    def test_ancestor_intro_included_without_unlisted_siblings(self):
        contract = (
            "## 4 Design\nfour intro\n"
            "### 4.1 Unlisted\nfour-one body\n"
            "### 4.3 Engine\nthree intro\n"
            "#### 4.3.4 Scoping\nscoping intro\n"
            "### Notes\nnotes body\n"
            "#### 4.3.4.1 Partition\npartition body\n"
            "#### 4.3.4.2 Slicing\nslicing body\n"
            "#### 4.3.4.3 Wiring\nwiring body\n"
            "## 7 Gate\ngate intro\n"
            "### 7.2 Operator Gate\noperator body\n"
        )

        assert _slice({1: ["4.3.4.2"]}, contract) == {
            1: (
                "## 4 Design\nfour intro\n\n"
                "### 4.3 Engine\nthree intro\n"
                "#### 4.3.4 Scoping\nscoping intro\n"
                "### Notes\nnotes body\n\n"
                "#### 4.3.4.2 Slicing\nslicing body"
            )
        }

    def test_an_unlisted_ancestor_without_a_heading_adds_nothing(self):
        contract = "## 4 E\ne\n#### 4.3.4.2 L\nl\n"

        assert _slice({1: ["4.3.4.2"]}, contract) == {
            1: "## 4 E\ne\n#### 4.3.4.2 L\nl"
        }

    def test_a_same_level_child_ends_the_span(self):
        contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"

        assert _slice({1: ["4.3.4"]}, contract) == {1: "#### 4.3.4 A\na"}

    def test_a_deeper_child_stays_in_a_level_two_span(self):
        contract = "## 4 E\ne\n### 4.1 S\ns\n## 5 N\nn\n"

        assert _slice({1: ["4"]}, contract) == {1: "## 4 E\ne\n### 4.1 S\ns"}

    def test_a_chunk_loses_only_its_end_newlines(self):
        contract = "## 1 A\n    indented line\n\n\n## 2 B\nb\n"

        assert _slice({1: ["1"]}, contract) == {1: "## 1 A\n    indented line"}

    def test_overlapping_spans_merge_to_the_larger_end(self):
        contract = (
            "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n"
            "#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl\n## 7 G\ng\n"
        )

        assert _slice({1: ["4.3", "4.3.4.2"]}, contract) == {
            1: (
                "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n"
                "#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl"
            )
        }

    def test_abutting_spans_merge_and_gaps_join_with_a_blank_line(self):
        contract = "## 1 A\na\n## 2 B\nb\n## 3 C\nc\n## 4 D\nd\n"

        assert _slice({1: ["4", "2", "1", "2"]}, contract) == {
            1: "## 1 A\na\n## 2 B\nb\n\n## 4 D\nd"
        }

    def test_a_section_sign_and_whitespace_are_stripped_from_tokens(self):
        contract = "## 4 E\ne\n### 4.3 S\ns\n"

        assert _slice({1: [f" {SECTION} 4.3 "]}, contract) == {
            1: "## 4 E\ne\n### 4.3 S\ns"
        }


class TestSliceMasking:
    def test_a_masked_golden_token_never_has_to_resolve(self):
        contract = "## 4 E\ne\n### 4.3 S\ns\n"

        result = _slice({1: ["4.3"]}, contract)

        assert "### 4.3 S" in result[1]

    def test_a_heading_shaped_line_in_a_fence_is_ignored(self):
        contract = "## 1 A\na\n```\n## 2 fenced\n```\nafter fence\n## 3 C\nc\n"

        assert _slice({1: ["1"]}, contract) == {
            1: "## 1 A\na\n```\n## 2 fenced\n```\nafter fence"
        }
        with pytest.raises(RuntimeError):
            _slice({1: ["2"]}, contract)


class TestSliceScoping:
    def test_disjoint_coverage_maps_get_only_their_own_section(self):
        contract = (
            "## 4 R\nr\n### 4.1 A\nMARK_ALPHA\n### 4.2 B\nMARK_BETA\n"
        )

        result = _slice({1: ["4.1"], 2: ["4.2"]}, contract)

        assert "MARK_ALPHA" in result[1]
        assert "MARK_BETA" not in result[1]
        assert "MARK_BETA" in result[2]
        assert "MARK_ALPHA" not in result[2]

    @pytest.mark.parametrize("contract", [EIGHT_HEADINGS, "no headings\n"])
    def test_an_empty_scope_map_returns_an_empty_dict(self, contract):
        assert _slice({}, contract) == {}

    def test_the_shipped_gate_contract_is_scoped(self):
        root = next(p for p in Path(__file__).resolve().parents if p.name == "modules")
        fixtures = root.parent / "blueprints" / "fixtures"
        contract = (fixtures / "SD_90_Gate_Golden.contract.md").read_text(
            encoding="utf-8"
        )

        result = _slice({1: ["1", "2", "4.1"], 2: ["1", "2", "4.2"]}, contract)

        for ordinal, own, other in ((1, "ALPHA", "BETA"), (2, "BETA", "ALPHA")):
            assert "## 1. Project Goal" in result[ordinal]
            assert "GATE_MARK_GLOBAL" in result[ordinal]
            assert "## 4. Requirements" in result[ordinal]
            assert f"GATE_MARK_{own}" in result[ordinal]
            assert f"GATE_MARK_{other}" not in result[ordinal]
            assert "GATE_MARK_UNMAPPED" not in result[ordinal]


class TestSliceFailLoud:
    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", SECTION]])
    def test_an_unresolvable_token_raises(self, tokens, caplog):
        with pytest.raises(RuntimeError):
            _slice_logged(caplog, {1: tokens}, EIGHT_HEADINGS)

        assert not any("sliced" in record.getMessage() for record in caplog.records)

    def test_a_token_against_a_heading_less_contract_raises(self):
        with pytest.raises(RuntimeError):
            _slice({1: ["1"]}, "no headings\n")

    def test_a_later_unresolvable_token_aborts_the_whole_call(self):
        with pytest.raises(RuntimeError):
            _slice({1: ["1"], 2: ["4.99"], 3: ["2"]}, EIGHT_HEADINGS)


class TestSliceLogging:
    def test_an_empty_scope_map_still_logs_the_slice_count(self, caplog):
        result, records = _slice_logged(caplog, {}, EIGHT_HEADINGS)

        assert result == {}
        assert records == [(logging.INFO, SLICE_LOG.format(0, 8))]

    def test_logs_slice_summary(self, caplog):
        scope_map = {1: ["1"], 2: ["2"], 3: []}

        _, records = _slice_logged(caplog, scope_map, EIGHT_HEADINGS)

        assert records == [(logging.INFO, SLICE_LOG.format(3, 8))]

    def test_a_repeated_heading_id_is_counted_each_time(self, caplog):
        contract = "## 1 A\n## 1 B\n## 2 C\n"

        _, records = _slice_logged(caplog, {1: ["1"]}, contract)

        assert records == [(logging.INFO, SLICE_LOG.format(1, 3))]


FINALIZE_LOG = (
    "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s."
)
FRONT_DOOR = "path/to/SD_03a_Planning_Engine.md"
PLAN_FILE_NAME = "MILESTONE_PLAN_SD_03a_Planning_Engine.md"
# The golden's own numbers, which finalization replaces in the entries only.
GOLDEN_PLAN = "7. **M7 - First**: one\n9. **M9 - Second**: two\n"


class TestLSEAgent_finalize_plan:
    @pytest.fixture
    def project(self, tmp_path):
        return tmp_path / "project"

    @pytest.fixture
    def milestones(self, project):
        directory = project / ".ai" / "milestones"
        directory.mkdir(parents=True)
        return directory

    @staticmethod
    def _finalize(project, entries=None, plan_text=GOLDEN_PLAN):
        if entries is None:
            entries = [(7, "First", "one"), (9, "Second", "two")]
        return LSEAgent()._finalize_plan(entries, plan_text, str(project), FRONT_DOOR)

    @staticmethod
    def _touch(directory, *names):
        for name in names:
            (directory / name).write_text("x", encoding="utf-8")

    def test_signature(self):
        method = LSEAgent._finalize_plan

        assert not inspect.iscoroutinefunction(method)
        assert list(inspect.signature(method).parameters) == [
            "self",
            "plan_entries",
            "plan_text",
            "project_context",
            "directive_path",
        ]

    def test_empty_plan_raises_and_creates_no_directory(self, project):
        plan_text = "a" * 500 + "TAIL"

        with pytest.raises(RuntimeError) as raised:
            self._finalize(project, entries=[], plan_text=plan_text)

        assert str(raised.value) == (
            "Milestone plan parsing produced zero entries. Plan text may not match "
            "expected format. Raw plan text: " + "a" * 500
        )
        assert not (project / ".ai" / "milestones").exists()
        assert not project.exists()

    def test_a_missing_directory_is_created_and_numbering_starts_at_one(
        self, project
    ):
        assert self._finalize(project) == 1
        assert (project / ".ai" / "milestones" / PLAN_FILE_NAME).is_file()

    def test_an_empty_directory_starts_at_one(self, project, milestones):
        assert self._finalize(project) == 1

    def test_a_gap_is_not_filled(self, project, milestones):
        self._touch(milestones, "MILESTONE_1.md", "MILESTONE_2.md", "MILESTONE_4.md")

        assert self._finalize(project) == 5

    def test_entries_are_renumbered_in_place_as_tuples(self, project, milestones):
        self._touch(milestones, "MILESTONE_4.md")
        entries = [[7, "First", "one"], (9, "Second", "two")]
        original = entries

        result = self._finalize(project, entries=entries)

        assert type(result) is int
        assert result == 5
        assert entries is original
        assert entries == [(5, "First", "one"), (6, "Second", "two")]
        assert all(type(entry) is tuple for entry in entries)

    def test_an_earlier_plan_file_is_not_counted(self, project, milestones):
        self._touch(milestones, PLAN_FILE_NAME, "MILESTONE_PLAN_9.md")

        assert self._finalize(project) == 1

    def test_near_misses_are_ignored(self, project, milestones):
        self._touch(
            milestones,
            "MILESTONE_1.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
        )

        assert self._finalize(project) == 2

    def test_a_newline_terminated_name_is_ignored(self, project, milestones):
        self._touch(milestones, "MILESTONE_1.md", "MILESTONE_4.md\n")

        assert self._finalize(project) == 2

    def test_a_directory_named_like_a_milestone_still_moves_the_window(
        self, project, milestones
    ):
        (milestones / "MILESTONE_7.md").mkdir()

        assert self._finalize(project) == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(
        self, project, milestones
    ):
        link = milestones / "MILESTONE_7.md"
        link.symlink_to(milestones / "nowhere")
        assert link.is_symlink() and not link.exists()

        assert self._finalize(project) == 8

    @pytest.mark.parametrize(
        "names, expected",
        [
            (["MILESTONE_42.md"], 43),
            (["MILESTONE_1.md", "MILESTONE_12.md"], 13),
            (["MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3.md"], 4),
        ],
    )
    def test_the_number_is_the_whole_digit_run(
        self, project, milestones, names, expected
    ):
        self._touch(milestones, *names)

        assert self._finalize(project) == expected

    def test_only_the_canonical_directory_is_scanned(self, project, milestones):
        (project / "milestones").mkdir()
        self._touch(project / ".ai", "MILESTONE_9.md")
        self._touch(project / "milestones", "MILESTONE_9.md")

        assert self._finalize(project) == 1

    def test_the_plan_file_holds_the_original_text(self, project, milestones):
        self._touch(milestones, "MILESTONE_4.md")

        self._finalize(project)

        assert (milestones / PLAN_FILE_NAME).read_bytes() == GOLDEN_PLAN.encode()
        assert sorted(path.name for path in milestones.iterdir()) == [
            "MILESTONE_4.md",
            PLAN_FILE_NAME,
        ]

    def test_a_replan_overwrites_the_plan_file(self, project, milestones):
        self._finalize(project, plan_text="a much longer first plan text")

        self._finalize(project, plan_text="second")

        assert (milestones / PLAN_FILE_NAME).read_text(encoding="utf-8") == "second"
        assert [path.name for path in milestones.iterdir()] == [PLAN_FILE_NAME]

    def test_logs_one_info_record(self, project, milestones, caplog):
        self._touch(milestones, "MILESTONE_4.md")
        agent = LSEAgent()
        entries = [(7, "First", "one"), (9, "Second", "two")]

        with caplog.at_level(logging.INFO, logger="app.core.agents.engineering"):
            agent._finalize_plan(entries, GOLDEN_PLAN, project, FRONT_DOOR)

        records = [
            record
            for record in caplog.records
            if record.name == "app.core.agents.engineering"
        ]
        assert [(record.levelno, record.msg) for record in records] == [
            (logging.INFO, FINALIZE_LOG)
        ]
        assert records[0].getMessage() == FINALIZE_LOG % (
            2,
            5,
            milestones / PLAN_FILE_NAME,
        )

    def test_the_model_is_not_called(self, project, create_client):
        self._finalize(project)

        create_client.return_value.generate.assert_not_called()


REMEDY = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
NO_ACCEPTANCE = "no 'Acceptance Criteria' section"
NO_VERIFICATION = "no 'Verification' section"
SINGLE_LINE = "entire body is a single line (a container repr?)"
ATTEMPT_LOG = "Milestone %d generation attempt %d of %d failed: %s"
VALID_MILESTONE = "## Acceptance Criteria\n1. Done.\n\n## Verification\nRun the tests."
PROMPT = ("SYSTEM", "HUMAN")


def _incomplete(num, *problems):
    return (
        f"Milestone {num} generation is structurally incomplete "
        f"({'; '.join(problems)}). Remedy: {REMEDY}."
    )


def _exhausted(num, reason, out, reasoning, content):
    return (
        f"Milestone {num} generation exhausted the output budget "
        f"(finish_reason={reason}): {out} output tokens = {reasoning} reasoning + "
        f"{content} content, against max_output_tokens=65536"
    )


def _response(text=VALID_MILESTONE, finish_reason="STOP", out=10, reasoning=4):
    return LLMResult(
        text=text,
        finish_reason=finish_reason,
        output_tokens=out,
        reasoning_tokens=reasoning,
    )


def _agent(*outcomes):
    """Return an agent whose model yields ``outcomes`` in order."""
    agent = LSEAgent()
    agent._llm.generate = AsyncMock(side_effect=list(outcomes))
    return agent


def _warnings(caplog):
    return [
        record
        for record in caplog.records
        if record.name == "app.core.agents.engineering"
        and record.levelno == logging.WARNING
    ]


class TestRaiseIfMilestoneIncomplete:
    @staticmethod
    def _message(content, num=4):
        with pytest.raises(RuntimeError) as raised:
            LSEAgent()._raise_if_milestone_incomplete(num, content)
        assert type(raised.value) is RuntimeError
        return str(raised.value)

    def test_a_complete_milestone_passes(self):
        agent = LSEAgent()

        assert agent._raise_if_milestone_incomplete(4, VALID_MILESTONE) is None

    def test_missing_only_verification(self):
        message = self._message("## Acceptance Criteria\n1. Done.\n", num=14)

        assert message == _incomplete(14, NO_VERIFICATION)
        assert engineering._MILESTONE_TRUNCATION_REMEDY == REMEDY

    def test_all_four_problems_in_order(self):
        assert self._message("cut off") == _incomplete(
            4,
            NO_ACCEPTANCE,
            NO_VERIFICATION,
            "last line ends mid-line: 'cut off'",
            SINGLE_LINE,
        )

    def test_section_names_are_exact_case(self):
        message = self._message("# T\nacceptance criteria\nverification.\n")

        assert message == _incomplete(4, NO_ACCEPTANCE, NO_VERIFICATION)

    def test_two_complete_lines_pass(self):
        content = "Acceptance Criteria\nVerification.\n"

        assert LSEAgent()._raise_if_milestone_incomplete(4, content) is None

    @pytest.mark.parametrize("content", ["", "  \n\t\n"])
    def test_an_empty_body_is_not_a_single_line(self, content):
        assert self._message(content) == _incomplete(
            4, NO_ACCEPTANCE, NO_VERIFICATION, "last line ends mid-line: ''"
        )

    def test_the_quoted_line_is_the_right_stripped_tail(self):
        tail = "x" * 70 + " and then"

        message = self._message(f"Acceptance Criteria\nVerification\n{tail}  \n\n")

        assert f"last line ends mid-line: {tail[-60:]!r}" in message

    def test_a_trailing_table_row_passes(self):
        content = f"{VALID_MILESTONE}\n| a.py | engine |  \n\n"

        assert LSEAgent()._raise_if_milestone_incomplete(4, content) is None

    def test_an_unclosed_table_row_raises(self):
        message = self._message(f"{VALID_MILESTONE}\n| a.py | engi")

        assert message == _incomplete(
            4, "last line ends mid-line: '| a.py | engi'"
        )

    def test_a_one_line_container_repr_raises(self):
        message = self._message("['Acceptance Criteria', 'Verification']")

        assert message == _incomplete(4, SINGLE_LINE)

    @pytest.mark.parametrize("ending", engineering._COMPLETE_LINE_ENDINGS)
    def test_every_complete_line_ending_passes(self, ending):
        content = f"Acceptance Criteria\nVerification{ending}"

        assert LSEAgent()._raise_if_milestone_incomplete(4, content) is None

    def test_the_line_endings_are_not_widened(self):
        assert engineering._COMPLETE_LINE_ENDINGS == (
            ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|",
        )  # fmt: skip


class TestRaiseIfOutputBudgetExhausted:
    @pytest.mark.parametrize("finish_reason", ["MAX_TOKENS", "LENGTH"])
    def test_a_ceiling_reason_raises_naming_the_split(self, finish_reason):
        result = _response(finish_reason=finish_reason, out=900, reasoning=600)

        with pytest.raises(_NoRetryError) as raised:
            LSEAgent()._raise_if_output_budget_exhausted(12, result)

        assert str(raised.value) == _exhausted(12, finish_reason, 900, 600, 300)

    def test_zero_counts(self):
        result = _response(finish_reason="MAX_TOKENS", out=0, reasoning=0)

        with pytest.raises(_NoRetryError) as raised:
            LSEAgent()._raise_if_output_budget_exhausted(12, result)

        assert "0 output tokens = 0 reasoning + 0 content" in str(raised.value)

    def test_the_reason_is_upper_cased(self):
        result = _response(finish_reason="max_tokens")

        with pytest.raises(_NoRetryError) as raised:
            LSEAgent()._raise_if_output_budget_exhausted(12, result)

        assert "(finish_reason=MAX_TOKENS)" in str(raised.value)

    @pytest.mark.parametrize("finish_reason", [None, "STOP", ""])
    def test_any_other_reason_is_a_no_op(self, finish_reason):
        result = _response(finish_reason=finish_reason, out=1, reasoning=0)

        assert LSEAgent()._raise_if_output_budget_exhausted(12, result) is None


class TestGenerateWithRetry:
    def test_no_retry_error_is_a_module_level_runtime_error(self):
        error = vars(engineering)["_NoRetryError"]

        assert issubclass(error, RuntimeError)
        assert error.__qualname__ == "_NoRetryError"

    async def test_returns_the_stripped_content_of_one_call(self, caplog):
        agent = _agent(_response(f"```markdown\n{VALID_MILESTONE}\n```"))

        content = await agent._generate_with_retry(PROMPT, 4)

        assert content == VALID_MILESTONE
        agent._llm.generate.assert_awaited_once_with("SYSTEM", "HUMAN")
        assert _warnings(caplog) == []

    async def test_success_writes_no_file(self, tmp_path, monkeypatch):
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.chdir(empty)

        await _agent(_response())._generate_with_retry(PROMPT, 4)

        assert list(empty.iterdir()) == []

    async def test_a_stop_flake_recovers_on_the_third_attempt(self, caplog):
        agent = _agent(_response("cut off"), _response("cut off"), _response())

        assert await agent._generate_with_retry(PROMPT, 4) == VALID_MILESTONE
        assert agent._llm.generate.await_count == 3
        assert len(_warnings(caplog)) == 2

    async def test_terminal_failure_and_warning_arithmetic(self, caplog):
        agent = _agent(*[_response("cut off")] * 3)
        last_error = _incomplete(
            4,
            NO_ACCEPTANCE,
            NO_VERIFICATION,
            "last line ends mid-line: 'cut off'",
            SINGLE_LINE,
        )

        with pytest.raises(RuntimeError) as raised:
            await agent._generate_with_retry(PROMPT, 4)

        assert str(raised.value) == (
            "Milestone 4 generation failed on all 3 attempts. "
            f"Last error: {last_error}"
        )
        assert agent._llm.generate.await_count == 3
        assert "attempt 1 of 3 failed:" in caplog.text
        assert [record.msg for record in _warnings(caplog)] == [ATTEMPT_LOG] * 3
        assert [record.getMessage() for record in _warnings(caplog)] == [
            ATTEMPT_LOG % (4, attempt, 3, last_error) for attempt in (1, 2, 3)
        ]

    async def test_general_runtime_error_is_preserved(self, caplog):
        agent = _agent(*[RuntimeError("boom")] * 3)

        with pytest.raises(RuntimeError) as raised:
            await agent._generate_with_retry(PROMPT, 4)

        assert str(raised.value) == (
            "Milestone 4 generation failed on all 3 attempts. Last error: boom"
        )
        assert len(_warnings(caplog)) == 3

    async def test_max_tokens_is_never_retried(self, caplog):
        agent = _agent(
            _response(finish_reason="MAX_TOKENS", out=65536, reasoning=60000),
            _response(),
        )

        with pytest.raises(_NoRetryError) as raised:
            await agent._generate_with_retry(PROMPT, 14)

        assert str(raised.value) == _exhausted(14, "MAX_TOKENS", 65536, 60000, 5536)
        assert agent._llm.generate.await_count == 1
        assert _warnings(caplog) == []

    @pytest.mark.parametrize("finish_reason", ["MAX_TOKENS", "LENGTH"])
    async def test_the_ceiling_is_checked_before_completeness(
        self, finish_reason, caplog
    ):
        agent = _agent(
            _response("cut off", finish_reason=finish_reason, out=5, reasoning=2),
            _response(),
        )

        with pytest.raises(_NoRetryError) as raised:
            await agent._generate_with_retry(PROMPT, 4)

        assert f"(finish_reason={finish_reason})" in str(raised.value)
        assert agent._llm.generate.await_count == 1
        assert _warnings(caplog) == []

    async def test_a_fence_strip_failure_is_retried_even_on_max_tokens(
        self, monkeypatch, caplog
    ):
        real_strip = engineering.strip_markdown_fences

        def strip(text):
            if text == "BAD":
                raise ValueError("strip failed")
            return real_strip(text)

        monkeypatch.setattr(engineering, "strip_markdown_fences", strip)
        agent = _agent(_response("BAD", finish_reason="MAX_TOKENS"), _response())

        assert await agent._generate_with_retry(PROMPT, 4) == VALID_MILESTONE
        assert agent._llm.generate.await_count == 2
        assert len(_warnings(caplog)) == 1

    @pytest.mark.parametrize(
        "error_type",
        [
            httpx.RemoteProtocolError,
            httpx.ReadTimeout,
            httpx.ConnectError,
            ConnectionError,
            TimeoutError,
        ],
    )
    async def test_a_transport_failure_is_retried(self, error_type, caplog):
        agent = _agent(error_type("dropped"), _response())

        assert await agent._generate_with_retry(PROMPT, 4) == VALID_MILESTONE
        assert agent._llm.generate.await_count == 2
        assert len(_warnings(caplog)) == 1

    async def test_repeated_disconnects_are_terminal(self, caplog):
        text = "Server disconnected without sending a response."
        agent = _agent(*[httpx.RemoteProtocolError(text)] * 3)

        with pytest.raises(RuntimeError) as raised:
            await agent._generate_with_retry(PROMPT, 4)

        assert str(raised.value).endswith(f"Last error: {text}")
        assert len(_warnings(caplog)) == 3

    async def test_any_other_exception_propagates_at_once(self, caplog):
        agent = _agent(KeyError("missing"), _response())

        with pytest.raises(KeyError):
            await agent._generate_with_retry(PROMPT, 4)

        assert agent._llm.generate.await_count == 1
        assert _warnings(caplog) == []

    async def test_a_transport_retry_does_not_reopen_the_ceiling(self):
        agent = _agent(
            httpx.ConnectError("dropped"),
            _response(finish_reason="MAX_TOKENS"),
            _response(),
        )

        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(PROMPT, 4)

        assert agent._llm.generate.await_count == 2


# --- Warning sweeps and carried text ------------------------------------------

HEADING = "## Carried from the directive"
PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs. Each numbered case below "
    "is a test of every clause it states; a line above that names a case by number "
    "points to it and does not restate it."
)
TICK = "\x60"
REGEX_WARNING = (
    "The @produces strip alters a regex literal before the planner sees it "
    "(write it as two adjacent literals): "
)
SPAN_WARNING = (
    "The @produces strip alters a code span before the planner sees it (keep the "
    "tag outside the span, or split the marker into two adjacent literals): "
)
HEADING_WARNING = (
    "Milestone {}: the planner's output holds the heading "
    "'## Carried from the directive' at line {}; the {} line(s) from there on were "
    "dropped (only the engine writes that heading)."
)
# The literal as the sweep reports it: the match ends at the closing quote.
CUT_LITERAL = 're.compile(r"' + PRODUCES + r'\s*\S+"'


def _messages(caplog):
    return [record.getMessage() for record in _warnings(caplog)]


def _window(tmp_path, *contents, start=1):
    """Write a milestone window; ``None`` leaves a gap and ``...`` a directory."""
    directory = tmp_path / ".ai" / "milestones"
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for offset, content in enumerate(contents):
        path = directory / f"MILESTONE_{start + offset}.md"
        if content is Ellipsis:
            path.mkdir()
        elif isinstance(content, bytes):
            path.write_bytes(content)
        elif content is not None:
            path.write_text(content, encoding="utf-8")
        paths.append(path)
    return paths


def _entries(count):
    return [(n, "T", "D") for n in range(count)]


def _read_failures(caplog):
    return [
        record.args[0]
        for record in _warnings(caplog)
        if record.msg == "Could not read %s for the warning sweep: %s"
    ]


class TestRunMilestonePathsAndReaders:
    def test_window_is_unresolved_and_ordered(self):
        paths = LSEAgent()._run_milestone_paths(_entries(2), 6, "relative/root")

        assert paths == [
            Path("relative/root/.ai/milestones/MILESTONE_6.md"),
            Path("relative/root/.ai/milestones/MILESTONE_7.md"),
        ]

    def test_the_two_readers_differ_only_by_the_carried_section(self, tmp_path):
        text = f"plan\n\n{HEADING}\n\ncarried\n"
        path = _window(tmp_path, text)[0]

        assert engineering._read_for_sweep(path) == "plan\n"
        assert engineering._read_whole_for_sweep(path) == text

    @pytest.mark.parametrize(
        "reader", ["_read_for_sweep", "_read_whole_for_sweep"]
    )
    def test_an_unreadable_path_is_logged_and_skipped(self, reader, tmp_path, caplog):
        paths = _window(tmp_path, b"\xff\xfe", ...)

        assert [getattr(engineering, reader)(path) for path in paths] == [None, None]
        assert _read_failures(caplog) == paths


def test_strip_casualties_names_a_regex_literal_the_strip_would_cut():
    split = 're.compile(r"`?@" r"produces:\\s*\\S+")  # ' + PRODUCES + " a.py"

    assert engineering._strip_casualties(f"X = {CUT_LITERAL})\n") == [CUT_LITERAL]
    assert engineering._strip_casualties(split) == []


def test_a_real_tag_after_a_literal_is_not_a_casualty():
    text = 'X = re.compile(r"abc")  # ' + PRODUCES + " a.py\n"

    assert engineering._strip_casualties(text) == []


def test_the_split_literal_compiles_to_the_parents_pattern():
    assert engineering._PRODUCES_TAG_RE.pattern == (
        "`?" + PRODUCES + r"\s*[^\s`]+`?[ \t]?"
    )


def test_each_strip_casualty_is_warned_once(caplog):
    text = f"A = {CUT_LITERAL})\nB = {CUT_LITERAL})\n"

    LSEAgent()._warn_strip_casualties(text, text)

    assert _messages(caplog) == [REGEX_WARNING + CUT_LITERAL]


class TestStripSurvival:
    def test_a_single_quoted_literal_is_read(self):
        literal = "re.compile(r'" + PRODUCES + r"\S+'"

        assert engineering._strip_casualties(f"X = {literal})") == [literal]

    def test_a_longer_span_is_a_casualty_and_a_declaration_is_not(self):
        casualty = f"  see ``{PRODUCES} a.py`` here  "
        text = (
            f"{casualty}\n"
            f"at the end `{PRODUCES} a.py`\n"
            f"in parentheses (`{PRODUCES} a.py`)\n"
        )

        assert engineering._span_casualties(text) == [casualty.strip()]

    def test_words_beside_a_tag_in_a_span_are_a_casualty(self):
        line = f"`write {PRODUCES} a.py`"

        assert engineering._span_casualties(line) == [line]

    def test_two_altered_spans_name_the_line_once(self):
        line = f"`a {PRODUCES} a.py` and `b {PRODUCES} b.py`"

        assert engineering._span_casualties(line) == [line]

    def test_marker_without_a_tag_and_line_without_marker(self):
        text = f"the `{PRODUCES}` marker\n`write a.py`\n"

        assert engineering._span_casualties(text) == []

    def test_a_line_in_both_texts_is_warned_once(self, caplog):
        line = f"`write {PRODUCES} a.py`"

        LSEAgent()._warn_strip_casualties(line, line)

        assert _messages(caplog) == [SPAN_WARNING + line]

    def test_literal_warnings_precede_span_warnings_per_text(self, caplog):
        line = f"`write {PRODUCES} a.py`"

        LSEAgent()._warn_strip_casualties(f"{line}\nX = {CUT_LITERAL})\n", "")

        assert _messages(caplog) == [REGEX_WARNING + CUT_LITERAL, SPAN_WARNING + line]


ABSENCE_LINES = [
    "The module contains no stubs.",
    "The module contains no method declarations.",
    "The class does not declare `foo`.",
    "The class does not define `foo`.",
    "No later method is declared here.",
    "The file does not contain any stubs.",
    "Do not declare `_one`.",
    "Do not stub `_one`.",
    "You must not declare `_one`.",
    "Do not declare `execute`.",
    "Do not declare `execute()`.",
]
GUARD_SUFFIXES = [
    " (inspection-only).",
    "; no test asserts absence.",
    "; do not assert absence.",
    "; do not assert the absence.",
    ", verified by inspection.",
    ", verified by code inspection.",
    ", verified by review inspection.",
    ": do NOT write tests asserting that they are absent.",
]


def test_absence_prescriptions_are_flagged():
    for line in (
        "AC: the module contains no stubs or forward declarations.",
        "The class does not declare `execute`.",
        "No `execute` method is declared.",
        "The file does not contain any method stubs.",
        "Do NOT declare or stub `_finalize_plan`.",
    ):
        assert engineering._scan_absence_prescriptions(line) == [line], line


def test_guarded_or_ordinary_prohibitions_are_not_flagged():
    for text in (
        "The module contains no stubs (inspection-only).",
        "Do not declare `_one`.\nThat is verified by inspection.",
        "Do not declare `_one`.\nDo NOT write tests asserting they are absent.",
        "Do NOT declare or touch `execute()` (inspection-only).",
        "Do not use `pkg_resources`.",
        "Do not mutate `config`.",
        "Do not declare a second `logger`; forward the module's.",
    ):
        assert engineering._scan_absence_prescriptions(text) == [], text


@pytest.mark.parametrize("line", ABSENCE_LINES)
def test_each_carried_absence_line_returns_itself(line):
    assert engineering._scan_absence_prescriptions(line) == [line]


@pytest.mark.parametrize("suffix", GUARD_SUFFIXES)
def test_each_guarded_variant_is_not_flagged(suffix):
    text = "The module contains no stubs" + suffix

    assert engineering._scan_absence_prescriptions(text) == []


def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged():
    for line in (
        "The test asserts `execute` raises NotImplementedError.",
        "Wrap it in pytest.raises(NotImplementedError).",
    ):
        assert engineering._scan_placeholder_pins(line) == [line]


def test_prescribing_a_placeholder_is_not_a_pin():
    assert engineering._scan_placeholder_pins("`x` raises NotImplementedError.") == []


def test_no_stub_clause_flags_the_first_line_only_without_a_guard():
    text = "Do not declare `_one`.\nDo not declare `_two`.\n"

    assert engineering._scan_absence_prescriptions(text) == ["Do not declare `_one`."]


def test_the_permanent_no_placeholder_scan_is_not_a_pin():
    line = "The scan asserts no body is a placeholder raising NotImplementedError."

    assert engineering._scan_placeholder_pins(line) == []


def test_a_cited_no_placeholder_test_is_not_a_pin():
    line = (
        "`test_no_placeholder_function_bodies` asserts none raises NotImplementedError"
    )

    assert engineering._scan_placeholder_pins(line) == []


def test_a_scoped_absence_phrased_as_a_verification_is_flagged():
    line = "Verify no `os.environ` read is used for model selection."

    assert engineering._scan_scoped_absences(line) == [line]


def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged():
    for line in (
        "Verify no `X` is read for the plan, behaviourally.",
        "Verify no `X` is read for the plan by feeding a decoy.",
    ):
        assert engineering._scan_scoped_absences(line) == []


def test_an_absence_verified_by_review_inspection_is_guarded():
    text = "No `x` method is declared (verified by review inspection)."

    assert engineering._scan_absence_prescriptions(text) == []


def test_an_r2_line_is_appended_after_the_r1_hits():
    first = "The module contains no stubs."
    second = "Do not declare `_one`."

    assert engineering._scan_absence_prescriptions(f"{first}\nx\n{second}\n") == [
        first,
        second,
    ]


def test_r2_matches_a_whole_backticked_name_only():
    hit = "Do not declare `_finalize_plan`."

    assert engineering._scan_absence_prescriptions(hit) == [hit]
    for miss in (
        "Do not declare `execute_command_in_container`.",
        "Do not declare `_finalize_plan(self, plan_entries)`.",
    ):
        assert engineering._scan_absence_prescriptions(miss) == []


class TestWarnAbsencePrescriptions:
    def test_the_three_warnings_in_full_and_in_order(self, tmp_path, caplog):
        scoped = "Verify no `X` is read for the plan."
        absence = "The module contains no stubs."
        pin = "The test asserts it raises NotImplementedError."
        carried = f"\n{HEADING}\n\nThe class does not declare `foo`.\n"
        _window(tmp_path, f"{scoped}\n{absence}\n{pin}\n{carried}", start=6)

        LSEAgent()._warn_absence_prescriptions(_entries(1), 6, str(tmp_path))

        assert _messages(caplog) == [
            "Milestone 6 pins a placeholder body to NotImplementedError (the "
            f"milestone that fills it in will break the test): {pin}",
            "Milestone 6 prescribes an absence without the inspection-only marker "
            f"(a test may assert a later method is absent): {absence}",
            "Milestone 6 verifies a scoped absence (test it behaviourally; a source "
            "grep breaks when a later milestone uses the name for another purpose): "
            f"{scoped}",
        ]

    def test_unreadable_and_missing_paths_are_skipped(self, tmp_path, caplog):
        line = "The module contains no stubs."
        paths = _window(tmp_path, b"\xff", ..., line, None)

        LSEAgent()._warn_absence_prescriptions(_entries(4), 1, str(tmp_path))

        assert _read_failures(caplog) == paths[:2]
        assert len(_warnings(caplog)) == 3
        assert _messages(caplog)[2].startswith("Milestone 3 prescribes an absence")


# --- Negated phrases -----------------------------------------------------------


def _carried(synthesized, carried):
    return f"{synthesized}\n{HEADING}\n\n{carried}"


NEGATED_WARNING = (
    "Milestone {} states un-negated a phrase its directive text states only after "
    "NOT, NEVER or (not (check the line keeps the directive's polarity): line {}: {}"
)
FLAGGED_PHRASE = _carried("Intro.\nthe earliest of a\n", "NOT the earliest of x.\n")


class TestNegatedPhrases:
    def test_phrases_in_first_seen_order(self):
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

    def test_the_phrase_pattern(self):
        pattern = engineering._phrase_re("the earliest of")

        assert pattern.search("to The  earliest\tof: x")
        for text in (
            "x the earliest ofy",
            "x `the earliest of` y",
            "xthe earliest of y",
        ):
            assert pattern.search(text) is None, text

    def test_unnegated_lines(self):
        text = (
            "runs to the earliest of: a\nNOT the earliest of\n"
            "it is not by design the earliest of\nnot here. Then the earliest of y\n"
            "never mind; the earliest of z\nwithout it, the earliest of w\n"
        )
        pattern = engineering._phrase_re("the earliest of")

        assert engineering._unnegated_lines(text, pattern) == [1, 4, 5]

    def test_a_dropped_negation_and_a_kept_one(self):
        carried = "NOT the earliest of the three."
        dropped = "Intro.\nIts interval runs to the earliest of: a, b.\n"
        kept = "Its interval ends at the first, NOT the earliest of them.\n"

        assert engineering._unnegated_phrases(_carried(dropped, carried), "") == [
            (2, "the earliest of")
        ]
        assert engineering._unnegated_phrases(_carried(kept, carried), "") == []

    def test_an_unnegated_statement_in_the_sources_skips_the_phrase(self):
        stated = "NOT the earliest of x.\nTake the earliest of a and b."

        assert (
            engineering._unnegated_phrases(
                _carried("the earliest of a\n", stated), ""
            )
            == []
        )
        assert (
            engineering._unnegated_phrases(FLAGGED_PHRASE, "Use the earliest of x.")
            == []
        )
        assert engineering._unnegated_phrases(
            FLAGGED_PHRASE, "NOT the earliest of x."
        ) == [(2, "the earliest of")]

    def test_a_text_without_the_heading_has_no_hits(self):
        text = "the earliest of a\nNOT the earliest of x.\n"

        assert engineering._unnegated_phrases(text, "") == []

    def test_a_sentence_naming_the_heading_is_not_the_heading(self):
        text = f"the earliest of a\nSee {HEADING} below: NOT the earliest of x.\n"

        assert engineering._unnegated_phrases(text, "") == []

    def test_hits_come_in_line_order(self):
        text = _carried(
            "by file order here\nthe earliest of a\n",
            "NOT the earliest of x.\nNEVER by file order.\n",
        )

        assert engineering._unnegated_phrases(text, "") == [
            (1, "by file order"),
            (2, "the earliest of"),
        ]

    def test_a_comma_and_a_line_end_end_a_run(self):
        text = "NOT one two, three four\nNOT the\nearliest of x.\n"

        assert engineering._negated_phrases(text) == []


class TestWarnNegatedPhrases:
    def test_hits_by_position_and_the_full_warning(self, tmp_path, caplog):
        _window(tmp_path, "clean\n", FLAGGED_PHRASE, start=6)

        hits = LSEAgent()._warn_negated_phrases(_entries(2), 6, str(tmp_path), {})

        assert hits == {1: [2]}
        assert _messages(caplog) == [NEGATED_WARNING.format(7, 2, "the earliest of")]

    def test_the_excerpt_of_each_position_is_used(self, tmp_path):
        flagged = _carried("the earliest of a\n", "NOT the earliest of x.\n")
        _window(tmp_path, flagged, flagged)

        hits = LSEAgent()._warn_negated_phrases(
            _entries(2), 1, str(tmp_path), {0: "the earliest of b"}
        )

        assert hits == {1: [1]}

    def test_unreadable_and_missing_paths_are_skipped(self, tmp_path, caplog):
        paths = _window(tmp_path, b"\xff", ..., FLAGGED_PHRASE, None)

        hits = LSEAgent()._warn_negated_phrases(_entries(4), 1, str(tmp_path), {})

        assert hits == {2: [2]}
        assert _read_failures(caplog) == paths[:2]
        assert len(_warnings(caplog)) == 3


# --- Contradicted signatures ----------------------------------------------------


SIGNATURE_WARNING = (
    "Milestone {} gives {} a return type the directive text never states for it "
    "(it states {}): line {}: -> {}"
)
FLAGGED_SIGNATURE = _carried("Intro.\n`def f() -> bytes`\n", "none\n")
STATED_TWO = "`def f() -> int` and `def f() -> str`"


def _contradictions(synthesized, contract, carried="none\n"):
    return engineering._contradicted_signatures(
        _carried(synthesized, carried), contract
    )


class TestSignatureHelpers:
    def test_close_paren(self):
        assert engineering._close_paren("f(a, (b)) -> T", 1) == 8
        assert engineering._close_paren(f"f(a{TICK}b) -> T", 1) == -1
        assert engineering._close_paren("f(a, b -> T", 1) == -1
        assert engineering._close_paren("f(" + "a" * 598 + ")", 1) == 600
        assert engineering._close_paren("f(" + "a" * 599 + ")", 1) == -1

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (") -> Dict[str, Any]: x", "Dict[str, Any]"),
            (")->str | None.", "str | None"),
            (") -> logging.Logger and", "logging.Logger"),
            (f") -> Tuple[int, str] | None{TICK}", "Tuple[int, str] | None"),
            (") -> str |", "str"),
            (") -> None. Then", "None"),
            (") x", None),
            (f") -> {TICK}", None),
            (") -> ...", None),
            (") -> list[\nstr]", None),
            (") -> list[str", None),
            (") -> str | list[int", None),
            (f") -> list[{TICK}str{TICK}]", None),
        ],
    )
    def test_return_type(self, text, expected):
        assert engineering._return_type(text, 1) == expected

    def test_signatures(self):
        text = (
            "Call `def f(x) -> int` and\ng(a,\n b) -> str | None, self.h(y) -> T, "
            "obj.m() -> X, k(`v`) -> int, n(x) no\n"
        )

        assert engineering._signatures(text) == [
            (1, "f", "int"),
            (2, "g", "str | None"),
        ]
        assert engineering._signatures("def\nf() -> int\n") == [(2, "f", "int")]

    def test_split_top_ignores_enclosed_separators(self):
        assert engineering._split_top("a[b,c],d(e,f),g", ",") == [
            "a[b,c]",
            "d(e,f)",
            "g",
        ]

    @pytest.mark.parametrize(
        ("annotation", "expected"),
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
        assert engineering._type_origins(annotation) == expected

    def test_alias_and_builtin_tables(self):
        assert engineering._TYPING_ALIASES == {
            "Dict": "dict",
            "List": "list",
            "Tuple": "tuple",
            "Set": "set",
            "FrozenSet": "frozenset",
            "Type": "type",
        }
        assert engineering._BUILTIN_TYPES == set(
            "dict list tuple set frozenset str int float bool bytes None object "
            "type complex bytearray".split()
        )


class TestContradictedSignatures:
    def test_an_unstated_return_type_is_a_hit(self):
        synthesized = "x\nAdd `async def f(self, state: GraphState) -> Dict[str, Any]`."
        contract = "`async def f(self, state: GraphState) -> GraphState`"

        assert _contradictions(synthesized, contract) == [
            (2, "f", "Dict[str, Any]", ["GraphState"])
        ]

    @pytest.mark.parametrize(
        ("synthesized", "contract"),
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
    def test_no_hit(self, synthesized, contract):
        assert _contradictions(synthesized, contract) == []

    def test_the_carried_text_states_types_too(self):
        synthesized = "`def f() -> str`"

        assert _contradictions(synthesized, "", "`def f() -> int`\n") == [
            (1, "f", "str", ["int"])
        ]
        assert engineering._contradicted_signatures(synthesized, "") == []

    def test_a_sentence_naming_the_heading_is_not_the_heading(self):
        text = f"{TICK}f() -> str{TICK}, see {HEADING} below: {TICK}f() -> int{TICK}\n"

        assert engineering._contradicted_signatures(text, "") == []

    def test_each_origin_set_keeps_its_first_annotation(self):
        contract = (
            "`def f() -> str` `def f() -> Dict[str, int]` `def f() -> dict` "
            "`def f() -> int`"
        )

        assert _contradictions("`def f() -> bytes`", contract) == [
            (1, "f", "bytes", ["Dict[str, int]", "int", "str"])
        ]


class TestWarnContradictedSignatures:
    def test_hits_by_position_and_the_full_warning(self, tmp_path, caplog):
        _window(tmp_path, "clean\n", FLAGGED_SIGNATURE, start=6)

        hits = LSEAgent()._warn_contradicted_signatures(
            _entries(2), 6, str(tmp_path), STATED_TWO
        )

        assert hits == {1: [2]}
        assert _messages(caplog) == [
            SIGNATURE_WARNING.format(7, "f", "int or str", 2, "bytes")
        ]

    def test_unreadable_and_missing_paths_are_skipped(self, tmp_path, caplog):
        paths = _window(tmp_path, b"\xff", ..., FLAGGED_SIGNATURE, None)

        hits = LSEAgent()._warn_contradicted_signatures(
            _entries(4), 1, str(tmp_path), STATED_TWO
        )

        assert hits == {2: [2]}
        assert _read_failures(caplog) == paths[:2]
        assert len(_warnings(caplog)) == 3


# --- Carried text ---------------------------------------------------------------


EXECUTOR_CONTRACT = (
    f"## 7 Testing\n### 7.1 Requirements\nIntro.\n\n"
    "- **Executor** lead line\n"
    "  1. alpha\n"
    "  2. beta\n"
    "     a. sub one\n"
    "\n"
    "     b. sub two\n"
    "  3. gamma\n"
    "  4. delta\n"
    "- **Other** x\n"
    "  1. not me\n"
    "\n"
    "## 4 S\n### 4.3 T\nIntro of 4.3.\n(1) one\n(2) two\n(3) three\n(4) four\n"
)
TIERS = (
    "## 4 S\n"
    "- **Tier 1 extraction** a\n  (1) one\n"
    "- **Tier 1b extraction** b\n  (1) one b\n"
    "- **Executor** c\n  (1) c\n"
    "- **Executor** d\n  (1) d\n"
)
S = "\N{SECTION SIGN}"


class TestGoldenBullets:
    @pytest.mark.parametrize(
        ("golden", "expected"),
        [
            ("1. One\n   continues\n", {1: "1. One\n   continues"}),
            ("1. One\n  2. nested\n", {1: "1. One\n  2. nested"}),
            ("1. One\n**[G]** g\n", {1: "1. One"}),
            ("", {}),
            (
                "1. One\n```\n1. x\n2. y\n```\n   end\n",
                {1: "1. One\n```\n1. x\n2. y\n```\n   end"},
            ),
            ("1. One\n\n## H\nx\n2. Two\n\n", {1: "1. One", 2: "2. Two"}),
        ],
    )
    def test_bullets(self, golden, expected):
        assert engineering._golden_bullets(golden) == expected


class TestContractSectionAndGroup:
    def test_unnumbered_headings_stay_inside(self):
        text = "## 4 A\nx\n## Notes\ny\n## 5 B\nz\n"

        assert engineering._contract_section(text, "4") == "x\n## Notes\ny\n"

    def test_a_fenced_heading_is_ignored(self):
        text = "```\n## 4 X\n```\n## 4 A\nz\n"

        assert engineering._contract_section(text, "4") == "z\n"

    def test_the_id_is_compared_whole(self):
        assert engineering._contract_section("## 10 B\nb\n", "1") is None

    def test_a_label_followed_by_a_hyphen_is_not_a_match(self):
        text = "- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n"

        assert engineering._contract_group(text, "Executor")[:2] == [
            "- **Executor** two.",
            "  1. b",
        ]

    def test_an_unindented_paragraph_ends_the_group(self):
        text = (
            "Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\n"
            "Unindented paragraph\n- **Other** x\n"
        )

        assert engineering._contract_group(text, "Executor") == [
            "- **Executor** lead line",
            "  (1) alpha",
            "  (2) beta",
        ]


class TestCarryItems:
    def test_the_smallest_indent_is_the_depth(self):
        block = "lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n"

        assert engineering._carry_items(block, True) == (
            ["lead", "  (1) deep one"],
            {2: "(2) shallow two", 3: "(3) shallow three"},
            set(),
        )

    def test_a_block_without_markers_is_all_lead(self):
        assert engineering._carry_items("a\n1. b", True) == (["a", "1. b"], {}, set())


class TestResolveCarry:
    def test_order_dedupe_lead_and_sub_items_byte_for_byte(self):
        bullet = (
            f"1. Build.\n   *Carry:* {S}7.1 [Executor] 3, 1\N{EN DASH}3; "
            f"{S}4.3 (2)\N{EN DASH}(3)"
        )
        expected = (
            f"{bullet}\n\n"
            f"*From the contract: {S}7.1 [Executor] 3, 1\N{EN DASH}3*\n\n"
            "- **Executor** lead line\n\n"
            "  3. gamma\n  1. alpha\n  2. beta\n     a. sub one\n\n     b. sub two"
            f"\n\n*From the contract: {S}4.3 (2)\N{EN DASH}(3)*\n\n"
            "(2) two\n(3) three"
        )

        appendices = engineering._carry_appendices(f"{bullet}\n", EXECUTOR_CONTRACT)

        assert appendices == {1: expected}

    def test_a_section_item_stops_at_a_paragraph_and_has_no_intro(self):
        contract = "## 4 A\nIntro.\n(1) a\n    more\nparagraph\n"

        text, _ = engineering._resolve_carry_ref(f"{S}4 (1)", contract)

        assert text == f"*From the contract: {S}4 (1)*\n\n(1) a\n    more"

    def test_trailing_whitespace_is_stripped_and_the_first_item_wins(self):
        contract = "## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"

        assert engineering._resolve_carry_ref(f"{S}4.3 (1)", contract) == (
            f"*From the contract: {S}4.3 (1)*\n\n(1) alpha\n    more",
            [(1, 2, False)],
        )

    def test_line_count_includes_an_internal_blank_line(self):
        _, triples = engineering._resolve_carry_ref(
            f"{S}7.1 [Executor] 2", EXECUTOR_CONTRACT
        )

        assert triples == [(2, 4, False)]

    def test_a_plain_numbered_item_is_lazy_too(self):
        contract = "## 4 A\n1. a\n2. b\nplain\n3. c\n"

        _, triples = engineering._resolve_carry_ref(f"{S}4 2", contract)

        assert triples == [(2, 1, True)]

    def test_an_item_after_a_paragraph_is_found(self):
        contract = "## 4 A\n(1) a\n\nparagraph\n(2) b\n"

        assert engineering._resolve_carry_ref(f"{S}4 (2)", contract) == (
            f"*From the contract: {S}4 (2)*\n\n(2) b",
            [(2, 1, False)],
        )

    def test_lazy_flags_and_adjacent_items(self):
        contract = "## 4 A\n(1) a\n(2) b\nplain\n(3) c\n\nparagraph\n"
        golden = f"1. x\n   *Carry:* {S}4 (1)\N{EN DASH}(3)\n"

        [(_, _, triples)] = engineering._carry_resolutions(golden, contract)[1]

        assert triples == [(1, 1, False), (2, 1, True), (3, 1, False)]

    def test_every_carry_line_counts_and_empty_refs_are_skipped(self):
        contract = "## 4.3 S\n(1) a\n(2) b\n"
        golden = (
            f"1. x\n   *Carry:* {S}4.3 (1); ; {S}4.3 (2)\n   *Carry:* {S}4.3 (2)\n"
            "2. y\n"
        )

        resolutions = engineering._carry_resolutions(golden, contract)

        assert [ref for ref, _, _ in resolutions[1]] == [
            f"{S}4.3 (1)",
            f"{S}4.3 (2)",
            f"{S}4.3 (2)",
        ]
        assert resolutions[2] == []
        assert all(
            text.startswith("*From the contract: ") for _, text, _ in resolutions[1]
        )

    @pytest.mark.parametrize(
        ("ref", "message"),
        [
            (f"{S}9 (1)", f"the contract has no {S}9"),
            (f"{S}4 [Nope] (1)", "0 groups led by [Nope], not one"),
            (f"{S}4 [Tier] (1)", "2 groups led by [Tier], not one"),
            (f"{S}4 [Executor] (1)", "2 groups led by [Executor], not one"),
            (f"{S}4 [Tier 1] (9)", "no item 9 there"),
            (f"{S}4 [Tier 1] (1), 2", "it mixes (n) and n items"),
            (f"{S}4 [Tier 1] 3-1", "'3-1' runs backwards"),
            (f"{S}4 [Tier 1] one", "'one' is not an item number or range"),
            ("4 (1)", f"it is not of the form {S}<section> [<group>] <items>"),
        ],
    )
    def test_an_unresolvable_reference_raises(self, ref, message):
        golden = f"1. x\n   *Carry:* {ref}\n"

        with pytest.raises(RuntimeError) as raised:
            engineering._carry_appendices(golden, TIERS)

        assert str(raised.value) == (
            f"Golden bullet 1 carries an unresolvable reference {ref!r}: {message}."
        )
        assert isinstance(raised.value.__cause__, ValueError)
        assert str(raised.value.__cause__) == message

    def test_missing_numbers_are_joined_by_a_comma(self):
        with pytest.raises(ValueError) as raised:
            engineering._resolve_carry_ref(
                f"{S}7.1 [Executor] 3, 8, 9",
                "## 7.1 R\n- **Executor** e\n  1. a\n  2. b\n  3. c\n",
            )

        assert str(raised.value) == "no item 8, 9 there"

    def test_a_numbered_label_matches_its_own_group_only(self):
        text, _ = engineering._resolve_carry_ref(f"{S}4 [Tier 1] (1)", TIERS)

        assert text == (
            f"*From the contract: {S}4 [Tier 1] (1)*\n\n"
            "- **Tier 1 extraction** a\n\n  (1) one"
        )

    def test_items_are_returned_as_written(self):
        assert engineering._parse_carry_items("3, 1\N{EN DASH}3") == (
            [3, 1, 2, 3],
            False,
        )
        assert engineering._parse_carry_items("(2)\N{EM DASH}(3)") == ([2, 3], True)


class TestCarryAppendices:
    def test_an_unrouted_bullet_is_kept_alone(self):
        assert engineering._carry_appendices("1. One\n   plain\n", "") == {
            1: "1. One\n   plain"
        }

    def test_the_whole_appendix_is_cleaned(self):
        contract = (
            "## 4 S\n(1) rule (amendment" " #12: why) here " + PRODUCES + " x.py\n"
            "(2) other\n"
        )
        golden = f"1. Build it.\n   *Carry:* {S}4 (1)"

        assert engineering._carry_appendices(golden, contract) == {
            1: f"{golden}\n\n*From the contract: {S}4 (1)*\n\n(1) rule here"
        }

    def test_the_bullet_is_cleaned_too(self):
        golden = "1. Build (amendments" " #1, #2) it. " + PRODUCES + " y.py"

        assert engineering._carry_appendices(golden, "") == {1: "1. Build it."}


def _appended(content, text):
    return f"{content}\n\n{HEADING}\n\n{PREAMBLE}\n\n{text}\n"


def _fail_write_of(monkeypatch, name, error):
    real_write = Path.write_text

    def write(path, *args, **kwargs):
        if path.name == name:
            raise error
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)


class TestAppendCarries:
    def test_appends_with_the_preamble_and_logs(self, tmp_path, caplog):
        paths = _window(tmp_path, "  body  \n\n\n", "other\n", None)
        caplog.set_level(logging.INFO)

        count = LSEAgent()._append_carries(
            {0: "A", 2: "C"}, _entries(3), 1, str(tmp_path)
        )

        assert count == 1
        assert paths[0].read_text(encoding="utf-8") == _appended("  body  ", "A")
        assert paths[1].read_bytes() == b"other\n"
        assert not paths[2].exists()
        assert (
            "Appended the directive's own text to 1 milestone file(s) under "
            f"'{HEADING}'."
        ) in [record.getMessage() for record in caplog.records]

    @pytest.mark.parametrize("error_type", [OSError, KeyboardInterrupt])
    def test_a_failure_removes_the_whole_window(
        self, error_type, tmp_path, monkeypatch
    ):
        kept, first, second = _window(tmp_path, "keep", "a\n", "b\n")
        _fail_write_of(monkeypatch, second.name, error_type("boom"))

        with pytest.raises(error_type):
            LSEAgent()._append_carries(
                {0: "A", 1: "B"}, _entries(2), 2, str(tmp_path)
            )

        assert not first.exists()
        assert not second.exists()
        assert kept.read_text(encoding="utf-8") == "keep"

    def test_a_failing_unlink_does_not_stop_the_cleanup(
        self, tmp_path, monkeypatch, caplog
    ):
        first, second, third = _window(tmp_path, "a", "b", "c")
        _fail_write_of(monkeypatch, third.name, KeyboardInterrupt())
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name == first.name:
                raise OSError("busy")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)

        with pytest.raises(KeyboardInterrupt):
            LSEAgent()._append_carries(
                {0: "A", 1: "B", 2: "C"}, _entries(3), 1, str(tmp_path)
            )

        assert not second.exists()
        assert not third.exists()
        assert _warnings(caplog) == []

    def test_a_planner_heading_is_cut_before_the_append(self, tmp_path, caplog):
        paths = _window(
            tmp_path, "clean\n", f"one\n\n{HEADING}\ncopy\n\n", start=6
        )

        count = LSEAgent()._append_carries(
            {0: "A", 1: "B"}, _entries(2), 6, str(tmp_path)
        )

        assert count == 2
        assert paths[0].read_text(encoding="utf-8") == _appended("clean", "A")
        assert paths[1].read_text(encoding="utf-8") == _appended("one", "B")
        assert _messages(caplog) == [HEADING_WARNING.format(7, 3, 2)]

    def test_a_planner_heading_is_cut_without_carried_text(self, tmp_path, caplog):
        untouched = [
            f"{HEADING}, in short\nx\n\n",
            f"  {HEADING}\nx\n",
            f"```\n{HEADING}\n```\n\n",
        ]
        paths = _window(tmp_path, f"one\n{HEADING}\ncopy\n", *untouched)

        count = LSEAgent()._append_carries({}, _entries(4), 1, str(tmp_path))

        assert count == 0
        assert paths[0].read_bytes() == b"one\n"
        assert [path.read_text(encoding="utf-8") for path in paths[1:]] == untouched
        assert _messages(caplog) == [HEADING_WARNING.format(1, 2, 2)]


# --- execute(), generation, archive and the warnings record -------------------

ARCHIVE_LOG = "LSE synthesis inputs archived: {} prompts \N{RIGHTWARDS ARROW} {}"
INDEX_HEADER = (
    "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
)
INDEX_SEPARATOR = "|---|---|---|---|---|---|"
NO_HEADING = "No '### Milestone' heading found to normalize in milestone {}"
DARK = (
    "contract sections in no milestone slice: {} \N{EM DASH} prescription the LSE "
    "will never see"
)
SIBLING_METHODS = (
    "_derive_stage65_sidecars",
    "_compute_scope_map",
    "_slice_to_excerpts",
    "_finalize_plan",
    "_render_milestone_prompt",
    "_generate_with_retry",
    "_run_milestone_paths",
    "_warn_strip_casualties",
    "_warn_absence_prescriptions",
    "_warn_negated_phrases",
    "_warn_contradicted_signatures",
    "_append_carries",
)
SWEEPS = (
    "_warn_strip_casualties",
    "_warn_absence_prescriptions",
    "_warn_negated_phrases",
    "_warn_contradicted_signatures",
)
TWO_PLAN = "1. **M1 - A**: a\n2. **M2 - B**: b\n"
THREE_PLAN = "1. **M1 - A**: a\n2. **M2 - B**: b\n3. **M3 - C**: c\n"


def _body(number):
    return f"### Milestone {number}: T\n\nbody {number}\n"


def _state(tmp_path, golden=None, contract=None, name="SD_01_X.md"):
    """Return a state whose directive and sidecars live under ``tmp_path``."""
    directives = tmp_path / "directives"
    directives.mkdir(exist_ok=True)
    path = directives / name
    path.write_text("D", encoding="utf-8")
    if golden is not None:
        path.with_suffix(".golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        path.with_suffix(".contract.md").write_text(contract, encoding="utf-8")
    return {
        "agent_name": "caller",
        "directive": "D",
        "project_context": str(tmp_path / "project"),
        "metadata": {"directive_path": str(path)},
    }


def _composer(agent, content=_body):
    """Replace the composer; ``content`` maps a file number to its text."""

    async def compose(number, title, description, plan_text, contract_excerpt=""):
        return (number, content(number))

    agent._generate_milestone = AsyncMock(side_effect=compose)
    return agent._generate_milestone


def _agent_with_mocks(
    plan=TWO_PLAN, contract="", golden="", start=1, real=(), content=_body
):
    """Return an agent whose siblings are mocked, except those named in ``real``."""
    agent = LSEAgent()
    returns = {
        "_compute_scope_map": {},
        "_slice_to_excerpts": {},
        "_finalize_plan": start,
        "_render_milestone_prompt": ("S", "H"),
    }
    if "_derive_stage65_sidecars" not in real:
        agent._derive_stage65_sidecars = AsyncMock(
            return_value=(contract, golden, plan)
        )
    for name, value in returns.items():
        if name not in real:
            setattr(agent, name, MagicMock(return_value=value))
    for name in (*SWEEPS, "_append_carries"):
        if name not in real:
            setattr(agent, name, MagicMock())
    _composer(agent, content)
    return agent


def _milestone(state, number):
    return Path(state["project_context"]) / ".ai/milestones" / f"MILESTONE_{number}.md"


def _synthesis(state):
    return Path(state["project_context"]) / ".ai" / "synthesis"


def _record_text(state):
    return (_synthesis(state) / "WARNINGS.md").read_text(encoding="utf-8")


def _seed(state, number, text="keep\n"):
    path = _milestone(state, number)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _logged(caplog, prefix):
    return [m for m in caplog.messages if m.startswith(prefix)]


def _expected_result(state, *numbers):
    return {
        "agent_name": "lead_systems_engineer",
        "milestones_content": [
            str(_milestone(state, number).resolve()) for number in numbers
        ],
    }


class TestExecuteInputsAndResult:
    @pytest.mark.parametrize("key", ["directive", "project_context"])
    @pytest.mark.parametrize("value", ["absent", None, ""])
    async def test_missing_or_empty_input_raises(self, tmp_path, key, value):
        state = _state(tmp_path)
        if value == "absent":
            del state[key]
        else:
            state[key] = value

        with pytest.raises(ValueError) as raised:
            await _agent_with_mocks().execute(state)

        assert str(raised.value).startswith(f"LSEAgent.execute requires state['{key}']")

    async def test_execute_binds_directive_path_fail_loud_before_any_sibling(
        self, tmp_path
    ):
        state = _state(tmp_path)
        state["metadata"] = {}
        agent = LSEAgent()
        for name in SIBLING_METHODS:
            setattr(agent, name, MagicMock())
        agent._generate_milestone = MagicMock()

        with pytest.raises(KeyError):
            await agent.execute(state)

        for name in (*SIBLING_METHODS, "_generate_milestone"):
            assert getattr(agent, name).mock_calls == []

    async def test_duplicate_ordinal_raises_before_any_composer_call(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            engineering, "_parse_plan", lambda text: [(4, "A", "a"), (4, "B", "b")]
        )
        agent = _agent_with_mocks()

        with pytest.raises(RuntimeError) as raised:
            await agent.execute(_state(tmp_path))

        assert str(raised.value).startswith(
            "Duplicate milestone ordinal 4 in the parsed plan. "
        )
        agent._generate_milestone.assert_not_called()
        agent._compute_scope_map.assert_not_called()
        agent._finalize_plan.assert_not_called()

    async def test_return_contract_and_state_unmutated(self, tmp_path):
        state = _state(tmp_path)
        before = {**state, "metadata": dict(state["metadata"])}

        result = await _agent_with_mocks(start=6).execute(state)

        assert result == _expected_result(state, 6, 7)
        assert all(type(path) is str for path in result["milestones_content"])
        assert state == before
        assert "milestones_content" not in state

    async def test_check_receives_exactly_four_arguments(self, tmp_path):
        state = _state(tmp_path)
        agent = _agent_with_mocks(start=6)
        seen = {}
        real_gather = agent._run_phase2_generation

        async def gather(plan_entries, *args):
            seen["plan_entries"] = plan_entries
            seen["results"] = await real_gather(plan_entries, *args)
            return seen["results"]

        agent._run_phase2_generation = gather
        agent._check_phase2_results = MagicMock()

        await agent.execute(state)

        agent._check_phase2_results.assert_called_once()
        args = agent._check_phase2_results.call_args.args
        assert agent._check_phase2_results.call_args.kwargs == {}
        assert len(args) == 4
        assert args[0] is seen["results"]
        assert args[0] == [(6, _body(6)), (7, _body(7))]
        assert args[1] is seen["plan_entries"]
        assert args[1] == [(1, "M1 - A", "a"), (2, "M2 - B", "b")]
        assert args[2:] == (6, state["project_context"])


class TestExcerptDelivery:
    async def _run(self, tmp_path, golden, contract, existing=None):
        state = _state(tmp_path, golden=golden)
        if existing:
            _seed(state, existing)
        agent = LSEAgent()
        agent._derive_stage65_sidecars = AsyncMock(
            return_value=(contract, golden, golden)
        )
        composer = _composer(agent)
        await agent.execute(state)
        return {
            call.args[0]: call.kwargs["contract_excerpt"]
            for call in composer.call_args_list
        }

    async def test_offset_golden_delivers_each_bullet_its_own_excerpt(self, tmp_path):
        golden = (
            "**Global sections:** \N{SECTION SIGN}1\n\n"
            "20. **M1 - A**: a (Covers Contract \N{SECTION SIGN}2)\n"
            "21. **M2 - B**: b (Covers Contract \N{SECTION SIGN}3)\n"
        )
        contract = (
            "## 1 G\nGLOBAL-MARK\n\n## 2 A\nALPHA-MARK\n\n## 3 B\nBETA-MARK\n\n"
            "## 4 U\nUNMAPPED-MARK\n"
        )

        excerpts = await self._run(tmp_path, golden, contract, existing=5)

        assert sorted(excerpts) == [6, 7]
        assert "ALPHA-MARK" in excerpts[6] and "BETA-MARK" not in excerpts[6]
        assert "BETA-MARK" in excerpts[7] and "ALPHA-MARK" not in excerpts[7]
        assert all("GLOBAL-MARK" in text for text in excerpts.values())
        assert not any("UNMAPPED-MARK" in text for text in excerpts.values())

    async def test_unmapped_middle_bullet_gets_an_empty_excerpt(self, tmp_path):
        golden = (
            "**Global sections:** \N{SECTION SIGN}1\n\n"
            "1. **M1 - A**: a (Covers Contract \N{SECTION SIGN}2)\n"
            "2. **M2 - B**: b\n"
            "3. **M3 - C**: c (Covers Contract \N{SECTION SIGN}3)\n"
        )
        contract = "## 1 G\nG\n\n## 2 A\nFIRST-MARK\n\n## 3 C\nTHIRD-MARK\n"

        excerpts = await self._run(tmp_path, golden, contract)

        assert excerpts[2] == ""
        assert "THIRD-MARK" in excerpts[3] and "FIRST-MARK" not in excerpts[3]


class TestGenerateMilestone:
    def _agent(self):
        agent = LSEAgent()
        agent._render_milestone_prompt = MagicMock(return_value=("S", "H"))
        agent._generate_with_retry = AsyncMock(return_value="content")
        return agent

    async def test_composes_render_and_retry(self):
        agent = self._agent()

        result = await agent._generate_milestone(
            7, "T", "D", "plan", contract_excerpt="X"
        )

        agent._render_milestone_prompt.assert_called_once_with(
            7, "T", "D", "plan", contract_excerpt="X"
        )
        agent._generate_with_retry.assert_awaited_once_with(("S", "H"), 7)
        assert result == (7, "content")

    async def test_no_excerpt_is_passed_as_an_empty_string_by_keyword(self):
        agent = self._agent()

        await agent._generate_milestone(1, "T", "D", "P")

        agent._render_milestone_prompt.assert_called_once_with(
            1, "T", "D", "P", contract_excerpt=""
        )


def _archive(tmp_path, titles, start, agent=None, excerpts=None):
    agent = agent or LSEAgent()
    entries = [(n, title, "D") for n, title in enumerate(titles)]
    agent._archive_lse_inputs(entries, "PLAN", excerpts or {}, start, str(tmp_path))
    return tmp_path / ".ai" / "synthesis"


def _index_lines(directory):
    return (directory / "INDEX.md").read_text(encoding="utf-8").splitlines()


def _cells(line):
    return [cell.strip() for cell in line.split("|")[1:-1]]


class TestArchive:
    async def test_archive_exists_before_the_first_generation(self, tmp_path):
        agent = LSEAgent()
        directory = tmp_path / ".ai" / "synthesis"
        seen = []

        async def compose(number, *args, **kwargs):
            if not seen:
                seen.append(sorted(path.name for path in directory.iterdir()))
            return (number, _body(number))

        agent._generate_milestone = compose

        await agent._run_phase2_generation(
            [(1, "A", "a"), (2, "B", "b")], "PLAN", {}, 1, str(tmp_path)
        )

        assert seen == [
            [
                "INDEX.md",
                "MILESTONE_1.prompt.md",
                "MILESTONE_2.prompt.md",
                "SYSTEM.md",
            ]
        ]
        assert (directory / "SYSTEM.md").read_text(encoding="utf-8") == PERSONA_TEXT

    async def test_gather_passes_five_positional_arguments(self, tmp_path):
        agent = LSEAgent()
        agent._archive_lse_inputs = MagicMock()
        _composer(agent)
        entries, excerpts = [(1, "A", "a")], {0: "x"}

        await agent._run_phase2_generation(
            entries, "PLAN", excerpts, 3, str(tmp_path)
        )

        agent._archive_lse_inputs.assert_called_once_with(
            entries, "PLAN", excerpts, 3, str(tmp_path)
        )

    def test_index_accumulates_across_runs(self, tmp_path):
        _archive(tmp_path, ["Alpha", "Beta"], 4)
        directory = _archive(tmp_path, ["Gamma"], 6)

        lines = _index_lines(directory)

        assert lines[:2] == [INDEX_HEADER, INDEX_SEPARATOR]
        assert [_cells(line)[1] for line in lines[2:]] == ["Alpha", "Beta", "Gamma"]

    def test_a_replanned_milestone_replaces_its_row(self, tmp_path):
        _archive(tmp_path, ["Alpha", "Beta"], 4)
        directory = _archive(tmp_path, ["Beta again"], 5)

        rows = [_cells(line)[:2] for line in _index_lines(directory)[2:]]

        assert rows == [["4", "Alpha"], ["5", "Beta again"]]

    def test_rows_sort_by_number(self, tmp_path):
        _archive(tmp_path, ["Ten"], 10)
        directory = _archive(tmp_path, ["Nine"], 9)

        assert [_cells(line)[0] for line in _index_lines(directory)[2:]] == ["9", "10"]

    def test_model_cell_is_the_configured_model(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            engineering, "get_default_gemini_model", lambda: "gemini-test"
        )

        directory = _archive(tmp_path, ["A"], 1)

        assert _cells(_index_lines(directory)[2])[2] == "gemini-test"

    @pytest.mark.parametrize(
        ("human", "excerpt", "cells"),
        [
            ("x" * 1234, "y" * 1500, ["1,234", "1,500"]),
            (
                "x" * 1233 + "\N{LATIN SMALL LETTER E WITH ACUTE}",
                "y" * 1499 + "\N{LATIN SMALL LETTER E WITH ACUTE}",
                ["1,235", "1,501"],
            ),
        ],
    )
    def test_sizes_are_grouped_utf8_bytes(self, tmp_path, human, excerpt, cells):
        agent = LSEAgent()
        agent._render_milestone_prompt = MagicMock(return_value=("S", human))

        directory = _archive(tmp_path, ["A"], 1, agent=agent, excerpts={0: excerpt})

        assert _cells(_index_lines(directory)[2])[3:5] == cells

    @pytest.mark.parametrize(
        ("excerpt", "cell"),
        [
            ("### 5.3 A\n### 5.3b B\n", "5.3, 5.3b"),
            ("## 1 A\n### 1.1 B\n## 1 C\n", "1, 1.1"),
            ("## 2 A\n```\n## 9 fenced\n```\n", "2"),
            ("", "\N{EM DASH}"),
        ],
    )
    def test_sections_cell(self, tmp_path, excerpt, cell):
        directory = _archive(tmp_path, ["A"], 1, excerpts={0: excerpt})

        assert _cells(_index_lines(directory)[2])[5] == cell

    def test_unrenumbered_entries_use_the_file_number_and_own_inputs(self, tmp_path):
        agent = LSEAgent()
        entries = [(20, "A", "first scope"), (21, "B", "second scope")]
        excerpts = {0: "## 1 one\n", 1: "## 2 two\n"}

        agent._archive_lse_inputs(entries, "PLAN", excerpts, 6, str(tmp_path))

        directory = tmp_path / ".ai" / "synthesis"
        assert sorted(path.name for path in directory.glob("*.prompt.md")) == [
            "MILESTONE_6.prompt.md",
            "MILESTONE_7.prompt.md",
        ]
        assert [_cells(line)[0] for line in _index_lines(directory)[2:]] == ["6", "7"]
        for index, (_, title, description) in enumerate(entries):
            _, human = agent._render_milestone_prompt(
                6 + index,
                title,
                description,
                "PLAN",
                contract_excerpt=excerpts[index],
            )
            path = directory / f"MILESTONE_{6 + index}.prompt.md"
            assert path.read_text(encoding="utf-8") == human

    def test_a_pipe_in_a_title_is_not_escaped(self, tmp_path):
        directory = _archive(tmp_path, ["A | B"], 1)

        row = _index_lines(directory)[2]
        assert row.startswith("| 1 | A | B | model-from-config |")

    def test_logs_the_archive_line(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)

        directory = _archive(tmp_path, ["A", "B"], 1)

        assert (
            "app.core.agents.engineering",
            logging.INFO,
            ARCHIVE_LOG.format(2, directory),
        ) in caplog.record_tuples


class TestFilesWritten:
    async def test_one_response_is_one_milestone(self, tmp_path):
        def text(number):
            return (
                f"### Milestone {number}: \N{HORIZONTAL ELLIPSIS}\n\nbody\n"
                "### Milestone 99: decoy\n"
            )

        agent = LSEAgent()
        agent._generate_with_retry = AsyncMock(
            side_effect=lambda prompt, number: text(number)
        )
        entries = [(1, "A", "a"), (2, "B", "b"), (3, "C", "c")]

        await agent._run_phase2_generation(entries, "PLAN", {}, 1, str(tmp_path))

        assert agent._generate_with_retry.await_count == 3
        for number in (1, 2, 3):
            path = tmp_path / ".ai" / "milestones" / f"MILESTONE_{number}.md"
            assert path.read_bytes() == text(number).encode("utf-8")

    async def test_files_and_headings_are_numbered_from_the_start(self, tmp_path):
        agent = LSEAgent()
        _composer(agent, lambda number: "### Milestone 20: T\n\nbody\n")

        await agent._run_phase2_generation(
            [(20, "A", "a"), (21, "B", "b")], "PLAN", {}, 6, str(tmp_path)
        )

        directory = tmp_path / ".ai" / "milestones"
        for number in (6, 7):
            text = (directory / f"MILESTONE_{number}.md").read_text(encoding="utf-8")
            assert text == f"### Milestone {number}: T\n\nbody\n"

    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("M1 - Timing", "Timing"),
            ("M1 \N{EN DASH} Timing", "Timing"),
            ("M1 \N{EM DASH} Timing", "Timing"),
            ("M1: Timing", "Timing"),
            ("Report (M6)", "Report"),
        ],
    )
    def test_local_labels_are_stripped_from_the_title(self, tmp_path, title, expected):
        rest = "\nM1 - body (M6)\n### Milestone 3: M3 - later (M3)\n"

        path = LSEAgent()._write_milestone(
            10, f"### Milestone 3: {title}{rest}", str(tmp_path)
        )

        assert path == tmp_path / ".ai" / "milestones" / "MILESTONE_10.md"
        assert path.read_text(encoding="utf-8") == (
            f"### Milestone 10: {expected}{rest}"
        )

    @pytest.mark.parametrize(
        "title",
        ["M2M Bridge", "M2-Bridge", "M2", "(M6)", "M1 - ", "Retry M2 - later"],
    )
    def test_other_titles_are_kept(self, tmp_path, title):
        path = LSEAgent()._write_milestone(
            10, f"### Milestone 3: {title}\nbody\n", str(tmp_path)
        )

        assert path.read_text(encoding="utf-8") == (
            f"### Milestone 10: {title}\nbody\n"
        )

    def test_a_title_left_blank_keeps_the_content(self, monkeypatch):
        no_lookahead = (
            r"^[ \t]*M\d+(?:[ \t]+[-" "\N{EN DASH}\N{EM DASH}" r"]|:)[ \t]+"
        )
        monkeypatch.setattr(
            engineering, "_LOCAL_LABEL_LEAD_RE", re.compile(no_lookahead)
        )
        content = "### Milestone 10: M1 - \nbody\n"

        assert engineering._strip_local_label(content) == content

    def test_no_heading_is_written_unchanged_and_warned(self, tmp_path, caplog):
        content = "# Title (M1)\nbody\n"

        path = LSEAgent()._write_milestone(8, content, str(tmp_path))

        assert path.read_text(encoding="utf-8") == content
        assert _messages(caplog) == [NO_HEADING.format(8)]

    def test_a_colonless_heading_loses_its_title(self, tmp_path):
        path = LSEAgent()._write_milestone(
            7, "### Milestone 3 - Title\n\nbody\n", str(tmp_path)
        )

        assert path.read_text(encoding="utf-8") == "### Milestone 7:\n\nbody\n"


def _compose_failing_second(agent, outcome):
    """Make the composer's second call raise or return ``outcome``."""
    calls = []

    async def compose(number, *args, **kwargs):
        calls.append(number)
        if len(calls) != 2:
            return (number, _body(number))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    agent._generate_milestone = compose


class TestFailedRuns:
    async def test_a_cancelled_task_fails_the_run(self, tmp_path):
        state = _state(tmp_path)
        agent = _agent_with_mocks(plan=THREE_PLAN)
        _compose_failing_second(agent, asyncio.CancelledError())

        with pytest.raises(RuntimeError) as raised:
            await agent.execute(state)

        assert "Missing milestones: [2]. Errors: ['CancelledError: ']" in str(
            raised.value
        )
        milestones = _milestone(state, 1).parent
        assert list(milestones.glob("MILESTONE_?.md")) == []
        assert len(list(_synthesis(state).glob("*.prompt.md"))) == 3

    @pytest.mark.parametrize("shape", ["bad", (1,), (1, "x", "y")])
    async def test_a_result_of_the_wrong_shape_fails_the_run(self, tmp_path, shape):
        agent = _agent_with_mocks()
        _compose_failing_second(agent, shape)

        with pytest.raises(RuntimeError) as raised:
            await agent.execute(_state(tmp_path))

        assert str(raised.value).endswith(
            f"Errors: {[f'invalid result shape: {shape!r}']}"
        )

    async def test_a_failed_generation_writes_nothing(self, tmp_path):
        agent = _agent_with_mocks()
        agent._write_milestone = MagicMock()
        _compose_failing_second(agent, RuntimeError("boom"))

        with pytest.raises(RuntimeError, match="Incomplete milestone generation"):
            await agent.execute(_state(tmp_path))

        agent._write_milestone.assert_not_called()

    @pytest.mark.parametrize("error", [OSError("disk"), KeyboardInterrupt()])
    async def test_a_failed_write_removes_only_the_window(
        self, tmp_path, monkeypatch, error
    ):
        state = _state(tmp_path)
        kept = _seed(state, 1)
        _fail_write_of(monkeypatch, "MILESTONE_3.md", error)

        with pytest.raises(type(error)) as raised:
            await _agent_with_mocks(plan=THREE_PLAN, start=2).execute(state)

        assert raised.value is error
        assert not any(_milestone(state, n).exists() for n in (2, 3, 4))
        assert kept.read_text(encoding="utf-8") == "keep\n"

    async def test_a_failed_unlink_does_not_stop_the_cleanup(
        self, tmp_path, monkeypatch, caplog
    ):
        state = _state(tmp_path)
        _fail_write_of(monkeypatch, "MILESTONE_3.md", KeyboardInterrupt())
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name == "MILESTONE_1.md":
                raise OSError("locked")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)

        with pytest.raises(KeyboardInterrupt):
            await _agent_with_mocks(plan=THREE_PLAN).execute(state)

        assert not _milestone(state, 2).exists()
        assert _warnings(caplog) == []

    def test_a_missing_file_removes_the_window(self, tmp_path):
        paths = _window(tmp_path, "one\n", "two\n")

        with pytest.raises(RuntimeError) as raised:
            LSEAgent()._check_phase2_results([], _entries(2), 2, str(tmp_path))

        assert str(raised.value) == "Missing expected milestone files: {3}"
        assert not paths[1].exists()
        assert paths[0].exists()

    def test_near_miss_names_do_not_fill_the_window(self, tmp_path):
        directory = tmp_path / ".ai" / "milestones"
        directory.mkdir(parents=True)
        for name in (
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
        ):
            (directory / name).write_text("x", encoding="utf-8")

        with pytest.raises(RuntimeError) as raised:
            LSEAgent()._check_phase2_results([], _entries(1), 3, str(tmp_path))

        assert str(raised.value) == "Missing expected milestone files: {3}"

    async def test_gather_failure_message_names_file_numbers(self, tmp_path):
        agent = LSEAgent()
        _compose_failing_second(agent, ValueError("x"))

        with pytest.raises(RuntimeError) as raised:
            await agent._run_phase2_generation(
                [(1, "A", "a"), (2, "B", "b"), (3, "C", "c")],
                "PLAN",
                {},
                6,
                str(tmp_path),
            )

        assert str(raised.value) == (
            "Incomplete milestone generation: 2/3 succeeded. Missing milestones: "
            "[7]. Errors: ['ValueError: x']"
        )


NESTED_CONTRACT = (
    "## 1 G\ng\n\n## 4 S\ns\n\n### 4.1 A\na\n\n#### 4.1.1 B\nb\n\n### 4.2 C\nc\n"
)
GLOBAL_ONE = "**Global sections:** \N{SECTION SIGN}1\n"
COVER_ONE = "\n1. **M1 - A**: a (Covers Contract \N{SECTION SIGN}1)\n"


class TestCoverageWarning:
    async def _run(self, tmp_path, contract, golden):
        agent = _agent_with_mocks(
            plan="1. **M1 - A**: a\n",
            contract=contract,
            golden=golden,
            real=("_compute_scope_map", "_slice_to_excerpts"),
        )
        await agent.execute(_state(tmp_path))
        return agent

    def _dark(self, caplog):
        return [m for m in _messages(caplog) if m.startswith("contract sections")]

    async def test_ancestors_and_descendants_are_covered(self, tmp_path, caplog):
        contract = "## 4 S\n### 4.1 A\n#### 4.1.1 B\n### 4.2 C\n"
        golden = (
            "**Global sections:** \N{SECTION SIGN}4.1\n\n"
            "1. **M1 - A**: a (Covers Contract \N{SECTION SIGN}4.1)\n"
        )

        await self._run(tmp_path, contract, golden)

        assert self._dark(caplog) == [DARK.format(["4.2"])]

    async def test_an_empty_scope_map_warns_nothing(self, tmp_path, caplog):
        await self._run(tmp_path, NESTED_CONTRACT, "1. **M1 - A**: a\n")

        assert self._dark(caplog) == []

    async def test_a_covered_contract_warns_nothing(self, tmp_path, caplog):
        golden = "**Global sections:** \N{SECTION SIGN}1, \N{SECTION SIGN}4\n"

        await self._run(tmp_path, NESTED_CONTRACT, golden + COVER_ONE)

        assert self._dark(caplog) == []

    async def test_a_repeated_dark_id_is_named_once(self, tmp_path, caplog):
        contract = "## 1 G\n## 9 X\n## 9 Y\n"

        await self._run(tmp_path, contract, GLOBAL_ONE + COVER_ONE)

        assert self._dark(caplog) == [DARK.format(["9"])]

    async def test_a_gate_section_and_below_is_exempt(self, tmp_path, caplog):
        golden = (
            f"{GLOBAL_ONE}**Gate sections:** \N{SECTION SIGN}4.1\n{COVER_ONE}"
        )

        await self._run(tmp_path, NESTED_CONTRACT, golden)

        assert self._dark(caplog) == [DARK.format(["4", "4.2"])]

    @pytest.mark.parametrize(
        "gate",
        [
            "**Gate sections:**\n4 and 4.1 are described below\n",
            "```\n**Gate sections:** \N{SECTION SIGN}4\n```\n",
            "**Gate sections:** `\N{SECTION SIGN}4`\n",
        ],
    )
    async def test_a_gate_line_without_a_payload_names_no_gate(
        self, tmp_path, caplog, gate
    ):
        await self._run(
            tmp_path, NESTED_CONTRACT, f"{gate}\n{GLOBAL_ONE}{COVER_ONE}"
        )

        assert self._dark(caplog) == [DARK.format(["4", "4.1", "4.1.1", "4.2"])]

    async def test_a_gate_is_in_no_excerpt(self, tmp_path, caplog):
        contract = (
            "## 1 G\ng\n\n## 7 T\n### 7.1 A\nONE\n### 7.2 B\nTWO\n"
            "#### 7.2.1 C\nTHREE\n"
        )
        golden = (
            f"{GLOBAL_ONE}**Gate sections:** \N{SECTION SIGN}7.2\n\n"
            "1. **M1 - A**: a (Covers Contract \N{SECTION SIGN}7.1)\n"
        )

        agent = await self._run(tmp_path, contract, golden)

        assert self._dark(caplog) == []
        excerpt = agent._generate_milestone.call_args.kwargs["contract_excerpt"]
        assert "ONE" in excerpt
        assert "TWO" not in excerpt and "THREE" not in excerpt

    async def test_a_ranged_gate_is_expanded(self, tmp_path, caplog):
        contract = "## 1 G\n## 7 T\n### 7.1 a\n### 7.2 b\n### 7.3 c\n### 7.4 d\n"
        gate = "**Gate sections:** \N{SECTION SIGN}7.1\N{EN DASH}7.3\n"

        await self._run(tmp_path, contract, f"{GLOBAL_ONE}{gate}{COVER_ONE}")

        assert self._dark(caplog) == [DARK.format(["7", "7.4"])]


ONE_PLAN = "1. **M1 - A**: a\n"


class TestSweepsThroughExecute:
    async def test_a_cut_regex_literal_in_the_contract_is_warned_once(
        self, tmp_path, caplog
    ):
        agent = _agent_with_mocks(
            contract=f'x = {CUT_LITERAL})\n', real=("_warn_strip_casualties",)
        )

        await agent.execute(_state(tmp_path))

        assert _messages(caplog) == [REGEX_WARNING + CUT_LITERAL]

    async def test_a_cut_code_span_in_an_unsliced_section_is_warned_once(
        self, tmp_path, caplog
    ):
        line = f"Write {TICK}tag {PRODUCES} a/b{TICK} here."
        agent = _agent_with_mocks(
            contract=f"## 9 Unsliced\n{line}\n", real=("_warn_strip_casualties",)
        )

        await agent.execute(_state(tmp_path))

        assert _messages(caplog) == [SPAN_WARNING + line]

    @pytest.mark.parametrize(
        ("line", "warning"),
        [
            (
                "The module contains no stubs.",
                "Milestone 1 prescribes an absence without the inspection-only "
                "marker (a test may assert a later method is absent): ",
            ),
            (
                "The test asserts `execute` raises NotImplementedError.",
                "Milestone 1 pins a placeholder body to NotImplementedError (the "
                "milestone that fills it in will break the test): ",
            ),
            (
                "Verify no read of the key for routing.",
                "Milestone 1 verifies a scoped absence (test it behaviourally; a "
                "source grep breaks when a later milestone uses the name for another "
                "purpose): ",
            ),
        ],
    )
    async def test_each_absence_scan_warns(self, tmp_path, caplog, line, warning):
        agent = _agent_with_mocks(
            plan=ONE_PLAN,
            real=("_warn_absence_prescriptions",),
            content=lambda number: f"### Milestone {number}: A\n\n{line}\n",
        )

        await agent.execute(_state(tmp_path))

        assert _messages(caplog) == [warning + line]

    def _negated_agent(self, excerpts=None):
        agent = _agent_with_mocks(
            plan=ONE_PLAN,
            golden="1. **M1 - A**: It is NOT the earliest of the three.\n",
            real=("_warn_negated_phrases", "_append_carries"),
            content=lambda n: (
                f"### Milestone {n}: A\n\nIt runs to the earliest of: a.\n"
            ),
        )
        agent._slice_to_excerpts.return_value = excerpts or {}
        return agent

    async def test_a_dropped_negation_is_warned(self, tmp_path, caplog):
        await self._negated_agent().execute(_state(tmp_path))

        assert _messages(caplog) == [
            "Milestone 1 states un-negated a phrase its directive text states only "
            "after NOT, NEVER or (not (check the line keeps the directive's "
            "polarity): line 3: the earliest of"
        ]

    async def test_the_negation_sweep_receives_the_excerpts(self, tmp_path, caplog):
        agent = self._negated_agent({1: "It runs to the earliest of: b.\n"})

        await agent.execute(_state(tmp_path))

        assert _messages(caplog) == []

    async def test_a_contradicted_signature_is_warned(self, tmp_path, caplog):
        contract = "`def run_it(x) -> int`\n"
        agent = _agent_with_mocks(
            plan=ONE_PLAN,
            contract=contract,
            golden="1. **M1 - A**: a\n",
            real=("_warn_contradicted_signatures", "_append_carries"),
            content=lambda n: (
                f"### Milestone {n}: A\n\nWrite `def run_it(x) -> str`.\n"
            ),
        )
        sweep = MagicMock(wraps=agent._warn_contradicted_signatures)
        agent._warn_contradicted_signatures = sweep
        state = _state(tmp_path)

        await agent.execute(state)

        assert sweep.call_args.args[1:] == (1, state["project_context"], contract)
        assert _messages(caplog) == [
            "Milestone 1 gives run_it a return type the directive text never states "
            "for it (it states int): line 3: -> str"
        ]

    async def test_the_post_write_steps_run_in_order(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        names = [
            "_append_carries",
            "_warn_absence_prescriptions",
            "_warn_negated_phrases",
            "_warn_contradicted_signatures",
        ]
        agent = _agent_with_mocks(real=tuple(names))
        order = []

        def spy(name):
            real = getattr(agent, name)

            def call(*args):
                order.append(name)
                assert _logged(caplog, "LSE wrote") == []
                return real(*args)

            setattr(agent, name, call)

        for name in names:
            spy(name)

        await agent.execute(_state(tmp_path))

        assert order == names
        assert len(_logged(caplog, "LSE wrote")) == 1


class TestWroteLine:
    async def test_a_clean_run_logs_it(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)

        await _agent_with_mocks().execute(_state(tmp_path))

        assert _logged(caplog, "LSE wrote") == [
            "LSE wrote 2 milestone file(s) starting at MILESTONE_1.md."
        ]

    @pytest.mark.parametrize("failure", ["gather", "check", "append"])
    async def test_a_failed_run_does_not_log_it(self, tmp_path, caplog, failure):
        caplog.set_level(logging.INFO)
        agent = _agent_with_mocks(real=("_append_carries",))
        if failure == "gather":
            _compose_failing_second(agent, RuntimeError("boom"))
        elif failure == "check":
            # The writer leaves the second planned file off the disk.
            real_write = agent._write_milestone
            agent._write_milestone = lambda n, *args: (
                real_write(n, *args) if n == 1 else None
            )
        else:
            agent._append_carries = MagicMock(side_effect=OSError("disk"))

        with pytest.raises((RuntimeError, OSError)):
            await agent.execute(_state(tmp_path))

        assert _logged(caplog, "LSE wrote") == []


def _carried_agent(plan, golden, contract=""):
    """Return an agent with the real carry, finalize and append steps."""
    return _agent_with_mocks(
        plan=plan,
        golden=golden,
        contract=contract,
        real=("_finalize_plan", "_append_carries", "_render_milestone_prompt"),
    )


class TestCarriedTextThroughExecute:
    async def test_offset_window_appends_the_cleaned_bullets(self, tmp_path):
        golden = (
            "1. **M1 - A**: a\n"
            f"   *Must-carry (amendment #12):* keep {TICK}{PRODUCES} a.b{TICK}\n"
            "2. **M2 - B**: b\n"
        )
        state = _state(tmp_path)
        for number in range(1, 6):
            _seed(state, number)

        await _carried_agent(golden, golden).execute(state)

        assert _milestone(state, 6).read_text(encoding="utf-8") == _appended(
            _body(6).rstrip("\n"), "1. **M1 - A**: a\n   *Must-carry:* keep"
        )
        assert _milestone(state, 7).read_text(encoding="utf-8") == _appended(
            _body(7).rstrip("\n"), "2. **M2 - B**: b"
        )
        assert _milestone(state, 5).read_text(encoding="utf-8") == "keep\n"

    async def test_an_offset_golden_keys_carried_text_by_position(self, tmp_path):
        golden = "20. **M1 - A**: twentieth\n21. **M2 - B**: twenty-first\n"
        state = _state(tmp_path)
        _seed(state, 5)

        await _carried_agent(golden, golden).execute(state)

        six = _milestone(state, 6).read_text(encoding="utf-8").split(HEADING)[1]
        seven = _milestone(state, 7).read_text(encoding="utf-8").split(HEADING)[1]
        assert "twentieth" in six and "twenty-first" not in six
        assert "twenty-first" in seven and "twentieth" not in seven

    async def test_no_golden_appends_nothing(self, tmp_path):
        state = _state(tmp_path)

        await _carried_agent(TWO_PLAN, "").execute(state)

        assert _milestone(state, 1).read_text(encoding="utf-8") == _body(1)

    async def test_an_unresolvable_reference_stops_before_the_model(self, tmp_path):
        golden = "1. **M1 - A**: a\n*Carry:* \N{SECTION SIGN}4 (9)\n"
        agent = _carried_agent(golden, golden, contract="## 4 S\n(1) rule\n")
        agent._generate_with_retry = AsyncMock()
        del agent._generate_milestone
        state = _state(tmp_path)

        with pytest.raises(RuntimeError, match="unresolvable reference"):
            await agent.execute(state)

        agent._generate_with_retry.assert_not_called()
        assert not _milestone(state, 1).parent.exists()
        assert list(_synthesis(state).iterdir()) == [
            _synthesis(state) / "WARNINGS.md"
        ]
        assert _record_text(state).endswith(
            "Stopped by RuntimeError after 0 warning(s).\n\n"
        )

    async def test_carried_absence_lines_are_not_swept(self, tmp_path, caplog):
        golden = "1. **M1 - A**: The module contains no stubs.\n"
        agent = _agent_with_mocks(
            plan=ONE_PLAN,
            golden=golden,
            real=("_append_carries", "_warn_absence_prescriptions"),
        )
        state = _state(tmp_path)

        await agent.execute(state)

        assert _messages(caplog) == []
        assert "The module contains no stubs." in _milestone(state, 1).read_text(
            encoding="utf-8"
        )

    async def test_the_archived_prompt_has_no_carried_section(self, tmp_path):
        golden = "1. **M1 - A**: a\n"
        state = _state(tmp_path)

        await _carried_agent(golden, golden).execute(state)

        prompt = _synthesis(state) / "MILESTONE_1.prompt.md"
        assert HEADING not in prompt.read_text(encoding="utf-8")
        assert HEADING in _milestone(state, 1).read_text(encoding="utf-8")

    async def test_the_append_is_logged(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)

        await _carried_agent(THREE_PLAN, THREE_PLAN).execute(_state(tmp_path))

        assert (
            "Appended the directive's own text to 3 milestone file(s) under "
            "'## Carried from the directive'."
        ) in caplog.messages

    async def test_the_gate_line_is_found_after_the_globals_line(
        self, tmp_path, caplog
    ):
        golden = (
            f"{GLOBAL_ONE}**Gate sections:** \N{SECTION SIGN}4.1\n{COVER_ONE}"
        )
        agent = _agent_with_mocks(
            plan=ONE_PLAN,
            contract=NESTED_CONTRACT,
            golden=golden,
            real=("_compute_scope_map",),
        )
        await agent.execute(_state(tmp_path))

        assert _messages(caplog) == [DARK.format(["4", "4.2"])]

    async def test_carry_references_resolve_against_the_contract(self, tmp_path):
        bullet = "1. **M1 - A**: a\n*Carry:* \N{SECTION SIGN}4 (1)"
        # The plan has no section 4; only the contract does.
        carried = _carried_agent(ONE_PLAN, f"{bullet}\n", "## 4 S\n(1) rule\n")
        state = _state(tmp_path)

        await carried.execute(state)

        assert _milestone(state, 1).read_text(encoding="utf-8").endswith(
            f"{bullet}\n\n*From the contract: \N{SECTION SIGN}4 (1)*\n\n(1) rule\n"
        )

    async def test_a_planner_written_heading_is_cut_and_recorded(self, tmp_path):
        head = "### Milestone 1: T\n\nbody"
        agent = _agent_with_mocks(
            plan=ONE_PLAN,
            golden="1. **M1 - A**: a\n",
            real=("_append_carries",),
            content=lambda n: f"{head}\n\n{HEADING}\n\nplanner copy\nmore\n",
        )
        state = _state(tmp_path)

        await agent.execute(state)

        assert _milestone(state, 1).read_text(encoding="utf-8") == _appended(
            head, "1. **M1 - A**: a"
        )
        assert f"- {HEADING_WARNING.format(1, 5, 4)}\n" in _record_text(state)


class TestWarningsRecord:
    async def test_warnings_and_errors_are_recorded(self, tmp_path, caplog):
        caplog.set_level(logging.INFO, logger="app.core.agents.engineering")
        agent = _agent_with_mocks()

        def log(*args):
            engineering.logger.info("quiet")
            engineering.logger.warning("first %s", "one")
            engineering.logger.error("second\nline")

        agent._warn_strip_casualties.side_effect = log
        state = _state(tmp_path)

        await agent.execute(state)

        assert _record_text(state) == (
            "## SD_01_X.md\n\n- first one\n- second\n  line\n\n2 warning(s).\n\n"
        )
        assert {"quiet", "first one", "second\nline"} <= set(caplog.messages)

    async def test_a_warning_is_on_disk_before_the_run_ends(self, tmp_path):
        agent = _agent_with_mocks()
        agent._warn_strip_casualties.side_effect = lambda *a: (
            engineering.logger.warning("early")
        )
        state = _state(tmp_path)
        seen = []

        async def compose(number, *args, **kwargs):
            seen.append(_record_text(state))
            return (number, _body(number))

        agent._generate_milestone = compose

        await agent.execute(state)

        assert seen[0] == "## SD_01_X.md\n\n- early\n"

    async def test_a_clean_run(self, tmp_path):
        state = _state(tmp_path)

        await _agent_with_mocks().execute(state)

        assert _record_text(state) == "## SD_01_X.md\n\n0 warning(s).\n\n"

    @pytest.mark.parametrize(
        ("step", "error", "warn", "body"),
        [
            (
                "_finalize_plan",
                RuntimeError("stop"),
                True,
                "- w\n\nStopped by RuntimeError after 1 warning(s).",
            ),
            (
                "_finalize_plan",
                asyncio.CancelledError(),
                False,
                "Stopped by CancelledError after 0 warning(s).",
            ),
            (
                "_derive_stage65_sidecars",
                RuntimeError("stop"),
                False,
                "Stopped by RuntimeError after 0 warning(s).",
            ),
        ],
    )
    async def test_a_stopped_run(self, tmp_path, step, error, warn, body):
        agent = _agent_with_mocks()
        getattr(agent, step).side_effect = error
        if warn:
            agent._warn_strip_casualties.side_effect = lambda *a: (
                engineering.logger.warning("w")
            )
        state = _state(tmp_path)

        with pytest.raises(type(error)) as raised:
            await agent.execute(state)

        assert raised.value is error
        assert _record_text(state) == f"## SD_01_X.md\n\n{body}\n\n"

    async def test_a_second_run_appends(self, tmp_path):
        state = _state(tmp_path)
        await _agent_with_mocks().execute(state)

        await _agent_with_mocks().execute(_state(tmp_path, name="SD_02_Y.md"))

        assert _record_text(state) == (
            "## SD_01_X.md\n\n0 warning(s).\n\n## SD_02_Y.md\n\n0 warning(s).\n\n"
        )

    @pytest.mark.parametrize("fails", [False, True])
    async def test_the_filter_is_detached(self, tmp_path, fails):
        agent = _agent_with_mocks()
        if fails:
            agent._finalize_plan.side_effect = RuntimeError("stop")
        state = _state(tmp_path)
        try:
            await agent.execute(state)
        except RuntimeError:
            pass
        before = _record_text(state)

        engineering.logger.warning("after the run")

        assert _record_text(state) == before
        assert not any(
            isinstance(item, engineering._WarningsRecord)
            for item in engineering.logger.filters
        )

    async def test_an_unwritable_record_changes_nothing(self, tmp_path, caplog):
        state = _state(tmp_path)
        (_synthesis(state) / "WARNINGS.md").mkdir(parents=True)
        agent = _agent_with_mocks(start=6)
        agent._warn_strip_casualties.side_effect = lambda *a: (
            engineering.logger.warning("still heard")
        )

        result = await agent.execute(state)

        assert result == _expected_result(state, 6, 7)
        assert "still heard" in caplog.messages

    @pytest.mark.parametrize(
        ("message", "args", "line"),
        [
            ("x %d", ("not a number",), "- x %d\n"),
            ("x " + chr(0xD800), (), ""),
        ],
    )
    def test_filter_passes_every_record(self, tmp_path, message, args, line):
        record = engineering._WarningsRecord(str(tmp_path), "SD_01_X.md")
        entry = logging.LogRecord(
            "n", logging.WARNING, __file__, 1, message, args, None
        )

        assert record.filter(entry) is True

        path = tmp_path / ".ai" / "synthesis" / "WARNINGS.md"
        assert path.read_text(encoding="utf-8") == f"## SD_01_X.md\n\n{line}"

    @pytest.mark.parametrize("refusal", ["metadata", "directive"])
    async def test_a_refused_run_creates_nothing(self, tmp_path, refusal):
        state = _state(tmp_path)
        if refusal == "metadata":
            state["metadata"] = {}
        else:
            state["directive"] = ""

        with pytest.raises((KeyError, ValueError)):
            await _agent_with_mocks().execute(state)

        assert not (Path(state["project_context"]) / ".ai").exists()

    def test_every_write_creates_the_directory(self, tmp_path):
        record = engineering._WarningsRecord(str(tmp_path), "SD_01_X.md")
        shutil.rmtree(tmp_path / ".ai" / "synthesis")

        record.close(None)

        path = tmp_path / ".ai" / "synthesis" / "WARNINGS.md"
        assert path.read_text(encoding="utf-8") == "0 warning(s).\n\n"


async def test_mocked_sidecar_texts_reach_their_consumers(tmp_path):
    agent = _agent_with_mocks(
        plan=ONE_PLAN, contract="CONTRACT TEXT", golden="GOLDEN TEXT"
    )
    state = _state(tmp_path)

    await agent.execute(state)

    assert agent._finalize_plan.call_args.args[1:] == (
        ONE_PLAN,
        state["project_context"],
        state["metadata"]["directive_path"],
    )
    agent._warn_strip_casualties.assert_called_once_with(ONE_PLAN, "CONTRACT TEXT")
