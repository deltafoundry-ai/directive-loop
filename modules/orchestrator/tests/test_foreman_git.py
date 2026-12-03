"""Unit tests for the Foreman engine git helpers (M24, §4.8.8).

Mocked tests fake ``asyncio.create_subprocess_exec`` and ``os.killpg``; the real-subprocess tests
use a fake ``git`` on PATH that leaves a backgrounded grandchild holding the pipes.
"""
import asyncio
import logging
import os
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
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

PID = 424242


class FakeProc:
    def __init__(self, rc=0, stdout=b"", stderr=b"", hang=False, wait_hangs=False, pid=PID):
        self.pid = pid
        self.returncode = rc
        self._stdout = stdout
        self._stderr = stderr
        self._hang = hang
        self._wait_hangs = wait_hangs
        self.wait_calls = 0

    async def communicate(self):
        if self._hang:
            raise asyncio.TimeoutError()
        return (self._stdout, self._stderr)

    async def wait(self):
        self.wait_calls += 1
        if self._wait_hangs:
            await asyncio.sleep(3600)
        return self.returncode


class Harness:
    def __init__(self, monkeypatch, procs=None, spawn_error=None):
        self.procs = list(procs or [])
        self.spawn_error = spawn_error
        self.calls = []
        self.killpg_calls = []
        self.killpg_error = None
        monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", self._exec)
        monkeypatch.setattr(foreman.os, "killpg", self._killpg)

    async def _exec(self, *argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.spawn_error is not None:
            raise self.spawn_error
        return self.procs.pop(0)

    def _killpg(self, pid, sig):
        self.killpg_calls.append((pid, sig))
        if self.killpg_error is not None:
            raise self.killpg_error

    @property
    def argvs(self):
        return [argv for argv, _ in self.calls]


def _write_spec(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "MILESTONE_1.md"
    path.write_text(text, encoding="utf-8")
    return path


def _errors(caplog):
    return [r for r in caplog.records if r.levelno == logging.ERROR]


def _is_dead(pid: int, wait: float = 3.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            if state in ("Z", "X"):
                return True
        except (FileNotFoundError, ProcessLookupError):
            return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


@pytest.fixture
def hanging_git(tmp_path, monkeypatch):
    """A fake ``git`` on PATH that backgrounds a grandchild holding the pipes, then hangs."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pid_file = tmp_path / "grandchild.pid"
    script = bindir / "git"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 300 &\n"
        f'echo $! > "{pid_file}"\n'
        "sleep 300\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return pid_file


def _read_pid(pid_file: Path) -> int:
    return int(pid_file.read_text().strip())


async def _wait_for_pid_file(pid_file: Path) -> int:
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text().strip():
            return _read_pid(pid_file)
        await asyncio.sleep(0.05)
    raise AssertionError("fake git never started")


class TestConstants:
    def test_constants_by_value(self):
        assert _GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
        assert _GIT_REAP_TIMEOUT_SECONDS == 2
        assert _GIT_TIMEOUT_RETURNCODE == 124
        assert _COMMIT_TITLE_MAX_CHARS == 60
        assert _PHASE_LOG_TAIL_CHARS == 500

    def test_tail(self):
        assert _tail(None, 5) == ""
        assert _tail("abcdefgh", 3) == "fgh"
        assert _tail("ab", 5) == "ab"


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        ["## Milestone 1: Title", "### Milestone 1 - Title", "#### Milestone 1 — Title"],
    )
    def test_heading_forms_yield_title(self, tmp_path, heading):
        assert _milestone_title(_write_spec(tmp_path, heading + "\n\nbody\n")) == "Title"

    @pytest.mark.parametrize("heading", ["# Milestone 7: X", "##### Milestone 7: X"])
    def test_other_heading_levels_reject(self, tmp_path, heading):
        assert _milestone_title(_write_spec(tmp_path, heading + "\n")) is None

    @pytest.mark.parametrize(
        "text",
        ["### Milestone 13: \n**Objective:** do x\n", "### Milestone 13:\n\n## Next\n"],
    )
    def test_titleless_heading_is_none(self, tmp_path, text):
        assert _milestone_title(_write_spec(tmp_path, text)) is None

    def test_backticks_are_stripped(self, tmp_path):
        spec = _write_spec(tmp_path, "### Milestone 4: `_compute_scope_map` — Scoping\n")
        assert _milestone_title(spec) == "_compute_scope_map — Scoping"

    def test_internal_whitespace_collapsed(self, tmp_path):
        spec = _write_spec(tmp_path, "### Milestone 4:   A \t  B   C  \n")
        assert _milestone_title(spec) == "A B C"

    def test_non_utf8_spec_returns_none(self, tmp_path):
        path = tmp_path / "MILESTONE_3.md"
        path.write_bytes(b"### Milestone 3: Title \xff\n")
        assert _milestone_title(path) is None

    def test_missing_file_returns_none(self, tmp_path):
        assert _milestone_title(tmp_path / "nope.md") is None

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        title = "a" * 59 + " more text after the cut"
        spec = _write_spec(tmp_path, f"### Milestone 2: {title}\n")
        assert _milestone_title(spec) == "a" * 59

    def test_long_title_truncated_to_60(self, tmp_path):
        spec = _write_spec(tmp_path, "### Milestone 2: " + "b" * 100 + "\n")
        assert _milestone_title(spec) == "b" * 60


class TestRunGitCommit:
    async def test_git_commit_subject_property(self, tmp_path, monkeypatch):
        texts = {
            "h2": "## Milestone 5: Alpha\n",
            "h3": "### Milestone 5 - Beta\n",
            "h4": "#### Milestone 5 — Gamma\n",
            "titleless": "### Milestone 5:\n**Objective:** x\n",
            "noheading": "no heading at all\n",
            "colon_title": "### Milestone 5: Fix: the thing\n",
            "bad_utf8": None,
        }
        for key, text in texts.items():
            path = tmp_path / f"{key}.md"
            if text is None:
                path.write_bytes(b"### Milestone 5: T \xff\n")
            else:
                path.write_text(text, encoding="utf-8")
            h = Harness(monkeypatch, [FakeProc(), FakeProc()])
            rc, subject = await _run_git_commit(tmp_path, 5, path, logging.getLogger("t"))
            assert rc == 0
            assert subject.startswith("feat: MILESTONE_5")
            assert h.argvs[1] == ("git", "commit", "-m", subject)
        missing = tmp_path / "missing.md"
        Harness(monkeypatch, [FakeProc(), FakeProc()])
        rc, subject = await _run_git_commit(tmp_path, 5, missing, logging.getLogger("t"))
        assert (rc, subject) == (0, "feat: MILESTONE_5")

    async def test_subject_with_title(self, tmp_path, monkeypatch):
        Harness(monkeypatch, [FakeProc(), FakeProc()])
        spec = _write_spec(tmp_path, "### Milestone 1: Foundation\n")
        assert await _run_git_commit(tmp_path, 1, spec, logging.getLogger("t")) == (
            0,
            "feat: MILESTONE_1 - Foundation",
        )

    async def test_two_exec_calls_and_no_allow_empty(self, tmp_path, monkeypatch):
        h = Harness(monkeypatch, [FakeProc(), FakeProc()])
        spec = _write_spec(tmp_path, "### Milestone 2: T\n")
        rc, subject = await _run_git_commit(tmp_path, 2, spec, logging.getLogger("t"))
        assert rc == 0
        assert h.argvs == [("git", "add", "."), ("git", "commit", "-m", subject)]
        assert all("--allow-empty" not in argv for argv in h.argvs)
        for _, kwargs in h.calls:
            assert kwargs["start_new_session"] is True
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["cwd"] == str(tmp_path)

    async def test_git_add_failure_skips_commit(self, tmp_path, monkeypatch, caplog):
        h = Harness(monkeypatch, [FakeProc(rc=128, stderr=b"fatal: \xff")])
        spec = tmp_path / "missing.md"
        with caplog.at_level(logging.ERROR):
            result = await _run_git_commit(tmp_path, 2, spec, logging.getLogger("t"))
        assert result == (128, "feat: MILESTONE_2")
        assert len(h.calls) == 1
        messages = [r.getMessage() for r in _errors(caplog)]
        assert messages == [
            f"git add exited 128 in {tmp_path} — no commit written. "
            "stderr_tail='fatal: �'"
        ]

    @pytest.mark.parametrize(
        "hung_index, what, expected_calls",
        [(0, "git add", 1), (1, "git commit", 2)],
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, monkeypatch, caplog, hung_index, what, expected_calls
    ):
        procs = [FakeProc(), FakeProc()]
        procs[hung_index] = FakeProc(hang=True)
        h = Harness(monkeypatch, procs)
        spec = _write_spec(tmp_path, "### Milestone 2: T\n")
        with caplog.at_level(logging.ERROR):
            rc, subject = await _run_git_commit(tmp_path, 2, spec, logging.getLogger("t"))
        assert (rc, subject) == (124, "feat: MILESTONE_2 - T")
        assert len(h.calls) == expected_calls
        assert h.killpg_calls == [(PID, signal.SIGKILL)]
        assert procs[hung_index].wait_calls == 1
        assert [r.getMessage() for r in _errors(caplog)] == [
            f"{what} timed out after 10s in {tmp_path} — killed."
        ]

    async def test_processlookuperror_on_killpg_still_returns_124(self, tmp_path, monkeypatch):
        proc = FakeProc(hang=True)
        h = Harness(monkeypatch, [proc])
        h.killpg_error = ProcessLookupError()
        rc, _ = await _run_git_commit(
            tmp_path, 2, tmp_path / "missing.md", logging.getLogger("t")
        )
        assert rc == 124
        assert h.killpg_calls == [(PID, signal.SIGKILL)]
        assert proc.wait_calls == 1

    async def test_unresponsive_wait_is_bounded(self, tmp_path, monkeypatch):
        monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05)
        proc = FakeProc(hang=True, wait_hangs=True)
        Harness(monkeypatch, [proc])
        start = time.monotonic()
        rc, _ = await _run_git_commit(
            tmp_path, 2, tmp_path / "missing.md", logging.getLogger("t")
        )
        assert rc == 124
        assert time.monotonic() - start < 2

    async def test_spawn_oserror_propagates(self, tmp_path, monkeypatch):
        Harness(monkeypatch, spawn_error=FileNotFoundError("git"))
        with pytest.raises(FileNotFoundError):
            await _run_git_commit(tmp_path, 2, tmp_path / "m.md", logging.getLogger("t"))

    async def test_commit_stdout_decodes_with_replacement(self, tmp_path, monkeypatch, caplog):
        Harness(monkeypatch, [FakeProc(), FakeProc(rc=1, stdout=b"out \xff", stderr=b"err")])
        spec = tmp_path / "missing.md"
        with caplog.at_level(logging.ERROR):
            result = await _run_git_commit(tmp_path, 2, spec, logging.getLogger("t"))
        assert result == (1, "feat: MILESTONE_2")
        assert [r.getMessage() for r in _errors(caplog)] == [
            f"git commit exited 1 in {tmp_path}. stdout_tail='out �' stderr_tail='err'"
        ]

    async def test_a_git_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch, hanging_git
    ):
        monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        start = time.monotonic()
        rc, subject = await _run_git_commit(
            tmp_path, 2, tmp_path / "missing.md", logging.getLogger("t")
        )
        assert rc == 124
        assert subject == "feat: MILESTONE_2"
        assert time.monotonic() - start < 5
        assert _is_dead(_read_pid(hanging_git))


class TestRunGitAmend:
    async def test_amend_failure_returns_rc(self, tmp_path, monkeypatch, caplog):
        h = Harness(monkeypatch, [FakeProc(), FakeProc(rc=3, stderr=b"boom")])
        with caplog.at_level(logging.ERROR):
            rc = await _run_git_amend(tmp_path, logging.getLogger("t"))
        assert rc == 3
        assert h.argvs == [("git", "add", "."), ("git", "commit", "--amend", "--no-edit")]
        assert [r.getMessage() for r in _errors(caplog)] == [
            f"git commit --amend exited 3 in {tmp_path}. stderr_tail='boom'"
        ]

    async def test_success_returns_zero_with_session_kwargs(self, tmp_path, monkeypatch):
        h = Harness(monkeypatch, [FakeProc(), FakeProc()])
        assert await _run_git_amend(tmp_path, logging.getLogger("t")) == 0
        for _, kwargs in h.calls:
            assert kwargs["start_new_session"] is True
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL

    async def test_add_failure_returns_rc_and_skips_amend(self, tmp_path, monkeypatch, caplog):
        h = Harness(monkeypatch, [FakeProc(rc=128, stderr=b"fatal: \xff")])
        with caplog.at_level(logging.ERROR):
            rc = await _run_git_amend(tmp_path, logging.getLogger("some.other.logger"))
        assert rc == 128
        assert len(h.calls) == 1
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"git add exited 128 in {tmp_path} — skipping the amend. stderr_tail='fatal: �'"
        ]
        assert all(r.name == "some.other.logger" for r in records)

    @pytest.mark.parametrize(
        "hung_index, what, expected_calls",
        [(0, "git add", 1), (1, "git commit --amend", 2)],
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, monkeypatch, caplog, hung_index, what, expected_calls
    ):
        procs = [FakeProc(), FakeProc()]
        procs[hung_index] = FakeProc(hang=True)
        h = Harness(monkeypatch, procs)
        with caplog.at_level(logging.ERROR):
            rc = await _run_git_amend(tmp_path, logging.getLogger("t"))
        assert rc == 124
        assert len(h.calls) == expected_calls
        assert h.killpg_calls == [(PID, signal.SIGKILL)]
        assert procs[hung_index].wait_calls == 1
        assert [r.getMessage() for r in _errors(caplog)] == [
            f"{what} timed out after 10s in {tmp_path} — killed."
        ]

    async def test_spawn_oserror_propagates(self, tmp_path, monkeypatch):
        Harness(monkeypatch, spawn_error=FileNotFoundError("git"))
        with pytest.raises(FileNotFoundError):
            await _run_git_amend(tmp_path, logging.getLogger("t"))

    async def test_cancellation_kills_group_and_reraises(
        self, tmp_path, monkeypatch, hanging_git
    ):
        task = asyncio.ensure_future(_run_git_amend(tmp_path, logging.getLogger("t")))
        pid = await _wait_for_pid_file(hanging_git)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _is_dead(pid)

    async def test_cancellation_logs_nothing(self, tmp_path, monkeypatch, caplog):
        proc = FakeProc()

        async def never():
            await asyncio.sleep(3600)

        proc.communicate = never
        h = Harness(monkeypatch, [proc])
        with caplog.at_level(logging.DEBUG):
            task = asyncio.ensure_future(_run_git_amend(tmp_path, logging.getLogger("t")))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert h.killpg_calls == [(PID, signal.SIGKILL)]
        assert proc.wait_calls == 1
        assert caplog.records == []


class TestRunGitIntentToAdd:
    async def test_single_exec_call(self, tmp_path, monkeypatch):
        h = Harness(monkeypatch, [FakeProc()])
        assert await _run_git_intent_to_add(tmp_path, logging.getLogger("t")) == 0
        assert h.argvs == [("git", "add", "--intent-to-add", ".")]
        kwargs = h.calls[0][1]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["start_new_session"] is True

    async def test_non_zero_exit_warns_through_passed_logger(self, tmp_path, monkeypatch, caplog):
        Harness(monkeypatch, [FakeProc(rc=128, stderr=b"fatal \xff")])
        with caplog.at_level(logging.DEBUG):
            rc = await _run_git_intent_to_add(tmp_path, logging.getLogger("some.other.logger"))
        assert rc == 128
        assert [(r.levelno, r.name, r.getMessage()) for r in caplog.records] == [
            (
                logging.WARNING,
                "some.other.logger",
                f"git add --intent-to-add exited 128 in {tmp_path} — Phase 2 runs without it. "
                "stderr_tail='fatal �'",
            )
        ]

    async def test_timeout(self, tmp_path, monkeypatch, caplog):
        proc = FakeProc(hang=True)
        h = Harness(monkeypatch, [proc])
        with caplog.at_level(logging.DEBUG):
            rc = await _run_git_intent_to_add(tmp_path, logging.getLogger("t"))
        assert rc == 124
        assert h.killpg_calls == [(PID, signal.SIGKILL)]
        assert proc.wait_calls == 1
        assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
            (
                logging.ERROR,
                f"git add --intent-to-add timed out after 10s in {tmp_path} — killed.",
            )
        ]

    async def test_spawn_oserror_propagates(self, tmp_path, monkeypatch):
        Harness(monkeypatch, spawn_error=FileNotFoundError("git"))
        with pytest.raises(FileNotFoundError):
            await _run_git_intent_to_add(tmp_path, logging.getLogger("t"))

    async def test_cancellation_kills_group_and_reraises(
        self, tmp_path, monkeypatch, hanging_git
    ):
        task = asyncio.ensure_future(_run_git_intent_to_add(tmp_path, logging.getLogger("t")))
        pid = await _wait_for_pid_file(hanging_git)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _is_dead(pid)

    async def test_real_repository_integration(self, tmp_path):
        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=tmp_path, capture_output=True, text=True, timeout=10, check=True
            ).stdout

        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "T")
        git("config", "commit.gpgsign", "false")
        (tmp_path / "base.txt").write_text("base\n")
        (tmp_path / ".gitignore").write_text("ignored.txt\n")
        git("add", ".")
        git("commit", "-q", "-m", "init")
        head_before = git("rev-parse", "HEAD")
        (tmp_path / "new.py").write_text("print('hello')\n")
        (tmp_path / "ignored.txt").write_text("secret\n")

        assert await _run_git_intent_to_add(tmp_path, logging.getLogger("t")) == 0

        listed = git("ls-files").split()
        assert "new.py" in listed
        assert "ignored.txt" not in listed
        assert "+print('hello')" in git("diff")
        assert git("rev-parse", "HEAD") == head_before

        spec = tmp_path / "missing.md"
        rc, subject = await _run_git_commit(tmp_path, 1, spec, logging.getLogger("t"))
        assert (rc, subject) == (0, "feat: MILESTONE_1")
        assert git("log", "-1", "--pretty=format:%s") == "feat: MILESTONE_1"
        assert git("show", "HEAD:new.py") == "print('hello')\n"


class TestVerifyCanonicalCommit:
    @pytest.mark.parametrize(
        "number, head, expected",
        [
            (1, b"feat: MILESTONE_1", True),
            (1, b"feat: MILESTONE_1 - Foundation\n", True),
            (1, b"feat: MILESTONE_10 - Add scope detection", False),
            (1, b"feat: MILESTONE_1: Add scope", False),
            (1, b"feat: MILESTONE_1\tx", False),
            (2, b"feat: MILESTONE_24 - x", False),
        ],
    )
    async def test_canonical_commit_gate_match(self, tmp_path, monkeypatch, number, head, expected):
        h = Harness(monkeypatch, [FakeProc(stdout=head)])
        result = await _verify_canonical_commit(tmp_path, number)
        assert result == (expected, head.decode().strip())
        assert h.argvs == [("git", "log", "-1", "--pretty=format:%s")]
        kwargs = h.calls[0][1]
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["cwd"] == str(tmp_path)

    async def test_non_zero_exit(self, tmp_path, monkeypatch):
        Harness(monkeypatch, [FakeProc(rc=128, stderr=b"  fatal: bad \n")])
        assert await _verify_canonical_commit(tmp_path, 1) == (
            False,
            "git log exited 128: fatal: bad",
        )

    async def test_timeout(self, tmp_path, monkeypatch):
        proc = FakeProc(hang=True)
        h = Harness(monkeypatch, [proc])
        ok, detail = await _verify_canonical_commit(tmp_path, 1)
        assert (ok, detail) == (False, f"git log timed out after 10s in {tmp_path}")
        assert "could not be started" not in detail
        assert h.killpg_calls == [(PID, signal.SIGKILL)]
        assert proc.wait_calls == 1

    async def test_oserror(self, tmp_path, monkeypatch):
        exc = FileNotFoundError(2, "No such file")
        Harness(monkeypatch, spawn_error=exc)
        assert await _verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log could not be started: {exc!r}",
        )

    async def test_decoded_output_replacement(self, tmp_path, monkeypatch):
        Harness(monkeypatch, [FakeProc(stdout=b"feat: MILESTONE_1 - caf\xe9\n")])
        assert await _verify_canonical_commit(tmp_path, 1) == (
            True,
            "feat: MILESTONE_1 - caf�",
        )

    async def test_cancellation_kills_group_and_reraises(
        self, tmp_path, monkeypatch, hanging_git
    ):
        task = asyncio.ensure_future(_verify_canonical_commit(tmp_path, 1))
        pid = await _wait_for_pid_file(hanging_git)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _is_dead(pid)
