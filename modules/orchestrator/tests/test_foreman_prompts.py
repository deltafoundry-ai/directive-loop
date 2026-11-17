"""Unit tests for the Foreman phase prompt builders (M25, contract §4.8.9)."""

import re
from pathlib import Path

from app.orchestrator.foreman import (
    _PHASE1_CONTEXT_TAIL_CHARS,
    _PHASE1_PERF_FLAG_THRESHOLD,
    _build_phase1_prompt,
    _build_phase2_prompt,
)

H1_SECTIONS = ("# Directive Content", "# Supplementary Context", "# Output Instructions")
SPEC = Path("/tmp/some/project/.ai/milestones/MILESTONE_7.md")


def _assert_h1_order(prompt: str) -> None:
    positions = [prompt.index(h) for h in H1_SECTIONS]
    assert positions == sorted(positions)
    for h in H1_SECTIONS:
        assert prompt.count("\n" + h + "\n") + prompt.startswith(h + "\n") == 1


def _strip_fence(prompt: str) -> str:
    return re.sub(r"```\n.*?\n```\n", "", prompt, flags=re.DOTALL)


class TestConstants:
    def test_values(self):
        assert _PHASE1_CONTEXT_TAIL_CHARS == 4000
        assert _PHASE1_PERF_FLAG_THRESHOLD == 300.0


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        _assert_h1_order(_build_phase1_prompt(7, SPEC))

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        prompt = _build_phase1_prompt(7, SPEC)
        assert "coding-agent persona" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Phase 1: The 'Implement' Command" in prompt

    def test_no_living_architecture_or_grounding_clause(self):
        prompt = _build_phase1_prompt(7, SPEC)
        assert "LIVING_ARCHITECTURE" not in prompt
        assert "Ground yourself" not in prompt

    def test_two_phase_not_three_phase(self):
        prompt = _build_phase1_prompt(7, SPEC)
        assert "Two-Phase" in prompt
        assert "Three-Phase" not in prompt

    def test_phase1_required_clauses(self):
        prompt = _build_phase1_prompt(7, SPEC)
        assert "Milestone 7" in prompt
        directive = prompt.split("# Supplementary Context")[0]
        assert str(SPEC) in directive
        assert "Read that file FIRST" in directive
        assert "authoritative bounding box" in directive
        assert "NOT reproduced here" in directive
        assert "running them the way your coding-agent persona says to run tests" in prompt
        assert "Stop without committing: the engine writes this milestone's commit itself." in prompt
        assert "Phase 2 is dispatched as a separate invocation" in prompt

    def test_spec_content_not_inlined(self, tmp_path):
        spec = tmp_path / "MILESTONE_7.md"
        spec.write_text("UNIQUE-SPEC-BODY-MARKER", encoding="utf-8")
        prompt = _build_phase1_prompt(7, spec)
        assert str(spec) in prompt
        assert "UNIQUE-SPEC-BODY-MARKER" not in prompt

    def test_relative_path_made_absolute(self):
        prompt = _build_phase1_prompt(7, "rel/MILESTONE_7.md")
        assert str(Path("rel/MILESTONE_7.md").absolute()) in prompt

    def test_environment_neutrality(self):
        prompt = _build_phase1_prompt(7, SPEC)
        for word in ("container", "Docker", "docker"):
            assert word not in prompt

    def test_phase1_phase_sentence(self):
        assert "This invocation is Phase 1" in _build_phase1_prompt(7, SPEC)


class TestPhase2Prompt:
    def _build(self, stdout="done", duration=12.0, number=7):
        return _build_phase2_prompt(number, SPEC, stdout, duration)

    def test_three_h1_sections_in_order(self):
        _assert_h1_order(self._build())

    def test_clause_c_two_phase_protocol_reference(self):
        prompt = self._build()
        assert "coding-agent persona" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Two-Phase" in prompt
        assert "Milestone 7" in prompt

    def test_names_the_milestone_spec_path(self):
        prompt = self._build()
        directive = prompt.split("# Supplementary Context")[0]
        assert f"The milestone specification is the file at:\n{SPEC}\n" in directive

    def test_names_the_operator_review_sentinel(self):
        assert "OPERATOR REVIEW REQUESTED: <one line>" in self._build()

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        prompt = self._build()
        out = prompt.split("# Output Instructions")[1]
        assert "top of `.ai/RETROSPECTIVE.md`" in out
        assert "directly below the `# Retrospective Log`" in out
        assert "Retrospective Format section of your coding-agent persona" in out
        assert "Phase 1 Execution Analysis" in out
        assert "Challenges" not in prompt

    def test_uncommitted_work_and_git_status_diff(self):
        prompt = _strip_fence(self._build())
        assert "separate invocation" in prompt
        assert "uncommitted" in prompt
        assert "working tree" in prompt
        assert "`git status`" in prompt
        assert "`git diff`" in prompt
        assert "HEAD is the previous milestone" in prompt

    def test_no_commit_instruction(self):
        prompt = self._build(stdout="all clean")
        assert "do NOT commit" in prompt
        assert "git commit" not in prompt
        assert "feat: MILESTONE_" not in prompt

        decoy = "ran git commit -m 'feat: MILESTONE_9 - x'"
        decoy_prompt = self._build(stdout=decoy)
        assert f"```\n{decoy}\n```" in decoy_prompt
        stripped = decoy_prompt.replace(f"```\n{decoy}\n```", "")
        assert "git commit" not in stripped
        assert "feat: MILESTONE_" not in stripped

    def test_phase1_tail_is_bounded(self):
        stdout = "A" * 1000 + "B" * 4000
        prompt = self._build(stdout=stdout)
        assert f"```\n{'B' * 4000}\n```" in prompt
        assert "A" not in prompt.split("```")[1]
        assert "A" * 10 not in prompt

    def test_short_tail_kept_whole_and_duration_formatted(self):
        prompt = self._build(stdout="short out", duration=12.04)
        assert "```\nshort out\n```" in prompt
        assert "12.0s" in prompt

    def test_environment_neutrality(self):
        for prompt in (self._build(), self._build(duration=999.0)):
            for word in ("container", "Docker", "docker"):
                assert word not in prompt

    def test_phase2_phase_sentence(self):
        prompt = self._build(stdout="This invocation is Phase 1 (Implement) of ...")
        match = re.search(r"This invocation is Phase (\d+)", prompt)
        assert match is not None
        assert match.group(1) == "2"

    def test_literal_phase2_finalize(self):
        assert "Phase 2 (Finalize)" in self._build()

    def test_perf_flag_threshold(self):
        note = (
            "NOTE: Phase 1 took 300.1s (exceeds 300s threshold). Reflect on this in "
            "the retrospective's 'Phase 1 Execution Analysis' section."
        )
        over = self._build(duration=300.1)
        assert over.rstrip("\n").splitlines()[-1] == note
        assert over.index("# Output Instructions") < over.index(note)
        for d in (300.0, 12.0):
            assert "NOTE: Phase 1 took" not in self._build(duration=d)
