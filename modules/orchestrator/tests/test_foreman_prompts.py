"""Tests for the Foreman phase prompt builders (M25)."""

import re
from pathlib import Path

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _PHASE1_CONTEXT_TAIL_CHARS,
    _PHASE1_PERF_FLAG_THRESHOLD,
    _build_phase1_prompt,
    _build_phase2_prompt,
)

H1_ORDER = ["# Directive Content", "# Supplementary Context", "# Output Instructions"]
FENCE_RE = re.compile(r"```\n(.*?)\n```\n", re.DOTALL)
SPEC = "/tmp/proj/.ai/milestones/MILESTONE_7.md"

PERF_NOTE = (
    "NOTE: Phase 1 took {d}s (over the 300s mark). In 'Phase 1 Execution Analysis', "
    "say where the time went. If an earlier entry of this retrospective already "
    "records the same cause, cite that milestone and say only whether this one "
    "differs; do not repeat its suggestions. A long Phase 1 is expected as the "
    "suite grows and is not by itself a fault."
)


def _h1_lines(prompt: str) -> list[str]:
    return [ln for ln in prompt.splitlines() if ln.startswith("# ")]


def _strip_fence(prompt: str) -> str:
    return FENCE_RE.sub("", prompt, count=1)


def _p1() -> str:
    return _build_phase1_prompt(7, SPEC)


def _p2(stdout: str = "did the work", duration: float = 12.0) -> str:
    return _build_phase2_prompt(7, SPEC, stdout, duration)


class TestConstants:
    def test_constants(self):
        assert _PHASE1_CONTEXT_TAIL_CHARS == 4000
        assert _PHASE1_PERF_FLAG_THRESHOLD == 300.0

    def test_run_milestone_seam_untouched(self):
        assert foreman._run_milestone.__name__ == "_run_milestone"


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        assert _h1_lines(_p1()) == H1_ORDER

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        p = _p1()
        assert "coding-agent persona" in p
        assert "CLAUDE.md" not in p
        assert "Two-Phase" in p
        assert "Phase 1: The 'Implement' Command" in p

    def test_no_living_architecture_or_grounding_clause(self):
        p = _p1()
        assert "LIVING_ARCHITECTURE" not in p
        assert "Ground yourself" not in p

    def test_milestone_number(self):
        assert "Milestone 7" in _p1()
        assert "Milestone 12" in _build_phase1_prompt(12, SPEC)

    def test_spec_path_read_first_and_not_inlined(self, tmp_path):
        spec = tmp_path / "MILESTONE_7.md"
        spec.write_text("UNIQUE-SPEC-BODY-MARKER", encoding="utf-8")
        p = _build_phase1_prompt(7, spec)
        assert f"The milestone specification is the file at:\n{spec}" in p
        assert "Read that file FIRST" in p
        assert "authoritative bounding box" in p
        assert "UNIQUE-SPEC-BODY-MARKER" not in p
        # Path under Directive Content
        assert p.index(str(spec)) < p.index("# Supplementary Context")

    def test_relative_path_is_made_absolute(self):
        p = _build_phase1_prompt(7, "rel/MILESTONE_7.md")
        assert str(Path("rel/MILESTONE_7.md").absolute()) in p

    def test_runs_tests_per_persona(self):
        p = _p1()
        assert "write and run tests" in p
        assert "the way your coding-agent persona says to run tests" in p

    def test_stops_without_committing(self):
        p = _p1()
        assert "Stop WITHOUT committing" in p
        assert "the engine writes this milestone's commit itself" in p

    def test_phase2_is_separate_invocation(self):
        assert "Phase 2 is dispatched as a separate invocation" in _p1()

    def test_phase_sentence(self):
        assert "This invocation is Phase 1" in _p1()
        assert (
            "This invocation is Phase 1 (Implement) of the Two-Phase Milestone "
            "Execution Protocol described in your coding-agent persona."
        ) in _p1()

    def test_negations(self):
        p = _p1()
        for banned in (
            "Three-Phase",
            "CLAUDE.md",
            "git commit",
            "feat: MILESTONE_",
            "container",
            "Docker",
            "docker",
        ):
            assert banned not in p, banned


class TestPhase2Prompt:
    def test_three_h1_sections_in_order(self):
        assert _h1_lines(_p2()) == H1_ORDER

    def test_h1_order_with_perf_note(self):
        assert _h1_lines(_p2(duration=301.0)) == H1_ORDER

    def test_clause_c_two_phase_protocol_reference(self):
        p = _p2()
        assert "coding-agent persona" in p
        assert "CLAUDE.md" not in p
        assert "Two-Phase" in p
        assert "Phase 2 (Finalize)" in p

    def test_names_the_milestone_spec_path(self, tmp_path):
        spec = tmp_path / "MILESTONE_7.md"
        p = _build_phase2_prompt(7, spec, "out", 1.0)
        assert f"The milestone specification is the file at:\n{spec}" in p
        assert "Milestone 7" in p

    def test_names_the_operator_review_sentinel(self):
        assert "OPERATOR REVIEW REQUESTED: <one line>" in _p2()

    def test_no_commit_instruction(self):
        decoy = "git commit -m 'feat: MILESTONE_7 - decoy'"
        p = _p2(stdout=decoy)
        assert decoy in p
        own = _strip_fence(p)
        assert decoy not in own
        assert "git commit" not in own
        assert "feat: MILESTONE_" not in own
        assert "do NOT commit" in own
        assert "do not stage anything" in own

    def test_phase1_tail_is_bounded(self):
        stdout = "HEAD-MARK" + ("x" * 5000) + "TAIL-MARK"
        p = _p2(stdout=stdout)
        m = FENCE_RE.search(p)
        assert m is not None
        assert m.group(1) == stdout[-4000:]
        assert len(m.group(1)) == 4000
        assert "HEAD-MARK" not in p
        assert "TAIL-MARK" in p

    def test_short_tail_embedded_whole_with_duration(self):
        p = _p2(stdout="short output", duration=12.345)
        assert "```\nshort output\n```" in p
        assert "12.3s" in p

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        p = _p2()
        assert ".ai/RETROSPECTIVE.md" in p
        assert "top" in p
        assert "directly below the `# Retrospective Log` title" in p
        assert "Retrospective Format section of your persona" in p
        assert "Phase 1 Execution Analysis" in p
        assert "Challenges" not in p

    def test_twin_clauses_one_per_sentence(self):
        p = _p2()
        assert "Phase 1 was a separate invocation" in p
        assert "uncommitted in the working tree" in p
        assert "`git status`" in p and "`git diff`" in p
        assert "HEAD is the previous milestone" in p

    def test_phase_sentence_before_tail_first_match_is_2(self):
        p = _p2(stdout="This invocation is Phase 1 (Implement) ...")
        matches = re.findall(r"This invocation is Phase (\d+)", p)
        assert matches[0] == "2"
        assert p.index("This invocation is Phase 2") < p.index("```\n")

    def test_no_execution_environment_named(self):
        for p in (_p1(), _p2(), _p2(duration=301.0)):
            for banned in ("container", "Docker", "docker"):
                assert banned not in p, banned

    def test_perf_note_final_line_over_threshold(self):
        p = _p2(duration=300.1)
        assert p.splitlines()[-1] == PERF_NOTE.format(d="300.1")
        assert p.index("# Output Instructions") < p.index("NOTE: Phase 1 took")

    def test_perf_note_absent_at_and_below_threshold(self):
        for d in (300.0, 12.0):
            assert "NOTE: Phase 1 took" not in _p2(duration=d)

    def test_perf_note_exact_literal(self):
        p = _p2(duration=300.1)
        assert p.endswith("\n" + PERF_NOTE.format(d="300.1") + "\n")
