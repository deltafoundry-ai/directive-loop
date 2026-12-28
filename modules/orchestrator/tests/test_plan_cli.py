"""Plan CLI tests."""

import ast
import asyncio
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

import app.core.persistence as persistence
import scripts.plan as plan_cli

PLAN_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "plan.py"

AGENT_TARGET = "app.core.agents.engineering.LSEAgent"
LLM_CLIENT_TARGET = "app.core.llm_factory.create_llm_client"
LOG_SWITCH_TARGET = "app.core.llm_factory.log_calls_to_stderr"

DIRECTIVE_TEXT = "# Directive\n\nBuild the thing.\n"


@pytest.fixture(autouse=True)
def framework_root(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))


@pytest.fixture(autouse=True)
def log_switch():
    """No test leaves a logging handler attached to stderr."""
    with patch(LOG_SWITCH_TARGET) as switch:
        yield switch


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "directive.md"
    path.write_text(DIRECTIVE_TEXT, encoding="utf-8")
    return path


@pytest.fixture
def agent_cls():
    with patch(AGENT_TARGET) as cls:
        cls.return_value.execute = AsyncMock()
        yield cls


def _fake_repository(thread=None):
    repo = MagicMock()
    repo.create = AsyncMock(return_value=thread or persistence.Thread(UUID="T-1"))
    repo.close = AsyncMock()
    return repo


@pytest.fixture
def repo():
    fake = _fake_repository()
    with patch.object(plan_cli.persistence, "ThreadRepository", return_value=fake):
        yield fake


async def _read_back(db_path: Path, uuid: str):
    reader = persistence.ThreadRepository(db_path=str(db_path))
    try:
        return await reader.read(uuid)
    finally:
        await reader.close()


# Persistence


async def test_emitted_uuid_roundtrips_against_persisted_value(
    tmp_path, directive, agent_cls, capsys
):
    assert await plan_cli.run_planning_workflow(directive, "demo") == 0

    emitted = re.fullmatch(r"Thread: (\S+)\n", capsys.readouterr().out).group(1)
    db_path = tmp_path / "data" / "threads.db"
    assert await _read_back(db_path, emitted) is not None
    # Negative control: a thread that was only instantiated is not there.
    assert await _read_back(db_path, persistence.Thread().UUID) is None


async def test_agent_is_built_once_and_awaited_with_the_created_thread(
    tmp_path, directive, agent_cls, repo
):
    thread = repo.create.return_value

    assert await plan_cli.run_planning_workflow(directive, "demo") == 0

    agent_cls.assert_called_once_with()
    execute = agent_cls.return_value.execute
    execute.assert_awaited_once()
    state = execute.await_args.args[0]
    assert state["metadata"]["thread"] is thread
    assert state["directive"] == DIRECTIVE_TEXT
    assert state["project_context"] == str(tmp_path / "data" / "demo")
    repo.create.assert_awaited_once_with()


async def test_repository_is_built_on_the_resolved_database(
    tmp_path, directive, agent_cls
):
    with patch.object(
        plan_cli.persistence, "ThreadRepository", return_value=_fake_repository()
    ) as repo_cls:
        await plan_cli.run_planning_workflow(directive, "demo")

    repo_cls.assert_called_once_with(db_path=str(tmp_path / "data" / "threads.db"))


@pytest.mark.parametrize("failure", [None, RuntimeError("agent failed")])
async def test_close_is_called_exactly_once(directive, agent_cls, repo, failure):
    agent_cls.return_value.execute.side_effect = failure

    if failure is None:
        assert await plan_cli.run_planning_workflow(directive, "demo") == 0
    else:
        with pytest.raises(RuntimeError, match="agent failed"):
            await plan_cli.run_planning_workflow(directive, "demo")

    assert repo.close.call_args_list == [call()]
    assert repo.close.await_count == 1


async def test_repository_constructor_failure_propagates(directive, agent_cls):
    with patch.object(
        plan_cli.persistence, "ThreadRepository", side_effect=RuntimeError("boom")
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await plan_cli.run_planning_workflow(directive, "demo")

    agent_cls.assert_not_called()


# The log switch


async def test_dry_run_leaves_the_log_switch_uncalled(directive, log_switch):
    assert await plan_cli.main(
        ["--directive", str(directive), "--build", "demo", "--dry-run"]
    ) == 0

    log_switch.assert_not_called()


async def test_log_switch_is_called_once_before_the_repository(
    directive, agent_cls, log_switch
):
    with patch.object(
        plan_cli.persistence, "ThreadRepository", return_value=_fake_repository()
    ) as repo_cls:
        built_at_switch = []
        log_switch.side_effect = lambda: built_at_switch.append(repo_cls.call_count)

        await plan_cli.run_planning_workflow(directive, "demo")

    assert built_at_switch == [0]


# Dry run


async def test_does_not_construct_thread_repository(tmp_path, directive, capsys):
    with (
        patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls,
        patch(AGENT_TARGET) as agent_mock,
        patch(LLM_CLIENT_TARGET) as client_mock,
    ):
        assert await plan_cli.run_dry_run(directive, "demo") == 0

    repo_cls.assert_not_called()
    agent_mock.assert_not_called()
    client_mock.assert_not_called()
    assert capsys.readouterr().out == (
        f"[DRY RUN] Project: demo\n[DRY RUN] Directive: {directive}\n"
    )
    assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()


def test_bare_file_dry_run_without_pythonpath(tmp_path, directive):
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["DELTA_FRAMEWORK_ROOT"] = str(tmp_path)

    result = subprocess.run(
        [
            sys.executable,
            str(PLAN_SCRIPT),
            "--directive",
            str(directive),
            "--build",
            "demo",
            "--dry-run",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert "[DRY RUN] Project: demo\n" in result.stdout
    assert "Thread:" not in result.stdout
    assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()


# Module shape


def test_entry_points_are_coroutine_functions():
    assert inspect.iscoroutinefunction(plan_cli.run_dry_run)
    assert inspect.iscoroutinefunction(plan_cli.run_planning_workflow)
    assert inspect.iscoroutinefunction(plan_cli.main)


def test_path_inserts_are_top_level_and_load_dotenv_follows_them():
    body = ast.parse(PLAN_SCRIPT.read_text(encoding="utf-8")).body
    calls = {
        index: ast.unparse(node.value.func)
        for index, node in enumerate(body)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
    }
    inserts = [index for index, name in calls.items() if name == "sys.path.insert"]
    dotenv = [index for index, name in calls.items() if name == "load_dotenv"]
    app_imports = [
        index
        for index, node in enumerate(body)
        if (isinstance(node, ast.Import) and node.names[0].name.startswith("app."))
        or (isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app."))
    ]

    assert len(inserts) == 2
    assert max(inserts) < min(app_imports)
    assert len(dotenv) == 1
    assert dotenv[0] > max(inserts)


# Path resolution


@pytest.mark.parametrize("env_value", [None, ""])
@pytest.mark.parametrize("app_root", [True, False])
def test_resolvers_without_a_framework_root(monkeypatch, tmp_path, env_value, app_root):
    if env_value is None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
    else:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env_value)
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: app_root)
    monkeypatch.chdir(tmp_path)

    data = Path("/app/data") if app_root else tmp_path / "data"
    assert plan_cli._resolve_db_path() == data / "threads.db"
    assert plan_cli._resolve_project_path() == data


def test_framework_root_wins_over_app_root(monkeypatch, tmp_path):
    root = tmp_path / "root"
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)

    assert plan_cli._resolve_db_path() == root / "data" / "threads.db"
    assert plan_cli._resolve_project_path() == root / "data"


def test_app_root_exists_in_the_container():
    assert plan_cli._app_root_exists() is True
    assert Path("/app").exists() is True


# Context and state


def test_load_context_absolutizes_and_keeps_the_directive(
    monkeypatch, tmp_path, directive
):
    monkeypatch.chdir(tmp_path)

    context = plan_cli.load_context("demo", "directive.md")

    assert context == {
        "project_name": "demo",
        "project_root": tmp_path / "data" / "demo",
        "directive": DIRECTIVE_TEXT,
        "directive_path": str(directive),
    }


def test_initialize_graph_state_exact_dict(tmp_path):
    context = {
        "project_name": "demo",
        "project_root": tmp_path / "data" / "demo",
        "directive": "the directive",
        "directive_path": "/x/d.md",
    }
    thread = persistence.Thread(UUID="AbCdEf-Mixed-Case")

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


def test_initialize_graph_state_from_an_empty_context():
    state = plan_cli.initialize_graph_state({}, persistence.Thread())

    assert state["directive"] == ""
    assert state["project_context"] == ""
    assert state["metadata"]["directive_path"] == ""


def test_bootstrap_project_directory_is_repeatable(tmp_path):
    first = plan_cli.bootstrap_project_directory("demo")
    second = plan_cli.bootstrap_project_directory("demo")

    assert first == second == tmp_path / "data" / "demo" / ".ai" / "milestones"
    assert second.is_dir()


# Input validation


def test_project_name_pattern_is_the_shared_literal():
    assert plan_cli._PROJECT_NAME_RE.pattern == (
        r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
    )


@pytest.mark.parametrize(
    "name", ["..", ".", "...", ".hidden", "a..b", "name\n", "", "a/b", "a b", "a:b"]
)
def test_invalid_project_names_are_rejected(directive, name):
    with pytest.raises(ValueError):
        plan_cli.validate_inputs(directive, name)


@pytest.mark.parametrize("name", ["demo", "name", "a.b", "_x", "-x", "dl-59-1"])
def test_valid_project_names_are_accepted(directive, name):
    plan_cli.validate_inputs(directive, name)


def test_a_directory_is_a_missing_directive(tmp_path):
    with pytest.raises(FileNotFoundError):
        plan_cli.validate_inputs(tmp_path, "demo")


@pytest.mark.parametrize("name", ["demo", ".."])
async def test_missing_directive_is_checked_before_anything_is_created(tmp_path, name):
    with pytest.raises(FileNotFoundError):
        await plan_cli.run_planning_workflow(tmp_path / "absent.md", name)

    assert not (tmp_path / "data").exists()


# main


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
async def test_main_reports_a_missing_directive(tmp_path, capsys, extra):
    path = str(tmp_path / "absent.md")

    assert await plan_cli.main(["--directive", path, "--build", "demo", *extra]) == 1

    assert capsys.readouterr().err == f"Error: Directive file not found: {path}\n"
    assert not (tmp_path / "data" / "demo").exists()


async def test_main_reraises_value_error(directive):
    with pytest.raises(ValueError, match="Invalid project name"):
        await plan_cli.main(["--directive", str(directive), "--build", ".."])


async def test_main_prints_a_traceback_for_other_errors(
    directive, agent_cls, repo, capsys
):
    agent_cls.return_value.execute.side_effect = RuntimeError("agent failed")

    assert await plan_cli.main(["--directive", str(directive), "--build", "demo"]) == 1

    captured = capsys.readouterr()
    assert "Traceback" in captured.err
    assert "RuntimeError: agent failed" in captured.err
    assert "Thread:" not in captured.out


async def test_main_propagates_cancellation(directive):
    with patch.object(
        plan_cli, "run_planning_workflow", side_effect=asyncio.CancelledError
    ):
        with pytest.raises(asyncio.CancelledError):
            await plan_cli.main(["--directive", str(directive), "--build", "demo"])


# Arguments


@pytest.mark.parametrize(
    ("argv", "value"),
    [
        (["--directive", "d.md", "--project", "demo"], "demo"),
        (["--directive", "d.md", "--build", "a", "--project", "b"], "b"),
        (["--project", "demo"], "demo"),
        (["--directive", "d.md", "--project=demo"], "demo"),
    ],
)
def test_project_flag_is_refused(argv, value, capsys):
    with pytest.raises(SystemExit) as exit_info:
        plan_cli.parse_arguments(argv)

    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert err.rstrip("\n").endswith(f"did you mean --build {value}?")
    assert "--directive" not in err


def test_bare_project_flag_exits_2():
    with pytest.raises(SystemExit) as exit_info:
        plan_cli.parse_arguments(["--project"])

    assert exit_info.value.code == 2


def test_project_flag_is_refused_from_sys_argv(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["plan.py", "--project", "demo"])

    with pytest.raises(SystemExit):
        plan_cli.parse_arguments()

    assert capsys.readouterr().err.endswith("did you mean --build demo?\n")


def test_help_lists_build(capsys):
    with pytest.raises(SystemExit) as exit_info:
        plan_cli.parse_arguments(["--help"])

    assert exit_info.value.code == 0
    assert re.search(
        r"^  (?:-\w, )?--build(?![\w-])", capsys.readouterr().out, re.MULTILINE
    )


@pytest.mark.parametrize(
    ("argv", "flag"),
    [(["--build", "demo"], "--directive"), (["--directive", "d.md"], "--build")],
)
def test_required_flags(argv, flag, capsys):
    with pytest.raises(SystemExit) as exit_info:
        plan_cli.parse_arguments(argv)

    assert exit_info.value.code == 2
    error_line = capsys.readouterr().err.splitlines()[-1]
    assert error_line.endswith(f"required: {flag}")


def test_parse_arguments_values():
    args = plan_cli.parse_arguments(["--directive", "d.md", "--build", "demo"])

    assert (args.directive, args.build, args.dry_run) == ("d.md", "demo", False)
