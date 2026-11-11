"""Unit tests for the Foreman phase prompt builders (M25). Pure functions: no I/O, no network."""

from pathlib import Path

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import _build_phase1_prompt, _build_phase2_prompt

_H1S = ["# Directive Content", "# Supplementary Context", "# Output Instructions"]
_SPEC = Path("/tmp/proj/.ai/milestones/MILESTONE_7.md")
_PERF_NOTE = (
    "NOTE: Phase 1 took 300.1s (exceeds 300s threshold). Reflect on this in the "
    "retrospective's 'Phase 1 Execution Analysis' section."
)


def _assert_h1s_in_order(prompt: str) -> None:
    lines = prompt.splitlines()
    for h in _H1S:
        assert lines.count(h) == 1, h
    positions = [lines.index(h) for h in _H1S]
    assert positions == sorted(positions)


def _p2(stdout: str = "done", duration: float = 12.0, number: int = 7) -> str:
    return _build_phase2_prompt(number, _SPEC, stdout, duration)


def test_constants():
    assert foreman._PHASE1_CONTEXT_TAIL_CHARS == 4000
    assert foreman._PHASE1_PERF_FLAG_THRESHOLD == 300.0


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        _assert_h1s_in_order(_build_phase1_prompt(7, _SPEC))

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        prompt = _build_phase1_prompt(7, _SPEC)
        assert "coding-agent persona" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Phase 1: The 'Implement' Command" in prompt

    def test_no_living_architecture_or_grounding_clause(self):
        prompt = _build_phase1_prompt(7, _SPEC)
        assert "LIVING_ARCHITECTURE" not in prompt
        assert "Ground yourself" not in prompt

    def test_two_phase_literal(self):
        prompt = _build_phase1_prompt(7, _SPEC)
        assert "Two-Phase" in prompt
        assert "Three-Phase" not in prompt

    def test_phase1_required_clauses(self):
        prompt = _build_phase1_prompt(7, _SPEC)
        flat = " ".join(prompt.split())
        # spec absolute path
        assert str(_SPEC.absolute()) in prompt
        # read first, authoritative bounding box, not inlined
        assert "Read that file first" in flat
        assert "authoritative bounding box" in flat
        assert "deliberately NOT reproduced here" in flat
        # tests written and run the way the persona says
        assert "write and run tests" in flat
        assert "running them the way your coding-agent persona says to run tests" in flat
        # stop without committing; engine writes the commit
        assert "Stop without committing" in flat
        assert "the engine writes this milestone's commit itself" in flat
        # phase 2 is a separate invocation
        assert "Phase 2 is dispatched as a separate invocation" in flat
        # milestone number
        assert "Milestone 7" in prompt

    def test_relative_path_is_made_absolute(self):
        prompt = _build_phase1_prompt(7, Path("rel/MILESTONE_7.md"))
        assert str(Path("rel/MILESTONE_7.md").absolute()) in prompt

    def test_no_execution_environment_named(self):
        prompt = _build_phase1_prompt(7, _SPEC)
        for word in ("container", "Docker", "docker"):
            assert word not in prompt


class TestPhase2Prompt:
    def test_three_h1_sections_in_order(self):
        _assert_h1s_in_order(_p2())

    def test_clause_c_two_phase_protocol_reference(self):
        prompt = _p2()
        assert "coding-agent persona" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Two-Phase" in prompt

    def test_names_the_milestone_spec_path(self):
        prompt = _p2()
        assert f"The milestone specification is the file at:\n{_SPEC.absolute()}\n" in prompt

    def test_names_the_operator_review_sentinel(self):
        assert "OPERATOR REVIEW REQUESTED: <one line>" in _p2()

    def test_no_commit_instruction(self):
        tail = "ran: git commit -m 'feat: MILESTONE_9 - x'"
        prompt = _p2(stdout=tail)
        assert "do NOT commit" in prompt
        assert f"```\n{tail}\n```" in prompt
        outside = prompt.replace(f"```\n{tail}\n```", "")
        assert "git commit" not in outside
        assert "feat: MILESTONE_" not in outside
        assert "git commit" in prompt  # the decoy survived inside the fence

    def test_phase1_tail_is_bounded(self):
        stdout = "A" * 5000 + "B" * 4000
        prompt = _p2(stdout=stdout)
        assert f"```\n{'B' * 4000}\n```" in prompt
        assert prompt.split("```")[1] == "\n" + "B" * 4000 + "\n"
        assert prompt.count("B" * 4000) == 1
        assert "B" * 4001 not in prompt

    def test_phase1_tail_short_output_kept_whole_with_duration(self):
        prompt = _p2(stdout="short output", duration=12.34)
        assert "```\nshort output\n```" in prompt
        assert "12.3s" in prompt

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        flat = " ".join(_p2().split())
        assert "Add a new entry to the top of `.ai/RETROSPECTIVE.md`" in flat
        assert "directly below the `# Retrospective Log` title" in flat
        assert "your persona's Retrospective Format section" in flat
        assert "Phase 1 Execution Analysis" in flat
        assert "Challenges" not in flat

    def test_phase2_clauses_work_location(self):
        flat = " ".join(_p2().split())
        assert "Phase 1 was a separate invocation" in flat
        assert "Its work is uncommitted in the working tree" in flat
        assert "`git status` and `git diff`" in flat
        assert "HEAD is the previous milestone" in flat

    def test_literal_phase2_finalize(self):
        assert "Phase 2 (Finalize)" in _p2()

    def test_milestone_number(self):
        assert "Milestone 7" in _p2(number=7)

    def test_perf_flag_placement_and_threshold(self):
        over = _p2(duration=300.1)
        assert _PERF_NOTE in over
        assert over.endswith(_PERF_NOTE + "\n")
        assert over.rindex(_PERF_NOTE) > over.index("# Output Instructions")
        assert over.splitlines()[-1] == _PERF_NOTE
        for duration in (300.0, 12.0):
            under = _p2(duration=duration)
            assert "NOTE: Phase 1 took" not in under
            assert "exceeds 300s threshold" not in under

    def test_no_execution_environment_named(self):
        for prompt in (_p2(), _p2(duration=400.0)):
            for word in ("container", "Docker", "docker"):
                assert word not in prompt
