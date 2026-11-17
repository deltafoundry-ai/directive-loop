"""Unit tests for the Foreman engine git helpers (M24).

Most tests fake ``asyncio.create_subprocess_exec`` and ``os.killpg``. The hang and
cancellation tests run a real subprocess: a fake ``git`` on ``PATH`` that backgrounds a
grandchild holding the pipes, so only a process-group kill ends it.
"""

import asyncio
import logging
import os
import signal
import stat
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.orchestrator import foreman
from app.orchestrator.foreman import (
    _COMMIT_TITLE_MAX_CHARS,
    _GIT_REAP_TIMEOUT_SECONDS,
    _GIT_SUBPROCESS_TIMEOUT_SECONDS,
    _GIT_TIMEOUT_RETURNCODE,
    _PHASE_LOG_TAIL_CHARS,
    _milestone_title,
    _run_git_amend,
    _run_git_commit,
    _tail,
    _verify_canonical_commit,
)

PID = 424242


class FakeProc:
    """Stand-in for ``asyncio.subprocess.Process``."""

    def __init__(self, returncode=0, stdout=b"", stderr=b"", hang=False, wait_hangs=False):
        self.pid = PID
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._hang = hang
        self.wait = AsyncMock(side_effect=self._wait_hang if wait_hangs else None)

    @staticmethod
    async def _wait_hang():
        await asyncio.Event().wait()

    async def communicate(self):
        if self._hang:
            raise asyncio.TimeoutError()
        return self._stdout, self._stderr


class FakeExec:
    """Replacement for ``asyncio.create_subprocess_exec`` handing out queued procs."""

    def __init__(self, procs):
        self.procs = list(procs)
        self.calls = []

    async def __call__(self, *argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.procs.pop(0)


@pytest.fixture
def fake_exec(monkeypatch):
    def install(*procs):
        fake = FakeExec(procs)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
        return fake

    return install


@pytest.fixture
def killpg(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(foreman.os, "killpg", mock)
    return mock


@pytest.fixture
def git_logger():
    log = logging.getLogger("test_foreman_git")
    log.setLevel(logging.DEBUG)
    return log


def _errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]


def _spec(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "MILESTONE_1.md"
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- constants


def test_constants_by_value():
    assert _GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
    assert _GIT_REAP_TIMEOUT_SECONDS == 2
    assert _GIT_TIMEOUT_RETURNCODE == 124
    assert _COMMIT_TITLE_MAX_CHARS == 60
    assert _PHASE_LOG_TAIL_CHARS == 500


def test_tail():
    assert _tail(None, 5) == ""
    assert _tail("abcdefgh", 3) == "fgh"
    assert _tail("ab", 5) == "ab"


# --------------------------------------------------------------------------- title


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        ["## Milestone 1: Title", "### Milestone 1 - Title", "#### Milestone 1 — Title"],
    )
    def test_heading_forms_yield_title(self, tmp_path, heading):
        assert _milestone_title(_spec(tmp_path, heading + "\n\n**Objective:** x\n")) == "Title"

    @pytest.mark.parametrize("heading", ["# Milestone 7: X", "##### Milestone 7: X"])
    def test_non_heading_forms_yield_none(self, tmp_path, heading):
        assert _milestone_title(_spec(tmp_path, heading + "\n")) is None

    @pytest.mark.parametrize(
        "text",
        ["### Milestone 13: \n**Objective:** do x\n", "### Milestone 13:\n\n## Next\n"],
    )
    def test_titleless_heading_yields_none(self, tmp_path, text):
        assert _milestone_title(_spec(tmp_path, text)) is None

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        head = "a" * 59
        title = _milestone_title(_spec(tmp_path, f"### Milestone 1: {head} more text here\n"))
        assert title == head

    def test_long_title_truncated_to_limit(self, tmp_path):
        title = _milestone_title(_spec(tmp_path, "### Milestone 1: " + "b" * 200 + "\n"))
        assert title == "b" * _COMMIT_TITLE_MAX_CHARS

    def test_backticks_stripped_everywhere(self, tmp_path):
        title = _milestone_title(
            _spec(tmp_path, "### Milestone 2: `_compute_scope_map` — Scoping\n")
        )
        assert title == "_compute_scope_map — Scoping"

    def test_internal_whitespace_collapsed(self, tmp_path):
        title = _milestone_title(_spec(tmp_path, "### Milestone 2:   a \t  b    c  \n"))
        assert title == "a b c"

    def test_missing_file_yields_none(self, tmp_path):
        assert _milestone_title(tmp_path / "nope.md") is None

    def test_no_heading_yields_none(self, tmp_path):
        assert _milestone_title(_spec(tmp_path, "just prose\n")) is None

    async def test_non_utf8_spec_yields_none_and_bare_subject(
        self, tmp_path, fake_exec, git_logger
    ):
        path = tmp_path / "MILESTONE_3.md"
        path.write_bytes(b"### Milestone 3: Title \xff\n")
        assert _milestone_title(path) is None
        fake = fake_exec(FakeProc(), FakeProc())
        rc, subject = await _run_git_commit(tmp_path, 3, path, git_logger)
        assert (rc, subject) == (0, "feat: MILESTONE_3")
        assert "�" not in fake.calls[1][0][-1]


# --------------------------------------------------------------------------- commit


class TestRunGitCommit:
    @pytest.mark.parametrize(
        "content",
        [
            "## Milestone 5: Alpha\n",
            "### Milestone 5 - Beta\n",
            "#### Milestone 5 — Gamma\n",
            "### Milestone 5: \n**Objective:** x\n",
            "# Milestone 5: Delta\n",
            "no heading at all\n",
            "### Milestone 5: `x` " + "y " * 100 + "\n",
            None,  # missing file
        ],
    )
    async def test_git_commit_subject_property(
        self, tmp_path, fake_exec, git_logger, content
    ):
        path = tmp_path / "MILESTONE_5.md"
        if content is not None:
            path.write_text(content, encoding="utf-8")
        fake_exec(FakeProc(), FakeProc())
        rc, subject = await _run_git_commit(tmp_path, 5, path, git_logger)
        assert rc == 0
        assert subject == "feat: MILESTONE_5" or subject.startswith("feat: MILESTONE_5 - ")
        # The verify gate accepts exactly what the commit helper builds.
        fake_exec(FakeProc(stdout=subject.encode() + b"\n"))
        assert await _verify_canonical_commit(tmp_path, 5) == (True, subject)

    async def test_titled_subject(self, tmp_path, fake_exec, git_logger):
        fake = fake_exec(FakeProc(), FakeProc())
        path = _spec(tmp_path, "### Milestone 1: Foundation\n")
        assert await _run_git_commit(tmp_path, 1, path, git_logger) == (
            0,
            "feat: MILESTONE_1 - Foundation",
        )
        assert fake.calls[1][0][-1] == "feat: MILESTONE_1 - Foundation"

    async def test_two_exec_calls_and_no_allow_empty(self, tmp_path, fake_exec, git_logger):
        fake = fake_exec(FakeProc(), FakeProc())
        path = _spec(tmp_path, "### Milestone 4: Thing\n")
        rc, subject = await _run_git_commit(tmp_path, 4, path, git_logger)
        assert rc == 0
        argvs = [call[0] for call in fake.calls]
        assert argvs == [("git", "add", "."), ("git", "commit", "-m", subject)]
        for argv, kwargs in fake.calls:
            assert "--allow-empty" not in argv
            assert kwargs["start_new_session"] is True
            assert kwargs["cwd"] == str(tmp_path)
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["stdout"] == asyncio.subprocess.PIPE
            assert kwargs["stderr"] == asyncio.subprocess.PIPE

    async def test_git_add_failure_skips_commit(
        self, tmp_path, fake_exec, git_logger, caplog
    ):
        fake = fake_exec(FakeProc(returncode=128, stderr=b"fatal: nope"))
        path = tmp_path / "MILESTONE_2.md"  # missing: bare subject
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            result = await _run_git_commit(tmp_path, 2, path, git_logger)
        assert result == (128, "feat: MILESTONE_2")
        assert len(fake.calls) == 1
        errors = _errors(caplog)
        assert len(errors) == 1 and "no commit written" in errors[0]
        assert "stderr_tail='fatal: nope'" in errors[0]

    async def test_stderr_decodes_with_replacement(
        self, tmp_path, fake_exec, git_logger, caplog
    ):
        fake_exec(FakeProc(returncode=128, stderr=b"fatal: \xff"))
        path = tmp_path / "MILESTONE_2.md"
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            result = await _run_git_commit(tmp_path, 2, path, git_logger)
        assert result == (128, "feat: MILESTONE_2")
        assert "stderr_tail='fatal: �'" in _errors(caplog)[0]

    async def test_commit_failure_stdout_decodes_with_replacement(
        self, tmp_path, fake_exec, git_logger, caplog
    ):
        fake_exec(FakeProc(), FakeProc(returncode=1, stdout=b"out \xff", stderr=b"err"))
        path = tmp_path / "MILESTONE_2.md"
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            result = await _run_git_commit(tmp_path, 2, path, git_logger)
        assert result == (1, "feat: MILESTONE_2")
        errors = _errors(caplog)
        assert len(errors) == 1
        assert errors[0].startswith(f"git commit exited 1 in {tmp_path}.")
        assert "stdout_tail='out �'" in errors[0]
        assert "stderr_tail='err'" in errors[0]

    async def test_log_tails_are_bounded(self, tmp_path, fake_exec, git_logger, caplog):
        fake_exec(FakeProc(returncode=1, stderr=b"x" * 2000))
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            await _run_git_commit(tmp_path, 2, tmp_path / "none.md", git_logger)
        assert "x" * _PHASE_LOG_TAIL_CHARS in _errors(caplog)[0]
        assert "x" * (_PHASE_LOG_TAIL_CHARS + 1) not in _errors(caplog)[0]

    async def test_spawn_oserror_propagates(self, tmp_path, monkeypatch, git_logger):
        async def boom(*a, **k):
            raise OSError("no git")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
        with pytest.raises(OSError, match="no git"):
            await _run_git_commit(tmp_path, 1, tmp_path / "none.md", git_logger)

    @pytest.mark.parametrize(
        "hung_index, calls, what",
        [(0, 1, "git add"), (1, 2, "git commit")],
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, fake_exec, killpg, git_logger, caplog, hung_index, calls, what
    ):
        procs = [FakeProc(), FakeProc()]
        procs[hung_index] = FakeProc(hang=True)
        hung = procs[hung_index]
        fake = fake_exec(*procs)
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            rc, subject = await _run_git_commit(tmp_path, 2, tmp_path / "none.md", git_logger)
        assert rc == 124
        assert subject == "feat: MILESTONE_2"
        assert len(fake.calls) == calls
        killpg.assert_called_once_with(PID, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert _errors(caplog) == [f"{what} timed out after 10s in {tmp_path} — killed."]

    async def test_killpg_processlookuperror_still_returns_124(
        self, tmp_path, fake_exec, killpg, git_logger
    ):
        killpg.side_effect = ProcessLookupError()
        proc = FakeProc(hang=True)
        fake_exec(proc)
        rc, _ = await _run_git_commit(tmp_path, 2, tmp_path / "none.md", git_logger)
        assert rc == 124
        killpg.assert_called_once_with(PID, signal.SIGKILL)
        proc.wait.assert_awaited_once()

    async def test_unresponsive_wait_is_bounded(
        self, tmp_path, fake_exec, killpg, git_logger, monkeypatch
    ):
        monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05)
        fake_exec(FakeProc(hang=True, wait_hangs=True))
        rc, _ = await asyncio.wait_for(
            _run_git_commit(tmp_path, 2, tmp_path / "none.md", git_logger), timeout=5
        )
        assert rc == 124
        killpg.assert_called_once_with(PID, signal.SIGKILL)


# --------------------------------------------------------------------------- amend


class TestRunGitAmend:
    async def test_two_exec_calls(self, tmp_path, fake_exec, git_logger):
        fake = fake_exec(FakeProc(), FakeProc())
        assert await _run_git_amend(tmp_path, git_logger) == 0
        assert [c[0] for c in fake.calls] == [
            ("git", "add", "."),
            ("git", "commit", "--amend", "--no-edit"),
        ]
        for _argv, kwargs in fake.calls:
            assert kwargs["start_new_session"] is True
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["cwd"] == str(tmp_path)

    async def test_amend_failure_returns_rc(self, tmp_path, fake_exec, git_logger, caplog):
        fake_exec(FakeProc(), FakeProc(returncode=3, stderr=b"bad \xff"))
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            assert await _run_git_amend(tmp_path, git_logger) == 3
        errors = _errors(caplog)
        assert len(errors) == 1
        assert errors[0].startswith(f"git commit --amend exited 3 in {tmp_path}.")
        assert "stderr_tail='bad �'" in errors[0]

    async def test_git_add_failure_skips_amend(self, tmp_path, fake_exec, git_logger, caplog):
        fake = fake_exec(FakeProc(returncode=128, stderr=b"fatal"))
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            assert await _run_git_amend(tmp_path, git_logger) == 128
        assert len(fake.calls) == 1
        errors = _errors(caplog)
        assert len(errors) == 1 and "skipping the amend" in errors[0]

    async def test_spawn_oserror_propagates(self, tmp_path, monkeypatch, git_logger):
        async def boom(*a, **k):
            raise OSError("no git")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
        with pytest.raises(OSError, match="no git"):
            await _run_git_amend(tmp_path, git_logger)

    @pytest.mark.parametrize(
        "hung_index, calls, what",
        [(0, 1, "git add"), (1, 2, "git commit --amend")],
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, fake_exec, killpg, git_logger, caplog, hung_index, calls, what
    ):
        procs = [FakeProc(), FakeProc()]
        procs[hung_index] = FakeProc(hang=True)
        hung = procs[hung_index]
        fake = fake_exec(*procs)
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            assert await _run_git_amend(tmp_path, git_logger) == 124
        assert len(fake.calls) == calls
        killpg.assert_called_once_with(PID, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert _errors(caplog) == [f"{what} timed out after 10s in {tmp_path} — killed."]


# --------------------------------------------------------------------------- verify


class TestVerifyCanonicalCommit:
    @pytest.mark.parametrize(
        "subject, milestone, expected",
        [
            (b"feat: MILESTONE_1", 1, True),
            (b"feat: MILESTONE_1 - Foundation\n", 1, True),
            (b"feat: MILESTONE_10 - Add scope detection", 1, False),
            (b"feat: MILESTONE_1: Add scope", 1, False),
            (b"feat: MILESTONE_1\tx", 1, False),
            (b"feat: MILESTONE_24 - x", 2, False),
        ],
    )
    async def test_canonical_commit_gate_match(
        self, tmp_path, fake_exec, subject, milestone, expected
    ):
        fake = fake_exec(FakeProc(stdout=subject))
        matched, head = await _verify_canonical_commit(tmp_path, milestone)
        assert matched is expected
        assert head == subject.decode().strip()
        argv, kwargs = fake.calls[0]
        assert argv == ("git", "log", "-1", "--pretty=format:%s")
        assert kwargs["start_new_session"] is True

    async def test_nonzero_git_log(self, tmp_path, fake_exec):
        fake_exec(FakeProc(returncode=128, stderr=b"  fatal: bad object \xff\n"))
        assert await _verify_canonical_commit(tmp_path, 1) == (
            False,
            "git log exited 128: fatal: bad object �",
        )

    async def test_timeout(self, tmp_path, fake_exec, killpg):
        proc = FakeProc(hang=True)
        fake_exec(proc)
        result = await _verify_canonical_commit(tmp_path, 1)
        assert result == (False, f"git log timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {tmp_path}")
        assert "could not be started" not in result[1]
        killpg.assert_called_once_with(PID, signal.SIGKILL)
        proc.wait.assert_awaited_once()

    async def test_oserror(self, tmp_path, monkeypatch):
        exc = OSError("no git")

        async def boom(*a, **k):
            raise exc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
        assert await _verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log could not be started: {exc!r}",
        )

    async def test_encoding_replacement(self, tmp_path, fake_exec):
        fake_exec(FakeProc(stdout=b"feat: MILESTONE_1 - caf\xe9\n"))
        assert await _verify_canonical_commit(tmp_path, 1) == (
            True,
            "feat: MILESTONE_1 - caf�",
        )


# ------------------------------------------------------ real subprocess: process groups


def _install_fake_git(tmp_path: Path, monkeypatch, *, exit_immediately: bool) -> Path:
    """Put a fake ``git`` first on PATH that backgrounds a pipe-holding grandchild."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pidfile = tmp_path / "grandchild.pid"
    body = "sleep 300 &\necho $! > '%s'\n" % pidfile
    body += "exit 0\n" if exit_immediately else "wait\n"
    script = bindir / "git"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return pidfile


async def _read_pid(pidfile: Path) -> int:
    for _ in range(200):
        if pidfile.exists() and pidfile.read_text().endswith("\n"):
            return int(pidfile.read_text().strip())
        await asyncio.sleep(0.025)
    raise AssertionError("fake git never wrote its grandchild pid")


async def _assert_dead(pid: int) -> None:
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        try:  # a killed orphan nobody reaps lingers as a zombie: still dead
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            if state == "Z":
                return
        except (OSError, IndexError):
            return
        await asyncio.sleep(0.025)
    raise AssertionError(f"grandchild {pid} is still alive")


class TestRealProcessGroups:
    async def test_a_git_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch, git_logger, caplog
    ):
        pidfile = _install_fake_git(tmp_path, monkeypatch, exit_immediately=True)
        monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        loop = asyncio.get_running_loop()
        start = loop.time()
        with caplog.at_level(logging.ERROR, logger=git_logger.name):
            rc, _subject = await _run_git_commit(
                tmp_path, 1, tmp_path / "none.md", git_logger
            )
        elapsed = loop.time() - start
        assert rc == 124
        assert elapsed < 5
        assert _errors(caplog) == [f"git add timed out after 0.5s in {tmp_path} — killed."]
        await _assert_dead(await _read_pid(pidfile))

    async def test_cancelled_amend_kills_group(self, tmp_path, monkeypatch, git_logger):
        pidfile = _install_fake_git(tmp_path, monkeypatch, exit_immediately=False)
        task = asyncio.create_task(_run_git_amend(tmp_path, git_logger))
        pid = await _read_pid(pidfile)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _assert_dead(pid)

    async def test_cancelled_verify_kills_group(self, tmp_path, monkeypatch):
        pidfile = _install_fake_git(tmp_path, monkeypatch, exit_immediately=False)
        task = asyncio.create_task(_verify_canonical_commit(tmp_path, 1))
        pid = await _read_pid(pidfile)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _assert_dead(pid)

    async def test_cancelled_commit_kills_group(self, tmp_path, monkeypatch, git_logger):
        pidfile = _install_fake_git(tmp_path, monkeypatch, exit_immediately=False)
        task = asyncio.create_task(
            _run_git_commit(tmp_path, 1, tmp_path / "none.md", git_logger)
        )
        pid = await _read_pid(pidfile)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _assert_dead(pid)


class TestRealGit:
    async def test_commit_amend_verify_roundtrip(self, tmp_path, monkeypatch, git_logger):
        for key, value in {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }.items():
            monkeypatch.setenv(key, value)
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, timeout=10, check=True)
        (repo / "a.txt").write_text("a")
        spec = _spec(tmp_path, "### Milestone 6: `Real` git\n")

        assert await _run_git_commit(repo, 6, spec, git_logger) == (0, "feat: MILESTONE_6 - Real git")
        assert await _verify_canonical_commit(repo, 6) == (True, "feat: MILESTONE_6 - Real git")

        (repo / "b.txt").write_text("b")
        assert await _run_git_amend(repo, git_logger) == 0
        listed = subprocess.run(
            ["git", "show", "--name-only", "--pretty=format:"],
            cwd=repo, capture_output=True, text=True, timeout=10, check=True,
        ).stdout.split()
        assert sorted(listed) == ["a.txt", "b.txt"]

        # nothing left to commit: git commit exits non-zero and no empty commit is written
        rc, subject = await _run_git_commit(repo, 7, spec, git_logger)
        assert rc != 0
        assert (await _verify_canonical_commit(repo, 7))[0] is False
