"""Tests for ``scripts/plan.py``."""

import ast
import asyncio
import inspect
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.core.persistence as persistence
import scripts.plan as plan_cli

PLAN_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "plan.py"
DIRECTIVE_TEXT = "# Directive\n\nBuild the thing.\n"
# Holds hex letters, so that upper-casing it changes it.
FIXED_UUID = uuid.UUID("abcdef01-2345-4678-9abc-def012345678")


@pytest.fixture(autouse=True)
def stderr_switch(monkeypatch, tmp_path):
    """Keep every test out of ``/app/data`` and leave no stderr handler behind."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    with patch("app.core.llm_factory.log_calls_to_stderr") as switch:
        yield switch


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "directive.md"
    path.write_text(DIRECTIVE_TEXT, encoding="utf-8")
    return path


@pytest.fixture
def agent_class():
    """``LSEAgent``, patched at its definition site."""
    with patch("app.core.agents.engineering.LSEAgent") as cls:
        cls.return_value.execute = AsyncMock()
        yield cls


class FakeRepository:
    """A repository that records each ``close()`` call, awaited or not."""

    def __init__(self):
        self.thread = persistence.Thread(UUID="AbCdEf-Mixed-Case")
        self.create = AsyncMock(return_value=self.thread)
        self.close_calls = []

    def close(self, *args, **kwargs):
        self.close_calls.append((args, kwargs))

        async def closed():
            return None

        return closed()


@pytest.fixture
def repository():
    fake = FakeRepository()
    with patch.object(
        plan_cli.persistence, "ThreadRepository", return_value=fake
    ) as cls:
        fake.cls = cls
        yield fake


def argv_for(directive, build="demo", *extra):
    return ["--directive", str(directive), "--build", build, *extra]


def child_environment(root, **extra):
    """The environment for a bare-file run: no ``PYTHONPATH`` to hide a bad insert."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["DELTA_FRAMEWORK_ROOT"] = str(root)
    env.update(extra)
    return env


def run_bare_dry_run(root, directive, env):
    return subprocess.run(
        [sys.executable, str(PLAN_SCRIPT), *argv_for(directive), "--dry-run"],
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )


class TestParseArguments:
    @pytest.mark.parametrize(
        ("arguments", "ending"),
        [
            (["--directive", "d.md", "--project", "demo"], "demo"),
            (["--directive", "d.md", "--build", "a", "--project", "b"], "b"),
            (["--project", "demo"], "demo"),
            (["--directive", "d.md", "--project=demo"], "demo"),
        ],
    )
    def test_project_is_refused(self, arguments, ending, capsys):
        with pytest.raises(SystemExit) as exit_info:
            plan_cli.parse_arguments(arguments)

        assert exit_info.value.code == 2
        message = capsys.readouterr().err.rstrip("\n").split("\n")[-1]
        assert message.endswith(f"did you mean --build {ending}?")
        assert "--directive" not in message
        assert "required" not in message

    def test_directive_is_required(self, capsys):
        with pytest.raises(SystemExit) as exit_info:
            plan_cli.parse_arguments(["--build", "demo"])

        assert exit_info.value.code == 2
        message = capsys.readouterr().err.rstrip("\n").split("\n")[-1]
        assert "--directive" in message

    def test_help_lists_build(self, capsys):
        with pytest.raises(SystemExit) as exit_info:
            plan_cli.parse_arguments(["--help"])

        assert exit_info.value.code == 0
        rows = capsys.readouterr().out.split("\n")
        assert any(re.match(r"^  (?:-\w, )?--build(?![\w-])", row) for row in rows)

    def test_parses_the_flags(self):
        args = plan_cli.parse_arguments(argv_for("d.md", "demo", "--dry-run"))

        assert (args.directive, args.build, args.dry_run) == ("d.md", "demo", True)
        assert plan_cli.parse_arguments(argv_for("d.md")).dry_run is False


class TestValidateInputs:
    def test_pattern_is_canonical(self):
        assert (
            plan_cli._PROJECT_NAME_RE.pattern
            == r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
        )

    @pytest.mark.parametrize(
        "name",
        [
            "..",
            ".",
            "...",
            ".hidden",
            "a..b",
            "name\n",
            "a/b",
            "a\\b",
            "a b",
            "a:b",
            "",
        ],
    )
    def test_rejects_name(self, directive, name):
        with pytest.raises(ValueError):
            plan_cli.validate_inputs(str(directive), name)

    @pytest.mark.parametrize("name", ["1.2.3", "demo", "dl-60_1", "name"])
    def test_accepts_name(self, directive, name):
        plan_cli.validate_inputs(str(directive), name)

    def test_directory_is_a_missing_directive(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path), "demo")

    def test_directive_is_checked_before_name(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path / "missing.md"), "invalid/name")


class TestProjectSetup:
    def test_bootstrap_is_idempotent(self, tmp_path):
        expected = tmp_path / "data" / "demo" / ".ai" / "milestones"

        assert plan_cli.bootstrap_project_directory("demo") == expected
        assert expected.is_dir()
        assert plan_cli.bootstrap_project_directory("demo") == expected

    def test_load_context(self, tmp_path, directive):
        context = plan_cli.load_context("demo", str(directive))

        assert context == {
            "project_name": "demo",
            "project_root": tmp_path / "data" / "demo",
            "directive": DIRECTIVE_TEXT,
            "directive_path": str(directive),
        }

    def test_relative_directive_path_is_absolutized(
        self, monkeypatch, tmp_path, directive
    ):
        monkeypatch.chdir(tmp_path)

        context = plan_cli.load_context("demo", directive.name)

        assert context["directive_path"] == str(tmp_path / directive.name)


class TestInitializeGraphState:
    def test_exact_state(self, tmp_path):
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

    def test_empty_context(self):
        state = plan_cli.initialize_graph_state({}, persistence.Thread())

        assert state["directive"] == ""
        assert state["project_context"] == ""
        assert state["metadata"]["directive_path"] == ""

    def test_does_not_construct_thread_repository(self):
        with patch.object(plan_cli.persistence, "ThreadRepository") as cls:
            plan_cli.initialize_graph_state({}, persistence.Thread())

        cls.assert_not_called()


class TestResolvers:
    def test_app_root_exists_reports_app(self):
        assert plan_cli._app_root_exists() is Path("/app").exists() is True

    def test_environment_wins(self, monkeypatch, tmp_path):
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)

        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    @pytest.mark.parametrize("value", [None, ""])
    @pytest.mark.parametrize("app_exists", [True, False])
    def test_without_environment(self, monkeypatch, tmp_path, value, app_exists):
        if value is None:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", value)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: app_exists)
        monkeypatch.chdir(tmp_path)
        data = Path("/app/data") if app_exists else tmp_path / "data"

        assert plan_cli._resolve_db_path() == data / "threads.db"
        assert plan_cli._resolve_project_path() == data


@pytest.mark.parametrize("name", ["run_dry_run", "run_planning_workflow", "main"])
def test_is_a_coroutine_function(name):
    assert inspect.iscoroutinefunction(getattr(plan_cli, name))


class TestDryRun:
    async def test_reports_without_planning(
        self, tmp_path, directive, stderr_switch, capsys
    ):
        with (
            patch("app.core.agents.engineering.LSEAgent") as agent,
            patch("app.core.llm_factory.create_llm_client") as client,
            patch.object(plan_cli.persistence, "ThreadRepository") as repo,
        ):
            assert await plan_cli.run_dry_run(str(directive), "demo") == 0

        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()
        assert capsys.readouterr().out == (
            f"[DRY RUN] Project: demo\n[DRY RUN] Directive: {directive}\n"
        )
        for mock in (agent, client, repo, stderr_switch):
            mock.assert_not_called()


class TestPlanningWorkflow:
    async def test_missing_directive_creates_nothing(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            await plan_cli.run_planning_workflow(str(tmp_path / "no.md"), "demo")

        assert not (tmp_path / "data" / "demo").exists()

    async def test_runs_the_agent_on_the_created_thread(
        self, directive, agent_class, repository, stderr_switch, capsys
    ):
        assert await plan_cli.run_planning_workflow(str(directive), "demo") == 0

        agent_class.assert_called_once_with()
        execute = agent_class.return_value.execute
        execute.assert_awaited_once()
        state = execute.await_args.args[0]
        assert state["metadata"]["thread"] is repository.thread
        repository.create.assert_awaited_once_with()
        stderr_switch.assert_called_once_with()
        assert capsys.readouterr().out == "Thread: AbCdEf-Mixed-Case\n"

    async def test_switch_is_on_before_the_repository_is_built(
        self, directive, agent_class, repository, stderr_switch
    ):
        built_when_called = []
        stderr_switch.side_effect = lambda: built_when_called.append(
            repository.cls.call_count
        )

        await plan_cli.run_planning_workflow(str(directive), "demo")

        assert built_when_called == [0]
        assert repository.cls.call_count == 1

    async def test_repository_gets_the_absolute_database_path(
        self, monkeypatch, tmp_path, directive, agent_class, repository
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", ".")

        await plan_cli.run_planning_workflow(str(directive), "demo")

        repository.cls.assert_called_once_with(
            db_path=str(tmp_path / "data" / "threads.db")
        )

    async def test_closes_once_on_success(self, directive, agent_class, repository):
        await plan_cli.run_planning_workflow(str(directive), "demo")

        assert repository.close_calls == [((), {})]

    async def test_closes_once_when_the_agent_raises(
        self, directive, agent_class, repository, capsys
    ):
        agent_class.return_value.execute.side_effect = RuntimeError("agent")

        with pytest.raises(RuntimeError, match="^agent$"):
            await plan_cli.run_planning_workflow(str(directive), "demo")

        assert repository.close_calls == [((), {})]
        assert capsys.readouterr().out == ""

    async def test_constructor_error_propagates(self, directive, agent_class):
        with patch.object(
            plan_cli.persistence,
            "ThreadRepository",
            side_effect=RuntimeError("boom"),
        ):
            with pytest.raises(RuntimeError, match="^boom$"):
                await plan_cli.run_planning_workflow(str(directive), "demo")

        agent_class.assert_not_called()

    async def test_emitted_uuid_roundtrips_against_persisted_value(
        self, tmp_path, directive, agent_class, capsys
    ):
        async def emit_and_read_back():
            await plan_cli.run_planning_workflow(str(directive), "demo")
            emitted = capsys.readouterr().out.removeprefix("Thread: ").rstrip("\n")
            reader = persistence.ThreadRepository(
                db_path=str(tmp_path / "data" / "threads.db")
            )
            try:
                return (
                    emitted,
                    await reader.read(emitted),
                    await reader.read(emitted.upper()),
                )
            finally:
                await reader.close()

        with patch.object(persistence.uuid, "uuid4", return_value=FIXED_UUID):
            emitted, stored, upper_cased = await emit_and_read_back()

        assert emitted == str(FIXED_UUID)
        assert stored is not None
        # Negative control: an upper-cased UUID misses the row.
        assert upper_cased is None

        class InlineThreadRepository(persistence.ThreadRepository):
            async def create(self, uuid=None):
                return persistence.Thread()

        # Negative control: a thread made inline is never persisted.
        with patch.object(
            plan_cli.persistence, "ThreadRepository", InlineThreadRepository
        ):
            await plan_cli.run_planning_workflow(str(directive), "demo")
        inline = capsys.readouterr().out.removeprefix("Thread: ").rstrip("\n")
        reader = persistence.ThreadRepository(
            db_path=str(tmp_path / "data" / "threads.db")
        )
        try:
            assert await reader.read(inline) is None
        finally:
            await reader.close()


class TestMain:
    @pytest.mark.parametrize("extra", [[], ["--dry-run"]])
    async def test_missing_directive(self, tmp_path, capsys, extra):
        missing = tmp_path / "missing.md"

        assert await plan_cli.main(argv_for(missing, "demo", *extra)) == 1

        captured = capsys.readouterr()
        assert captured.err == f"Error: Directive file not found: {missing}\n"
        assert captured.out == ""
        assert not (tmp_path / "data" / "demo").exists()

    async def test_dry_run_flag_selects_the_dry_run(self):
        with (
            patch.object(plan_cli, "run_dry_run", return_value=0) as dry,
            patch.object(plan_cli, "run_planning_workflow") as real,
        ):
            assert await plan_cli.main(argv_for("d.md", "demo", "--dry-run")) == 0

        dry.assert_awaited_once_with("d.md", "demo")
        real.assert_not_called()

    async def test_default_selects_the_workflow(self):
        with (
            patch.object(plan_cli, "run_dry_run") as dry,
            patch.object(plan_cli, "run_planning_workflow", return_value=0) as real,
        ):
            assert await plan_cli.main(argv_for("d.md")) == 0

        real.assert_awaited_once_with("d.md", "demo")
        dry.assert_not_called()

    async def test_invalid_name_is_reraised(self, directive):
        with pytest.raises(ValueError):
            await plan_cli.main(argv_for(directive, "a/b"))

    async def test_value_error_after_validation_is_reraised(
        self, directive, agent_class, repository
    ):
        agent_class.return_value.execute.side_effect = ValueError("late")

        with pytest.raises(ValueError, match="^late$"):
            await plan_cli.main(argv_for(directive))

    async def test_other_exception_prints_traceback(
        self, directive, agent_class, repository, capsys
    ):
        agent_class.return_value.execute.side_effect = RuntimeError("boom")

        assert await plan_cli.main(argv_for(directive)) == 1

        error = capsys.readouterr().err
        assert error.startswith("Traceback")
        assert error.endswith("RuntimeError: boom\n")

    async def test_cancellation_propagates(self):
        with patch.object(
            plan_cli, "run_planning_workflow", side_effect=asyncio.CancelledError
        ):
            with pytest.raises(asyncio.CancelledError):
                await plan_cli.main(argv_for("d.md"))


class TestModuleTop:
    @staticmethod
    def statements():
        return ast.parse(PLAN_SCRIPT.read_text(encoding="utf-8")).body

    @staticmethod
    def positions(statements, call):
        return [
            index
            for index, node in enumerate(statements)
            if isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and ast.unparse(node.value.func) == call
        ]

    def test_path_inserts_precede_the_app_imports(self):
        statements = self.statements()
        inserts = self.positions(statements, "sys.path.insert")
        app_imports = [
            index
            for index, node in enumerate(statements)
            if (
                isinstance(node, ast.ImportFrom)
                and (node.module or "").split(".")[0] == "app"
            )
            or (
                isinstance(node, ast.Import)
                and any(a.name.split(".")[0] == "app" for a in node.names)
            )
        ]

        assert len(inserts) == 2
        assert max(inserts) < min(app_imports)

    def test_load_dotenv_follows_the_last_insert(self):
        statements = self.statements()
        (load,) = self.positions(statements, "load_dotenv")

        assert load > max(self.positions(statements, "sys.path.insert"))

    def test_does_not_import_logging(self):
        imported = [
            name
            for node in ast.walk(ast.parse(PLAN_SCRIPT.read_text(encoding="utf-8")))
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for name in [getattr(node, "module", None), *(a.name for a in node.names)]
        ]

        assert "logging" not in imported


class TestBareFileRun:
    def test_dry_run(self, tmp_path, directive):
        result = run_bare_dry_run(tmp_path, directive, child_environment(tmp_path))

        assert result.returncode == 0, result.stderr
        assert "[DRY RUN] Project: demo\n" in result.stdout
        assert "Thread:" not in result.stdout
        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()

    def test_directive_is_read_as_utf8_under_an_ascii_locale(self, tmp_path):
        directive = tmp_path / "directive.md"
        directive.write_text("# \N{SECTION SIGN} \N{EM DASH}\n", encoding="utf-8")
        env = child_environment(
            tmp_path, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0"
        )

        result = run_bare_dry_run(tmp_path, directive, env)

        assert result.returncode == 0, result.stderr
