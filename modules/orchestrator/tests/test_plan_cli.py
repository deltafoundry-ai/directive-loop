"""Tests for the plan CLI (``scripts/plan.py``).

Every test runs with ``DELTA_FRAMEWORK_ROOT`` pointed at its own ``tmp_path`` (the autouse
``_fenced_framework_root`` fixture), and with ``log_calls_to_stderr`` replaced by a ``Mock``
(the autouse ``log_switch`` fixture), so no test writes into the live ``/app/data`` or adds a
handler to the LLM call logger.
"""
import ast
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

import app.core.agents.engineering as engineering
import app.core.llm_factory as llm_factory
import app.core.persistence as persistence
import scripts.plan as plan_cli

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
PLAN_SCRIPT = ORCHESTRATOR_MODULE_DIR / "scripts" / "plan.py"
ORCHESTRATOR_SRC = ORCHESTRATOR_MODULE_DIR / "src"
CORE_SRC = ORCHESTRATOR_MODULE_DIR.parent / "core" / "src"

CANONICAL_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


@pytest.fixture(autouse=True)
def _fenced_framework_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def log_switch(monkeypatch: pytest.MonkeyPatch) -> Mock:
    switch = Mock(name="log_calls_to_stderr")
    monkeypatch.setattr(llm_factory, "log_calls_to_stderr", switch)
    return switch


@pytest.fixture
def directive(tmp_path: Path) -> Path:
    path = tmp_path / "directives" / "SD_Test.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Directive\n\nBuild the thing.\n", encoding="utf-8")
    return path


@pytest.fixture
def agent_cls(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Replace ``LSEAgent`` in its defining module; ``execute`` is an ``AsyncMock``."""
    instance = Mock(name="LSEAgent()")
    instance.execute = AsyncMock(return_value={})
    cls = Mock(name="LSEAgent", return_value=instance)
    monkeypatch.setattr(engineering, "LSEAgent", cls)
    return cls


def _fake_repo(thread: persistence.Thread) -> Mock:
    repo = Mock(name="repo")
    repo.create = AsyncMock(return_value=thread)
    repo.read = AsyncMock(return_value=thread)
    repo.close = AsyncMock(return_value=None)
    return repo


def _emitted_uuid(stdout: str) -> str:
    lines = [line for line in stdout.splitlines() if line.startswith("Thread: ")]
    assert len(lines) == 1, stdout
    return lines[0][len("Thread: "):]


# --- path resolution -------------------------------------------------------------------------


class TestPathResolution:
    def test_env_tier(self, tmp_path: Path) -> None:
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    @pytest.mark.parametrize("env_value", [None, ""])
    def test_app_tier(self, monkeypatch: pytest.MonkeyPatch, env_value: str | None) -> None:
        if env_value is None:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env_value)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")
        assert plan_cli._resolve_project_path() == Path("/app/data")

    @pytest.mark.parametrize("env_value", [None, ""])
    def test_cwd_tier(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env_value: str | None) -> None:
        if env_value is None:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env_value)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    def test_app_root_exists_reports_app_directory(self) -> None:
        assert plan_cli._app_root_exists() is Path("/app").exists()

    def test_db_path_never_under_project(self, tmp_path: Path) -> None:
        db_path = plan_cli._resolve_db_path()
        assert db_path.name == "threads.db"
        assert db_path.parent == tmp_path / "data"


# --- argument parsing ------------------------------------------------------------------------


class TestParseArguments:
    def test_required_flags(self, directive: Path) -> None:
        args = plan_cli.parse_arguments(["--directive", str(directive), "--build", "demo"])
        assert (args.directive, args.build, args.dry_run) == (str(directive), "demo", False)

    def test_dry_run_flag(self, directive: Path) -> None:
        args = plan_cli.parse_arguments(["--directive", str(directive), "--build", "demo", "--dry-run"])
        assert args.dry_run is True

    def test_missing_build_exits_2(self, directive: Path, capsys: pytest.CaptureFixture) -> None:
        with pytest.raises(SystemExit) as excinfo:
            plan_cli.parse_arguments(["--directive", str(directive)])
        assert excinfo.value.code == 2
        assert "--build" in capsys.readouterr().err

    def test_project_is_refused_with_build_suggestion(
        self, directive: Path, capsys: pytest.CaptureFixture
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            plan_cli.parse_arguments(["--directive", str(directive), "--project", "demo"])
        assert excinfo.value.code == 2
        assert "did you mean --build demo?" in capsys.readouterr().err

    def test_project_is_refused_before_inputs_are_validated(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        missing = tmp_path / "missing.md"
        with pytest.raises(SystemExit) as excinfo:
            plan_cli.parse_arguments(["--directive", str(missing), "--project", "demo"])
        assert excinfo.value.code == 2
        err = capsys.readouterr().err
        assert "did you mean --build demo?" in err
        assert "Directive file not found" not in err
        assert not (tmp_path / "data" / "demo").exists()

    async def test_main_refuses_project_with_exit_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        missing = tmp_path / "missing.md"
        with pytest.raises(SystemExit) as excinfo:
            await plan_cli.main(["--directive", str(missing), "--project", "demo"])
        assert excinfo.value.code == 2
        assert "did you mean --build demo?" in capsys.readouterr().err

    def test_help_lists_build_as_visible_option(self, capsys: pytest.CaptureFixture) -> None:
        with pytest.raises(SystemExit) as excinfo:
            plan_cli.parse_arguments(["--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE), out


# --- input validation ------------------------------------------------------------------------


VALID_NAMES = ["demo", "dl-53-1", "my_project", "A1", "a.b", "-x", "_x", "v1.2.3"]
INVALID_NAMES = ["..", ".", "...", ".hidden", "a..b", "a/b", "/", "a\\b", "\\", "a b", " ", "a:b", ":", "name\n", ""]


class TestValidateInputs:
    def test_pattern_is_canonical(self) -> None:
        assert plan_cli._PROJECT_NAME_RE.pattern == CANONICAL_PATTERN

    @pytest.mark.parametrize("name", VALID_NAMES)
    def test_valid_names_are_accepted(self, directive: Path, name: str) -> None:
        plan_cli.validate_inputs(str(directive), name)

    @pytest.mark.parametrize("name", INVALID_NAMES)
    def test_invalid_names_are_rejected(self, directive: Path, name: str) -> None:
        with pytest.raises(ValueError):
            plan_cli.validate_inputs(str(directive), name)

    def test_trailing_newline_is_the_anchor_case(self) -> None:
        # The ``$``-anchored form admits it; the canonical ``\Z`` form must not.
        assert re.match(CANONICAL_PATTERN.replace(r"\Z", "$"), "name\n")
        assert not plan_cli._PROJECT_NAME_RE.match("name\n")

    def test_missing_directive_raises_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path / "missing.md"), "demo")

    def test_directory_is_a_missing_directive(self, tmp_path: Path) -> None:
        directory = tmp_path / "a_dir.md"
        directory.mkdir()
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(directory), "demo")

    def test_existence_check_runs_before_name_check(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path / "missing.md"), "..")


# --- bootstrap and context -------------------------------------------------------------------


class TestBootstrapAndContext:
    def test_bootstrap_returns_milestones_directory(self, tmp_path: Path) -> None:
        milestones = plan_cli.bootstrap_project_directory("demo")
        assert milestones == tmp_path / "data" / "demo" / ".ai" / "milestones"
        assert milestones.is_dir()
        # Idempotent.
        assert plan_cli.bootstrap_project_directory("demo") == milestones

    def test_load_context_values(self, tmp_path: Path, directive: Path) -> None:
        context = plan_cli.load_context("demo", str(directive))
        assert context["project_name"] == "demo"
        assert context["project_root"] == tmp_path / "data" / "demo"
        assert isinstance(context["project_root"], Path)
        assert context["directive"] == "# Directive\n\nBuild the thing.\n"
        assert context["directive_path"] == str(directive)
        assert "living_architecture" not in context

    def test_relative_directive_path_comes_back_absolute(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / "d.md").write_text("content", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        context = plan_cli.load_context("demo", "d.md")
        assert Path(context["directive_path"]).is_absolute()
        assert context["directive_path"] == str(tmp_path / "d.md")
        assert isinstance(context["directive_path"], str)

    def test_initialize_graph_state_exact_value(self, tmp_path: Path) -> None:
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
        assert state["metadata"]["thread"] is thread


# --- workflows -------------------------------------------------------------------------------


class TestCoroutineSignatures:
    @pytest.mark.parametrize("name", ["run_dry_run", "run_planning_workflow", "main"])
    def test_is_coroutine_function(self, name: str) -> None:
        assert inspect.iscoroutinefunction(getattr(plan_cli, name))


class TestDryRun:
    async def test_dry_run_reaches_no_agent_client_or_repository(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        directive: Path,
        agent_cls: Mock,
        log_switch: Mock,
        capsys: pytest.CaptureFixture,
    ) -> None:
        client_factory = Mock(name="create_llm_client")
        repo_cls = Mock(name="ThreadRepository")
        monkeypatch.setattr(llm_factory, "create_llm_client", client_factory)
        monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", repo_cls)

        code = await plan_cli.run_dry_run(str(directive), "demo")

        assert code == 0
        out = capsys.readouterr().out
        assert out == f"[DRY RUN] Project: demo\n[DRY RUN] Directive: {directive}\n"
        assert "Thread:" not in out
        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()
        agent_cls.assert_not_called()
        client_factory.assert_not_called()
        repo_cls.assert_not_called()
        log_switch.assert_not_called()

    async def test_main_dry_run_returns_zero(
        self, directive: Path, agent_cls: Mock, capsys: pytest.CaptureFixture
    ) -> None:
        code = await plan_cli.main(["--directive", str(directive), "--build", "demo", "--dry-run"])
        assert code == 0
        assert "[DRY RUN] Project: demo" in capsys.readouterr().out
        agent_cls.assert_not_called()

    def test_bare_file_dry_run_subprocess(self, tmp_path: Path, directive: Path) -> None:
        env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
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


class TestPlanningWorkflow:
    async def test_emitted_uuid_roundtrips_against_persisted_value(
        self, tmp_path: Path, directive: Path, agent_cls: Mock, capsys: pytest.CaptureFixture
    ) -> None:
        code = await plan_cli.run_planning_workflow(str(directive), "demo")
        assert code == 0
        emitted = _emitted_uuid(capsys.readouterr().out)

        db_path = tmp_path / "data" / "threads.db"
        assert db_path.is_file()
        repo = persistence.ThreadRepository(db_path=str(db_path))
        try:
            persisted = await repo.read(emitted)
            assert persisted is not None
            assert persisted.UUID == emitted
            # Negative control: an inline, never-persisted thread misses on read-back.
            inline = persistence.Thread()
            assert await repo.read(str(inline.UUID)) is None
        finally:
            await repo.close()

    async def test_does_not_construct_thread_repository(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        directive: Path,
        agent_cls: Mock,
    ) -> None:
        thread = persistence.Thread()
        repo = _fake_repo(thread)
        repo_cls = Mock(name="ThreadRepository", return_value=repo)
        monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", repo_cls)

        # initialize_graph_state never constructs a repository.
        plan_cli.initialize_graph_state(plan_cli.load_context("demo", str(directive)), thread)
        repo_cls.assert_not_called()

        # The workflow constructs exactly one, through the ``persistence`` module binding.
        await plan_cli.run_planning_workflow(str(directive), "demo")
        repo_cls.assert_called_once_with(db_path=str(tmp_path / "data" / "threads.db"))

    async def test_agent_is_constructed_without_arguments_and_executed_with_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        directive: Path,
        agent_cls: Mock,
        capsys: pytest.CaptureFixture,
    ) -> None:
        thread = persistence.Thread(UUID="AbCdEf-Mixed-Case")
        repo = _fake_repo(thread)
        monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", Mock(return_value=repo))

        await plan_cli.run_planning_workflow(str(directive), "demo")

        agent_cls.assert_called_once_with()
        execute = agent_cls.return_value.execute
        execute.assert_awaited_once()
        (state,), kwargs = execute.await_args
        assert kwargs == {}
        assert state["metadata"]["thread"] is thread
        assert state == plan_cli.initialize_graph_state(plan_cli.load_context("demo", str(directive)), thread)
        repo.create.assert_awaited_once_with()
        assert capsys.readouterr().out == "Thread: AbCdEf-Mixed-Case\n"

    async def test_log_switch_called_once_by_real_run(
        self, directive: Path, agent_cls: Mock, log_switch: Mock
    ) -> None:
        await plan_cli.run_planning_workflow(str(directive), "demo")
        assert log_switch.call_args_list == [call()]

    async def test_close_called_once_on_success(
        self, monkeypatch: pytest.MonkeyPatch, directive: Path, agent_cls: Mock
    ) -> None:
        repo = _fake_repo(persistence.Thread())
        monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", Mock(return_value=repo))
        assert await plan_cli.run_planning_workflow(str(directive), "demo") == 0
        assert repo.close.call_args_list == [call()]

    async def test_close_called_once_when_agent_raises(
        self, monkeypatch: pytest.MonkeyPatch, directive: Path, agent_cls: Mock, capsys: pytest.CaptureFixture
    ) -> None:
        repo = _fake_repo(persistence.Thread())
        monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", Mock(return_value=repo))
        agent_cls.return_value.execute.side_effect = RuntimeError("agent failed")
        with pytest.raises(RuntimeError, match="agent failed"):
            await plan_cli.run_planning_workflow(str(directive), "demo")
        assert repo.close.call_args_list == [call()]
        assert "Thread:" not in capsys.readouterr().out

    async def test_validates_before_bootstrapping(self, tmp_path: Path, agent_cls: Mock) -> None:
        with pytest.raises(FileNotFoundError):
            await plan_cli.run_planning_workflow(str(tmp_path / "missing.md"), "demo")
        assert not (tmp_path / "data" / "demo").exists()
        agent_cls.assert_not_called()


# --- main error handling ---------------------------------------------------------------------


class TestMainErrorHandling:
    @pytest.mark.parametrize("extra", [[], ["--dry-run"]])
    async def test_missing_directive_friendly_error(
        self, tmp_path: Path, agent_cls: Mock, capsys: pytest.CaptureFixture, extra: list[str]
    ) -> None:
        missing = str(tmp_path / "missing.md")
        code = await plan_cli.main(["--directive", missing, "--build", "demo", *extra])
        assert code == 1
        captured = capsys.readouterr()
        assert captured.err == f"Error: Directive file not found: {missing}\n"
        assert captured.out == ""
        assert not (tmp_path / "data" / "demo").exists()

    async def test_invalid_name_raises_value_error(self, directive: Path, agent_cls: Mock) -> None:
        with pytest.raises(ValueError):
            await plan_cli.main(["--directive", str(directive), "--build", ".."])
        agent_cls.assert_not_called()

    async def test_unexpected_error_prints_traceback_and_returns_1(
        self, monkeypatch: pytest.MonkeyPatch, directive: Path, agent_cls: Mock, capsys: pytest.CaptureFixture
    ) -> None:
        monkeypatch.setattr(plan_cli.persistence, "ThreadRepository", Mock(return_value=_fake_repo(persistence.Thread())))
        agent_cls.return_value.execute.side_effect = RuntimeError("agent exploded")
        code = await plan_cli.main(["--directive", str(directive), "--build", "demo"])
        assert code == 1
        err = capsys.readouterr().err
        assert "Traceback" in err
        assert "RuntimeError: agent exploded" in err


# --- module layout ---------------------------------------------------------------------------


def _top_level() -> list[ast.stmt]:
    return ast.parse(PLAN_SCRIPT.read_text(encoding="utf-8")).body


def _is_call(stmt: ast.stmt, dotted: str) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and ast.unparse(stmt.value.func) == dotted
    )


def _imports_app(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Import):
        return any(alias.name == "app" or alias.name.startswith("app.") for alias in stmt.names)
    if isinstance(stmt, ast.ImportFrom):
        return stmt.module is not None and (stmt.module == "app" or stmt.module.startswith("app."))
    return False


class TestModuleLayout:
    def test_sys_path_inserts_are_unconditional_top_level_before_app_imports(self) -> None:
        body = _top_level()
        inserts = [i for i, stmt in enumerate(body) if _is_call(stmt, "sys.path.insert")]
        inserted = set()
        for index in inserts:
            path_expr = body[index].value.args[1]  # type: ignore[attr-defined]
            value = eval(  # noqa: S307 - evaluates the script's own path expression
                compile(ast.Expression(path_expr), str(PLAN_SCRIPT), "eval"),
                {"Path": Path, "str": str, "__file__": str(PLAN_SCRIPT)},
            )
            inserted.add(Path(value))
        assert {ORCHESTRATOR_SRC.resolve(), CORE_SRC.resolve()} <= inserted
        first_app_import = min(i for i, stmt in enumerate(body) if _imports_app(stmt))
        assert max(inserts) < first_app_import

    def test_load_dotenv_follows_last_insert(self) -> None:
        body = _top_level()
        last_insert = max(i for i, stmt in enumerate(body) if _is_call(stmt, "sys.path.insert"))
        dotenv_calls = [i for i, stmt in enumerate(body) if _is_call(stmt, "load_dotenv")]
        assert dotenv_calls and min(dotenv_calls) > last_insert

    def test_persistence_bound_as_module(self) -> None:
        body = _top_level()
        assert any(
            isinstance(stmt, ast.Import)
            and any(alias.name == "app.core.persistence" and alias.asname == "persistence" for alias in stmt.names)
            for stmt in body
        )
        assert plan_cli.persistence is persistence

    def test_no_logging(self) -> None:
        tree = ast.parse(PLAN_SCRIPT.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "logging" for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "logging"
            if isinstance(node, ast.Name):
                assert node.id != "logger"
