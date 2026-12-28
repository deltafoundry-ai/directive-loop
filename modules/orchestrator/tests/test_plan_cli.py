"""Tests for scripts/plan.py (Plan CLI, §4.5)."""
import ast
import asyncio
import importlib.util
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

import app.core.persistence as persistence
from app.core.persistence import Thread

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
PLAN_PY = SCRIPTS_DIR / "plan.py"
CANONICAL_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


def _load_plan():
    spec = importlib.util.spec_from_file_location("plan_cli", PLAN_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan_cli = _load_plan()


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def log_switch():
    with patch("app.core.llm_factory.log_calls_to_stderr") as mock:
        yield mock


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "directive.md"
    path.write_text("# Directive\n\nBuild the thing.\n", encoding="utf-8")
    return path


def _clean_env():
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return env


class TestParseArguments:
    @pytest.mark.parametrize(
        "extra, expected",
        [
            (["--project", "demo"], "did you mean --build demo?"),
            (["--build", "a", "--project", "b"], "did you mean --build b?"),
            (["--project=demo"], "did you mean --build demo?"),
        ],
    )
    def test_project_refused(self, directive, capsys, extra, expected):
        with pytest.raises(SystemExit) as exc:
            plan_cli.parse_arguments(["--directive", str(directive), *extra])
        assert exc.value.code == 2
        assert capsys.readouterr().err.rstrip("\n").endswith(expected)

    def test_project_alone_refused_without_directive_complaint(self, capsys):
        with pytest.raises(SystemExit) as exc:
            plan_cli.parse_arguments(["--project", "demo"])
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert err.rstrip("\n").endswith("did you mean --build demo?")
        assert "--directive" not in err.split("error:")[-1]

    def test_directive_required(self, capsys):
        with pytest.raises(SystemExit) as exc:
            plan_cli.parse_arguments(["--build", "demo"])
        assert exc.value.code == 2
        assert "--directive" in capsys.readouterr().err

    def test_build_required(self, directive):
        with pytest.raises(SystemExit) as exc:
            plan_cli.parse_arguments(["--directive", str(directive)])
        assert exc.value.code == 2

    def test_valid_arguments(self, directive):
        args = plan_cli.parse_arguments(
            ["--directive", str(directive), "--build", "demo", "--dry-run"]
        )
        assert args.directive == str(directive)
        assert args.build == "demo"
        assert args.dry_run is True
        args = plan_cli.parse_arguments(["--directive", "d", "--build", "demo"])
        assert args.dry_run is False

    def test_help_lists_build(self, capsys):
        with pytest.raises(SystemExit) as exc:
            plan_cli.parse_arguments(["--help"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)


class TestValidateInputs:
    @pytest.mark.parametrize(
        "name",
        [".", "..", "...", ".hidden", "a..b", "name\n", "a/b", "a\\b", "a b", "a:b", "", "$(x)"],
    )
    def test_bad_names_rejected(self, directive, name):
        with pytest.raises(ValueError):
            plan_cli.validate_inputs(directive, name)

    @pytest.mark.parametrize("name", ["demo", "a.b", "a-b_c", "_x", "1.2.3", "dl-58-1"])
    def test_good_names_accepted(self, directive, name):
        plan_cli.validate_inputs(directive, name)

    def test_canonical_pattern_literal(self):
        assert plan_cli._PROJECT_NAME_PATTERN == CANONICAL_PATTERN
        assert plan_cli._PROJECT_NAME_RE.pattern == CANONICAL_PATTERN

    def test_check_order_missing_directive_first(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(tmp_path / "nope.md", "..")

    def test_directory_is_missing_directive(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="Directive file not found"):
            plan_cli.validate_inputs(tmp_path, "demo")


class TestPathResolution:
    def test_env_tier(self, framework_root):
        assert plan_cli._resolve_db_path() == framework_root / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == framework_root / "data"

    @pytest.mark.parametrize("env_value", [None, ""])
    def test_container_tier(self, monkeypatch, tmp_path, env_value):
        if env_value is None:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env_value)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        monkeypatch.chdir(tmp_path)
        assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")
        assert plan_cli._resolve_project_path() == Path("/app/data")

    @pytest.mark.parametrize("env_value", [None, ""])
    def test_host_fallback(self, monkeypatch, tmp_path, env_value):
        if env_value is None:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env_value)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    def test_app_root_exists_matches_filesystem(self):
        assert plan_cli._app_root_exists() is Path("/app").exists()
        assert plan_cli._app_root_exists() is True


class TestBootstrap:
    def test_creates_and_returns_milestones_dir(self, framework_root):
        result = plan_cli.bootstrap_project_directory("demo")
        assert result == framework_root / "data" / "demo" / ".ai" / "milestones"
        assert result.is_dir()

    def test_idempotent(self):
        first = plan_cli.bootstrap_project_directory("demo")
        second = plan_cli.bootstrap_project_directory("demo")
        assert first == second
        assert second.is_dir()


class TestLoadContext:
    def test_directive_preserved_exactly(self, directive, framework_root):
        context = plan_cli.load_context("demo", directive)
        assert context["directive"] == "# Directive\n\nBuild the thing.\n"
        assert context["project_name"] == "demo"
        assert set(context) >= {"project_name", "project_root", "directive", "directive_path"}

    def test_project_root_is_path(self, directive, framework_root):
        root = plan_cli.load_context("demo", directive)["project_root"]
        assert isinstance(root, Path)
        assert root == framework_root / "data" / "demo"

    def test_relative_directive_becomes_absolute(self, directive, monkeypatch):
        monkeypatch.chdir(directive.parent)
        context = plan_cli.load_context("demo", "directive.md")
        assert isinstance(context["directive_path"], str)
        assert context["directive_path"] == str(directive.parent / "directive.md")
        assert Path(context["directive_path"]).is_absolute()


class TestInitializeGraphState:
    def test_exact_state(self, tmp_path):
        thread = Thread(UUID="AbCdEf-Mixed-Case")
        context = {
            "project_name": "demo",
            "project_root": tmp_path / "data" / "demo",
            "directive": "the directive",
            "directive_path": "/x/d.md",
        }
        state = plan_cli.initialize_graph_state(context, thread)
        assert state == {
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
        assert isinstance(state["project_context"], str)
        assert "messages" not in state

    def test_empty_context_defaults(self):
        state = plan_cli.initialize_graph_state({}, Thread(UUID="u"))
        assert state["directive"] == ""
        assert state["project_context"] == ""
        assert state["metadata"]["directive_path"] == ""

    def test_does_not_construct_thread_repository(self):
        with patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls:
            plan_cli.initialize_graph_state({}, Thread(UUID="u"))
        repo_cls.assert_not_called()

    async def test_emitted_uuid_roundtrips_against_persisted_value(self, tmp_path):
        db = str(tmp_path / "roundtrip.db")
        writer = persistence.ThreadRepository(db_path=db)
        try:
            thread = await writer.create()
        finally:
            await writer.close()
        state = plan_cli.initialize_graph_state({}, thread)
        emitted = state["metadata"]["thread_uuid"]

        reader = persistence.ThreadRepository(db_path=db)
        try:
            assert await reader.read(emitted) is not None
            # Negative control: an inline, unpersisted Thread() is not found.
            inline = plan_cli.initialize_graph_state({}, Thread())
            assert await reader.read(inline["metadata"]["thread_uuid"]) is None
        finally:
            await reader.close()


class TestCoroutines:
    def test_are_coroutine_functions(self):
        assert inspect.iscoroutinefunction(plan_cli.run_dry_run)
        assert inspect.iscoroutinefunction(plan_cli.run_planning_workflow)
        assert inspect.iscoroutinefunction(plan_cli.main)


class TestDryRun:
    async def test_dry_run_output_and_directory(self, directive, framework_root, capsys, log_switch):
        with patch("app.core.agents.engineering.LSEAgent") as agent, patch(
            "app.core.llm_factory.create_llm_client"
        ) as create_client, patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls:
            code = await plan_cli.run_dry_run(directive, "demo")
        assert code == 0
        out = capsys.readouterr().out
        assert out == (
            "[DRY RUN] Project: demo\n"
            f"[DRY RUN] Directive: {directive.absolute()}\n"
        )
        assert "Thread:" not in out
        assert (framework_root / "data" / "demo" / ".ai" / "milestones").is_dir()
        agent.assert_not_called()
        create_client.assert_not_called()
        repo_cls.assert_not_called()
        log_switch.assert_not_called()

    async def test_dry_run_via_main(self, directive, capsys):
        assert await plan_cli.main(["--directive", str(directive), "--build", "demo", "--dry-run"]) == 0
        assert capsys.readouterr().out.startswith("[DRY RUN] Project: demo\n")

    def test_bare_file_subprocess(self, directive, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        env = _clean_env()
        env["DELTA_FRAMEWORK_ROOT"] = str(root)
        result = subprocess.run(
            [sys.executable, str(PLAN_PY), "--directive", str(directive), "--build", "demo", "--dry-run"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert "[DRY RUN] Project: demo" in result.stdout
        assert (root / "data" / "demo" / ".ai" / "milestones").is_dir()


class TestPlanningWorkflow:
    async def test_success(self, directive, framework_root, capsys, log_switch):
        order = []
        real_repo = persistence.ThreadRepository

        def make_repo(db_path):
            order.append("repo")
            return real_repo(db_path=db_path)

        agent_cls = MagicMock()
        agent_cls.return_value.execute = AsyncMock(return_value={})
        log_switch.side_effect = lambda: order.append("log")
        with patch("app.core.agents.engineering.LSEAgent", agent_cls), patch.object(
            plan_cli.persistence, "ThreadRepository", side_effect=make_repo
        ):
            code = await plan_cli.run_planning_workflow(directive, "demo")
        assert code == 0
        assert order == ["log", "repo"]
        log_switch.assert_called_once_with()
        agent_cls.assert_called_once_with()
        agent_cls.return_value.execute.assert_awaited_once()
        state = agent_cls.return_value.execute.await_args.args[0]
        thread = state["metadata"]["thread"]
        out = capsys.readouterr().out
        assert out == f"Thread: {thread.UUID}\n"
        assert state["metadata"]["thread_uuid"] == thread.UUID
        assert state["directive"] == "# Directive\n\nBuild the thing.\n"

        # The thread was persisted in <root>/data/threads.db.
        db = framework_root / "data" / "threads.db"
        assert db.is_file()
        repo = real_repo(db_path=str(db))
        try:
            assert await repo.read(thread.UUID) is not None
        finally:
            await repo.close()

    def _fake_repo(self, closes):
        fake = MagicMock()
        fake.create = AsyncMock(return_value=Thread(UUID="T-1"))

        async def close():
            closes.append("close")

        fake.close = MagicMock(side_effect=lambda: closes.append("call") or close())
        return fake

    async def test_close_called_once_on_success(self, directive):
        closes = []
        fake = self._fake_repo(closes)
        agent_cls = MagicMock()
        agent_cls.return_value.execute = AsyncMock(return_value={})
        with patch("app.core.agents.engineering.LSEAgent", agent_cls), patch.object(
            plan_cli.persistence, "ThreadRepository", return_value=fake
        ):
            assert await plan_cli.run_planning_workflow(directive, "demo") == 0
        assert fake.close.call_args_list == [call()]
        assert closes == ["call", "close"]

    async def test_close_called_once_on_agent_failure(self, directive):
        closes = []
        fake = self._fake_repo(closes)
        agent_cls = MagicMock()
        agent_cls.return_value.execute = AsyncMock(side_effect=RuntimeError("agent boom"))
        with patch("app.core.agents.engineering.LSEAgent", agent_cls), patch.object(
            plan_cli.persistence, "ThreadRepository", return_value=fake
        ):
            with pytest.raises(RuntimeError, match="agent boom"):
                await plan_cli.run_planning_workflow(directive, "demo")
        assert fake.close.call_args_list == [call()]
        assert closes == ["call", "close"]

    async def test_repo_constructor_failure_propagates(self, directive):
        agent_cls = MagicMock()
        with patch("app.core.agents.engineering.LSEAgent", agent_cls), patch.object(
            plan_cli.persistence, "ThreadRepository", side_effect=RuntimeError("boom")
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await plan_cli.run_planning_workflow(directive, "demo")
        agent_cls.assert_not_called()

    async def test_log_switch_called_before_repository(self, directive, log_switch):
        seen = {}
        repo_cls = MagicMock(side_effect=RuntimeError("stop"))

        def record():
            seen["constructed_at_log"] = repo_cls.call_count

        log_switch.side_effect = record
        with patch("app.core.agents.engineering.LSEAgent", MagicMock()), patch.object(
            plan_cli.persistence, "ThreadRepository", repo_cls
        ):
            with pytest.raises(RuntimeError):
                await plan_cli.run_planning_workflow(directive, "demo")
        assert seen == {"constructed_at_log": 0}
        log_switch.assert_called_once_with()

    async def test_validate_before_bootstrap(self, framework_root, tmp_path):
        with pytest.raises(FileNotFoundError):
            await plan_cli.run_planning_workflow(tmp_path / "missing.md", "demo")
        assert not (framework_root / "data" / "demo").exists()


class TestMainExitCodes:
    async def test_missing_directive(self, framework_root, capsys):
        missing = framework_root / "missing.md"
        code = await plan_cli.main(["--directive", str(missing), "--build", "demo"])
        assert code == 1
        captured = capsys.readouterr()
        assert captured.err == f"Error: Directive file not found: {missing}\n"
        assert not (framework_root / "data" / "demo").exists()

    async def test_missing_directive_dry_run(self, framework_root, capsys):
        missing = framework_root / "missing.md"
        code = await plan_cli.main(["--directive", str(missing), "--build", "demo", "--dry-run"])
        assert code == 1
        assert capsys.readouterr().err == f"Error: Directive file not found: {missing}\n"
        assert not (framework_root / "data" / "demo").exists()

    async def test_value_error_reraised(self, directive):
        with pytest.raises(ValueError):
            await plan_cli.main(["--directive", str(directive), "--build", "bad name"])

    async def test_other_exception_prints_traceback_and_returns_1(self, directive, capsys):
        with patch.object(plan_cli, "run_planning_workflow", AsyncMock(side_effect=RuntimeError("kaput"))):
            code = await plan_cli.main(["--directive", str(directive), "--build", "demo"])
        assert code == 1
        err = capsys.readouterr().err
        assert "Traceback" in err
        assert "RuntimeError: kaput" in err

    async def test_cancelled_error_propagates(self, directive):
        with patch.object(
            plan_cli, "run_planning_workflow", AsyncMock(side_effect=asyncio.CancelledError())
        ):
            with pytest.raises(asyncio.CancelledError):
                await plan_cli.main(["--directive", str(directive), "--build", "demo"])

    async def test_main_dispatches(self, directive):
        with patch.object(plan_cli, "run_planning_workflow", AsyncMock(return_value=0)) as run, patch.object(
            plan_cli, "run_dry_run", AsyncMock(return_value=0)
        ) as dry:
            assert await plan_cli.main(["--directive", str(directive), "--build", "demo"]) == 0
            run.assert_awaited_once_with(str(directive), "demo")
            dry.assert_not_awaited()


class TestStructure:
    def _tree(self):
        return ast.parse(PLAN_PY.read_text(encoding="utf-8"))

    @staticmethod
    def _is_path_insert(node):
        return (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and ast.unparse(node.value.func) == "sys.path.insert"
        )

    def test_two_unconditional_inserts_before_app_imports(self):
        body = self._tree().body
        insert_idx = [i for i, n in enumerate(body) if self._is_path_insert(n)]
        assert len(insert_idx) == 2
        app_idx = [
            i
            for i, n in enumerate(body)
            if (isinstance(n, ast.Import) and any(a.name.startswith("app.") for a in n.names))
            or (isinstance(n, ast.ImportFrom) and (n.module or "").startswith("app."))
        ]
        assert app_idx and max(insert_idx) < min(app_idx)
        # No sys.path.insert anywhere nested (e.g. inside an `if`).
        nested = [
            n
            for n in ast.walk(self._tree())
            if isinstance(n, ast.Call) and ast.unparse(n.func) == "sys.path.insert"
        ]
        assert len(nested) == 2

    def test_load_dotenv_after_last_insert(self):
        body = self._tree().body
        last_insert = max(i for i, n in enumerate(body) if self._is_path_insert(n))
        calls = [
            i
            for i, n in enumerate(body)
            if isinstance(n, ast.Expr)
            and isinstance(n.value, ast.Call)
            and ast.unparse(n.value.func) == "load_dotenv"
        ]
        assert len(calls) == 1 and calls[0] > last_insert

    def test_no_logging(self):
        tree = self._tree()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(a.name != "logging" for a in node.names)
            if isinstance(node, ast.ImportFrom):
                assert node.module != "logging"
        assert "logger" not in {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}

    def test_persistence_bound_as_module(self):
        assert plan_cli.persistence is persistence
        assert not hasattr(plan_cli, "ThreadRepository")
