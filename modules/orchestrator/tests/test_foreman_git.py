"""Tests for the Foreman's engine git helpers (contract §4.8.8) in ``app.orchestrator.foreman``:
``_milestone_title``, ``_run_git_commit``, ``_run_git_amend``, ``_run_git_intent_to_add``,
``_verify_canonical_commit``, ``_tail`` and the git module constants.

Mocked tests patch ``asyncio.create_subprocess_exec`` and ``os.killpg``. The real-subprocess
tests run either a real ``git`` in a ``tmp_path`` repository or a hanging fake ``git`` placed
first on ``PATH``; none touches the mounted project tree.
"""
import asyncio
import logging
import os
import re
import signal
import stat
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _COMMIT_TITLE_HEADING_RE,
    _COMMIT_TITLE_MAX_CHARS,
    _GIT_REAP_TIMEOUT_SECONDS,
    _GIT_SUBPROCESS_TIMEOUT_SECONDS,
    _GIT_TIMEOUT_RETURNCODE,
    _PHASE_LOG_TAIL_CHARS,
    _milestone_title,
    _run_git_amend,
    _run_git_commit,
    _run_git_intent_to_add,
    _tail,
    _verify_canonical_commit,
)

SPAWN = "app.orchestrator.foreman.asyncio.create_subprocess_exec"
KILLPG = "app.orchestrator.foreman.os.killpg"
LOGGER_NAME = "test.foreman_git"


# --------------------------------------------------------------------------- helpers


def _fake_process(
    stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0, pid: int = 4242
) -> MagicMock:
    process = MagicMock()
    process.pid = pid
    process.returncode = returncode
    process.communicate = AsyncMock(return_value=(stdout, stderr))
    process.wait = AsyncMock(return_value=returncode)
    return process


async def _hang_forever() -> None:
    await asyncio.Event().wait()


def _hung_process(pid: int = 31337) -> MagicMock:
    process = _fake_process(pid=pid, returncode=-9)
    process.communicate = MagicMock(side_effect=lambda: _hang_forever())
    return process


def _logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


def _records(caplog: pytest.LogCaptureFixture, level: int, name: str = LOGGER_NAME) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level and r.name == name]


def _all_at(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == level]


def _spec(tmp_path: Path, text: str | bytes, name: str = "MILESTONE_X.md") -> Path:
    path = tmp_path / name
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _gate_property(subject: str, milestone_number: int) -> bool:
    prefix = f"feat: MILESTONE_{milestone_number}"
    return subject == prefix or subject.startswith(prefix + " ")


@pytest.fixture
def git_bound_shrunk(monkeypatch: pytest.MonkeyPatch) -> list:
    """Run the real ``_GIT_SUBPROCESS_TIMEOUT_SECONDS`` bound in 0.05s of wall clock.

    Every ``wait_for`` given exactly the git bound is shortened; other timeouts (the reap) pass
    through. Returns the list of timeouts seen, so a test can assert the bound that was used.
    """
    real_wait_for = asyncio.wait_for
    seen: list = []

    async def shim(aw, timeout):  # type: ignore[no-untyped-def]
        seen.append(timeout)
        if timeout == foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS:
            timeout = 0.05
        return await real_wait_for(aw, timeout)

    monkeypatch.setattr(foreman.asyncio, "wait_for", shim)
    return seen


# --------------------------------------------------------------------------- constants & _tail


class TestConstants:
    def test_constant_values(self) -> None:
        assert _GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
        assert _GIT_REAP_TIMEOUT_SECONDS == 2
        assert _GIT_TIMEOUT_RETURNCODE == 124
        assert _COMMIT_TITLE_MAX_CHARS == 60
        assert _PHASE_LOG_TAIL_CHARS == 500

    def test_heading_regex_is_multiline(self) -> None:
        assert _COMMIT_TITLE_HEADING_RE.flags & re.MULTILINE

    def test_tail(self) -> None:
        assert _tail("abcdef", 3) == "def"
        assert _tail("ab", 3) == "ab"
        assert _tail("", 3) == ""
        assert _tail(None, 3) == ""


# --------------------------------------------------------------------------- _milestone_title


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        ["## Milestone 1: Title", "### Milestone 1 - Title", "#### Milestone 1 — Title"],
    )
    def test_each_heading_form_yields_the_title(self, tmp_path: Path, heading: str) -> None:
        assert _milestone_title(_spec(tmp_path, f"{heading}\n\n**Objective:** x\n")) == "Title"

    @pytest.mark.parametrize("heading", ["# Milestone 7: X", "##### Milestone 7: X"])
    def test_one_or_five_hashes_are_not_a_heading(self, tmp_path: Path, heading: str) -> None:
        assert _milestone_title(_spec(tmp_path, f"{heading}\n")) is None

    @pytest.mark.parametrize(
        "content",
        ["### Milestone 13: \n**Objective:** do x\n", "### Milestone 13:\n\n## Next\n"],
    )
    def test_a_titleless_heading_yields_none_never_the_next_line(
        self, tmp_path: Path, content: str
    ) -> None:
        assert _milestone_title(_spec(tmp_path, content)) is None

    def test_heading_found_below_other_content(self, tmp_path: Path) -> None:
        content = "Preamble.\n\n### Milestone 4: Utilities & Validation\n\nBody.\n"
        assert _milestone_title(_spec(tmp_path, content)) == "Utilities & Validation"

    def test_a_missing_file_yields_none(self, tmp_path: Path) -> None:
        assert _milestone_title(tmp_path / "absent.md") is None

    def test_non_utf8_content_yields_none_without_replacement(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, b"### Milestone 3: Title \xff\n")
        assert _milestone_title(spec) is None

    def test_every_backtick_is_removed(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, "### Milestone 15: `_finalize_plan` and ``x`` Method\n")
        assert _milestone_title(spec) == "_finalize_plan and x Method"

    def test_whitespace_runs_collapse_to_one_space(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, "### Milestone 2: Configuration \t   Loader  \n")
        assert _milestone_title(spec) == "Configuration Loader"

    def test_a_long_title_is_truncated_to_the_limit(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, "### Milestone 5: " + "A" * 80 + "\n")
        assert _milestone_title(spec) == "A" * 60

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, "### Milestone 5: " + "B" * 59 + " more text\n")
        assert _milestone_title(spec) == "B" * 59

    def test_a_backtick_only_title_yields_none(self, tmp_path: Path) -> None:
        assert _milestone_title(_spec(tmp_path, "### Milestone 6: ``\n")) is None

    def test_shipped_milestone_specs_all_yield_a_title(self) -> None:
        milestones_dir = Path(__file__).resolve().parents[3] / ".ai" / "milestones"
        specs = (
            [p for p in milestones_dir.iterdir() if re.match(r"^MILESTONE_(\d+)\.md$", p.name)]
            if milestones_dir.is_dir()
            else []
        )
        if not specs:
            pytest.skip(f"no synthesized milestone specs under {milestones_dir}")
        for spec in specs:
            title = _milestone_title(spec)
            assert title, spec.name
            assert "`" not in title
            assert len(title) <= _COMMIT_TITLE_MAX_CHARS
            assert title == title.strip()


# --------------------------------------------------------------------------- _run_git_commit


class TestRunGitCommit:
    @pytest.mark.parametrize(
        "content",
        [
            "## Milestone 9: Title",
            "### Milestone 9 - Title",
            "#### Milestone 9 — Title",
            "# Milestone 9: Title",
            "##### Milestone 9: Title",
            "### Milestone 9: \n**Objective:** x",
            "### Milestone 9:\n\n## Next",
            "No heading at all.",
            b"### Milestone 9: Title \xff",
            None,
        ],
        ids=[
            "h2", "h3", "h4", "h1", "h5", "titleless", "titleless-blank", "no-heading",
            "non-utf8", "missing-file",
        ],
    )
    async def test_git_commit_subject_property(
        self, tmp_path: Path, content: str | bytes | None
    ) -> None:
        spec = tmp_path / "absent.md" if content is None else _spec(tmp_path, content)
        spawn = AsyncMock(side_effect=[_fake_process(), _fake_process()])
        with patch(SPAWN, spawn):
            rc, subject = await _run_git_commit(tmp_path, 9, spec, _logger())

        assert rc == 0
        assert _gate_property(subject, 9)
        assert spawn.call_args_list[1].args == ("git", "commit", "-m", subject)

    async def test_subject_carries_the_title(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, "### Milestone 24: Engine Git Helpers\n")
        with patch(SPAWN, AsyncMock(side_effect=[_fake_process(), _fake_process()])):
            assert await _run_git_commit(tmp_path, 24, spec, _logger()) == (
                0,
                "feat: MILESTONE_24 - Engine Git Helpers",
            )

    async def test_a_non_utf8_spec_falls_back_to_the_bare_prefix(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, b"### Milestone 3: Title \xff\n")
        with patch(SPAWN, AsyncMock(side_effect=[_fake_process(), _fake_process()])):
            assert await _run_git_commit(tmp_path, 3, spec, _logger()) == (0, "feat: MILESTONE_3")

    async def test_two_exec_calls_and_no_allow_empty(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, "### Milestone 1: Core\n")
        spawn = AsyncMock(side_effect=[_fake_process(), _fake_process()])
        with patch(SPAWN, spawn):
            rc, subject = await _run_git_commit(tmp_path, 1, spec, _logger())

        assert (rc, subject) == (0, "feat: MILESTONE_1 - Core")
        assert [c.args for c in spawn.call_args_list] == [
            ("git", "add", "."),
            ("git", "commit", "-m", subject),
        ]
        for call in spawn.call_args_list:
            assert "--allow-empty" not in call.args
            assert call.kwargs["cwd"] == str(tmp_path)
            assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert call.kwargs["stdout"] == asyncio.subprocess.PIPE
            assert call.kwargs["stderr"] == asyncio.subprocess.PIPE
            assert call.kwargs["start_new_session"] is True

    async def test_git_add_failure_skips_commit(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        spawn = AsyncMock(side_effect=[_fake_process(stderr=b"fatal: \xff", returncode=128)])
        with patch(SPAWN, spawn):
            result = await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", _logger())

        assert result == (128, "feat: MILESTONE_2")
        assert spawn.call_count == 1
        assert _records(caplog, logging.ERROR) == [
            f"git add exited 128 in {tmp_path} — no commit written. stderr_tail='fatal: �'"
        ]

    async def test_a_failed_commit_decodes_stdout_with_replacement(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        spawn = AsyncMock(
            side_effect=[
                _fake_process(),
                _fake_process(stdout=b"out \xff", stderr=b"err", returncode=1),
            ]
        )
        with patch(SPAWN, spawn):
            result = await _run_git_commit(tmp_path, 4, tmp_path / "absent.md", _logger())

        assert result == (1, "feat: MILESTONE_4")
        assert _records(caplog, logging.ERROR) == [
            f"git commit exited 1 in {tmp_path}. stdout_tail='out �' stderr_tail='err'"
        ]

    async def test_a_failed_commit_logs_only_the_tail(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        stdout = b"x" * 100 + b"y" * _PHASE_LOG_TAIL_CHARS
        spawn = AsyncMock(side_effect=[_fake_process(), _fake_process(stdout=stdout, returncode=1)])
        with patch(SPAWN, spawn):
            await _run_git_commit(tmp_path, 4, tmp_path / "absent.md", _logger())

        [line] = _records(caplog, logging.ERROR)
        assert f"stdout_tail={'y' * _PHASE_LOG_TAIL_CHARS!r} " in line
        assert "x" not in line.split("stdout_tail=")[1]

    @pytest.mark.parametrize(
        ("hung_index", "call_name"), [(0, "git add"), (1, "git commit")], ids=["add", "commit"]
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        git_bound_shrunk: list,
        hung_index: int,
        call_name: str,
    ) -> None:
        hung = _hung_process(pid=31337)
        processes = [_fake_process(), _fake_process()]
        processes[hung_index] = hung
        spawn = AsyncMock(side_effect=processes)
        with patch(SPAWN, spawn), patch(KILLPG) as killpg:
            result = await _run_git_commit(tmp_path, 7, tmp_path / "absent.md", _logger())

        assert result == (124, "feat: MILESTONE_7")
        assert spawn.call_count == hung_index + 1
        assert _GIT_SUBPROCESS_TIMEOUT_SECONDS in git_bound_shrunk
        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert [r.getMessage() for r in _all_at(caplog, logging.ERROR)] == [
            f"{call_name} timed out after 10s in {tmp_path} — killed."
        ]

    async def test_a_vanished_group_still_returns_124(
        self, tmp_path: Path, git_bound_shrunk: list
    ) -> None:
        hung = _hung_process(pid=31337)
        with (
            patch(SPAWN, AsyncMock(side_effect=[hung])),
            patch(KILLPG, side_effect=ProcessLookupError) as killpg,
        ):
            result = await _run_git_commit(tmp_path, 7, tmp_path / "absent.md", _logger())

        assert result == (124, "feat: MILESTONE_7")
        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()

    async def test_a_reap_that_never_returns_is_bounded(self, tmp_path: Path) -> None:
        hung = _hung_process(pid=31337)
        hung.wait = MagicMock(side_effect=lambda: _hang_forever())
        with (
            patch(SPAWN, AsyncMock(side_effect=[hung])),
            patch(KILLPG) as killpg,
            patch.object(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.01),
            patch.object(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05),
        ):
            start = time.monotonic()
            result = await _run_git_commit(tmp_path, 7, tmp_path / "absent.md", _logger())
            elapsed = time.monotonic() - start

        assert result == (124, "feat: MILESTONE_7")
        assert elapsed < 1.0
        killpg.assert_called_once_with(31337, signal.SIGKILL)

    async def test_cancellation_kills_the_group_and_reraises(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        hung = _hung_process(pid=31337)
        with patch(SPAWN, AsyncMock(side_effect=[hung])), patch(KILLPG) as killpg:
            task = asyncio.create_task(
                _run_git_commit(tmp_path, 7, tmp_path / "absent.md", _logger())
            )
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert _all_at(caplog, logging.ERROR) == []

    async def test_a_spawn_oserror_propagates(self, tmp_path: Path) -> None:
        spawn = AsyncMock(side_effect=FileNotFoundError(2, "No such file", "git"))
        with patch(SPAWN, spawn), pytest.raises(FileNotFoundError):
            await _run_git_commit(tmp_path, 1, tmp_path / "absent.md", _logger())


# --------------------------------------------------------------------------- _run_git_amend


class TestRunGitAmend:
    async def test_add_then_amend(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        spawn = AsyncMock(side_effect=[_fake_process(), _fake_process()])
        with patch(SPAWN, spawn):
            assert await _run_git_amend(tmp_path, _logger()) == 0

        assert [c.args for c in spawn.call_args_list] == [
            ("git", "add", "."),
            ("git", "commit", "--amend", "--no-edit"),
        ]
        for call in spawn.call_args_list:
            assert call.kwargs["cwd"] == str(tmp_path)
            assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert call.kwargs["start_new_session"] is True
        assert _all_at(caplog, logging.ERROR) == []

    async def test_amend_failure_returns_rc(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        spawn = AsyncMock(
            side_effect=[_fake_process(), _fake_process(stderr=b"nothing \xff", returncode=3)]
        )
        with patch(SPAWN, spawn):
            assert await _run_git_amend(tmp_path, _logger()) == 3

        assert _records(caplog, logging.ERROR) == [
            f"git commit --amend exited 3 in {tmp_path}. stderr_tail='nothing �'"
        ]

    async def test_add_failure_skips_the_amend(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        spawn = AsyncMock(side_effect=[_fake_process(stderr=b"fatal: x", returncode=128)])
        with patch(SPAWN, spawn):
            assert await _run_git_amend(tmp_path, _logger()) == 128

        assert spawn.call_count == 1
        assert _records(caplog, logging.ERROR) == [
            f"git add exited 128 in {tmp_path} — skipping the amend. stderr_tail='fatal: x'"
        ]

    async def test_logs_through_the_passed_logger(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        spawn = AsyncMock(side_effect=[_fake_process(stderr=b"fatal: x", returncode=128)])
        with patch(SPAWN, spawn):
            await _run_git_amend(tmp_path, logging.getLogger("some.other.logger"))

        errors = _all_at(caplog, logging.ERROR)
        assert errors
        assert all(record.name == "some.other.logger" for record in errors)

    @pytest.mark.parametrize(
        ("hung_index", "call_name"),
        [(0, "git add"), (1, "git commit --amend")],
        ids=["add", "amend"],
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        git_bound_shrunk: list,
        hung_index: int,
        call_name: str,
    ) -> None:
        hung = _hung_process(pid=31337)
        processes = [_fake_process(), _fake_process()]
        processes[hung_index] = hung
        spawn = AsyncMock(side_effect=processes)
        with patch(SPAWN, spawn), patch(KILLPG) as killpg:
            assert await _run_git_amend(tmp_path, _logger()) == 124

        assert spawn.call_count == hung_index + 1
        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert [r.getMessage() for r in _all_at(caplog, logging.ERROR)] == [
            f"{call_name} timed out after 10s in {tmp_path} — killed."
        ]

    async def test_cancellation_kills_the_group_and_reraises(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        hung = _hung_process(pid=31337)
        with patch(SPAWN, AsyncMock(side_effect=[_fake_process(), hung])), patch(KILLPG) as killpg:
            task = asyncio.create_task(_run_git_amend(tmp_path, _logger()))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert _all_at(caplog, logging.ERROR) == []

    async def test_a_spawn_oserror_propagates(self, tmp_path: Path) -> None:
        spawn = AsyncMock(side_effect=PermissionError(13, "Permission denied", "git"))
        with patch(SPAWN, spawn), pytest.raises(PermissionError):
            await _run_git_amend(tmp_path, _logger())


# --------------------------------------------------------------------------- _run_git_intent_to_add


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=10, check=True
    )
    return result.stdout


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real, isolated git repository with one commit and a ``.gitignore``."""
    global_config = tmp_path / "gitconfig"
    global_config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.invalid")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


class TestRunGitIntentToAdd:
    async def test_one_exec_call_with_intent_to_add(self, tmp_path: Path) -> None:
        spawn = AsyncMock(side_effect=[_fake_process()])
        with patch(SPAWN, spawn):
            assert await _run_git_intent_to_add(tmp_path, _logger()) == 0

        assert spawn.call_count == 1
        call = spawn.call_args
        assert call.args == ("git", "add", "--intent-to-add", ".")
        assert call.kwargs["cwd"] == str(tmp_path)
        assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert call.kwargs["stdout"] == asyncio.subprocess.PIPE
        assert call.kwargs["stderr"] == asyncio.subprocess.PIPE
        assert call.kwargs["start_new_session"] is True

    async def test_a_non_zero_exit_warns_through_the_passed_logger(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        spawn = AsyncMock(side_effect=[_fake_process(stderr=b"fatal: \xff", returncode=128)])
        with patch(SPAWN, spawn):
            assert await _run_git_intent_to_add(tmp_path, _logger()) == 128

        assert _records(caplog, logging.WARNING) == [
            f"git add --intent-to-add exited 128 in {tmp_path} — Phase 2 runs without it. "
            "stderr_tail='fatal: �'"
        ]
        assert _all_at(caplog, logging.ERROR) == []

    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, git_bound_shrunk: list
    ) -> None:
        hung = _hung_process(pid=31337)
        with patch(SPAWN, AsyncMock(side_effect=[hung])), patch(KILLPG) as killpg:
            assert await _run_git_intent_to_add(tmp_path, _logger()) == 124

        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert [r.getMessage() for r in _all_at(caplog, logging.ERROR)] == [
            f"git add --intent-to-add timed out after 10s in {tmp_path} — killed."
        ]
        assert _all_at(caplog, logging.WARNING) == []

    async def test_cancellation_kills_the_group_and_reraises(self, tmp_path: Path) -> None:
        hung = _hung_process(pid=31337)
        with patch(SPAWN, AsyncMock(side_effect=[hung])), patch(KILLPG) as killpg:
            task = asyncio.create_task(_run_git_intent_to_add(tmp_path, _logger()))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()

    async def test_a_spawn_oserror_propagates(self, tmp_path: Path) -> None:
        spawn = AsyncMock(side_effect=FileNotFoundError(2, "No such file", "git"))
        with patch(SPAWN, spawn), pytest.raises(FileNotFoundError):
            await _run_git_intent_to_add(tmp_path, _logger())

    async def test_real_repository_records_paths_without_content(
        self, git_repo: Path, tmp_path: Path
    ) -> None:
        head_before = _git(git_repo, "rev-parse", "HEAD").strip()
        content = "def added() -> int:\n    return 42\n"
        (git_repo / "new.py").write_text(content, encoding="utf-8")
        (git_repo / "ignored.txt").write_text("secret\n", encoding="utf-8")

        assert await _run_git_intent_to_add(git_repo, _logger()) == 0

        listed = _git(git_repo, "ls-files").splitlines()
        assert "new.py" in listed
        assert "ignored.txt" not in listed
        diff = _git(git_repo, "diff")
        assert "new.py" in diff
        assert "+    return 42" in diff
        assert "return 42" not in _git(git_repo, "diff", "--cached")
        assert _git(git_repo, "rev-parse", "HEAD").strip() == head_before

        spec = _spec(tmp_path, "### Milestone 5: Intent Test\n")
        rc, subject = await _run_git_commit(git_repo, 5, spec, _logger())
        assert (rc, subject) == (0, "feat: MILESTONE_5 - Intent Test")
        assert _git(git_repo, "show", "HEAD:new.py") == content
        assert _git(git_repo, "log", "-1", "--pretty=format:%s") == subject
        assert await _verify_canonical_commit(git_repo, 5) == (True, subject)


# --------------------------------------------------------------------------- _verify_canonical_commit


class TestVerifyCanonicalCommit:
    @pytest.mark.parametrize(
        ("stdout", "milestone", "expected"),
        [
            (b"feat: MILESTONE_1 - Foundation\n", 1, (True, "feat: MILESTONE_1 - Foundation")),
            (b"feat: MILESTONE_1", 1, (True, "feat: MILESTONE_1")),
            (b"feat: MILESTONE_1: Add scope", 1, (False, "feat: MILESTONE_1: Add scope")),
            (b"feat: MILESTONE_1\tx", 1, (False, "feat: MILESTONE_1\tx")),
            (b"feat: MILESTONE_10 - Ten", 1, (False, "feat: MILESTONE_10 - Ten")),
            (b"feat: MILESTONE_24 - X", 2, (False, "feat: MILESTONE_24 - X")),
            (b"feat: MILESTONE_2 - X", 2, (True, "feat: MILESTONE_2 - X")),
            (b"chore: something", 2, (False, "chore: something")),
        ],
    )
    async def test_canonical_commit_gate_match(
        self, tmp_path: Path, stdout: bytes, milestone: int, expected: tuple
    ) -> None:
        with patch(SPAWN, AsyncMock(return_value=_fake_process(stdout=stdout))):
            assert await _verify_canonical_commit(tmp_path, milestone) == expected

    async def test_runs_git_log_in_the_project(self, tmp_path: Path) -> None:
        spawn = AsyncMock(return_value=_fake_process(stdout=b"feat: MILESTONE_1"))
        with patch(SPAWN, spawn):
            await _verify_canonical_commit(tmp_path, 1)

        call = spawn.call_args
        assert call.args == ("git", "log", "-1", "--pretty=format:%s")
        assert call.kwargs["cwd"] == str(tmp_path)
        assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert call.kwargs["start_new_session"] is True

    async def test_stdout_decodes_with_replacement(self, tmp_path: Path) -> None:
        process = _fake_process(stdout=b"feat: MILESTONE_1 - caf\xe9\n")
        with patch(SPAWN, AsyncMock(return_value=process)):
            assert await _verify_canonical_commit(tmp_path, 1) == (
                True,
                "feat: MILESTONE_1 - caf�",
            )

    async def test_a_non_zero_exit(self, tmp_path: Path) -> None:
        process = _fake_process(stderr=b"fatal: not a git repository \xff\n", returncode=128)
        with patch(SPAWN, AsyncMock(return_value=process)):
            assert await _verify_canonical_commit(tmp_path, 1) == (
                False,
                "git log exited 128: fatal: not a git repository �",
            )

    async def test_timeout(self, tmp_path: Path, git_bound_shrunk: list) -> None:
        hung = _hung_process(pid=31337)
        with patch(SPAWN, AsyncMock(return_value=hung)), patch(KILLPG) as killpg:
            result = await _verify_canonical_commit(tmp_path, 1)

        assert result == (False, f"git log timed out after 10s in {tmp_path}")
        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()

    async def test_oserror(self, tmp_path: Path) -> None:
        exc = FileNotFoundError(2, "No such file or directory", "git")
        with patch(SPAWN, AsyncMock(side_effect=exc)):
            assert await _verify_canonical_commit(tmp_path, 1) == (
                False,
                f"git log could not be started: {exc!r}",
            )

    async def test_cancellation_kills_the_group_and_reraises(self, tmp_path: Path) -> None:
        hung = _hung_process(pid=31337)
        with patch(SPAWN, AsyncMock(return_value=hung)), patch(KILLPG) as killpg:
            task = asyncio.create_task(_verify_canonical_commit(tmp_path, 1))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        killpg.assert_called_once_with(31337, signal.SIGKILL)
        hung.wait.assert_awaited_once()

    async def test_a_real_repository_outside_git_reports_git_s_error(self, tmp_path: Path) -> None:
        outside = tmp_path / "not-a-repo"
        outside.mkdir()
        with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(tmp_path)}):
            matched, detail = await _verify_canonical_commit(outside, 1)
        assert matched is False
        assert detail.startswith("git log exited 128: fatal:")


# --------------------------------------------------------------------------- process groups (real)


def _hanging_git(bin_dir: Path, pidfile: Path) -> Path:
    """A fake ``git`` whose backgrounded grandchild inherits and holds the stdout/stderr pipes."""
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / "git"
    path.write_text(
        "#!/bin/sh\n"
        "sleep 60 &\n"
        f'echo $! > "{pidfile}"\n'
        "wait\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _is_dead(pid: int) -> bool:
    """True when ``pid`` no longer exists or is a zombie."""
    try:
        status = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    state = status.rsplit(")", 1)[1].split()[0]
    return state in ("Z", "X")


async def _wait_dead(pid: int, deadline: float = 3.0) -> bool:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if _is_dead(pid):
            return True
        await asyncio.sleep(0.05)
    return _is_dead(pid)


async def _wait_for_pidfile(pidfile: Path, deadline: float = 3.0) -> int:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        text = pidfile.read_text().strip() if pidfile.exists() else ""
        if text:
            return int(text)
        await asyncio.sleep(0.02)
    raise AssertionError(f"grandchild pid never written to {pidfile}")


@pytest.fixture
def hanging_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a hanging fake ``git`` first on ``PATH``; return the grandchild's pidfile."""
    pidfile = tmp_path / "grandchild.pid"
    bin_dir = tmp_path / "bin"
    _hanging_git(bin_dir, pidfile)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return pidfile


class TestProcessGroupDiscipline:
    @pytest.mark.parametrize("helper", ["commit", "amend", "intent_to_add", "verify"])
    async def test_a_git_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path: Path, hanging_git: Path, helper: str
    ) -> None:
        log = _logger()
        calls = {
            "commit": lambda: _run_git_commit(tmp_path, 1, tmp_path / "absent.md", log),
            "amend": lambda: _run_git_amend(tmp_path, log),
            "intent_to_add": lambda: _run_git_intent_to_add(tmp_path, log),
            "verify": lambda: _verify_canonical_commit(tmp_path, 1),
        }
        expected = {
            "commit": (124, "feat: MILESTONE_1"),
            "amend": 124,
            "intent_to_add": 124,
            "verify": (False, f"git log timed out after 0.3s in {tmp_path}"),
        }
        with patch.object(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.3):
            start = time.monotonic()
            result = await calls[helper]()
            elapsed = time.monotonic() - start

        assert result == expected[helper]
        assert elapsed < 0.3 + _GIT_REAP_TIMEOUT_SECONDS
        grandchild = await _wait_for_pidfile(hanging_git)
        assert await _wait_dead(grandchild)

    @pytest.mark.parametrize("helper", ["amend", "verify"])
    async def test_cancelling_a_running_git_helper_kills_the_grandchild(
        self, tmp_path: Path, hanging_git: Path, helper: str
    ) -> None:
        if helper == "amend":
            coro = _run_git_amend(tmp_path, _logger())
        else:
            coro = _verify_canonical_commit(tmp_path, 1)
        task = asyncio.create_task(coro)
        grandchild = await _wait_for_pidfile(hanging_git)
        assert not _is_dead(grandchild)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _wait_dead(grandchild)
