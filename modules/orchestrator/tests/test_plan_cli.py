"""Tests for the plan CLI.

Every test runs with ``DELTA_FRAMEWORK_ROOT`` set to its ``tmp_path`` and with
the per-call log switch patched, so no test writes into the real ``data/`` or
installs a global log handler.
"""
import ast
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call

import pytest

import app.core.agents.engineering as engineering
import app.core.llm_factory as llm_factory
import scripts.plan as plan_cli
from app.core.persistence import Thread, ThreadRepository

PLAN_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "plan.py"
DIRECTIVE_TEXT = "# Directive\n\nBuild the thing.\n"


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def log_switch(monkeypatch):
    switch = MagicMock()
    monkeypatch.setattr(llm_factory, "log_calls_to_stderr", switch)
    return switch


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "directive.md"
    path.write_text(DIRECTIVE_TEXT, encoding="utf-8")
    return path


@pytest.fixture
def agent_class(monkeypatch):
    mock = MagicMock()
    mock.return_value.execute = AsyncMock(return_value={})
    monkeypatch.setattr(engineering, "LSEAgent", mock)
    return mock


class FakeRepository:
    """Records ``close`` when it is called, and separately when it is awaited."""

    def __init__(self):
        self.thread = Thread(UUID="Fake-Thread-UUID")
        self.close_calls = []
        self.closed = 0

    async def create(self):
        return self.thread

    def close(self):
        self.close_calls.append("close")

        async def _close():
            self.closed += 1

        return _close()


@pytest.fixture
def repository(monkeypatch):
    fake = FakeRepository()
    factory = MagicMock(return_value=fake)
    monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", factory)
    fake.factory = factory
    return fake


def _milestones_dir(root: Path, name: str = "demo") -> Path:
    return root / "data" / name / ".ai" / "milestones"


# --- module top ---


def _is_path_insert(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func) == "sys.path.insert"
    )


def _imports_app(node: ast.stmt) -> bool:
    if isinstance(node, ast.Import):
        return any(alias.name.split(".")[0] == "app" for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").split(".")[0] == "app"
    return False


def test_path_inserts_are_top_level_and_load_dotenv_follows_them():
    body = ast.parse(PLAN_SCRIPT.read_text(encoding="utf-8")).body
    inserts = [i for i, node in enumerate(body) if _is_path_insert(node)]
    first_app_import = next(i for i, node in enumerate(body) if _imports_app(node))
    dotenv_calls = [
        i
        for i, node in enumerate(body)
        if isinstance(node, ast.Expr) and ast.unparse(node.value) == "load_dotenv()"
    ]

    assert len(inserts) == 2
    assert max(inserts) < first_app_import
    assert dotenv_calls
    assert min(dotenv_calls) > max(inserts)


def test_path_inserts_name_both_source_trees():
    body = ast.parse(PLAN_SCRIPT.read_text(encoding="utf-8")).body
    inserted = " ".join(ast.unparse(node) for node in body if _is_path_insert(node))

    assert "parents[1] / 'src'" in inserted
    assert "parents[2] / 'core' / 'src'" in inserted


# --- path resolution ---


def test_app_root_exists_matches_the_filesystem():
    assert plan_cli._app_root_exists() is True
    assert Path("/app").exists() is True


def test_app_root_exists_asks_about_app(monkeypatch):
    with monkeypatch.context() as patched:
        patched.setattr(Path, "exists", lambda self: str(self) != "/app")
        result = plan_cli._app_root_exists()

    assert result is False


def test_env_root_wins_over_app_root(tmp_path, monkeypatch):
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)

    assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
    assert plan_cli._resolve_project_path() == tmp_path / "data"


def _clear_root(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
    else:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", value)


@pytest.mark.parametrize("value", [None, ""])
def test_app_tier(tmp_path, monkeypatch, value):
    _clear_root(monkeypatch, value)
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
    monkeypatch.chdir(tmp_path)

    assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")
    assert plan_cli._resolve_project_path() == Path("/app/data")


@pytest.mark.parametrize("value", [None, ""])
def test_cwd_tier(tmp_path, monkeypatch, value):
    _clear_root(monkeypatch, value)
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
    monkeypatch.chdir(tmp_path)

    assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
    assert plan_cli._resolve_project_path() == tmp_path / "data"


# --- arguments ---


def test_parse_arguments_accepts_build_and_directive():
    args = plan_cli.parse_arguments(["--directive", "d.md", "--build", "demo"])

    assert (args.directive, args.build, args.dry_run) == ("d.md", "demo", False)


def test_help_lists_build(capsys):
    with pytest.raises(SystemExit) as exit_info:
        plan_cli.parse_arguments(["--help"])

    out = capsys.readouterr().out
    assert exit_info.value.code == 0
    assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)


def test_project_option_is_refused(directive, capsys):
    with pytest.raises(SystemExit) as exit_info:
        plan_cli.parse_arguments(["--directive", str(directive), "--project", "demo"])

    assert exit_info.value.code == 2
    assert capsys.readouterr().err.rstrip().endswith("did you mean --build demo?")


async def test_project_is_refused_before_inputs_are_validated(monkeypatch):
    validate = MagicMock()
    monkeypatch.setattr(plan_cli, "validate_inputs", validate)

    with pytest.raises(SystemExit) as exit_info:
        await plan_cli.main(["--directive", "/no/such.md", "--project", "demo"])

    assert exit_info.value.code == 2
    validate.assert_not_called()


# --- validation ---


def test_missing_directive_is_checked_before_the_name(tmp_path):
    with pytest.raises(FileNotFoundError):
        plan_cli.validate_inputs(str(tmp_path / "missing.md"), "..")


def test_a_directory_is_a_missing_directive(tmp_path):
    with pytest.raises(FileNotFoundError):
        plan_cli.validate_inputs(str(tmp_path), "demo")


@pytest.mark.parametrize(
    "name",
    ["..", ".", "...", ".hidden", "a..b", "name\n", "a/b", "a\\b", "a:b", "a b", ""],
)
def test_invalid_project_names(directive, name):
    with pytest.raises(ValueError):
        plan_cli.validate_inputs(str(directive), name)


@pytest.mark.parametrize("name", ["demo", "name", "dl-56-1", "a.b", "_x", "A9."])
def test_valid_project_names(directive, name):
    assert plan_cli.validate_inputs(str(directive), name) is None


def test_project_name_pattern_is_canonical():
    assert plan_cli._PROJECT_NAME_RE.pattern == (
        r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
    )


# --- bootstrap, context and state ---


def test_bootstrap_creates_and_is_idempotent(tmp_path):
    first = plan_cli.bootstrap_project_directory("demo")
    second = plan_cli.bootstrap_project_directory("demo")

    assert first == second == _milestones_dir(tmp_path)
    assert first.is_dir()


def test_load_context(tmp_path, directive, monkeypatch):
    monkeypatch.chdir(tmp_path)

    context = plan_cli.load_context("demo", "directive.md")

    assert context == {
        "project_name": "demo",
        "project_root": tmp_path / "data" / "demo",
        "directive": DIRECTIVE_TEXT,
        "directive_path": str(directive),
    }


def test_initialize_graph_state(tmp_path):
    context = {
        "project_name": "demo",
        "project_root": tmp_path / "data" / "demo",
        "directive": "the directive",
        "directive_path": "/x/d.md",
    }
    thread = Thread(UUID="AbCdEf-Mixed-Case")

    assert plan_cli.initialize_graph_state(context, thread) == {
        "agent_name": "lead_systems_engineer",
        "directive": "the directive",
        "project_context": str(tmp_path / "data" / "demo"),
        "milestones_content": [],
        "metadata": {
            "thread": thread,
            "directive_path": "/x/d.md",
            "thread_uuid": "AbCdEf-Mixed-Case",
        },
    }


def test_does_not_construct_thread_repository(monkeypatch):
    repository_class = MagicMock()
    thread = Thread(UUID="given")
    thread_class = MagicMock()
    monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", repository_class)
    monkeypatch.setattr(plan_cli.persistence, "Thread", thread_class)

    state = plan_cli.initialize_graph_state({}, thread)

    repository_class.assert_not_called()
    thread_class.assert_not_called()
    assert state["metadata"]["thread"] is thread


# --- runs ---


@pytest.mark.parametrize(
    "function",
    [plan_cli.run_dry_run, plan_cli.run_planning_workflow, plan_cli.main],
)
def test_entry_points_are_coroutine_functions(function):
    assert inspect.iscoroutinefunction(function)


async def test_dry_run(
    tmp_path, directive, agent_class, log_switch, monkeypatch, capsys
):
    create_client = MagicMock()
    repository_class = MagicMock()
    monkeypatch.setattr(llm_factory, "create_llm_client", create_client)
    monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", repository_class)

    code = await plan_cli.main(
        ["--directive", str(directive), "--build", "demo", "--dry-run"]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert out == f"[DRY RUN] Project: demo\n[DRY RUN] Directive: {directive}\n"
    assert _milestones_dir(tmp_path).is_dir()
    agent_class.assert_not_called()
    create_client.assert_not_called()
    repository_class.assert_not_called()
    log_switch.assert_not_called()


async def test_run_constructs_the_agent_and_awaits_execute(
    directive, agent_class, repository, log_switch, capsys
):
    code = await plan_cli.run_planning_workflow(str(directive), "demo")

    assert code == 0
    assert agent_class.call_args_list == [call()]
    execute = agent_class.return_value.execute
    execute.assert_awaited_once()
    state = execute.await_args.args[0]
    assert state["metadata"]["thread"] is repository.thread
    assert state["directive"] == DIRECTIVE_TEXT
    assert capsys.readouterr().out == "Thread: Fake-Thread-UUID\n"
    assert log_switch.call_count == 1


async def test_run_opens_the_canonical_database(
    tmp_path, directive, agent_class, repository
):
    await plan_cli.run_planning_workflow(str(directive), "demo")

    assert repository.factory.call_args_list == [
        call(db_path=str(tmp_path / "data" / "threads.db"))
    ]


async def test_run_validates_before_bootstrapping(
    directive, agent_class, repository, monkeypatch
):
    events = MagicMock()
    monkeypatch.setattr(plan_cli, "validate_inputs", events.validate)
    monkeypatch.setattr(plan_cli, "bootstrap_project_directory", events.bootstrap)

    await plan_cli.run_planning_workflow(str(directive), "demo")

    assert events.mock_calls == [
        call.validate(str(directive), "demo"),
        call.bootstrap("demo"),
    ]


async def test_log_switch_is_called_before_the_repository_is_built(
    directive, agent_class, repository, log_switch
):
    constructed_at_switch = []
    log_switch.side_effect = lambda: constructed_at_switch.append(
        repository.factory.call_count
    )

    await plan_cli.run_planning_workflow(str(directive), "demo")

    assert constructed_at_switch == [0]
    assert repository.factory.call_count == 1


async def test_close_is_called_once_on_success(directive, agent_class, repository):
    await plan_cli.run_planning_workflow(str(directive), "demo")

    assert repository.close_calls == ["close"]
    assert repository.closed == 1


async def test_close_is_called_once_when_the_agent_raises(
    directive, agent_class, repository, capsys
):
    agent_class.return_value.execute.side_effect = RuntimeError("agent failed")

    with pytest.raises(RuntimeError, match="agent failed"):
        await plan_cli.run_planning_workflow(str(directive), "demo")

    assert repository.close_calls == ["close"]
    assert repository.closed == 1
    assert "Thread:" not in capsys.readouterr().out


async def test_repository_failure_propagates(directive, agent_class, monkeypatch):
    monkeypatch.setattr(
        plan_cli.persistence,
        "ThreadRepository",
        MagicMock(side_effect=RuntimeError("boom")),
    )

    with pytest.raises(RuntimeError, match="boom"):
        await plan_cli.run_planning_workflow(str(directive), "demo")

    agent_class.assert_not_called()


async def test_emitted_uuid_roundtrips_against_persisted_value(
    tmp_path, directive, agent_class, capsys
):
    """A file database, so a second connection can see the committed row."""
    await plan_cli.run_planning_workflow(str(directive), "demo")
    emitted = capsys.readouterr().out.removeprefix("Thread: ").rstrip("\n")

    reader = ThreadRepository(db_path=str(tmp_path / "data" / "threads.db"))
    try:
        assert await reader.read(emitted) is not None
        # Negative control: a thread made inline was never persisted.
        assert await reader.read(Thread().UUID) is None
    finally:
        await reader.close()


# --- main's error handling ---


def _argv(directive_path, name="demo"):
    return ["--directive", str(directive_path), "--build", name]


async def test_main_reraises_value_error(tmp_path, directive):
    with pytest.raises(ValueError):
        await plan_cli.main(_argv(directive, ".."))

    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
async def test_main_reports_a_missing_directive(tmp_path, capsys, extra):
    missing = tmp_path / "missing.md"

    code = await plan_cli.main(_argv(missing) + extra)

    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == f"Error: Directive file not found: {missing}\n"
    assert captured.out == ""
    assert not (tmp_path / "data" / "demo").exists()


async def test_main_prints_a_traceback_for_other_errors(
    directive, agent_class, repository, capsys
):
    agent_class.return_value.execute.side_effect = RuntimeError("agent failed")

    code = await plan_cli.main(_argv(directive))

    err = capsys.readouterr().err
    assert code == 1
    assert "Traceback" in err
    assert "RuntimeError: agent failed" in err


# --- bare-file execution ---


def test_bare_file_dry_run(tmp_path, directive):
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["DELTA_FRAMEWORK_ROOT"] = str(tmp_path)

    result = subprocess.run(
        [sys.executable, str(PLAN_SCRIPT), *_argv(directive), "--dry-run"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert "[DRY RUN] Project: demo\n" in result.stdout
    assert f"[DRY RUN] Directive: {directive}\n" in result.stdout
    assert "Thread:" not in result.stdout
    assert _milestones_dir(tmp_path).is_dir()
