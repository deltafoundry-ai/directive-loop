"""Offline tests of the Foreman's two phase-prompt builders."""

import re
from pathlib import Path

import app.orchestrator.foreman as foreman

# Never created: the builders do no I/O. No word of it names an environment.
_SPEC = Path("/work/build/.ai/milestones/MILESTONE_7.md")
_POINTER = "The milestone specification is the file at:"
_HEADINGS = ["# Directive Content", "# Supplementary Context", "# Output Instructions"]
_PERF_NOTE = (
    "NOTE: Phase 1 took 300.1s (over the 300s mark). In 'Phase 1 Execution "
    "Analysis', say where the time went. If an earlier entry of this retrospective "
    "already records the same cause, cite that milestone and say only whether this "
    "one differs; do not repeat its suggestions. A long Phase 1 is expected as the "
    "suite grows and is not by itself a fault."
)


def _phase1() -> str:
    return foreman._build_phase1_prompt(7, _SPEC)


def _phase2(stdout: str = "all tests passed", duration: float = 12.0) -> str:
    return foreman._build_phase2_prompt(7, _SPEC, stdout, duration)


def _h1_lines(prompt: str) -> list[str]:
    return [line for line in prompt.splitlines() if line.startswith("# ")]


def _symlinked_spec(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Return a relative spec path through a symlink and its absolute form.

    ``absolute()`` keeps the link where ``resolve()`` would follow it.
    """
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "MILESTONE_7.md").write_text(
        "SPEC-BODY-SENTINEL\n", encoding="utf-8"
    )
    (tmp_path / "link").symlink_to(tmp_path / "real")
    monkeypatch.chdir(tmp_path)
    relative = Path("link") / "MILESTONE_7.md"
    return relative, Path.cwd() / relative


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        assert _h1_lines(_phase1()) == _HEADINGS

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        prompt = _phase1()

        assert "coding-agent persona" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Two-Phase" in prompt
        assert "Three-Phase" not in prompt

    def test_no_living_architecture_or_grounding_clause(self):
        prompt = _phase1()

        assert "LIVING_ARCHITECTURE" not in prompt
        assert "Ground yourself" not in prompt

    def test_carries_every_required_clause(self, tmp_path, monkeypatch):
        relative, absolute = _symlinked_spec(tmp_path, monkeypatch)

        prompt = foreman._build_phase1_prompt(7, relative)

        # Milestone number.
        assert "Implement all technical tasks for Milestone 7." in prompt
        # Spec path: read first, authoritative, not inlined.
        assert f"{_POINTER}\n{absolute}\n" in prompt
        assert "Read that file first. It is the authoritative bounding box" in prompt
        assert "SPEC-BODY-SENTINEL" not in prompt
        # Protocol and sub-section.
        assert (
            "Two-Phase Milestone Execution Protocol in your coding-agent persona"
            in prompt
        )
        assert "\"Phase 1: The 'Implement' Command\"" in prompt
        # Tests.
        assert "run tests that verify your work" in prompt
        assert "the way your persona says to run tests" in prompt
        # No commit.
        assert "Stop without committing" in prompt
        assert "the engine writes this milestone's commit itself" in prompt
        # Retrospective.
        assert "your persona's Retrospective Format section" in prompt
        assert "belongs to Phase 2: do not write it now" in prompt
        # Separate invocation.
        assert "obligations under the Two-Phase Protocol and then stop" in prompt
        assert "Phase 2 is dispatched as a separate invocation" in prompt

    def test_carries_the_fixed_phase_sentence(self):
        assert "This invocation is Phase 1" in _phase1()

    def test_names_no_execution_environment(self):
        prompt = _phase1()

        for word in ("container", "Docker", "docker"):
            assert word not in prompt


class TestPhase2Prompt:
    def test_three_h1_sections_in_order(self):
        assert _h1_lines(_phase2()) == _HEADINGS

    def test_names_the_milestone_spec_path(self, tmp_path, monkeypatch):
        relative, absolute = _symlinked_spec(tmp_path, monkeypatch)

        prompt = foreman._build_phase2_prompt(7, relative, "done", 12.0)

        directive = prompt.split("# Supplementary Context")[0]
        assert f"{_POINTER}\n{absolute}\n" in directive
        assert "SPEC-BODY-SENTINEL" not in prompt

    def test_clause_c_two_phase_protocol_reference(self):
        prompt = _phase2()

        assert "coding-agent persona" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Two-Phase Milestone Execution Protocol" in prompt
        assert "Phase 2 (Finalize)" in prompt
        assert "Follow that protocol's Phase 2 sub-section" in prompt

    def test_names_the_operator_review_sentinel(self):
        prompt = _phase2()

        assert "operator-review triggers holds, end your final message" in prompt
        assert "OPERATOR REVIEW REQUESTED: <one line>" in prompt

    def test_no_commit_instruction(self):
        decoy = "I ran git commit -m 'feat: MILESTONE_9 - decoy'"

        prompt = _phase2(stdout=decoy)

        block = f"\n```\n{decoy}\n```\n"
        assert block in prompt
        own_text = prompt.replace(block, "\n")
        assert "do NOT commit and do not stage anything" in own_text
        assert "commit once this invocation returns" in own_text
        assert "git commit" not in own_text
        assert "feat: MILESTONE_" not in own_text

    def test_phase1_tail_is_bounded(self):
        # Numbered chunks, so a tail cut anywhere else differs.
        stdout = "".join(f"{index:05d}|" for index in range(1000))
        assert len(stdout) > foreman._PHASE1_CONTEXT_TAIL_CHARS == 4000

        prompt = _phase2(stdout=stdout, duration=12.34)

        assert f"\n```\n{stdout[-4000:]}\n```\n" in prompt
        assert stdout[-4001:] not in prompt
        assert "Phase 1 completed in 12.3s." in prompt

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        prompt = _phase2()

        assert "Finalize Milestone 7." in prompt
        assert "Add a new entry to the top of `.ai/RETROSPECTIVE.md`" in prompt
        assert "directly below the `# Retrospective Log` title" in prompt
        assert "your persona's Retrospective Format section" in prompt
        assert "in the entry's `Phase 1 Execution Analysis` section" in prompt
        assert "Challenges" not in prompt

    def test_says_where_the_phase_1_work_is(self):
        prompt = _phase2()

        assert "Phase 1 was a separate invocation." in prompt
        assert "Its work is uncommitted in the working tree" in prompt
        assert "`git status`" in prompt
        assert "`git diff`" in prompt
        assert "HEAD is the previous milestone." in prompt

    def test_phase_sentence_comes_before_the_embedded_tail(self):
        prompt = _phase2(stdout="This invocation is Phase 1")

        match = re.search(r"This invocation is Phase (\d+)", prompt)
        assert match is not None
        assert match.group(1) == "2"

    def test_names_no_execution_environment(self):
        prompt = _phase2(duration=300.1)

        for word in ("container", "Docker", "docker"):
            assert word not in prompt

    def test_perf_note_is_the_last_line_above_the_threshold(self):
        prompt = _phase2(duration=300.1)

        assert prompt.endswith(f"\n{_PERF_NOTE}")
        assert prompt.splitlines()[-1] == _PERF_NOTE
        assert prompt.index("# Output Instructions") < prompt.index(_PERF_NOTE)

    def test_no_perf_note_at_the_threshold(self):
        assert foreman._PHASE1_PERF_FLAG_THRESHOLD == 300.0
        assert "NOTE: Phase 1 took" not in _phase2(duration=300.0)

    def test_no_perf_note_below_the_threshold(self):
        assert "NOTE: Phase 1 took" not in _phase2(duration=12.0)
