"""Tests for the Foreman's pure phase-prompt builders (contract §4.8.9) in
``app.orchestrator.foreman``: ``_build_phase1_prompt``, ``_build_phase2_prompt`` and their
constants ``_PHASE1_CONTEXT_TAIL_CHARS`` / ``_PHASE1_PERF_FLAG_THRESHOLD``.
"""
import re
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _PHASE1_CONTEXT_TAIL_CHARS,
    _PHASE1_PERF_FLAG_THRESHOLD,
    _build_phase1_prompt,
    _build_phase2_prompt,
)

H1_SECTIONS = ("# Directive Content", "# Supplementary Context", "# Output Instructions")
ENV_WORDS = ("container", "Docker", "docker")
PHASE_SENTENCE_RE = re.compile(r"This invocation is Phase (\d+)")
PERF_NOTE_TEMPLATE = (
    "NOTE: Phase 1 took {d:.1f}s (over the 300s mark). In 'Phase 1 Execution Analysis', say "
    "where the time went. If an earlier entry of this retrospective already records the same "
    "cause, cite that milestone and say only whether this one differs; do not repeat its "
    "suggestions. A long Phase 1 is expected as the suite grows and is not by itself a fault."
)


def _h1_lines(prompt: str) -> list[str]:
    return [line for line in prompt.splitlines() if re.match(r"^# \S", line)]


def _fenced_block(prompt: str) -> re.Match:
    match = re.search(r"^```\n(.*?)\n```$", prompt, re.MULTILINE | re.DOTALL)
    assert match is not None, "no bare triple-backtick fenced block in the prompt"
    return match


def _strip_fenced(prompt: str) -> str:
    match = _fenced_block(prompt)
    return prompt[: match.start()] + prompt[match.end():]


@pytest.fixture
def spec_file(tmp_path: Path) -> Path:
    path = tmp_path / ".ai" / "milestones" / "MILESTONE_7.md"
    path.parent.mkdir(parents=True)
    path.write_text("### Milestone 7: Secret Body\n\nUNIQUE_SPEC_BODY_MARKER\n", encoding="utf-8")
    return path


def test_constants_values() -> None:
    assert _PHASE1_CONTEXT_TAIL_CHARS == 4000
    assert _PHASE1_PERF_FLAG_THRESHOLD == 300.0
    assert isinstance(_PHASE1_PERF_FLAG_THRESHOLD, float)


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, spec_file)
        assert _h1_lines(prompt) == list(H1_SECTIONS)

    def test_no_living_architecture_or_grounding_clause(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, spec_file)
        assert "LIVING_ARCHITECTURE" not in prompt
        assert "Ground yourself" not in prompt

    def test_references_the_two_phase_protocol_phase_1_subsection(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, spec_file)
        assert "coding-agent persona" in prompt
        assert "Two-Phase" in prompt
        assert "\"Phase 1: The 'Implement' Command\"" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Three-Phase" not in prompt

    def test_clause_milestone_number(self, spec_file: Path) -> None:
        assert "Milestone 7" in _build_phase1_prompt(7, spec_file)
        assert "Milestone 12" in _build_phase1_prompt(12, spec_file)

    def test_clause_spec_absolute_path_read_first_not_inlined(
        self, spec_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        prompt = _build_phase1_prompt(7, Path(".ai/milestones/MILESTONE_7.md"))
        assert str(spec_file.absolute()) in prompt
        assert "Read that file FIRST" in prompt
        assert "authoritative bounding box" in prompt
        assert "deliberately NOT reproduced" in prompt
        assert "UNIQUE_SPEC_BODY_MARKER" not in prompt

    def test_clause_accepts_str_path(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, str(spec_file))
        assert str(spec_file.absolute()) in prompt

    def test_clause_tests_run_the_way_the_persona_says(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, spec_file)
        assert "write and run tests" in prompt
        assert "the way your coding-agent persona says to run tests" in prompt

    def test_clause_stop_without_committing(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, spec_file)
        assert "Stop without committing" in prompt
        assert "the engine writes this milestone's commit itself" in prompt
        assert "git commit" not in prompt

    def test_clause_phase2_is_a_separate_invocation(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, spec_file)
        assert "Phase 2 is dispatched as a separate invocation" in prompt

    def test_fixed_phase_sentence(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, spec_file)
        assert "This invocation is Phase 1" in prompt
        assert PHASE_SENTENCE_RE.search(prompt).group(1) == "1"

    def test_names_no_execution_environment(self, spec_file: Path) -> None:
        prompt = _build_phase1_prompt(7, spec_file)
        for word in ENV_WORDS:
            assert word not in prompt


class TestPhase2Prompt:
    def _prompt(self, spec_file: Path, stdout: str = "phase one output", duration: float = 12.0) -> str:
        return _build_phase2_prompt(7, spec_file, stdout, duration)

    def test_three_h1_sections_in_order(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file)
        assert _h1_lines(prompt) == list(H1_SECTIONS)

    def test_clause_c_two_phase_protocol_reference(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file)
        assert "coding-agent persona" in prompt
        assert "Two-Phase" in prompt
        assert "Phase 2 (Finalize)" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Three-Phase" not in prompt

    def test_clause_milestone_number(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file)
        assert "Finalize Milestone 7." in prompt
        assert "Milestone 7" in prompt

    def test_names_the_milestone_spec_path(
        self, spec_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        prompt = _build_phase2_prompt(7, ".ai/milestones/MILESTONE_7.md", "out", 1.0)
        assert f"The milestone specification is the file at:\n{spec_file.absolute()}" in prompt
        assert "UNIQUE_SPEC_BODY_MARKER" not in prompt

    def test_names_the_operator_review_sentinel(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file)
        assert "OPERATOR REVIEW REQUESTED: <one line>" in prompt

    def test_no_commit_instruction(self, spec_file: Path) -> None:
        decoy = "ran tests\ngit commit -m 'feat: MILESTONE_9 - Decoy'\ndone"
        prompt = self._prompt(spec_file, stdout=decoy)
        assert "do NOT commit" in prompt
        assert _fenced_block(prompt).group(1) == decoy
        remainder = _strip_fenced(prompt)
        assert "git commit" not in remainder
        assert "feat: MILESTONE_" not in remainder
        assert "do NOT commit" in remainder

    def test_phase1_tail_is_bounded(self, spec_file: Path) -> None:
        stdout = "HEAD_MARKER" + "a" * 5000 + "0123456789" * 100 + "END"
        prompt = self._prompt(spec_file, stdout=stdout)
        block = _fenced_block(prompt).group(1)
        assert block == stdout[-_PHASE1_CONTEXT_TAIL_CHARS:]
        assert len(block) == 4000
        assert "HEAD_MARKER" not in prompt
        assert "\n```\n" + stdout[-4000:] + "\n```\n" in prompt

    def test_phase1_tail_shorter_than_bound_is_whole(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file, stdout="short output")
        assert _fenced_block(prompt).group(1) == "short output"

    def test_duration_formatted_to_one_decimal(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file, duration=42.345)
        assert "42.3s" in prompt
        assert "42.345" not in prompt

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file)
        # Reconstruction clauses — one assertion per sentence.
        assert "separate invocation" in prompt
        assert "uncommitted in the working tree" in prompt
        assert "`git status`" in prompt
        assert "`git diff`" in prompt
        assert "HEAD is the previous milestone" in prompt
        # Top-entry retrospective clauses.
        assert ".ai/RETROSPECTIVE.md" in prompt
        assert "directly below the `# Retrospective Log` title" in prompt
        assert "your persona's Retrospective Format section" in prompt
        assert "Phase 1 Execution Analysis" in prompt
        assert "Challenges" not in prompt

    def test_fixed_phase_sentence_precedes_the_tail(self, spec_file: Path) -> None:
        stdout = "This invocation is Phase 1 (Implement) of the protocol."
        prompt = self._prompt(spec_file, stdout=stdout)
        assert PHASE_SENTENCE_RE.search(prompt).group(1) == "2"
        assert prompt.index("This invocation is Phase 2") < _fenced_block(prompt).start()

    def test_names_no_execution_environment(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file)
        for word in ENV_WORDS:
            assert word not in prompt

    def test_perf_note_is_the_final_line_above_threshold(self, spec_file: Path) -> None:
        prompt = self._prompt(spec_file, duration=300.1)
        assert prompt.splitlines()[-1] == PERF_NOTE_TEMPLATE.format(d=300.1)
        assert "300.1s (over the 300s mark)" in prompt
        assert prompt.index("NOTE: Phase 1 took") > prompt.index("# Output Instructions")

    @pytest.mark.parametrize("duration", [300.0, 12.0])
    def test_perf_note_absent_at_and_below_threshold(self, spec_file: Path, duration: float) -> None:
        prompt = self._prompt(spec_file, duration=duration)
        assert "NOTE: Phase 1 took" not in prompt
        assert prompt.splitlines()[-1] != PERF_NOTE_TEMPLATE.format(d=duration)

    def test_builder_uses_the_shared_tail_helper(
        self, spec_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = []

        def fake_tail(text, limit):
            calls.append(limit)
            return "SENTINEL_TAIL"

        monkeypatch.setattr(foreman, "_tail", fake_tail)
        prompt = self._prompt(spec_file, stdout="whatever")
        assert calls == [_PHASE1_CONTEXT_TAIL_CHARS]
        assert _fenced_block(prompt).group(1) == "SENTINEL_TAIL"
