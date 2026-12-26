import asyncio
import inspect
import logging
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _COMMIT_TITLE_HEADING_RE,
    _GIT_REAP_TIMEOUT_SECONDS,
    _GIT_SUBPROCESS_TIMEOUT_SECONDS,
    _GIT_TIMEOUT_RETURNCODE,
    _milestone_title,
    _run_git_amend,
    _run_git_commit,
    _run_git_intent_to_add,
    _tail,
    _verify_canonical_commit,
)

REPL = "\N{REPLACEMENT CHARACTER}"
TIMEOUT_LINE_TMPL = "{what} timed out after 10s in {path} — killed."


def test_git_subprocess_constants_values():
    assert foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
    assert foreman._GIT_REAP_TIMEOUT_SECONDS == 2
    assert foreman._GIT_TIMEOUT_RETURNCODE == 124
    assert foreman._COMMIT_TITLE_MAX_CHARS == 60
    assert foreman._PHASE_LOG_TAIL_CHARS == 500


def test_heading_regex_uses_raw_em_dash():
    assert "—" in _COMMIT_TITLE_HEADING_RE.pattern
    assert "\\N{EM DASH}" not in _COMMIT_TITLE_HEADING_RE.pattern


def test_tail():
    assert _tail(None, 5) == ""
    assert _tail("abcdefgh", 3) == "fgh"
    assert _tail("ab", 5) == "ab"


# --------------------------------------------------------------------------- fakes


class FakeProc:
    def __init__(self, pid=424242, rc=0, out=b"", err=b"", hang=False, wait_hangs=False):
        self.pid = pid
        self.returncode = rc
        self._out = out
        self._err = err
        self._hang = hang
        self._wait_hangs = wait_hangs
        self.wait_calls = 0

    async def communicate(self):
        if self._hang:
            await asyncio.sleep(3600)
        return self._out, self._err

    async def wait(self):
        self.wait_calls += 1
        if self._wait_hangs:
            await asyncio.sleep(3600)
        return self.returncode


class ExecRecorder:
    def __init__(self, procs):
        self.procs = list(procs)
        self.calls: list[tuple[tuple, dict]] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.procs[len(self.calls) - 1]


@pytest.fixture
def killpg(monkeypatch):
    calls = []

    def fake(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr(foreman.os, "killpg", fake)
    return calls


@pytest.fixture
def fast_timeout(monkeypatch):
    monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.05)


def install(monkeypatch, procs) -> ExecRecorder:
    rec = ExecRecorder(procs)
    monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", rec)
    return rec


def make_logger(name="test.foreman.git"):
    return logging.getLogger(name)


def error_messages(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def timeout_line(what, path, seconds=0.05):
    return f"{what} timed out after {seconds}s in {path} — killed."


# --------------------------------------------------------------------------- _milestone_title


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        ["## Milestone 1: Title", "### Milestone 1 - Title", "#### Milestone 1 — Title",
         "### Milestone 1:Title", "### Milestone 1\t-\tTitle"],
    )
    def test_commit_title_heading_regex_levels(self, tmp_path, heading):
        spec = tmp_path / "m.md"
        spec.write_text(heading + "\n\nbody\n", encoding="utf-8")
        assert _milestone_title(spec) == "Title"

    @pytest.mark.parametrize("heading", ["# Milestone 7: X", "##### Milestone 7: X"])
    def test_commit_title_heading_regex_levels_excluded(self, tmp_path, heading):
        spec = tmp_path / "m.md"
        spec.write_text(heading + "\n", encoding="utf-8")
        assert _milestone_title(spec) is None

    @pytest.mark.parametrize(
        "content",
        ["### Milestone 13: \n**Objective:** do x\n", "### Milestone 13:\n\n## Next\n"],
    )
    def test_titleless_heading_returns_none(self, tmp_path, content):
        spec = tmp_path / "m.md"
        spec.write_text(content, encoding="utf-8")
        assert _milestone_title(spec) is None

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        spec = tmp_path / "m.md"
        head = "a" * 59
        spec.write_text(f"### Milestone 2: {head} more text here\n", encoding="utf-8")
        assert _milestone_title(spec) == head

    def test_long_title_truncated_to_sixty(self, tmp_path):
        spec = tmp_path / "m.md"
        spec.write_text("### Milestone 2: " + "b" * 100 + "\n", encoding="utf-8")
        assert _milestone_title(spec) == "b" * 60

    def test_non_utf8_spec_returns_none(self, tmp_path):
        spec = tmp_path / "m.md"
        spec.write_bytes(b"### Milestone 3: Title \xff\n")
        assert _milestone_title(spec) is None

    def test_missing_file_returns_none(self, tmp_path):
        assert _milestone_title(tmp_path / "absent.md") is None

    def test_backticks_removed_and_whitespace_collapsed(self, tmp_path):
        spec = tmp_path / "m.md"
        spec.write_text("### Milestone 4:   Engine   `Git`  `Helpers`  \n", encoding="utf-8")
        assert _milestone_title(spec) == "Engine Git Helpers"
        spec.write_text("### Milestone 4: ``` ` ```\n", encoding="utf-8")
        assert _milestone_title(spec) is None

    def test_first_matching_heading_wins(self, tmp_path):
        spec = tmp_path / "m.md"
        spec.write_text("# Milestone 1: no\n\n### Milestone 9: Yes\n### Milestone 9: Later\n", encoding="utf-8")
        assert _milestone_title(spec) == "Yes"


# --------------------------------------------------------------------------- _run_git_commit


class TestRunGitCommit:
    @pytest.mark.parametrize(
        "content,expected_suffix",
        [
            ("## Milestone 5: Alpha\n", " - Alpha"),
            ("### Milestone 5 - Beta\n", " - Beta"),
            ("#### Milestone 5 — Gamma\n", " - Gamma"),
            ("### Milestone 5:\n**Objective:** x\n", ""),
            ("no heading at all\n", ""),
            (None, ""),
            (b"### Milestone 5: T \xff\n", ""),
        ],
    )
    async def test_git_commit_subject_property(self, monkeypatch, tmp_path, content, expected_suffix):
        spec = tmp_path / "MILESTONE_5.md"
        if isinstance(content, str):
            spec.write_text(content, encoding="utf-8")
        elif isinstance(content, bytes):
            spec.write_bytes(content)
        install(monkeypatch, [FakeProc(), FakeProc()])
        rc, subject = await _run_git_commit(tmp_path, 5, spec, make_logger())
        assert rc == 0
        assert subject == f"feat: MILESTONE_5{expected_suffix}"
        prefix = "feat: MILESTONE_5"
        assert subject == prefix or subject.startswith(prefix + " ")

    async def test_two_exec_calls_and_no_allow_empty(self, monkeypatch, tmp_path):
        spec = tmp_path / "m.md"
        spec.write_text("### Milestone 2: Foundation\n", encoding="utf-8")
        rec = install(monkeypatch, [FakeProc(), FakeProc()])

        async def no_shell(*a, **k):  # pragma: no cover - must never be reached
            raise AssertionError("shell used")

        monkeypatch.setattr(foreman.asyncio, "create_subprocess_shell", no_shell)
        rc, subject = await _run_git_commit(tmp_path, 2, spec, make_logger())
        assert (rc, subject) == (0, "feat: MILESTONE_2 - Foundation")
        assert [c[0] for c in rec.calls] == [
            ("git", "add", "."),
            ("git", "commit", "-m", "feat: MILESTONE_2 - Foundation"),
        ]
        for _args, kwargs in rec.calls:
            assert kwargs["start_new_session"] is True
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["stdout"] == asyncio.subprocess.PIPE
            assert kwargs["stderr"] == asyncio.subprocess.PIPE
            assert kwargs["cwd"] == str(tmp_path)
        assert all("--allow-empty" not in c[0] for c in rec.calls)

    async def test_git_add_failure_skips_commit(self, monkeypatch, tmp_path, caplog):
        spec = tmp_path / "absent.md"
        rec = install(monkeypatch, [FakeProc(rc=128, err=b"fatal: nope")])
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            result = await _run_git_commit(tmp_path, 2, spec, make_logger())
        assert result == (128, "feat: MILESTONE_2")
        assert len(rec.calls) == 1
        assert error_messages(caplog) == [
            f"git add exited 128 in {tmp_path} — no commit written. stderr_tail='fatal: nope'"
        ]

    async def test_git_commit_failure_logs_both_tails(self, monkeypatch, tmp_path, caplog):
        spec = tmp_path / "absent.md"
        install(monkeypatch, [FakeProc(), FakeProc(rc=1, out=b"nothing to commit", err=b"boom")])
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            result = await _run_git_commit(tmp_path, 2, spec, make_logger())
        assert result == (1, "feat: MILESTONE_2")
        assert error_messages(caplog) == [
            f"git commit exited 1 in {tmp_path}. "
            "stdout_tail='nothing to commit' stderr_tail='boom'"
        ]

    async def test_stdout_decoded_with_replacement(self, monkeypatch, tmp_path, caplog):
        spec = tmp_path / "absent.md"
        install(monkeypatch, [FakeProc(), FakeProc(rc=1, out=b"out \xff", err=b"")])
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            result = await _run_git_commit(tmp_path, 2, spec, make_logger())
        assert result == (1, "feat: MILESTONE_2")
        assert f"stdout_tail='out {REPL}'" in error_messages(caplog)[0]

    async def test_stderr_decoded_with_replacement_on_add_failure(self, monkeypatch, tmp_path, caplog):
        spec = tmp_path / "absent.md"
        install(monkeypatch, [FakeProc(rc=128, err=b"fatal: \xff")])
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            result = await _run_git_commit(tmp_path, 2, spec, make_logger())
        assert result == (128, "feat: MILESTONE_2")
        assert f"stderr_tail='fatal: {REPL}'" in error_messages(caplog)[0]

    async def test_tails_are_bounded(self, monkeypatch, tmp_path, caplog):
        spec = tmp_path / "absent.md"
        install(monkeypatch, [FakeProc(rc=128, err=b"x" * 900 + b"END")])
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            await _run_git_commit(tmp_path, 2, spec, make_logger())
        expected = repr(("x" * 900 + "END")[-500:])
        assert f"stderr_tail={expected}" in error_messages(caplog)[0]

    @pytest.mark.parametrize(
        "hung_index,exec_count,what",
        [(0, 1, "git add"), (1, 2, "git commit")],
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, monkeypatch, tmp_path, caplog, killpg, fast_timeout, hung_index, exec_count, what
    ):
        spec = tmp_path / "absent.md"
        procs = [FakeProc(pid=111), FakeProc(pid=222)]
        procs[hung_index] = FakeProc(pid=333, hang=True)
        rec = install(monkeypatch, procs)
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            result = await _run_git_commit(tmp_path, 2, spec, make_logger())
        assert result == (124, "feat: MILESTONE_2")
        assert len(rec.calls) == exec_count
        assert killpg == [(333, signal.SIGKILL)]
        assert procs[hung_index].wait_calls == 1
        assert error_messages(caplog) == [timeout_line(what, tmp_path)]

    async def test_mocked_killpg_lookup_error_and_slow_wait(self, monkeypatch, tmp_path, caplog, fast_timeout):
        spec = tmp_path / "absent.md"
        calls = []

        def lookup_error(pid, sig):
            calls.append((pid, sig))
            raise ProcessLookupError

        monkeypatch.setattr(foreman.os, "killpg", lookup_error)
        proc = FakeProc(pid=555, hang=True)
        install(monkeypatch, [proc])
        result = await _run_git_commit(tmp_path, 2, spec, make_logger())
        assert result == (124, "feat: MILESTONE_2")
        assert calls == [(555, signal.SIGKILL)]
        assert proc.wait_calls == 1

        calls.clear()
        monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05)
        slow = FakeProc(pid=556, hang=True, wait_hangs=True)
        install(monkeypatch, [slow])
        start = time.monotonic()
        result = await _run_git_commit(tmp_path, 2, spec, make_logger())
        assert result == (124, "feat: MILESTONE_2")
        assert time.monotonic() - start < 1.5
        assert slow.wait_calls == 1

    async def test_spawn_oserror_propagates(self, monkeypatch, tmp_path):
        async def boom(*a, **k):
            raise FileNotFoundError("git")

        monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", boom)
        with pytest.raises(OSError):
            await _run_git_commit(tmp_path, 2, tmp_path / "absent.md", make_logger())


# --------------------------------------------------------------------------- _run_git_amend


class TestRunGitAmend:
    async def test_two_exec_calls_and_no_shell(self, monkeypatch, tmp_path):
        rec = install(monkeypatch, [FakeProc(), FakeProc()])

        async def no_shell(*a, **k):  # pragma: no cover
            raise AssertionError("shell used")

        monkeypatch.setattr(foreman.asyncio, "create_subprocess_shell", no_shell)
        assert await _run_git_amend(tmp_path, make_logger()) == 0
        assert [c[0] for c in rec.calls] == [
            ("git", "add", "."),
            ("git", "commit", "--amend", "--no-edit"),
        ]
        for _args, kwargs in rec.calls:
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["start_new_session"] is True
            assert kwargs["cwd"] == str(tmp_path)

    async def test_add_failure_skips_amend(self, monkeypatch, tmp_path, caplog):
        rec = install(monkeypatch, [FakeProc(rc=128, err=b"fatal: x")])
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            assert await _run_git_amend(tmp_path, make_logger()) == 128
        assert len(rec.calls) == 1
        assert error_messages(caplog) == [
            f"git add exited 128 in {tmp_path} — skipping the amend. stderr_tail='fatal: x'"
        ]

    async def test_amend_failure_returns_rc(self, monkeypatch, tmp_path, caplog):
        install(monkeypatch, [FakeProc(), FakeProc(rc=3, err=b"amend broke")])
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            assert await _run_git_amend(tmp_path, make_logger()) == 3
        assert error_messages(caplog) == [
            f"git commit --amend exited 3 in {tmp_path}. stderr_tail='amend broke'"
        ]

    @pytest.mark.parametrize(
        "hung_index,exec_count,what",
        [(0, 1, "git add"), (1, 2, "git commit --amend")],
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, monkeypatch, tmp_path, caplog, killpg, fast_timeout, hung_index, exec_count, what
    ):
        procs = [FakeProc(pid=111), FakeProc(pid=222)]
        procs[hung_index] = FakeProc(pid=333, hang=True)
        rec = install(monkeypatch, procs)
        with caplog.at_level(logging.ERROR, logger="test.foreman.git"):
            assert await _run_git_amend(tmp_path, make_logger()) == 124
        assert len(rec.calls) == exec_count
        assert killpg == [(333, signal.SIGKILL)]
        assert procs[hung_index].wait_calls == 1
        assert error_messages(caplog) == [timeout_line(what, tmp_path)]

    async def test_logs_through_passed_logger(self, monkeypatch, tmp_path, caplog):
        install(monkeypatch, [FakeProc(rc=128, err=b"fatal")])
        with caplog.at_level(logging.DEBUG):
            await _run_git_amend(tmp_path, logging.getLogger("some.other.logger"))
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors
        assert all(r.name == "some.other.logger" for r in errors)

    async def test_spawn_oserror_propagates(self, monkeypatch, tmp_path):
        async def boom(*a, **k):
            raise PermissionError("git")

        monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", boom)
        with pytest.raises(OSError):
            await _run_git_amend(tmp_path, make_logger())


# --------------------------------------------------------------------------- _run_git_intent_to_add


def _git(repo: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
    )
    done = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=10, env=env, stdin=subprocess.DEVNULL
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


class TestRunGitIntentToAdd:
    async def test_intent_to_add_properties(self, monkeypatch, tmp_path, caplog, killpg, fast_timeout):
        # (1) argv and spawn kwargs
        rec = install(monkeypatch, [FakeProc()])
        assert await _run_git_intent_to_add(tmp_path, make_logger()) == 0
        assert len(rec.calls) == 1
        args, kwargs = rec.calls[0]
        assert args == ("git", "add", "--intent-to-add", ".")
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["cwd"] == str(tmp_path)

        # (2) non-zero exit: one WARNING register line through the passed logger
        install(monkeypatch, [FakeProc(rc=128, err=b"fatal \xff")])
        with caplog.at_level(logging.DEBUG):
            assert await _run_git_intent_to_add(tmp_path, logging.getLogger("itl.logger")) == 128
        loud = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(loud) == 1
        assert loud[0].levelno == logging.WARNING
        assert loud[0].name == "itl.logger"
        assert loud[0].getMessage() == (
            f"git add --intent-to-add exited 128 in {tmp_path} — Phase 2 runs without it. "
            f"stderr_tail='fatal {REPL}'"
        )

        # (3) hang
        caplog.clear()
        hung = FakeProc(pid=777, hang=True)
        install(monkeypatch, [hung])
        with caplog.at_level(logging.DEBUG):
            assert await _run_git_intent_to_add(tmp_path, make_logger()) == 124
        assert killpg == [(777, signal.SIGKILL)]
        assert error_messages(caplog) == [timeout_line("git add --intent-to-add", tmp_path)]
        assert hung.wait_calls == 1

    async def test_spawn_oserror_propagates(self, monkeypatch, tmp_path):
        async def boom(*a, **k):
            raise FileNotFoundError("git")

        monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", boom)
        with pytest.raises(OSError):
            await _run_git_intent_to_add(tmp_path, make_logger())

    async def test_real_repo_intent_to_add_then_commit(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.name", "t")
        _git(repo, "config", "user.email", "t@example.com")
        (repo / "tracked.txt").write_text("one\n")
        _git(repo, "add", "tracked.txt")
        _git(repo, "commit", "-q", "-m", "initial")
        head_before = _git(repo, "rev-parse", "HEAD")
        (repo / ".gitignore").write_text("ignored.txt\n")
        (repo / "new.py").write_text("print('hi')\nx = 1\n")
        (repo / "ignored.txt").write_text("secret\n")

        assert await _run_git_intent_to_add(repo, make_logger()) == 0
        listed = _git(repo, "ls-files").split()
        assert "new.py" in listed
        assert "ignored.txt" not in listed
        diff = _git(repo, "diff")
        assert "+print('hi')" in diff and "+x = 1" in diff
        assert _git(repo, "rev-parse", "HEAD") == head_before

        spec = repo / "m.md"
        spec.write_text("### Milestone 1: Real\n")
        rc, subject = await _run_git_commit(repo, 1, spec, make_logger())
        assert (rc, subject) == (0, "feat: MILESTONE_1 - Real")
        assert _git(repo, "show", "HEAD:new.py") == "print('hi')\nx = 1\n"
        assert _git(repo, "status", "--porcelain") == ""
        assert _git(repo, "log", "-1", "--pretty=format:%s") == "feat: MILESTONE_1 - Real"


# --------------------------------------------------------------------------- _verify_canonical_commit


class TestVerifyCanonicalCommit:
    @pytest.mark.parametrize(
        "subject,number,expected",
        [
            (b"feat: MILESTONE_1", 1, True),
            (b"feat: MILESTONE_1 - Foundation\n", 1, True),
            (b"feat: MILESTONE_1 x", 1, True),
            (b"feat: MILESTONE_1: Add scope", 1, False),
            (b"feat: MILESTONE_1\tx", 1, False),
            (b"feat: MILESTONE_24 - Git", 2, False),
            (b"feat: MILESTONE_10", 1, False),
            (b"chore: other", 1, False),
        ],
    )
    async def test_canonical_commit_gate_match(self, monkeypatch, tmp_path, subject, number, expected):
        rec = install(monkeypatch, [FakeProc(out=subject)])
        matched, head = await _verify_canonical_commit(tmp_path, number)
        assert matched is expected
        assert head == subject.decode().strip()
        args, kwargs = rec.calls[0]
        assert args == ("git", "log", "-1", "--pretty=format:%s")
        assert kwargs["start_new_session"] is True
        assert kwargs["cwd"] == str(tmp_path)

    async def test_nonzero_exit(self, monkeypatch, tmp_path):
        install(monkeypatch, [FakeProc(rc=128, err=b"fatal: bad object HEAD\n")])
        assert await _verify_canonical_commit(tmp_path, 1) == (False, "git log exited 128: fatal: bad object HEAD")

    async def test_timeout(self, monkeypatch, tmp_path, killpg, fast_timeout):
        proc = FakeProc(pid=888, hang=True)
        install(monkeypatch, [proc])
        matched, message = await _verify_canonical_commit(tmp_path, 1)
        assert matched is False
        assert message == f"git log timed out after {foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {tmp_path}"
        assert "could not be started" not in message
        assert "killed" not in message
        assert killpg == [(888, signal.SIGKILL)]
        assert proc.wait_calls == 1

    async def test_oserror(self, monkeypatch, tmp_path):
        exc = FileNotFoundError(2, "No such file or directory: 'git'")

        async def boom(*a, **k):
            raise exc

        monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", boom)
        assert await _verify_canonical_commit(tmp_path, 1) == (False, f"git log could not be started: {exc!r}")

    async def test_replacement_decoding(self, monkeypatch, tmp_path):
        install(monkeypatch, [FakeProc(out=b"feat: MILESTONE_1 - caf\xe9\n")])
        assert await _verify_canonical_commit(tmp_path, 1) == (True, f"feat: MILESTONE_1 - caf{REPL}")


# --------------------------------------------------------------------------- real subprocess discipline


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except FileNotFoundError:
        return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _wait_dead(pid: int, limit: float = 3.0) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not _alive(pid)


@pytest.fixture
def hanging_git(tmp_path, monkeypatch):
    """A fake ``git`` first on PATH: it backgrounds a grandchild holding the pipes, then hangs."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pidfile = tmp_path / "grandchild.pid"
    script = bindir / "git"
    script.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > '{pidfile}'\nwait\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    work = tmp_path / "work"
    work.mkdir()
    return work, pidfile


async def _read_pid(pidfile: Path) -> int:
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text().strip())
        await asyncio.sleep(0.05)
    raise AssertionError("fake git never wrote its grandchild pid")


class TestProcessGroupDiscipline:
    async def test_a_git_hang_held_by_a_grandchild_is_bounded(self, hanging_git, monkeypatch):
        work, pidfile = hanging_git
        monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        started = time.monotonic()
        rc = await _run_git_amend(work, make_logger())
        elapsed = time.monotonic() - started
        assert rc == 124
        assert elapsed < 5
        pid = await _read_pid(pidfile)
        assert await _wait_dead(pid), "backgrounded grandchild survived the group kill"

    async def test_verify_hang_held_by_a_grandchild_is_bounded(self, hanging_git, monkeypatch):
        work, pidfile = hanging_git
        monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        matched, message = await _verify_canonical_commit(work, 1)
        assert matched is False and message.startswith("git log timed out after")
        assert await _wait_dead(await _read_pid(pidfile))

    @pytest.mark.parametrize("which", ["amend", "verify", "commit", "intent"])
    async def test_cancellation_kills_and_reaps(self, hanging_git, which, caplog):
        work, pidfile = hanging_git
        spec = work / "m.md"
        if which == "amend":
            coro = _run_git_amend(work, make_logger())
        elif which == "verify":
            coro = _verify_canonical_commit(work, 1)
        elif which == "commit":
            coro = _run_git_commit(work, 1, spec, make_logger())
        else:
            coro = _run_git_intent_to_add(work, make_logger())
        with caplog.at_level(logging.DEBUG):
            task = asyncio.ensure_future(coro)
            pid = await _read_pid(pidfile)
            assert _alive(pid)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await _wait_dead(pid), "backgrounded grandchild survived cancellation"
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# --------------------------------------------------------------------------- shape guards


def test_git_helpers_have_pinned_signatures():
    assert list(inspect.signature(_run_git_commit).parameters) == [
        "project_path", "milestone_number", "milestone_path", "logger",
    ]
    assert list(inspect.signature(_run_git_intent_to_add).parameters) == ["project_path", "logger"]
    assert list(inspect.signature(_verify_canonical_commit).parameters) == ["project_path", "milestone_number"]
    for fn in (_run_git_commit, _run_git_amend, _run_git_intent_to_add, _verify_canonical_commit):
        assert inspect.iscoroutinefunction(fn)
