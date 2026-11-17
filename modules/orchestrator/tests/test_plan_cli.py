"""Tests for the plan CLI (``scripts/plan.py``)."""

import ast
import inspect
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

import app.core.persistence as persistence
from scripts import plan as plan_cli

PLAN_PY = Path(plan_cli.__file__).resolve()
CANONICAL_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


@pytest.fixture(autouse=True)
def _fenced_root(tmp_path, monkeypatch):
    """Every test writes under tmp_path, never /app/data; the log switch is patched."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    with patch("app.core.llm_factory.log_calls_to_stderr") as switch:
        yield switch


@pytest.fixture
def switch(_fenced_root):
    return _fenced_root


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "directive.md"
    path.write_text("the directive", encoding="utf-8")
    return path


def _fake_repo_class(thread=None):
    thread = thread or persistence.Thread()
    repo = MagicMock()
    repo.create = AsyncMock(return_value=thread)
    repo.close = MagicMock(return_value=None)
    cls = MagicMock(return_value=repo)
    return cls, repo, thread


class TestParseArguments:
    def test_project_flag_is_refused_with_a_hint(self, directive, capsys):
        with pytest.raises(SystemExit) as excinfo:
            plan_cli.parse_arguments(["--directive", str(directive), "--project", "demo"])
        assert excinfo.value.code == 2
        assert "did you mean --build demo?" in capsys.readouterr().err

    def test_project_equals_form_is_refused_too(self, directive, capsys):
        with pytest.raises(SystemExit) as excinfo:
            plan_cli.parse_arguments(["--directive", str(directive), "--project=demo"])
        assert excinfo.value.code == 2
        assert "did you mean --build demo?" in capsys.readouterr().err

    def test_help_lists_build_as_a_visible_row(self, capsys):
        import re

        with pytest.raises(SystemExit) as excinfo:
            plan_cli.parse_arguments(["--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)

    def test_valid_arguments(self):
        args = plan_cli.parse_arguments(["--directive", "d.md", "--build", "demo"])
        assert (args.directive, args.build, args.dry_run) == ("d.md", "demo", False)
        args = plan_cli.parse_arguments(
            ["--directive", "d.md", "--build", "demo", "--dry-run"]
        )
        assert args.dry_run is True

    def test_build_is_required(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            plan_cli.parse_arguments(["--directive", "d.md"])
        assert excinfo.value.code == 2


class TestValidateInputs:
    @pytest.mark.parametrize(
        "name", ["..", ".", "...", ".hidden", "a..b", "name\n", "a/b", "a\\b", "a b", "a:b", ""]
    )
    def test_bad_names_are_rejected(self, directive, name):
        with pytest.raises(ValueError):
            plan_cli.validate_inputs(str(directive), name)

    @pytest.mark.parametrize("name", ["demo", "a.b", "a_b-c", "_x", "-x", "9"])
    def test_good_names_pass(self, directive, name):
        plan_cli.validate_inputs(str(directive), name)

    def test_canonical_pattern_string(self):
        assert plan_cli._PROJECT_NAME_RE.pattern == CANONICAL_PATTERN

    def test_existence_precedes_the_regex(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path / "missing.md"), "..")

    def test_directory_is_a_missing_directive(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path), "demo")


class TestResolvers:
    def test_env_tier(self, tmp_path):
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    @pytest.mark.parametrize("unset", [True, False])
    def test_app_tier(self, monkeypatch, unset):
        if unset:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")
        assert plan_cli._resolve_project_path() == Path("/app/data")

    @pytest.mark.parametrize("unset", [True, False])
    def test_cwd_tier(self, tmp_path, monkeypatch, unset):
        if unset:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"


class TestContext:
    def test_bootstrap_returns_milestones_dir(self, tmp_path):
        result = plan_cli.bootstrap_project_directory("demo")
        assert result == tmp_path / "data" / "demo" / ".ai" / "milestones"
        assert result.is_dir()

    def test_relative_directive_path_becomes_absolute(self, tmp_path, monkeypatch, directive):
        monkeypatch.chdir(tmp_path)
        context = plan_cli.load_context("demo", "directive.md")
        assert context["directive_path"] == str(directive)
        assert Path(context["directive_path"]).is_absolute()
        assert context["directive"] == "the directive"
        assert context["project_name"] == "demo"

    def test_project_root_is_a_path(self, tmp_path, directive):
        context = plan_cli.load_context("demo", str(directive))
        assert context["project_root"] == tmp_path / "data" / "demo"
        assert isinstance(context["project_root"], Path)

    def test_initialize_graph_state_value(self, tmp_path):
        context = {
            "project_name": "demo",
            "project_root": tmp_path / "data" / "demo",
            "directive": "the directive",
            "directive_path": "/x/d.md",
        }
        thread = persistence.Thread(UUID="AbCdEf-Mixed-Case")
        with patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls:
            state = plan_cli.initialize_graph_state(context, thread)
        repo_cls.assert_not_called()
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
        assert "messages" not in state


class TestDryRun:
    async def test_does_not_construct_thread_repository(self, tmp_path, directive, switch, capsys):
        with patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls, patch(
            "app.core.agents.engineering.LSEAgent"
        ) as agent_cls, patch("app.core.llm_factory.create_llm_client") as client:
            code = await plan_cli.run_dry_run(str(directive), "demo")
        assert code == 0
        repo_cls.assert_not_called()
        agent_cls.assert_not_called()
        client.assert_not_called()
        switch.assert_not_called()
        assert capsys.readouterr().out == (
            f"[DRY RUN] Project: demo\n[DRY RUN] Directive: {directive}\n"
        )
        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()

    def test_coroutine_functions(self):
        assert inspect.iscoroutinefunction(plan_cli.run_dry_run)
        assert inspect.iscoroutinefunction(plan_cli.run_planning_workflow)
        assert inspect.iscoroutinefunction(plan_cli.main)


class TestPlanningWorkflow:
    async def test_runs_the_agent_with_the_created_thread(self, directive, switch, capsys):
        repo_cls, repo, thread = _fake_repo_class()
        with patch.object(plan_cli.persistence, "ThreadRepository", repo_cls), patch(
            "app.core.agents.engineering.LSEAgent"
        ) as agent_cls:
            agent_cls.return_value.execute = AsyncMock()
            code = await plan_cli.run_planning_workflow(str(directive), "demo")
        assert code == 0
        agent_cls.assert_called_once_with()
        agent_cls.return_value.execute.assert_awaited_once()
        state = agent_cls.return_value.execute.await_args.args[0]
        assert state["metadata"]["thread"] is thread
        switch.assert_called_once_with()
        repo_cls.assert_called_once()
        assert repo_cls.call_args.kwargs == {
            "db_path": str(plan_cli._resolve_db_path().absolute())
        }
        assert capsys.readouterr().out == f"Thread: {thread.UUID}\n"

    async def test_close_called_once_on_success(self, directive):
        repo_cls, repo, _ = _fake_repo_class()
        with patch.object(plan_cli.persistence, "ThreadRepository", repo_cls), patch(
            "app.core.agents.engineering.LSEAgent"
        ) as agent_cls:
            agent_cls.return_value.execute = AsyncMock()
            await plan_cli.run_planning_workflow(str(directive), "demo")
        assert repo.close.call_args_list == [call()]

    async def test_close_called_once_when_agent_raises(self, directive):
        repo_cls, repo, _ = _fake_repo_class()
        with patch.object(plan_cli.persistence, "ThreadRepository", repo_cls), patch(
            "app.core.agents.engineering.LSEAgent"
        ) as agent_cls:
            agent_cls.return_value.execute = AsyncMock(side_effect=RuntimeError("boom"))
            with pytest.raises(RuntimeError):
                await plan_cli.run_planning_workflow(str(directive), "demo")
        assert repo.close.call_args_list == [call()]

    async def test_missing_directive_raises_and_creates_nothing(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            await plan_cli.run_planning_workflow(str(tmp_path / "nope.md"), "demo")
        assert not (tmp_path / "data" / "demo").exists()

    async def test_emitted_uuid_roundtrips_against_persisted_value(
        self, tmp_path, directive, capsys
    ):
        with patch("app.core.agents.engineering.LSEAgent") as agent_cls:
            agent_cls.return_value.execute = AsyncMock()
            assert await plan_cli.run_planning_workflow(str(directive), "demo") == 0
        out = capsys.readouterr().out
        assert out.startswith("Thread: ")
        emitted = out.strip().split("Thread: ", 1)[1]
        db_file = tmp_path / "data" / "threads.db"
        assert db_file.is_file()
        repo = persistence.ThreadRepository(db_path=str(db_file))
        try:
            assert await repo.read(emitted) is not None
            assert await repo.read(emitted.upper()) is None
            assert await repo.read(persistence.Thread().UUID) is None
        finally:
            await repo.close()


class TestMain:
    async def test_missing_directive_returns_one(self, tmp_path, capsys):
        missing = str(tmp_path / "nope.md")
        assert await plan_cli.main(["--directive", missing, "--build", "demo"]) == 1
        captured = capsys.readouterr()
        assert captured.err == f"Error: Directive file not found: {missing}\n"
        assert not (tmp_path / "data" / "demo").exists()

    async def test_invalid_name_raises_value_error(self, directive):
        with pytest.raises(ValueError):
            await plan_cli.main(["--directive", str(directive), "--build", ".."])

    async def test_dry_run_dispatch(self, directive, capsys):
        assert await plan_cli.main(["--directive", str(directive), "--build", "demo", "--dry-run"]) == 0
        assert "[DRY RUN] Project: demo" in capsys.readouterr().out

    async def test_unexpected_error_prints_traceback_and_returns_one(self, directive, capsys):
        with patch.object(plan_cli, "run_planning_workflow", AsyncMock(side_effect=RuntimeError("kaput"))):
            code = await plan_cli.main(["--directive", str(directive), "--build", "demo"])
        assert code == 1
        assert "Traceback" in capsys.readouterr().err

    async def test_real_run_dispatch(self, directive):
        with patch.object(plan_cli, "run_planning_workflow", AsyncMock(return_value=0)) as run:
            assert await plan_cli.main(["--directive", str(directive), "--build", "demo"]) == 0
        run.assert_awaited_once_with(str(directive), "demo")


class TestModuleTop:
    def _top_level(self):
        return ast.parse(PLAN_PY.read_text(encoding="utf-8")).body

    @staticmethod
    def _is_call(node, dotted):
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
            return False
        return ast.unparse(node.value.func) == dotted

    def test_inserts_precede_app_imports_and_dotenv_follows(self):
        body = self._top_level()
        inserts = [i for i, n in enumerate(body) if self._is_call(n, "sys.path.insert")]
        assert len(inserts) == 2
        app_imports = [
            i
            for i, n in enumerate(body)
            if (isinstance(n, ast.ImportFrom) and (n.module or "").startswith("app"))
            or (isinstance(n, ast.Import) and any(a.name.startswith("app") for a in n.names))
        ]
        assert app_imports and min(app_imports) > max(inserts)
        loads = [i for i, n in enumerate(body) if self._is_call(n, "load_dotenv")]
        assert len(loads) == 1 and loads[0] > max(inserts)

    def test_no_logging_and_no_from_imported_repository(self):
        tree = ast.parse(PLAN_PY.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(a.name != "logging" for a in node.names)
            if isinstance(node, ast.ImportFrom):
                assert node.module != "logging"
                assert all(a.name != "ThreadRepository" for a in node.names)


class TestBareFileSubprocess:
    def test_dry_run_as_a_bare_file(self, tmp_path, directive):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["DELTA_FRAMEWORK_ROOT"] = str(tmp_path)
        result = subprocess.run(
            [sys.executable, str(PLAN_PY), "--directive", str(directive), "--build", "demo", "--dry-run"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert "[DRY RUN] Project: demo" in result.stdout
        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()
