"""Tests for the plan CLI."""
import ast
import asyncio
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.core.persistence as persistence
import scripts.plan as plan_cli

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "plan.py"
EXPECTED_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    with patch("app.core.llm_factory.log_calls_to_stderr") as switch:
        yield switch


@pytest.fixture
def switch(framework_root):
    return framework_root


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "directive.md"
    path.write_text("# Directive\n\nBuild the thing.\n", encoding="utf-8")
    return path


def _repo_mock():
    repo = MagicMock()
    repo.create = AsyncMock(return_value=persistence.Thread(UUID="AbCdEf-Mixed-Case"))
    repo.close = MagicMock(side_effect=lambda: asyncio.sleep(0))
    return repo


# ---------- resolution ----------

@pytest.mark.parametrize("env", [None, ""])
def test_container_tier(monkeypatch, tmp_path, env):
    if env is None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
    else:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
    assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")
    assert plan_cli._resolve_project_path() == Path("/app/data")


@pytest.mark.parametrize("env", [None, ""])
def test_cwd_tier(monkeypatch, tmp_path, env):
    if env is None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
    else:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
    assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
    assert plan_cli._resolve_project_path() == tmp_path / "data"


def test_env_tier(tmp_path):
    assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
    assert plan_cli._resolve_project_path() == tmp_path / "data"


def test_app_root_exists_is_path_exists():
    assert plan_cli._app_root_exists() is Path("/app").exists()
    assert plan_cli._app_root_exists() is True


# ---------- argument parsing ----------

def test_project_refused_without_build(directive):
    with pytest.raises(SystemExit) as exc:
        plan_cli.parse_arguments(["--directive", str(directive), "--project", "demo"])
    assert exc.value.code == 2


def test_project_refused_message(directive, capsys):
    with pytest.raises(SystemExit):
        plan_cli.parse_arguments(["--directive", str(directive), "--project", "demo"])
    err = capsys.readouterr().err
    assert err.rstrip("\n").endswith("did you mean --build demo?")
    assert "required" not in err


def test_project_refused_beside_build(directive, capsys):
    with pytest.raises(SystemExit) as exc:
        plan_cli.parse_arguments(
            ["--directive", str(directive), "--build", "a", "--project", "b"]
        )
    assert exc.value.code == 2
    assert capsys.readouterr().err.rstrip("\n").endswith("did you mean --build b?")


def test_build_required(directive):
    with pytest.raises(SystemExit) as exc:
        plan_cli.parse_arguments(["--directive", str(directive)])
    assert exc.value.code == 2


def test_help_lists_build(capsys):
    with pytest.raises(SystemExit) as exc:
        plan_cli.parse_arguments(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)


def test_parse_ok(directive):
    args = plan_cli.parse_arguments(["--directive", str(directive), "--build", "demo", "--dry-run"])
    assert (args.directive, args.build, args.dry_run) == (str(directive), "demo", True)


# ---------- validation ----------

def test_validate_inputs_ordering_and_patterns(directive, tmp_path):
    assert plan_cli.PROJECT_NAME_PATTERN == EXPECTED_PATTERN
    assert plan_cli._PROJECT_NAME_RE.pattern == EXPECTED_PATTERN
    plan_cli.validate_inputs(str(directive), "demo")
    plan_cli.validate_inputs(str(directive), "a.b-c_d")
    bad = ["", "..", ".", "...", ".hidden", "a..b", "name\n", "a b", "a/b", "a:b", "a;b", "a$b", "a\\b"]
    for name in bad:
        with pytest.raises(ValueError):
            plan_cli.validate_inputs(str(directive), name)
    # missing directive wins over a bad name
    with pytest.raises(FileNotFoundError):
        plan_cli.validate_inputs(str(tmp_path / "nope.md"), "..")
    # a directory is a missing directive
    with pytest.raises(FileNotFoundError):
        plan_cli.validate_inputs(str(tmp_path), "demo")


# ---------- bootstrap and context ----------

def test_bootstrap_idempotent(tmp_path):
    first = plan_cli.bootstrap_project_directory("demo")
    second = plan_cli.bootstrap_project_directory("demo")
    assert first == second == tmp_path / "data" / "demo" / ".ai" / "milestones"
    assert first.is_dir()


def test_load_context(tmp_path, directive, monkeypatch):
    context = plan_cli.load_context("demo", str(directive))
    assert context["project_root"] == tmp_path / "data" / "demo"
    assert isinstance(context["project_root"], Path)
    assert context["directive"] == "# Directive\n\nBuild the thing.\n"
    assert set(context) == {"project_name", "project_root", "directive", "directive_path"}
    monkeypatch.chdir(tmp_path)
    relative = plan_cli.load_context("demo", "directive.md")
    assert Path(relative["directive_path"]).is_absolute()
    assert relative["directive_path"] == str(directive)


def test_initialize_graph_state_value(tmp_path):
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


def test_does_not_construct_thread_repository(tmp_path):
    context = {
        "project_name": "demo",
        "project_root": tmp_path,
        "directive": "d",
        "directive_path": "/x/d.md",
    }
    with patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls:
        state = plan_cli.initialize_graph_state(context, persistence.Thread())
    repo_cls.assert_not_called()
    assert "messages" not in state
    assert isinstance(state["project_context"], str)


# ---------- dry run ----------

def test_coroutine_functions():
    for fn in (plan_cli.run_dry_run, plan_cli.run_planning_workflow, plan_cli.main):
        assert inspect.iscoroutinefunction(fn)


async def test_dry_run_creates_milestones_dir_without_agent_or_repo(
    tmp_path, directive, switch, capsys
):
    with patch("app.core.agents.engineering.LSEAgent") as agent_cls, patch(
        "app.core.llm_factory.create_llm_client"
    ) as client, patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls:
        code = await plan_cli.run_dry_run(str(directive), "demo")
    assert code == 0
    agent_cls.assert_not_called()
    client.assert_not_called()
    repo_cls.assert_not_called()
    switch.assert_not_called()
    assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()
    out = capsys.readouterr().out
    assert out == f"[DRY RUN] Project: demo\n[DRY RUN] Directive: {directive}\n"


# ---------- real run ----------

async def test_run_planning_workflow_runs_agent_once(tmp_path, directive, switch, capsys):
    repo = _repo_mock()
    with patch("app.core.agents.engineering.LSEAgent") as agent_cls, patch.object(
        plan_cli.persistence, "ThreadRepository", return_value=repo
    ) as repo_cls:
        agent_cls.return_value.execute = AsyncMock(return_value={})
        code = await plan_cli.run_planning_workflow(str(directive), "demo")
    assert code == 0
    agent_cls.assert_called_once_with()
    agent_cls.return_value.execute.assert_awaited_once()
    state = agent_cls.return_value.execute.await_args.args[0]
    thread = repo.create.return_value
    assert state["metadata"]["thread"] is thread
    assert state["metadata"]["thread_uuid"] == "AbCdEf-Mixed-Case"
    repo_cls.assert_called_once_with(db_path=str(tmp_path / "data" / "threads.db"))
    assert capsys.readouterr().out == "Thread: AbCdEf-Mixed-Case\n"
    switch.assert_called_once_with()
    assert len(repo.close.call_args_list) == 1


async def test_close_called_once_on_success_and_on_agent_error(directive):
    repo = _repo_mock()
    with patch("app.core.agents.engineering.LSEAgent") as agent_cls, patch.object(
        plan_cli.persistence, "ThreadRepository", return_value=repo
    ):
        agent_cls.return_value.execute = AsyncMock(return_value={})
        await plan_cli.run_planning_workflow(str(directive), "demo")
    assert len(repo.close.call_args_list) == 1

    repo = _repo_mock()
    with patch("app.core.agents.engineering.LSEAgent") as agent_cls, patch.object(
        plan_cli.persistence, "ThreadRepository", return_value=repo
    ):
        agent_cls.return_value.execute = AsyncMock(side_effect=RuntimeError("agent"))
        with pytest.raises(RuntimeError, match="agent"):
            await plan_cli.run_planning_workflow(str(directive), "demo")
    assert len(repo.close.call_args_list) == 1


async def test_repository_construction_failure_propagates(directive):
    with patch("app.core.agents.engineering.LSEAgent") as agent_cls, patch.object(
        plan_cli.persistence, "ThreadRepository", side_effect=RuntimeError("boom")
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await plan_cli.run_planning_workflow(str(directive), "demo")
    agent_cls.assert_not_called()


async def test_switch_called_before_repository(directive, switch):
    seen = []
    switch.side_effect = lambda: seen.append("switch")

    def make_repo(db_path):
        seen.append("repo")
        return _repo_mock()

    with patch("app.core.agents.engineering.LSEAgent") as agent_cls, patch.object(
        plan_cli.persistence, "ThreadRepository", side_effect=make_repo
    ):
        agent_cls.return_value.execute = AsyncMock(return_value={})
        await plan_cli.run_planning_workflow(str(directive), "demo")
    assert seen == ["switch", "repo"]


async def test_validate_before_bootstrap(tmp_path):
    with pytest.raises(FileNotFoundError):
        await plan_cli.run_planning_workflow(str(tmp_path / "nope.md"), "demo")
    assert not (tmp_path / "data" / "demo").exists()


async def test_emitted_uuid_roundtrips_against_persisted_value(
    tmp_path, directive, capsys
):
    with patch("app.core.agents.engineering.LSEAgent") as agent_cls:
        agent_cls.return_value.execute = AsyncMock(return_value={})
        assert await plan_cli.run_planning_workflow(str(directive), "demo") == 0
    emitted = capsys.readouterr().out.strip().removeprefix("Thread: ")
    db = tmp_path / "data" / "threads.db"
    assert db.is_file()

    repo = persistence.ThreadRepository(db_path=str(db))
    try:
        found = await repo.read(emitted)
        assert found is not None
        assert found.UUID == emitted
        # negative control: an inline Thread() was never persisted
        assert await repo.read(persistence.Thread().UUID) is None
    finally:
        await repo.close()


# ---------- main ----------

async def test_asymmetric_exit_codes_and_streams(tmp_path, directive, capsys):
    missing = tmp_path / "nope.md"
    code = await plan_cli.main(["--directive", str(missing), "--build", "demo"])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == f"Error: Directive file not found: {missing}\n"
    assert not (tmp_path / "data" / "demo").exists()

    with pytest.raises(ValueError):
        await plan_cli.main(["--directive", str(directive), "--build", ".."])

    with patch.object(plan_cli, "run_dry_run", AsyncMock(side_effect=OSError("kaput"))):
        code = await plan_cli.main(["--directive", str(directive), "--build", "demo", "--dry-run"])
    captured = capsys.readouterr()
    assert code == 1
    assert "Traceback" in captured.err and "kaput" in captured.err


async def test_main_dispatch(directive):
    with patch.object(plan_cli, "run_dry_run", AsyncMock(return_value=0)) as dry, patch.object(
        plan_cli, "run_planning_workflow", AsyncMock(return_value=0)
    ) as real:
        assert await plan_cli.main(["--directive", str(directive), "--build", "demo", "--dry-run"]) == 0
        dry.assert_awaited_once_with(str(directive), "demo")
        real.assert_not_awaited()
        assert await plan_cli.main(["--directive", str(directive), "--build", "demo"]) == 0
        real.assert_awaited_once_with(str(directive), "demo")


# ---------- structure ----------

def _top_level():
    return ast.parse(SCRIPT.read_text(encoding="utf-8")).body


def _is_path_insert(stmt):
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and ast.unparse(stmt.value.func) == "sys.path.insert"
    )


def test_path_inserts_unconditional_and_before_app_imports():
    body = _top_level()
    inserts = [i for i, s in enumerate(body) if _is_path_insert(s)]
    assert len(inserts) == 2
    app_imports = [
        i
        for i, s in enumerate(body)
        if (isinstance(s, ast.Import) and any(a.name.startswith("app.") for a in s.names))
        or (isinstance(s, ast.ImportFrom) and (s.module or "").startswith("app."))
    ]
    assert app_imports and max(inserts) < min(app_imports)
    load = [
        i
        for i, s in enumerate(body)
        if isinstance(s, ast.Expr) and ast.unparse(s.value) == "load_dotenv()"
    ]
    assert len(load) == 1 and load[0] > max(inserts)
    assert load[0] < min(app_imports)


def test_no_logging_import():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(a.name != "logging" for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert node.module != "logging"


def test_bare_file_subprocess_dry_run(tmp_path, directive):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["DELTA_FRAMEWORK_ROOT"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--directive", str(directive), "--build", "demo", "--dry-run"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "[DRY RUN] Project: demo" in result.stdout
    assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()
