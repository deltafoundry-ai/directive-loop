"""Tests for the Foreman engine git helpers (M24)."""

import asyncio
import logging
import os
import shutil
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

REPL = "\N{REPLACEMENT CHARACTER}"


# --------------------------------------------------------------------------- helpers


class FakeProc:
    def __init__(self, pid=4242, returncode=0, stdout=b"", stderr=b"", hang=False, wait_hangs=False):
        self.pid = pid
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._hang = hang
        self._wait_hangs = wait_hangs
        self.wait_calls = 0

    async def communicate(self):
        if self._hang:
            await asyncio.sleep(3600)
        return self._stdout, self._stderr

    async def wait(self):
        self.wait_calls += 1
        if self._wait_hangs:
            await asyncio.sleep(3600)
        return self.returncode


class FakeExec:
    """Stand-in for asyncio.create_subprocess_exec: a queue of procs, a log of calls."""

    def __init__(self, monkeypatch, procs):
        self.procs = list(procs)
        self.calls: list = []
        self.spawned: list = []
        monkeypatch.setattr(asyncio, "create_subprocess_exec", self)

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        proc = self.procs.pop(0)
        if isinstance(proc, BaseException):
            raise proc
        self.spawned.append(proc)
        return proc

    @property
    def argvs(self):
        return [args for args, _ in self.calls]


class KillRecorder:
    def __init__(self, monkeypatch, raises=None):
        self.calls: list = []
        self.raises = raises

        def fake_killpg(pid, sig):
            self.calls.append((pid, sig))
            if self.raises is not None:
                raise self.raises

        monkeypatch.setattr(os, "killpg", fake_killpg)


@pytest.fixture
def fast_timeouts(monkeypatch):
    monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.2)


def _spec(tmp_path: Path, text: str | bytes, name: str = "MILESTONE_1.md") -> Path:
    path = tmp_path / name
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


# --------------------------------------------------------------------------- constants


class TestMilestoneConstants:
    def test_values(self):
        assert _GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
        assert _GIT_REAP_TIMEOUT_SECONDS == 2
        assert _GIT_TIMEOUT_RETURNCODE == 124
        assert _COMMIT_TITLE_MAX_CHARS == 60
        assert _PHASE_LOG_TAIL_CHARS == 500

    def test_tail(self):
        assert _tail(None, 5) == ""
        assert _tail("abcdefgh", 3) == "fgh"
        assert _tail("ab", 5) == "ab"


# --------------------------------------------------------------------------- title


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        [
            "## Milestone 1: Title",
            "### Milestone 1 - Title",
            "#### Milestone 1 — Title",
            "### Milestone 12:Title",
        ],
    )
    def test_valid_headings(self, tmp_path, heading):
        spec = _spec(tmp_path, f"{heading}\n\n**Objective:** x\n")
        assert _milestone_title(spec) == "Title"

    @pytest.mark.parametrize("heading", ["# Milestone 7: X", "##### Milestone 7: X"])
    def test_non_heading_forms_yield_none(self, tmp_path, heading):
        assert _milestone_title(_spec(tmp_path, f"{heading}\n")) is None

    @pytest.mark.parametrize(
        "text",
        ["### Milestone 13: \n**Objective:** do x\n", "### Milestone 13:\n\n## Next\n"],
    )
    def test_titleless_heading_yields_none_never_next_line(self, tmp_path, text):
        assert _milestone_title(_spec(tmp_path, text)) is None

    def test_non_utf8_spec_yields_none(self, tmp_path):
        assert _milestone_title(_spec(tmp_path, b"### Milestone 3: Title \xff\n")) is None

    def test_missing_file_yields_none(self, tmp_path):
        assert _milestone_title(tmp_path / "absent.md") is None

    def test_no_heading_yields_none(self, tmp_path):
        assert _milestone_title(_spec(tmp_path, "just prose\n")) is None

    def test_every_backtick_removed(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2: `Foo` and ``ba`r`` baz\n")
        assert _milestone_title(spec) == "Foo and bar baz"

    def test_whitespace_collapsed(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2:   A \t  B   C  \n")
        assert _milestone_title(spec) == "A B C"

    def test_long_title_truncated_to_60(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2: " + "x" * 100 + "\n")
        assert _milestone_title(spec) == "x" * 60

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        spec = _spec(tmp_path, "### Milestone 2: " + "x" * 59 + " more text\n")
        assert _milestone_title(spec) == "x" * 59

    def test_backtick_only_title_yields_none(self, tmp_path):
        assert _milestone_title(_spec(tmp_path, "### Milestone 2: ``\n")) is None


# --------------------------------------------------------------------------- commit


class TestRunGitCommit:
    @pytest.mark.parametrize(
        "text",
        [
            "## Milestone 4: T\n",
            "### Milestone 4 - T\n",
            "#### Milestone 4 — T\n",
            "# Milestone 4: T\n",
            "### Milestone 4:\n**Objective:** x\n",
            "no heading at all\n",
            b"### Milestone 4: T \xff\n",
        ],
    )
    async def test_git_commit_subject_property(self, monkeypatch, tmp_path, text):
        fake = FakeExec(monkeypatch, [FakeProc(), FakeProc()])
        spec = _spec(tmp_path, text)
        rc, subject = await _run_git_commit(tmp_path, 4, spec, logging.getLogger("t"))
        assert rc == 0
        assert subject.startswith("feat: MILESTONE_4")
        assert fake.argvs[1] == ("git", "commit", "-m", subject)

    async def test_missing_spec_gives_bare_prefix(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FakeProc(), FakeProc()])
        rc, subject = await _run_git_commit(
            tmp_path, 3, tmp_path / "absent.md", logging.getLogger("t")
        )
        assert (rc, subject) == (0, "feat: MILESTONE_3")

    async def test_title_in_subject(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FakeProc(), FakeProc()])
        spec = _spec(tmp_path, "### Milestone 5: Foundation\n")
        assert await _run_git_commit(tmp_path, 5, spec, logging.getLogger("t")) == (
            0,
            "feat: MILESTONE_5 - Foundation",
        )

    async def test_non_utf8_spec_gives_bare_subject(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FakeProc(), FakeProc()])
        spec = _spec(tmp_path, b"### Milestone 3: Title \xff\n")
        assert await _run_git_commit(tmp_path, 3, spec, logging.getLogger("t")) == (
            0,
            "feat: MILESTONE_3",
        )

    async def test_two_exec_calls_and_no_allow_empty(self, monkeypatch, tmp_path):
        fake = FakeExec(monkeypatch, [FakeProc(), FakeProc()])
        spec = _spec(tmp_path, "### Milestone 1: Foundation\n")
        rc, subject = await _run_git_commit(tmp_path, 1, spec, logging.getLogger("t"))
        assert rc == 0
        assert fake.argvs == [("git", "add", "."), ("git", "commit", "-m", subject)]
        for args, kwargs in fake.calls:
            assert "--allow-empty" not in args
            assert kwargs["start_new_session"] is True
            assert kwargs["cwd"] == str(tmp_path)
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["stdout"] == asyncio.subprocess.PIPE
            assert kwargs["stderr"] == asyncio.subprocess.PIPE

    async def test_git_add_failure_skips_commit(self, monkeypatch, tmp_path, caplog):
        fake = FakeExec(monkeypatch, [FakeProc(returncode=128, stderr=b"fatal: nope")])
        caplog.set_level(logging.DEBUG)
        result = await _run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", logging.getLogger("t")
        )
        assert result == (128, "feat: MILESTONE_2")
        assert len(fake.calls) == 1
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"git add exited 128 in {tmp_path} — no commit written. stderr_tail='fatal: nope'"
        ]
        assert records[0].levelno == logging.ERROR

    async def test_git_add_stderr_decodes_with_replacement(self, monkeypatch, tmp_path, caplog):
        FakeExec(monkeypatch, [FakeProc(returncode=128, stderr=b"fatal: \xff")])
        rc, subject = await _run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", logging.getLogger("t")
        )
        assert (rc, subject) == (128, "feat: MILESTONE_2")
        assert f"stderr_tail='fatal: {REPL}'" in _errors(caplog)[0].getMessage()

    async def test_git_commit_failure_stdout_decodes_with_replacement(
        self, monkeypatch, tmp_path, caplog
    ):
        FakeExec(monkeypatch, [FakeProc(), FakeProc(returncode=1, stdout=b"out \xff", stderr=b"err")])
        rc, subject = await _run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", logging.getLogger("t")
        )
        assert (rc, subject) == (1, "feat: MILESTONE_2")
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"git commit exited 1 in {tmp_path}. "
            f"stdout_tail='out {REPL}' stderr_tail='err'"
        ]
        assert records[0].levelno == logging.ERROR

    async def test_failure_tail_is_bounded(self, monkeypatch, tmp_path, caplog):
        FakeExec(monkeypatch, [FakeProc(returncode=1, stderr=b"a" * 600 + b"END")])
        await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", logging.getLogger("t"))
        message = _errors(caplog)[0].getMessage()
        assert f"stderr_tail='{'a' * 497}END'" in message

    @pytest.mark.parametrize("hung_call", [0, 1])
    async def test_bounded_timeout_kills_and_returns_124(
        self, monkeypatch, tmp_path, caplog, fast_timeouts, hung_call
    ):
        procs = [FakeProc(pid=777, hang=True)] if hung_call == 0 else [FakeProc(), FakeProc(pid=777, hang=True)]
        fake = FakeExec(monkeypatch, procs)
        kills = KillRecorder(monkeypatch)
        what = "git add" if hung_call == 0 else "git commit"
        spec = _spec(tmp_path, "### Milestone 6: T\n")
        rc, subject = await _run_git_commit(tmp_path, 6, spec, logging.getLogger("t"))
        assert (rc, subject) == (124, "feat: MILESTONE_6 - T")
        assert len(fake.calls) == hung_call + 1
        assert kills.calls == [(777, signal.SIGKILL)]
        assert fake.spawned[-1].wait_calls == 1
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"{what} timed out after {foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {tmp_path} — killed."
        ]
        assert records[0].levelno == logging.ERROR

    async def test_timeout_message_names_ten_seconds(self, monkeypatch, tmp_path, caplog):
        FakeExec(monkeypatch, [FakeProc(hang=True)])
        KillRecorder(monkeypatch)

        async def instant_wait_for(coro, timeout):
            assert timeout in (10, 2)
            coro.close()
            raise asyncio.TimeoutError

        monkeypatch.setattr(asyncio, "wait_for", instant_wait_for)
        rc, _ = await _run_git_commit(tmp_path, 6, tmp_path / "x.md", logging.getLogger("t"))
        assert rc == 124
        assert [r.getMessage() for r in _errors(caplog)] == [
            f"git add timed out after 10s in {tmp_path} — killed."
        ]

    async def test_processlookuperror_is_swallowed_and_reap_still_happens(
        self, monkeypatch, tmp_path, fast_timeouts
    ):
        fake = FakeExec(monkeypatch, [FakeProc(pid=55, hang=True)])
        kills = KillRecorder(monkeypatch, raises=ProcessLookupError())
        rc, _ = await _run_git_commit(tmp_path, 6, tmp_path / "x.md", logging.getLogger("t"))
        assert rc == 124
        assert kills.calls == [(55, signal.SIGKILL)]
        assert fake.spawned[0].wait_calls == 1

    async def test_a_reap_that_never_returns_is_bounded(self, monkeypatch, tmp_path, fast_timeouts):
        FakeExec(monkeypatch, [FakeProc(pid=55, hang=True, wait_hangs=True)])
        KillRecorder(monkeypatch)
        started = time.monotonic()
        rc, _ = await _run_git_commit(tmp_path, 6, tmp_path / "x.md", logging.getLogger("t"))
        assert rc == 124
        assert time.monotonic() - started < 3

    async def test_spawn_oserror_propagates(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FileNotFoundError("git")])
        with pytest.raises(FileNotFoundError):
            await _run_git_commit(tmp_path, 1, tmp_path / "x.md", logging.getLogger("t"))

    async def test_second_spawn_oserror_propagates(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FakeProc(), PermissionError("git")])
        with pytest.raises(PermissionError):
            await _run_git_commit(tmp_path, 1, tmp_path / "x.md", logging.getLogger("t"))

    async def test_no_shell_is_used(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FakeProc(), FakeProc()])

        async def boom(*a, **k):
            raise AssertionError("shell used")

        monkeypatch.setattr(asyncio, "create_subprocess_shell", boom)
        await _run_git_commit(tmp_path, 1, tmp_path / "x.md", logging.getLogger("t"))


# --------------------------------------------------------------------------- intent-to-add


class TestRunGitIntentToAdd:
    async def test_single_exec_call(self, monkeypatch, tmp_path):
        fake = FakeExec(monkeypatch, [FakeProc()])
        assert await _run_git_intent_to_add(tmp_path, logging.getLogger("t")) == 0
        assert fake.argvs == [("git", "add", "--intent-to-add", ".")]
        kwargs = fake.calls[0][1]
        assert kwargs["start_new_session"] is True
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL

    async def test_timeout_kills_and_returns_124(self, monkeypatch, tmp_path, caplog, fast_timeouts):
        fake = FakeExec(monkeypatch, [FakeProc(pid=88, hang=True)])
        kills = KillRecorder(monkeypatch)
        assert await _run_git_intent_to_add(tmp_path, logging.getLogger("t")) == 124
        assert kills.calls == [(88, signal.SIGKILL)]
        assert fake.spawned[0].wait_calls == 1
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"git add --intent-to-add timed out after {foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS}s "
            f"in {tmp_path} — killed."
        ]
        assert records[0].levelno == logging.ERROR

    async def test_nonzero_exit_warns_through_passed_logger(self, monkeypatch, tmp_path, caplog):
        FakeExec(monkeypatch, [FakeProc(returncode=128, stderr=b"fatal \xff")])
        rc = await _run_git_intent_to_add(tmp_path, logging.getLogger("some.other.logger"))
        assert rc == 128
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"git add --intent-to-add exited 128 in {tmp_path} — Phase 2 runs without it. "
            f"stderr_tail='fatal {REPL}'"
        ]
        assert records[0].levelno == logging.WARNING
        assert records[0].name == "some.other.logger"

    async def test_spawn_oserror_propagates(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FileNotFoundError("git")])
        with pytest.raises(FileNotFoundError):
            await _run_git_intent_to_add(tmp_path, logging.getLogger("t"))

    @pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
    async def test_real_repository(self, tmp_path):
        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=tmp_path, capture_output=True, text=True, timeout=10, check=True
            ).stdout

        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "T")
        git("config", "commit.gpgsign", "false")
        (tmp_path / ".gitignore").write_text("ignored.txt\n")
        (tmp_path / "old.py").write_text("old\n")
        git("add", ".")
        git("commit", "-q", "-m", "init")
        head_before = git("rev-parse", "HEAD")

        (tmp_path / "new.py").write_text("print('new')\n")
        (tmp_path / "ignored.txt").write_text("secret\n")
        spec_dir = tmp_path.parent / f"{tmp_path.name}_spec"
        spec_dir.mkdir()
        spec = _spec(spec_dir, "### Milestone 1: Real\n")

        log = logging.getLogger("t")
        assert await _run_git_intent_to_add(tmp_path, log) == 0
        listed = git("ls-files").split()
        assert "new.py" in listed
        assert "ignored.txt" not in listed
        assert "print('new')" in git("diff")
        # intent-to-add only: the content is not staged
        assert "print('new')" not in git("diff", "--cached")
        assert git("rev-parse", "HEAD") == head_before

        rc, subject = await _run_git_commit(tmp_path, 1, spec, log)
        assert (rc, subject) == (0, "feat: MILESTONE_1 - Real")
        assert git("show", "HEAD:new.py") == "print('new')\n"
        assert "ignored.txt" not in git("ls-tree", "-r", "--name-only", "HEAD")
        assert await _verify_canonical_commit(tmp_path, 1) == (True, subject)


# --------------------------------------------------------------------------- verify


class TestVerifyCanonicalCommit:
    @pytest.mark.parametrize(
        "head,milestone,expected",
        [
            ("feat: MILESTONE_1", 1, True),
            ("feat: MILESTONE_1 - Foundation", 1, True),
            ("feat: MILESTONE_1 - Foundation\n", 1, True),
            ("feat: MILESTONE_1: Add scope", 1, False),
            ("feat: MILESTONE_1\tx", 1, False),
            ("feat: MILESTONE_24 - x", 2, False),
            ("feat: MILESTONE_2", 24, False),
            ("feat: M1", 1, False),
            ("feat(milestone): 1", 1, False),
            ("[milestone-1] feat: x", 1, False),
        ],
    )
    async def test_canonical_commit_gate_match(self, monkeypatch, tmp_path, head, milestone, expected):
        fake = FakeExec(monkeypatch, [FakeProc(stdout=head.encode())])
        matched, subject = await _verify_canonical_commit(tmp_path, milestone)
        assert matched is expected
        assert subject == head.strip()
        assert fake.argvs == [("git", "log", "-1", "--pretty=format:%s")]
        kwargs = fake.calls[0][1]
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL

    async def test_subject_decodes_with_replacement(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FakeProc(stdout=b"feat: MILESTONE_1 - caf\xe9\n")])
        assert await _verify_canonical_commit(tmp_path, 1) == (
            True,
            f"feat: MILESTONE_1 - caf{REPL}",
        )

    async def test_timeout(self, monkeypatch, tmp_path, fast_timeouts):
        fake = FakeExec(monkeypatch, [FakeProc(pid=9, hang=True)])
        kills = KillRecorder(monkeypatch)
        matched, detail = await _verify_canonical_commit(tmp_path, 1)
        assert matched is False
        assert detail == (
            f"git log timed out after {foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {tmp_path}"
        )
        assert "could not be started" not in detail
        assert "killed" not in detail
        assert kills.calls == [(9, signal.SIGKILL)]
        assert fake.spawned[0].wait_calls == 1

    async def test_timeout_message_names_ten_seconds(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FakeProc(hang=True)])
        KillRecorder(monkeypatch)

        async def instant_wait_for(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        monkeypatch.setattr(asyncio, "wait_for", instant_wait_for)
        assert await _verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log timed out after 10s in {tmp_path}",
        )

    async def test_nonzero_exit(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FakeProc(returncode=128, stderr=b"fatal: bad object \xff\n")])
        assert await _verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log exited 128: fatal: bad object {REPL}",
        )

    async def test_oserror(self, monkeypatch, tmp_path):
        exc = FileNotFoundError(2, "no git")
        FakeExec(monkeypatch, [exc])
        assert await _verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log could not be started: {exc!r}",
        )

    def test_timeout_clause_precedes_oserror_clause(self):
        import inspect

        source = inspect.getsource(foreman._verify_canonical_commit)
        assert source.index("except asyncio.TimeoutError") < source.index("except OSError")


# --------------------------------------------------------------------------- amend


class TestRunGitAmend:
    async def test_two_exec_calls(self, monkeypatch, tmp_path):
        fake = FakeExec(monkeypatch, [FakeProc(), FakeProc()])
        assert await _run_git_amend(tmp_path, logging.getLogger("t")) == 0
        assert fake.argvs == [("git", "add", "."), ("git", "commit", "--amend", "--no-edit")]
        for _, kwargs in fake.calls:
            assert kwargs["start_new_session"] is True
            assert kwargs["cwd"] == str(tmp_path)
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL

    async def test_logs_through_the_passed_logger(self, monkeypatch, tmp_path, caplog):
        FakeExec(monkeypatch, [FakeProc(returncode=128, stderr=b"fatal: x")])
        assert await _run_git_amend(tmp_path, logging.getLogger("some.other.logger")) == 128
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"git add exited 128 in {tmp_path} — skipping the amend. stderr_tail='fatal: x'"
        ]
        assert all(r.name == "some.other.logger" and r.levelno == logging.ERROR for r in records)

    async def test_git_add_failure_skips_amend(self, monkeypatch, tmp_path):
        fake = FakeExec(monkeypatch, [FakeProc(returncode=5)])
        assert await _run_git_amend(tmp_path, logging.getLogger("t")) == 5
        assert len(fake.calls) == 1

    async def test_amend_failure_returns_rc(self, monkeypatch, tmp_path, caplog):
        FakeExec(monkeypatch, [FakeProc(), FakeProc(returncode=3, stderr=b"boom")])
        assert await _run_git_amend(tmp_path, logging.getLogger("t")) == 3
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"git commit --amend exited 3 in {tmp_path}. stderr_tail='boom'"
        ]
        assert records[0].levelno == logging.ERROR

    @pytest.mark.parametrize("hung_call", [0, 1])
    async def test_bounded_timeout_kills_and_returns_124(
        self, monkeypatch, tmp_path, caplog, fast_timeouts, hung_call
    ):
        procs = [FakeProc(pid=31, hang=True)] if hung_call == 0 else [FakeProc(), FakeProc(pid=31, hang=True)]
        fake = FakeExec(monkeypatch, procs)
        kills = KillRecorder(monkeypatch)
        what = "git add" if hung_call == 0 else "git commit --amend"
        assert await _run_git_amend(tmp_path, logging.getLogger("t")) == 124
        assert len(fake.calls) == hung_call + 1
        assert kills.calls == [(31, signal.SIGKILL)]
        assert fake.spawned[-1].wait_calls == 1
        records = _errors(caplog)
        assert [r.getMessage() for r in records] == [
            f"{what} timed out after {foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {tmp_path} — killed."
        ]
        assert records[0].levelno == logging.ERROR

    async def test_spawn_oserror_propagates(self, monkeypatch, tmp_path):
        FakeExec(monkeypatch, [FileNotFoundError("git")])
        with pytest.raises(FileNotFoundError):
            await _run_git_amend(tmp_path, logging.getLogger("t"))


# --------------------------------------------------------------------------- process discipline


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie awaiting its (init) reaper still answers kill(0); read its state
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except OSError:
        return True


def _wait_dead(pid: int, limit: float = 5.0) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


@pytest.fixture
def hanging_git(tmp_path, monkeypatch):
    """A fake `git` on PATH that backgrounds a grandchild holding stdout/stderr, then hangs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "grandchild.pid"
    script = bin_dir / "git"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 300 &\n"
        f"echo $! > '{pid_file}'\n"
        "sleep 300\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 1)

    def grandchild_pid() -> int:
        return int(pid_file.read_text().strip())

    return grandchild_pid


@pytest.mark.skipif(not Path("/bin/sh").exists(), reason="needs a POSIX shell")
class TestGitProcessDiscipline:
    async def test_a_git_hang_held_by_a_grandchild_is_bounded(self, tmp_path, hanging_git, caplog):
        workdir = tmp_path / "work"
        workdir.mkdir()
        started = time.monotonic()
        rc = await _run_git_amend(workdir, logging.getLogger("t"))
        elapsed = time.monotonic() - started
        assert rc == 124
        assert elapsed < 5
        assert _wait_dead(hanging_git())

    async def test_cancelling_amend_kills_the_group(self, tmp_path, hanging_git):
        workdir = tmp_path / "work"
        workdir.mkdir()
        task = asyncio.ensure_future(_run_git_amend(workdir, logging.getLogger("t")))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (tmp_path / "grandchild.pid").exists():
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _wait_dead(hanging_git())

    async def test_cancelling_verify_kills_the_group(self, tmp_path, hanging_git):
        workdir = tmp_path / "work"
        workdir.mkdir()
        task = asyncio.ensure_future(_verify_canonical_commit(workdir, 1))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (tmp_path / "grandchild.pid").exists():
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _wait_dead(hanging_git())
