import re
from pathlib import Path

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _PHASE1_CONTEXT_TAIL_CHARS,
    _PHASE1_PERF_FLAG_THRESHOLD,
    _build_phase1_prompt,
    _build_phase2_prompt,
)

H1S = ["# Directive Content", "# Supplementary Context", "# Output Instructions"]
PERF_NOTE_TMPL = (
    "NOTE: Phase 1 took {d}s (over the 300s mark). In 'Phase 1 Execution Analysis', say where "
    "the time went. If an earlier entry of this retrospective already records the same cause, "
    "cite that milestone and say only whether this one differs; do not repeat its suggestions. "
    "A long Phase 1 is expected as the suite grows and is not by itself a fault."
)
FENCE_RE = re.compile(r"```\n.*?\n```\n", re.DOTALL)


def _p1(n: int = 7, path: str = "/tmp/x/.ai/milestones/MILESTONE_7.md") -> str:
    return _build_phase1_prompt(n, Path(path))


def _p2(stdout: str = "out", duration: float = 12.0, n: int = 7) -> str:
    return _build_phase2_prompt(n, Path("/tmp/x/.ai/milestones/MILESTONE_7.md"), stdout, duration)


def _h1_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.startswith("# ")]


def test_constants():
    assert _PHASE1_CONTEXT_TAIL_CHARS == 4000
    assert _PHASE1_PERF_FLAG_THRESHOLD == 300.0
    assert foreman._tail("abcdef", 3) == "def"


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        prompt = _p1()
        assert _h1_lines(prompt) == H1S
        idx = [prompt.index(h) for h in H1S]
        assert idx == sorted(idx)

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        prompt = _p1()
        assert "Two-Phase" in prompt
        assert "coding-agent persona" in prompt
        assert "Three-Phase" not in prompt
        assert "CLAUDE.md" not in prompt
        assert "Phase 1: The 'Implement' Command" in prompt

    def test_no_living_architecture_or_grounding_clause(self):
        prompt = _p1()
        assert "LIVING_ARCHITECTURE" not in prompt
        assert "Ground yourself" not in prompt

    def test_required_clauses(self):
        prompt = _p1(7)
        assert "Milestone 7" in prompt
        directive = prompt.split("# Supplementary Context")[0]
        spec = Path("/tmp/x/.ai/milestones/MILESTONE_7.md").absolute()
        assert str(spec) in directive
        assert "Read that file FIRST" in directive
        assert "authoritative bounding box" in directive
        assert "NOT reproduced" in directive
        assert "write and run tests" in prompt.lower()
        assert "the way your coding-agent persona says to run them" in prompt
        assert "Stop without committing" in prompt
        assert "the engine writes this milestone's commit itself" in prompt
        assert "your persona's Retrospective Format section" in prompt
        assert "belongs to Phase 2" in prompt
        assert "do not write it now" in prompt
        assert "Phase 2 is a separate invocation" in prompt
        assert "git commit" not in prompt

    def test_relative_path_is_made_absolute(self):
        prompt = _build_phase1_prompt(3, Path("rel/MILESTONE_3.md"))
        assert str(Path("rel/MILESTONE_3.md").absolute()) in prompt

    def test_fixed_phase_sentence(self):
        assert "This invocation is Phase 1" in _p1()

    def test_no_container_or_docker_mentions(self):
        prompt = _p1()
        for word in ("container", "Docker", "docker"):
            assert word not in prompt


class TestPhase2Prompt:
    def test_three_h1_sections_in_order(self):
        prompt = _p2()
        assert _h1_lines(FENCE_RE.sub("", prompt)) == H1S
        idx = [prompt.index(h) for h in H1S]
        assert idx == sorted(idx)

    def test_clause_c_two_phase_protocol_reference(self):
        prompt = _p2()
        assert "Two-Phase" in prompt
        assert "Phase 2 (Finalize)" in prompt
        assert "coding-agent persona" in prompt
        assert "Phase 1 Execution Analysis" in prompt
        assert "Challenges" not in prompt
        assert "CLAUDE.md" not in prompt
        assert "RETROSPECTIVE.md" in prompt
        assert "Milestone 7" in prompt
        assert "your persona's Retrospective Format section" in prompt

    def test_names_the_milestone_spec_path(self):
        prompt = _p2()
        spec = Path("/tmp/x/.ai/milestones/MILESTONE_7.md").absolute()
        assert f"The milestone specification is the file at:\n{spec}\n" in prompt
        assert prompt.index(str(spec)) < prompt.index("# Supplementary Context")

    def test_names_the_operator_review_sentinel(self):
        assert "OPERATOR REVIEW REQUESTED: <one line>" in _p2()

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        prompt = _p2()
        assert "separate invocation" in prompt
        assert "uncommitted" in prompt
        assert "`git status`" in prompt
        assert "`git diff`" in prompt
        assert "HEAD is the previous milestone" in prompt
        assert "top of `.ai/RETROSPECTIVE.md`" in prompt
        assert "directly below the `# Retrospective Log` title" in prompt
        assert "Phase 1 completed in 12.0s." in prompt

    def test_each_reconstruction_sentence_is_load_bearing(self):
        prompt = _p2()
        for sentence in (
            "Phase 1 was a separate invocation",
            "Its work is uncommitted in the working tree",
            "inspect it with `git status` and `git diff`",
            "HEAD is the previous milestone",
        ):
            assert sentence in prompt

    def test_no_commit_instruction(self):
        decoy = "ran git commit -m 'feat: MILESTONE_9 - x'"
        prompt = _p2(stdout=decoy)
        assert "do NOT commit" in prompt
        match = FENCE_RE.search(prompt)
        assert match is not None
        assert decoy in match.group(0)
        stripped = FENCE_RE.sub("", prompt)
        assert "git commit" not in stripped
        assert "feat: MILESTONE_" not in stripped

    def test_phase1_tail_is_bounded(self):
        stdout = "H" * 500 + "".join(chr(ord("a") + i % 26) for i in range(5000))
        prompt = _p2(stdout=stdout)
        match = FENCE_RE.search(prompt)
        assert match is not None
        block = match.group(0)
        assert block == f"```\n{stdout[-4000:]}\n```\n"
        assert stdout[-4001:] not in block
        assert "H" not in block

    def test_fixed_phase_sentence_order(self):
        prompt = _p2(stdout="earlier: This invocation is Phase 1 (Implement)")
        assert "This invocation is Phase 2" in prompt
        first = re.search(r"This invocation is Phase (\d+)", prompt)
        assert first is not None and first.group(1) == "2"
        assert prompt.index("This invocation is Phase 2") < prompt.index("```")

    def test_perf_flag_threshold_and_wording(self):
        slow = _p2(duration=300.1)
        assert slow.endswith(PERF_NOTE_TMPL.format(d="300.1"))
        assert slow.splitlines()[-1] == PERF_NOTE_TMPL.format(d="300.1")
        assert "300.1s" in slow and "over the 300s mark" in slow
        for d in (300.0, 12.0):
            assert "NOTE: Phase 1 took" not in _p2(duration=d)

    def test_no_container_or_docker_mentions(self):
        for prompt in (_p2(), _p2(duration=400.0)):
            for word in ("container", "Docker", "docker"):
                assert word not in prompt
