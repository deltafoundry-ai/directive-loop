"""Tests for the plan CLI (`scripts/plan.py`, §4.5)."""
import ast
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.core.persistence as persistence
import scripts.plan as plan_cli

PLAN_SCRIPT = Path(plan_cli.__file__).resolve()
PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    """Keep every test out of the real /app/data."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def log_switch():
    """Patch the stderr log switch at its origin; the mock records calls."""
    with patch("app.core.llm_factory.log_calls_to_stderr") as switch:
        yield switch


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "d.md"
    path.write_text("the directive", encoding="utf-8")
    return path


class SpyRepo(persistence.ThreadRepository):
    """A real in-memory repository that records close() calls instead of closing."""

    instances: list["SpyRepo"] = []

    def __init__(self, db_path: str = "threads.db"):
        super().__init__(db_path=":memory:")
        self.requested_path = db_path
        self.close_calls: list[int] = []
        SpyRepo.instances.append(self)

    async def close(self) -> None:
        self.close_calls.append(1)

    async def real_close(self) -> None:
        await super().close()


@pytest.fixture
async def spy_repo():
    SpyRepo.instances = []
    with patch.object(plan_cli.persistence, "ThreadRepository", SpyRepo):
        yield SpyRepo
    for repo in SpyRepo.instances:
        await repo.real_close()


@pytest.fixture
def agent_cls():
    with patch("app.core.agents.engineering.LSEAgent") as cls:
        cls.return_value.execute = AsyncMock(return_value={})
        yield cls


class TestResolvers:
    @pytest.mark.parametrize("env", [None, ""])
    def test_app_tier(self, monkeypatch, tmp_path, env):
        if env is None:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")
        assert plan_cli._resolve_project_path() == Path("/app/data")

    @pytest.mark.parametrize("env", [None, ""])
    def test_cwd_tier(self, monkeypatch, tmp_path, env):
        if env is None:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    def test_env_tier_wins_over_app(self, monkeypatch, tmp_path):
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    def test_app_root_exists_is_a_bool(self):
        assert isinstance(plan_cli._app_root_exists(), bool)


class TestParseArguments:
    def test_fields(self):
        args = plan_cli.parse_arguments(["--directive", "d.md", "--build", "demo"])
        assert (args.directive, args.build, args.dry_run) == ("d.md", "demo", False)
        args = plan_cli.parse_arguments(["--directive", "d.md", "--build", "demo", "--dry-run"])
        assert args.dry_run is True

    def test_missing_required_exits_2(self):
        with pytest.raises(SystemExit) as ei:
            plan_cli.parse_arguments(["--directive", "d.md"])
        assert ei.value.code == 2

    @pytest.mark.parametrize(
        "argv",
        [
            ["--directive", "d.md", "--project", "demo"],
            ["--directive", "d.md", "--project=demo"],
            ["--project", "demo", "--directive", "d.md", "--build", "other"],
        ],
    )
    def test_project_is_refused_before_anything_else(self, argv, capsys):
        with pytest.raises(SystemExit) as ei:
            plan_cli.parse_arguments(argv)
        assert ei.value.code == 2
        err = capsys.readouterr().err.rstrip("\n")
        assert err.endswith("did you mean --build demo?")

    def test_help_lists_build_as_a_visible_row(self, capsys):
        with pytest.raises(SystemExit) as ei:
            plan_cli.parse_arguments(["--help"])
        assert ei.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)


class TestValidateInputs:
    def test_canonical_pattern(self):
        assert plan_cli._PROJECT_NAME_RE.pattern == PATTERN

    @pytest.mark.parametrize("name", ["demo", "a.b", "a_b-c", "_x", "-x", "1.2", "x."])
    def test_valid_names(self, directive, name):
        plan_cli.validate_inputs(str(directive), name)

    @pytest.mark.parametrize(
        "name",
        ["..", ".", "...", ".hidden", "a..b", "name\n", "", "a/b", "a\\b", "a b", "a:b", "é", "a;b"],
    )
    def test_invalid_names(self, directive, name):
        with pytest.raises(ValueError):
            plan_cli.validate_inputs(str(directive), name)

    def test_valid_name_with_trailing_newline_differs_from_dollar_form(self):
        assert re.match(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*$", "name\n")
        assert plan_cli._PROJECT_NAME_RE.match("name\n") is None

    def test_missing_directive(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path / "nope.md"), "demo")

    def test_directory_is_a_missing_directive(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path), "demo")

    def test_existence_check_precedes_regex_check(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path / "nope.md"), "..")


class TestBootstrapAndContext:
    def test_bootstrap_creates_and_returns_milestones_dir(self, tmp_path):
        result = plan_cli.bootstrap_project_directory("demo")
        expected = tmp_path / "data" / "demo" / ".ai" / "milestones"
        assert result == expected and expected.is_dir()
        assert plan_cli.bootstrap_project_directory("demo") == expected

    def test_relative_directive_becomes_absolute(self, tmp_path, monkeypatch, directive):
        monkeypatch.chdir(tmp_path)
        context = plan_cli.load_context("demo", "d.md")
        assert context["directive_path"] == str(directive)
        assert Path(context["directive_path"]).is_absolute()
        assert context["directive"] == "the directive"
        assert context["project_name"] == "demo"

    def test_project_root_is_a_path(self, tmp_path, directive):
        root = plan_cli.load_context("demo", str(directive))["project_root"]
        assert isinstance(root, Path)
        assert root == tmp_path / "data" / "demo"


class TestInitializeGraphState:
    def test_exact_value(self, tmp_path):
        context = {
            "project_name": "demo",
            "project_root": tmp_path / "data" / "demo",
            "directive": "the directive",
            "directive_path": "/x/d.md",
        }
        thread = persistence.Thread(UUID="AbCdEf-Mixed-Case")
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


class TestDryRun:
    async def test_does_not_construct_thread_repository(self, directive, agent_cls, tmp_path):
        with patch("app.core.llm_factory.create_llm_client") as client, patch.object(
            plan_cli.persistence, "ThreadRepository"
        ) as repo_cls:
            assert await plan_cli.run_dry_run(str(directive), "demo") == 0
        agent_cls.assert_not_called()
        client.assert_not_called()
        repo_cls.assert_not_called()

    async def test_output_and_directory(self, directive, tmp_path, capsys):
        assert await plan_cli.run_dry_run(str(directive), "demo") == 0
        out = capsys.readouterr().out
        assert out == f"[DRY RUN] Project: demo\n[DRY RUN] Directive: {directive}\n"
        assert "Thread:" not in out
        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()

    async def test_dry_run_leaves_the_switch_uncalled(self, directive, log_switch):
        await plan_cli.run_dry_run(str(directive), "demo")
        log_switch.assert_not_called()


class TestPlanningWorkflow:
    async def test_agent_constructed_once_and_executed_with_state(
        self, directive, agent_cls, spy_repo
    ):
        assert await plan_cli.run_planning_workflow(str(directive), "demo") == 0
        agent_cls.assert_called_once_with()
        execute = agent_cls.return_value.execute
        execute.assert_awaited_once()
        (state,), _ = execute.await_args
        thread = state["metadata"]["thread"]
        assert isinstance(thread, persistence.Thread)
        assert state["metadata"]["thread_uuid"] == thread.UUID
        assert state["directive"] == "the directive"

    async def test_real_run_calls_the_switch_once_before_the_repository(
        self, directive, agent_cls, spy_repo, log_switch
    ):
        order = []
        log_switch.side_effect = lambda: order.append(("switch", len(spy_repo.instances)))
        await plan_cli.run_planning_workflow(str(directive), "demo")
        log_switch.assert_called_once_with()
        assert order == [("switch", 0)]

    async def test_db_path_is_the_shared_threads_db(self, directive, agent_cls, spy_repo, tmp_path):
        await plan_cli.run_planning_workflow(str(directive), "demo")
        assert spy_repo.instances[0].requested_path == str(tmp_path / "data" / "threads.db")

    async def test_emitted_uuid_roundtrips_against_persisted_value(
        self, directive, agent_cls, spy_repo, capsys
    ):
        await plan_cli.run_planning_workflow(str(directive), "demo")
        out = capsys.readouterr().out
        match = re.fullmatch(r"Thread: (\S+)\n", out)
        assert match is not None
        emitted = match.group(1)
        repo = spy_repo.instances[0]
        found = await repo.read(emitted)
        assert found is not None and found.UUID == emitted
        # Negative control: an inline, unpersisted Thread() misses on read-back.
        assert await repo.read(persistence.Thread().UUID) is None

    async def test_close_called_once_on_success(self, directive, agent_cls, spy_repo):
        await plan_cli.run_planning_workflow(str(directive), "demo")
        assert spy_repo.instances[0].close_calls == [1]

    async def test_close_called_once_when_agent_raises(
        self, directive, agent_cls, spy_repo, capsys
    ):
        agent_cls.return_value.execute.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            await plan_cli.run_planning_workflow(str(directive), "demo")
        assert spy_repo.instances[0].close_calls == [1]
        assert "Thread:" not in capsys.readouterr().out

    async def test_validation_precedes_bootstrap(self, directive, tmp_path, agent_cls, spy_repo):
        with pytest.raises(ValueError):
            await plan_cli.run_planning_workflow(str(directive), "..")
        assert not (tmp_path / "data").exists()
        assert spy_repo.instances == []


class TestMain:
    def test_coroutine_functions(self):
        assert inspect.iscoroutinefunction(plan_cli.run_dry_run)
        assert inspect.iscoroutinefunction(plan_cli.run_planning_workflow)
        assert inspect.iscoroutinefunction(plan_cli.main)

    async def test_missing_directive_returns_1_with_exact_stderr(self, tmp_path, capsys):
        missing = str(tmp_path / "nope.md")
        assert await plan_cli.main(["--directive", missing, "--build", "demo"]) == 1
        captured = capsys.readouterr()
        assert captured.err == f"Error: Directive file not found: {missing}\n"
        assert captured.out == ""
        assert not (tmp_path / "data" / "demo").exists()

    async def test_value_error_is_re_raised(self, directive):
        with pytest.raises(ValueError):
            await plan_cli.main(["--directive", str(directive), "--build", ".."])

    async def test_other_errors_print_traceback_and_return_1(self, directive, capsys):
        with patch.object(
            plan_cli, "run_planning_workflow", AsyncMock(side_effect=RuntimeError("boom"))
        ):
            assert await plan_cli.main(["--directive", str(directive), "--build", "demo"]) == 1
        assert "Traceback" in capsys.readouterr().err

    async def test_dry_run_flag_dispatches_dry_run(self, directive, capsys):
        assert await plan_cli.main(["--directive", str(directive), "--build", "demo", "--dry-run"]) == 0
        assert capsys.readouterr().out.startswith("[DRY RUN] Project: demo\n")

    async def test_full_run_dispatches_workflow(self, directive, agent_cls, spy_repo, capsys):
        assert await plan_cli.main(["--directive", str(directive), "--build", "demo"]) == 0
        assert capsys.readouterr().out.startswith("Thread: ")


def _top_level_calls(tree: ast.Module) -> list[tuple[int, str]]:
    calls = []
    for index, node in enumerate(tree.body):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            calls.append((index, ast.unparse(node.value.func)))
    return calls


class TestModuleShape:
    @pytest.fixture
    def tree(self):
        return ast.parse(PLAN_SCRIPT.read_text(encoding="utf-8"))

    def test_path_inserts_are_unconditional_and_precede_app_imports(self, tree):
        inserts = [i for i, name in _top_level_calls(tree) if name == "sys.path.insert"]
        assert len(inserts) == 2
        first_app = next(
            i
            for i, node in enumerate(tree.body)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            and "app." in ast.unparse(node)
        )
        assert max(inserts) < first_app
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                assert "sys.path" not in ast.unparse(node.test)
                assert not any("sys.path.insert" in ast.unparse(n) for n in node.body)

    def test_load_dotenv_follows_the_last_insert(self, tree):
        calls = _top_level_calls(tree)
        last_insert = max(i for i, name in calls if name == "sys.path.insert")
        dotenv = [i for i, name in calls if name == "load_dotenv"]
        assert len(dotenv) == 1 and dotenv[0] > last_insert

    def test_no_logging(self, tree):
        source = PLAN_SCRIPT.read_text(encoding="utf-8")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "logging" for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                assert node.module != "logging"
        assert "logger." not in source

    def test_repository_is_bound_through_the_module(self, tree):
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "app.core.persistence":
                assert all(alias.name != "ThreadRepository" for alias in node.names)


class TestBareFile:
    def test_dry_run_as_a_bare_file_without_pythonpath(self, tmp_path, directive):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["DELTA_FRAMEWORK_ROOT"] = str(tmp_path)
        result = subprocess.run(
            [sys.executable, str(PLAN_SCRIPT), "--directive", str(directive), "--build", "demo", "--dry-run"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert "[DRY RUN] Project: demo" in result.stdout
        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()
