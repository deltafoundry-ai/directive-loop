"""Unit tests for the Foreman phase prompt builders (M25)."""
import re
from pathlib import Path

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _PHASE1_CONTEXT_TAIL_CHARS,
    _PHASE1_PERF_FLAG_THRESHOLD,
    _build_phase1_prompt,
    _build_phase2_prompt,
)

H1_SECTIONS = ("# Directive Content", "# Supplementary Context", "# Output Instructions")
SPEC = Path("/some/build/.ai/milestones/MILESTONE_7.md")

PERF_NOTE_TEMPLATE = (
    "NOTE: Phase 1 took {d}s (over the 300s mark). In 'Phase 1 Execution Analysis', say where "
    "the time went. If an earlier entry of this retrospective already records the same cause, "
    "cite that milestone and say only whether this one differs; do not repeat its suggestions. "
    "A long Phase 1 is expected as the suite grows and is not by itself a fault."
)


def _p1(number: int = 7) -> str:
    return _build_phase1_prompt(number, SPEC)


def _p2(stdout: str = "done", duration: float = 12.0, number: int = 7) -> str:
    return _build_phase2_prompt(number, SPEC, stdout, duration)


def _assert_h1_order(prompt: str) -> None:
    positions = [prompt.index(h) for h in H1_SECTIONS]
    assert positions == sorted(positions)
    assert len(set(positions)) == 3
    h1_lines = [line for line in prompt.splitlines() if re.match(r"# \S", line)]
    assert h1_lines == list(H1_SECTIONS)


class TestConstants:
    def test_constants(self):
        assert _PHASE1_CONTEXT_TAIL_CHARS == 4000
        assert _PHASE1_PERF_FLAG_THRESHOLD == 300.0

    def test_tail_is_not_redefined(self):
        assert foreman._tail("abcdef", 3) == "def"


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        _assert_h1_order(_p1())

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        prompt = _p1()
        assert "coding-agent persona" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Phase 1: The 'Implement' Command" in prompt

    def test_no_living_architecture_or_grounding_clause(self):
        prompt = _p1()
        assert "LIVING_ARCHITECTURE" not in prompt
        assert "Ground yourself" not in prompt

    def test_two_phase_not_three_phase(self):
        prompt = _p1()
        assert "Two-Phase" in prompt
        assert "Three-Phase" not in prompt

    def test_phase1_required_clauses(self):
        prompt = _p1(7)
        flat = " ".join(prompt.split())
        # milestone number
        assert "Milestone 7" in prompt
        # spec absolute path, read first, authoritative, not inlined
        assert f"The milestone specification is the file at:\n{SPEC.absolute()}" in prompt
        assert "Read that file first" in flat
        assert "authoritative bounding box" in flat
        assert "deliberately NOT reproduced" in flat
        # tests written and run the way the persona says
        assert "write and run tests" in flat
        assert "running them the way your persona says to run tests" in flat
        # stop without committing; engine writes the commit
        assert "Stop without committing" in flat
        assert "the engine writes this milestone's commit itself" in flat
        # retrospective belongs to Phase 2
        assert "your persona's Retrospective Format section" in flat
        assert "belongs to Phase 2" in flat
        assert "do not write it now" in flat
        # Phase 2 is a separate invocation
        assert "Phase 2 is dispatched as a separate invocation" in flat

    def test_spec_content_is_not_inlined(self, tmp_path):
        spec = tmp_path / "MILESTONE_7.md"
        spec.write_text("UNIQUE-SPEC-BODY-MARKER", encoding="utf-8")
        assert "UNIQUE-SPEC-BODY-MARKER" not in _build_phase1_prompt(7, spec)

    def test_relative_path_is_made_absolute(self):
        prompt = _build_phase1_prompt(3, Path("rel/MILESTONE_3.md"))
        assert str(Path("rel/MILESTONE_3.md").absolute()) in prompt

    def test_no_execution_environment_named(self):
        prompt = _p1()
        for word in ("container", "Docker", "docker"):
            assert word not in prompt

    def test_phase1_sentence(self):
        assert "This invocation is Phase 1" in _p1()


class TestPhase2Prompt:
    def test_three_h1_sections_in_order(self):
        _assert_h1_order(_p2())

    def test_names_the_milestone_spec_path(self):
        prompt = _p2()
        assert f"The milestone specification is the file at:\n{SPEC.absolute()}" in prompt
        assert "Milestone 7" in prompt

    def test_clause_c_two_phase_protocol_reference(self):
        prompt = _p2()
        assert "coding-agent persona" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Phase 2 (Finalize)" in prompt
        assert "Two-Phase" in prompt
        assert "Three-Phase" not in prompt

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        flat = " ".join(_p2().split())
        assert ".ai/RETROSPECTIVE.md" in flat
        assert "directly below the `# Retrospective Log` title" in flat
        assert "Retrospective Format section" in flat
        assert "Phase 1 Execution Analysis" in flat
        assert "Challenges" not in flat

    def test_names_the_operator_review_sentinel(self):
        assert "OPERATOR REVIEW REQUESTED: <one line>" in _p2()

    def test_no_commit_instruction(self):
        decoy = "ran git commit -m 'feat: MILESTONE_9' ok"
        prompt = _p2(stdout=decoy)
        fence = re.search(r"```\n(.*?)\n```", prompt, re.DOTALL)
        assert fence is not None
        assert fence.group(1) == decoy
        outside = prompt.replace(fence.group(0), "")
        assert "git commit" not in outside
        assert "feat: MILESTONE_" not in outside
        assert "do NOT commit" in prompt

    def test_phase1_tail_is_bounded(self):
        stdout = "A" * 1000 + "B" * 4000
        prompt = _p2(stdout=stdout)
        fence = re.search(r"```\n(.*?)\n```", prompt, re.DOTALL)
        assert fence is not None
        assert fence.group(1) == "B" * 4000
        assert len(fence.group(1)) == 4000
        assert "A" * 5 not in prompt

    def test_where_the_work_is_clauses(self):
        flat = " ".join(_p2().split())
        assert "Phase 1 was a separate invocation" in flat
        assert "uncommitted in the working tree" in flat
        assert "`git status` and `git diff`" in flat
        assert "HEAD is the previous milestone" in flat

    def test_duration_is_formatted_to_one_decimal(self):
        assert "Phase 1 completed in 12.3s." in _p2(duration=12.34)

    def test_phase2_sentence_precedes_tail(self):
        prompt = _p2(stdout="This invocation is Phase 1 stuff")
        matches = re.findall(r"This invocation is Phase (\d+)", prompt)
        assert matches[0] == "2"
        assert matches == ["2", "1"]

    def test_no_execution_environment_named(self):
        prompt = _p2()
        for word in ("container", "Docker", "docker"):
            assert word not in prompt

    def test_perf_flag_note(self):
        over = _p2(duration=300.1)
        assert over.endswith(PERF_NOTE_TEMPLATE.format(d="300.1"))
        assert over.splitlines()[-1] == PERF_NOTE_TEMPLATE.format(d="300.1")
        assert not over.endswith("\n")
        for d in (300.0, 12.0):
            assert "NOTE: Phase 1 took" not in _p2(duration=d)
