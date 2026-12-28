"""Unit tests for the Foreman engine git helpers (M24): title parser, commit, amend, intent-to-add, gate."""
import asyncio
import logging
import os
import signal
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

EXEC = "asyncio.create_subprocess_exec"
REPLACEMENT = "\N{REPLACEMENT CHARACTER}"


class FakeProc:
    def __init__(self, rc=0, stdout=b"", stderr=b"", hang=False, pid=4242, wait_exc=None, wait_hang=False):
        self.returncode = rc
        self.pid = pid
        self._stdout = stdout
        self._stderr = stderr
        self._hang = hang
        self.wait_calls = 0
        self._wait_exc = wait_exc
        self._wait_hang = wait_hang

    async def communicate(self):
        if self._hang:
            await asyncio.sleep(3600)
        return self._stdout, self._stderr

    async def wait(self):
        self.wait_calls += 1
        if self._wait_exc is not None:
            raise self._wait_exc
        if self._wait_hang:
            await asyncio.sleep(3600)
        return self.returncode


def exec_mock(*procs):
    return AsyncMock(side_effect=list(procs))


@pytest.fixture
def fast_timeouts(monkeypatch):
    monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05)


def write_spec(tmp_path, text):
    path = tmp_path / "MILESTONE_1.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_constants():
    assert _GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
    assert _GIT_REAP_TIMEOUT_SECONDS == 2
    assert _GIT_TIMEOUT_RETURNCODE == 124
    assert _COMMIT_TITLE_MAX_CHARS == 60
    assert _PHASE_LOG_TAIL_CHARS == 500


def test_tail():
    assert _tail(None, 5) == ""
    assert _tail("abcdefgh", 3) == "fgh"
    assert _tail("ab", 5) == "ab"


class TestMilestoneTitle:
    def test_regex_literal(self):
        assert _COMMIT_TITLE_HEADING_RE.pattern == r"^#{2,4}[ \t]+Milestone[ \t]+\d+[ \t]*[:\-—][ \t]*([^\n]+)$"
        assert "—" in _COMMIT_TITLE_HEADING_RE.pattern

    @pytest.mark.parametrize(
        "heading",
        ["## Milestone 1: Title", "### Milestone 1 - Title", "#### Milestone 1 — Title"],
    )
    def test_heading_forms(self, tmp_path, heading):
        assert _milestone_title(write_spec(tmp_path, heading + "\n\nbody\n")) == "Title"

    @pytest.mark.parametrize("heading", ["# Milestone 7: X", "##### Milestone 7: X"])
    def test_non_heading_forms(self, tmp_path, heading):
        assert _milestone_title(write_spec(tmp_path, heading + "\n")) is None

    @pytest.mark.parametrize(
        "text", ["### Milestone 13: \n**Objective:** do x\n", "### Milestone 13:\n\n## Next\n"]
    )
    def test_titleless_heading(self, tmp_path, text):
        assert _milestone_title(write_spec(tmp_path, text)) is None

    def test_backticks_all_removed_and_whitespace_collapsed(self, tmp_path):
        spec = write_spec(tmp_path, "### Milestone 2: `Engine`   `Git`  Helpers\n")
        assert _milestone_title(spec) == "Engine Git Helpers"

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        spec = write_spec(tmp_path, "### Milestone 2: " + "a" * 59 + " more text\n")
        assert _milestone_title(spec) == "a" * 59

    def test_non_utf8_spec_returns_none(self, tmp_path):
        path = tmp_path / "MILESTONE_3.md"
        path.write_bytes(b"### Milestone 3: Title \xff\n")
        assert _milestone_title(path) is None

    def test_missing_file_returns_none(self, tmp_path):
        assert _milestone_title(tmp_path / "nope.md") is None


class TestRunGitCommit:
    @pytest.mark.parametrize(
        "text",
        [
            "## Milestone 4: Title\n",
            "### Milestone 4 - Title\n",
            "#### Milestone 4 — Title\n",
            "### Milestone 4: \n**Objective:** x\n",
            "no heading at all\n",
            None,
        ],
    )
    def test_git_commit_subject_property(self, tmp_path, text):
        path = tmp_path / "MILESTONE_4.md"
        if text is not None:
            path.write_text(text, encoding="utf-8")
        with patch(EXEC, exec_mock(FakeProc(), FakeProc())):
            rc, subject = asyncio.run(_run_git_commit(tmp_path, 4, path, logging.getLogger("t")))
        assert rc == 0
        assert subject == "feat: MILESTONE_4" or subject.startswith("feat: MILESTONE_4 - ")
        if text and "Title" in text:
            assert subject == "feat: MILESTONE_4 - Title"

    def test_two_exec_calls_and_no_allow_empty(self, tmp_path):
        spec = write_spec(tmp_path, "### Milestone 1: Title\n")
        mock = exec_mock(FakeProc(), FakeProc())
        with patch(EXEC, mock):
            rc, subject = asyncio.run(_run_git_commit(tmp_path, 1, spec, logging.getLogger("t")))
        assert (rc, subject) == (0, "feat: MILESTONE_1 - Title")
        assert [c.args for c in mock.call_args_list] == [
            ("git", "add", "."),
            ("git", "commit", "-m", subject),
        ]
        for call in mock.call_args_list:
            assert call.kwargs["start_new_session"] is True
            assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert call.kwargs["cwd"] == str(tmp_path)
            assert "--allow-empty" not in call.args

    def test_git_add_failure_skips_commit(self, tmp_path, caplog):
        spec = tmp_path / "missing.md"
        mock = exec_mock(FakeProc(rc=128, stderr=b"fatal: \xff"))
        with caplog.at_level(logging.ERROR), patch(EXEC, mock):
            result = asyncio.run(_run_git_commit(tmp_path, 2, spec, logging.getLogger("t")))
        assert result == (128, "feat: MILESTONE_2")
        assert mock.call_count == 1
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [
            f"git add exited 128 in {tmp_path} — no commit written. stderr_tail='fatal: {REPLACEMENT}'"
        ]

    def test_git_commit_failure_decodes_stdout_with_replacement(self, tmp_path, caplog):
        spec = tmp_path / "missing.md"
        mock = exec_mock(FakeProc(), FakeProc(rc=1, stdout=b"out \xff", stderr=b"err"))
        with caplog.at_level(logging.ERROR), patch(EXEC, mock):
            result = asyncio.run(_run_git_commit(tmp_path, 2, spec, logging.getLogger("t")))
        assert result == (1, "feat: MILESTONE_2")
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [
            f"git commit exited 1 in {tmp_path}. stdout_tail='out {REPLACEMENT}' stderr_tail='err'"
        ]

    @pytest.mark.parametrize("hung_call", ["add", "commit"])
    def test_bounded_timeout_kills_and_returns_124(self, tmp_path, caplog, fast_timeouts, hung_call):
        spec = tmp_path / "missing.md"
        hung = FakeProc(hang=True)
        procs = [hung] if hung_call == "add" else [FakeProc(), hung]
        mock = exec_mock(*procs)
        with caplog.at_level(logging.ERROR), patch(EXEC, mock), patch("os.killpg") as killpg:
            result = asyncio.run(_run_git_commit(tmp_path, 2, spec, logging.getLogger("t")))
        assert result == (124, "feat: MILESTONE_2")
        assert mock.call_count == len(procs)
        killpg.assert_called_once_with(hung.pid, signal.SIGKILL)
        assert hung.wait_calls == 1
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        what = "git add" if hung_call == "add" else "git commit"
        assert errors == [f"{what} timed out after 0.05s in {tmp_path} — killed."]

    def test_timeout_message_names_ten_seconds(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setattr(foreman.asyncio, "wait_for", _instant_timeout_wait_for)
        with caplog.at_level(logging.ERROR), patch(EXEC, exec_mock(FakeProc(hang=True))), patch("os.killpg"):
            asyncio.run(_run_git_commit(tmp_path, 2, tmp_path / "x.md", logging.getLogger("t")))
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [f"git add timed out after 10s in {tmp_path} — killed."]

    def test_process_lookup_error_is_caught(self, tmp_path, fast_timeouts):
        hung = FakeProc(hang=True)
        with patch(EXEC, exec_mock(hung)), patch("os.killpg", side_effect=ProcessLookupError) as killpg:
            result = asyncio.run(_run_git_commit(tmp_path, 2, tmp_path / "x.md", logging.getLogger("t")))
        assert result[0] == 124
        killpg.assert_called_once_with(hung.pid, signal.SIGKILL)
        assert hung.wait_calls == 1

    def test_hanging_reap_is_bounded(self, tmp_path, fast_timeouts):
        hung = FakeProc(hang=True, wait_hang=True)
        start = time.monotonic()
        with patch(EXEC, exec_mock(hung)), patch("os.killpg"):
            result = asyncio.run(_run_git_commit(tmp_path, 2, tmp_path / "x.md", logging.getLogger("t")))
        assert result[0] == 124
        assert time.monotonic() - start < 2

    def test_wait_runtime_error_propagates(self, tmp_path, fast_timeouts):
        hung = FakeProc(hang=True, wait_exc=RuntimeError("x"))
        with patch(EXEC, exec_mock(hung)), patch("os.killpg"):
            with pytest.raises(RuntimeError, match="x"):
                asyncio.run(_run_git_commit(tmp_path, 2, tmp_path / "x.md", logging.getLogger("t")))

    def test_spawn_oserror_propagates(self, tmp_path):
        with patch(EXEC, AsyncMock(side_effect=OSError("no git"))):
            with pytest.raises(OSError):
                asyncio.run(_run_git_commit(tmp_path, 2, tmp_path / "x.md", logging.getLogger("t")))


async def _instant_timeout_wait_for(aw, timeout):
    if timeout == foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS:
        aw.close() if hasattr(aw, "close") else None
        raise asyncio.TimeoutError()
    return await aw


class TestRunGitAmend:
    def test_two_exec_calls(self, tmp_path):
        mock = exec_mock(FakeProc(), FakeProc())
        with patch(EXEC, mock):
            assert asyncio.run(_run_git_amend(tmp_path, logging.getLogger("t"))) == 0
        assert [c.args for c in mock.call_args_list] == [
            ("git", "add", "."),
            ("git", "commit", "--amend", "--no-edit"),
        ]
        for call in mock.call_args_list:
            assert call.kwargs["start_new_session"] is True
            assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL

    def test_amend_failure_returns_rc(self, tmp_path, caplog):
        mock = exec_mock(FakeProc(), FakeProc(rc=3, stderr=b"boom"))
        with caplog.at_level(logging.ERROR), patch(EXEC, mock):
            assert asyncio.run(_run_git_amend(tmp_path, logging.getLogger("t"))) == 3
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [f"git commit --amend exited 3 in {tmp_path}. stderr_tail='boom'"]

    def test_add_failure_skips_amend_and_uses_passed_logger(self, tmp_path, caplog):
        mock = exec_mock(FakeProc(rc=128, stderr=b"nope"))
        with caplog.at_level(logging.ERROR), patch(EXEC, mock):
            rc = asyncio.run(_run_git_amend(tmp_path, logging.getLogger("some.other.logger")))
        assert rc == 128
        assert mock.call_count == 1
        records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(records) == 1
        assert all(r.name == "some.other.logger" for r in records)
        assert records[0].getMessage() == (
            f"git add exited 128 in {tmp_path} — skipping the amend. stderr_tail='nope'"
        )

    @pytest.mark.parametrize("hung_call", ["add", "commit"])
    def test_bounded_timeout_kills_and_returns_124(self, tmp_path, caplog, fast_timeouts, hung_call):
        hung = FakeProc(hang=True)
        procs = [hung] if hung_call == "add" else [FakeProc(), hung]
        mock = exec_mock(*procs)
        with caplog.at_level(logging.ERROR), patch(EXEC, mock), patch("os.killpg") as killpg:
            assert asyncio.run(_run_git_amend(tmp_path, logging.getLogger("t"))) == 124
        assert mock.call_count == len(procs)
        killpg.assert_called_once_with(hung.pid, signal.SIGKILL)
        assert hung.wait_calls == 1
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        what = "git add" if hung_call == "add" else "git commit --amend"
        assert errors == [f"{what} timed out after 0.05s in {tmp_path} — killed."]

    def test_spawn_oserror_propagates(self, tmp_path):
        with patch(EXEC, AsyncMock(side_effect=OSError("no git"))):
            with pytest.raises(OSError):
                asyncio.run(_run_git_amend(tmp_path, logging.getLogger("t")))


class TestRunGitIntentToAdd:
    def test_argv_and_kwargs(self, tmp_path):
        mock = exec_mock(FakeProc())
        with patch(EXEC, mock):
            assert asyncio.run(_run_git_intent_to_add(tmp_path, logging.getLogger("t"))) == 0
        assert mock.call_count == 1
        call = mock.call_args
        assert call.args == ("git", "add", "--intent-to-add", ".")
        assert call.kwargs["start_new_session"] is True
        assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert call.kwargs["cwd"] == str(tmp_path)

    def test_nonzero_exit_warns_through_passed_logger(self, tmp_path, caplog):
        with caplog.at_level(logging.WARNING), patch(EXEC, exec_mock(FakeProc(rc=128, stderr=b"fatal \xff"))):
            rc = asyncio.run(_run_git_intent_to_add(tmp_path, logging.getLogger("passed.logger")))
        assert rc == 128
        records = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].name == "passed.logger"
        assert records[0].getMessage() == (
            f"git add --intent-to-add exited 128 in {tmp_path} — Phase 2 runs without it. "
            f"stderr_tail='fatal {REPLACEMENT}'"
        )

    def test_timeout_returns_124(self, tmp_path, caplog, fast_timeouts):
        hung = FakeProc(hang=True)
        with caplog.at_level(logging.WARNING), patch(EXEC, exec_mock(hung)), patch("os.killpg") as killpg:
            rc = asyncio.run(_run_git_intent_to_add(tmp_path, logging.getLogger("t")))
        assert rc == 124
        killpg.assert_called_once_with(hung.pid, signal.SIGKILL)
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [
            f"git add --intent-to-add timed out after 0.05s in {tmp_path} — killed."
        ]

    def test_spawn_oserror_propagates(self, tmp_path):
        with patch(EXEC, AsyncMock(side_effect=OSError("no git"))):
            with pytest.raises(OSError):
                asyncio.run(_run_git_intent_to_add(tmp_path, logging.getLogger("t")))

    def test_real_repo(self, tmp_path):
        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=tmp_path, capture_output=True, text=True, timeout=10, check=True
            ).stdout

        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        git("config", "commit.gpgsign", "false")
        (tmp_path / "old.txt").write_text("old\n")
        (tmp_path / ".gitignore").write_text("ignored.txt\n")
        git("add", ".")
        git("commit", "-q", "-m", "init")
        head = git("rev-parse", "HEAD")
        (tmp_path / "new.py").write_text("print('new')\n")
        (tmp_path / "ignored.txt").write_text("secret\n")

        assert asyncio.run(_run_git_intent_to_add(tmp_path, logging.getLogger("t"))) == 0
        files = git("ls-files").split()
        assert "new.py" in files
        assert "ignored.txt" not in files
        assert "+print('new')" in git("diff")
        assert git("rev-parse", "HEAD") == head

        spec = tmp_path / "MILESTONE_9.md"  # untracked; committed along with new.py
        spec.write_text("### Milestone 9: Real\n")
        rc, subject = asyncio.run(_run_git_commit(tmp_path, 9, spec, logging.getLogger("t")))
        assert (rc, subject) == (0, "feat: MILESTONE_9 - Real")
        assert git("show", "HEAD:new.py") == "print('new')\n"
        assert git("status", "--porcelain") == ""


class TestVerifyCanonicalCommit:
    def test_runs_in_project_path(self, tmp_path):
        mock = exec_mock(FakeProc(stdout=b"feat: MILESTONE_1"))
        with patch(EXEC, mock):
            assert asyncio.run(_verify_canonical_commit(tmp_path, 1)) == (True, "feat: MILESTONE_1")
        assert mock.call_args.args == ("git", "log", "-1", "--pretty=format:%s")
        assert mock.call_args.kwargs["cwd"] == str(tmp_path)

    def test_timeout(self, tmp_path, fast_timeouts):
        with patch(EXEC, exec_mock(FakeProc(hang=True))), patch("os.killpg"):
            ok, detail = asyncio.run(_verify_canonical_commit(tmp_path, 1))
        assert ok is False
        assert detail == f"git log timed out after 0.05s in {tmp_path}"
        assert "could not be started" not in detail

    def test_oserror(self, tmp_path):
        exc = OSError("no git")
        with patch(EXEC, AsyncMock(side_effect=exc)):
            assert asyncio.run(_verify_canonical_commit(tmp_path, 1)) == (
                False,
                f"git log could not be started: {exc!r}",
            )

    def test_nonzero_exit(self, tmp_path):
        with patch(EXEC, exec_mock(FakeProc(rc=128, stderr=b"fatal: bad\n"))):
            assert asyncio.run(_verify_canonical_commit(tmp_path, 1)) == (False, "git log exited 128: fatal: bad")

    @pytest.mark.parametrize(
        "subject,number,expected",
        [
            (b"feat: MILESTONE_1", 1, True),
            (b"feat: MILESTONE_1 - Foundation\n", 1, True),
            (b"feat: MILESTONE_10 - Add scope detection", 1, False),
            (b"feat: MILESTONE_24 - x", 2, False),
            (b"feat: MILESTONE_1: Add scope", 1, False),
            (b"feat: MILESTONE_1\tx", 1, False),
            (b"feat: M1", 1, False),
            (b"feat: [Milestone Title]", 1, False),
            (b"feat(milestone): 1", 1, False),
            (b"[milestone-1] feat: x", 1, False),
        ],
    )
    def test_canonical_commit_gate_match(self, tmp_path, subject, number, expected):
        with patch(EXEC, exec_mock(FakeProc(stdout=subject))):
            matched, head = asyncio.run(_verify_canonical_commit(tmp_path, number))
        assert matched is expected
        assert head == subject.decode().strip()

    def test_stdout_decodes_with_replacement(self, tmp_path):
        with patch(EXEC, exec_mock(FakeProc(stdout=b"feat: MILESTONE_1 - caf\xe9\n"))):
            assert asyncio.run(_verify_canonical_commit(tmp_path, 1)) == (
                True,
                f"feat: MILESTONE_1 - caf{REPLACEMENT}",
            )

    def test_cancellation_before_process_exists(self, tmp_path):
        with patch(EXEC, AsyncMock(side_effect=asyncio.CancelledError)), patch("os.killpg") as killpg:
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(_verify_canonical_commit(tmp_path, 1))
        killpg.assert_not_called()


def _fake_git_dir(tmp_path: Path) -> tuple[Path, Path]:
    """A `git` on PATH that backgrounds a grandchild holding the pipes, then hangs."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pidfile = tmp_path / "grandchild.pid"
    script = bindir / "git"
    script.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n")
    script.chmod(0o755)
    return bindir, pidfile


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_dead(pid: int, limit: float = 3.0) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


class TestProcessGroupDiscipline:
    def test_a_git_hang_held_by_a_grandchild_is_bounded(self, tmp_path, monkeypatch):
        bindir, pidfile = _fake_git_dir(tmp_path)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 1)
        start = time.monotonic()
        rc = asyncio.run(_run_git_amend(tmp_path, logging.getLogger("t")))
        elapsed = time.monotonic() - start
        assert rc == 124
        assert elapsed < 0.5 + 1 + 2
        assert _wait_dead(int(pidfile.read_text().strip()))

    @pytest.mark.parametrize("which", ["amend", "verify"])
    def test_cancellation_kills_group_and_reraises(self, tmp_path, monkeypatch, which):
        bindir, pidfile = _fake_git_dir(tmp_path)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

        async def scenario():
            if which == "amend":
                coro = _run_git_amend(tmp_path, logging.getLogger("t"))
            else:
                coro = _verify_canonical_commit(tmp_path, 1)
            task = asyncio.ensure_future(coro)
            for _ in range(100):
                if pidfile.exists() and pidfile.read_text().strip():
                    break
                await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(scenario())
        assert _wait_dead(int(pidfile.read_text().strip()))
