"""Unit tests for the Foreman engine git helpers (M24).

Mocked-boundary tests patch ``asyncio.create_subprocess_exec`` with fake processes; the two
real-subprocess tests at the bottom run a fake ``git`` script that backgrounds a grandchild
holding the pipes, to prove the process GROUP is killed.
"""

import asyncio
import logging
import os
import signal
import stat
import time
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _run_git_amend,
    _run_git_commit,
    _milestone_title,
    _verify_canonical_commit,
)

_LOG = logging.getLogger("test_foreman_git")
_REAL_WAIT_FOR = asyncio.wait_for


class FakeProc:
    def __init__(
        self,
        pid=4242,
        returncode=0,
        stdout=b"",
        stderr=b"",
        hang=False,
        wait_hang=False,
    ):
        self.pid = pid
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._hang = hang
        self._wait_hang = wait_hang
        self.wait_calls = 0

    async def communicate(self):
        if self._hang:
            await asyncio.sleep(3600)
        return self._stdout, self._stderr

    async def wait(self):
        self.wait_calls += 1
        if self._wait_hang:
            await asyncio.sleep(3600)
        return self.returncode


class FakeExec:
    """Stand-in for asyncio.create_subprocess_exec returning scripted processes in order."""

    def __init__(self, procs=(), raises=None):
        self.procs = list(procs)
        self.raises = raises
        self.calls = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises is not None:
            raise self.raises
        return self.procs[len(self.calls) - 1]


@pytest.fixture
def fake_exec(monkeypatch):
    def install(procs=(), raises=None):
        fake = FakeExec(procs, raises)
        monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", fake)
        return fake

    return install


@pytest.fixture
def killpg_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(foreman.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    return calls


@pytest.fixture
def fast_wait_for(monkeypatch):
    """Clamp every asyncio.wait_for timeout so a 'hang' resolves in ~50ms, not 10s."""

    async def clamped(aw, timeout=None):
        return await _REAL_WAIT_FOR(aw, timeout=0.05 if timeout is None else min(timeout, 0.05))

    monkeypatch.setattr(foreman.asyncio, "wait_for", clamped)


def _errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]


def _spec(tmp_path, text):
    path = tmp_path / "MILESTONE_1.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_constant_values():
    assert foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
    assert foreman._GIT_REAP_TIMEOUT_SECONDS == 2
    assert foreman._GIT_TIMEOUT_RETURNCODE == 124
    assert foreman._COMMIT_TITLE_MAX_CHARS == 60
    assert foreman._PHASE_LOG_TAIL_CHARS == 500


def test_tail():
    assert foreman._tail("abcdef", 3) == "def"
    assert foreman._tail(None, 3) == ""
    assert foreman._tail("ab", 500) == "ab"


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        [
            "## Milestone 1: Title",
            "### Milestone 1 - Title",
            "#### Milestone 1 — Title",
        ],
    )
    def test_heading_forms_yield_title(self, tmp_path, heading):
        assert _milestone_title(_spec(tmp_path, heading + "\n\nbody\n")) == "Title"

    @pytest.mark.parametrize("heading", ["# Milestone 7: X", "##### Milestone 7: X"])
    def test_non_heading_forms_yield_none(self, tmp_path, heading):
        assert _milestone_title(_spec(tmp_path, heading + "\n")) is None

    @pytest.mark.parametrize(
        "text",
        [
            "### Milestone 13: \n**Objective:** do x\n",
            "### Milestone 13:\n\n## Next\n",
        ],
    )
    def test_titleless_heading_yields_none(self, tmp_path, text):
        assert _milestone_title(_spec(tmp_path, text)) is None

    def test_non_utf8_spec_yields_none(self, tmp_path):
        path = tmp_path / "MILESTONE_3.md"
        path.write_bytes(b"### Milestone 3: Title \xff\n")
        assert _milestone_title(path) is None

    def test_missing_file_yields_none(self, tmp_path):
        assert _milestone_title(tmp_path / "absent.md") is None

    def test_every_backtick_removed(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2: `_compute_scope_map` — Scoping\n")
        assert _milestone_title(spec) == "_compute_scope_map — Scoping"

    def test_inner_backticks_removed_too(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2: a `b` c\n")
        assert _milestone_title(spec) == "a b c"

    def test_whitespace_collapsed(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2:   a \t  b   c  \n")
        assert _milestone_title(spec) == "a b c"

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2: " + "a" * 59 + " more text\n")
        assert _milestone_title(spec) == "a" * 59

    def test_long_title_truncated_to_sixty(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2: " + "a" * 100 + "\n")
        assert _milestone_title(spec) == "a" * 60

    def test_backtick_only_title_yields_none(self, tmp_path):
        assert _milestone_title(_spec(tmp_path, "### Milestone 2: ``\n")) is None


class TestRunGitCommit:
    @pytest.mark.parametrize(
        "text",
        [
            "## Milestone 5: Alpha\n",
            "### Milestone 5 - Beta\n",
            "#### Milestone 5 — Gamma\n",
            "### Milestone 5: `x` " + "w" * 100 + "\n",
            "### Milestone 5: \n**Objective:** x\n",
            "no heading at all\n",
            None,  # missing file
        ],
    )
    async def test_git_commit_subject_property(self, tmp_path, fake_exec, text):
        fake = fake_exec([FakeProc(), FakeProc()])
        spec = tmp_path / "absent.md" if text is None else _spec(tmp_path, text)
        rc, subject = await _run_git_commit(tmp_path, 5, spec, _LOG)
        assert rc == 0
        assert subject.startswith("feat: MILESTONE_5")
        assert subject == fake.calls[1][0][-1]
        # the seam order: the commit's subject passes the §15a gate
        fake_exec([FakeProc(stdout=subject.encode())])
        assert await _verify_canonical_commit(tmp_path, 5) == (True, subject)

    async def test_subject_carries_title(self, tmp_path, fake_exec):
        fake_exec([FakeProc(), FakeProc()])
        spec = _spec(tmp_path, "### Milestone 5: Alpha\n")
        assert await _run_git_commit(tmp_path, 5, spec, _LOG) == (0, "feat: MILESTONE_5 - Alpha")

    async def test_non_utf8_spec_gives_bare_prefix(self, tmp_path, fake_exec):
        fake_exec([FakeProc(), FakeProc()])
        spec = tmp_path / "MILESTONE_3.md"
        spec.write_bytes(b"### Milestone 3: Title \xff\n")
        assert await _run_git_commit(tmp_path, 3, spec, _LOG) == (0, "feat: MILESTONE_3")

    async def test_two_exec_calls_and_no_allow_empty(self, tmp_path, fake_exec):
        fake = fake_exec([FakeProc(), FakeProc()])
        spec = _spec(tmp_path, "### Milestone 1: Foundation\n")
        rc, subject = await _run_git_commit(tmp_path, 1, spec, _LOG)
        assert rc == 0
        assert len(fake.calls) == 2
        assert fake.calls[0][0] == ("git", "add", ".")
        assert fake.calls[1][0] == ("git", "commit", "-m", subject)
        for _args, kwargs in fake.calls:
            assert kwargs["start_new_session"] is True
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["stdout"] == asyncio.subprocess.PIPE
            assert kwargs["stderr"] == asyncio.subprocess.PIPE
            assert kwargs["cwd"] == str(tmp_path)
        assert all("--allow-empty" not in args for args, _ in fake.calls)

    async def test_git_add_failure_skips_commit(self, tmp_path, fake_exec, caplog):
        fake = fake_exec([FakeProc(returncode=128, stderr=b"fatal: nope")])
        missing = tmp_path / "absent.md"
        with caplog.at_level(logging.DEBUG, logger=_LOG.name):
            result = await _run_git_commit(tmp_path, 2, missing, _LOG)
        assert result == (128, "feat: MILESTONE_2")
        assert len(fake.calls) == 1
        assert _errors(caplog) == [
            f"git add exited 128 in {tmp_path} — no commit written. stderr_tail='fatal: nope'"
        ]

    async def test_git_add_stderr_decodes_with_replacement(self, tmp_path, fake_exec, caplog):
        fake_exec([FakeProc(returncode=128, stderr=b"fatal: \xff")])
        with caplog.at_level(logging.DEBUG, logger=_LOG.name):
            result = await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", _LOG)
        assert result == (128, "feat: MILESTONE_2")
        assert "stderr_tail='fatal: �'" in _errors(caplog)[0]

    async def test_git_commit_failure_decodes_with_replacement(self, tmp_path, fake_exec, caplog):
        fake_exec([FakeProc(), FakeProc(returncode=1, stdout=b"out \xff", stderr=b"err")])
        with caplog.at_level(logging.DEBUG, logger=_LOG.name):
            result = await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", _LOG)
        assert result == (1, "feat: MILESTONE_2")
        assert _errors(caplog) == [
            f"git commit exited 1 in {tmp_path}. stdout_tail='out �' stderr_tail='err'"
        ]

    @pytest.mark.parametrize("hung_call", ["git add", "git commit"])
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, fake_exec, killpg_calls, fast_wait_for, caplog, hung_call
    ):
        hung = FakeProc(pid=777, hang=True)
        procs = [hung] if hung_call == "git add" else [FakeProc(), hung]
        fake = fake_exec(procs)
        with caplog.at_level(logging.DEBUG, logger=_LOG.name):
            rc, subject = await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", _LOG)
        assert (rc, subject) == (124, "feat: MILESTONE_2")
        assert len(fake.calls) == len(procs)
        assert killpg_calls == [(777, signal.SIGKILL)]
        assert hung.wait_calls == 1
        assert _errors(caplog) == [
            f"{hung_call} timed out after 10s in {tmp_path} — killed."
        ]

    async def test_killpg_process_lookup_error_is_swallowed(
        self, tmp_path, fake_exec, fast_wait_for, monkeypatch
    ):
        calls = []

        def gone(pid, sig):
            calls.append((pid, sig))
            raise ProcessLookupError

        monkeypatch.setattr(foreman.os, "killpg", gone)
        hung = FakeProc(pid=778, hang=True)
        fake_exec([hung])
        rc, _ = await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", _LOG)
        assert rc == 124
        assert calls == [(778, signal.SIGKILL)]
        assert hung.wait_calls == 1

    async def test_hung_reap_is_bounded(
        self, tmp_path, fake_exec, killpg_calls, fast_wait_for, monkeypatch
    ):
        monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05)
        hung = FakeProc(pid=779, hang=True, wait_hang=True)
        fake_exec([hung])
        started = time.monotonic()
        rc, _ = await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", _LOG)
        assert rc == 124
        assert time.monotonic() - started < 2
        assert hung.wait_calls == 1

    async def test_spawn_oserror_propagates(self, tmp_path, fake_exec):
        fake_exec(raises=OSError("no git"))
        with pytest.raises(OSError, match="no git"):
            await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", _LOG)


class TestRunGitAmend:
    async def test_two_exec_calls_without_shell(self, tmp_path, fake_exec):
        fake = fake_exec([FakeProc(), FakeProc()])
        assert await _run_git_amend(tmp_path, _LOG) == 0
        assert [args for args, _ in fake.calls] == [
            ("git", "add", "."),
            ("git", "commit", "--amend", "--no-edit"),
        ]
        for _args, kwargs in fake.calls:
            assert kwargs["start_new_session"] is True
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["cwd"] == str(tmp_path)

    async def test_amend_failure_returns_rc(self, tmp_path, fake_exec, caplog):
        fake_exec([FakeProc(), FakeProc(returncode=3, stderr=b"boom")])
        with caplog.at_level(logging.DEBUG, logger=_LOG.name):
            assert await _run_git_amend(tmp_path, _LOG) == 3
        assert _errors(caplog) == [
            f"git commit --amend exited 3 in {tmp_path}. stderr_tail='boom'"
        ]

    async def test_git_add_failure_skips_amend(self, tmp_path, fake_exec, caplog):
        fake = fake_exec([FakeProc(returncode=128, stderr=b"fatal")])
        with caplog.at_level(logging.DEBUG, logger=_LOG.name):
            assert await _run_git_amend(tmp_path, _LOG) == 128
        assert len(fake.calls) == 1
        assert _errors(caplog) == [
            f"git add exited 128 in {tmp_path} — skipping the amend. stderr_tail='fatal'"
        ]

    async def test_logs_through_the_passed_logger(self, tmp_path, fake_exec, caplog):
        fake_exec([FakeProc(returncode=128)])
        other = logging.getLogger("some.other.logger")
        with caplog.at_level(logging.DEBUG):
            await _run_git_amend(tmp_path, other)
        assert [r.name for r in caplog.records if r.levelno == logging.ERROR] == [other.name]

    @pytest.mark.parametrize("hung_call", ["git add", "git commit --amend"])
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, fake_exec, killpg_calls, fast_wait_for, caplog, hung_call
    ):
        hung = FakeProc(pid=888, hang=True)
        procs = [hung] if hung_call == "git add" else [FakeProc(), hung]
        fake = fake_exec(procs)
        with caplog.at_level(logging.DEBUG, logger=_LOG.name):
            assert await _run_git_amend(tmp_path, _LOG) == 124
        assert len(fake.calls) == len(procs)
        assert killpg_calls == [(888, signal.SIGKILL)]
        assert hung.wait_calls == 1
        assert _errors(caplog) == [
            f"{hung_call} timed out after 10s in {tmp_path} — killed."
        ]

    async def test_spawn_oserror_propagates(self, tmp_path, fake_exec):
        fake_exec(raises=OSError("no git"))
        with pytest.raises(OSError, match="no git"):
            await _run_git_amend(tmp_path, _LOG)


class TestVerifyCanonicalCommit:
    @pytest.mark.parametrize(
        "milestone, head, expected",
        [
            (1, b"feat: MILESTONE_1", True),
            (1, b"feat: MILESTONE_1 - Foundation\n", True),
            (1, b"feat: MILESTONE_10 - Add scope detection", False),
            (1, b"feat: MILESTONE_1: Add scope", False),
            (1, b"feat: MILESTONE_1\tx", False),
            (2, b"feat: MILESTONE_24 - x", False),
        ],
    )
    async def test_canonical_commit_gate_match(
        self, tmp_path, fake_exec, milestone, head, expected
    ):
        fake = fake_exec([FakeProc(stdout=head)])
        matched, subject = await _verify_canonical_commit(tmp_path, milestone)
        assert matched is expected
        assert subject == head.decode().strip()
        assert fake.calls[0][0] == ("git", "log", "-1", "--pretty=format:%s")
        assert fake.calls[0][1]["start_new_session"] is True
        assert fake.calls[0][1]["cwd"] == str(tmp_path)

    async def test_nonzero_exit(self, tmp_path, fake_exec):
        fake_exec([FakeProc(returncode=128, stderr=b"fatal: bad\n")])
        assert await _verify_canonical_commit(tmp_path, 1) == (False, "git log exited 128: fatal: bad")

    async def test_timeout(self, tmp_path, fake_exec, killpg_calls, fast_wait_for):
        hung = FakeProc(pid=999, hang=True)
        fake_exec([hung])
        result = await _verify_canonical_commit(tmp_path, 1)
        assert result == (False, f"git log timed out after 10s in {tmp_path}")
        assert killpg_calls == [(999, signal.SIGKILL)]
        assert hung.wait_calls == 1

    async def test_oserror(self, tmp_path, fake_exec):
        exc = OSError("no git")
        fake_exec(raises=exc)
        assert await _verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log could not be started: {exc!r}",
        )

    async def test_head_subject_decodes_with_replacement(self, tmp_path, fake_exec):
        fake_exec([FakeProc(stdout=b"feat: MILESTONE_1 - caf\xe9\n")])
        assert await _verify_canonical_commit(tmp_path, 1) == (
            True,
            "feat: MILESTONE_1 - caf�",
        )


# --- Real subprocess: a fake `git` that backgrounds a grandchild holding the pipes ---------------

_FAKE_GIT = """#!/bin/sh
sleep 300 &
echo $! > "$FAKE_GIT_PID_FILE"
sleep 300
"""


@pytest.fixture
def hanging_git(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "git"
    script.write_text(_FAKE_GIT, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    pid_file = tmp_path / "grandchild.pid"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GIT_PID_FILE", str(pid_file))
    workdir = tmp_path / "work"
    workdir.mkdir()
    return workdir, pid_file


async def _grandchild_pid(pid_file: Path) -> int:
    for _ in range(200):
        if pid_file.exists() and pid_file.read_text().strip():
            return int(pid_file.read_text().strip())
        await asyncio.sleep(0.02)
    raise AssertionError("fake git never recorded its grandchild")


def _is_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:  # killed but not yet reaped by init: a zombie is dead
        stat_text = Path(f"/proc/{pid}/stat").read_text()
        return stat_text.rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return False


async def _assert_dies(pid: int):
    for _ in range(100):
        if _is_dead(pid):
            return
        await asyncio.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    raise AssertionError(f"grandchild {pid} survived")


async def test_a_git_hang_held_by_a_grandchild_is_bounded(hanging_git, monkeypatch):
    workdir, pid_file = hanging_git
    monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    rc = await _run_git_amend(workdir, _LOG)
    elapsed = time.monotonic() - started
    assert rc == 124
    assert elapsed < 0.5 + foreman._GIT_REAP_TIMEOUT_SECONDS + 1
    await _assert_dies(await _grandchild_pid(pid_file))


@pytest.mark.parametrize("target", ["amend", "verify"])
async def test_cancelling_a_running_git_helper_kills_the_group(hanging_git, target):
    workdir, pid_file = hanging_git
    if target == "amend":
        task = asyncio.ensure_future(_run_git_amend(workdir, _LOG))
    else:
        task = asyncio.ensure_future(_verify_canonical_commit(workdir, 1))
    grandchild = await _grandchild_pid(pid_file)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _assert_dies(grandchild)
