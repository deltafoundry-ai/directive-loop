"""Unit tests for the Foreman phase prompt builders (M25, §4.8.9)."""
import re
from pathlib import Path

from app.orchestrator.foreman import (
    _PHASE1_CONTEXT_TAIL_CHARS,
    _PHASE1_PERF_FLAG_THRESHOLD,
    _build_phase1_prompt,
    _build_phase2_prompt,
)

H1S = ["# Directive Content", "# Supplementary Context", "# Output Instructions"]

PERF_NOTE = (
    "NOTE: Phase 1 took {d}s (over the 300s mark). In 'Phase 1 Execution Analysis', "
    "say where the time went. If an earlier entry of this retrospective already records "
    "the same cause, cite that milestone and say only whether this one differs; do not "
    "repeat its suggestions. A long Phase 1 is expected as the suite grows and is not "
    "by itself a fault."
)


def _assert_h1_order(prompt: str) -> None:
    positions = [prompt.index("\n" + h + "\n") if i else prompt.index(h) for i, h in enumerate(H1S)]
    assert positions == sorted(positions)
    assert prompt.startswith(H1S[0])
    for h in H1S:
        assert prompt.count(h + "\n") == 1


def _p1(n: int = 7, path: Path = Path("/tmp/spec/MILESTONE_7.md")) -> str:
    return _build_phase1_prompt(n, path)


def _p2(stdout: str = "out", duration: float = 12.0, n: int = 7,
        path: Path = Path("/tmp/spec/MILESTONE_7.md")) -> str:
    return _build_phase2_prompt(n, path, stdout, duration)


def test_constants():
    assert _PHASE1_CONTEXT_TAIL_CHARS == 4000
    assert _PHASE1_PERF_FLAG_THRESHOLD == 300.0


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        _assert_h1_order(_p1())

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        p = _p1()
        assert "coding-agent persona" in p
        assert "CLAUDE.md" not in p
        assert "Phase 1: The 'Implement' Command" in p

    def test_two_phase_literal(self):
        p = _p1()
        assert "Two-Phase" in p
        assert "Three-Phase" not in p

    def test_no_living_architecture_or_grounding_clause(self):
        p = _p1()
        assert "LIVING_ARCHITECTURE" not in p
        assert "Ground yourself" not in p

    def test_spec_path_is_absolute_and_not_inlined(self, tmp_path):
        spec = tmp_path / "MILESTONE_7.md"
        spec.write_text("UNIQUE_SPEC_BODY_MARKER do the thing", encoding="utf-8")
        p = _build_phase1_prompt(7, spec)
        assert str(spec.absolute()) in p
        assert "UNIQUE_SPEC_BODY_MARKER" not in p
        assert "Read that file FIRST" in p
        assert "authoritative bounding box" in p

    def test_relative_path_made_absolute(self):
        p = _build_phase1_prompt(3, Path("rel/MILESTONE_3.md"))
        assert str(Path("rel/MILESTONE_3.md").absolute()) in p
        assert Path(re.search(r"file at:\n(.+)\n", p).group(1)).is_absolute()

    def test_names_milestone_number(self):
        assert "Milestone 7" in _p1(7)
        assert "Milestone 12" in _p1(12)

    def test_clause_coverage_phase1(self):
        p = _p1(7)
        clauses = [
            "Milestone 7",
            "/tmp/spec/MILESTONE_7.md",
            "FIRST",
            "authoritative bounding box",
            "coding-agent persona",
            "Two-Phase",
            "write\nand run tests",
            "the way your\ncoding-agent persona says to run tests",
            "Stop without committing:",
            "the engine writes this milestone's commit itself",
            "separate invocation",
        ]
        for clause in clauses:
            assert clause in p, clause
        assert "Phase 2 is\ndispatched as a separate invocation" in p

    def test_no_execution_environment_in_phase1(self):
        p = _p1()
        for word in ("container", "Docker", "docker"):
            assert word not in p

    def test_phase1_fixed_sentence(self):
        assert "This invocation is Phase 1" in _p1()

    def test_no_commit_semantics_prescribed(self):
        p = _p1()
        assert "git commit" not in p
        assert "feat: MILESTONE_" not in p


class TestPhase2Prompt:
    def test_three_h1_sections_in_order(self):
        _assert_h1_order(_p2())

    def test_names_the_milestone_spec_path(self, tmp_path):
        spec = tmp_path / "MILESTONE_7.md"
        p = _p2(path=spec)
        directive = p.split("# Supplementary Context")[0]
        assert directive.startswith("# Directive Content")
        assert f"The milestone specification is the file at:\n{spec.absolute()}" in directive
        assert "Milestone 7" in directive

    def test_clause_c_two_phase_protocol_reference(self):
        p = _p2()
        assert "coding-agent persona" in p
        assert "CLAUDE.md" not in p
        assert "Two-Phase" in p
        assert "Three-Phase" not in p

    def test_names_phase_2_finalize_literal(self):
        assert "Phase 2 (Finalize)" in _p2()

    def test_phase2_fixed_sentence(self):
        p = _p2(stdout="blah This invocation is Phase 1 (Implement) blah")
        assert "This invocation is Phase 2" in p
        assert re.search(r"This invocation is Phase (\d+)", p).group(1) == "2"
        assert p.index("This invocation is Phase 2") < p.index("```")

    def test_uncommitted_work_and_git_status_diff(self):
        p = _p2()
        assert "Phase 1 was a separate invocation" in p
        assert "uncommitted" in p
        assert "`git status`" in p
        assert "`git diff`" in p
        assert "HEAD is the\nprevious milestone" in p

    def test_names_the_operator_review_sentinel(self):
        assert "OPERATOR REVIEW REQUESTED: <one line>" in _p2()

    def test_names_phase1_execution_analysis(self):
        p = _p2()
        assert "`Phase 1 Execution Analysis`" in p.split("# Output Instructions")[1]
        assert "'Phase 1 Execution Analysis'" in _p2(duration=300.1)
        assert "Challenges" not in p

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        p = _p2()
        out = p.split("# Output Instructions")[1]
        assert "`.ai/RETROSPECTIVE.md`" in out
        assert "top of" in out
        assert "directly below\nthe `# Retrospective Log` title" in out
        assert "Retrospective Format section" in out

    def test_phase1_tail_is_bounded(self):
        stdout = "a" * 1000 + "b" * 4000
        p = _p2(stdout=stdout, duration=12.34)
        assert "```\n" + "b" * 4000 + "\n```" in p
        assert "a" * 5 not in p
        assert "b" * 4001 not in p
        assert "Phase 1 completed in 12.3s" in p
        assert p.count("```") == 2

    def test_short_tail_kept_whole(self):
        p = _p2(stdout="short output")
        assert "```\nshort output\n```" in p

    def test_no_commit_instruction(self):
        decoy = "ran git commit -m 'feat: MILESTONE_9 x'"
        p = _p2(stdout=decoy)
        assert "```\n" + decoy + "\n```" in p
        without = p.replace(decoy, "")
        assert "git commit" not in without
        assert "feat: MILESTONE_" not in without
        assert "do NOT commit" in without

    def test_no_execution_environment_in_phase2(self):
        p = _p2()
        for word in ("container", "Docker", "docker"):
            assert word not in p

    def test_perf_note_threshold_behavior(self):
        over = _p2(duration=300.1)
        assert over.endswith(PERF_NOTE.format(d="300.1"))
        assert over.splitlines()[-1] == PERF_NOTE.format(d="300.1")
        assert over.index("NOTE: Phase 1 took") > over.index("# Output Instructions")
        assert "NOTE: Phase 1 took" not in over.split("# Output Instructions")[0]
        for d in (300.0, 12.0):
            assert "NOTE: Phase 1 took" not in _p2(duration=d)

    def test_perf_note_absent_text_otherwise_identical(self):
        assert _p2(duration=300.1).startswith(_p2(duration=300.0).replace("300.0s", "300.1s"))
