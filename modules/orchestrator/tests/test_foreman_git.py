"""Tests for the Foreman's git helpers, commit title and log tail."""
import asyncio
import logging
import os
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.orchestrator.foreman as foreman

PID = 4321
FFFD = "\N{REPLACEMENT CHARACTER}"


class FakeProcess:
    """A finished, or hung, stand-in for an asyncio subprocess."""

    def __init__(self, returncode=0, stdout=b"", stderr=b"", communicate=None):
        self.pid = PID
        self.returncode = returncode
        self.communicate = communicate or AsyncMock(return_value=(stdout, stderr))
        self.wait = AsyncMock(return_value=-9)


def hung_process():
    """A process whose ``communicate()`` hits the bound at once."""
    return FakeProcess(communicate=AsyncMock(side_effect=asyncio.TimeoutError))


async def never_returns(*args, **kwargs):
    await asyncio.Event().wait()


@pytest.fixture
def git_logger(caplog):
    caplog.set_level(logging.DEBUG)
    return logging.getLogger("test.foreman_git")


@pytest.fixture
def killpg(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(foreman.os, "killpg", mock)
    return mock


@pytest.fixture
def fake_exec(monkeypatch):
    """Replace the spawn; call with the processes it should hand out in turn."""

    def install(*processes):
        mock = AsyncMock(side_effect=list(processes))
        monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", mock)
        return mock

    return install


def argvs(mock):
    return [call.args for call in mock.await_args_list]


def records(caplog, level=logging.ERROR):
    return [r for r in caplog.records if r.levelno >= level]


def messages(caplog, level=logging.ERROR):
    return [r.getMessage() for r in records(caplog, level)]


def timeout_line(what, project):
    return f"{what} timed out after 10s in {project} \N{EM DASH} killed."


def assert_spawn_options(call, project):
    assert call.kwargs["start_new_session"] is True
    assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert call.kwargs["stdout"] == asyncio.subprocess.PIPE
    assert call.kwargs["stderr"] == asyncio.subprocess.PIPE
    assert call.kwargs["cwd"] == str(project)


def git(repo, *args):
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout


def init_repo(path):
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    (path / "tracked.py").write_text("tracked = 1\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "initial")
    return path


@pytest.fixture
def repo(tmp_path):
    return init_repo(tmp_path / "repo")


def spec_file(tmp_path, content):
    path = tmp_path / "MILESTONE_3.md"
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    return path


class TestConstants:
    def test_values(self):
        assert foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
        assert foreman._GIT_REAP_TIMEOUT_SECONDS == 2
        assert foreman._GIT_TIMEOUT_RETURNCODE == 124
        assert foreman._COMMIT_TITLE_MAX_CHARS == 60
        assert foreman._PHASE_LOG_TAIL_CHARS == 500


class TestTail:
    def test_keeps_the_end(self):
        assert foreman._tail("abcdef", 3) == "def"
        assert foreman._tail("ab", 3) == "ab"

    def test_none_is_empty(self):
        assert foreman._tail(None, 3) == ""


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        [
            "## Milestone 1: Title",
            "### Milestone 1 - Title",
            "#### Milestone 1 \N{EM DASH} Title",
        ],
    )
    def test_heading_forms(self, tmp_path, heading):
        path = spec_file(tmp_path, f"intro\n{heading}\nbody\n")
        assert foreman._milestone_title(path) == "Title"

    @pytest.mark.parametrize(
        "heading", ["# Milestone 7: X", "##### Milestone 7: X"]
    )
    def test_other_levels_are_not_headings(self, tmp_path, heading):
        assert foreman._milestone_title(spec_file(tmp_path, heading + "\n")) is None

    @pytest.mark.parametrize(
        "content",
        [
            "### Milestone 13: \n**Objective:** do x\n",
            "### Milestone 13:\n\n## Next\n",
            "### Milestone 13: ``\n",
        ],
    )
    def test_titleless_heading(self, tmp_path, content):
        assert foreman._milestone_title(spec_file(tmp_path, content)) is None

    def test_every_backtick_is_removed_and_space_collapsed(self, tmp_path):
        path = spec_file(tmp_path, "### Milestone 1: Add `a`  and\t`b` now\n")
        assert foreman._milestone_title(path) == "Add a and b now"

    def test_truncated_to_the_limit(self, tmp_path):
        path = spec_file(tmp_path, f"### Milestone 1: {'x' * 80}\n")
        assert foreman._milestone_title(path) == "x" * 60

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        path = spec_file(tmp_path, f"### Milestone 1: {'x' * 59} more text\n")
        assert foreman._milestone_title(path) == "x" * 59

    def test_missing_file(self, tmp_path):
        assert foreman._milestone_title(tmp_path / "absent.md") is None

    async def test_non_utf8_spec_gives_the_bare_subject(
        self, tmp_path, git_logger, fake_exec
    ):
        path = spec_file(tmp_path, b"### Milestone 3: Title \xff\n")
        assert foreman._milestone_title(path) is None

        fake_exec(FakeProcess(), FakeProcess())
        result = await foreman._run_git_commit(tmp_path, 3, path, git_logger)
        assert result == (0, "feat: MILESTONE_3")


class TestRunGitCommit:
    @pytest.mark.parametrize(
        "content, expected",
        [
            ("## Milestone 3: Title\n", "feat: MILESTONE_3 - Title"),
            ("### Milestone 3 - Title\n", "feat: MILESTONE_3 - Title"),
            ("#### Milestone 3 \N{EM DASH} Title\n", "feat: MILESTONE_3 - Title"),
            ("### Milestone 3:\n\nbody\n", "feat: MILESTONE_3"),
            ("no heading\n", "feat: MILESTONE_3"),
            (None, "feat: MILESTONE_3"),
        ],
    )
    async def test_git_commit_subject_property(
        self, tmp_path, repo, git_logger, content, expected
    ):
        path = tmp_path / "absent.md"
        if content is not None:
            path = spec_file(tmp_path, content)
        (repo / "work.py").write_text("work = 1\n", encoding="utf-8")

        result = await foreman._run_git_commit(repo, 3, path, git_logger)

        assert result == (0, expected)
        assert await foreman._verify_canonical_commit(repo, 3) == (True, expected)

    async def test_two_exec_calls_and_no_allow_empty(
        self, tmp_path, git_logger, fake_exec, caplog
    ):
        path = spec_file(tmp_path, "### Milestone 3: Title\n")
        spawn = fake_exec(FakeProcess(), FakeProcess())

        result = await foreman._run_git_commit(tmp_path, 3, path, git_logger)

        subject = "feat: MILESTONE_3 - Title"
        assert result == (0, subject)
        assert argvs(spawn) == [
            ("git", "add", "."),
            ("git", "commit", "-m", subject),
        ]
        for call in spawn.await_args_list:
            assert_spawn_options(call, tmp_path)
        assert caplog.records == []

    async def test_git_add_failure_skips_commit(
        self, tmp_path, git_logger, fake_exec, caplog
    ):
        spawn = fake_exec(FakeProcess(128, stderr=b"fatal: \xff"))

        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", git_logger
        )

        assert result == (128, "feat: MILESTONE_2")
        assert spawn.await_count == 1
        assert messages(caplog) == [
            f"git add exited 128 in {tmp_path} \N{EM DASH} no commit written. "
            f"stderr_tail='fatal: {FFFD}'"
        ]

    async def test_commit_failure_logs_both_tails(
        self, tmp_path, git_logger, fake_exec, caplog
    ):
        stderr = b"a" * 100 + b"b" * 500
        fake_exec(FakeProcess(), FakeProcess(1, stdout=b"out \xff", stderr=stderr))

        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", git_logger
        )

        assert result == (1, "feat: MILESTONE_2")
        assert messages(caplog) == [
            f"git commit exited 1 in {tmp_path}. stdout_tail='out {FFFD}' "
            f"stderr_tail='{'b' * 500}'"
        ]

    @pytest.mark.parametrize(
        "what, calls", [("git add", 1), ("git commit", 2)]
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, git_logger, fake_exec, killpg, caplog, what, calls
    ):
        hung = hung_process()
        spawn = fake_exec(*[FakeProcess()] * (calls - 1), hung)

        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", git_logger
        )

        assert result == (124, "feat: MILESTONE_2")
        assert spawn.await_count == calls
        killpg.assert_called_once_with(PID, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert messages(caplog) == [timeout_line(what, tmp_path)]

    async def test_vanished_process_group_is_ignored(
        self, tmp_path, git_logger, fake_exec, killpg, monkeypatch
    ):
        monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.05)
        killpg.side_effect = ProcessLookupError
        hung = FakeProcess(communicate=never_returns)
        fake_exec(hung)

        rc, _ = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", git_logger
        )

        assert rc == 124
        killpg.assert_called_once_with(PID, signal.SIGKILL)
        hung.wait.assert_awaited_once()

    async def test_the_reap_is_bounded(
        self, tmp_path, git_logger, fake_exec, killpg, monkeypatch
    ):
        monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05)
        hung = FakeProcess(communicate=never_returns)
        hung.wait = never_returns
        fake_exec(hung)

        rc, _ = await asyncio.wait_for(
            foreman._run_git_commit(tmp_path, 2, tmp_path / "absent.md", git_logger),
            timeout=1,
        )

        assert rc == 124


class TestRunGitAmend:
    async def test_two_exec_calls(self, tmp_path, git_logger, fake_exec, caplog):
        spawn = fake_exec(FakeProcess(), FakeProcess())

        assert await foreman._run_git_amend(tmp_path, git_logger) == 0

        assert argvs(spawn) == [
            ("git", "add", "."),
            ("git", "commit", "--amend", "--no-edit"),
        ]
        for call in spawn.await_args_list:
            assert_spawn_options(call, tmp_path)
        assert caplog.records == []

    async def test_add_failure_skips_the_amend(
        self, tmp_path, git_logger, fake_exec, caplog
    ):
        spawn = fake_exec(FakeProcess(128, stderr=b"fatal: \xff"))

        assert await foreman._run_git_amend(tmp_path, git_logger) == 128

        assert spawn.await_count == 1
        assert messages(caplog) == [
            f"git add exited 128 in {tmp_path} \N{EM DASH} skipping the amend. "
            f"stderr_tail='fatal: {FFFD}'"
        ]

    async def test_amend_failure_returns_rc(
        self, tmp_path, git_logger, fake_exec, caplog
    ):
        fake_exec(FakeProcess(), FakeProcess(3, stderr=b"nope"))

        assert await foreman._run_git_amend(tmp_path, git_logger) == 3

        assert messages(caplog) == [
            f"git commit --amend exited 3 in {tmp_path}. stderr_tail='nope'"
        ]

    async def test_logs_through_the_passed_logger(
        self, tmp_path, fake_exec, caplog
    ):
        fake_exec(FakeProcess(128))

        await foreman._run_git_amend(
            tmp_path, logging.getLogger("some.other.logger")
        )

        assert records(caplog)
        assert {r.name for r in records(caplog)} == {"some.other.logger"}

    @pytest.mark.parametrize(
        "what, calls", [("git add", 1), ("git commit --amend", 2)]
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, git_logger, fake_exec, killpg, caplog, what, calls
    ):
        hung = hung_process()
        spawn = fake_exec(*[FakeProcess()] * (calls - 1), hung)

        assert await foreman._run_git_amend(tmp_path, git_logger) == 124

        assert spawn.await_count == calls
        killpg.assert_called_once_with(PID, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert messages(caplog) == [timeout_line(what, tmp_path)]

    async def test_amends_a_real_commit(self, repo, git_logger):
        (repo / "late.py").write_text("late = 1\n", encoding="utf-8")

        assert await foreman._run_git_amend(repo, git_logger) == 0

        assert git(repo, "log", "--pretty=format:%s") == "initial"
        assert "late.py" in git(repo, "ls-tree", "--name-only", "HEAD")
        assert git(repo, "status", "--porcelain") == ""


class TestRunGitIntentToAdd:
    async def test_one_exec_call(self, tmp_path, git_logger, fake_exec, caplog):
        spawn = fake_exec(FakeProcess())

        assert await foreman._run_git_intent_to_add(tmp_path, git_logger) == 0

        assert argvs(spawn) == [("git", "add", "--intent-to-add", ".")]
        assert_spawn_options(spawn.await_args, tmp_path)
        assert caplog.records == []

    async def test_failure_warns(self, tmp_path, git_logger, fake_exec, caplog):
        fake_exec(FakeProcess(128, stderr=b"fatal \xff"))

        assert await foreman._run_git_intent_to_add(tmp_path, git_logger) == 128

        [record] = records(caplog, logging.WARNING)
        assert record.levelno == logging.WARNING
        assert record.name == git_logger.name
        assert record.getMessage() == (
            f"git add --intent-to-add exited 128 in {tmp_path} \N{EM DASH} "
            f"Phase 2 runs without it. stderr_tail='fatal {FFFD}'"
        )

    async def test_timeout(
        self, tmp_path, git_logger, fake_exec, killpg, caplog
    ):
        hung = hung_process()
        fake_exec(hung)

        assert await foreman._run_git_intent_to_add(tmp_path, git_logger) == 124

        killpg.assert_called_once_with(PID, signal.SIGKILL)
        hung.wait.assert_awaited_once()
        assert messages(caplog) == [
            timeout_line("git add --intent-to-add", tmp_path)
        ]

    async def test_real_repository(self, tmp_path, repo, git_logger):
        (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        (repo / "new.py").write_text("new = 1\n", encoding="utf-8")
        (repo / "ignored.txt").write_text("secret\n", encoding="utf-8")
        head = git(repo, "rev-parse", "HEAD")

        assert await foreman._run_git_intent_to_add(repo, git_logger) == 0

        listed = git(repo, "ls-files").splitlines()
        assert "new.py" in listed
        assert "ignored.txt" not in listed
        assert "+new = 1" in git(repo, "diff").splitlines()
        assert git(repo, "rev-parse", "HEAD") == head

        rc, _ = await foreman._run_git_commit(
            repo, 1, tmp_path / "absent.md", git_logger
        )
        assert rc == 0
        assert git(repo, "show", "HEAD:new.py") == "new = 1\n"
        assert git(repo, "status", "--porcelain") == ""


class TestVerifyCanonicalCommit:
    @pytest.mark.parametrize(
        "stdout, matched",
        [
            (b"feat: MILESTONE_1", True),
            (b"feat: MILESTONE_1 - Foundation\n", True),
            (b"feat: MILESTONE_1\n", True),
            (b"feat: MILESTONE_1: Add scope", False),
            (b"feat: MILESTONE_1\tx", False),
            (b"feat: MILESTONE_10 - Other", False),
            (b"feat: M1 - Shorthand", False),
        ],
    )
    async def test_canonical_commit_gate_match(
        self, tmp_path, fake_exec, stdout, matched
    ):
        spawn = fake_exec(FakeProcess(stdout=stdout))

        result = await foreman._verify_canonical_commit(tmp_path, 1)

        assert result == (matched, stdout.decode().strip())
        assert argvs(spawn) == [("git", "log", "-1", "--pretty=format:%s")]
        assert_spawn_options(spawn.await_args, tmp_path)

    async def test_non_utf8_subject_is_replaced(self, tmp_path, fake_exec):
        fake_exec(FakeProcess(stdout=b"feat: MILESTONE_1 - caf\xe9\n"))

        result = await foreman._verify_canonical_commit(tmp_path, 1)

        assert result == (True, f"feat: MILESTONE_1 - caf{FFFD}")

    async def test_non_zero_exit(self, tmp_path, fake_exec):
        fake_exec(FakeProcess(128, stderr=b"fatal: \xff\n"))

        result = await foreman._verify_canonical_commit(tmp_path, 1)

        assert result == (False, f"git log exited 128: fatal: {FFFD}")

    async def test_timeout(self, tmp_path, fake_exec, killpg):
        hung = hung_process()
        fake_exec(hung)

        result = await foreman._verify_canonical_commit(tmp_path, 1)

        assert result == (False, f"git log timed out after 10s in {tmp_path}")
        killpg.assert_called_once_with(PID, signal.SIGKILL)
        hung.wait.assert_awaited_once()

    async def test_oserror(self, tmp_path, fake_exec):
        error = FileNotFoundError("git")
        fake_exec(error)

        result = await foreman._verify_canonical_commit(tmp_path, 1)

        assert result == (False, f"git log could not be started: {error!r}")


@pytest.mark.parametrize("helper", ["commit", "amend", "intent_to_add"])
async def test_spawn_oserror_propagates(tmp_path, git_logger, fake_exec, helper):
    fake_exec(PermissionError("denied"))
    calls = {
        "commit": lambda: foreman._run_git_commit(
            tmp_path, 1, tmp_path / "absent.md", git_logger
        ),
        "amend": lambda: foreman._run_git_amend(tmp_path, git_logger),
        "intent_to_add": lambda: foreman._run_git_intent_to_add(
            tmp_path, git_logger
        ),
    }

    with pytest.raises(PermissionError):
        await calls[helper]()


def _is_dead(pid):
    """A zombie counts as dead: the container's PID 1 may not reap orphans."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return True
    return stat.rsplit(")", 1)[1].split()[0] in ("Z", "X")


async def _wait_until(condition, seconds=3):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


@pytest.fixture
def hanging_git(tmp_path, monkeypatch):
    """Put a ``git`` on PATH that hangs behind a backgrounded grandchild.

    Yields the file that receives the grandchild's pid.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "grandchild.pid"
    script = bin_dir / "git"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 15 &\n"
        f'echo $! > "{pid_file}.tmp"\n'
        f'mv "{pid_file}.tmp" "{pid_file}"\n'
        "wait\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    yield pid_file
    if pid_file.exists():
        pid = int(pid_file.read_text())
        if not _is_dead(pid):
            os.kill(pid, signal.SIGKILL)


def _hanging_call(helper, project, logger):
    if helper == "commit":
        return foreman._run_git_commit(project, 1, project / "absent.md", logger)
    if helper == "amend":
        return foreman._run_git_amend(project, logger)
    if helper == "intent_to_add":
        return foreman._run_git_intent_to_add(project, logger)
    return foreman._verify_canonical_commit(project, 1)


@pytest.mark.parametrize("helper", ["commit", "amend", "intent_to_add", "verify"])
async def test_a_git_hang_held_by_a_grandchild_is_bounded(
    tmp_path, git_logger, hanging_git, monkeypatch, helper
):
    monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 1)
    started = time.monotonic()

    result = await _hanging_call(helper, tmp_path, git_logger)

    assert time.monotonic() - started < 2.5
    if helper == "commit":
        assert result[0] == 124
    elif helper == "verify":
        assert result[0] is False
    else:
        assert result == 124
    pid = int(hanging_git.read_text())
    assert await _wait_until(lambda: _is_dead(pid))


@pytest.mark.parametrize("helper", ["commit", "amend", "intent_to_add", "verify"])
async def test_cancellation_kills_the_grandchild(
    tmp_path, git_logger, hanging_git, caplog, helper
):
    task = asyncio.create_task(_hanging_call(helper, tmp_path, git_logger))
    assert await _wait_until(hanging_git.exists)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    pid = int(hanging_git.read_text())
    assert await _wait_until(lambda: _is_dead(pid))
    assert [r for r in caplog.records if r.name == git_logger.name] == []
