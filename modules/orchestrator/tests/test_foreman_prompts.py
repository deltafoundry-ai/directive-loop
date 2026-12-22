"""Tests for the Foreman's Phase 1 and Phase 2 prompt builders."""
import re
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman

_SPEC = Path("/work/project/.ai/milestones/MILESTONE_7.md")
_HEADERS = ["# Directive Content", "# Supplementary Context", "# Output Instructions"]
_PHASE_SENTENCE_RE = re.compile(r"This invocation is Phase (\d+)")


def _phase1(path: Path | str = _SPEC) -> str:
    return foreman._build_phase1_prompt(7, path)


def _phase2(
    stdout: str = "phase one output",
    duration: float = 12.0,
    path: Path | str = _SPEC,
) -> str:
    return foreman._build_phase2_prompt(7, path, stdout, duration)


def _h1_lines(prompt: str) -> list:
    return [line for line in prompt.splitlines() if line.startswith("# ")]


def _fenced_block(prompt: str) -> str:
    """Return the fenced block, from its opening to its closing bare fence."""
    start = prompt.index("\n```\n") + 1
    end = prompt.rindex("\n```\n") + len("\n```\n")
    return prompt[start:end]


def _assert_no_execution_environment(prompt: str) -> None:
    for word in ("container", "Docker", "docker"):
        assert word not in prompt


def test_prompt_constants():
    assert foreman._PHASE1_CONTEXT_TAIL_CHARS == 4000
    assert foreman._PHASE1_PERF_FLAG_THRESHOLD == 300.0


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        assert _h1_lines(_phase1()) == _HEADERS

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        prompt = _phase1()
        assert "coding-agent persona" in prompt
        assert "Two-Phase" in prompt
        assert "Phase 1: The 'Implement' Command" in prompt
        assert "your persona's Retrospective Format section" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Three-Phase" not in prompt

    def test_no_living_architecture_or_grounding_clause(self):
        prompt = _phase1()
        assert "LIVING_ARCHITECTURE" not in prompt
        assert "Ground yourself" not in prompt

    def test_no_execution_environment_named(self):
        _assert_no_execution_environment(_phase1())

    def test_phase1_required_clauses(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        relative = Path("MILESTONE_7.md")
        relative.write_text("SPEC-BODY-SENTINEL", encoding="utf-8")

        prompt = _phase1(str(relative))

        assert "Milestone 7" in prompt
        assert f"\n{tmp_path.resolve() / relative}\n" in prompt
        assert (
            "Read that file FIRST. It is the authoritative bounding box for this "
            "work, and its content is deliberately NOT reproduced here."
        ) in prompt
        assert "SPEC-BODY-SENTINEL" not in prompt
        assert (
            "Write and run tests that verify your work, running them the way your "
            "coding-agent persona says to run tests."
        ) in prompt
        assert (
            "Stop without committing: the engine writes this milestone's commit "
            "itself."
        ) in prompt
        assert "Phase 2 will be dispatched as a separate invocation." in prompt

    def test_phase1_exact_phase_sentence(self):
        assert "This invocation is Phase 1" in _phase1()


class TestPhase2Prompt:
    def test_three_h1_sections_in_order(self):
        assert _h1_lines(_phase2()) == _HEADERS

    def test_clause_c_two_phase_protocol_reference(self):
        prompt = _phase2()
        assert "coding-agent persona" in prompt
        assert "Two-Phase" in prompt
        assert "Phase 2 (Finalize)" in prompt
        assert "CLAUDE.md" not in prompt

    def test_names_the_milestone_spec_path(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        prompt = _phase2(path="MILESTONE_7.md")

        directive = prompt.split("# Supplementary Context")[0]
        assert "Milestone 7" in directive
        assert (
            "The milestone specification is the file at:\n"
            f"{tmp_path.resolve() / 'MILESTONE_7.md'}\n"
        ) in directive

    def test_where_the_work_is_clauses(self):
        prompt = _phase2()
        assert "Phase 1 was a separate invocation." in prompt
        assert "Its work is uncommitted in the working tree." in prompt
        assert "Inspect it with `git status` and `git diff`." in prompt
        assert "HEAD is the previous milestone." in prompt

    def test_phase1_tail_is_bounded(self):
        kept = "<start>" + "k" * 3988 + "<end>"
        assert len(kept) == 4000

        prompt = _phase2(stdout="DROPPED" + kept)

        assert _fenced_block(prompt) == f"```\n{kept}\n```\n"
        assert "DROPPED" not in prompt

    def test_states_the_duration_with_one_decimal(self):
        assert "Phase 1 completed in 12.3s." in _phase2(duration=12.34)

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        output = _phase2().split("# Output Instructions")[1]
        assert (
            "Add a new entry to the top of `.ai/RETROSPECTIVE.md`, directly below "
            "the `# Retrospective Log` title, using your persona's Retrospective "
            "Format section."
        ) in output
        assert "Phase 1 Execution Analysis" in output
        assert "Challenges" not in output

    def test_names_the_operator_review_sentinel(self):
        prompt = _phase2()
        assert "operator review triggers" in prompt
        assert "\nOPERATOR REVIEW REQUESTED: <one line>\n" in prompt

    def test_no_commit_instruction(self):
        decoy = "I ran git commit -m 'feat: MILESTONE_9'"

        prompt = _phase2(stdout=decoy)

        block = _fenced_block(prompt)
        assert block == f"```\n{decoy}\n```\n"
        own_text = prompt.replace(block, "")
        assert "git commit" not in own_text
        assert "feat: MILESTONE_" not in own_text
        assert "do NOT commit and do not stage anything" in own_text

    def test_no_execution_environment_named(self):
        _assert_no_execution_environment(_phase2())
        _assert_no_execution_environment(_phase2(duration=301.0))

    def test_phase2_exact_phase_sentence(self):
        prompt = _phase2(stdout="This invocation is Phase 1")

        assert _PHASE_SENTENCE_RE.search(prompt).group(1) == "2"
        assert prompt.index("This invocation is Phase 2") < prompt.index("\n```\n")

    def test_perf_flag_note(self):
        note = (
            "NOTE: Phase 1 took 300.1s (over the 300s mark). In 'Phase 1 Execution "
            "Analysis', say where the time went. If an earlier entry of this "
            "retrospective already records the same cause, cite that milestone and "
            "say only whether this one differs; do not repeat its suggestions. A "
            "long Phase 1 is expected as the suite grows and is not by itself a "
            "fault."
        )

        prompt = _phase2(duration=300.1)

        assert prompt.splitlines()[-1] == note
        assert prompt.endswith(f"\n\n{note}\n")
        assert prompt.index("# Output Instructions") < prompt.index(note)

    @pytest.mark.parametrize("duration", [300.0, 12.0])
    def test_perf_flag_note_absent_at_and_below_threshold(self, duration):
        assert "NOTE: Phase 1 took" not in _phase2(duration=duration)
