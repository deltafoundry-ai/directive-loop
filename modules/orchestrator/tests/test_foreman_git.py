"""Tests of the engine's git helpers in `app.orchestrator.foreman`."""

import asyncio
import logging
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman

LOGGER_NAME = "test.foreman.git"
LOG = logging.getLogger(LOGGER_NAME)

ADD = ("git", "add", ".")
AMEND = ("git", "commit", "--amend", "--no-edit")
INTENT = ("git", "add", "--intent-to-add", ".")


class FakeProcess:
    """A scripted git process. With `hang`, `communicate()` never returns."""

    def __init__(
        self,
        returncode=0,
        stdout=b"",
        stderr=b"",
        hang=False,
        wait_hangs=False,
        wait_error=None,
        pid=4242,
    ):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.hang = hang
        self.wait_hangs = wait_hangs
        self.wait_error = wait_error
        self.pid = pid
        self.waits = 0

    async def communicate(self):
        if self.hang:
            await asyncio.Event().wait()
        return self.stdout, self.stderr

    async def wait(self):
        self.waits += 1
        if self.wait_hangs:
            await asyncio.Event().wait()
        if self.wait_error is not None:
            raise self.wait_error
        return -9


class FakeGit:
    """Replaces `create_subprocess_exec` and `killpg`, and records both."""

    def __init__(self, monkeypatch):
        self.processes: list[FakeProcess] = []
        self.calls: list[tuple[tuple, dict]] = []
        self.kills: list[tuple[int, int]] = []
        self.spawn_error: BaseException | None = None
        self.kill_error: BaseException | None = None
        monkeypatch.setattr(asyncio, "create_subprocess_exec", self._exec)
        monkeypatch.setattr(asyncio, "create_subprocess_shell", self._shell)
        # Always patched: a fake pid must never reach the real `killpg`.
        monkeypatch.setattr(os, "killpg", self._killpg)

    def script(self, *processes: FakeProcess) -> None:
        self.processes = list(processes)

    @property
    def argvs(self):
        return [args for args, _ in self.calls]

    async def _exec(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.spawn_error is not None:
            raise self.spawn_error
        return self.processes[len(self.calls) - 1]

    async def _shell(self, *args, **kwargs):
        raise AssertionError("create_subprocess_shell is banned")

    def _killpg(self, pid, sig):
        self.kills.append((pid, sig))
        if self.kill_error is not None:
            raise self.kill_error


@pytest.fixture
def fake_git(monkeypatch):
    return FakeGit(monkeypatch)


@pytest.fixture
def bounds(monkeypatch):
    """Shorten the 10s bound without changing the constant the log line prints.

    Returns every timeout handed to `wait_for`.
    """
    real_wait_for = asyncio.wait_for
    seen: list = []

    async def shortened(awaitable, timeout):
        seen.append(timeout)
        return await real_wait_for(awaitable, 0.05 if timeout == 10 else timeout)

    monkeypatch.setattr(asyncio, "wait_for", shortened)
    return seen


@pytest.fixture(autouse=True)
def _capture_all_levels(caplog):
    caplog.set_level(logging.DEBUG)


def records_at(caplog, level):
    return [r for r in caplog.records if r.levelno >= level and r.name != "asyncio"]


def lines_at(caplog, level):
    return [r.getMessage() for r in records_at(caplog, level)]


def timed_out_line(what: str, project: Path) -> str:
    return f"{what} timed out after 10s in {project} \N{EM DASH} killed."


def write_spec(tmp_path: Path, content: str | bytes) -> Path:
    path = tmp_path / "MILESTONE_3.md"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def test_constant_values():
    assert foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
    assert foreman._GIT_REAP_TIMEOUT_SECONDS == 2
    assert foreman._GIT_TIMEOUT_RETURNCODE == 124
    assert foreman._COMMIT_TITLE_MAX_CHARS == 60
    assert foreman._PHASE_LOG_TAIL_CHARS == 500


@pytest.mark.parametrize(
    "text, limit, expected",
    [(None, 5, ""), ("", 5, ""), ("abc", 5, "abc"), ("abcdefg", 3, "efg")],
)
def test_tail(text, limit, expected):
    assert foreman._tail(text, limit) == expected


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        [
            "## Milestone 1: Title",
            "### Milestone 1 - Title",
            "#### Milestone 1 \N{EM DASH} Title",
        ],
    )
    def test_each_heading_form_yields_the_title(self, tmp_path, heading):
        spec = write_spec(tmp_path, f"{heading}\n\n**Objective:** x\n")
        assert foreman._milestone_title(spec) == "Title"

    @pytest.mark.parametrize(
        "heading", ["# Milestone 7: X", "##### Milestone 7: X"]
    )
    def test_other_heading_levels_yield_none(self, tmp_path, heading):
        assert foreman._milestone_title(write_spec(tmp_path, f"{heading}\n")) is None

    @pytest.mark.parametrize(
        "content",
        [
            "### Milestone 13: \n**Objective:** do x\n",
            "### Milestone 13:\n\n## Next\n",
            "### Milestone 13: ``\n",
        ],
    )
    def test_a_titleless_heading_yields_none(self, tmp_path, content):
        assert foreman._milestone_title(write_spec(tmp_path, content)) is None

    def test_backticks_are_removed_and_whitespace_collapsed(self, tmp_path):
        spec = write_spec(tmp_path, "### Milestone 3: The `a_b`  and\t`c` Helpers  \n")
        assert foreman._milestone_title(spec) == "The a_b and c Helpers"

    def test_a_long_title_is_cut_to_60_characters(self, tmp_path):
        spec = write_spec(tmp_path, f"### Milestone 3: {'x' * 59}yz\n")
        assert foreman._milestone_title(spec) == "x" * 59 + "y"

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        spec = write_spec(tmp_path, f"### Milestone 3: {'x' * 59} more text\n")
        assert foreman._milestone_title(spec) == "x" * 59

    def test_non_utf8_bytes_yield_none(self, tmp_path):
        spec = write_spec(tmp_path, b"### Milestone 3: Title \xff\n")
        assert foreman._milestone_title(spec) is None

    async def test_non_utf8_spec_commits_the_bare_subject(self, tmp_path, fake_git):
        spec = write_spec(tmp_path, b"### Milestone 3: Title \xff\n")
        fake_git.script(FakeProcess(), FakeProcess())
        result = await foreman._run_git_commit(tmp_path, 3, spec, LOG)
        assert result == (0, "feat: MILESTONE_3")

    def test_missing_file_yields_none(self, tmp_path):
        assert foreman._milestone_title(tmp_path / "absent.md") is None


class TestRunGitCommit:
    @pytest.mark.parametrize(
        "content, expected",
        [
            ("## Milestone 2: Title\n", "feat: MILESTONE_2 - Title"),
            ("### Milestone 2 - Title\n", "feat: MILESTONE_2 - Title"),
            ("#### Milestone 2 \N{EM DASH} Title\n", "feat: MILESTONE_2 - Title"),
            ("### Milestone 2:\n\nbody\n", "feat: MILESTONE_2"),
            ("no heading\n", "feat: MILESTONE_2"),
            (None, "feat: MILESTONE_2"),
        ],
    )
    async def test_git_commit_subject_property(
        self, tmp_path, fake_git, content, expected
    ):
        spec = (
            tmp_path / "absent.md" if content is None else write_spec(tmp_path, content)
        )
        fake_git.script(FakeProcess(), FakeProcess())
        rc, subject = await foreman._run_git_commit(tmp_path, 2, spec, LOG)
        assert rc == 0
        assert subject == expected
        assert subject == "feat: MILESTONE_2" or subject.startswith(
            "feat: MILESTONE_2 "
        )
        assert fake_git.argvs[1] == ("git", "commit", "-m", subject)

    async def test_two_exec_calls_and_no_allow_empty(
        self, tmp_path, fake_git, caplog
    ):
        spec = write_spec(tmp_path, "### Milestone 2: Title\n")
        fake_git.script(FakeProcess(), FakeProcess())
        await foreman._run_git_commit(tmp_path, 2, spec, LOG)
        assert fake_git.argvs == [
            ADD,
            ("git", "commit", "-m", "feat: MILESTONE_2 - Title"),
        ]
        for argv, kwargs in fake_git.calls:
            assert "--allow-empty" not in argv
            assert kwargs == {
                "cwd": str(tmp_path),
                "stdin": asyncio.subprocess.DEVNULL,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                "start_new_session": True,
            }
        assert lines_at(caplog, logging.WARNING) == []

    async def test_git_add_failure_skips_commit(self, tmp_path, fake_git, caplog):
        fake_git.script(FakeProcess(returncode=128, stderr=b"fatal: \xff"))
        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", LOG
        )
        assert result == (128, "feat: MILESTONE_2")
        assert fake_git.argvs == [ADD]
        assert lines_at(caplog, logging.ERROR) == [
            f"git add exited 128 in {tmp_path} \N{EM DASH} no commit written. "
            "stderr_tail='fatal: \N{REPLACEMENT CHARACTER}'"
        ]

    async def test_commit_failure_returns_rc_with_decoded_tails(
        self, tmp_path, fake_git, caplog
    ):
        fake_git.script(
            FakeProcess(),
            FakeProcess(returncode=1, stdout=b"out \xff", stderr=b"err \xff"),
        )
        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", LOG
        )
        assert result == (1, "feat: MILESTONE_2")
        assert lines_at(caplog, logging.ERROR) == [
            f"git commit exited 1 in {tmp_path}. "
            "stdout_tail='out \N{REPLACEMENT CHARACTER}' "
            "stderr_tail='err \N{REPLACEMENT CHARACTER}'"
        ]

    async def test_logged_tails_keep_only_the_last_500_characters(
        self, tmp_path, fake_git, caplog
    ):
        fake_git.script(
            FakeProcess(), FakeProcess(returncode=1, stdout=b"a" + b"b" * 500)
        )
        await foreman._run_git_commit(tmp_path, 2, tmp_path / "absent.md", LOG)
        [line] = lines_at(caplog, logging.ERROR)
        assert f"stdout_tail='{'b' * 500}' " in line

    @pytest.mark.parametrize(
        "hung, what", [(0, "git add"), (1, "git commit")], ids=["add", "commit"]
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, fake_git, bounds, caplog, hung, what
    ):
        processes = [FakeProcess(pid=1001), FakeProcess(pid=1002)]
        processes[hung].hang = True
        fake_git.script(*processes)
        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", LOG
        )
        assert result == (124, "feat: MILESTONE_2")
        assert len(fake_git.calls) == hung + 1
        assert fake_git.kills == [(processes[hung].pid, signal.SIGKILL)]
        assert processes[hung].waits == 1
        assert bounds[-2:] == [10, 2]
        assert lines_at(caplog, logging.ERROR) == [timed_out_line(what, tmp_path)]

    async def test_a_group_already_gone_still_returns_124(
        self, tmp_path, fake_git, bounds
    ):
        process = FakeProcess(hang=True)
        fake_git.script(process)
        fake_git.kill_error = ProcessLookupError()
        rc, _ = await foreman._run_git_commit(tmp_path, 2, tmp_path / "a.md", LOG)
        assert rc == 124
        assert fake_git.kills == [(process.pid, signal.SIGKILL)]
        assert process.waits == 1

    async def test_a_reap_that_never_returns_is_bounded(
        self, tmp_path, fake_git, bounds, monkeypatch
    ):
        monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05)
        fake_git.script(FakeProcess(hang=True, wait_hangs=True))
        started = time.monotonic()
        rc, _ = await foreman._run_git_commit(tmp_path, 2, tmp_path / "a.md", LOG)
        assert rc == 124
        assert time.monotonic() - started < 2

    async def test_another_reap_error_propagates(self, tmp_path, fake_git, bounds):
        fake_git.script(FakeProcess(hang=True, wait_error=RuntimeError("x")))
        with pytest.raises(RuntimeError, match="x"):
            await foreman._run_git_commit(tmp_path, 2, tmp_path / "a.md", LOG)

    async def test_spawn_oserror_propagates(self, tmp_path, fake_git):
        fake_git.spawn_error = FileNotFoundError("git")
        with pytest.raises(FileNotFoundError):
            await foreman._run_git_commit(tmp_path, 2, tmp_path / "a.md", LOG)


class TestRunGitAmend:
    async def test_success_runs_add_then_amend(self, tmp_path, fake_git, caplog):
        fake_git.script(FakeProcess(), FakeProcess())
        assert await foreman._run_git_amend(tmp_path, LOG) == 0
        assert fake_git.argvs == [ADD, AMEND]
        for _, kwargs in fake_git.calls:
            assert kwargs["cwd"] == str(tmp_path)
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["start_new_session"] is True
        assert lines_at(caplog, logging.WARNING) == []

    async def test_amend_failure_returns_rc(self, tmp_path, fake_git, caplog):
        fake_git.script(FakeProcess(), FakeProcess(returncode=3, stderr=b"no \xff"))
        assert await foreman._run_git_amend(tmp_path, LOG) == 3
        assert lines_at(caplog, logging.ERROR) == [
            f"git commit --amend exited 3 in {tmp_path}. "
            "stderr_tail='no \N{REPLACEMENT CHARACTER}'"
        ]

    @pytest.mark.parametrize(
        "hung, what",
        [(0, "git add"), (1, "git commit --amend")],
        ids=["add", "amend"],
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, fake_git, bounds, caplog, hung, what
    ):
        processes = [FakeProcess(pid=1001), FakeProcess(pid=1002)]
        processes[hung].hang = True
        fake_git.script(*processes)
        assert await foreman._run_git_amend(tmp_path, LOG) == 124
        assert len(fake_git.calls) == hung + 1
        assert fake_git.kills == [(processes[hung].pid, signal.SIGKILL)]
        assert processes[hung].waits == 1
        assert bounds[-2:] == [10, 2]
        assert lines_at(caplog, logging.ERROR) == [timed_out_line(what, tmp_path)]

    async def test_logs_through_the_passed_logger(self, tmp_path, fake_git, caplog):
        fake_git.script(FakeProcess(returncode=128, stderr=b"fatal"))
        other = logging.getLogger("some.other.logger")
        assert await foreman._run_git_amend(tmp_path, other) == 128
        assert fake_git.argvs == [ADD]
        records = records_at(caplog, logging.ERROR)
        assert [r.name for r in records] == ["some.other.logger"]
        assert records[0].getMessage() == (
            f"git add exited 128 in {tmp_path} \N{EM DASH} skipping the amend. "
            "stderr_tail='fatal'"
        )

    async def test_spawn_oserror_propagates(self, tmp_path, fake_git):
        fake_git.spawn_error = PermissionError("git")
        with pytest.raises(PermissionError):
            await foreman._run_git_amend(tmp_path, LOG)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout


@pytest.fixture
async def settle():
    """Let a real child's pipe transports close while the loop is still running."""
    yield
    await asyncio.sleep(0.2)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    (path / "tracked.txt").write_text("one\n")
    (path / ".gitignore").write_text("ignored.txt\n")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "initial")
    return path


class TestRunGitIntentToAdd:
    async def test_one_exec_call(self, tmp_path, fake_git):
        fake_git.script(FakeProcess())
        assert await foreman._run_git_intent_to_add(tmp_path, LOG) == 0
        [(argv, kwargs)] = fake_git.calls
        assert argv == INTENT
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["cwd"] == str(tmp_path)

    async def test_failure_warns_and_returns_rc(self, tmp_path, fake_git, caplog):
        fake_git.script(FakeProcess(returncode=128, stderr=b"fatal \xff"))
        assert await foreman._run_git_intent_to_add(tmp_path, LOG) == 128
        [record] = records_at(caplog, logging.WARNING)
        assert record.levelno == logging.WARNING
        assert record.name == LOGGER_NAME
        assert record.getMessage() == (
            f"git add --intent-to-add exited 128 in {tmp_path} \N{EM DASH} "
            "Phase 2 runs without it. stderr_tail='fatal \N{REPLACEMENT CHARACTER}'"
        )

    async def test_hang_kills_and_returns_124(
        self, tmp_path, fake_git, bounds, caplog
    ):
        process = FakeProcess(hang=True)
        fake_git.script(process)
        assert await foreman._run_git_intent_to_add(tmp_path, LOG) == 124
        assert fake_git.kills == [(process.pid, signal.SIGKILL)]
        assert process.waits == 1
        assert bounds == [10, 2]
        assert lines_at(caplog, logging.ERROR) == [
            timed_out_line("git add --intent-to-add", tmp_path)
        ]

    async def test_spawn_oserror_propagates(self, tmp_path, fake_git):
        fake_git.spawn_error = OSError("boom")
        with pytest.raises(OSError, match="boom"):
            await foreman._run_git_intent_to_add(tmp_path, LOG)

    async def test_real_repository(self, repo, tmp_path, settle):
        head = git(repo, "rev-parse", "HEAD")
        (repo / "new.py").write_text("VALUE = 1\nOTHER = 2\n")
        (repo / "ignored.txt").write_text("secret\n")

        assert await foreman._run_git_intent_to_add(repo, LOG) == 0

        listed = git(repo, "ls-files").splitlines()
        assert "new.py" in listed
        assert "ignored.txt" not in listed
        diff = git(repo, "diff")
        assert "+VALUE = 1\n+OTHER = 2\n" in diff
        assert git(repo, "rev-parse", "HEAD") == head

        spec = write_spec(tmp_path, "### Milestone 3: Real Commit\n")
        result = await foreman._run_git_commit(repo, 3, spec, LOG)

        assert result == (0, "feat: MILESTONE_3 - Real Commit")
        assert git(repo, "show", "HEAD:new.py") == "VALUE = 1\nOTHER = 2\n"
        assert git(repo, "status", "--porcelain") == ""
        assert await foreman._verify_canonical_commit(repo, 3) == (
            True,
            "feat: MILESTONE_3 - Real Commit",
        )

        (repo / "late.txt").write_text("late\n")
        assert await foreman._run_git_amend(repo, LOG) == 0
        assert git(repo, "show", "HEAD:late.txt") == "late\n"
        assert git(repo, "log", "-1", "--pretty=%s") == (
            "feat: MILESTONE_3 - Real Commit\n"
        )


class TestVerifyCanonicalCommit:
    async def test_one_exec_call(self, tmp_path, fake_git):
        fake_git.script(FakeProcess(stdout=b"feat: MILESTONE_1"))
        await foreman._verify_canonical_commit(tmp_path, 1)
        [(argv, kwargs)] = fake_git.calls
        assert argv == ("git", "log", "-1", "--pretty=format:%s")
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["start_new_session"] is True

    @pytest.mark.parametrize(
        "number, head, matched",
        [
            (1, b"feat: MILESTONE_1", True),
            (1, b"feat: MILESTONE_1 - Foundation", True),
            (1, b"feat: MILESTONE_1 - Foundation\n", True),
            (1, b"feat: MILESTONE_10 - Add scope", False),
            (1, b"feat: MILESTONE_1: Add scope", False),
            (1, b"feat: MILESTONE_1\tx", False),
            (1, b"feat: M1", False),
            (2, b"feat: MILESTONE_24 - x", False),
        ],
    )
    async def test_canonical_commit_gate_match(
        self, tmp_path, fake_git, number, head, matched
    ):
        fake_git.script(FakeProcess(stdout=head))
        result = await foreman._verify_canonical_commit(tmp_path, number)
        assert result == (matched, head.decode().strip())

    async def test_head_subject_decodes_with_replacement(self, tmp_path, fake_git):
        fake_git.script(FakeProcess(stdout=b"feat: MILESTONE_1 - caf\xe9\n"))
        assert await foreman._verify_canonical_commit(tmp_path, 1) == (
            True,
            "feat: MILESTONE_1 - caf\N{REPLACEMENT CHARACTER}",
        )

    async def test_nonzero_exit(self, tmp_path, fake_git):
        fake_git.script(FakeProcess(returncode=128, stderr=b"fatal: \xff\n"))
        assert await foreman._verify_canonical_commit(tmp_path, 1) == (
            False,
            "git log exited 128: fatal: \N{REPLACEMENT CHARACTER}",
        )

    async def test_timeout(self, tmp_path, fake_git, bounds):
        process = FakeProcess(hang=True)
        fake_git.script(process)
        assert await foreman._verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log timed out after 10s in {tmp_path}",
        )
        assert fake_git.kills == [(process.pid, signal.SIGKILL)]
        assert process.waits == 1
        assert bounds == [10, 2]

    async def test_oserror(self, tmp_path, fake_git):
        error = FileNotFoundError(2, "No such file or directory", "git")
        fake_git.spawn_error = error
        assert await foreman._verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log could not be started: {error!r}",
        )

    async def test_cancelled_before_the_process_exists(self, tmp_path, fake_git):
        fake_git.spawn_error = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await foreman._verify_canonical_commit(tmp_path, 1)
        assert fake_git.kills == []


@pytest.fixture
def hanging_git(tmp_path, monkeypatch):
    """Put a `git` on PATH that hangs, with a grandchild holding its pipes.

    Returns the file that receives the grandchild's pid.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "grandchild.pid"
    script = bin_dir / "git"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 15 &\n"
        f'echo $! > "{pid_file}.part"\n'
        f'mv "{pid_file}.part" "{pid_file}"\n'
        "wait\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    yield pid_file
    # A failing test must not leave the sleeper behind.
    if pid_file.exists() and not is_dead(int(pid_file.read_text())):
        os.kill(int(pid_file.read_text()), signal.SIGKILL)


def is_dead(pid: int) -> bool:
    """A zombie counts as dead: it only waits for init to collect it."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    return stat.rpartition(")")[2].split()[0] in ("Z", "X")


async def until(condition, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


class TestRealSubprocess:
    async def test_a_git_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, hanging_git, monkeypatch, settle
    ):
        monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 1)
        started = time.monotonic()
        assert await foreman._run_git_amend(tmp_path, LOG) == 124
        assert time.monotonic() - started < 2.5
        grandchild = int(hanging_git.read_text())
        assert await until(lambda: is_dead(grandchild))

    @pytest.mark.parametrize(
        "call",
        [
            lambda path: foreman._run_git_amend(path, LOG),
            lambda path: foreman._verify_canonical_commit(path, 1),
        ],
        ids=["amend", "verify"],
    )
    async def test_cancellation_kills_the_grandchild(
        self, tmp_path, hanging_git, caplog, settle, call
    ):
        task = asyncio.create_task(call(tmp_path))
        assert await until(hanging_git.exists)
        grandchild = int(hanging_git.read_text())
        assert not is_dead(grandchild)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await until(lambda: is_dead(grandchild))
        assert lines_at(caplog, logging.WARNING) == []
