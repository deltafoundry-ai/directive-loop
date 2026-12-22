"""Tests for the Foreman CLI.

Every test runs with ``DELTA_FRAMEWORK_ROOT`` set to its ``tmp_path`` and with
``run_foreman`` mocked, so no test starts the engine or touches ``data/``.
Logger state is restored after each test.
"""
import ast
import contextlib
import inspect
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.core.config_loader as config_loader
import app.orchestrator
import app.orchestrator.foreman as foreman_engine
import scripts.foreman as foreman_cli
import scripts.plan as plan_cli

CLI_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "foreman.py"
THREAD = "12345678-1234-5678-1234-567812345678"
BASE = ["--thread", THREAD, "--build", "demo"]


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def restore_loggers():
    """Start each test with a bare script logger and restore it afterwards."""
    script = logging.getLogger(foreman_cli.__name__)
    package = logging.getLogger("app.orchestrator")
    saved = (script.handlers[:], script.level, script.propagate, package.level)
    script.handlers = []
    yield
    script.handlers, propagate = saved[0], saved[2]
    script.setLevel(saved[1])
    script.propagate = propagate
    package.setLevel(saved[3])


@contextlib.contextmanager
def bare_root():
    """Give ``basicConfig`` a root without handlers, then put root back."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    root.handlers = []
    try:
        yield root
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)


@pytest.fixture
def project(framework_root):
    path = framework_root / "data" / "demo"
    (path / ".ai" / "milestones").mkdir(parents=True)
    return path


@pytest.fixture
def engine_run(monkeypatch):
    mock = AsyncMock(return_value=0)
    monkeypatch.setattr(foreman_engine, "run_foreman", mock)
    return mock


def write_milestones(project, *numbers):
    for number in numbers:
        path = project / ".ai" / "milestones" / f"MILESTONE_{number}.md"
        path.write_text(f"### Milestone {number}: T\n", encoding="utf-8")


def map_file(tmp_path, text):
    path = tmp_path / "map.json"
    path.write_text(text, encoding="utf-8")
    return str(path)


def script_tree():
    return ast.parse(CLI_SCRIPT.read_text(encoding="utf-8"))


class TestSource:
    def test_path_bootstrap_then_dotenv_then_app_imports(self):
        source = CLI_SCRIPT.read_text(encoding="utf-8")
        insert = source.index("sys.path.insert")
        dotenv = source.index("load_dotenv()")
        first_app = re.search(r"^(?:import|from) app\.", source, re.MULTILINE)
        assert insert < dotenv < first_app.start()

    def test_engine_is_bound_as_a_module(self):
        for node in ast.walk(script_tree()):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "app.orchestrator.foreman"
                assert node.module != "app.orchestrator"
        assert foreman_cli.foreman_engine is foreman_engine

    def test_engine_is_library_only(self):
        tree = ast.parse(Path(foreman_engine.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                names = [n.id for n in ast.walk(node) if isinstance(n, ast.Name)]
                values = [
                    n.value for n in ast.walk(node) if isinstance(n, ast.Constant)
                ]
                assert not ("__name__" in names and "__main__" in values)
        top_level = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert not top_level & {"main", "parse_arguments"}

    @pytest.mark.parametrize("name", ["main", "run_dry_run", "run_execution"])
    def test_coroutine_functions(self, name):
        assert inspect.iscoroutinefunction(getattr(foreman_cli, name))

    def test_project_name_pattern_matches_plan(self):
        assert foreman_cli._PROJECT_NAME_RE.pattern == plan_cli._PROJECT_NAME_RE.pattern

    @pytest.mark.parametrize(
        "name", [".", "..", "...", ".hidden", "a..b", "name\n", "a/b", ""]
    )
    def test_project_name_pattern_rejects(self, name):
        assert foreman_cli._PROJECT_NAME_RE.match(name) is None

    @pytest.mark.parametrize("name", ["name", "a.b", "dl-56-1", "_x", "-x"])
    def test_project_name_pattern_accepts(self, name):
        assert foreman_cli._PROJECT_NAME_RE.match(name)


class TestFacade:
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
    def test_export_is_listed_and_resolves(self, name):
        assert name in app.orchestrator._LAZY_IMPORTS
        assert getattr(app.orchestrator, name) is not None


class TestParseArguments:
    def test_defaults(self):
        args = foreman_cli.parse_arguments(BASE)
        assert args.thread == THREAD
        assert args.build == "demo"
        assert args.model == config_loader.get_default_claude_model()
        assert args.timeout == config_loader.get_foreman_timeout()
        assert args.effort == config_loader.get_default_claude_effort()
        assert args.container is None
        assert args.phase1_model is None
        assert args.phase1_model_map is None
        assert args.phase1_effort is None
        assert args.dry_run is False

    def test_defaults_are_read_from_the_accessors(self, monkeypatch):
        monkeypatch.setattr(foreman_cli, "get_default_claude_model", lambda: "m-x")
        monkeypatch.setattr(foreman_cli, "get_foreman_timeout", lambda: 11)
        monkeypatch.setattr(config_loader, "get_default_claude_effort", lambda: "max")
        args = foreman_cli.parse_arguments(BASE)
        assert (args.model, args.timeout, args.effort) == ("m-x", 11, "max")

    def test_thread_id_alias(self):
        args = foreman_cli.parse_arguments(["--thread-id", THREAD, "--build", "demo"])
        assert args.thread == THREAD

    @pytest.mark.parametrize(
        "argv", [["--build", "demo"], ["--thread", THREAD], []]
    )
    def test_missing_required_flag(self, argv):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(argv)
        assert excinfo.value.code == 2

    @pytest.mark.parametrize(
        "extra",
        [["--effort", "extreme"], ["--phase1-effort", "extreme"], ["-m", "x"]],
    )
    def test_refused_arguments(self, extra):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(BASE + extra)
        assert excinfo.value.code == 2

    @pytest.mark.parametrize("level", config_loader.CLAUDE_EFFORT_LEVELS)
    def test_every_phase1_effort_level(self, level):
        args = foreman_cli.parse_arguments(BASE + ["--phase1-effort", level])
        assert args.phase1_effort == level

    def test_the_two_efforts_are_separate(self):
        args = foreman_cli.parse_arguments(
            BASE + ["--effort", "high", "--phase1-effort", "low"]
        )
        assert (args.effort, args.phase1_effort) == ("high", "low")

    async def test_project_is_refused_before_the_thread_id(self, capsys, engine_run):
        with pytest.raises(SystemExit) as excinfo:
            await foreman_cli.main(["--thread", "notauuid", "--project", "demo"])
        assert excinfo.value.code == 2
        assert capsys.readouterr().err.endswith("did you mean --build demo?\n")
        engine_run.assert_not_awaited()

    def test_help_lists_build(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(["--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)
        assert "--project" not in out


class TestModelMap:
    def test_none(self):
        assert foreman_cli.load_phase1_model_map(None) is None

    def test_keys_are_normalized(self, tmp_path):
        path = map_file(
            tmp_path, '{"1": "a", "12": "b", "default": "d", "_note": 1}'
        )
        assert foreman_cli.load_phase1_model_map(path) == {
            1: "a",
            12: "b",
            "default": "d",
        }

    @pytest.mark.parametrize(
        ("text", "named"),
        [
            ("{not json", ""),
            ('["a"]', ""),
            ('{"one": "a"}', "'one'"),
            ('{"3": 4}', "'3'"),
            ('{"default": null}', "'default'"),
        ],
    )
    def test_malformed(self, tmp_path, text, named):
        path = map_file(tmp_path, text)
        with pytest.raises(ValueError) as excinfo:
            foreman_cli.load_phase1_model_map(path)
        assert path in str(excinfo.value)
        assert named in str(excinfo.value)

    def test_directory(self, tmp_path):
        with pytest.raises(ValueError) as excinfo:
            foreman_cli.load_phase1_model_map(str(tmp_path))
        assert str(tmp_path) in str(excinfo.value)

    def test_missing_file(self, tmp_path):
        path = str(tmp_path / "absent.json")
        with pytest.raises(ValueError) as excinfo:
            foreman_cli.load_phase1_model_map(path)
        assert path in str(excinfo.value)

    def test_non_utf8_file(self, tmp_path):
        path = tmp_path / "map.json"
        path.write_bytes(b'{"1": "\xff"}')
        with pytest.raises(ValueError) as excinfo:
            foreman_cli.load_phase1_model_map(str(path))
        assert str(path) in str(excinfo.value)


def test_validate_thread_id():
    assert foreman_cli.validate_thread_id(THREAD) is None
    with pytest.raises(ValueError):
        foreman_cli.validate_thread_id("notauuid")


class TestLogging:
    def test_script_logger_is_returned_at_info_without_propagation(self):
        with bare_root():
            returned = foreman_cli.setup_logging()
        assert returned is foreman_cli.logger
        assert returned.level == logging.INFO
        assert returned.propagate is False

    def test_engine_logger_enabled_for_info_and_warning(self):
        with bare_root():
            foreman_cli.setup_logging()
            engine = logging.getLogger(foreman_engine.__name__)
            assert engine.isEnabledFor(logging.INFO)
            assert engine.isEnabledFor(logging.WARNING)

    def test_engine_package_level_is_info(self):
        package = logging.getLogger("app.orchestrator")
        package.setLevel(logging.NOTSET)
        with bare_root():
            foreman_cli.setup_logging()
        assert package.level == logging.INFO

    def test_third_party_stays_quiet(self):
        with bare_root() as root:
            foreman_cli.setup_logging()
            assert root.level == logging.ERROR
            assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    def test_root_and_script_handlers_stream_to_stderr(self):
        with bare_root() as root:
            script = foreman_cli.setup_logging()
            (root_handler,) = root.handlers
            (script_handler,) = script.handlers
            assert root_handler.stream is sys.stderr
            assert script_handler.stream is sys.stderr

    def test_formatters_are_symmetric(self):
        with bare_root() as root:
            script = foreman_cli.setup_logging()
            for handler in (root.handlers[0], script.handlers[0]):
                assert handler.formatter._fmt == foreman_cli._LOG_FORMAT
                assert handler.formatter.datefmt == foreman_cli._LOG_DATEFMT

    def test_repeated_calls_do_not_stack_handlers(self):
        with bare_root():
            for _ in range(3):
                script = foreman_cli.setup_logging()
        assert len(script.handlers) == 1

    def test_an_existing_handler_is_kept_alone(self):
        handler = logging.NullHandler()
        logging.getLogger(foreman_cli.__name__).addHandler(handler)
        with bare_root():
            script = foreman_cli.setup_logging()
        assert script.handlers == [handler]

    def test_live_subprocess_engine_info_reaches_stderr(self, tmp_path):
        code = (
            "import importlib.util, logging, sys\n"
            "spec = importlib.util.spec_from_file_location('cli', sys.argv[1])\n"
            "cli = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(cli)\n"
            "cli.setup_logging()\n"
            "engine = logging.getLogger(cli.foreman_engine.__name__)\n"
            "engine.info('ENGINE-SENTINEL')\n"
            "logging.getLogger('httpx').info('THIRD-PARTY-SENTINEL')\n"
            "cli.logger.info('SCRIPT-SENTINEL')\n"
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        result = subprocess.run(
            [sys.executable, "-c", code, str(CLI_SCRIPT)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr.count("ENGINE-SENTINEL") == 1
        assert result.stderr.count("SCRIPT-SENTINEL") == 1
        assert "THIRD-PARTY-SENTINEL" not in result.stderr
        assert result.stdout == ""


class TestValidationOrder:
    @pytest.mark.parametrize("name", ["absent", "a..b"])
    async def test_missing_target_exits_one(
        self, framework_root, capsys, engine_run, name
    ):
        (framework_root / "data").mkdir()
        rc = await foreman_cli.main(["--thread", THREAD, "--build", name])
        assert rc == 1
        err = capsys.readouterr().err
        expected = f"Project directory not found: {framework_root / 'data' / name}"
        assert err.endswith(f" - ERROR - {expected}\n")
        assert err.count("\n") == 1
        assert "Traceback" not in err
        engine_run.assert_not_awaited()

    async def test_existing_dot_dot_fails_the_name_check(
        self, framework_root, engine_run
    ):
        (framework_root / "data").mkdir()
        with pytest.raises(ValueError, match="Invalid project name"):
            await foreman_cli.main(["--thread", THREAD, "--build", ".."])
        engine_run.assert_not_awaited()

    async def test_bad_thread_id(self, project, engine_run):
        with pytest.raises(ValueError):
            await foreman_cli.main(["--thread", "notauuid", "--build", "demo"])
        engine_run.assert_not_awaited()


class TestDryRun:
    async def test_prints_milestone_numbers_in_order(
        self, project, capsys, engine_run
    ):
        write_milestones(project, 2, 10, 1)
        assert await foreman_cli.main(BASE + ["--dry-run"]) == 0
        assert capsys.readouterr().out.splitlines() == [
            "Execution plan for project 'demo':",
            "  1. MILESTONE_1.md",
            "  2. MILESTONE_2.md",
            "  10. MILESTONE_10.md",
        ]
        engine_run.assert_not_awaited()

    async def test_cursor_filters_the_plan(self, project, capsys):
        write_milestones(project, 1, 2, 3)
        (project / ".ai" / "foreman_state.json").write_text(
            '{"last_processed_milestone": 1}', encoding="utf-8"
        )
        assert await foreman_cli.main(BASE + ["--dry-run"]) == 0
        assert capsys.readouterr().out.splitlines() == [
            "Execution plan for project 'demo':",
            "  2. MILESTONE_2.md",
            "  3. MILESTONE_3.md",
        ]

    async def test_logs_and_passes_the_project_path(
        self, project, monkeypatch, caplog
    ):
        spy = MagicMock(return_value=[])
        monkeypatch.setattr(foreman_engine, "discover_milestones", spy)
        test_logger = logging.getLogger("test.foreman_cli")
        with caplog.at_level(logging.INFO, logger=test_logger.name):
            assert await foreman_cli.run_dry_run(THREAD, "demo", test_logger) == 0
        spy.assert_called_once_with(
            project / ".ai" / "milestones", project_path=project
        )
        assert caplog.record_tuples == [
            (
                test_logger.name,
                logging.INFO,
                f"Dry run for thread {THREAD} against {project}",
            )
        ]


class TestExecution:
    async def test_none_container_is_forwarded(self, engine_run):
        test_logger = MagicMock()
        rc = await foreman_cli.run_execution(
            THREAD, "demo", None, "m", 5, None, None, test_logger
        )
        assert rc == 0
        engine_run.assert_awaited_once()
        assert engine_run.await_args.kwargs["container_name"] is None

    def test_no_default_container_is_built(self):
        tree = ast.parse(inspect.getsource(foreman_cli.run_execution))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if ast.get_docstring(node) is not None:
                    node.body = node.body[1:]
        assert "delta-1" not in ast.unparse(tree)

    async def test_start_and_finish_lines(self, engine_run):
        engine_run.return_value = 2
        test_logger = MagicMock()
        rc = await foreman_cli.run_execution(
            THREAD, "demo", None, "m", 5, None, None, test_logger
        )
        assert rc == 2
        assert [c.args[0] for c in test_logger.info.call_args_list] == [
            f"Starting foreman for project 'demo' (thread={THREAD}, "
            "container=None, model=m, effort=default, phase1_effort=default, "
            "timeout=5s)",
            "Foreman finished with exit code 2",
        ]

    async def test_start_line_names_the_efforts(self, engine_run):
        test_logger = MagicMock()
        await foreman_cli.run_execution(
            THREAD,
            "demo",
            "box",
            "m",
            5,
            None,
            None,
            test_logger,
            effort="high",
            phase1_effort="low",
        )
        line = test_logger.info.call_args_list[0].args[0]
        assert "container=box" in line
        assert "effort=high, phase1_effort=low" in line

    async def test_kwargs_are_engine_parameters(self, engine_run):
        await foreman_cli.run_execution(
            THREAD, "demo", None, "m", 5, "p1", {1: "a"}, MagicMock()
        )
        sent = set(engine_run.await_args.kwargs)
        # The real signature: the fixture has replaced ``run_foreman``.
        engine_tree = ast.parse(
            Path(foreman_engine.__file__).read_text(encoding="utf-8")
        )
        (run_foreman_node,) = [
            node
            for node in engine_tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_foreman"
        ]
        assert sent <= {a.arg for a in run_foreman_node.args.args}
        assert {"model", "timeout", "phase1_model", "phase1_model_map"} <= sent
        assert "logger" not in sent

    async def test_container_flag_reaches_the_engine(self, project, engine_run):
        await foreman_cli.main(BASE + ["--container", "box"])
        assert engine_run.await_args.kwargs["container_name"] == "box"

    async def test_efforts_reach_the_engine(self, project, engine_run):
        await foreman_cli.main(
            BASE + ["--effort", "high", "--phase1-effort", "medium"]
        )
        assert engine_run.await_args.kwargs["effort"] == "high"
        assert engine_run.await_args.kwargs["phase1_effort"] == "medium"

    async def test_values_reach_the_engine(self, project, tmp_path, engine_run):
        engine_run.return_value = 7
        path = map_file(tmp_path, '{"1": "model-a", "_note": 1}')
        rc = await foreman_cli.main(
            BASE
            + ["--phase1-model", "model-p1", "--phase1-model-map", path]
            + ["--model", "gate-model", "--timeout", "9"]
        )
        assert rc == 7
        kwargs = engine_run.await_args.kwargs
        assert kwargs["thread_id"] == THREAD
        assert kwargs["project_name"] == "demo"
        assert kwargs["model"] == "gate-model"
        assert kwargs["timeout"] == 9
        assert kwargs["phase1_model"] == "model-p1"
        assert kwargs["phase1_model_map"] == {1: "model-a"}
        assert kwargs["container_name"] is None


class TestCrossCliResolverAgreement:
    async def _assert_agreement(self, expected_root, monkeypatch):
        spy = MagicMock(return_value=[])
        monkeypatch.setattr(foreman_engine, "discover_milestones", spy)
        await foreman_cli.run_dry_run(THREAD, "demo", MagicMock())
        milestones_dir = spy.call_args.args[0]

        expected_db = expected_root / "data" / "threads.db"
        assert plan_cli._resolve_db_path() == expected_db
        assert (
            foreman_engine._resolve_project_root() / "data" / "threads.db"
            == expected_db
        )
        assert milestones_dir.parents[3] == expected_root
        assert milestones_dir.parents[2] / "threads.db" == expected_db

    def _set_app_root(self, monkeypatch, exists):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: exists)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: exists)

    async def test_framework_root_variable(self, framework_root, monkeypatch):
        await self._assert_agreement(framework_root, monkeypatch)

    async def test_app_root(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._set_app_root(monkeypatch, True)
        await self._assert_agreement(Path("/app"), monkeypatch)

    async def test_working_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._set_app_root(monkeypatch, False)
        await self._assert_agreement(tmp_path, monkeypatch)
