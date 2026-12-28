"""The planner agent: construction, prompts, plan parsing and sidecar routing."""

import ast
import asyncio
import builtins
import inspect
import logging
import re
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import pytest

from app.core import llm_factory
from app.core.agents import engineering
from app.core.agents.engineering import (
    _CONTRACT_HEADING_RE,
    LSEAgent,
    _extract_golden_path,
    _load_lse_persona,
    _mask_code,
    _NoRetryError,
    _normalize_section_id,
    _parse_plan,
    _strip_produces_tags,
)
from app.core.utils import resolve_blueprints_dir

MODEL = "test-model"
PERSONA = "You are the planner \N{EM DASH} test persona.\n"


@pytest.fixture
def persona_dir(tmp_path, monkeypatch) -> Path:
    """A blueprints directory holding only the persona, seen by the persona loader."""
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "LEAD_SYSTEMS_ENGINEER.md").write_text(PERSONA, encoding="utf-8")
    monkeypatch.setattr(engineering, "resolve_blueprints_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def get_model():
    with patch.object(engineering, "get_default_gemini_model", return_value=MODEL) as mock:
        yield mock


@pytest.fixture
def factory():
    with patch.object(llm_factory, "create_llm_client") as mock:
        yield mock


@pytest.fixture
def agent(persona_dir, get_model, factory) -> LSEAgent:
    return LSEAgent()


def _generate_returning(agent: LSEAgent, text: str) -> AsyncMock:
    result = llm_factory.LLMResult(
        text=text, finish_reason="STOP", output_tokens=1, reasoning_tokens=0
    )
    agent._llm.generate = AsyncMock(return_value=result)
    return agent._llm.generate


class TestConstruction:
    def test_factory_is_called_once_with_exactly_three_kwargs(
        self, persona_dir, get_model, factory
    ):
        agent = LSEAgent()

        factory.assert_called_once()
        assert factory.call_args.args == ()
        assert factory.call_args.kwargs == {
            "provider": "google",
            "model": MODEL,
            "max_output_tokens": 65536,
        }
        assert agent._llm is factory.return_value

    def test_model_and_persona_are_bound_once(self, persona_dir, get_model, factory):
        with patch.object(
            engineering, "_load_lse_persona", wraps=_load_lse_persona
        ) as load:
            agent = LSEAgent(llm_config={"model": "ignored"})

        get_model.assert_called_once_with()
        load.assert_called_once_with()
        assert agent._model == MODEL
        assert agent._persona == PERSONA

    def test_missing_model_fails_loud(self, persona_dir, factory):
        with patch.object(
            engineering, "get_default_gemini_model", side_effect=ValueError("no model")
        ):
            with pytest.raises(ValueError, match="no model"):
                LSEAgent()

        factory.assert_not_called()

    def test_missing_persona_raises_naming_path(
        self, tmp_path, monkeypatch, get_model, factory
    ):
        monkeypatch.setattr(engineering, "resolve_blueprints_dir", lambda: tmp_path)
        expected = tmp_path / "personas" / "LEAD_SYSTEMS_ENGINEER.md"

        with pytest.raises(RuntimeError) as error:
            LSEAgent()

        assert str(error.value).startswith(f"LSE persona file not found: {expected}")

    def test_persona_loader_has_one_return_and_one_raise(self):
        tree = ast.parse(inspect.getsource(_load_lse_persona))
        nodes = list(ast.walk(tree))

        assert sum(isinstance(node, ast.Return) for node in nodes) == 1
        assert sum(isinstance(node, ast.Raise) for node in nodes) == 1


def _is_placeholder(body: list[ast.stmt]) -> bool:
    """True when the whole body, docstring aside, is a stub statement."""
    if ast.get_docstring(ast.Module(body=body, type_ignores=[])) is not None:
        body = body[1:] or body
    if len(body) != 1:
        return False
    statement = body[0]
    if isinstance(statement, ast.Pass):
        return True
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
        return statement.value.value is Ellipsis
    if isinstance(statement, ast.Raise) and statement.exc is not None:
        raised = statement.exc
        if isinstance(raised, ast.Call):
            raised = raised.func
        return isinstance(raised, ast.Name) and raised.id == "NotImplementedError"
    return False


def _placeholder_names(source: str) -> list[str]:
    return [
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _is_placeholder(node.body)
    ]


def test_no_placeholder_function_bodies():
    source = Path(engineering.__file__).read_text(encoding="utf-8")

    assert _placeholder_names(source) == []


def test_placeholder_scan_reports_stubs_only():
    source = """\
class Empty:
    pass

def a():
    pass

async def b():
    ...

def c():
    \"\"\"Later.\"\"\"
    raise NotImplementedError

def d():
    raise NotImplementedError("later")

def e():
    return None

def f():
    raise ValueError("real")
"""
    assert _placeholder_names(source) == ["a", "b", "c", "d"]


class TestSharedHelpers:
    def test_directive_path(self, agent):
        state = {"agent_name": "lse", "metadata": {"directive_path": "/x/sd/SD-01.md"}}

        assert agent._directive_path(state) == Path("/x/sd/SD-01.md")

    def test_sidecar(self, agent):
        sidecar = agent._sidecar(Path("/x/sd/SD-01.md"), ".golden.md")

        assert sidecar == Path("/x/sd/SD-01.golden.md")


@pytest.mark.parametrize(
    "token, expected",
    [
        (" \N{SECTION SIGN} 4.7.1 ", "4.7.1"),
        ("\N{SECTION SIGN}\N{SECTION SIGN}4.1", "4.1"),
    ],
)
def test_normalize_section_id(token, expected):
    assert _normalize_section_id(token) == expected


class TestGeneratePlan:
    async def test_prompt_assembly_three_sections_in_order(self, agent):
        generate = _generate_returning(agent, "1. **M1 - A**: a")
        state = {"agent_name": "lse", "metadata": {}, "directive": "BUILD THE THING"}

        assert await agent._generate_plan(state) == "1. **M1 - A**: a"

        generate.assert_awaited_once()
        system, human = generate.await_args.args
        assert system == PERSONA
        lines = human.split("\n")
        headers = [line for line in lines if line.startswith("# ")]
        assert headers == [
            "# Directive Content",
            "# Supplementary Context",
            "# Output Instructions",
        ]
        _, directive, supplementary, instructions = human.split("# ")
        assert "BUILD THE THING" in directive
        assert (
            "For this planning step ONLY, output a brief numbered list. "
            "Do NOT generate full milestone specifications."
        ) in supplementary
        assert (
            "List each milestone as: N. **MN - Title**: Brief description of scope."
        ) in instructions

    async def test_logs_planning_mode_at_info(self, agent, caplog):
        caplog.set_level(logging.INFO, logger=engineering.__name__)
        generate = _generate_returning(agent, "plan")
        seen_at_call: list[str] = []

        async def record(system, prompt):
            seen_at_call.extend(caplog.messages)
            return generate.return_value

        generate.side_effect = record

        await agent._generate_plan({"agent_name": "lse", "metadata": {}, "directive": "d"})

        message = "Generating milestone plan in planning mode."
        assert seen_at_call == [message]
        [entry] = caplog.records
        assert (entry.name, entry.levelno) == (engineering.__name__, logging.INFO)


class TestExtractGoldenPath:
    def test_returns_the_body(self):
        text = (
            "# D\n## Distilled Wisdom (v2)\nintro\n### Golden Path (M1-M2)\n\n"
            "1. one\n2. two\n\n### Pitfalls\nx\n"
        )

        assert _extract_golden_path(text) == "1. one\n2. two"

    def test_missing_wisdom(self):
        assert _extract_golden_path("# D\n### Golden Path\nbody\n") is None

    def test_next_section_immediately_after_wisdom(self):
        text = "## Distilled Wisdom\n## Other\n### Golden Path\nbody\n"

        assert _extract_golden_path(text) is None

    def test_next_section_ends_the_body(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n## Other\nmore\n"

        assert _extract_golden_path(text) == "body"

    def test_h1_ends_the_body(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n# Top\nmore\n"

        assert _extract_golden_path(text) == "body"

    def test_h4_stays_in_the_body(self):
        text = "## Distilled Wisdom\n### Golden Path\nbody\n#### Sub\nmore\n"

        assert _extract_golden_path(text) == "body\n#### Sub\nmore"

    def test_heading_right_after_golden_path_leaves_no_body(self):
        text = "## Distilled Wisdom\n### Golden Path\n### Pitfalls\nx\n"

        assert _extract_golden_path(text) is None


class TestParsePlan:
    def test_bold_is_stripped_before_the_split(self):
        line = "12. **M12 - Derive: Sidecars and routing.**"

        assert _parse_plan(line) == [(12, "M12 - Derive", "Sidecars and routing.")]

    def test_em_dash(self):
        line = "1. Title \N{EM DASH} Scope"

        assert _parse_plan(line) == [(1, "Title", "Scope")]

    def test_en_dash_splits_and_bare_hyphen_does_not(self):
        plan = "1. A-b \N{EN DASH} c\n2. M2 - D"

        assert _parse_plan(plan) == [(1, "A-b", "c"), (2, "M2 - D", "")]

    def test_only_the_first_separator_splits(self):
        assert _parse_plan("1. A: b: c \N{EM DASH} d") == [
            (1, "A", "b: c \N{EM DASH} d")
        ]

    def test_marker_strip_takes_one_marker_and_a_space(self):
        plan = (
            "-1. A \N{EM DASH} a\n"
            "**2. B** \N{EM DASH} b\n"
            "- 3. C \N{EM DASH} c"
        )

        assert _parse_plan(plan) == [(3, "C", "c")]

    def test_asterisk_marker_is_stripped(self):
        assert _parse_plan("* 5. E \N{EM DASH} e") == [(5, "E", "e")]

    def test_non_entry_lines_are_not_joined(self):
        plan = "Here is the plan:\n\n1. **M1 - A**: a\n\nThat is all.\n"

        assert _parse_plan(plan) == [(1, "M1 - A", "a")]

    def test_indented_lines_are_skipped(self):
        plan = "1. A: a\n   1. Nested: n\n  - 2. Nested: n\n\t3. Nested: n\n  more\n2. B: b"

        assert _parse_plan(plan) == [(1, "A", "a"), (2, "B", "b")]


# The test file's own copies of the prompt literals.
EXPECTED_PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)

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

# Markers are split so that a tag strip over this file cannot cut the fixtures.
PRODUCES = "@" "produces:"
INCIDENT = "@" "incident:"


def test_prompt_contract_equals_the_literal():
    assert engineering._PROMPT_CONTRACT == EXPECTED_PROMPT_CONTRACT


def test_precedence_rule_equals_the_literal():
    assert engineering._PRECEDENCE_RULE == EXPECTED_PRECEDENCE_RULE


@pytest.mark.parametrize("surface, negative_half", ARITY_SURFACES)
def test_each_arity_surface_has_one_line_with_its_second_half(surface, negative_half):
    [line] = [
        line
        for line in engineering._PROMPT_CONTRACT.split("\n")
        if line.startswith("- ") and surface in line
    ]

    assert negative_half in line


class TestRenderMilestonePrompt:
    def test_blocks_headers_and_bodies_reach_the_human_content(self, agent):
        system, human = agent._render_milestone_prompt(1, "T", "D", "PLAN")

        assert system == PERSONA
        for header in (
            "VERBATIM FIDELITY (CRITICAL)",
            "AMENDMENT-BLOCK PRESERVATION (CRITICAL)",
            "BINARY PROHIBITION SURFACES (CRITICAL)",
            "ENUMERATION-ARITY PRESERVATION (CRITICAL)",
        ):
            assert f"## {header}" in human
        for body in (
            "exception class names",
            "amendment provenance",
            "rejected alternative",
        ):
            assert body in human
        for surface, negative_half in ARITY_SURFACES:
            assert surface in human
            assert negative_half in human
        assert human.endswith(EXPECTED_PROMPT_CONTRACT)

    def test_assembly_with_an_excerpt(self, agent):
        _, human = agent._render_milestone_prompt(
            3, "Title", "Scope.", "THE PLAN", "THE EXCERPT"
        )

        assert human == (
            "# Directive Content\n\n"
            "THE PLAN\n\n"
            "# Supplementary Context\n\n"
            "Milestone Number: 3\n"
            "Milestone Title: Title\n"
            "Milestone Description: Scope.\n"
            "\n## Contract\n\n"
            "In-scope Contract Excerpt \N{EM DASH} the authoritative source for every "
            "prescription below:\n\n"
            "```markdown\n"
            "THE EXCERPT\n"
            "```\n\n"
            f"{EXPECTED_PRECEDENCE_RULE}\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (Title).\n\n"
            f"{EXPECTED_PROMPT_CONTRACT}"
        )

    def test_assembly_without_an_excerpt(self, agent):
        _, human = agent._render_milestone_prompt(3, "Title", "Scope.", "THE PLAN")

        assert human == (
            "# Directive Content\n\n"
            "THE PLAN\n\n"
            "# Supplementary Context\n\n"
            "Milestone Number: 3\n"
            "Milestone Title: Title\n"
            "Milestone Description: Scope.\n"
            "\n"
            "# Output Instructions\n\n"
            "Generate the complete technical specification for Milestone 3 (Title).\n\n"
            f"{EXPECTED_PROMPT_CONTRACT}"
        )

    def test_plan_section_holds_only_the_plans_own_header(self, agent):
        header = "## VERBATIM FIDELITY (CRITICAL)"

        _, content = agent._render_milestone_prompt(1, "T", "D", f"{header}\nx")

        assert content[: content.index("# Supplementary Context")].count(header) == 1
        assert content.count(header) == 2

    def test_reads_and_writes_nothing_and_calls_no_model(self, agent, monkeypatch):
        def refuse(*args, **kwargs):
            raise AssertionError("the renderer touched a file")

        with monkeypatch.context() as patched:
            patched.setattr(Path, "read_text", refuse)
            patched.setattr(Path, "write_text", refuse)
            patched.setattr(builtins, "open", refuse)
            result = agent._render_milestone_prompt(2, "T", "D", "PLAN", "EXCERPT")

        assert isinstance(result, tuple) and len(result) == 2
        agent._llm.generate.assert_not_called()

    def test_both_inputs_lose_produces_tags_and_keep_incident_tags(self, agent):
        plan = (
            f"Plan rule stays. {PRODUCES} SD-01/plan-tag\n"
            f"Plan pair stays. {PRODUCES} SD-01/plan-two {INCIDENT} plan-incident-1\n"
        )
        excerpt = (
            f"Contract rule stays (`{PRODUCES} SD-02/contract-tag`). More.\n"
            f"Contract pair stays. {PRODUCES} SD-02/contract-two "
            f"{INCIDENT} contract-incident-2\n"
        )

        _, human = agent._render_milestone_prompt(1, "T", "D", plan, excerpt)

        assert PRODUCES not in human
        for identifier in ("plan-tag", "plan-two", "contract-tag", "contract-two"):
            assert identifier not in human
        assert "Plan rule stays.\n" in human
        assert f"Plan pair stays. {INCIDENT} plan-incident-1\n" in human
        assert "Contract rule stays. More.\n" in human
        assert f"Contract pair stays. {INCIDENT} contract-incident-2\n" in human

    def test_wrapped_tag_in_the_excerpt_is_removed(self, agent):
        excerpt = f"Keep the wrapped rule. {PRODUCES}\nSD-03/wrapped.id\nnext\n"

        _, human = agent._render_milestone_prompt(1, "T", "D", "PLAN", excerpt)

        assert "@" "produces" not in human
        assert "SD-03/wrapped.id" not in human
        assert "Keep the wrapped rule.\n\nnext\n" in human

    def test_mention_ending_a_line_survives_with_the_prose_after_it(self, agent):
        excerpt = f"ends in `{PRODUCES}`\nNext words stay.\n"

        _, human = agent._render_milestone_prompt(1, "T", "D", "PLAN", excerpt)

        assert excerpt in human

    def test_untagged_lines_come_back_byte_for_byte(self, agent):
        fence = "```python\nx = 1   \n\ty = 2\t\n```\ntrailing  \n"
        plan = f"Tagged prose {PRODUCES} SD-04/x \n{fence}"

        _, human = agent._render_milestone_prompt(1, "T", "D", plan)

        assert f"# Directive Content\n\nTagged prose\n{fence}\n\n" in human
        assert "SD-04/x" not in human


class TestStripProducesTags:
    def test_produces_tag_pattern(self):
        assert engineering._PRODUCES_TAG_RE.pattern == (
            r"`?@" r"produces:\s*[^\s`]+`?[ \t]?"
        )
        assert (
            engineering._PRODUCES_TAG_RE.sub("", f"x {PRODUCES} SD-03/x[1] y") == "x y"
        )

    def test_emptied_list_items_are_dropped(self):
        text = f"keep\n- {PRODUCES} SD-01/a\n1. {PRODUCES} SD-02/b\nend"

        assert _strip_produces_tags(text) == "keep\nend"

    def test_dropped_last_line_leaves_the_previous_ending(self):
        assert _strip_produces_tags(f"a\n- {PRODUCES} SD-01/a") == "a\n"

    @pytest.mark.parametrize(
        "text, expected",
        [
            (f"a guard ({PRODUCES} SD-01/x). A default\n", "a guard. A default\n"),
            (f"call ({PRODUCES} A/b {PRODUCES} C/d), then\n", "call, then\n"),
            (f"x ({PRODUCES} A/b and more)\n", "x (and more)\n"),
            (f"f() (see 4) {PRODUCES} A/b\n", "f() (see 4)\n"),
            (f"keep\n   ({PRODUCES} A/b)\nend\n", "keep\nend\n"),
            (f"a guard ({PRODUCES} SD-01/x ). End\n", "a guard. End\n"),
            (f"a guard (`{PRODUCES} A/b`, `{PRODUCES} C/d`). End\n", "a guard. End\n"),
        ],
    )
    def test_parenthesised_groups(self, text, expected):
        assert _strip_produces_tags(text) == expected

    @pytest.mark.parametrize(
        "text, expected",
        [
            (f"text\n{PRODUCES}\nSD-03/x.y\nmore", "text\n\n\nmore"),
            (f"- {PRODUCES}\nSD-03/x.y\nnext\n", "-\n\nnext\n"),
            (
                f"Keep the rule. {PRODUCES}\nSD-03/x.y\nnext\n",
                "Keep the rule.\n\nnext\n",
            ),
        ],
    )
    def test_wrapped_tags(self, text, expected):
        assert _strip_produces_tags(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            f"ends in `{PRODUCES}`\nNext words stay.\n",
            f"the `{PRODUCES}` marker, with a break after it  \n",
            f"{INCIDENT} cde-1   \nuntagged  \n",
        ],
    )
    def test_text_holding_no_tag_is_unchanged(self, text):
        assert _strip_produces_tags(text) == text

    def test_every_kept_line_keeps_its_own_ending(self):
        text = f"a {PRODUCES} A/b\r\nb  \r\n- {PRODUCES} C/d\r\nc"

        assert _strip_produces_tags(text) == "a\r\nb  \r\nc"


CONTRACT = "# Contract\nrule \N{EM DASH} one\n"
GOLDEN = "# Golden\n1. from the sidecar \N{EM DASH} a\n"
EMBEDDED_BODY = "1. **M1 - A**: from the directive"
EMBEDDING_DIRECTIVE = f"# D\n## Distilled Wisdom\n### Golden Path\n{EMBEDDED_BODY}\n"
PLAIN_DIRECTIVE = "# D\nno golden path here\n"
GENERATED_PLAN = "1. **M1 - G**: generated"


class TestDeriveStage65Sidecars:
    @pytest.fixture
    def generate_plan(self, agent) -> AsyncMock:
        agent._generate_plan = AsyncMock(return_value=GENERATED_PLAN)
        return agent._generate_plan

    @staticmethod
    def _state(directive_path: Path, directive: str = PLAIN_DIRECTIVE) -> dict:
        return {
            "agent_name": "lse",
            "directive": directive,
            "metadata": {"directive_path": str(directive_path)},
        }

    @staticmethod
    def _write(path: Path, text: str) -> Path:
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    def _messages(caplog) -> list[str]:
        records = [r for r in caplog.records if r.name == engineering.__name__]
        assert all(r.levelno == logging.INFO for r in records)
        return [r.getMessage() for r in records]

    async def test_missing_metadata_key_raises_value_error(self, agent, generate_plan):
        state = {"agent_name": "lse", "directive": EMBEDDING_DIRECTIVE}

        with pytest.raises(ValueError):
            await agent._derive_stage65_sidecars(state)

        generate_plan.assert_not_called()

    async def test_an_absent_directive_path_raises_before_any_tier(
        self, agent, tmp_path, monkeypatch
    ):
        # Sidecars that a hand-built `<parent>/<stem><suffix>` path would find.
        monkeypatch.chdir(tmp_path)
        self._write(tmp_path / ".contract.md", CONTRACT)
        self._write(tmp_path / ".golden.md", GOLDEN)
        generate = _generate_returning(agent, GENERATED_PLAN)
        state = self._state(Path("unused"), EMBEDDING_DIRECTIVE)
        state["metadata"]["directive_path"] = ""

        with patch.object(Path, "exists", autospec=True) as exists:
            with pytest.raises(ValueError):
                await agent._derive_stage65_sidecars(state)

        exists.assert_not_called()
        generate.assert_not_called()

    async def test_missing_directive_key_raises_key_error(self, agent, tmp_path):
        state = self._state(tmp_path / "SD_01.md")
        del state["directive"]

        with pytest.raises(KeyError, match="directive"):
            await agent._derive_stage65_sidecars(state)

    @pytest.mark.parametrize("stem", ["SD_01", "SD_7_routing"])
    @pytest.mark.parametrize("directive", [PLAIN_DIRECTIVE, EMBEDDING_DIRECTIVE])
    async def test_sd_class_without_golden_fails_loud_despite_a_frozen_file(
        self, agent, generate_plan, tmp_path, stem, directive
    ):
        self._write(tmp_path / f"{stem}.frozen.md", GOLDEN)
        self._write(tmp_path / f"{stem}.contract.md", CONTRACT)

        with pytest.raises(RuntimeError) as error:
            await agent._derive_stage65_sidecars(
                self._state(tmp_path / f"{stem}.md", directive)
            )

        assert f"{stem}.golden.md" in str(error.value)
        assert "Framework Architect close packet" in str(error.value)
        generate_plan.assert_not_called()

    @pytest.mark.parametrize("stem", ["SD-DOCS", "feature-1", "OLD_SD_1"])
    async def test_non_sd_class_falls_through_to_tier_4(
        self, agent, generate_plan, tmp_path, stem
    ):
        result = await agent._derive_stage65_sidecars(
            self._state(tmp_path / f"{stem}.md", EMBEDDING_DIRECTIVE)
        )

        assert result == ("", "", EMBEDDED_BODY)
        generate_plan.assert_not_called()

    @pytest.mark.parametrize("stem", ["SD-DOCS", "feature-1"])
    async def test_non_sd_class_falls_through_to_tier_5(
        self, agent, generate_plan, tmp_path, stem
    ):
        state = self._state(tmp_path / f"{stem}.md")

        result = await agent._derive_stage65_sidecars(state)

        assert result == ("", "", GENERATED_PLAN)
        generate_plan.assert_awaited_once_with(state)

    @pytest.mark.parametrize("stem", ["SD_01", "feature-1"])
    async def test_tier_3_wins_over_an_embedded_golden_path(
        self, agent, generate_plan, tmp_path, stem
    ):
        self._write(tmp_path / f"{stem}.golden.md", GOLDEN)
        self._write(tmp_path / f"{stem}.contract.md", CONTRACT)

        result = await agent._derive_stage65_sidecars(
            self._state(tmp_path / f"{stem}.md", EMBEDDING_DIRECTIVE)
        )

        assert result == (CONTRACT, GOLDEN, GOLDEN)
        generate_plan.assert_not_called()

    async def test_tier_4_keeps_the_contract(self, agent, generate_plan, tmp_path):
        self._write(tmp_path / "feature-1.contract.md", CONTRACT)

        result = await agent._derive_stage65_sidecars(
            self._state(tmp_path / "feature-1.md", EMBEDDING_DIRECTIVE)
        )

        assert result == (CONTRACT, "", EMBEDDED_BODY)
        generate_plan.assert_not_called()

    async def test_tier_5_keeps_the_contract(self, agent, generate_plan, tmp_path):
        self._write(tmp_path / "feature-1.contract.md", CONTRACT)

        result = await agent._derive_stage65_sidecars(self._state(tmp_path / "feature-1.md"))

        assert result == (CONTRACT, "", GENERATED_PLAN)

    async def test_directive_is_content_never_a_path(self, agent, generate_plan, tmp_path):
        decoy = str(self._write(tmp_path / "decoy.md", EMBEDDING_DIRECTIVE))
        directive_path = tmp_path / "feature-1.md"

        with patch.object(engineering, "Path", wraps=Path) as path_type:
            result = await agent._derive_stage65_sidecars(
                self._state(directive_path, decoy)
            )

        assert result == ("", "", GENERATED_PLAN)
        assert call(str(directive_path)) in path_type.call_args_list
        assert call(decoy) not in path_type.call_args_list

    async def test_the_directive_file_is_not_read_for_the_directive_text(
        self, agent, tmp_path
    ):
        directive_path = self._write(tmp_path / "feature-1.md", PLAIN_DIRECTIVE)
        generate = _generate_returning(agent, GENERATED_PLAN)

        result = await agent._derive_stage65_sidecars(
            self._state(directive_path, EMBEDDING_DIRECTIVE)
        )

        assert result == ("", "", EMBEDDED_BODY)
        generate.assert_not_called()

    async def test_sidecars_are_read_as_utf_8(self, agent, tmp_path):
        contract = self._write(tmp_path / "SD_01.contract.md", CONTRACT)
        golden = self._write(tmp_path / "SD_01.golden.md", GOLDEN)

        with patch.object(
            Path, "read_text", autospec=True, side_effect=Path.read_text
        ) as read:
            await agent._derive_stage65_sidecars(self._state(tmp_path / "SD_01.md"))

        assert read.call_args_list == [
            call(contract, encoding="utf-8"),
            call(golden, encoding="utf-8"),
        ]

    async def test_tier_3_log_lines(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO, logger=engineering.__name__)
        contract_path = self._write(tmp_path / "SD_01.contract.md", CONTRACT)
        golden_path = self._write(tmp_path / "SD_01.golden.md", GOLDEN)

        await agent._derive_stage65_sidecars(self._state(tmp_path / "SD_01.md"))

        assert self._messages(caplog) == [
            f"Stage 6.5: loaded contract sidecar {contract_path}.",
            f"Stage 6.5 Tier 3: routing on golden path sidecar {golden_path}.",
        ]

    async def test_tier_4_log_line_without_a_contract(self, agent, tmp_path, caplog):
        caplog.set_level(logging.INFO, logger=engineering.__name__)

        await agent._derive_stage65_sidecars(
            self._state(tmp_path / "feature-1.md", EMBEDDING_DIRECTIVE)
        )

        assert self._messages(caplog) == [
            "Stage 6.5 Tier 4: routing on the embedded Golden Path in feature-1.md."
        ]

    async def test_tier_5_log_line_precedes_generation(
        self, agent, generate_plan, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO, logger=engineering.__name__)
        seen_at_call: list[str] = []

        async def record(state):
            seen_at_call.extend(caplog.messages)
            return GENERATED_PLAN

        generate_plan.side_effect = record

        await agent._derive_stage65_sidecars(self._state(tmp_path / "feature-1.md"))

        message = "Stage 6.5 Tier 5: no golden path for feature-1.md; generating a plan."
        assert seen_at_call == [message]
        assert self._messages(caplog) == [message]


SIGN = "\N{SECTION SIGN}"
EN = "\N{EN DASH}"
EM = "\N{EM DASH}"

FALLBACK_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one \N{EM DASH} add coverage maps to the golden path to "
    "enable scoping."
)


def _covers(payload: str) -> str:
    return f"(Covers Contract {payload})"


def _globals(payload: str) -> str:
    return f"**Global sections:** {payload}\n"


def _records(caplog, level: int) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == engineering.__name__ and r.levelno == level
    ]


@pytest.fixture
def scope_log(caplog):
    caplog.set_level(logging.DEBUG, logger=engineering.__name__)
    return caplog


class TestMaskCode:
    def test_fence_lines_and_their_contents_are_blanked(self):
        assert _mask_code("## 1 A\n```\n## 2 B\n```\n") == "## 1 A\n   \n      \n   \n"

    def test_indented_long_fence_with_a_language_toggles(self):
        text = "  ````python\nx\n  ````\nafter"

        assert _mask_code(text) == " " * 12 + "\n \n" + " " * 6 + "\nafter"

    def test_unterminated_fence_masks_to_the_end(self):
        assert _mask_code("## 1 A\n```\n## 2 B\n") == "## 1 A\n   \n      \n"

    def test_tildes_are_not_a_fence(self):
        text = "~~~\n## 2 B\n~~~\n"

        assert _mask_code(text) == text

    def test_inline_spans_keep_offsets(self):
        assert _mask_code("a `bc` d ``e`` f") == "a      d       f"

    def test_backticks_pair_within_one_line_only(self):
        assert _mask_code("one ` here\ntwo `x` there") == "one ` here\ntwo     there"

    def test_carriage_returns_are_kept(self):
        assert _mask_code("```\r\nab\r\n```\r\n") == "   \r\n  \r\n   \r\n"


class TestScopeActivation:
    @pytest.mark.parametrize("contract", ["", "  \n"])
    def test_empty_contract_returns_empty_without_warning(self, agent, scope_log, contract):
        golden = f"1. A {_covers(f'{SIGN}2')}\n"

        assert agent._compute_scope_map([(1, "t", "d")], contract, golden) == {}
        assert scope_log.records == []

    def test_no_coverage_maps_falls_back_with_verbatim_warning(self, agent, scope_log):
        golden = _globals(f"{SIGN}1") + "1. A\n"

        assert agent._compute_scope_map([(1, "t", "d")], "c", golden) == {}
        assert _records(scope_log, logging.WARNING) == [FALLBACK_WARNING]
        assert [r.levelno for r in scope_log.records] == [logging.WARNING]

    @pytest.mark.parametrize(
        "golden",
        [
            "1. A (Covers Contract )\n",
            f"1. A `{_covers(f'{SIGN}2')}`\n",
        ],
    )
    def test_no_usable_marker_and_no_header_warns_instead_of_raising(
        self, agent, scope_log, golden
    ):
        assert agent._compute_scope_map([], "c", golden) == {}
        assert _records(scope_log, logging.WARNING) == [FALLBACK_WARNING]

    @pytest.mark.parametrize(
        "header",
        [
            "",
            "**Global sections:**\n",
            "**Global sections:**  \n",
            f"**Global sections:** `{SIGN}1`\n",
            f"```\n{_globals(f'{SIGN}1')}```\n",
        ],
    )
    def test_maps_without_a_globals_header_raise(self, agent, header):
        golden = header + f"1. A {_covers(f'{SIGN}2')}\n"

        with pytest.raises(RuntimeError, match="Global sections"):
            agent._compute_scope_map([], "c", golden)

    def test_only_the_first_globals_header_is_read(self, agent):
        golden = (
            _globals(f"{SIGN}1") + _globals(f"{SIGN}9") + f"1. B {_covers(f'{SIGN}2')}"
        )

        assert agent._compute_scope_map([], "c", golden) == {1: ["1", "2"]}


class TestScopeBullets:
    def test_each_bullet_holds_only_its_sections_and_the_globals(self, agent):
        golden = (
            _globals(f"{SIGN}1")
            + f"1. A {_covers(f'{SIGN}2 + {SIGN}3')}\n"
            + f"2. B {_covers(f'{SIGN}4')}\n"
        )

        assert agent._compute_scope_map([], "c", golden) == {
            1: ["1", "2", "3"],
            2: ["1", "4"],
        }

    def test_only_an_unindented_bullet_changes_the_owner(self, agent):
        golden = (
            _globals(f"{SIGN}1")
            + f"{_covers(f'{SIGN}9')}\n"
            + "1. First\n"
            + f"   continued {_covers(f'{SIGN}2')}\n"
            + "## Heading\n"
            + f"   more {_covers(f'{SIGN}3')}\n"
            + "2. No marker here\n"
            + f"3. Third {_covers(f'{SIGN}4')}\n"
        )

        assert agent._compute_scope_map([], "c", golden) == {
            1: ["1", "2", "3"],
            3: ["1", "4"],
        }

    def test_indented_numbered_lines_are_continuations(self, agent):
        golden = (
            _globals(f"{SIGN}1")
            + "1. **M1**\n"
            + f"   continuation {_covers(f'{SIGN}4.1')}\n"
            + f"   2. indented {_covers(f'{SIGN}4.2')}\n"
        )

        assert agent._compute_scope_map([], "c", golden) == {1: ["1", "4.1", "4.2"]}

    def test_keys_are_the_golden_ordinals(self, agent):
        golden = _globals(f"{SIGN}1") + f"12. L {_covers(f'{SIGN}2')}\n"

        assert agent._compute_scope_map([], "c", golden) == {12: ["1", "2"]}

    def test_globals_first_then_declaration_order_deduplicated_never_sorted(self, agent):
        golden = (
            _globals(f"{SIGN}7 + {SIGN}2")
            + f"1. A {_covers(f'{SIGN}9, {SIGN}2, {SIGN}3, {SIGN}9')}\n"
        )

        assert agent._compute_scope_map([], "c", golden) == {1: ["7", "2", "9", "3"]}

    def test_a_coverage_map_wrapped_across_lines_contributes_no_sections(self, agent):
        golden = _globals(f"{SIGN}1") + f"1. A (Covers Contract {SIGN}2 +\n   {SIGN}3)\n"

        assert engineering._COVERAGE_MAP_RE.search(golden) is not None
        assert agent._compute_scope_map([], "contract", golden) == {}

    def test_a_marker_without_section_ids_keeps_the_bullet(self, agent):
        golden = _globals(f"{SIGN}1") + f"1. A {_covers('see note')}\n"

        assert agent._compute_scope_map([], "c", golden) == {1: ["1"]}


class TestScopeReadsTheMaskedGolden:
    def test_a_quoted_map_does_not_widen_the_scope(self, agent):
        golden = (
            _globals(f"{SIGN}1")
            + f"1. A {_covers(f'{SIGN}4.3')} quoting "
            + f"`   2. indented {_covers(f'{SIGN}4.2')}`\n"
        )

        assert agent._compute_scope_map([], "c", golden) == {1: ["1", "4.3"]}

    def test_a_fenced_bullet_line_opens_nothing(self, agent):
        golden = (
            _globals(f"{SIGN}1")
            + "1. A\n"
            + "```\n"
            + f"2. example {_covers(f'{SIGN}4.2')}\n"
            + "```\n"
            + f"   after {_covers(f'{SIGN}5')}\n"
        )

        assert agent._compute_scope_map([], "c", golden) == {1: ["1", "5"]}

    def test_a_fenced_globals_header_is_ignored(self, agent):
        golden = (
            f"```\n{_globals(f'{SIGN}9')}```\n"
            + _globals(f"{SIGN}1")
            + f"1. A {_covers(f'{SIGN}2')}\n"
        )

        assert agent._compute_scope_map([], "c", golden) == {1: ["1", "2"]}

    def test_an_unpaired_backtick_does_not_reach_the_next_line(self, agent):
        golden = (
            _globals(f"{SIGN}1")
            + f"1. A ` stray {_covers(f'{SIGN}2')}\n"
            + f"2. B `code` {_covers(f'{SIGN}3')}\n"
        )

        assert agent._compute_scope_map([], "c", golden) == {
            1: ["1", "2"],
            2: ["1", "3"],
        }


class TestSectionLists:
    @pytest.fixture(autouse=True)
    def _no_construction(self, agent):
        self.agent = agent

    def _map(self, header: str, payload: str) -> dict:
        golden = _globals(header) + f"1. B {_covers(payload)}\n"
        return self.agent._compute_scope_map([], "c", golden)

    def test_globals_plus_separator_leads_every_list(self):
        golden = (
            _globals(f"{SIGN}1 + {SIGN}2")
            + f"1. A {_covers(f'{SIGN}3')}\n"
            + f"2. B {_covers(f'{SIGN}4')}\n"
        )

        assert self.agent._compute_scope_map([], "c", golden) == {
            1: ["1", "2", "3"],
            2: ["1", "2", "4"],
        }

    def test_coverage_map_plus_and_comma_separators(self):
        payload = f"{SIGN}4.8.1 + {SIGN}4.8.2, {SIGN}4.10"

        assert self._map(f"{SIGN}1", payload) == {1: ["1", "4.8.1", "4.8.2", "4.10"]}

    def test_plus_joining_a_plain_id_and_a_range(self):
        payload = f"{SIGN}4.6 + {SIGN}4.7.1-4.7.3"

        assert self._map("none", payload) == {1: ["4.6", "4.7.1", "4.7.2", "4.7.3"]}

    def test_ranged_globals_header(self):
        golden = (
            _globals(f"{SIGN}1-{SIGN}3 + {SIGN}6")
            + f"1. A {_covers(f'{SIGN}8')}\n"
            + f"2. B {_covers(f'{SIGN}9')}\n"
        )

        assert self.agent._compute_scope_map([], "c", golden) == {
            1: ["1", "2", "3", "6", "8"],
            2: ["1", "2", "3", "6", "9"],
        }

    def test_empty_chunks_yield_nothing(self):
        result = self._map(f"{SIGN}1 ++ , {SIGN}2 ,", f"{SIGN}4.3 ++ ,")

        assert result == {1: ["1", "2", "4.3"]}

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (f"{SIGN}1-{SIGN}3", ["1", "2", "3"]),
            (f"{SIGN}4.7.1-4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{SIGN}4.7.1{EN}4.7.3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{SIGN}4.7.1-3", ["4.7.1", "4.7.2", "4.7.3"]),
            (f"{SIGN}4{EN}6", ["4", "5", "6"]),
        ],
    )
    def test_range_expansion(self, payload, expected):
        assert self._map("none", payload) == {1: expected}

    def test_en_dash_separator(self):
        assert self._map("none", f"{SIGN}4{EN}6") == {1: ["4", "5", "6"]}

    def test_em_dash_separator(self):
        result = self._map("none", f"{SIGN}4.7.1{EM}4.7.3")

        assert result == {1: ["4.7.1", "4.7.2", "4.7.3"]}

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (f"{SIGN}4.7-{SIGN}5.2", ["4.7", "5.2"]),
            (f"{SIGN}4-5.2", ["4", "5.2"]),
            (f"{SIGN}4-5.7", ["4", "5.7"]),
            (f"{SIGN}4.7.3-4.7.1", ["4.7.3", "4.7.1"]),
            (f"{SIGN}4.3.1-4.4", ["4.3.1", "4.4"]),
            (f"{SIGN}4.1-4.2-4.3", ["4.1", "4.2", "4.3"]),
            (f"{SIGN}4-", ["4"]),
            (f"{SIGN}4.1 re-run", ["4.1 re", "run"]),
            (f"{SIGN}2 {EM} always in scope", ["2", "always in scope"]),
            (f"see note {EM} later", ["see note", "later"]),
        ],
    )
    def test_malformed_and_non_id_dash_chunks_yield_both_parts(self, payload, expected):
        assert self._map("none", payload) == {1: expected}

    def test_a_bare_section_sign_end_stays_as_an_empty_id(self):
        assert self._map("none", f"{SIGN}4.1{EN}{SIGN}") == {1: ["4.1", ""]}


class TestScopeLogging:
    GOLDEN = f"**Global sections:** {SIGN}1\n1. A (Covers Contract {SIGN}2)\n"

    @pytest.mark.parametrize(
        "entries",
        [
            None,
            [None, 7, (), ("x", "t", "d"), (1, "t", "d")],
        ],
    )
    def test_plan_entries_are_read_tolerantly(self, agent, entries):
        assert agent._compute_scope_map(entries, "c", self.GOLDEN) == {1: ["1", "2"]}

    def test_only_int_ordinals_count(self, agent, scope_log):
        entries = [("2", "t", "d"), (2.0, "t", "d"), (3, "t", "d")]

        agent._compute_scope_map(entries, "c", self.GOLDEN)

        assert _records(scope_log, logging.DEBUG) == [
            "Stage 6.5: plan entries [3] carry no coverage map and are generated from "
            "plan context alone."
        ]

    def test_logs_uncovered_plan_ordinals_in_plan_order(self, agent, scope_log):
        entries = [(5, "t", "d"), (1, "t", "d"), (3, "t", "d")]

        agent._compute_scope_map(entries, "c", self.GOLDEN)

        assert _records(scope_log, logging.DEBUG) == [
            "Stage 6.5: plan entries [5, 3] carry no coverage map and are generated "
            "from plan context alone."
        ]

    def test_a_covered_plan_logs_no_uncovered_record(self, agent, scope_log):
        agent._compute_scope_map([(1, "t", "d")], "c", self.GOLDEN)

        assert not any("carry no coverage map" in m for m in scope_log.messages)

    def test_logs_scope_map_summary(self, agent, scope_log):
        golden = (
            _globals(f"{SIGN}1-{SIGN}3")
            + f"1. A {_covers(f'{SIGN}4')}\n"
            + f"2. B {_covers(f'{SIGN}5')}\n"
            + "3. C\n"
        )

        agent._compute_scope_map([], "c", golden)

        assert _records(scope_log, logging.INFO) == [
            "Stage 6.5: computed a scope map for 2 milestone(s) over 3 global section(s)."
        ]


def test_scope_map_of_the_shipped_golden_fixture(agent):
    golden_path = resolve_blueprints_dir() / "fixtures" / "SD_90_Gate_Golden.golden.md"
    golden = golden_path.read_text(encoding="utf-8")

    assert agent._compute_scope_map([], "c", golden) == {
        1: ["1", "2", "4.1"],
        2: ["1", "2", "4.2"],
    }


# A fenced `## 9` sits among eight real headings, so a count over unmasked text reads 9.
EIGHT_HEADINGS = (
    "# Contract\n\n"
    "## 1 One\none\n"
    "### 1.1 One-one\n"
    "```\n## 9 Fake\n```\n"
    "## 2 Two\ntwo\n"
    "### 2.1 Two-one\n"
    "#### 2.1.1 Two-one-one\n"
    "## 3 Three\n"
    "## 4 Four\n"
    "### 4.1 Four-one\n"
)


def _sliced(count: int, headings: int) -> str:
    return (
        f"Stage 6.5: sliced {count} scoped contract excerpt(s) "
        f"from a {headings}-heading contract."
    )


def test_contract_heading_pattern_and_flags():
    assert _CONTRACT_HEADING_RE.pattern == r"^(#{2,4})\s+(\d+(?:\.\d+)*)"
    assert _CONTRACT_HEADING_RE.flags & re.MULTILINE


class TestSliceSpans:
    def test_an_unnumbered_heading_is_not_a_span_boundary(self, agent):
        kept = "## 1 A\na\n## Appendix\nx\n### Notes\ny"

        assert agent._slice_to_excerpts({1: ["1"]}, f"{kept}\n## 2 B\nb\n") == {1: kept}

    def test_deeper_headings_stay_and_a_shallower_one_ends_the_span(self, agent):
        contract = "### 4.3 S\ns\n#### 4.3.1 C\nc\n## 5 N\nn\n"

        assert agent._slice_to_excerpts({1: ["4.3"]}, contract) == {
            1: "### 4.3 S\ns\n#### 4.3.1 C\nc"
        }

    def test_both_headings_with_one_id_reach_the_excerpt(self, agent):
        contract = "## 1 A\nfirst\n## 2 B\nb\n## 1 C\nsecond\n"

        assert agent._slice_to_excerpts({1: ["1"]}, contract) == {
            1: "## 1 A\nfirst\n\n## 1 C\nsecond"
        }

    def test_a_hash_line_inside_code_is_not_a_heading(self, agent):
        kept = "### 4.3 S\n```python\n# comment\n## 7 Fake\n```\ntail"
        contract = f"{kept}\n## 8 N\nn\n"

        assert agent._slice_to_excerpts({1: ["4.3"]}, contract) == {1: kept}
        with pytest.raises(RuntimeError):
            agent._slice_to_excerpts({1: ["7"]}, contract)

    def test_ancestor_intro_included_without_unlisted_siblings(self, agent):
        contract = (
            "preamble\n"
            "## 4 E\nfour\n"
            "### 4.3 S\nfour-three\n"
            "#### 4.3.4 C\nfour-three-four\n"
            "### Notes\nnote body\n"
            "#### 4.3.4.1 M\nsibling\n"
            "#### 4.3.4.2 L\nleaf\n"
            "## 7 G\ng\n"
        )

        assert agent._slice_to_excerpts({1: ["4.3.4.2"]}, contract) == {
            1: (
                "## 4 E\nfour\n"
                "### 4.3 S\nfour-three\n"
                "#### 4.3.4 C\nfour-three-four\n"
                "### Notes\nnote body"
                "\n\n"
                "#### 4.3.4.2 L\nleaf"
            )
        }

    def test_a_same_level_child_ends_the_span(self, agent):
        contract = "#### 4.3.4 A\na\n#### 4.3.4.1 B\nb\n"

        assert agent._slice_to_excerpts({1: ["4.3.4"]}, contract) == {1: "#### 4.3.4 A\na"}

    def test_only_newlines_are_stripped_from_a_chunk(self, agent):
        contract = "## 1 A\n    indented line\n\n\n## 2 B\nb\n"

        assert agent._slice_to_excerpts({1: ["1"]}, contract) == {
            1: "## 1 A\n    indented line"
        }

    def test_overlapping_spans_merge_to_the_larger_end(self, agent):
        kept = (
            "## 4 E\ne\n### 4.3 S\ns\n#### 4.3.4 C\nc\n"
            "#### 4.3.4.1 M\nm\n#### 4.3.4.2 L\nl"
        )

        assert agent._slice_to_excerpts(
            {1: ["4.3", "4.3.4.2"]}, f"{kept}\n## 7 G\ng\n"
        ) == {1: kept}

    def test_an_ancestor_without_a_heading_contributes_nothing(self, agent):
        contract = "## 4 E\ne\n#### 4.3.4.2 L\nl\n"

        assert agent._slice_to_excerpts({1: ["4.3.4.2"]}, contract) == {
            1: "## 4 E\ne\n#### 4.3.4.2 L\nl"
        }

    def test_each_milestone_holds_only_its_own_section(self, agent):
        contract = "## 1 A\nMARKER-ONE\n## 2 B\nMARKER-TWO\n"

        assert agent._slice_to_excerpts({1: ["1"], 2: ["2"]}, contract) == {
            1: "## 1 A\nMARKER-ONE",
            2: "## 2 B\nMARKER-TWO",
        }


class TestSliceTokens:
    @pytest.mark.parametrize("token", [f"{SIGN}4.1", f" {SIGN}{SIGN} 4.1 "])
    def test_section_signs_and_whitespace_are_ignored(self, agent, token):
        assert agent._slice_to_excerpts({1: [token]}, EIGHT_HEADINGS) == {
            1: "## 4 Four\n### 4.1 Four-one"
        }

    @pytest.mark.parametrize("tokens", [["4.99"], [" "], [""], ["1", SIGN]])
    def test_an_unresolvable_token_raises_naming_it_and_logs_nothing(
        self, agent, scope_log, tokens
    ):
        with pytest.raises(RuntimeError, match=re.escape(f"section {tokens[-1]!r}")):
            agent._slice_to_excerpts({1: ["1"], 2: tokens}, EIGHT_HEADINGS)

        assert _records(scope_log, logging.INFO) == []

    def test_an_empty_token_list_maps_to_empty_even_without_headings(self, agent):
        assert agent._slice_to_excerpts({1: []}, "no numbered headings\n") == {1: ""}

    def test_a_golden_without_coverage_maps_yields_no_excerpt(self, agent):
        scope_map = agent._compute_scope_map([(1, "t", "d")], EIGHT_HEADINGS, "1. A\n")

        excerpts = agent._slice_to_excerpts(scope_map, EIGHT_HEADINGS)

        assert excerpts == {}
        assert excerpts.get(1, "") == ""


class TestSliceLogging:
    def test_an_empty_scope_map_still_logs_the_slice_count(self, agent, scope_log):
        assert agent._slice_to_excerpts({}, EIGHT_HEADINGS) == {}

        assert _records(scope_log, logging.INFO) == [_sliced(0, 8)]

    def test_logs_slice_summary(self, agent, scope_log):
        agent._slice_to_excerpts({1: ["1"], 2: ["2"], 3: []}, EIGHT_HEADINGS)

        assert _records(scope_log, logging.INFO) == [_sliced(3, 8)]

    def test_a_repeated_id_is_counted_each_time(self, agent, scope_log):
        agent._slice_to_excerpts({1: ["1"]}, "## 1 A\n## 1 B\n## 2 C\n")

        assert _records(scope_log, logging.INFO) == [_sliced(1, 3)]


FINALIZED = "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s."
PLAN_TEXT = "1. **M1 - Alpha**: first \N{EM DASH} scope\n2. **M2 - Beta**: second\n"


class TestLSEAgent_finalize_plan:
    @staticmethod
    def _milestones(project: Path, *names: str) -> Path:
        directory = project / ".ai" / "milestones"
        directory.mkdir(parents=True, exist_ok=True)
        for name in names:
            (directory / name).write_text("m\n", encoding="utf-8")
        return directory

    @staticmethod
    def _finalize(agent, project, entries=None, plan_text=PLAN_TEXT, directive="d/SD_07_X.md"):
        entries = [(1, "Alpha", "first")] if entries is None else entries
        return agent._finalize_plan(entries, plan_text, str(project), directive)

    def test_is_a_plain_method_returning_a_bare_int(self, agent, tmp_path):
        assert not inspect.iscoroutinefunction(LSEAgent._finalize_plan)
        assert list(inspect.signature(LSEAgent._finalize_plan).parameters) == [
            "self",
            "plan_entries",
            "plan_text",
            "project_context",
            "directive_path",
        ]
        assert type(self._finalize(agent, tmp_path)) is int

    @pytest.mark.parametrize("entries", [[], None])
    def test_empty_plan_entries_raises_runtime_error_before_mkdir(
        self, agent, tmp_path, entries
    ):
        plan_text = "h" * 500 + "TAIL"

        with pytest.raises(RuntimeError) as error:
            agent._finalize_plan(entries, plan_text, str(tmp_path), "d/SD_07_X.md")

        assert str(error.value) == (
            "Milestone plan parsing produced zero entries. Plan text may not match "
            "expected format. Raw plan text: " + "h" * 500
        )
        assert list(tmp_path.glob(".ai")) == []

    def test_a_missing_project_tree_is_created_and_starts_at_one(self, agent, tmp_path):
        project = tmp_path / "not" / "yet"

        assert self._finalize(agent, project) == 1
        assert (project / ".ai" / "milestones" / "MILESTONE_PLAN_SD_07_X.md").is_file()

    def test_a_directory_named_like_a_milestone_still_moves_the_window(self, agent, tmp_path):
        (self._milestones(tmp_path) / "MILESTONE_7.md").mkdir()

        assert self._finalize(agent, tmp_path) == 8

    def test_a_dangling_symlink_named_like_a_milestone_still_moves_the_window(
        self, agent, tmp_path
    ):
        link = self._milestones(tmp_path) / "MILESTONE_7.md"
        link.symlink_to(tmp_path / "nowhere")
        assert link.is_symlink() and not link.exists()

        assert self._finalize(agent, tmp_path) == 8

    def test_filename_regex_fullmatch_and_near_misses(self, agent, tmp_path):
        self._milestones(
            tmp_path,
            "MILESTONE_1.md",
            "MILESTONE_4.md\n",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_9.md",
        )

        assert self._finalize(agent, tmp_path) == 2

    @pytest.mark.parametrize(
        "names, expected",
        [
            (["MILESTONE_42.md"], 43),
            (["MILESTONE_1.md", "MILESTONE_12.md"], 13),
            (["MILESTONE_1.md", "MILESTONE_3_old.md", "MILESTONE_3.md"], 4),
        ],
    )
    def test_the_number_is_the_whole_digit_run(self, agent, tmp_path, names, expected):
        self._milestones(tmp_path, *names)

        assert self._finalize(agent, tmp_path) == expected
        assert engineering._MILESTONE_FILENAME_RE.fullmatch("MILESTONE_42.md").group(1) == "42"

    def test_digit_run_and_canonical_directory_scoping(self, agent, tmp_path):
        self._milestones(tmp_path)
        (tmp_path / "milestones").mkdir()
        (tmp_path / ".ai" / "MILESTONE_9.md").write_text("decoy", encoding="utf-8")
        (tmp_path / "milestones" / "MILESTONE_9.md").write_text("decoy", encoding="utf-8")

        assert self._finalize(agent, tmp_path) == 1

    def test_gap_renumbering_and_in_place_mutation(self, agent, tmp_path):
        self._milestones(tmp_path, "MILESTONE_1.md", "MILESTONE_2.md", "MILESTONE_4.md")
        entries = [(3, "Alpha", "first"), [9, "Beta", "second"], (1, "Gamma", "")]
        original = entries

        assert self._finalize(agent, tmp_path, entries=entries) == 5
        assert entries is original
        assert entries == [(5, "Alpha", "first"), (6, "Beta", "second"), (7, "Gamma", "")]

    def test_plan_file_written_with_original_plan_text(self, agent, tmp_path):
        directory = self._milestones(tmp_path, "MILESTONE_4.md")
        plan_file = directory / "MILESTONE_PLAN_SD_07_X.md"
        plan_file.write_text("stale " * 100, encoding="utf-8")

        self._finalize(agent, tmp_path)

        assert plan_file.read_bytes() == PLAN_TEXT.encode("utf-8")

        assert self._finalize(agent, tmp_path, plan_text="1. Again\n") == 5
        assert plan_file.read_text(encoding="utf-8") == "1. Again\n"
        assert sorted(path.name for path in directory.iterdir()) == [
            "MILESTONE_4.md",
            "MILESTONE_PLAN_SD_07_X.md",
        ]

    def test_plan_file_name_from_front_door_path(self, agent, tmp_path):
        self._finalize(agent, tmp_path, directive="path/to/SD_03a_Planning_Engine.md")

        written = [path.name for path in (tmp_path / ".ai" / "milestones").iterdir()]
        assert written == ["MILESTONE_PLAN_SD_03a_Planning_Engine.md"]

    def test_finalize_plan_logs_info(self, agent, tmp_path, caplog):
        self._milestones(tmp_path, "MILESTONE_2.md")
        caplog.set_level(logging.INFO, logger=engineering.__name__)

        self._finalize(agent, tmp_path, entries=[(1, "A", ""), (2, "B", "")])

        [record] = caplog.records
        assert (record.name, record.levelno) == (engineering.__name__, logging.INFO)
        assert record.msg == FINALIZED
        plan_file = tmp_path / ".ai" / "milestones" / "MILESTONE_PLAN_SD_07_X.md"
        assert record.getMessage() == FINALIZED % (2, 3, plan_file)

    def test_no_llm_called(self, agent, tmp_path):
        generate = _generate_returning(agent, "unused")

        self._finalize(agent, tmp_path)

        generate.assert_not_called()


# Spelled out here, not imported: the guard's messages are compared against these.
REMEDY = "re-roll; if it truncates again the section is over-capacity and must be split"
NO_ACCEPTANCE = "no 'Acceptance Criteria' section"
NO_VERIFICATION = "no 'Verification' section"
SINGLE_LINE = "entire body is a single line (a container repr?)"
ATTEMPT_WARNING = "Milestone %d generation attempt %d of %d failed: %s"
PROMPT = ("system prompt", "human content")
VALID = "# M\n## Acceptance Criteria\n1. Works.\n## Verification\nRun the tests."
BODY = "Acceptance Criteria\nVerification\n"


def _result(
    text: str = VALID,
    finish_reason: str | None = "STOP",
    output_tokens: int = 1,
    reasoning_tokens: int = 0,
) -> llm_factory.LLMResult:
    return llm_factory.LLMResult(
        text=text,
        finish_reason=finish_reason,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
    )


def _generate_sequence(agent: LSEAgent, *outcomes) -> AsyncMock:
    """Each call returns the next outcome, or raises it when it is an exception."""
    agent._llm.generate = AsyncMock(side_effect=list(outcomes))
    return agent._llm.generate


def _incomplete(milestone_num: int, *problems: str) -> str:
    return (
        f"Milestone {milestone_num} generation is structurally incomplete "
        f"({'; '.join(problems)}). Remedy: {REMEDY}."
    )


def _exhausted(milestone_num: int, finish_reason: str, split: str) -> str:
    return (
        f"Milestone {milestone_num} generation exhausted the output budget "
        f"(finish_reason={finish_reason}): {split}, against max_output_tokens=65536"
    )


class TestOutputBudgetGuard:
    @pytest.mark.parametrize("finish_reason", ["MAX_TOKENS", "LENGTH"])
    def test_ceiling_raises_with_the_token_split(self, agent, finish_reason):
        result = _result(
            finish_reason=finish_reason, output_tokens=65536, reasoning_tokens=10000
        )

        with pytest.raises(_NoRetryError) as error:
            agent._raise_if_output_budget_exhausted(7, result)

        assert str(error.value) == _exhausted(
            7, finish_reason, "65536 output tokens = 10000 reasoning + 55536 content"
        )

    def test_lower_case_reason_is_upper_cased_in_the_message(self, agent):
        with pytest.raises(_NoRetryError, match=re.escape("(finish_reason=MAX_TOKENS)")):
            agent._raise_if_output_budget_exhausted(7, _result(finish_reason="max_tokens"))

    def test_zero_counts_are_reported(self, agent):
        result = _result(finish_reason="MAX_TOKENS", output_tokens=0, reasoning_tokens=0)

        with pytest.raises(_NoRetryError) as error:
            agent._raise_if_output_budget_exhausted(3, result)

        assert str(error.value) == _exhausted(
            3, "MAX_TOKENS", "0 output tokens = 0 reasoning + 0 content"
        )

    @pytest.mark.parametrize("finish_reason", [None, "STOP", ""])
    def test_other_reasons_return_none(self, agent, finish_reason):
        result = _result(finish_reason=finish_reason, output_tokens=1, reasoning_tokens=0)

        assert agent._raise_if_output_budget_exhausted(12, result) is None


class TestMilestoneCompletenessGuard:
    def _message(self, agent, content: str, milestone_num: int = 4) -> str:
        with pytest.raises(RuntimeError) as error:
            agent._raise_if_milestone_incomplete(milestone_num, content)
        return str(error.value)

    def test_every_problem_is_named_in_order(self, agent):
        assert self._message(agent, "cut off") == _incomplete(
            4,
            NO_ACCEPTANCE,
            NO_VERIFICATION,
            "last line ends mid-line: 'cut off'",
            SINGLE_LINE,
        )

    def test_constants_equal_the_literals(self):
        assert engineering._MILESTONE_TRUNCATION_REMEDY == REMEDY
        assert engineering._MILESTONE_GEN_ATTEMPTS == 3
        assert engineering._COMPLETE_LINE_ENDINGS == (
            ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|",
        )

    def test_missing_verification_only(self, agent):
        content = "# M\n## Acceptance Criteria\n1. Works."

        assert self._message(agent, content, 14) == _incomplete(14, NO_VERIFICATION)

    def test_section_checks_are_exact_case(self, agent):
        content = "# T\nacceptance criteria\nverification.\n"

        assert self._message(agent, content) == _incomplete(4, NO_ACCEPTANCE, NO_VERIFICATION)

    def test_two_lines_are_enough(self, agent):
        content = "Acceptance Criteria\nVerification.\n"

        assert agent._raise_if_milestone_incomplete(4, content) is None

    @pytest.mark.parametrize("content", ["", "  \n\t\n"])
    def test_blank_content_has_no_single_line_label(self, agent, content):
        assert self._message(agent, content) == _incomplete(
            4, NO_ACCEPTANCE, NO_VERIFICATION, "last line ends mid-line: ''"
        )

    def test_mid_line_label_quotes_the_last_sixty_characters(self, agent):
        tail = "x" * 70 + " and then"

        message = self._message(agent, f"Acceptance Criteria\nVerification\n{tail}  \n\n")

        assert message == _incomplete(4, f"last line ends mid-line: {tail[-60:]!r}")

    def test_cut_table_row_is_not_exempt(self, agent):
        assert self._message(agent, BODY + "| a.py | engi") == _incomplete(
            4, "last line ends mid-line: '| a.py | engi'"
        )

    def test_complete_table_row_passes(self, agent):
        content = BODY + "| a.py | engi |  \n\n"

        assert agent._raise_if_milestone_incomplete(4, content) is None

    def test_single_line_container_repr_is_rejected(self, agent):
        content = "['Acceptance Criteria', 'Verification']"

        assert self._message(agent, content) == _incomplete(4, SINGLE_LINE)


class TestGenerateWithRetry:
    def test_no_retry_error_is_a_module_level_runtime_error(self):
        assert engineering._NoRetryError.__qualname__ == "_NoRetryError"
        assert engineering._NoRetryError.__module__ == engineering.__name__
        assert issubclass(engineering._NoRetryError, RuntimeError)

    async def test_returns_the_fence_stripped_body_from_one_call(self, agent, caplog):
        generate = _generate_sequence(agent, _result(f"```markdown\n{VALID}\n```"))

        assert await agent._generate_with_retry(PROMPT, 14) == VALID

        generate.assert_awaited_once_with(*PROMPT)
        assert _records(caplog, logging.WARNING) == []

    async def test_ceiling_is_checked_first_and_never_retried(self, agent, caplog):
        generate = _generate_sequence(
            agent,
            _result("cut off", "MAX_TOKENS", output_tokens=5, reasoning_tokens=2),
            _result(),
        )

        with pytest.raises(_NoRetryError) as error:
            await agent._generate_with_retry(PROMPT, 14)

        assert str(error.value) == _exhausted(
            14, "MAX_TOKENS", "5 output tokens = 2 reasoning + 3 content"
        )
        assert generate.call_count == 1
        assert _records(caplog, logging.WARNING) == []

    async def test_fence_strip_runs_first_and_its_failure_is_retried(self, agent):
        generate = _generate_sequence(
            agent, _result("unstrippable", "MAX_TOKENS"), _result()
        )
        real_strip = engineering.strip_markdown_fences

        def strip(text: str) -> str:
            if text == "unstrippable":
                raise ValueError("bad fence")
            return real_strip(text)

        with patch.object(engineering, "strip_markdown_fences", side_effect=strip):
            assert await agent._generate_with_retry(PROMPT, 14) == VALID

        assert generate.call_count == 2

    async def test_short_stop_documents_recover_on_the_third_attempt(self, agent, caplog):
        generate = _generate_sequence(agent, _result("cut off"), _result("cut off"), _result())

        assert await agent._generate_with_retry(PROMPT, 14) == VALID

        assert generate.call_count == 3
        assert len(_records(caplog, logging.WARNING)) == 2

    async def test_terminal_failure_and_warning_arithmetic(self, agent, caplog):
        content = "# M\n## Acceptance Criteria\n1. Works."
        generate = _generate_sequence(agent, *[_result(content)] * 4)
        last = _incomplete(14, NO_VERIFICATION)

        with pytest.raises(RuntimeError) as error:
            await agent._generate_with_retry(PROMPT, 14)

        assert type(error.value) is RuntimeError
        assert str(error.value) == (
            f"Milestone 14 generation failed on all 3 attempts. Last error: {last}"
        )
        assert generate.call_count == 3
        assert _records(caplog, logging.WARNING) == [
            f"Milestone 14 generation attempt {attempt} of 3 failed: {last}"
            for attempt in (1, 2, 3)
        ]
        assert {r.msg for r in caplog.records if r.levelno == logging.WARNING} == {
            ATTEMPT_WARNING
        }

    async def test_general_runtime_error_is_preserved(self, agent):
        generate = _generate_sequence(agent, *[RuntimeError("boom")] * 3)

        with pytest.raises(RuntimeError) as error:
            await agent._generate_with_retry(PROMPT, 14)

        assert str(error.value) == (
            "Milestone 14 generation failed on all 3 attempts. Last error: boom"
        )
        assert generate.call_count == 3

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
    async def test_transport_error_is_retried(self, agent, caplog, error_type):
        generate = _generate_sequence(agent, error_type("dropped"), _result())

        assert await agent._generate_with_retry(PROMPT, 14) == VALID

        assert generate.call_count == 2
        assert _records(caplog, logging.WARNING) == [
            "Milestone 14 generation attempt 1 of 3 failed: dropped"
        ]

    async def test_persistent_transport_error_is_terminal(self, agent, caplog):
        message = "Server disconnected without sending a response."
        _generate_sequence(agent, *[httpx.RemoteProtocolError(message)] * 3)

        with pytest.raises(RuntimeError) as error:
            await agent._generate_with_retry(PROMPT, 14)

        assert str(error.value) == (
            f"Milestone 14 generation failed on all 3 attempts. Last error: {message}"
        )
        assert len(_records(caplog, logging.WARNING)) == 3

    async def test_other_errors_propagate_at_once(self, agent, caplog):
        generate = _generate_sequence(agent, KeyError("missing"), _result())

        with pytest.raises(KeyError):
            await agent._generate_with_retry(PROMPT, 14)

        assert generate.call_count == 1
        assert _records(caplog, logging.WARNING) == []

    async def test_transport_retry_does_not_reopen_the_ceiling(self, agent):
        generate = _generate_sequence(
            agent, httpx.ConnectError("refused"), _result(finish_reason="MAX_TOKENS"), _result()
        )

        with pytest.raises(_NoRetryError):
            await agent._generate_with_retry(PROMPT, 14)

        assert generate.call_count == 2

    async def test_success_writes_no_files(self, agent, tmp_path_factory, monkeypatch):
        working_directory = tmp_path_factory.mktemp("cwd")
        monkeypatch.chdir(working_directory)
        _generate_sequence(agent, _result())

        assert await agent._generate_with_retry(PROMPT, 14) == VALID

        assert list(working_directory.iterdir()) == []


# Milestone 17: run-level warning sweeps and the carried text.

TAG = f"{PRODUCES} x.py"
TICK = "\x60"
HEADING = "## Carried from the directive"
PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs. Each numbered case below is a "
    "test of every clause it states; a line above that names a case by number points to "
    "it and does not restate it."
)
LITERAL_WARNING = (
    "The " + "@" + "produces strip alters a regex literal before the planner sees it "
    "(write it as two adjacent literals): "
)
SPAN_WARNING = (
    "The " + "@" + "produces strip alters a code span before the planner sees it (keep the "
    "tag outside the span, or split the marker into two adjacent literals): "
)
NEGATED_WARNING = (
    "Milestone 7 states un-negated a phrase its directive text states only after NOT, "
    "NEVER or (not (check the line keeps the directive's polarity): line 2: the earliest of"
)


@pytest.fixture
def sweep_log(caplog):
    caplog.set_level(logging.DEBUG, logger=engineering.__name__)
    return caplog


def _window(project: Path, *contents: str | None, start: int = 1) -> list[Path]:
    """Write milestone files from `start` on; None leaves that number without a file."""
    directory = project / ".ai" / "milestones"
    directory.mkdir(parents=True, exist_ok=True)
    paths = [directory / f"MILESTONE_{start + i}.md" for i in range(len(contents))]
    for path, content in zip(paths, contents):
        if content is not None:
            path.write_text(content, encoding="utf-8")
    return paths


def _broken_window(project: Path, third: str) -> list[Path]:
    """Four files: not UTF-8, a directory, a readable one, and a missing one."""
    paths = _window(project, None, None, third, None)
    paths[0].write_bytes(b"\xff\xfe not text")
    paths[1].mkdir()
    return paths


def _carried(synthesized: str, carried: str) -> str:
    return f"{synthesized}\n{HEADING}\n\n{carried}"


def _unreadable(records: list[str], paths: list[Path]) -> None:
    read_failures = [r for r in records if r.startswith("Could not read")]
    assert len(read_failures) == 2
    for record, path in zip(read_failures, paths):
        assert record.startswith(f"Could not read {path} for the warning sweep: ")


class TestWindowAndGuardedReads:
    def test_paths_are_the_unresolved_window(self, agent):
        paths = agent._run_milestone_paths(["a", "b"], 6, "rel/../proj")

        assert paths == [
            Path("rel/../proj/.ai/milestones/MILESTONE_6.md"),
            Path("rel/../proj/.ai/milestones/MILESTONE_7.md"),
        ]
        assert agent._run_milestone_paths([], 6, "p") == []

    def test_the_two_reads_differ_only_in_the_carried_part(self, tmp_path):
        path = tmp_path / "m.md"
        path.write_text(_carried("spec", "own"), encoding="utf-8")

        assert engineering._read_for_sweep(path) == "spec"
        assert engineering._read_whole_for_sweep(path) == _carried("spec", "own")

    @pytest.mark.parametrize("name", ["_read_for_sweep", "_read_whole_for_sweep"])
    @pytest.mark.parametrize("kind", ["invalid", "directory", "missing"])
    def test_an_unreadable_path_is_logged_not_raised(self, tmp_path, sweep_log, name, kind):
        path = tmp_path / "m.md"
        if kind == "invalid":
            path.write_bytes(b"\xff")
        elif kind == "directory":
            path.mkdir()

        assert getattr(engineering, name)(path) is None

        (record,) = _records(sweep_log, logging.WARNING)
        assert record.startswith(f"Could not read {path} for the warning sweep: ")


class TestStripSurvival:
    def test_strip_casualties_names_a_regex_literal_the_strip_would_cut(self):
        double = 're.compile(r"`?' + PRODUCES + r'\s*[^\s`]+`?"'
        single = "re.compile( r'" + PRODUCES + " x'"

        assert engineering._strip_casualties(f"TAG_RE = {double})") == [double]
        assert engineering._strip_casualties(f"TAG_RE = {single})") == [single]

    def test_a_real_tag_after_a_literal_is_not_a_casualty(self):
        text = f're.compile(r"abc")  (`{TAG}`)'

        assert engineering._strip_casualties(text) == []
        assert engineering._strip_casualties('re.compile(r"abc")') == []

    def test_the_split_literal_compiles_to_the_parents_pattern(self):
        split = 'r"`?@" r"' + r'produces:\s*[^\s`]+`?[ \t]?"'

        assert engineering._strip_casualties(f"re.compile({split})  # {TAG}") == []
        whole = "`?" + PRODUCES + r"\s*[^\s`]+`?[ \t]?"
        assert ast.literal_eval(split) == whole
        assert engineering._PRODUCES_TAG_RE.pattern == whole

    def test_each_strip_casualty_is_warned_once(self, agent, sweep_log):
        literal = 're.compile(r"' + PRODUCES + ' x"'
        text = f"a = {literal})\nb = {literal})\n"

        agent._warn_strip_casualties(text, text)

        assert _records(sweep_log, logging.WARNING) == [LITERAL_WARNING + literal]

    def test_a_longer_span_is_a_casualty_and_declarations_are_not(self):
        wrapped = f"  Write `` `{TAG}` `` on the line.  "
        text = f"Declare `{TAG}`\n{wrapped}\nDone (`{TAG}`).\n"

        assert engineering._span_casualties(text) == [wrapped.strip()]

    def test_a_span_holding_words_beside_a_tag_is_a_casualty(self):
        line = f"Emit `the {TAG} tag` here."

        assert engineering._span_casualties(line) == [line]

    def test_a_line_with_two_altered_spans_is_named_once(self):
        line = f"Both `a {TAG}` and `b {TAG}` change."

        assert engineering._span_casualties(line) == [line]

    def test_a_marker_without_a_tag_or_a_line_without_the_marker_is_not_a_casualty(self):
        marker_only = f"The `{PRODUCES}` marker."

        assert engineering._span_casualties(f"{marker_only}\n`plain span`\n") == []
        assert engineering._span_casualties("`plain span`") == []

    def test_a_casualty_line_in_both_texts_is_warned_once(self, agent, sweep_log):
        line = f"Emit `the {TAG} tag` here."

        agent._warn_strip_casualties(line, line)

        assert _records(sweep_log, logging.WARNING) == [SPAN_WARNING + line]

    def test_literal_warnings_come_before_span_warnings(self, agent, sweep_log):
        span_line = f"Emit `the {TAG} tag` here."
        literal = 're.compile(r"' + PRODUCES + ' x"'

        agent._warn_strip_casualties(f"{span_line}\nP = {literal})\n", "")

        assert _records(sweep_log, logging.WARNING) == [
            LITERAL_WARNING + literal,
            SPAN_WARNING + span_line,
        ]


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
GUARDS = [
    " (inspection-only).",
    "; no test asserts absence.",
    "; do not assert absence.",
    "; do not assert the absence.",
    ", verified by inspection.",
    ", verified by code inspection.",
    ", verified by review inspection.",
    ": do NOT write tests asserting that they are absent.",
]


class TestAbsenceDetectors:
    @pytest.mark.parametrize("line", ABSENCE_LINES)
    def test_absence_prescriptions_are_flagged(self, line):
        assert engineering._scan_absence_prescriptions(line) == [line]

    @pytest.mark.parametrize("guard", GUARDS)
    def test_guarded_or_ordinary_prohibitions_are_not_flagged(self, guard):
        scan = engineering._scan_absence_prescriptions

        assert scan("The module contains no stubs" + guard) == []
        assert scan("Do not edit the file.\nDo not declare `execute_command_in_container`.") == []

    def test_an_absence_verified_by_review_inspection_is_guarded(self):
        text = "The module contains no stubs, verified by review inspection."

        assert engineering._scan_absence_prescriptions(text) == []

    def test_no_stub_clause_flags_the_first_line_only_without_a_guard(self):
        text = "Do not declare `_one`.\nDo not declare `_two`."

        assert engineering._scan_absence_prescriptions(text) == ["Do not declare `_one`."]
        assert engineering._scan_absence_prescriptions(text + "\nx (inspection-only)") == []

    def test_the_clause_is_appended_after_the_absence_lines(self):
        first = "The module contains no stubs."
        second = "Do not declare `_finalize_plan`."

        assert engineering._scan_absence_prescriptions(f"{second}\n{first}") == [first, second]
        assert engineering._scan_absence_prescriptions(f"{first}\n{second}") == [first, second]
        assert (
            engineering._scan_absence_prescriptions(
                "Do not declare `_finalize_plan(self, plan_entries)`."
            )
            == []
        )

    def test_a_test_pinning_a_placeholder_to_not_implemented_is_flagged(self):
        lines = [
            "Test asserts `foo()` raises NotImplementedError.",
            "Use pytest.raises(NotImplementedError) on it.",
        ]

        assert engineering._scan_placeholder_pins("\n".join(lines)) == lines

    def test_prescribing_a_placeholder_is_not_a_pin(self):
        text = 'The body is `raise NotImplementedError("later")`.'

        assert engineering._scan_placeholder_pins(text) == []

    def test_the_permanent_no_placeholder_scan_is_not_a_pin(self):
        text = "Assert no function body is a placeholder raising NotImplementedError."

        assert engineering._scan_placeholder_pins(text) == []

    def test_a_cited_placeholder_scan_test_is_not_a_pin(self):
        text = "`test_no_placeholder_function_bodies` asserts none raises NotImplementedError."

        assert engineering._scan_placeholder_pins(text) == []

    def test_a_scoped_absence_phrased_as_a_verification_is_flagged(self):
        text = "Verify no call to `read` for routing."

        assert engineering._scan_scoped_absences(text) == [text]

    @pytest.mark.parametrize("guard", ["behaviourally", "behavioral test", "with a decoy"])
    def test_a_scoped_absence_already_verified_behaviourally_is_not_flagged(self, guard):
        text = f"Verify no call to `read` for routing, {guard}."

        assert engineering._scan_scoped_absences(text) == []

    def test_each_warning_in_full_and_in_order(self, agent, tmp_path, sweep_log):
        pin = "Assert it raises NotImplementedError."
        absence = "The module contains no stubs."
        scoped = "Verify no call to `read` for routing."
        text = _carried(f"{scoped}\n{absence}\n{pin}", "The module contains no stubs.")
        _window(tmp_path, None, text, start=6)

        agent._warn_absence_prescriptions(["a", "b"], 6, str(tmp_path))

        assert _records(sweep_log, logging.WARNING) == [
            "Milestone 7 pins a placeholder body to NotImplementedError (the milestone that "
            f"fills it in will break the test): {pin}",
            "Milestone 7 prescribes an absence without the inspection-only marker (a test may "
            f"assert a later method is absent): {absence}",
            "Milestone 7 verifies a scoped absence (test it behaviourally; a source grep "
            f"breaks when a later milestone uses the name for another purpose): {scoped}",
        ]

    def test_the_sweep_skips_what_it_cannot_read(self, agent, tmp_path, sweep_log):
        paths = _broken_window(tmp_path, "The module contains no stubs.\n")

        agent._warn_absence_prescriptions([1, 2, 3, 4], 1, str(tmp_path))

        records = _records(sweep_log, logging.WARNING)
        _unreadable(records, paths)
        assert len(records) == 3
        assert records[2].startswith("Milestone 3 prescribes an absence")
        assert paths[2].read_text(encoding="utf-8") == "The module contains no stubs.\n"


CARRY_CONTRACT = f"""\
## 4 Four
### 4.3 Rules
(1) alpha
(2) beta
(3) gamma
(4) delta
## 7 Seven
### 7.1 Requirements
Section intro.

- **Executor** lead
  1. one
  2. two
     a. sub a

     b. sub b
  3. three
  4. four

- **Tier 1 extraction** first tier
  1. t one
- **Tier 1b extraction** other tier
  1. t two
"""


def _bullet(refs: str) -> str:
    return f"1. Build it.\n   *Carry:* {refs}"


class TestCarriedParsers:
    def test_synthesized_part_stops_at_the_heading_line(self):
        assert engineering._synthesized_part(_carried("a\n", "b")) == "a\n"
        sentence = f"See {HEADING} below."
        assert engineering._synthesized_part(sentence) == sentence

    @pytest.mark.parametrize(
        ("golden", "expected"),
        [
            ("1. One\n   continues\n", {1: "1. One\n   continues"}),
            ("1. One\n  2. nested\n", {1: "1. One\n  2. nested"}),
            ("1. One\n**[G]** g\n", {1: "1. One"}),
            ("intro\n1. One\n\n## H\nx\n2. Two\n\n", {1: "1. One", 2: "2. Two"}),
            ("", {}),
        ],
    )
    def test_golden_bullets(self, golden, expected):
        assert engineering._golden_bullets(golden) == expected

    def test_the_shipped_golden_and_contract_fixtures(self):
        fixtures = resolve_blueprints_dir() / "fixtures"
        golden = (fixtures / "SD_90_Gate_Golden.golden.md").read_text(encoding="utf-8")
        contract = (fixtures / "SD_90_Gate_Golden.contract.md").read_text(encoding="utf-8")

        appendices = engineering._carry_appendices(golden, contract)

        assert sorted(appendices) == [1, 2]
        assert appendices[1].startswith("1. **M1 - Alpha")
        assert appendices[1].endswith("`double(3) == 6`.")
        assert appendices[2].endswith("`negate(4) == -4`.")
        section = engineering._contract_section(contract, "4.1")
        assert "GATE_MARK_ALPHA" in section
        assert "GATE_MARK_BETA" not in section

    def test_a_section_ends_only_at_a_numbered_heading(self):
        text = "## 4 A\nx\n## Notes\ny\n## 5 B\nz\n"

        assert engineering._contract_section(text, "4") == "x\n## Notes\ny\n"
        assert engineering._contract_section(text, "9") is None
        assert engineering._contract_section("## 4 A\nx\n### 4.1 B\ny\n", "4") == (
            "x\n### 4.1 B\ny\n"
        )

    def test_a_fenced_heading_is_not_a_section(self):
        text = "```\n## 4 X\n```\n## 4 A\nz\n"

        assert engineering._contract_section(text, "4") == "z\n"

    def test_a_hyphenated_label_is_another_group(self):
        text = "- **Executor-like** one.\n  1. a\n- **Executor** two.\n  1. b\n"

        group = engineering._contract_group(text, "Executor")

        assert group[:2] == ["- **Executor** two.", "  1. b"]

    def test_a_group_ends_at_an_unindented_line(self):
        text = (
            "Intro\n- **Executor** lead line\n  (1) alpha\n  (2) beta\n"
            "Unindented paragraph\n- **Other** x\n"
        )

        assert engineering._contract_group(text, "Executor") == [
            "- **Executor** lead line",
            "  (1) alpha",
            "  (2) beta",
        ]

    def test_items_as_written(self):
        parse = engineering._parse_carry_items

        assert parse(f"3, 1{EN}3") == ([3, 1, 2, 3], False)
        assert parse(f"(2){EM}(3), (7)") == ([2, 3, 7], True)

    @pytest.mark.parametrize(
        ("spec", "message"),
        [
            ("two", "'two' is not an item number or range"),
            ("1-2-3", "'1-2-3' is not an item number or range"),
            ("3-1", "'3-1' runs backwards"),
            ("(1), 2", "it mixes (n) and n items"),
        ],
    )
    def test_item_errors(self, spec, message):
        with pytest.raises(ValueError) as error:
            engineering._parse_carry_items(spec)

        assert str(error.value) == message

    def test_depth_is_the_smallest_marker_indent(self):
        block = "lead\n  (1) deep one\n(2) shallow two\n(3) shallow three\n"

        assert engineering._carry_items(block, True) == (
            ["lead", "  (1) deep one"],
            {2: "(2) shallow two", 3: "(3) shallow three"},
            set(),
        )

    def test_the_first_item_wins_and_trailing_whitespace_goes(self):
        contract = "## 4.3 S\n(1) alpha\n    more  \t\n(2) beta\n(1) again\n"

        assert engineering._resolve_carry_ref(f"{SIGN}4.3 (1)", contract) == (
            f"*From the contract: {SIGN}4.3 (1)*\n\n(1) alpha\n    more",
            [(1, 2, False)],
        )

    def test_a_blank_line_counts_in_an_items_length(self):
        _, items = engineering._resolve_carry_ref(f"{SIGN}7.1 [Executor] 2", CARRY_CONTRACT)

        assert items == [(2, 4, False)]

    def test_missing_items_are_listed(self):
        contract = "## 4 A\n1. a\n2. b\n3. c\n"

        with pytest.raises(ValueError) as error:
            engineering._resolve_carry_ref(f"{SIGN}4 3, 8, 9", contract)

        assert str(error.value) == "no item 8, 9 there"

    def test_lazy_items(self):
        contract = "## 4 A\n(1) a\n(2) b\nplain\n(3) c\n\nparagraph\n"
        golden = _bullet(f"{SIGN}4 (1){EN}(3)")

        ((_, _, items),) = engineering._carry_resolutions(golden, contract)[1]

        assert items == [(1, 1, False), (2, 1, True), (3, 1, False)]

    def test_every_carry_line_counts_and_empty_references_are_skipped(self):
        contract = "## 4.3 S\n(1) a\n(2) b\n"
        golden = (
            f"1. B\n   *Carry:* {SIGN}4.3 (1); ; {SIGN}4.3 (2)\n   *Carry:* {SIGN}4.3 (2)\n"
        )

        resolved = engineering._carry_resolutions(golden, contract)[1]

        assert [ref for ref, _, _ in resolved] == [
            f"{SIGN}4.3 (1)",
            f"{SIGN}4.3 (2)",
            f"{SIGN}4.3 (2)",
        ]


class TestCarryAppendices:
    def test_a_bullet_without_references_is_its_own_appendix(self):
        assert engineering._carry_appendices("1. One\n   plain\n", "") == {
            1: "1. One\n   plain"
        }

    def test_blocks_are_copied_byte_for_byte(self):
        first = f"{SIGN}7.1 [Executor] 3, 1{EN}3"
        second = f"{SIGN}4.3 (2){EN}(3)"
        golden = _bullet(f"{first}; {second}")

        assert engineering._carry_appendices(golden, CARRY_CONTRACT)[1] == (
            f"{golden}\n\n"
            f"*From the contract: {first}*\n\n"
            "- **Executor** lead\n\n"
            "  3. three\n  1. one\n  2. two\n     a. sub a\n\n     b. sub b\n\n"
            f"*From the contract: {second}*\n\n"
            "(2) beta\n(3) gamma"
        )

    def test_a_section_item_stops_at_an_unindented_paragraph(self):
        contract = "## 4 A\nIntro.\n\n1. item\n   continued\nParagraph.\n2. other\n"
        ref = f"{SIGN}4 1"

        appendix = engineering._carry_appendices(_bullet(ref), contract)[1]

        assert appendix == (
            f"{_bullet(ref)}\n\n*From the contract: {ref}*\n\n1. item\n   continued"
        )

    def test_tags_and_history_labels_are_cleaned(self):
        golden = f"1. One (amendment #12) (`{TAG}`)\n   two (Amendments #1, #2)"

        assert engineering._carry_appendices(golden, "") == {1: "1. One\n   two"}

    @pytest.mark.parametrize(
        ("ref", "message"),
        [
            (f"{SIGN}9 1", f"the contract has no {SIGN}9"),
            (f"{SIGN}7.1 [Nobody] 1", "0 groups led by [Nobody], not one"),
            (f"{SIGN}7.1 [Tier] 1", "2 groups led by [Tier], not one"),
            (f"{SIGN}7.1 [Executor] 9", "no item 9 there"),
            (f"{SIGN}4.3 (1), 2", "it mixes (n) and n items"),
            (f"{SIGN}4.3 (3)-(1)", "'(3)-(1)' runs backwards"),
            (f"{SIGN}4.3 two", "'two' is not an item number or range"),
            (
                "4.3 (1)",
                f"it is not of the form {SIGN}<section> [<group>] <items>",
            ),
        ],
    )
    def test_an_unresolvable_reference_raises(self, ref, message):
        with pytest.raises(RuntimeError) as error:
            engineering._carry_appendices(_bullet(ref), CARRY_CONTRACT)

        assert str(error.value) == (
            f"Golden bullet 1 carries an unresolvable reference {ref!r}: {message}."
        )
        assert type(error.value.__cause__) is ValueError

    def test_a_label_matches_one_tier_only(self):
        ref = f"{SIGN}7.1 [Tier 1] 1"

        appendix = engineering._carry_appendices(_bullet(ref), CARRY_CONTRACT)[1]

        assert "Tier 1 extraction" in appendix
        assert "t one" in appendix
        assert "Tier 1b" not in appendix
        assert "t two" not in appendix

    def test_two_groups_of_one_name_raise(self):
        contract = "## 4 A\n- **Executor** a\n  1. x\n- **Executor** b\n  1. y\n"

        with pytest.raises(RuntimeError, match="2 groups led by"):
            engineering._carry_appendices(_bullet(f"{SIGN}4 [Executor] 1"), contract)


class TestAppendCarries:
    def test_appends_the_section_and_logs_the_count(self, agent, tmp_path, sweep_log):
        paths = _window(tmp_path, "  body  \n\n\n", "untouched\n", None, start=3)

        count = agent._append_carries(
            {0: "own text", 1: "", 2: "no file"}, [1, 2, 3], 3, str(tmp_path)
        )

        assert count == 1
        assert paths[0].read_text(encoding="utf-8") == (
            f"  body  \n\n{HEADING}\n\n{PREAMBLE}\n\nown text\n"
        )
        assert paths[1].read_text(encoding="utf-8") == "untouched\n"
        assert not paths[2].exists()
        assert _records(sweep_log, logging.INFO) == [
            f"Appended the directive's own text to 1 milestone file(s) under '{HEADING}'."
        ]

    def test_nothing_appended_logs_nothing(self, agent, tmp_path, sweep_log):
        _window(tmp_path, "body\n")

        assert agent._append_carries({}, [1], 1, str(tmp_path)) == 0
        assert _records(sweep_log, logging.INFO) == []

    @pytest.mark.parametrize("error_type", [OSError, KeyboardInterrupt])
    def test_a_failed_write_removes_the_window(self, agent, tmp_path, monkeypatch, error_type):
        keep, *window = _window(tmp_path, "keep", "a\n", "b\n")
        real_write = Path.write_text
        failure = error_type("boom")

        def write(self, *args, **kwargs):
            if self == window[1]:
                raise failure
            return real_write(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", write)

        with pytest.raises(error_type) as error:
            agent._append_carries({0: "x", 1: "y"}, [1, 2], 2, str(tmp_path))

        assert error.value is failure
        assert not any(path.exists() for path in window)
        assert keep.read_text(encoding="utf-8") == "keep"

    def test_a_failed_unlink_does_not_stop_the_cleanup(
        self, agent, tmp_path, monkeypatch, sweep_log
    ):
        window = _window(tmp_path, "a\n", "b\n", "c\n")
        real_write, real_unlink = Path.write_text, Path.unlink

        def write(self, *args, **kwargs):
            if self == window[2]:
                raise KeyboardInterrupt
            return real_write(self, *args, **kwargs)

        def unlink(self, *args, **kwargs):
            if self == window[0]:
                raise OSError("busy")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", write)
        monkeypatch.setattr(Path, "unlink", unlink)

        with pytest.raises(KeyboardInterrupt):
            agent._append_carries({0: "x", 1: "y", 2: "z"}, [1, 2, 3], 1, str(tmp_path))

        assert not window[1].exists()
        assert not window[2].exists()
        assert _records(sweep_log, logging.WARNING) == []


class TestNegatedPhrases:
    def test_phrases_after_a_mark(self):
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
        text = "NOT one two, three four\nNOT the\nearliest of x.\n"

        assert engineering._negated_phrases(text) == []

    def test_phrase_boundaries(self):
        pattern = engineering._phrase_re("the earliest of")

        assert pattern.search("to The  earliest\tof: x")
        for text in ("x the earliest ofy", "x `the earliest of` y", "xthe earliest of y"):
            assert pattern.search(text) is None

    def test_unnegated_lines(self):
        text = (
            "runs to the earliest of: a\nNOT the earliest of\n"
            "it is not by design the earliest of\nnot here. Then the earliest of y\n"
            "never mind; the earliest of z\nwithout it, the earliest of w\n"
        )

        pattern = engineering._phrase_re("the earliest of")

        assert engineering._unnegated_lines(text, pattern) == [1, 4, 5]

    def test_a_dropped_negation_is_found(self):
        carried = "NOT the earliest of the three."
        synthesized = "Intro.\nIts interval runs to the earliest of: a, b.\n"
        negated = "Its interval ends at the first, NOT the earliest of them.\n"

        find = engineering._unnegated_phrases

        assert find(_carried(synthesized, carried), "") == [(2, "the earliest of")]
        assert find(_carried(negated, carried), "") == []

    def test_an_unnegated_statement_in_carried_or_excerpt_suppresses(self):
        synthesized = "the earliest of a\n"
        carried = "NOT the earliest of x."
        find = engineering._unnegated_phrases
        text = _carried(synthesized, carried)

        assert find(_carried(synthesized, f"{carried}\nTake the earliest of a and b."), "") == []
        assert find(text, "Use the earliest of x.") == []
        assert find(text, "NOT the earliest of x.") == [(1, "the earliest of")]

    def test_no_heading_no_hits(self):
        text = f"See {HEADING} below.\nthe earliest of a\nNOT the earliest of x.\n"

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

    def test_the_sweep_returns_positions_and_warns_in_full(self, agent, tmp_path, sweep_log):
        carried = "NOT the earliest of x."
        _window(
            tmp_path,
            _carried("clean\n", carried),
            _carried("a\nthe earliest of b\n", carried),
            start=6,
        )

        assert agent._warn_negated_phrases([1, 2], 6, str(tmp_path), {}) == {1: [2]}
        assert _records(sweep_log, logging.WARNING) == [NEGATED_WARNING]

    def test_an_excerpt_applies_to_its_own_position(self, agent, tmp_path):
        text = _carried("the earliest of a\n", "NOT the earliest of x.")
        _window(tmp_path, text, text)

        flagged = agent._warn_negated_phrases(
            [1, 2], 1, str(tmp_path), {0: "the earliest of b"}
        )

        assert flagged == {1: [1]}

    def test_the_sweep_skips_what_it_cannot_read(self, agent, tmp_path, sweep_log):
        paths = _broken_window(
            tmp_path, _carried("the earliest of a\n", "NOT the earliest of x.")
        )

        assert agent._warn_negated_phrases([1, 2, 3, 4], 1, str(tmp_path), {}) == {2: [1]}

        records = _records(sweep_log, logging.WARNING)
        _unreadable(records, paths)
        assert len(records) == 3


def _sig(signature: str) -> str:
    return f"{TICK}{signature}{TICK}"


class TestContradictedSignatures:
    def test_close_paren(self):
        close = engineering._close_paren

        assert close("f(a, (b)) -> T", 1) == 8
        assert close("f(a`b) -> T", 1) == -1
        assert close("f(a, b -> T", 1) == -1
        assert close("f(" + "a" * 598 + ")", 1) == 600
        assert close("f(" + "a" * 599 + ")", 1) == -1

    @pytest.mark.parametrize(
        ("text", "expected"),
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
        assert engineering._signatures("def\nf() -> int\n") == [(2, "f", "int")]

    def test_split_top(self):
        assert engineering._split_top("a[b, c], d(e, f), g", ",") == [
            "a[b, c]",
            " d(e, f)",
            " g",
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

    def test_a_contradiction_with_the_contract(self):
        signature = "async def f(self, state: GraphState)"
        text = _carried(f"Intro.\nAdd {_sig(signature + ' -> Dict[str, Any]')}.\n", "x")
        contract = _sig(f"{signature} -> GraphState")

        assert engineering._contradicted_signatures(text, contract) == [
            (2, "f", "Dict[str, Any]", ["GraphState"])
        ]

    @pytest.mark.parametrize(
        ("synthesized", "contract"),
        [
            ("def f() -> dict[str, str]", _sig("def f() -> dict")),
            ("def f() -> logging.Logger", _sig("def f() -> Logger")),
            ("def f() -> Path | None", _sig("def f() -> Optional[Path]")),
            (
                "def f() -> str",
                f"class A: {_sig('def f() -> int')}\nclass B: {_sig('def f() -> str')}",
            ),
            ("def f() -> str", _sig("def other() -> int")),
            ("def f() -> Callable[[Path], Graded]", _sig("f(root) -> grade_fn")),
            ("def f() -> plan_entries", _sig("def f() -> list[str]")),
            ("def f() -> R", _sig("def f() -> T")),
        ],
    )
    def test_compatible_signatures_are_not_hits(self, synthesized, contract):
        text = _carried(_sig(synthesized), "x")

        assert engineering._contradicted_signatures(text, contract) == []

    def test_the_carried_part_states_types_too(self):
        text = _carried(_sig("def f() -> str"), _sig("def f() -> int"))

        assert engineering._contradicted_signatures(text, "") == [(1, "f", "str", ["int"])]

    def test_without_the_heading_line_nothing_is_checked(self):
        text = f"{_sig('f() -> str')}, see {HEADING} below: {_sig('f() -> int')}\n"

        assert engineering._contradicted_signatures(text, "") == []
        assert engineering._contradicted_signatures(_sig("f() -> str"), "f() -> int") == []

    def test_stated_types_are_distinct_and_sorted(self):
        contract = "\n".join(
            _sig(f"def f() -> {stated}")
            for stated in ("str", "Dict[str, int]", "dict", "int")
        )
        text = _carried(_sig("def f() -> bytes"), "x")

        ((_, _, _, stated),) = engineering._contradicted_signatures(text, contract)

        assert stated == ["Dict[str, int]", "int", "str"]

    def test_the_sweep_returns_positions_and_warns_in_full(self, agent, tmp_path, sweep_log):
        _window(
            tmp_path,
            _carried("clean\n", "x"),
            _carried(f"a\n{_sig('def f() -> bytes')}\n", "x"),
            start=6,
        )
        contract = f"{_sig('def f() -> str')} {_sig('def f() -> int')}"

        flagged = agent._warn_contradicted_signatures([1, 2], 6, str(tmp_path), contract)

        assert flagged == {1: [2]}
        assert _records(sweep_log, logging.WARNING) == [
            "Milestone 7 gives f a return type the directive text never states for it "
            "(it states int or str): line 2: -> bytes"
        ]

    def test_the_sweep_skips_what_it_cannot_read(self, agent, tmp_path, sweep_log):
        paths = _broken_window(tmp_path, _carried(_sig("def f() -> bytes"), "x"))

        flagged = agent._warn_contradicted_signatures(
            [1, 2, 3, 4], 1, str(tmp_path), _sig("def f() -> str")
        )

        assert flagged == {2: [1]}
        records = _records(sweep_log, logging.WARNING)
        _unreadable(records, paths)
        assert len(records) == 3


# Milestone 18: execute(), the generation gather and the warnings record.
# Numbers in the test names are the carried directive's test cases.

SIBLINGS = (
    "_compute_scope_map",
    "_slice_to_excerpts",
    "_finalize_plan",
    "_warn_strip_casualties",
    "_append_carries",
    "_warn_absence_prescriptions",
    "_warn_negated_phrases",
    "_warn_contradicted_signatures",
)
SCOPING = ("_compute_scope_map", "_slice_to_excerpts")
CARRYING = ("_finalize_plan", "_append_carries")
TWO_PLAN = "1. **M1 - A**: a\n2. **M2 - B**: b\n"
THREE_PLAN = TWO_PLAN + "3. **M3 - C**: c\n"
COVERAGE_PREFIX = "contract sections in no milestone slice"


def _dark_warning(ids: str) -> str:
    return f"{COVERAGE_PREFIX}: {ids} {EM} prescription the LSE will never see"


def _body(number: int, line: str = "Done.") -> str:
    return (
        f"### Milestone {number}: T\n\n{line}\n\n"
        "## Acceptance Criteria\n\n## Verification\n\nDone.\n"
    )


def _milestone(project: Path, number: int) -> Path:
    return project / ".ai" / "milestones" / f"MILESTONE_{number}.md"


def _synthesis(project: Path) -> Path:
    return project / ".ai" / "synthesis"


def _warnings_text(project: Path) -> str:
    return (_synthesis(project) / "WARNINGS.md").read_text(encoding="utf-8")


def _run_state(tmp_path: Path, name: str = "SD_01_X.md") -> dict:
    return {
        "agent_name": "lse",
        "directive": "# D\n",
        "project_context": str(tmp_path / "project"),
        "metadata": {"directive_path": str(tmp_path / name)},
    }


def _rig(
    agent: LSEAgent,
    *,
    plan: str = TWO_PLAN,
    contract: str = "",
    golden: str = "",
    real: tuple[str, ...] = (),
    start: int = 1,
    line: str = "Done.",
) -> None:
    """Mock every sibling `execute()` calls, except those named in `real`."""
    agent._derive_stage65_sidecars = AsyncMock(return_value=(contract, golden, plan))
    returns = {"_compute_scope_map": {}, "_slice_to_excerpts": {}, "_finalize_plan": start}
    for name in SIBLINGS:
        if name not in real:
            setattr(agent, name, MagicMock(return_value=returns.get(name)))
    agent._run_milestone_paths = MagicMock(wraps=agent._run_milestone_paths)

    async def generate(prompt, number):
        return _body(number, line)

    agent._generate_with_retry = AsyncMock(side_effect=generate)


def _recording_composer(agent: LSEAgent) -> dict[int, str]:
    """Mock the composer and return the excerpt each milestone number received."""
    received: dict[int, str] = {}

    async def compose(number, title, description, plan_text, contract_excerpt=""):
        received[number] = contract_excerpt
        return (number, _body(number))

    agent._generate_milestone = AsyncMock(side_effect=compose)
    return received


def _logging(*calls):
    """A side effect that logs each `(level, message, *args)` on the module logger."""

    def emit(*_args):
        for level, message, *args in calls:
            engineering.logger.log(level, message, *args)

    return emit


@pytest.fixture
def project(tmp_path) -> Path:
    return tmp_path / "project"


@pytest.mark.parametrize("key", ["directive", "project_context"])
@pytest.mark.parametrize("value", ["absent", None, ""])
async def test_01_missing_or_empty_input_raises_value_error(agent, tmp_path, key, value):
    state = _run_state(tmp_path)
    if value == "absent":
        del state[key]
    else:
        state[key] = value

    with pytest.raises(ValueError) as error:
        await agent.execute(state)

    assert str(error.value).startswith(f"LSEAgent.execute requires state['{key}']")


async def test_02_missing_directive_path_raises_key_error_before_any_sibling(agent, tmp_path):
    _rig(agent)
    state = _run_state(tmp_path)
    state["metadata"] = {}

    with pytest.raises(KeyError):
        await agent.execute(state)

    agent._derive_stage65_sidecars.assert_not_called()
    agent._generate_with_retry.assert_not_called()
    for name in SIBLINGS:
        getattr(agent, name).assert_not_called()


async def test_03_duplicate_ordinals_raise_before_any_generation(agent, tmp_path):
    _rig(agent)
    agent._generate_milestone = AsyncMock()
    entries = [(1, "A", "a"), (1, "B", "b")]

    with patch.object(engineering, "_parse_plan", return_value=entries):
        with pytest.raises(RuntimeError) as error:
            await agent.execute(_run_state(tmp_path))

    assert str(error.value).startswith("Duplicate milestone ordinal 1 in the parsed plan. ")
    agent._generate_milestone.assert_not_called()
    agent._finalize_plan.assert_not_called()


async def test_04_returns_exactly_the_contract_and_leaves_state(agent, tmp_path, project):
    _rig(agent, start=6)
    state = _run_state(tmp_path)

    result = await agent.execute(state)

    assert result == {
        "agent_name": "lead_systems_engineer",
        "milestones_content": [
            str(_milestone(project, 6).resolve()),
            str(_milestone(project, 7).resolve()),
        ],
    }
    assert state == _run_state(tmp_path)


async def test_05_check_receives_the_run_values(agent, tmp_path, project):
    _rig(agent, start=6)
    results = [(6, "a"), (7, "b")]
    agent._run_phase2_generation = AsyncMock(return_value=results)
    agent._check_phase2_results = MagicMock()

    await agent.execute(_run_state(tmp_path))

    entries = agent._run_phase2_generation.call_args.args[0]
    assert [entry[1] for entry in entries] == ["M1 - A", "M2 - B"]
    agent._check_phase2_results.assert_called_once_with(results, entries, 6, str(project))


OFFSET_CONTRACT = (
    "## 1 Global\nGLOBAL-MARK\n## 2 Alpha\nALPHA-MARK\n"
    "## 3 Beta\nBETA-MARK\n## 4 Unmapped\nUNMAPPED-MARK\n"
)
OFFSET_GOLDEN = (
    f"**Global sections:** {SIGN}1\n\n"
    f"20. **M20 - First**: alpha-bullet (Covers Contract {SIGN}2)\n"
    f"21. **M21 - Second**: beta-bullet (Covers Contract {SIGN}3)\n"
)


async def test_06_offset_golden_sends_each_milestone_its_own_excerpt(agent, tmp_path, project):
    _window(project, "old\n", start=5)
    agent._derive_stage65_sidecars = AsyncMock(
        return_value=(OFFSET_CONTRACT, OFFSET_GOLDEN, OFFSET_GOLDEN)
    )
    received = _recording_composer(agent)

    await agent.execute(_run_state(tmp_path))

    assert sorted(received) == [6, 7]
    assert "ALPHA-MARK" in received[6] and "BETA-MARK" not in received[6]
    assert "BETA-MARK" in received[7] and "ALPHA-MARK" not in received[7]
    for excerpt in received.values():
        assert "GLOBAL-MARK" in excerpt
        assert "UNMAPPED-MARK" not in excerpt


async def test_07_a_bullet_without_a_map_shifts_no_excerpt(agent, tmp_path):
    golden = (
        f"**Global sections:** {SIGN}1\n\n"
        f"1. **M1 - A**: a (Covers Contract {SIGN}2)\n"
        "2. **M2 - B**: b\n"
        f"3. **M3 - C**: c (Covers Contract {SIGN}3)\n"
    )
    _rig(agent, plan=golden, contract=OFFSET_CONTRACT, golden=golden, real=SCOPING)
    received = _recording_composer(agent)

    await agent.execute(_run_state(tmp_path))

    assert received[2] == ""
    assert "BETA-MARK" in received[3] and "ALPHA-MARK" not in received[3]


async def test_08_composer_renders_then_generates(agent):
    agent._render_milestone_prompt = MagicMock(return_value=("s", "h"))
    agent._generate_with_retry = AsyncMock(return_value="content")

    result = await agent._generate_milestone(7, "T", "D", "plan", contract_excerpt="X")

    assert result == (7, "content")
    agent._render_milestone_prompt.assert_called_once_with(
        7, "T", "D", "plan", contract_excerpt="X"
    )
    agent._generate_with_retry.assert_awaited_once_with(("s", "h"), 7)


async def test_09_composer_without_an_excerpt_passes_an_empty_string(agent):
    agent._render_milestone_prompt = MagicMock(return_value=("s", "h"))
    agent._generate_with_retry = AsyncMock(return_value="content")

    await agent._generate_milestone(1, "T", "D", "P")

    assert agent._render_milestone_prompt.call_args.kwargs == {"contract_excerpt": ""}


async def test_10_inputs_are_archived_before_any_generation(agent, tmp_path, project):
    _rig(agent)
    seen: list[set[str]] = []

    async def compose(number, *args, **kwargs):
        seen.append({path.name for path in _synthesis(project).iterdir()})
        return (number, _body(number))

    agent._generate_milestone = AsyncMock(side_effect=compose)

    await agent.execute(_run_state(tmp_path))

    assert {"SYSTEM.md", "INDEX.md", "MILESTONE_1.prompt.md", "MILESTONE_2.prompt.md"} <= seen[0]
    assert (_synthesis(project) / "SYSTEM.md").read_text(encoding="utf-8") == PERSONA


async def test_11_archive_receives_five_positional_arguments(agent, project):
    _rig(agent)
    agent._archive_lse_inputs = MagicMock()
    entries, excerpts = [(3, "A", "a")], {0: ""}

    await agent._run_phase2_generation(entries, "plan", excerpts, 3, str(project))

    agent._archive_lse_inputs.assert_called_once_with(entries, "plan", excerpts, 3, str(project))


def _archive(agent, project, start: int, *titles: str, excerpts: dict | None = None) -> None:
    entries = [(start + i, title, "d") for i, title in enumerate(titles)]
    agent._archive_lse_inputs(entries, "plan", excerpts or {}, start, str(project))


def _index_rows(project: Path) -> list[list[str]]:
    lines = (_synthesis(project) / "INDEX.md").read_text(encoding="utf-8").splitlines()
    assert lines[0] == (
        "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
    )
    assert lines[1] == "|---|---|---|---|---|---|"
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


def test_12_a_later_plan_appends_to_the_index(agent, project):
    _archive(agent, project, 4, "Alpha", "Beta")
    _archive(agent, project, 6, "Gamma")

    assert [row[1] for row in _index_rows(project)] == ["Alpha", "Beta", "Gamma"]


def test_13_a_replanned_milestone_replaces_its_row(agent, project):
    _archive(agent, project, 4, "Alpha", "Beta")
    _archive(agent, project, 5, "Beta again")

    assert [row[:2] for row in _index_rows(project)] == [["4", "Alpha"], ["5", "Beta again"]]


def test_14_index_rows_sort_as_numbers(agent, project):
    _archive(agent, project, 10, "Ten")
    _archive(agent, project, 9, "Nine")

    assert [row[0] for row in _index_rows(project)] == ["9", "10"]


def test_15_the_model_cell_is_the_bound_model(persona_dir, factory, project):
    with patch.object(engineering, "get_default_gemini_model", return_value="gemini-test"):
        agent = LSEAgent()

    _archive(agent, project, 1, "A")

    assert _index_rows(project)[0][2] == "gemini-test"


def test_16_both_counts_are_grouped(agent, project):
    agent._render_milestone_prompt = MagicMock(return_value=("s", "h" * 1234))

    _archive(agent, project, 1, "A", excerpts={0: "e" * 1500})

    assert _index_rows(project)[0][3:5] == ["1,234", "1,500"]


def test_17_the_sections_cell(agent, project):
    excerpts = {
        0: "### 5.3 A\n\n### 5.3b B\n",
        1: "## 1 A\n### 1.1 B\n## 1 C\n## 1 D\n",
        2: "## 2 A\n```\n## 9 fenced\n```\n",
    }

    _archive(agent, project, 1, "A", "B", "C", "D", excerpts=excerpts)

    assert [row[5] for row in _index_rows(project)] == ["5.3, 5.3b", "1, 1.1", "2", EM]


async def test_18_one_response_is_one_milestone(agent, tmp_path, project):
    _rig(agent, plan=THREE_PLAN, real=("_finalize_plan",))
    bodies: dict[int, str] = {}

    async def generate(prompt, number):
        bodies[number] = f"### Milestone {number}: T {EM} x\n\n### Milestone 99: decoy\n"
        return bodies[number]

    agent._generate_with_retry = AsyncMock(side_effect=generate)

    await agent.execute(_run_state(tmp_path))

    assert agent._generate_with_retry.await_count == 3
    for number, body in bodies.items():
        assert _milestone(project, number).read_bytes() == body.encode("utf-8")


async def test_19_files_and_headings_are_numbered_by_position(agent, project):
    async def compose(number, *args, **kwargs):
        return (number + 14, _body(number + 14))

    agent._generate_milestone = AsyncMock(side_effect=compose)

    await agent._run_phase2_generation(
        [(20, "A", "a"), (21, "B", "b")], "plan", {}, 6, str(project)
    )

    for number in (6, 7):
        first_line = _milestone(project, number).read_text(encoding="utf-8").splitlines()[0]
        assert first_line == f"### Milestone {number}: T"


@pytest.mark.parametrize(
    "title, expected",
    [
        ("M1 - Timing", "Timing"),
        (f"M1 {EN} Timing", "Timing"),
        (f"M1 {EM} Timing", "Timing"),
        ("M1: Timing", "Timing"),
        ("Report (M6)", "Report"),
    ],
)
def test_20_local_labels_leave_the_title_only(agent, project, title, expected):
    tail = "\n\nM1 - body (M6)\n\n### Milestone 3: M3 - later (M3)\n"

    path = agent._write_milestone(10, f"### Milestone 3: {title}{tail}", str(project))

    assert path == _milestone(project, 10)
    assert path.read_text(encoding="utf-8") == f"### Milestone 10: {expected}{tail}"


@pytest.mark.parametrize(
    "title", ["M2M Bridge", "M2-Bridge", "M2", "(M6)", "M1 - ", "Retry M2 - later"]
)
def test_21_titles_that_are_not_labels_are_kept(agent, project, title):
    path = agent._write_milestone(10, f"### Milestone 3: {title}\nbody\n", str(project))

    assert path.read_text(encoding="utf-8") == f"### Milestone 10: {title}\nbody\n"


def test_22_a_blank_title_reverts(monkeypatch):
    loose = re.compile(r"^[ \t]*M\d+(?:[ \t]+" f"[-{EN}{EM}]" r"|:)[ \t]+")
    monkeypatch.setattr(engineering, "_LOCAL_LABEL_LEAD_RE", loose)
    content = "### Milestone 10: M1 - \nbody\n"

    assert engineering._strip_local_label(content) == content


def test_23_no_heading_warns_with_the_number(agent, project, sweep_log):
    content = "## Milestone 3: M1 - x\nbody\n"

    path = agent._write_milestone(4, content, str(project))

    assert path.read_text(encoding="utf-8") == content
    assert _records(sweep_log, logging.WARNING) == [
        "No '### Milestone' heading found to normalize in milestone 4"
    ]


def _composer_failing_second(agent: LSEAgent, outcome) -> None:
    """The composer raises or returns `outcome` for the second milestone."""

    async def compose(number, *args, **kwargs):
        if number == 2:
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return (number, _body(number))

    agent._generate_milestone = AsyncMock(side_effect=compose)


def _window_files(project: Path) -> list[str]:
    return sorted(path.name for path in (project / ".ai" / "milestones").glob("*.md"))


async def test_24_a_cancelled_generation_is_a_failure(agent, tmp_path, project):
    _rig(agent)
    _composer_failing_second(agent, asyncio.CancelledError())

    with pytest.raises(RuntimeError) as error:
        await agent.execute(_run_state(tmp_path))

    assert str(error.value).endswith("Missing milestones: [2]. Errors: ['CancelledError: ']")
    assert _window_files(project) == []
    assert (_synthesis(project) / "MILESTONE_1.prompt.md").is_file()
    assert (_synthesis(project) / "MILESTONE_2.prompt.md").is_file()


@pytest.mark.parametrize("shape", ["bad", (1,), (1, "x", "y")])
async def test_25_a_result_of_the_wrong_shape_fails_the_run(agent, tmp_path, shape):
    _rig(agent)
    _composer_failing_second(agent, shape)

    with pytest.raises(RuntimeError) as error:
        await agent.execute(_run_state(tmp_path))

    assert str(error.value).endswith(f"Errors: {[f'invalid result shape: {shape!r}']}")


async def test_26_a_failed_generation_writes_nothing(agent, tmp_path):
    _rig(agent)
    _composer_failing_second(agent, ValueError("x"))
    agent._write_milestone = MagicMock()

    with pytest.raises(RuntimeError, match="Incomplete milestone generation"):
        await agent.execute(_run_state(tmp_path))

    agent._write_milestone.assert_not_called()


def _failing_write(name: str, failure: type[BaseException]):
    real_write = Path.write_text

    def write(path, *args, **kwargs):
        if path.name == name:
            raise failure("write failed")
        return real_write(path, *args, **kwargs)

    return patch.object(Path, "write_text", autospec=True, side_effect=write)


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
async def test_27_a_failed_write_removes_the_window_only(agent, tmp_path, project, failure):
    _window(project, "keep")
    _rig(agent, plan=THREE_PLAN, real=("_finalize_plan",))

    with _failing_write("MILESTONE_3.md", failure):
        with pytest.raises(failure):
            await agent.execute(_run_state(tmp_path))

    for number in (2, 3, 4):
        assert not _milestone(project, number).exists()
    assert _milestone(project, 1).read_text(encoding="utf-8") == "keep"


async def test_28_a_failed_unlink_neither_stops_cleanup_nor_replaces_the_error(
    agent, tmp_path, project, sweep_log
):
    _rig(agent, plan=THREE_PLAN)
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.name == "MILESTONE_1.md":
            raise OSError("unlink failed")
        return real_unlink(path, *args, **kwargs)

    with _failing_write("MILESTONE_3.md", KeyboardInterrupt):
        with patch.object(Path, "unlink", autospec=True, side_effect=unlink):
            with pytest.raises(KeyboardInterrupt):
                await agent.execute(_run_state(tmp_path))

    assert not _milestone(project, 2).exists()
    assert _records(sweep_log, logging.WARNING) == []


def test_29_a_missing_file_removes_the_window(agent, project):
    first, second = _window(project, "one", "two")

    with pytest.raises(RuntimeError) as error:
        agent._check_phase2_results([], [(2,), (3,)], 2, str(project))

    assert str(error.value) == "Missing expected milestone files: {3}"
    assert not second.exists()
    assert first.exists()


def test_30_near_miss_names_are_not_milestones(agent, project):
    directory = project / ".ai" / "milestones"
    directory.mkdir(parents=True)
    for name in (
        "MILESTONE_3_old.md",
        "MILESTONE_3x.md",
        "MILESTONE_3.md.bak",
        "MILESTONE_PLAN_SD_03a_Planning_Engine.md",
    ):
        (directory / name).write_text("x", encoding="utf-8")

    with pytest.raises(RuntimeError) as error:
        agent._check_phase2_results([], [(3,)], 3, str(project))

    assert str(error.value) == "Missing expected milestone files: {3}"


def _scoped_golden(covers: str, preface: str = "") -> str:
    return (
        f"{preface}**Global sections:** {SIGN}{covers}\n\n"
        f"1. **M1 - A**: a (Covers Contract {SIGN}{covers})\n"
    )


def _numbered_contract(*sections: str) -> str:
    return "".join(
        f"{'#' * (section.count('.') + 2)} {section} Title\nTEXT-{section};\n"
        for section in sections
    )


async def _coverage_run(agent, tmp_path, caplog, contract, golden) -> list[str]:
    caplog.set_level(logging.DEBUG, logger=engineering.__name__)
    _rig(agent, plan=golden, contract=contract, golden=golden, real=SCOPING)
    await agent.execute(_run_state(tmp_path))
    return [
        message
        for message in _records(caplog, logging.WARNING)
        if message.startswith(COVERAGE_PREFIX)
    ]


async def test_31_coverage_closes_over_ancestors_and_descendants(agent, tmp_path, caplog):
    contract = _numbered_contract("4", "4.1", "4.1.1", "4.2")

    warnings = await _coverage_run(agent, tmp_path, caplog, contract, _scoped_golden("4.1"))

    assert warnings == [_dark_warning("['4.2']")]


async def test_32_an_empty_scope_map_warns_nothing(agent, tmp_path, caplog):
    contract = _numbered_contract("1", "2")

    assert await _coverage_run(agent, tmp_path, caplog, contract, "1. **M1 - A**: a\n") == []


async def test_33_full_coverage_warns_nothing(agent, tmp_path, caplog):
    contract = _numbered_contract("1", "1.1")

    assert await _coverage_run(agent, tmp_path, caplog, contract, _scoped_golden("1")) == []


async def test_34_a_repeated_dark_id_is_named_once(agent, tmp_path, caplog):
    contract = _numbered_contract("1", "2", "2")

    warnings = await _coverage_run(agent, tmp_path, caplog, contract, _scoped_golden("1"))

    assert warnings == [_dark_warning("['2']")]


GATE_SECTIONS = ("1", "4", "4.1", "4.1.1", "4.2")


async def test_35_a_gate_section_is_not_dark(agent, tmp_path, caplog):
    golden = _scoped_golden("1", preface=f"**Gate sections:** {SIGN}4.1\n")
    contract = _numbered_contract(*GATE_SECTIONS)

    warnings = await _coverage_run(agent, tmp_path, caplog, contract, golden)

    assert warnings == [_dark_warning("['4', '4.2']")]


@pytest.mark.parametrize(
    "gate_text",
    [
        "**Gate sections:**\n4 and 4.1 are described below\n",
        f"```\n**Gate sections:** {SIGN}4\n```\n",
        f"**Gate sections:** `{SIGN}4`\n",
    ],
    ids=["next-line", "fenced", "backticks"],
)
async def test_36_a_gate_line_that_names_no_gate(agent, tmp_path, caplog, gate_text):
    golden = _scoped_golden("1", preface=gate_text)
    contract = _numbered_contract(*GATE_SECTIONS)

    warnings = await _coverage_run(agent, tmp_path, caplog, contract, golden)

    assert warnings == [_dark_warning("['4', '4.1', '4.1.1', '4.2']")]


async def test_37_a_gate_is_not_added_to_a_slice(agent, tmp_path, caplog):
    golden = _scoped_golden("7.1", preface=f"**Gate sections:** {SIGN}7.2\n")
    contract = _numbered_contract("7", "7.1", "7.2", "7.2.1")
    received = _recording_composer(agent)

    warnings = await _coverage_run(agent, tmp_path, caplog, contract, golden)

    assert warnings == []
    assert "TEXT-7.1;" in received[1]
    assert "TEXT-7.2;" not in received[1] and "TEXT-7.2.1;" not in received[1]


async def test_38_a_gate_range_is_expanded(agent, tmp_path, caplog):
    golden = _scoped_golden("1", preface=f"**Gate sections:** {SIGN}7.1{EN}7.3\n")
    contract = _numbered_contract("1", "7", "7.1", "7.2", "7.3", "7.4")

    warnings = await _coverage_run(agent, tmp_path, caplog, contract, golden)

    assert warnings == [_dark_warning("['7', '7.4']")]


async def test_39_a_cut_regex_literal_in_the_contract(agent, tmp_path, sweep_log):
    literal = f're.compile(r"{PRODUCES} x"'
    _rig(agent, contract=f"## 1 A\n{literal})\n", real=("_warn_strip_casualties",))

    await agent.execute(_run_state(tmp_path))

    assert _records(sweep_log, logging.WARNING) == [LITERAL_WARNING + literal]


async def test_40_an_unsliced_section_is_still_swept(agent, tmp_path, sweep_log):
    line = f"Write {TICK}{PRODUCES} a.py here{TICK} now."
    contract = f"## 1 A\nfine\n## 2 B\n{line}\n"
    golden = _scoped_golden("1")
    _rig(
        agent,
        plan=golden,
        contract=contract,
        golden=golden,
        real=(*SCOPING, "_warn_strip_casualties"),
    )

    await agent.execute(_run_state(tmp_path))

    assert _records(sweep_log, logging.WARNING).count(SPAN_WARNING + line) == 1


@pytest.mark.parametrize(
    "line, prefix",
    [
        (
            "- The module contains no stubs.",
            "Milestone 1 prescribes an absence without the inspection-only marker (a test may "
            "assert a later method is absent): ",
        ),
        (
            "- Assert the call raises NotImplementedError.",
            "Milestone 1 pins a placeholder body to NotImplementedError (the milestone that "
            "fills it in will break the test): ",
        ),
        (
            "- Verify no environment reads for routing.",
            "Milestone 1 verifies a scoped absence (test it behaviourally; a source grep breaks "
            "when a later milestone uses the name for another purpose): ",
        ),
    ],
    ids=["absence", "placeholder", "scoped"],
)
async def test_41_each_absence_scan_warns(agent, tmp_path, sweep_log, line, prefix):
    _rig(agent, plan="1. **M1 - A**: a\n", line=line, real=("_warn_absence_prescriptions",))

    await agent.execute(_run_state(tmp_path))

    assert _records(sweep_log, logging.WARNING) == [prefix + line]


async def test_42_a_dropped_negation_warns(agent, tmp_path, sweep_log):
    golden = "1. **M1 - A**: NOT the earliest of the three.\n"
    _rig(
        agent,
        plan=golden,
        golden=golden,
        line="It runs to the earliest of: a.",
        real=("_append_carries", "_warn_negated_phrases"),
    )

    await agent.execute(_run_state(tmp_path))

    assert _records(sweep_log, logging.WARNING) == [
        "Milestone 1 states un-negated a phrase its directive text states only after NOT, "
        "NEVER or (not (check the line keeps the directive's polarity): line 3: the earliest of"
    ]


async def test_43_a_contradicted_signature_warns(agent, tmp_path, sweep_log):
    golden = "1. **M1 - A**: a\n"
    contract = f"## 1 A\n{TICK}def run_it(x) -> int{TICK}\n"
    _rig(
        agent,
        plan=golden,
        contract=contract,
        golden=golden,
        line=f"Write {TICK}def run_it(x) -> str{TICK}.",
        real=("_append_carries", "_warn_contradicted_signatures"),
    )
    agent._warn_contradicted_signatures = MagicMock(wraps=agent._warn_contradicted_signatures)

    await agent.execute(_run_state(tmp_path))

    assert agent._warn_contradicted_signatures.call_args.args[3] == contract
    assert _records(sweep_log, logging.WARNING) == [
        "Milestone 1 gives run_it a return type the directive text never states for it "
        "(it states int): line 3: -> str"
    ]


async def test_44_the_steps_after_generation_run_in_order(agent, tmp_path, sweep_log):
    names = (
        "_append_carries",
        "_warn_absence_prescriptions",
        "_warn_negated_phrases",
        "_warn_contradicted_signatures",
    )
    _rig(agent, real=names)
    order: list[str] = []
    logged_early: list[bool] = []

    def spy(name, real):
        def call_through(*args):
            order.append(name)
            logged_early.append(any(m.startswith("LSE wrote") for m in sweep_log.messages))
            return real(*args)

        return call_through

    for name in names:
        setattr(agent, name, spy(name, getattr(agent, name)))

    await agent.execute(_run_state(tmp_path))

    assert order == list(names)
    assert logged_early == [False] * 4
    assert any(m.startswith("LSE wrote") for m in sweep_log.messages)


async def test_45_the_success_line(agent, tmp_path, sweep_log):
    _rig(agent)

    await agent.execute(_run_state(tmp_path))

    assert "LSE wrote 2 milestone file(s) starting at MILESTONE_1.md." in _records(
        sweep_log, logging.INFO
    )


@pytest.mark.parametrize("failure", ["gather", "missing-file", "append"])
async def test_46_a_failed_run_logs_no_success_line(agent, tmp_path, sweep_log, failure):
    _rig(agent)
    if failure == "gather":
        agent._generate_with_retry = AsyncMock(side_effect=RuntimeError("no"))
    elif failure == "missing-file":
        agent._write_milestone = MagicMock()
    else:
        agent._append_carries.side_effect = RuntimeError("no")

    with pytest.raises(RuntimeError):
        await agent.execute(_run_state(tmp_path))

    assert not any(m.startswith("LSE wrote") for m in sweep_log.messages)


def _carried_section(text: str) -> str:
    return f"\n{HEADING}\n\n{PREAMBLE}\n\n{text}\n"


async def test_47_each_file_gets_its_bullet(agent, tmp_path, project):
    existing = _window(project, "1", "2", "3", "4", "5")
    golden = (
        "1. **M1 - A**: *Must-carry (amendment #12):* keep the order. "
        f"{TICK}{PRODUCES} a.py{TICK}\n"
        "2. **M2 - B**: second bullet.\n"
    )
    _rig(agent, plan=golden, golden=golden, real=CARRYING)

    await agent.execute(_run_state(tmp_path))

    assert _milestone(project, 6).read_text(encoding="utf-8") == _body(6) + _carried_section(
        "1. **M1 - A**: *Must-carry:* keep the order."
    )
    assert _milestone(project, 7).read_text(encoding="utf-8").endswith(
        _carried_section("2. **M2 - B**: second bullet.")
    )
    assert existing[4].read_text(encoding="utf-8") == "5"


async def test_48_no_golden_appends_nothing(agent, tmp_path, project):
    _rig(agent, real=CARRYING)

    await agent.execute(_run_state(tmp_path))

    assert _milestone(project, 1).read_text(encoding="utf-8") == _body(1)


async def test_49_an_unresolvable_carry_fails_before_any_call(agent, tmp_path, project):
    golden = f"1. **M1 - A**: a\n*Carry:* {SIGN}9 1\n"
    _rig(agent, plan=golden, golden=golden, contract="## 1 A\nx\n", real=CARRYING)

    with pytest.raises(RuntimeError, match="unresolvable reference"):
        await agent.execute(_run_state(tmp_path))

    agent._generate_with_retry.assert_not_called()
    assert not (project / ".ai" / "milestones").exists()


async def test_50_carried_text_is_not_swept_for_absences(agent, tmp_path, project, sweep_log):
    golden = "1. **M1 - A**: a\nThe module contains no stubs.\n"
    _rig(agent, plan=golden, golden=golden, real=(*CARRYING, "_warn_absence_prescriptions"))

    await agent.execute(_run_state(tmp_path))

    assert _records(sweep_log, logging.WARNING) == []
    assert "The module contains no stubs." in _milestone(project, 1).read_text(encoding="utf-8")


async def test_51_the_archived_prompt_has_no_carried_section(agent, tmp_path, project):
    golden = "1. **M1 - A**: a\n"
    _rig(agent, plan=golden, golden=golden, real=CARRYING)

    await agent.execute(_run_state(tmp_path))

    prompt = (_synthesis(project) / "MILESTONE_1.prompt.md").read_text(encoding="utf-8")
    assert HEADING not in prompt
    assert HEADING in _milestone(project, 1).read_text(encoding="utf-8")


async def test_52_the_append_line(agent, tmp_path, sweep_log):
    golden = "1. **M1 - A**: a\n2. **M2 - B**: b\n3. **M3 - C**: c\n"
    _rig(agent, plan=golden, golden=golden, real=CARRYING)

    await agent.execute(_run_state(tmp_path))

    assert (
        "Appended the directive's own text to 3 milestone file(s) under "
        "'## Carried from the directive'."
    ) in _records(sweep_log, logging.INFO)


async def test_53_the_record_holds_warnings_and_above(agent, tmp_path, project, caplog):
    caplog.set_level(logging.INFO, logger=engineering.__name__)
    _rig(agent)
    agent._warn_strip_casualties.side_effect = _logging(
        (logging.INFO, "quiet"),
        (logging.WARNING, "first %s", "one"),
        (logging.ERROR, "second\nline"),
    )

    await agent.execute(_run_state(tmp_path))

    assert _warnings_text(project) == (
        "## SD_01_X.md\n\n- first one\n- second\n  line\n\n2 warning(s).\n\n"
    )
    assert {"quiet", "first one", "second\nline"} <= set(caplog.messages)


async def test_54_a_warning_is_written_before_the_run_ends(agent, tmp_path, project):
    _rig(agent)
    agent._warn_strip_casualties.side_effect = _logging((logging.WARNING, "early"))
    seen: list[str] = []

    async def compose(number, *args, **kwargs):
        seen.append(_warnings_text(project))
        return (number, _body(number))

    agent._generate_milestone = AsyncMock(side_effect=compose)

    await agent.execute(_run_state(tmp_path))

    assert seen[0] == "## SD_01_X.md\n\n- early\n"


async def test_55_a_clean_run_record(agent, tmp_path, project):
    _rig(agent)

    await agent.execute(_run_state(tmp_path))

    assert _warnings_text(project) == "## SD_01_X.md\n\n0 warning(s).\n\n"


@pytest.mark.parametrize(
    "step, warning, failure, closing",
    [
        (7, "w", RuntimeError(), "- w\n\nStopped by RuntimeError after 1 warning(s).\n\n"),
        (7, None, asyncio.CancelledError(), "Stopped by CancelledError after 0 warning(s).\n\n"),
        (3, None, RuntimeError(), "Stopped by RuntimeError after 0 warning(s).\n\n"),
    ],
    ids=["after-a-warning", "cancelled", "sidecars"],
)
async def test_56_a_stopped_run_record(
    agent, tmp_path, project, step, warning, failure, closing
):
    _rig(agent)
    if warning:
        agent._warn_strip_casualties.side_effect = _logging((logging.WARNING, warning))
    stopped = agent._finalize_plan if step == 7 else agent._derive_stage65_sidecars
    stopped.side_effect = failure

    with pytest.raises(type(failure)) as error:
        await agent.execute(_run_state(tmp_path))

    assert error.value is failure
    assert _warnings_text(project) == "## SD_01_X.md\n\n" + closing


async def test_57_a_second_run_appends_its_section(agent, tmp_path, project):
    _rig(agent)

    await agent.execute(_run_state(tmp_path))
    await agent.execute(_run_state(tmp_path, "SD_02_Y.md"))

    assert _warnings_text(project) == (
        "## SD_01_X.md\n\n0 warning(s).\n\n## SD_02_Y.md\n\n0 warning(s).\n\n"
    )


@pytest.mark.parametrize("fails", [False, True])
async def test_58_the_filter_is_removed_after_the_run(agent, tmp_path, project, fails):
    _rig(agent)
    if fails:
        agent._finalize_plan.side_effect = RuntimeError("stop")
        with pytest.raises(RuntimeError):
            await agent.execute(_run_state(tmp_path))
    else:
        await agent.execute(_run_state(tmp_path))
    before = _warnings_text(project)

    engineering.logger.warning("after the run")

    assert _warnings_text(project) == before
    assert not any(
        isinstance(item, engineering._WarningsRecord) for item in engineering.logger.filters
    )


async def test_59_an_unwritable_record_changes_nothing(agent, tmp_path, project, caplog):
    (_synthesis(project) / "WARNINGS.md").mkdir(parents=True)
    _rig(agent)
    agent._warn_strip_casualties.side_effect = _logging((logging.WARNING, "still heard"))

    result = await agent.execute(_run_state(tmp_path))

    assert len(result["milestones_content"]) == 2
    assert "still heard" in caplog.messages


def test_60_an_unrenderable_message_is_written_raw(project):
    record = engineering._WarningsRecord(str(project), "SD_01_X.md")
    entry = logging.LogRecord("x", logging.WARNING, __file__, 1, "x %d", ("not a number",), None)

    assert record.filter(entry) is True
    assert _warnings_text(project) == "## SD_01_X.md\n\n- x %d\n"


@pytest.mark.parametrize("refusal", ["directive_path", "directive"])
async def test_61_a_run_refused_at_step_1_creates_nothing(agent, tmp_path, project, refusal):
    state = _run_state(tmp_path)
    if refusal == "directive":
        state["directive"] = ""
    else:
        state["metadata"] = {}

    with pytest.raises(ValueError if refusal == "directive" else KeyError):
        await agent.execute(state)

    assert not (project / ".ai").exists()


def test_62_every_write_creates_the_directory(project):
    record = engineering._WarningsRecord(str(project), "SD_01_X.md")
    shutil.rmtree(_synthesis(project))

    record.close(None)

    assert _warnings_text(project) == "0 warning(s).\n\n"


async def test_63_offset_golden_carries_each_bullet_to_its_file(agent, tmp_path, project):
    _window(project, "old\n", start=5)
    _rig(agent, plan=OFFSET_GOLDEN, golden=OFFSET_GOLDEN, real=CARRYING)
    _recording_composer(agent)

    await agent.execute(_run_state(tmp_path))

    for number, own, other in (
        (6, "alpha-bullet", "beta-bullet"),
        (7, "beta-bullet", "alpha-bullet"),
    ):
        carried = _milestone(project, number).read_text(encoding="utf-8").split(HEADING)[1]
        assert own in carried and other not in carried


def test_64_a_heading_without_a_colon_loses_its_title(agent, project):
    path = agent._write_milestone(7, "### Milestone 3 - Title\nbody\n", str(project))

    assert path.read_text(encoding="utf-8") == "### Milestone 7:\nbody\n"


async def test_65_the_gather_failure_message(agent, tmp_path):
    _rig(agent, plan=THREE_PLAN, start=6)

    async def compose(number, *args, **kwargs):
        if number == 7:
            raise ValueError("x")
        return (number, _body(number))

    agent._generate_milestone = AsyncMock(side_effect=compose)

    with pytest.raises(RuntimeError) as error:
        await agent.execute(_run_state(tmp_path))

    assert str(error.value) == (
        "Incomplete milestone generation: 2/3 succeeded. Missing milestones: [7]. "
        "Errors: ['ValueError: x']"
    )
