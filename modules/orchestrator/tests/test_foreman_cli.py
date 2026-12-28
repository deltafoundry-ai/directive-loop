"""Foreman CLI tests."""

import ast
import contextlib
import inspect
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.core.config_loader as config_loader
import app.orchestrator
import app.orchestrator.foreman as foreman_engine
import scripts.foreman as foreman_cli
import scripts.plan as plan_cli

FOREMAN_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "foreman.py"
RUN_FOREMAN_TARGET = "app.orchestrator.foreman.run_foreman"
DISCOVER_TARGET = "app.orchestrator.foreman.discover_milestones"

THREAD_ID = "00000000-0000-0000-0000-000000000000"
BASE_ARGS = ["--thread", THREAD_ID, "--build", "demo"]


@pytest.fixture(autouse=True)
def framework_root(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def logging_state():
    """Give each test a script logger with no handler, and undo what it configured.

    The root logger's handlers belong to pytest; see `bare_root`.
    """
    loggers = [logging.getLogger("app.orchestrator"), foreman_cli.logger]
    saved = [(item, item.handlers[:], item.level, item.propagate) for item in loggers]
    root_level = logging.getLogger().level
    foreman_cli.logger.handlers = []
    yield
    for item, handlers, level, propagate in saved:
        item.handlers = handlers
        item.setLevel(level)
        item.propagate = propagate
    logging.getLogger().setLevel(root_level)


@contextlib.contextmanager
def bare_root():
    """A root logger with no handlers, as a fresh process has it.

    Entered inside the test body: pytest attaches its own handlers for each phase,
    and `basicConfig` does nothing while there is one.
    """
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    root.handlers = []
    root.setLevel(logging.WARNING)
    try:
        yield root
    finally:
        root.handlers = handlers
        root.setLevel(level)


@pytest.fixture
def run_foreman():
    with patch(RUN_FOREMAN_TARGET, new_callable=AsyncMock, return_value=0) as mock:
        yield mock


def make_project(root: Path, *numbers: int, name: str = "demo", cursor=None) -> Path:
    project = root / "data" / name
    milestones = project / ".ai" / "milestones"
    milestones.mkdir(parents=True)
    for number in numbers:
        (milestones / f"MILESTONE_{number}.md").write_text("spec\n", encoding="utf-8")
    if cursor is not None:
        (project / ".ai" / "foreman_state.json").write_text(
            json.dumps({"last_processed_milestone": cursor}), encoding="utf-8"
        )
    return project


def write_map(tmp_path: Path, content) -> str:
    path = tmp_path / "models.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    return str(path)


def bare_env(root: Path) -> dict:
    """The environment of a bare invocation: nothing puts `app` on the path."""
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["DELTA_FRAMEWORK_ROOT"] = str(root)
    return env


def run_script(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(FOREMAN_SCRIPT), *args],
        cwd=tmp_path,
        env=bare_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=10,
    )


# Module shape


def test_bootstrap_precedes_dotenv_which_precedes_app_imports():
    tree = ast.parse(FOREMAN_SCRIPT.read_text(encoding="utf-8"))
    inserts, dotenv_imports, dotenv_calls, app_imports = [], [], [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = ast.unparse(node.func)
            if called == "sys.path.insert":
                inserts.append(node.lineno)
            elif called == "load_dotenv":
                dotenv_calls.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "dotenv":
                dotenv_imports.append(node.lineno)
            elif node.module.startswith("app."):
                app_imports.append(node.lineno)
        elif isinstance(node, ast.Import):
            if any(alias.name.startswith("app.") for alias in node.names):
                app_imports.append(node.lineno)

    assert max(inserts) < min(dotenv_imports)
    assert max(inserts) < min(dotenv_calls) < min(app_imports)


def test_engine_is_bound_as_a_module_object():
    tree = ast.parse(FOREMAN_SCRIPT.read_text(encoding="utf-8"))

    assert foreman_cli.foreman_engine is foreman_engine
    assert not [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "app.orchestrator.foreman"
    ]


def test_engine_module_is_library_only():
    tree = ast.parse(Path(foreman_engine.__file__).read_text(encoding="utf-8"))

    main_guards = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and ast.unparse(node) == "__name__ == '__main__'"
    ]
    top_level = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert not main_guards
    assert not top_level & {"main", "parse_arguments"}


@pytest.mark.parametrize("name", ["main", "run_dry_run", "run_execution"])
def test_coroutine_functions(name):
    assert inspect.iscoroutinefunction(getattr(foreman_cli, name))


@pytest.mark.parametrize(
    "name",
    [
        "run_foreman",
        "discover_milestones",
        "log_event",
        "MILESTONE_START",
        "MILESTONE_END",
        "init_project",
        "start_target_runtime",
        "BootstrapError",
        "BlueprintValidationError",
    ],
)
def test_facade_export(name):
    assert name in app.orchestrator._LAZY_IMPORTS
    assert getattr(app.orchestrator, name) is not None


# Logging


class TestSetupLogging:
    def test_setup_logging_properties(self):
        with bare_root():
            returned = foreman_cli.setup_logging()

        assert returned is foreman_cli.logger
        assert returned.level == logging.INFO
        assert returned.propagate is False

    def test_engine_logger_enabled_for_info_and_warning(self):
        with bare_root():
            foreman_cli.setup_logging()
            package = logging.getLogger("app.orchestrator")

            assert package.level == logging.INFO
            assert package.isEnabledFor(logging.INFO)
            assert package.isEnabledFor(logging.WARNING)
            assert package.getEffectiveLevel() == logging.INFO
            assert foreman_engine.logger.isEnabledFor(logging.INFO)

    def test_engine_package_level_is_info(self):
        logging.getLogger("app.orchestrator").setLevel(logging.NOTSET)

        with bare_root():
            foreman_cli.setup_logging()

        assert logging.getLogger("app.orchestrator").level == logging.INFO

    def test_third_party_loggers_quiet(self):
        with bare_root() as root:
            foreman_cli.setup_logging()

            assert root.level == logging.ERROR
            assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    def test_root_and_script_handlers_stream_to_stderr(self):
        with bare_root() as root:
            module_logger = foreman_cli.setup_logging()

            [root_handler] = root.handlers
            [script_handler] = module_logger.handlers
            assert root_handler.stream is sys.stderr
            assert script_handler.stream is sys.stderr

    def test_formatters_are_symmetric(self):
        with bare_root() as root:
            module_logger = foreman_cli.setup_logging()
            handlers = [*root.handlers, *module_logger.handlers]

        assert len(handlers) == 2
        for handler in handlers:
            assert handler.formatter._fmt == foreman_cli._LOG_FORMAT
            assert handler.formatter.datefmt == foreman_cli._LOG_DATEFMT
        assert foreman_cli._LOG_FORMAT == (
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
        )
        assert foreman_cli._LOG_DATEFMT == "%Y-%m-%d %H:%M:%S"

    def test_repeated_calls_do_not_stack_handlers(self):
        with bare_root():
            for _ in range(3):
                module_logger = foreman_cli.setup_logging()

        assert len(module_logger.handlers) == 1

    def test_null_handler_preservation(self):
        handler = logging.NullHandler()
        foreman_cli.logger.addHandler(handler)

        with bare_root():
            module_logger = foreman_cli.setup_logging()

        assert module_logger.handlers == [handler]

    def test_live_subprocess_engine_info_reaches_stderr(self, tmp_path):
        program = "\n".join(
            [
                "import logging, runpy, sys",
                "script = runpy.run_path(sys.argv[1], run_name='foreman_cli')",
                "script['setup_logging']()",
                "logging.getLogger('app.orchestrator.foreman').info('engine-sentinel')",
                "logging.getLogger('httpx').info('third-party-sentinel')",
                "script['logger'].info('script-sentinel')",
            ]
        )

        result = subprocess.run(
            [sys.executable, "-c", program, str(FOREMAN_SCRIPT)],
            cwd=tmp_path,
            env=bare_env(tmp_path),
            capture_output=True,
            text=True,
            timeout=10,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        stamp = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
        assert re.fullmatch(
            rf"{stamp} - app\.orchestrator\.foreman - INFO - engine-sentinel\n"
            rf"{stamp} - foreman_cli - INFO - script-sentinel\n",
            result.stderr,
        ), result.stderr


# Build name


def test_project_name_pattern_matches_the_plan_cli():
    assert foreman_cli._PROJECT_NAME_RE.pattern == plan_cli._PROJECT_NAME_RE.pattern
    assert foreman_cli._PROJECT_NAME_RE.pattern == (
        r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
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
        "foo/bar",
        "foo\\bar",
        "foo bar",
        "foo:bar",
    ],
)
def test_project_name_rejected(name):
    assert not foreman_cli._PROJECT_NAME_RE.match(name)


@pytest.mark.parametrize("name", ["name", "a.b", "dl-59-1", "_x", "-x", "foo"])
def test_project_name_accepted(name):
    assert foreman_cli._PROJECT_NAME_RE.match(name)


class TestCheckOrder:
    async def test_missing_target_never_reaches_the_engine(
        self, tmp_path, run_foreman, capsys
    ):
        assert await foreman_cli.main(["--thread", THREAD_ID, "--build", "absent"]) == 1

        err = capsys.readouterr().err
        line = f" - ERROR - Project directory not found: {tmp_path / 'data' / 'absent'}\n"
        assert err.endswith(line)
        assert err.count("\n") == 1
        run_foreman.assert_not_awaited()

    async def test_existing_dot_dot_is_refused_by_name(self, tmp_path, run_foreman):
        (tmp_path / "data").mkdir()

        with pytest.raises(ValueError, match=r"^Invalid project name: \.\.\Z"):
            await foreman_cli.main(["--thread", THREAD_ID, "--build", ".."])

        run_foreman.assert_not_awaited()

    async def test_existence_is_checked_before_the_name(self, run_foreman, capsys):
        assert await foreman_cli.main(["--thread", THREAD_ID, "--build", "a..b"]) == 1

        assert "Project directory not found" in capsys.readouterr().err
        run_foreman.assert_not_awaited()

    async def test_invalid_thread_id(self, tmp_path, run_foreman):
        make_project(tmp_path)

        with pytest.raises(ValueError):
            await foreman_cli.main(["--thread", "notauuid", "--build", "demo"])

        run_foreman.assert_not_awaited()


class TestCwdAnchoredResolution:
    """A bare `--build` is anchored at `<cwd>/data` when nothing else names a root."""

    @pytest.fixture(autouse=True)
    def parent(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        make_project(tmp_path, name="dummy-target")
        return tmp_path

    async def test_bare_name(self, parent):
        with patch(DISCOVER_TARGET, return_value=[]) as discover:
            code = await foreman_cli.main(
                ["--thread", THREAD_ID, "--build", "dummy-target", "--dry-run"]
            )

        assert code == 0
        target = parent / "data" / "dummy-target"
        discover.assert_called_once_with(
            target / ".ai" / "milestones", project_path=target
        )

    async def test_absolute_path_is_not_a_build_name(self, parent):
        target = str(parent / "data" / "dummy-target")

        with pytest.raises(ValueError, match="Invalid project name"):
            await foreman_cli.main(["--thread", THREAD_ID, "--build", target])


# The command line


class TestProjectFlagRefusal:
    @pytest.mark.parametrize(
        "flag", [["--project", "demo"], ["--project=demo"]], ids=["split", "joined"]
    )
    async def test_refused_at_parse(self, flag, run_foreman, capsys):
        with pytest.raises(SystemExit) as exit_info:
            await foreman_cli.main(["--thread", "notauuid", *flag])

        assert exit_info.value.code == 2
        assert capsys.readouterr().err.endswith("did you mean --build demo?\n")
        run_foreman.assert_not_awaited()

    def test_refused_without_a_value(self, capsys):
        with pytest.raises(SystemExit) as exit_info:
            foreman_cli.parse_arguments([*BASE_ARGS, "--project"])

        assert exit_info.value.code == 2
        assert capsys.readouterr().err.endswith("did you mean --build <name>?\n")

    def test_help_lists_build(self, capsys):
        with pytest.raises(SystemExit) as exit_info:
            foreman_cli.parse_arguments(["--help"])

        assert exit_info.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)
        assert "--project" not in out


class TestParseArguments:
    def test_defaults_come_from_the_accessors(self, monkeypatch):
        monkeypatch.setattr(foreman_cli, "get_default_claude_model", lambda: "model-x")
        monkeypatch.setattr(foreman_cli, "get_foreman_timeout", lambda: 1234)
        monkeypatch.setattr(config_loader, "get_default_claude_effort", lambda: "max")

        args = foreman_cli.parse_arguments(BASE_ARGS)

        assert vars(args) == {
            "thread": THREAD_ID,
            "build": "demo",
            "container": None,
            "model": "model-x",
            "phase1_model": None,
            "phase1_model_map": None,
            "effort": "max",
            "phase1_effort": None,
            "timeout": 1234,
            "dry_run": False,
        }

    def test_thread_id_alias(self):
        args = foreman_cli.parse_arguments(["--thread-id", THREAD_ID, "--build", "demo"])

        assert args.thread == THREAD_ID

    def test_argv_none_reads_sys_argv(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["foreman.py", *BASE_ARGS])

        assert foreman_cli.parse_arguments().build == "demo"

    @pytest.mark.parametrize(
        "argv",
        [
            ["--build", "demo"],
            ["--thread", THREAD_ID],
            [],
            [*BASE_ARGS, "--effort", "extreme"],
            [*BASE_ARGS, "--phase1-effort", "extreme"],
            [*BASE_ARGS, "-m", "x"],
        ],
    )
    def test_usage_errors(self, argv):
        with pytest.raises(SystemExit) as exit_info:
            foreman_cli.parse_arguments(argv)

        assert exit_info.value.code == 2

    @pytest.mark.parametrize("level", config_loader.CLAUDE_EFFORT_LEVELS)
    def test_every_phase1_effort_level(self, level):
        args = foreman_cli.parse_arguments([*BASE_ARGS, "--phase1-effort", level])

        assert args.phase1_effort == level

    def test_effort_values(self):
        args = foreman_cli.parse_arguments(
            [*BASE_ARGS, "--effort", "high", "--phase1-effort", "low"]
        )

        assert (args.effort, args.phase1_effort) == ("high", "low")


class TestLoadPhase1ModelMap:
    def test_no_path(self):
        assert foreman_cli.load_phase1_model_map(None) is None

    def test_missing_file(self, tmp_path):
        path = str(tmp_path / "none.json")

        with pytest.raises(ValueError, match=re.escape(path)):
            foreman_cli.load_phase1_model_map(path)

    def test_directory(self, tmp_path):
        with pytest.raises(ValueError, match=re.escape(str(tmp_path))):
            foreman_cli.load_phase1_model_map(str(tmp_path))

    @pytest.mark.parametrize(
        "data",
        [b"\xff\xfe{}", b"{not json", b'["a"]', b'"a"'],
        ids=["not-utf8", "malformed", "list", "string"],
    )
    def test_unreadable_content(self, tmp_path, data):
        path = tmp_path / "models.json"
        path.write_bytes(data)

        with pytest.raises(ValueError, match=re.escape(str(path))) as error:
            foreman_cli.load_phase1_model_map(str(path))

        # A subclass of ValueError would be the decoder's own, which names no path.
        assert type(error.value) is ValueError

    @pytest.mark.parametrize(
        "content, key",
        [({"3": 1}, "3"), ({"default": None}, "default"), ({"foo": "m"}, "foo")],
    )
    def test_bad_entry_names_key_and_path(self, tmp_path, content, key):
        path = write_map(tmp_path, content)

        with pytest.raises(ValueError) as error:
            foreman_cli.load_phase1_model_map(path)

        assert repr(key) in str(error.value)
        assert path in str(error.value)

    def test_valid_map(self, tmp_path):
        path = write_map(
            tmp_path,
            {"1": "model-a", "12": "model-b", "default": "model-d", "_note": 1},
        )

        assert foreman_cli.load_phase1_model_map(path) == {
            1: "model-a",
            12: "model-b",
            "default": "model-d",
        }


# Dry run


class TestDryRun:
    async def test_logs_the_target_on_the_passed_logger(self, tmp_path, caplog):
        project = make_project(tmp_path)
        passed = logging.getLogger("test_foreman_cli.passed")

        with caplog.at_level(logging.INFO, logger=passed.name):
            assert await foreman_cli.run_dry_run(THREAD_ID, "demo", passed) == 0

        assert [(r.name, r.levelno, r.getMessage()) for r in caplog.records] == [
            (
                passed.name,
                logging.INFO,
                f"Dry run for thread {THREAD_ID} against {project}",
            )
        ]

    async def test_discovery_arguments(self, tmp_path):
        with patch(DISCOVER_TARGET, return_value=[]) as discover:
            await foreman_cli.run_dry_run(THREAD_ID, "demo", foreman_cli.logger)

        target = tmp_path / "data" / "demo"
        discover.assert_called_once_with(
            target / ".ai" / "milestones", project_path=target
        )

    async def test_lines_carry_milestone_numbers(self, tmp_path, capsys):
        make_project(tmp_path, 2, 10, 1)

        await foreman_cli.run_dry_run(THREAD_ID, "demo", foreman_cli.logger)

        assert capsys.readouterr().out == (
            "Execution plan for project 'demo':\n"
            "  1. MILESTONE_1.md\n"
            "  2. MILESTONE_2.md\n"
            "  10. MILESTONE_10.md\n"
        )

    async def test_cursor_filters_processed_milestones(self, tmp_path, capsys):
        make_project(tmp_path, 1, 2, 3, cursor=1)

        await foreman_cli.run_dry_run(THREAD_ID, "demo", foreman_cli.logger)

        assert capsys.readouterr().out == (
            "Execution plan for project 'demo':\n"
            "  2. MILESTONE_2.md\n"
            "  3. MILESTONE_3.md\n"
        )

    async def test_dispatch_through_main(self, tmp_path, run_foreman, capsys):
        make_project(tmp_path, 1)

        assert await foreman_cli.main([*BASE_ARGS, "--dry-run"]) == 0

        assert "Execution plan for project 'demo':\n" in capsys.readouterr().out
        run_foreman.assert_not_awaited()


# Execution


class TestRunExecution:
    async def test_container_none_is_forwarded_unchanged(self, run_foreman):
        await foreman_cli.run_execution(
            THREAD_ID, "demo", None, "m", 9, None, None, foreman_cli.logger
        )

        assert run_foreman.await_args.kwargs["container_name"] is None
        tree = ast.parse(inspect.getsource(foreman_cli.run_execution))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and ast.get_docstring(node):
                node.body = node.body[1:]
        assert "delta-1" not in ast.unparse(tree)

    async def test_forwarded_keywords_fit_the_engine(self, tmp_path):
        parameters = set(inspect.signature(foreman_engine.run_foreman).parameters)

        with patch(RUN_FOREMAN_TARGET, new_callable=AsyncMock, return_value=0) as mock:
            await foreman_cli.run_execution(
                THREAD_ID, "demo", None, "m", 9, None, None, foreman_cli.logger
            )

        forwarded = set(mock.await_args.kwargs)
        assert forwarded <= parameters
        assert {"model", "timeout", "phase1_model", "phase1_model_map"} <= forwarded
        assert "logger" not in forwarded
        assert mock.await_args.args == ()

    async def test_start_and_finish_lines(self, run_foreman, caplog):
        run_foreman.return_value = 2
        passed = logging.getLogger("test_foreman_cli.passed")

        with caplog.at_level(logging.INFO, logger=passed.name):
            code = await foreman_cli.run_execution(
                THREAD_ID, "demo", None, "m", 9, None, None, passed
            )

        assert code == 2
        assert [r.getMessage() for r in caplog.records] == [
            f"Starting foreman for project 'demo' (thread={THREAD_ID}, "
            "container=None, model=m, effort=default, phase1_effort=default, "
            "timeout=9s)",
            "Foreman finished with exit code 2",
        ]

    async def test_start_line_names_the_efforts(self, run_foreman, caplog):
        passed = logging.getLogger("test_foreman_cli.passed")

        with caplog.at_level(logging.INFO, logger=passed.name):
            await foreman_cli.run_execution(
                THREAD_ID,
                "demo",
                "box",
                "m",
                9,
                None,
                None,
                passed,
                effort="high",
                phase1_effort="low",
            )

        assert "container=box, model=m, effort=high, phase1_effort=low," in (
            caplog.records[0].getMessage()
        )


class TestMainForwarding:
    @pytest.fixture(autouse=True)
    def project(self, tmp_path):
        return make_project(tmp_path)

    async def test_container(self, run_foreman):
        await foreman_cli.main([*BASE_ARGS, "--container", "box"])

        assert run_foreman.await_args.kwargs["container_name"] == "box"

    async def test_values_and_exit_code(self, tmp_path, run_foreman):
        run_foreman.return_value = 7
        models = write_map(tmp_path, {"1": "model-a", "_note": 1})

        code = await foreman_cli.main(
            [
                *BASE_ARGS,
                "--phase1-model",
                "model-p1",
                "--phase1-model-map",
                models,
                "--model",
                "gate-model",
                "--timeout",
                "9",
                "--effort",
                "high",
                "--phase1-effort",
                "medium",
            ]
        )

        assert code == 7
        run_foreman.assert_awaited_once_with(
            thread_id=THREAD_ID,
            project_name="demo",
            container_name=None,
            model="gate-model",
            timeout=9,
            phase1_model="model-p1",
            phase1_model_map={1: "model-a"},
            effort="high",
            phase1_effort="medium",
        )


# Agreement with the Plan CLI


class TestCrossCliResolverAgreement:
    """The planner, the engine and this CLI must open the same database (C-009)."""

    async def _assert_agreement(self, root: Path):
        with patch(DISCOVER_TARGET, return_value=[]) as discover:
            await foreman_cli.run_dry_run(THREAD_ID, "demo", foreman_cli.logger)
        milestones_dir = discover.call_args.args[0]

        expected = root / "data" / "threads.db"
        assert expected.is_absolute()
        assert plan_cli._resolve_db_path() == expected
        assert foreman_engine._resolve_project_root() / "data" / "threads.db" == expected
        assert milestones_dir.parents[2] / "threads.db" == expected

    def _app_root(self, monkeypatch, exists: bool):
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: exists)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: exists)

    async def test_environment_override(self, tmp_path, monkeypatch):
        root = tmp_path / "framework"
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        self._app_root(monkeypatch, True)

        await self._assert_agreement(root)

    async def test_app_root(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.chdir(tmp_path)
        self._app_root(monkeypatch, True)

        await self._assert_agreement(Path("/app"))

    async def test_working_directory(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.chdir(tmp_path)
        self._app_root(monkeypatch, False)

        await self._assert_agreement(tmp_path)


# The script as a process


class TestScriptProcess:
    def test_help_from_a_bare_invocation(self, tmp_path):
        result = run_script(tmp_path, "--help")

        assert result.returncode == 0, result.stderr
        for flag in ("--build", "--thread", "--thread-id"):
            assert flag in result.stdout

    def test_exit_code_is_the_return_of_main(self, tmp_path):
        result = run_script(tmp_path, "--thread", THREAD_ID, "--build", "absent")

        assert result.returncode == 1
        assert "Project directory not found" in result.stderr
        assert "Traceback" not in result.stderr

    def test_dry_run(self, tmp_path):
        project = make_project(tmp_path, 1)

        result = run_script(
            tmp_path, "--thread", THREAD_ID, "--build", "demo", "--dry-run"
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "Execution plan for project 'demo':\n  1. MILESTONE_1.md\n"
        )
        assert result.stderr.endswith(
            f" - __main__ - INFO - Dry run for thread {THREAD_ID} against {project}\n"
        )
