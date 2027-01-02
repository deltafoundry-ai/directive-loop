"""Tests for ``scripts/foreman.py``."""

import ast
import contextlib
import inspect
import io
import json
import logging
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.core.config_loader as config_loader
import app.orchestrator as orchestrator
import app.orchestrator.foreman as foreman_engine
import scripts.foreman as foreman_cli
import scripts.plan as plan_cli

ORCHESTRATOR_DIR = Path(__file__).resolve().parents[1]
FOREMAN_SCRIPT = ORCHESTRATOR_DIR / "scripts" / "foreman.py"
ENGINE_PACKAGE = "app.orchestrator"
THREAD = "abcdef01-2345-4678-9abc-def012345678"
# None of these is in the shipped workflow.yaml.
CFG_MODEL = "cfg-model"
CFG_EFFORT = "max"
CFG_TIMEOUT = 1234


@pytest.fixture(autouse=True)
def isolation(monkeypatch, tmp_path):
    """Point the resolver at ``tmp_path``, fix the defaults and restore logging."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    monkeypatch.setattr(config_loader, "get_default_claude_model", lambda: CFG_MODEL)
    monkeypatch.setattr(config_loader, "get_default_claude_effort", lambda: CFG_EFFORT)
    monkeypatch.setattr(config_loader, "get_foreman_timeout", lambda: CFG_TIMEOUT)

    script_logger = foreman_cli.logger
    loggers = [logging.getLogger(ENGINE_PACKAGE), script_logger]
    saved = [(item, item.level, item.propagate) for item in loggers]
    saved_handlers = script_logger.handlers[:]
    script_logger.handlers.clear()
    yield
    script_logger.handlers[:] = saved_handlers
    for item, level, propagate in saved:
        item.setLevel(level)
        item.propagate = propagate


@contextlib.contextmanager
def bare_root():
    """Give ``basicConfig`` the untouched root that a command-line run has.

    Used inside the test body: pytest's own root handlers come and go per phase.
    """
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    root.handlers = []
    # setLevel, not assignment: it drops the cached isEnabledFor answers.
    root.setLevel(logging.WARNING)
    try:
        yield root
    finally:
        root.handlers = handlers
        root.setLevel(level)


class Records(logging.Handler):
    """Keep every record of the script's logger, which does not propagate."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append((record.levelno, record.getMessage()))


@pytest.fixture
def records():
    handler = Records()
    foreman_cli.logger.addHandler(handler)
    yield handler.records


@pytest.fixture
def engine_run():
    with patch.object(
        foreman_engine, "run_foreman", new_callable=AsyncMock, return_value=0
    ) as mock:
        yield mock


def make_project(root, name="demo", milestones=(), cursor=None):
    project = root / "data" / name
    milestones_dir = project / ".ai" / "milestones"
    milestones_dir.mkdir(parents=True)
    for number in milestones:
        (milestones_dir / f"MILESTONE_{number}.md").write_text("spec\n")
    if cursor is not None:
        (project / ".ai" / "foreman_state.json").write_text(
            json.dumps({"last_processed_milestone": cursor})
        )
    return project


def argv_for(*extra, build="demo"):
    return ["--thread", THREAD, "--build", build, *extra]


def write_map(tmp_path, content):
    path = tmp_path / "map.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def child_environment(root):
    """No ``PYTHONPATH``, so a bare-file run depends on its own path inserts."""
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment["DELTA_FRAMEWORK_ROOT"] = str(root)
    return environment


def test_bootstrap_ordering():
    tree = ast.parse(FOREMAN_SCRIPT.read_text(encoding="utf-8"))
    inserts, loads, app_imports, dotenv_imports = [], [], [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = ast.unparse(node.func)
            if called == "sys.path.insert":
                inserts.append(node.lineno)
            elif called == "load_dotenv":
                loads.append(node.lineno)
        elif isinstance(node, ast.Import):
            if any(alias.name.startswith("app.") for alias in node.names):
                app_imports.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "dotenv":
                dotenv_imports.append(node.lineno)
            elif (node.module or "").startswith("app."):
                app_imports.append(node.lineno)

    assert max(inserts) < min(dotenv_imports) < min(loads) < min(app_imports)


def test_module_bindings():
    tree = ast.parse(FOREMAN_SCRIPT.read_text(encoding="utf-8"))
    from_modules = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }

    assert "app.orchestrator.foreman" not in from_modules
    assert foreman_cli.foreman_engine is foreman_engine
    assert foreman_cli.config_loader is config_loader
    assert foreman_cli.logger.name == foreman_cli.__name__


class TestSetupLogging:
    def test_engine_logger_enabled_for_info_and_warning(self):
        with bare_root():
            foreman_cli.setup_logging()

            engine_logger = logging.getLogger(foreman_engine.__name__)
            assert engine_logger.getEffectiveLevel() == logging.INFO
            assert engine_logger.isEnabledFor(logging.INFO)
            assert engine_logger.isEnabledFor(logging.WARNING)

    def test_engine_package_level_is_info(self):
        with bare_root():
            foreman_cli.setup_logging()

            package = foreman_engine.__name__.rpartition(".")[0]
            assert logging.getLogger(package).level == logging.INFO

    def test_root_is_error_and_third_parties_stay_quiet(self):
        with bare_root() as root:
            foreman_cli.setup_logging()

            assert root.level == logging.ERROR
            assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    def test_root_and_script_handlers_stream_to_stderr(self, monkeypatch):
        stream = io.StringIO()
        monkeypatch.setattr(sys, "stderr", stream)
        with bare_root() as root:
            foreman_cli.setup_logging()

            assert [handler.stream for handler in root.handlers] == [stream]
            assert [handler.stream for handler in foreman_cli.logger.handlers] == [
                stream
            ]

    def test_formatters_are_symmetric(self):
        with bare_root() as root:
            foreman_cli.setup_logging()
            handlers = [*root.handlers, *foreman_cli.logger.handlers]

        assert len(handlers) == 2
        for handler in handlers:
            assert handler.formatter._fmt == foreman_cli._LOG_FORMAT
            assert handler.formatter.datefmt == foreman_cli._LOG_DATEFMT
        assert foreman_cli._LOG_FORMAT == (
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
        )
        assert foreman_cli._LOG_DATEFMT == "%Y-%m-%d %H:%M:%S"

    def test_returns_the_script_logger(self):
        with bare_root():
            returned = foreman_cli.setup_logging()

        assert returned is foreman_cli.logger
        assert returned.level == logging.INFO
        assert returned.propagate is False

    def test_repeated_calls_do_not_stack_handlers(self):
        with bare_root():
            for _ in range(3):
                foreman_cli.setup_logging()

        assert len(foreman_cli.logger.handlers) == 1

    def test_installed_handler_is_preserved(self):
        installed = logging.NullHandler()
        foreman_cli.logger.addHandler(installed)
        with bare_root():
            foreman_cli.setup_logging()

        assert foreman_cli.logger.handlers == [installed]

    def test_live_subprocess_engine_info_reaches_stderr(self, tmp_path):
        code = (
            "import logging, sys\n"
            f"sys.path.insert(0, {str(ORCHESTRATOR_DIR)!r})\n"
            "import scripts.foreman as cli\n"
            "cli.setup_logging()\n"
            "logging.getLogger(cli.foreman_engine.__name__).info('ENGINE-SENTINEL')\n"
            "logging.getLogger('httpx').info('THIRD-PARTY-SENTINEL')\n"
            "cli.logger.info('SCRIPT-SENTINEL')\n"
        )

        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            env=child_environment(tmp_path),
            capture_output=True,
            text=True,
            timeout=10,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        stamp = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"
        engine_line, script_line = result.stderr.splitlines()
        assert re.fullmatch(
            rf"{stamp} - app\.orchestrator\.foreman - INFO - ENGINE-SENTINEL",
            engine_line,
        )
        assert re.fullmatch(
            rf"{stamp} - scripts\.foreman - INFO - SCRIPT-SENTINEL", script_line
        )


class TestParseArguments:
    def test_defaults(self):
        args = foreman_cli.parse_arguments(argv_for())

        assert args.thread == THREAD
        assert args.build == "demo"
        assert args.model == CFG_MODEL
        assert args.timeout == CFG_TIMEOUT
        assert args.effort == CFG_EFFORT
        assert args.container is None
        assert args.phase1_model is None
        assert args.phase1_model_map is None
        assert args.phase1_effort is None
        assert args.dry_run is False

    def test_reads_sys_argv_by_default(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["foreman.py", *argv_for("--dry-run")])

        assert foreman_cli.parse_arguments().dry_run is True

    @pytest.mark.parametrize(
        "argv", [["--build", "demo"], ["--thread", THREAD], []]
    )
    def test_required_flags(self, argv):
        with pytest.raises(SystemExit) as raised:
            foreman_cli.parse_arguments(argv)

        assert raised.value.code == 2

    def test_thread_id_alias(self):
        args = foreman_cli.parse_arguments(["--thread-id", THREAD, "--build", "demo"])

        assert args.thread == THREAD

    @pytest.mark.parametrize("flag", ["--effort", "--phase1-effort"])
    def test_unknown_effort_is_refused(self, flag):
        with pytest.raises(SystemExit):
            foreman_cli.parse_arguments(argv_for(flag, "extreme"))

    @pytest.mark.parametrize("level", config_loader.CLAUDE_EFFORT_LEVELS)
    def test_every_effort_level_is_accepted(self, level):
        args = foreman_cli.parse_arguments(
            argv_for("--effort", level, "--phase1-effort", level)
        )

        assert (args.effort, args.phase1_effort) == (level, level)

    def test_xhigh_is_a_level(self):
        assert "xhigh" in config_loader.CLAUDE_EFFORT_LEVELS
        assert foreman_cli.parse_arguments(argv_for("--effort", "xhigh")).effort == (
            "xhigh"
        )

    def test_efforts_are_separate(self):
        args = foreman_cli.parse_arguments(
            argv_for("--effort", "high", "--phase1-effort", "low")
        )

        assert (args.effort, args.phase1_effort) == ("high", "low")

    def test_no_short_model_alias(self):
        with pytest.raises(SystemExit):
            foreman_cli.parse_arguments(argv_for("-m", "x"))

    @pytest.mark.parametrize(
        "legacy", [["--project", "demo"], ["--project=demo"]]
    )
    async def test_project_is_refused_before_other_checks(
        self, legacy, engine_run, capsys
    ):
        with pytest.raises(SystemExit) as raised:
            await foreman_cli.main(["--thread", "notauuid", *legacy])

        assert raised.value.code == 2
        assert capsys.readouterr().err.rstrip("\n").endswith(
            "did you mean --build demo?"
        )
        engine_run.assert_not_awaited()

    def test_help_lists_build(self, capsys):
        with pytest.raises(SystemExit):
            foreman_cli.parse_arguments(["--help"])

        assert re.search(
            r"^  (?:-\w, )?--build(?![\w-])", capsys.readouterr().out, re.MULTILINE
        )


class TestValidateThreadId:
    def test_uuid_is_accepted(self):
        foreman_cli.validate_thread_id(THREAD)

    def test_other_text_is_refused(self):
        with pytest.raises(ValueError):
            foreman_cli.validate_thread_id("notauuid")


class TestPhase1ModelMap:
    def test_none(self):
        assert foreman_cli.load_phase1_model_map(None) is None

    def test_keys_are_coerced(self, tmp_path):
        path = write_map(
            tmp_path,
            {"_comment": ["not", "a", "string"], "1": "a", "12": "b", "default": "c"},
        )

        assert foreman_cli.load_phase1_model_map(str(path)) == {
            1: "a",
            12: "b",
            "default": "c",
        }

    @pytest.mark.parametrize(
        "content, key",
        [
            ({"fast": "a"}, "fast"),
            ({"1.5": "a"}, "1.5"),
            ({"7": 3}, "7"),
            ({"default": None}, "default"),
        ],
    )
    def test_bad_entry_names_key_and_path(self, tmp_path, content, key):
        path = write_map(tmp_path, content)

        with pytest.raises(ValueError) as raised:
            foreman_cli.load_phase1_model_map(str(path))

        assert str(path) in str(raised.value)
        assert repr(key) in str(raised.value)

    @pytest.mark.parametrize("content", ["[1, 2]", '"text"', "{not json"])
    def test_bad_document_names_path(self, tmp_path, content):
        path = write_map(tmp_path, content)

        with pytest.raises(ValueError) as raised:
            foreman_cli.load_phase1_model_map(str(path))

        assert str(path) in str(raised.value)

    def test_missing_file_names_path(self, tmp_path):
        path = tmp_path / "absent.json"

        with pytest.raises(ValueError) as raised:
            foreman_cli.load_phase1_model_map(str(path))

        assert str(path) in str(raised.value)

    def test_directory_names_path(self, tmp_path):
        with pytest.raises(ValueError) as raised:
            foreman_cli.load_phase1_model_map(str(tmp_path))

        assert str(tmp_path) in str(raised.value)

    def test_non_utf8_file_names_path(self, tmp_path):
        path = tmp_path / "map.json"
        path.write_bytes(b"\xff\xfe{}")

        with pytest.raises(ValueError) as raised:
            foreman_cli.load_phase1_model_map(str(path))

        assert str(path) in str(raised.value)


class TestBuildName:
    def test_pattern_is_the_plan_pattern(self):
        assert (
            foreman_cli._PROJECT_NAME_RE.pattern
            == plan_cli._PROJECT_NAME_RE.pattern
            == r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
        )

    @pytest.mark.parametrize("name", ["demo", "dummy-plan-target", "a.b_c-1", "name"])
    def test_safe_names_match(self, name):
        assert foreman_cli._PROJECT_NAME_RE.match(name)

    @pytest.mark.parametrize(
        "name",
        [
            "..",
            ".",
            "...",
            ".hidden",
            "a..b",
            "name\n",
            "data/foo",
            "a\\b",
            "a b",
            "a\tb",
            "a:b",
            "a;b",
            "caf\N{LATIN SMALL LETTER E WITH ACUTE}",
            "",
        ],
    )
    def test_unsafe_names_do_not_match(self, name):
        assert not foreman_cli._PROJECT_NAME_RE.match(name)

    async def test_directory_check_precedes_the_regex(
        self, tmp_path, engine_run, records
    ):
        (tmp_path / "data").mkdir()

        for name in ("absent", "a..b"):
            records.clear()
            assert await foreman_cli.main(argv_for(build=name)) == 1
            assert records == [
                (
                    logging.ERROR,
                    f"Project directory not found: {tmp_path / 'data' / name}",
                )
            ]
        with pytest.raises(ValueError, match="Invalid project name"):
            await foreman_cli.main(argv_for(build=".."))

        engine_run.assert_not_awaited()

    async def test_invalid_thread_is_refused_by_main(self, tmp_path, engine_run):
        make_project(tmp_path)

        with pytest.raises(ValueError):
            await foreman_cli.main(["--thread", "notauuid", "--build", "demo"])

        engine_run.assert_not_awaited()

    def test_script_exits_with_the_return_value_of_main(
        self, monkeypatch, engine_run
    ):
        monkeypatch.setattr(
            sys, "argv", [str(FOREMAN_SCRIPT), *argv_for(build="absent")]
        )
        monkeypatch.setattr(sys, "path", list(sys.path))
        script_logger = logging.getLogger("__main__")
        handlers, level = script_logger.handlers[:], script_logger.level
        propagate = script_logger.propagate
        try:
            with pytest.raises(SystemExit) as raised:
                runpy.run_path(str(FOREMAN_SCRIPT), run_name="__main__")
        finally:
            script_logger.handlers[:] = handlers
            script_logger.setLevel(level)
            script_logger.propagate = propagate

        assert raised.value.code == 1
        engine_run.assert_not_awaited()


@pytest.mark.parametrize("name", ["main", "run_dry_run", "run_execution"])
def test_is_a_coroutine_function(name):
    assert inspect.iscoroutinefunction(getattr(foreman_cli, name))


class TestDryRun:
    async def test_main_prints_the_plan(self, tmp_path, engine_run, capsys):
        make_project(tmp_path, milestones=(1,))

        assert await foreman_cli.main(argv_for("--dry-run")) == 0

        assert capsys.readouterr().out == (
            "Execution plan for project 'demo':\n  1. MILESTONE_1.md\n"
        )
        engine_run.assert_not_awaited()

    async def test_logs_the_target(self, tmp_path):
        project = make_project(tmp_path)
        logger = MagicMock()

        assert await foreman_cli.run_dry_run(THREAD, "demo", logger) == 0

        logger.info.assert_called_once_with(
            f"Dry run for thread {THREAD} against {project}"
        )

    async def test_lines_carry_milestone_numbers(self, tmp_path, capsys):
        make_project(tmp_path, milestones=(2, 10, 1))

        await foreman_cli.run_dry_run(THREAD, "demo", MagicMock())

        assert capsys.readouterr().out.splitlines()[1:] == [
            "  1. MILESTONE_1.md",
            "  2. MILESTONE_2.md",
            "  10. MILESTONE_10.md",
        ]

    async def test_cursor_filters_the_plan(self, tmp_path, capsys):
        make_project(tmp_path, milestones=(1, 2, 3), cursor=1)

        await foreman_cli.run_dry_run(THREAD, "demo", MagicMock())

        assert capsys.readouterr().out == (
            "Execution plan for project 'demo':\n"
            "  2. MILESTONE_2.md\n"
            "  3. MILESTONE_3.md\n"
        )

    async def test_discovery_call(self, tmp_path):
        project = make_project(tmp_path)

        with patch.object(
            foreman_engine, "discover_milestones", return_value=[]
        ) as spy:
            await foreman_cli.run_dry_run(THREAD, "demo", MagicMock())

        spy.assert_called_once_with(
            project / ".ai" / "milestones", project_path=project
        )


def run_execution_source_without_docstrings():
    tree = ast.parse(inspect.getsource(foreman_cli.run_execution))
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ) and ast.get_docstring(node):
            node.body = node.body[1:]
    return ast.unparse(tree)


class TestExecution:
    async def test_missing_container_is_forwarded_as_none(self, engine_run):
        await foreman_cli.run_execution(
            THREAD, "demo", None, "m", 5, None, None, MagicMock()
        )

        assert engine_run.await_args.kwargs["container_name"] is None
        assert "delta-1" not in run_execution_source_without_docstrings()

    def test_signature(self):
        parameters = inspect.signature(foreman_cli.run_execution).parameters.values()

        assert [(p.name, p.kind.name) for p in parameters] == [
            *(
                (name, "POSITIONAL_OR_KEYWORD")
                for name in (
                    "thread_id",
                    "project_name",
                    "container_name",
                    "model",
                    "timeout",
                    "phase1_model",
                    "phase1_model_map",
                    "logger",
                )
            ),
            ("effort", "KEYWORD_ONLY"),
            ("phase1_effort", "KEYWORD_ONLY"),
        ]

    async def test_cli_to_engine_kwargs_are_a_subset(self):
        engine_parameters = set(
            inspect.signature(foreman_engine.run_foreman).parameters
        )
        with patch.object(
            foreman_engine, "run_foreman", new_callable=AsyncMock, return_value=0
        ) as engine_run:
            await foreman_cli.run_execution(
                THREAD,
                "demo",
                "box",
                "m",
                5,
                "p1",
                {1: "a"},
                MagicMock(),
                effort="high",
                phase1_effort="low",
            )

        assert engine_run.await_args.args == ()
        forwarded = set(engine_run.await_args.kwargs)
        assert forwarded <= engine_parameters
        assert "logger" not in forwarded
        assert {
            "model",
            "timeout",
            "phase1_model",
            "phase1_model_map",
            "effort",
            "phase1_effort",
        } <= forwarded

    async def test_start_and_finish_lines(self, engine_run):
        logger = MagicMock()
        logged_before_the_call = []

        async def run(**kwargs):
            logged_before_the_call.extend(logger.info.call_args_list)
            return 2

        engine_run.side_effect = run

        exit_code = await foreman_cli.run_execution(
            THREAD, "demo", None, "m", 5, None, None, logger, phase1_effort="low"
        )

        assert exit_code == 2
        start = (
            f"Starting foreman for project 'demo' (thread={THREAD}, container=None, "
            "model=m, effort=default, phase1_effort=low, timeout=5s)"
        )
        assert [c.args for c in logged_before_the_call] == [(start,)]
        assert [c.args for c in logger.info.call_args_list] == [
            (start,),
            ("Foreman finished with exit code 2",),
        ]

    async def test_main_forwards_the_container(self, tmp_path, engine_run):
        make_project(tmp_path)

        await foreman_cli.main(argv_for("--container", "box"))

        assert engine_run.await_args.kwargs["container_name"] == "box"

    async def test_main_forwards_the_efforts(self, tmp_path, engine_run):
        make_project(tmp_path)

        await foreman_cli.main(
            argv_for("--effort", "high", "--phase1-effort", "medium")
        )

        assert engine_run.await_args.kwargs["effort"] == "high"
        assert engine_run.await_args.kwargs["phase1_effort"] == "medium"

    async def test_main_forwards_by_value(self, tmp_path, engine_run):
        make_project(tmp_path)
        model_map = write_map(tmp_path, {"1": "model-a", "_note": 1})
        engine_run.return_value = 7

        exit_code = await foreman_cli.main(
            argv_for(
                "--phase1-model",
                "model-p1",
                "--phase1-model-map",
                str(model_map),
                "--model",
                "gate-model",
                "--timeout",
                "9",
            )
        )

        assert exit_code == 7
        engine_run.assert_awaited_once_with(
            thread_id=THREAD,
            project_name="demo",
            container_name=None,
            model="gate-model",
            timeout=9,
            phase1_model="model-p1",
            phase1_model_map={1: "model-a"},
            effort=CFG_EFFORT,
            phase1_effort=None,
        )

    async def test_bad_map_stops_before_the_engine(self, tmp_path, engine_run):
        make_project(tmp_path)

        with pytest.raises(ValueError):
            await foreman_cli.main(
                argv_for("--phase1-model-map", str(tmp_path / "absent.json"))
            )

        engine_run.assert_not_awaited()


class TestScriptRun:
    def run_script(self, root, *argv):
        return subprocess.run(
            [sys.executable, str(FOREMAN_SCRIPT), *argv],
            cwd=root,
            env=child_environment(root),
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_dry_run_of_an_existing_build(self, tmp_path):
        make_project(tmp_path, milestones=(1, 2), cursor=1)

        result = self.run_script(tmp_path, *argv_for("--dry-run"))

        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "Execution plan for project 'demo':\n  2. MILESTONE_2.md\n"
        )

    def test_absent_build(self, tmp_path):
        result = self.run_script(tmp_path, *argv_for("--dry-run", build="absent"))

        assert result.returncode == 1
        assert "Traceback" not in result.stderr
        assert result.stderr.endswith(
            f" - __main__ - ERROR - Project directory not found: "
            f"{tmp_path / 'data' / 'absent'}\n"
        )


class TestCrossCliResolverAgreement:
    async def resolved_by_the_cli(self):
        with patch.object(
            foreman_engine, "discover_milestones", return_value=[]
        ) as spy:
            await foreman_cli.run_dry_run(THREAD, "demo", MagicMock())
        milestones_dir = spy.call_args.args[0]
        return milestones_dir.parents[3], milestones_dir.parents[2] / "threads.db"

    async def assert_agreement(self, root):
        cli_root, cli_db = await self.resolved_by_the_cli()
        expected = root / "data" / "threads.db"

        assert cli_root == root
        assert plan_cli._resolve_db_path() == expected
        assert foreman_engine._resolve_project_root() / "data" / "threads.db" == (
            expected
        )
        assert cli_db == expected

    async def test_framework_root_set(self, tmp_path):
        await self.assert_agreement(tmp_path)

    async def test_app_root(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: True)
        monkeypatch.chdir(tmp_path)

        await self.assert_agreement(Path("/app"))

    async def test_cwd_fallback(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)

        await self.assert_agreement(tmp_path)


def test_engine_is_library_only():
    tree = ast.parse(Path(foreman_engine.__file__).read_text(encoding="utf-8"))

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            assert "__main__" not in ast.unparse(node)
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert not defined & {"main", "parse_arguments"}


@pytest.mark.parametrize(
    "name, module",
    [
        ("run_foreman", "app.orchestrator.foreman"),
        ("discover_milestones", "app.orchestrator.foreman"),
        ("log_event", "app.orchestrator.observability"),
        ("MILESTONE_START", "app.orchestrator.observability"),
        ("MILESTONE_END", "app.orchestrator.observability"),
    ],
)
def test_facade_export(name, module):
    assert orchestrator._LAZY_IMPORTS[name] == module
    assert getattr(orchestrator, name) is getattr(sys.modules[module], name)


def test_earlier_facade_exports_remain():
    assert {"init_project", "start_target_runtime", "BootstrapError"} <= set(
        orchestrator._LAZY_IMPORTS
    )


def test_core_tool_exports():
    from app.core import execute_command_in_container, invoke_claude_cli

    assert callable(execute_command_in_container)
    assert callable(invoke_claude_cli)
