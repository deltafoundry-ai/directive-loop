"""Foreman git helpers: the commit subject, each git call and its failure paths."""

import asyncio
import logging
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman

LOGGER_NAME = "test.foreman_git"
PID = 4242


@pytest.fixture
def log(caplog):
    caplog.set_level(logging.DEBUG)
    return logging.getLogger(LOGGER_NAME)


def messages(caplog, level: int = logging.ERROR) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def timeout_line(what: str, project_path: Path) -> str:
    return f"{what} timed out after 10s in {project_path} \N{EM DASH} killed."


class FakeProcess:
    """One scripted git process; ``hang`` leaves ``communicate`` pending."""

    pid = PID

    def __init__(
        self,
        returncode=0,
        stdout=b"",
        stderr=b"",
        hang=False,
        raises=None,
        wait_hangs=False,
        wait_raises=None,
    ) -> None:
        self.returncode = returncode
        self.output = (stdout, stderr)
        self.hang = hang
        self.raises = raises
        self.wait_hangs = wait_hangs
        self.wait_raises = wait_raises
        self.waits = 0

    async def communicate(self):
        if self.raises is not None:
            raise self.raises
        if self.hang:
            await asyncio.Event().wait()
        return self.output

    async def wait(self):
        self.waits += 1
        if self.wait_raises is not None:
            raise self.wait_raises
        if self.wait_hangs:
            await asyncio.Event().wait()
        return self.returncode


class FakeGit:
    """Replaces the spawn and ``os.killpg``; records both."""

    def __init__(self, monkeypatch) -> None:
        self.processes: list[FakeProcess] = []
        self.calls: list[tuple[tuple, dict]] = []
        self.kills: list[tuple[int, int]] = []
        self.spawn_error: BaseException | None = None
        self.kill_error: BaseException | None = None
        monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", self._spawn)
        monkeypatch.setattr(foreman.os, "killpg", self._killpg)

    def script(self, *processes: FakeProcess) -> None:
        self.processes = list(processes)

    async def _spawn(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.spawn_error is not None:
            raise self.spawn_error
        return self.processes[len(self.calls) - 1]

    def _killpg(self, pid, sig):
        self.kills.append((pid, sig))
        if self.kill_error is not None:
            raise self.kill_error

    def argvs(self) -> list[tuple]:
        return [args for args, _ in self.calls]


@pytest.fixture
def git(monkeypatch):
    return FakeGit(monkeypatch)


@pytest.fixture
def quick_bound(monkeypatch):
    """Expire the git bound at once, leaving its value and the log line alone."""
    real_wait_for = asyncio.wait_for

    async def wait_for(awaitable, timeout):
        if timeout == foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS:
            timeout = 0.05
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(foreman.asyncio, "wait_for", wait_for)


def spec_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "MILESTONE_1.md"
    path.write_text(text, encoding="utf-8")
    return path


def assert_call_options(git: FakeGit, project_path: Path) -> None:
    assert git.calls
    for _, kwargs in git.calls:
        assert kwargs["cwd"] == str(project_path)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True


def test_constants():
    assert foreman._GIT_SUBPROCESS_TIMEOUT_SECONDS == 10
    assert foreman._GIT_REAP_TIMEOUT_SECONDS == 2
    assert foreman._GIT_TIMEOUT_RETURNCODE == 124
    assert foreman._COMMIT_TITLE_MAX_CHARS == 60
    assert foreman._PHASE_LOG_TAIL_CHARS == 500


def test_tail():
    assert foreman._tail(None, 3) == ""
    assert foreman._tail("abcdef", 3) == "def"
    assert foreman._tail("ab", 3) == "ab"


class TestMilestoneTitle:
    @pytest.mark.parametrize(
        "heading",
        [
            "## Milestone 1: Title",
            "### Milestone 1 - Title",
            "#### Milestone 1 \N{EM DASH} Title",
        ],
    )
    def test_every_heading_form(self, tmp_path, heading):
        path = spec_file(tmp_path, f"intro\n{heading}\nbody\n")
        assert foreman._milestone_title(path) == "Title"

    @pytest.mark.parametrize(
        "text",
        [
            "# Milestone 7: X\n",
            "##### Milestone 7: X\n",
            "### Milestone 13: \n**Objective:** do x\n",
            "### Milestone 13:\n\n## Next\n",
            "no heading\n",
        ],
    )
    def test_no_title(self, tmp_path, text):
        assert foreman._milestone_title(spec_file(tmp_path, text)) is None

    def test_every_backtick_is_removed(self, tmp_path):
        path = spec_file(
            tmp_path, "### Milestone 5: `_compute_scope_map` \N{EM DASH} Scoping\n"
        )
        assert (
            foreman._milestone_title(path)
            == "_compute_scope_map \N{EM DASH} Scoping"
        )

    def test_whitespace_is_collapsed(self, tmp_path):
        path = spec_file(tmp_path, "### Milestone 5: Two \t  words  \n")
        assert foreman._milestone_title(path) == "Two words"

    def test_a_cut_at_a_space_leaves_no_trailing_space(self, tmp_path):
        path = spec_file(tmp_path, f"### Milestone 5: {'a' * 59} more text\n")
        assert foreman._milestone_title(path) == "a" * 59

    def test_missing_file(self, tmp_path):
        assert foreman._milestone_title(tmp_path / "absent.md") is None

    async def test_non_utf8_spec(self, tmp_path, git, log):
        path = tmp_path / "MILESTONE_3.md"
        path.write_bytes(b"### Milestone 3: Title \xff\n")
        git.script(FakeProcess(), FakeProcess())

        assert foreman._milestone_title(path) is None
        result = await foreman._run_git_commit(tmp_path, 3, path, log)
        assert result == (0, "feat: MILESTONE_3")


class TestRunGitCommit:
    @pytest.mark.parametrize(
        ("text", "subject"),
        [
            ("## Milestone 4: Title\n", "feat: MILESTONE_4 - Title"),
            ("### Milestone 4 - Title\n", "feat: MILESTONE_4 - Title"),
            ("#### Milestone 4 \N{EM DASH} Title\n", "feat: MILESTONE_4 - Title"),
            ("### Milestone 4:\n\n## Next\n", "feat: MILESTONE_4"),
            (None, "feat: MILESTONE_4"),
        ],
    )
    async def test_git_commit_subject_property(
        self, tmp_path, git, log, text, subject
    ):
        path = tmp_path / "absent.md" if text is None else spec_file(tmp_path, text)
        git.script(FakeProcess(), FakeProcess())

        returncode, written = await foreman._run_git_commit(tmp_path, 4, path, log)

        assert returncode == 0
        assert written.startswith("feat: MILESTONE_4")
        assert written == subject

    async def test_two_exec_calls_and_no_allow_empty(
        self, tmp_path, git, log, caplog
    ):
        path = spec_file(tmp_path, "### Milestone 2: Title\n")
        git.script(FakeProcess(), FakeProcess())

        _, subject = await foreman._run_git_commit(tmp_path, 2, path, log)

        assert git.argvs() == [
            ("git", "add", "."),
            ("git", "commit", "-m", subject),
        ]
        assert "--allow-empty" not in [a for argv in git.argvs() for a in argv]
        assert_call_options(git, tmp_path)
        assert caplog.records == []

    async def test_git_add_failure_skips_commit(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(returncode=128, stderr=b"fatal: \xff"))

        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", log
        )

        assert result == (128, "feat: MILESTONE_2")
        assert len(git.calls) == 1
        assert messages(caplog) == [
            f"git add exited 128 in {tmp_path} \N{EM DASH} no commit written. "
            "stderr_tail='fatal: \N{REPLACEMENT CHARACTER}'"
        ]

    async def test_git_commit_failure(self, tmp_path, git, log, caplog):
        git.script(
            FakeProcess(),
            FakeProcess(returncode=1, stdout=b"out \xff", stderr=b"x" * 600),
        )

        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", log
        )

        assert result == (1, "feat: MILESTONE_2")
        assert messages(caplog) == [
            f"git commit exited 1 in {tmp_path}. "
            "stdout_tail='out \N{REPLACEMENT CHARACTER}' "
            f"stderr_tail='{'x' * 500}'"
        ]

    @pytest.mark.parametrize(
        ("hung", "what"), [(0, "git add"), (1, "git commit")]
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, git, log, caplog, quick_bound, hung, what
    ):
        processes = [FakeProcess() for _ in range(hung)]
        processes.append(FakeProcess(hang=True))
        git.script(*processes)

        result = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", log
        )

        assert result == (124, "feat: MILESTONE_2")
        assert len(git.calls) == hung + 1
        assert git.kills == [(PID, signal.SIGKILL)]
        assert processes[-1].waits == 1
        assert messages(caplog) == [timeout_line(what, tmp_path)]

    async def test_group_already_gone(self, tmp_path, git, log, quick_bound):
        process = FakeProcess(hang=True)
        git.script(process)
        git.kill_error = ProcessLookupError()

        returncode, _ = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", log
        )

        assert returncode == 124
        assert git.kills == [(PID, signal.SIGKILL)]
        assert process.waits == 1

    async def test_the_reap_is_bounded(
        self, tmp_path, git, log, quick_bound, monkeypatch
    ):
        monkeypatch.setattr(foreman, "_GIT_REAP_TIMEOUT_SECONDS", 0.05)
        git.script(FakeProcess(hang=True, wait_hangs=True))
        started = time.monotonic()

        returncode, _ = await foreman._run_git_commit(
            tmp_path, 2, tmp_path / "absent.md", log
        )

        assert returncode == 124
        assert time.monotonic() - started < 1.5

    async def test_another_reap_error_propagates(
        self, tmp_path, git, log, quick_bound
    ):
        git.script(FakeProcess(hang=True, wait_raises=RuntimeError("x")))

        with pytest.raises(RuntimeError, match="^x$"):
            await foreman._run_git_commit(tmp_path, 2, tmp_path / "absent.md", log)

    async def test_spawn_oserror_propagates(self, tmp_path, git, log):
        git.spawn_error = OSError("no git")

        with pytest.raises(OSError, match="no git"):
            await foreman._run_git_commit(tmp_path, 2, tmp_path / "absent.md", log)

    async def test_cancellation_kills_and_reraises(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(raises=asyncio.CancelledError()))

        with pytest.raises(asyncio.CancelledError):
            await foreman._run_git_commit(tmp_path, 2, tmp_path / "absent.md", log)

        assert git.kills == [(PID, signal.SIGKILL)]
        assert caplog.records == []


class TestRunGitAmend:
    async def test_two_calls(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(), FakeProcess())

        assert await foreman._run_git_amend(tmp_path, log) == 0
        assert git.argvs() == [
            ("git", "add", "."),
            ("git", "commit", "--amend", "--no-edit"),
        ]
        assert_call_options(git, tmp_path)
        assert caplog.records == []

    async def test_add_failure_skips_the_amend(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(returncode=128, stderr=b"bad"))

        assert await foreman._run_git_amend(tmp_path, log) == 128
        assert len(git.calls) == 1
        assert messages(caplog) == [
            f"git add exited 128 in {tmp_path} \N{EM DASH} skipping the amend. "
            "stderr_tail='bad'"
        ]

    async def test_amend_failure_returns_rc(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(), FakeProcess(returncode=3, stderr=b"bad"))

        assert await foreman._run_git_amend(tmp_path, log) == 3
        assert messages(caplog) == [
            f"git commit --amend exited 3 in {tmp_path}. stderr_tail='bad'"
        ]

    @pytest.mark.parametrize(
        ("hung", "what"), [(0, "git add"), (1, "git commit --amend")]
    )
    async def test_bounded_timeout_kills_and_returns_124(
        self, tmp_path, git, log, caplog, quick_bound, hung, what
    ):
        processes = [FakeProcess() for _ in range(hung)]
        processes.append(FakeProcess(hang=True))
        git.script(*processes)

        assert await foreman._run_git_amend(tmp_path, log) == 124
        assert len(git.calls) == hung + 1
        assert git.kills == [(PID, signal.SIGKILL)]
        assert processes[-1].waits == 1
        assert messages(caplog) == [timeout_line(what, tmp_path)]

    async def test_spawn_oserror_propagates(self, tmp_path, git, log):
        git.spawn_error = OSError("no git")

        with pytest.raises(OSError, match="no git"):
            await foreman._run_git_amend(tmp_path, log)

    async def test_cancellation_kills_and_reraises(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(raises=asyncio.CancelledError()))

        with pytest.raises(asyncio.CancelledError):
            await foreman._run_git_amend(tmp_path, log)

        assert git.kills == [(PID, signal.SIGKILL)]
        assert caplog.records == []

    async def test_logs_through_the_passed_logger(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(returncode=128))

        await foreman._run_git_amend(
            tmp_path, logging.getLogger("some.other.logger")
        )

        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert errors
        assert {r.name for r in errors} == {"some.other.logger"}


class TestRunGitIntentToAdd:
    async def test_one_call_and_silent_success(self, tmp_path, git, log, caplog):
        git.script(FakeProcess())

        assert await foreman._run_git_intent_to_add(tmp_path, log) == 0
        assert git.argvs() == [("git", "add", "--intent-to-add", ".")]
        assert_call_options(git, tmp_path)
        assert caplog.records == []

    async def test_failure_warns(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(returncode=128, stderr=b"fatal \xff"))

        assert await foreman._run_git_intent_to_add(tmp_path, log) == 128
        records = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert [(r.name, r.levelno, r.getMessage()) for r in records] == [
            (
                LOGGER_NAME,
                logging.WARNING,
                f"git add --intent-to-add exited 128 in {tmp_path} \N{EM DASH} "
                "Phase 2 runs without it. "
                "stderr_tail='fatal \N{REPLACEMENT CHARACTER}'",
            )
        ]

    async def test_hang(self, tmp_path, git, log, caplog, quick_bound):
        process = FakeProcess(hang=True)
        git.script(process)

        assert await foreman._run_git_intent_to_add(tmp_path, log) == 124
        assert git.kills == [(PID, signal.SIGKILL)]
        assert process.waits == 1
        assert messages(caplog) == [
            timeout_line("git add --intent-to-add", tmp_path)
        ]
        assert messages(caplog, logging.WARNING) == []

    async def test_cancellation_kills_and_reraises(self, tmp_path, git, log, caplog):
        git.script(FakeProcess(raises=asyncio.CancelledError()))

        with pytest.raises(asyncio.CancelledError):
            await foreman._run_git_intent_to_add(tmp_path, log)

        assert git.kills == [(PID, signal.SIGKILL)]
        assert caplog.records == []

    async def test_spawn_oserror_propagates(self, tmp_path, git, log):
        git.spawn_error = OSError("no git")

        with pytest.raises(OSError, match="no git"):
            await foreman._run_git_intent_to_add(tmp_path, log)


class TestVerifyCanonicalCommit:
    @pytest.mark.parametrize(
        ("number", "head", "matched"),
        [
            (1, "feat: MILESTONE_1", True),
            (1, "feat: MILESTONE_1 - Foundation\n", True),
            (1, "feat: MILESTONE_10 - Add scope detection", False),
            (1, "feat: MILESTONE_1: Add scope", False),
            (1, "feat: MILESTONE_1\tx", False),
            (2, "feat: MILESTONE_24 - x", False),
        ],
    )
    async def test_canonical_commit_gate_match(
        self, tmp_path, git, number, head, matched
    ):
        git.script(FakeProcess(stdout=head.encode()))

        result = await foreman._verify_canonical_commit(tmp_path, number)

        assert result == (matched, head.strip())
        assert git.argvs() == [("git", "log", "-1", "--pretty=format:%s")]
        assert_call_options(git, tmp_path)

    async def test_replacement_decoding(self, tmp_path, git):
        git.script(FakeProcess(stdout=b"feat: MILESTONE_1 - caf\xe9\n"))

        assert await foreman._verify_canonical_commit(tmp_path, 1) == (
            True,
            "feat: MILESTONE_1 - caf\N{REPLACEMENT CHARACTER}",
        )

    async def test_non_zero_exit(self, tmp_path, git):
        git.script(FakeProcess(returncode=128, stderr=b"  fatal: \xff\n"))

        assert await foreman._verify_canonical_commit(tmp_path, 1) == (
            False,
            "git log exited 128: fatal: \N{REPLACEMENT CHARACTER}",
        )

    async def test_timeout(self, tmp_path, git, log, caplog, quick_bound):
        process = FakeProcess(hang=True)
        git.script(process)

        assert await foreman._verify_canonical_commit(tmp_path, 1) == (
            False,
            f"git log timed out after 10s in {tmp_path}",
        )
        assert git.kills == [(PID, signal.SIGKILL)]
        assert process.waits == 1
        assert caplog.records == []

    async def test_oserror(self, tmp_path, git):
        git.spawn_error = OSError("no git")

        assert await foreman._verify_canonical_commit(tmp_path, 1) == (
            False,
            "git log could not be started: OSError('no git')",
        )

    async def test_cancelled_before_the_process_exists(self, tmp_path, git):
        git.spawn_error = asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await foreman._verify_canonical_commit(tmp_path, 1)

        assert git.kills == []


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout


async def test_intent_to_add_in_a_real_repository(tmp_path, log):
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "--quiet")
    run_git(repo, "config", "user.name", "Test")
    run_git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("readme\n")
    run_git(repo, "add", "README.md")
    run_git(repo, "commit", "--quiet", "-m", "initial")
    (repo / ".gitignore").write_text("ignored.txt\n")
    (repo / "new.py").write_text("FIRST = 1\nSECOND = 2\n")
    (repo / "ignored.txt").write_text("ignored\n")
    head = run_git(repo, "rev-parse", "HEAD")

    assert await foreman._run_git_intent_to_add(repo, log) == 0

    tracked = run_git(repo, "ls-files").splitlines()
    assert "new.py" in tracked
    assert "ignored.txt" not in tracked
    assert "+FIRST = 1\n+SECOND = 2\n" in run_git(repo, "diff", "--", "new.py")
    assert run_git(repo, "rev-parse", "HEAD") == head

    spec = spec_file(tmp_path, "### Milestone 1: Title\n")
    result = await foreman._run_git_commit(repo, 1, spec, log)

    assert result == (0, "feat: MILESTONE_1 - Title")
    assert run_git(repo, "show", "HEAD:new.py") == "FIRST = 1\nSECOND = 2\n"
    assert run_git(repo, "status", "--porcelain") == ""
    assert await foreman._verify_canonical_commit(repo, 1) == (True, result[1])

    (repo / "state.json").write_text("{}\n")
    assert await foreman._run_git_amend(repo, log) == 0
    assert run_git(repo, "show", "HEAD:state.json") == "{}\n"
    assert run_git(repo, "status", "--porcelain") == ""


def is_dead(pid: int) -> bool:
    """A zombie counts as dead: nothing in the container may reap it."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    return stat.rpartition(")")[2].split()[0] in ("Z", "X")


async def wait_until(condition) -> bool:
    deadline = time.monotonic() + 3
    while not condition():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


@pytest.fixture
def hanging_git(tmp_path, monkeypatch):
    """A ``git`` on ``PATH`` that hangs with a grandchild holding its pipes.

    Yields the file the grandchild's pid is written to.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "grandchild.pid"
    script = bin_dir / "git"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 30 &\n"
        f'echo $! > "{pid_file}.tmp"\n'
        f'mv "{pid_file}.tmp" "{pid_file}"\n'
        "exec sleep 30\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    yield pid_file
    if pid_file.exists():
        pid = int(pid_file.read_text())
        if not is_dead(pid):
            os.kill(pid, signal.SIGKILL)


async def test_a_git_hang_held_by_a_grandchild_is_bounded(
    tmp_path, hanging_git, log, monkeypatch
):
    monkeypatch.setattr(foreman, "_GIT_SUBPROCESS_TIMEOUT_SECONDS", 1)
    started = time.monotonic()

    returncode, _ = await foreman._run_git_commit(
        tmp_path, 1, tmp_path / "absent.md", log
    )

    assert returncode == 124
    assert time.monotonic() - started < 1 + foreman._GIT_REAP_TIMEOUT_SECONDS
    grandchild = int(hanging_git.read_text())
    assert await wait_until(lambda: is_dead(grandchild))
    # Lets the pipe transports close inside this test's loop.
    await asyncio.sleep(0.2)


@pytest.mark.parametrize(
    "call",
    [
        lambda path, log: foreman._run_git_amend(path, log),
        lambda path, log: foreman._verify_canonical_commit(path, 1),
    ],
    ids=["amend", "verify"],
)
async def test_cancelling_a_running_git_call_kills_its_group(
    tmp_path, hanging_git, log, caplog, monkeypatch, call
):
    real_spawn = asyncio.create_subprocess_exec
    spawned = asyncio.Event()

    async def spawn(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        spawned.set()
        return process

    monkeypatch.setattr(foreman.asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(call(tmp_path, log))
    await asyncio.wait_for(spawned.wait(), timeout=3)
    # The spawn has returned; now wait for the grandchild whose death is checked.
    assert await wait_until(hanging_git.exists)
    grandchild = int(hanging_git.read_text())
    assert not is_dead(grandchild)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await wait_until(lambda: is_dead(grandchild))
    assert [r for r in caplog.records if r.name == LOGGER_NAME] == []
    await asyncio.sleep(0.2)
