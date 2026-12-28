"""Tests of the phase prompt builders in `app.orchestrator.foreman`."""

import re
from pathlib import Path

import pytest

import app.core.config_loader as config_loader
import app.core.tools as tools
import app.orchestrator.foreman as foreman

# Not `tmp_path`: it carries the test's name, which would leak into the prompt.
SPEC = Path("/work/project/.ai/milestones/MILESTONE_7.md")
RELATIVE_SPEC = ".ai/milestones/MILESTONE_7.md"

HEADERS = ["# Directive Content", "# Supplementary Context", "# Output Instructions"]

PERF_NOTE = (
    "NOTE: Phase 1 took 300.1s (over the 300s mark). In 'Phase 1 Execution Analysis', "
    "say where the time went. If an earlier entry of this retrospective already "
    "records the same cause, cite that milestone and say only whether this one "
    "differs; do not repeat its suggestions. A long Phase 1 is expected as the suite "
    "grows and is not by itself a fault."
)


def phase1(number=7, path=SPEC):
    return foreman._build_phase1_prompt(number, path)


def phase2(number=7, path=SPEC, stdout="phase one output", duration=12.0):
    return foreman._build_phase2_prompt(number, path, stdout, duration)


def h1_lines(prompt):
    return [line for line in prompt.splitlines() if line.startswith("# ")]


def section(prompt, header):
    """Return the text under `header`, up to the next of the three headers."""
    body = prompt.split(f"{header}\n", 1)[1]
    for other in HEADERS:
        body = body.split(f"\n{other}\n", 1)[0]
    return body


def flat(text):
    """Join wrapped lines, so a clause is found wherever it breaks."""
    return " ".join(text.split())


class TestPhase1Prompt:
    def test_three_h1_sections_in_order(self):
        prompt = phase1()
        assert prompt.startswith("# Directive Content\n")
        assert h1_lines(prompt) == HEADERS

    def test_references_the_two_phase_protocol_phase_1_subsection(self):
        prompt = phase1()
        assert "coding-agent persona" in prompt
        assert "your coding-agent persona" in prompt
        assert "Two-Phase" in prompt
        assert "\"Phase 1: The 'Implement' Command\" sub-section" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Three-Phase" not in prompt

    def test_no_living_architecture_or_grounding_clause(self):
        prompt = phase1()
        assert "LIVING_ARCHITECTURE" not in prompt
        assert "Ground yourself" not in prompt

    def test_carries_every_required_clause(self):
        prompt = phase1()
        text = flat(prompt)
        assert "Milestone 7" in prompt
        assert (
            f"The milestone specification is the file at:\n{SPEC}\n"
            in section(prompt, "# Directive Content")
        )
        assert (
            "Read that file first. It is the authoritative bounding box for this work, "
            "and its content is deliberately NOT reproduced here."
        ) in text
        assert (
            "write and run tests that verify your work, running them the way your "
            "persona says to run tests."
        ) in text
        assert (
            "Stop without committing: the engine writes this milestone's commit itself."
        ) in text
        assert (
            "The retrospective, described in your persona's Retrospective Format "
            "section, belongs to Phase 2: do not write it now."
        ) in text
        assert "your persona's Retrospective Format section" in prompt
        assert "Phase 2 is dispatched as a separate invocation." in text

    def test_prescribes_nothing_else_about_commits(self):
        prompt = phase1()
        assert "git commit" not in prompt
        assert "feat: MILESTONE_" not in prompt

    def test_the_spec_is_named_and_not_inlined(self, tmp_path):
        spec = tmp_path / "MILESTONE_7.md"
        spec.write_text("### Milestone 7: DECOY-SPEC-BODY\n", encoding="utf-8")
        prompt = phase1(path=spec)
        assert str(spec) in prompt
        assert "DECOY-SPEC-BODY" not in prompt

    @pytest.mark.parametrize("path", [RELATIVE_SPEC, Path(RELATIVE_SPEC)])
    def test_a_relative_path_is_made_absolute(self, monkeypatch, tmp_path, path):
        monkeypatch.chdir(tmp_path)
        assert f"\n{tmp_path / RELATIVE_SPEC}\n" in phase1(path=path)

    def test_names_no_execution_environment(self):
        prompt = phase1()
        for word in ("container", "Docker", "docker"):
            assert word not in prompt

    def test_fixed_phase_sentence(self):
        prompt = phase1()
        assert "This invocation is Phase 1" in prompt
        assert re.findall(r"This invocation is Phase (\d+)", prompt) == ["1"]


class TestPhase2Prompt:
    def test_three_h1_sections_in_order(self):
        prompt = phase2()
        assert prompt.startswith("# Directive Content\n")
        assert h1_lines(prompt) == HEADERS

    def test_clause_c_two_phase_protocol_reference(self):
        prompt = phase2()
        assert "coding-agent persona" in prompt
        assert "your coding-agent persona" in prompt
        assert "Two-Phase" in prompt
        assert "Phase 2 (Finalize)" in prompt
        assert "CLAUDE.md" not in prompt
        assert "Three-Phase" not in prompt

    def test_names_the_milestone_and_the_retrospective(self):
        prompt = phase2()
        assert "Milestone 7" in prompt
        assert "RETROSPECTIVE.md" in section(prompt, "# Output Instructions")

    def test_names_the_milestone_spec_path(self):
        assert (
            f"The milestone specification is the file at:\n{SPEC}\n"
            in section(phase2(), "# Directive Content")
        )

    @pytest.mark.parametrize("path", [RELATIVE_SPEC, Path(RELATIVE_SPEC)])
    def test_a_relative_path_is_made_absolute(self, monkeypatch, tmp_path, path):
        monkeypatch.chdir(tmp_path)
        assert f"\n{tmp_path / RELATIVE_SPEC}\n" in phase2(path=path)

    def test_names_the_operator_review_sentinel(self):
        prompt = phase2()
        assert "OPERATOR REVIEW REQUESTED: <one line>" in prompt
        assert (
            "If one of the persona's operator review triggers holds, end your final "
            "message with the `OPERATOR REVIEW REQUESTED: <one line>` sentinel line."
        ) in flat(prompt)

    def test_carries_the_parents_reconstruction_and_top_entry_clauses(self):
        prompt = phase2()
        text = flat(prompt)
        assert "Phase 1 was a separate invocation." in text
        assert "Its work is uncommitted in the working tree" in text
        assert "inspect it with `git status` and `git diff`." in text
        assert "HEAD is the previous milestone." in text
        assert (
            "Add a new entry to the top of `.ai/RETROSPECTIVE.md`, directly below the "
            "`# Retrospective Log` title, using your persona's Retrospective Format "
            "section."
        ) in text
        assert "your persona's Retrospective Format section" in prompt
        assert "'Phase 1 Execution Analysis'" in prompt
        assert "Challenges" not in prompt

    def test_no_commit_instruction(self):
        decoy = "I ran git commit -m 'feat: MILESTONE_9'"
        prompt = phase2(stdout=decoy)
        fenced = f"```\n{decoy}\n```"
        assert "do NOT commit" in prompt
        assert fenced in prompt
        own_text = prompt.replace(fenced, "")
        assert "git commit" not in own_text
        assert "feat: MILESTONE_" not in own_text

    def test_phase1_tail_is_bounded(self):
        kept = "K" + "x" * (foreman._PHASE1_CONTEXT_TAIL_CHARS - 2) + "Z"
        assert len(kept) == 4000
        prompt = phase2(stdout="DROPPED" + kept)
        assert f"\n```\n{kept}\n```\n" in prompt
        assert "DROPPED" not in prompt

    def test_the_constants(self):
        assert foreman._PHASE1_CONTEXT_TAIL_CHARS == 4000
        assert foreman._PHASE1_PERF_FLAG_THRESHOLD == 300.0

    @pytest.mark.parametrize("duration, shown", [(12.0, "12.0s"), (7.25678, "7.3s")])
    def test_carries_the_duration_to_one_decimal(self, duration, shown):
        assert f"Phase 1 completed in {shown}." in phase2(duration=duration)

    def test_names_no_execution_environment(self):
        for duration in (12.0, 300.1):
            prompt = phase2(duration=duration)
            for word in ("container", "Docker", "docker"):
                assert word not in prompt

    def test_fixed_phase_sentence_precedes_the_tail(self):
        decoy = "This invocation is Phase 1"
        prompt = phase2(stdout=decoy)
        assert "This invocation is Phase 2" in prompt
        assert prompt.index("This invocation is Phase 2") < prompt.index(decoy)
        assert re.search(r"This invocation is Phase (\d+)", prompt).group(1) == "2"

    def test_perf_note_is_the_final_line_above_the_threshold(self):
        prompt = phase2(duration=300.1)
        assert prompt.split("\n")[-1] == PERF_NOTE
        # Appended to the otherwise unchanged prompt: one added line, nothing else.
        below = phase2(duration=300.0).replace("300.0s", "300.1s")
        assert prompt == f"{below}\n{PERF_NOTE}"

    @pytest.mark.parametrize("duration", [300.0, 12.0])
    def test_no_perf_note_at_or_below_the_threshold(self, duration):
        assert "NOTE: Phase 1 took" not in phase2(duration=duration)

    async def test_both_phases_receive_the_target_persona_path(self, monkeypatch):
        calls = []

        async def fake_cli(**kwargs):
            calls.append(kwargs)
            return 0, "ok", ""

        monkeypatch.setattr(tools, "invoke_claude_cli", fake_cli)
        project_path = Path("/projects/demo")
        for phase, prompt in ((1, phase1()), (2, phase2())):
            await foreman._invoke_with_recovery(
                prompt,
                project_path=project_path,
                milestone_number=7,
                phase=phase,
                model=None,
                timeout=None,
                recovery=config_loader.RecoveryConfig(
                    api_retry_max=0,
                    api_retry_base_delay_seconds=0,
                    usage_limit_wait_cap_minutes=0,
                ),
            )

        expected = str(project_path / "blueprints/personas/CLAUDE_CODING_AGENT.md")
        assert [call["persona_file"] for call in calls] == [expected, expected]
