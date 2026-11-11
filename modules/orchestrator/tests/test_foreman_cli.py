"""Tests for the Foreman CLI (``modules/orchestrator/scripts/foreman.py``)."""

import ast
import importlib
import importlib.util
import inspect
import logging
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.core.config_loader as config_loader
import app.orchestrator as orchestrator_pkg
import app.orchestrator.foreman as foreman_engine

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
CLI_PATH = ORCHESTRATOR_MODULE_DIR / "scripts" / "foreman.py"
PLAN_PATH = ORCHESTRATOR_MODULE_DIR / "scripts" / "plan.py"
ENGINE_PATH = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "foreman.py"

LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
PROJECT_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
THREAD = "12345678-1234-5678-1234-567812345678"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cli = _load("foreman_cli_under_test", CLI_PATH)
plan_cli = _load("plan_cli_for_foreman_tests", PLAN_PATH)


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    """Point the engine and the CLI at ``tmp_path`` as the framework root."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def project(framework_root):
    path = framework_root / "data" / "demo"
    (path / ".ai" / "milestones").mkdir(parents=True)
    return path


@pytest.fixture
def clean_logging():
    """Give ``setup_logging`` a pristine logging tree, then restore the real one."""
    root = logging.getLogger()
    engine_pkg = logging.getLogger(foreman_engine.__name__.rpartition(".")[0])
    saved = (
        root.level,
        engine_pkg.level,
        cli.logger.handlers[:],
        cli.logger.level,
        cli.logger.propagate,
    )
    cli.logger.handlers[:] = []
    try:
        yield
    finally:
        root.setLevel(saved[0])
        engine_pkg.setLevel(saved[1])
        cli.logger.handlers[:] = saved[2]
        cli.logger.setLevel(saved[3])
        cli.logger.propagate = saved[4]


@pytest.fixture
def fresh_setup():
    """Run ``setup_logging`` against a root with no handlers (pytest adds its own per phase).

    ``logging.basicConfig`` is a no-op on a root that already has handlers, so the production
    root configuration is only observable once pytest's capture handlers are set aside.
    """
    root = logging.getLogger()
    held = root.handlers[:]

    def run() -> logging.Logger:
        root.handlers[:] = []
        return cli.setup_logging()

    try:
        yield run
    finally:
        root.handlers[:] = held


@pytest.fixture
def run_foreman():
    with patch.object(foreman_engine, "run_foreman", autospec=True, return_value=0) as mock:
        yield mock


def _write_milestones(project: Path, numbers):
    for n in numbers:
        (project / ".ai" / "milestones" / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")


def source_without_docstrings(func) -> str:
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


# --------------------------------------------------------------------------- parse surface


class TestParseSurface:
    def test_defaults_by_value(self):
        args = cli.parse_arguments(["--thread", THREAD, "--project", "demo"])
        assert args.thread == THREAD
        assert args.project == "demo"
        assert args.model == config_loader.get_default_claude_model()
        assert args.timeout == config_loader.get_foreman_timeout()
        assert args.effort == config_loader.get_default_claude_effort()
        assert args.container is None
        assert args.phase1_model is None
        assert args.phase1_model_map is None
        assert args.phase1_effort is None
        assert args.dry_run is False

    @pytest.mark.parametrize("flag", ["--thread", "--thread-id"])
    def test_thread_alias_both_parse_to_thread(self, flag):
        args = cli.parse_arguments([flag, THREAD, "--project", "demo"])
        assert args.thread == THREAD
        assert not hasattr(args, "thread_id")

    @pytest.mark.parametrize(
        "argv",
        [
            ["--project", "demo"],
            ["--thread", THREAD],
            [],
        ],
    )
    def test_missing_required_flag_exits_2(self, argv):
        with pytest.raises(SystemExit) as exc:
            cli.parse_arguments(argv)
        assert exc.value.code == 2

    @pytest.mark.parametrize("flag", ["--effort", "--phase1-effort"])
    def test_unknown_effort_rejected(self, flag):
        with pytest.raises(SystemExit):
            cli.parse_arguments(["--thread", THREAD, "--project", "demo", flag, "extreme"])

    def test_valid_efforts_accepted(self):
        args = cli.parse_arguments(
            ["--thread", THREAD, "--project", "demo", "--effort", "high", "--phase1-effort", "low"]
        )
        assert (args.effort, args.phase1_effort) == ("high", "low")

    def test_no_short_model_alias(self):
        with pytest.raises(SystemExit):
            cli.parse_arguments(["--thread", THREAD, "--project", "demo", "-m", "model-name"])

    def test_validate_thread_id(self):
        cli.validate_thread_id(THREAD)
        with pytest.raises(ValueError, match="Invalid thread UUID: nope"):
            cli.validate_thread_id("nope")


# --------------------------------------------------------------------------- model map


class TestPhase1ModelMap:
    def _write(self, tmp_path, content, mode="w"):
        path = tmp_path / "map.json"
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def test_none_returns_none(self):
        assert cli.load_phase1_model_map(None) is None

    def test_valid_map_normalised(self, tmp_path):
        path = self._write(
            tmp_path,
            '{"1": "model-a", "12": "model-b", "default": "model-d", "_comment": 5, "_note": "x"}',
        )
        assert cli.load_phase1_model_map(str(path)) == {
            1: "model-a",
            12: "model-b",
            "default": "model-d",
        }

    def test_directory_rejected(self, tmp_path):
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(tmp_path))
        assert str(tmp_path) in str(exc.value)

    def test_missing_file_rejected(self, tmp_path):
        missing = tmp_path / "nope.json"
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(missing))
        assert str(missing) in str(exc.value)

    def test_non_utf8_rejected(self, tmp_path):
        path = self._write(tmp_path, b"\xff\xfe{}")
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(path))
        assert str(path) in str(exc.value)

    def test_malformed_json_rejected(self, tmp_path):
        path = self._write(tmp_path, "{not json")
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(path))
        assert str(path) in str(exc.value)

    @pytest.mark.parametrize("content", ['["a"]', '"str"', "3", "null"])
    def test_non_object_rejected(self, tmp_path, content):
        path = self._write(tmp_path, content)
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(path))
        assert str(path) in str(exc.value)

    def test_non_string_value_rejected(self, tmp_path):
        path = self._write(tmp_path, '{"1": 5}')
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(path))
        assert "'1'" in str(exc.value) and str(path) in str(exc.value)

    def test_bad_key_rejected(self, tmp_path):
        path = self._write(tmp_path, '{"foo": "bar"}')
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(path))
        assert "'foo'" in str(exc.value) and str(path) in str(exc.value)

    def test_comment_key_skipped_before_value_validation(self, tmp_path):
        path = self._write(tmp_path, '{"_note": 1, "1": "model-a"}')
        assert cli.load_phase1_model_map(str(path)) == {1: "model-a"}


# --------------------------------------------------------------------------- logging


@pytest.mark.usefixtures("clean_logging")
class TestLogging:
    def test_setup_logging_returns_module_logger(self):
        result = cli.setup_logging()
        assert result is cli.logger
        assert result.level == logging.INFO
        assert result.propagate is False

    def test_engine_logger_enabled_for_info_and_warning(self):
        cli.setup_logging()
        assert foreman_engine.logger.isEnabledFor(logging.INFO)
        assert foreman_engine.logger.isEnabledFor(logging.WARNING)
        assert foreman_engine.logger.getEffectiveLevel() == logging.INFO

    def test_engine_package_level_is_info(self):
        cli.setup_logging()
        package = foreman_engine.__name__.rpartition(".")[0]
        assert package == "app.orchestrator"
        assert logging.getLogger(package).level == logging.INFO

    def test_root_stays_at_error_and_third_party_quiet(self, fresh_setup):
        fresh_setup()
        assert logging.getLogger().level == logging.ERROR
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    def test_root_and_script_handlers_stream_to_stderr(self, fresh_setup):
        fresh_setup()
        root_handlers = logging.getLogger().handlers
        assert len(root_handlers) == 1
        assert root_handlers[0].stream is sys.stderr
        assert len(cli.logger.handlers) == 1
        assert cli.logger.handlers[0].stream is sys.stderr

    def test_formatters_are_symmetric(self, fresh_setup):
        fresh_setup()
        assert logging.getLogger().handlers[0].formatter._fmt == cli._LOG_FORMAT == LOG_FORMAT
        assert cli.logger.handlers[0].formatter._fmt == LOG_FORMAT
        assert cli.logger.handlers[0].formatter.datefmt == cli._LOG_DATEFMT
        assert logging.getLogger().handlers[0].formatter.datefmt == cli._LOG_DATEFMT

    def test_repeated_calls_do_not_stack_handlers(self):
        for _ in range(3):
            cli.setup_logging()
        assert len(cli.logger.handlers) == 1

    def test_existing_handler_is_not_cleared(self):
        sentinel = logging.NullHandler()
        cli.logger.addHandler(sentinel)
        cli.setup_logging()
        assert cli.logger.handlers == [sentinel]

    def test_live_subprocess_engine_info_reaches_stderr(self, tmp_path):
        code = textwrap.dedent(
            f"""
            import importlib.util, logging
            spec = importlib.util.spec_from_file_location("cli_live", {str(CLI_PATH)!r})
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.setup_logging()
            logging.getLogger("app.orchestrator.foreman").info("ENGINE-SENTINEL")
            logging.getLogger("httpx").info("THIRD-PARTY-SENTINEL")
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert "ENGINE-SENTINEL" in result.stderr
        assert "THIRD-PARTY-SENTINEL" not in result.stderr
        assert "THIRD-PARTY-SENTINEL" not in result.stdout
        assert result.stdout == ""


# --------------------------------------------------------------------------- validation order


@pytest.mark.usefixtures("clean_logging")
class TestTargetAndNameValidation:
    def _argv(self, project_name):
        return ["--thread", THREAD, "--project", project_name]

    async def test_absent_project_exits_1(self, capsys, run_foreman):
        code = await cli.main(self._argv("absent"))
        assert code == 1
        assert "Project directory not found" in capsys.readouterr().err
        run_foreman.assert_not_called()

    async def test_dotdot_existing_directory_raises(self, framework_root, run_foreman):
        (framework_root / "data").mkdir()
        with pytest.raises(ValueError, match=r"Invalid project name: \.\."):
            await cli.main(self._argv(".."))
        run_foreman.assert_not_called()

    async def test_invalid_name_absent_dir_fails_existence_first(self, capsys, run_foreman):
        code = await cli.main(self._argv("a..b"))
        assert code == 1
        assert "Project directory not found" in capsys.readouterr().err
        run_foreman.assert_not_called()

    @pytest.mark.parametrize(
        "name",
        ["..", ".", "...", ".hidden", "a..b", "/", "\\", "foo bar", "foo:bar", "demo\n"],
    )
    async def test_disallowed_names_raise(self, name, run_foreman):
        with patch.object(Path, "is_dir", return_value=True):
            with pytest.raises(ValueError, match="Invalid project name"):
                await cli.main(self._argv(name))
        run_foreman.assert_not_called()

    async def test_allowed_name_passes_regex(self, project, run_foreman):
        assert await cli.main(self._argv("demo")) == 0

    def test_pattern_byte_identical_to_plan_and_canonical(self):
        assert cli._PROJECT_NAME_RE.pattern == plan_cli._PROJECT_NAME_RE.pattern == PROJECT_PATTERN

    def test_trailing_newline_distinguishes_backslash_z(self):
        assert cli._PROJECT_NAME_RE.match("demo")
        assert cli._PROJECT_NAME_RE.match("demo\n") is None


# --------------------------------------------------------------------------- dry run


@pytest.mark.usefixtures("clean_logging")
class TestDryRun:
    async def test_logs_dry_run_line_at_info(self, project, caplog):
        logger = logging.getLogger("dry_run_probe")
        with caplog.at_level(logging.INFO, logger="dry_run_probe"):
            await cli.run_dry_run(THREAD, "demo", logger)
        records = [r for r in caplog.records if r.name == "dry_run_probe"]
        assert [(r.levelno, r.getMessage()) for r in records] == [
            (logging.INFO, f"Dry run for thread {THREAD} against {project}")
        ]

    async def test_prints_milestone_numbers_not_positions(self, project, capsys):
        _write_milestones(project, [2, 10, 1])
        code = await cli.run_dry_run(THREAD, "demo", logging.getLogger("probe"))
        assert code == 0
        assert capsys.readouterr().out == (
            "Execution plan for project 'demo':\n"
            "  1. MILESTONE_1.md\n"
            "  2. MILESTONE_2.md\n"
            "  10. MILESTONE_10.md\n"
        )

    async def test_discover_milestones_call_shape(self, project):
        with patch.object(foreman_engine, "discover_milestones", return_value=[]) as spy:
            await cli.run_dry_run(THREAD, "demo", logging.getLogger("probe"))
        spy.assert_called_once()
        args, kwargs = spy.call_args
        assert args == (project / ".ai" / "milestones",)
        assert kwargs == {"project_path": project}

    async def test_cursor_filters_dry_run(self, project, capsys):
        _write_milestones(project, [1, 2, 3])
        foreman_engine._write_state(project, {"last_processed_milestone": 1})
        await cli.run_dry_run(THREAD, "demo", logging.getLogger("probe"))
        out = capsys.readouterr().out
        assert out == (
            "Execution plan for project 'demo':\n  2. MILESTONE_2.md\n  3. MILESTONE_3.md\n"
        )

    async def test_main_dry_run_returns_0_without_run_foreman(self, project, capsys, run_foreman):
        _write_milestones(project, [1])
        code = await cli.main(["--thread", THREAD, "--project", "demo", "--dry-run"])
        assert code == 0
        assert "Execution plan for project 'demo':" in capsys.readouterr().out
        run_foreman.assert_not_called()


# --------------------------------------------------------------------------- execution


@pytest.mark.usefixtures("clean_logging")
class TestExecutionForwarding:
    def _argv(self, *extra):
        return ["--thread", THREAD, "--project", "demo", *extra]

    async def test_container_none_is_forwarded_verbatim(self, run_foreman):
        await cli.run_execution(
            THREAD, "demo", None, "m", 5, None, None, logging.getLogger("probe")
        )
        assert run_foreman.await_args.kwargs["container_name"] is None
        assert "delta-1" not in source_without_docstrings(cli.run_execution)

    async def test_main_without_container_forwards_none(self, project, run_foreman):
        await cli.main(self._argv())
        assert run_foreman.await_args.kwargs["container_name"] is None

    async def test_container_box_forwarded(self, project, run_foreman):
        await cli.main(self._argv("--container", "box"))
        assert run_foreman.await_args.kwargs["container_name"] == "box"

    async def test_effort_flags_forwarded(self, project, run_foreman):
        await cli.main(self._argv("--effort", "high", "--phase1-effort", "medium"))
        kwargs = run_foreman.await_args.kwargs
        assert kwargs["effort"] == "high"
        assert kwargs["phase1_effort"] == "medium"

    async def test_phase1_model_and_map_forwarded(self, project, tmp_path, run_foreman):
        map_file = tmp_path / "map.json"
        map_file.write_text('{"1": "model-a", "_note": 1}', encoding="utf-8")
        await cli.main(
            self._argv("--phase1-model", "model-p1", "--phase1-model-map", str(map_file))
        )
        kwargs = run_foreman.await_args.kwargs
        assert kwargs["phase1_model"] == "model-p1"
        assert kwargs["phase1_model_map"] == {1: "model-a"}

    async def test_timeout_model_project_forwarded(self, project, run_foreman):
        await cli.main(self._argv("--timeout", "99", "--model", "custom-model"))
        kwargs = run_foreman.await_args.kwargs
        assert kwargs["timeout"] == 99
        assert kwargs["model"] == "custom-model"
        assert kwargs["project_name"] == "demo"
        assert kwargs["thread_id"] == THREAD

    async def test_gate_scenario_returns_exit_code(self, project, tmp_path, run_foreman):
        run_foreman.return_value = 7
        map_file = tmp_path / "map.json"
        map_file.write_text('{"1": "model-a", "_note": 1}', encoding="utf-8")
        code = await cli.main(
            self._argv(
                "--phase1-model", "model-p1",
                "--phase1-model-map", str(map_file),
                "--model", "gate-model",
                "--timeout", "9",
            )
        )
        assert code == 7
        kwargs = run_foreman.await_args.kwargs
        assert kwargs["project_name"] == "demo"
        assert kwargs["model"] == "gate-model"
        assert kwargs["timeout"] == 9
        assert kwargs["phase1_model"] == "model-p1"
        assert kwargs["phase1_model_map"] == {1: "model-a"}
        assert kwargs["container_name"] is None

    async def test_logs_start_and_finish_lines(self, run_foreman, caplog):
        run_foreman.return_value = 2
        logger = logging.getLogger("exec_probe")
        with caplog.at_level(logging.INFO, logger="exec_probe"):
            code = await cli.run_execution(
                THREAD, "demo", "box", "m", 5, None, None, logger, effort="high"
            )
        assert code == 2
        messages = [r.getMessage() for r in caplog.records if r.name == "exec_probe"]
        assert messages == [
            f"Starting foreman for project 'demo' (thread={THREAD}, container=box, model=m, "
            "effort=high, phase1_effort=default, timeout=5s)",
            "Foreman finished with exit code 2",
        ]
        assert all(r.levelno == logging.INFO for r in caplog.records if r.name == "exec_probe")

    async def test_main_returns_run_foreman_exit_code(self, project, run_foreman):
        run_foreman.return_value = 3
        assert await cli.main(self._argv()) == 3


class TestKwargSubsetGuard:
    async def test_forwarded_kwargs_subset_of_engine_parameters(self, run_foreman):
        await cli.run_execution(
            THREAD, "demo", None, "m", 5, "p", {1: "a"}, logging.getLogger("probe"),
            effort="low", phase1_effort="high",
        )
        forwarded = set(run_foreman.await_args.kwargs)
        engine_parameters = set(inspect.signature(foreman_engine.run_foreman).parameters)
        assert not run_foreman.await_args.args
        assert forwarded <= engine_parameters
        assert "logger" not in forwarded
        assert {"model", "timeout", "phase1_model", "phase1_model_map", "effort",
                "phase1_effort"} <= forwarded


# --------------------------------------------------------------------------- B-5


class TestCrossCliResolverAgreement:
    async def _cli_root(self):
        """Root the CLI dry run resolves: read back from the ``milestones_dir`` it enumerates."""
        with patch.object(foreman_engine, "discover_milestones", return_value=[]) as spy:
            await cli.run_dry_run(THREAD, "demo", logging.getLogger("probe"))
        milestones_dir = spy.call_args.args[0]
        return milestones_dir.parents[3], milestones_dir.parents[2] / "threads.db"

    async def _assert_agree(self):
        plan_db = plan_cli._resolve_db_path()
        engine_root = foreman_engine._resolve_project_root()
        cli_root, cli_db = await self._cli_root()
        assert plan_db.is_absolute()
        assert plan_db == engine_root / "data" / "threads.db" == cli_db
        assert cli_root == engine_root

    async def test_env_root(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        await self._assert_agree()
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"

    async def test_app_root(self, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: True)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        await self._assert_agree()
        assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")

    async def test_cwd_fallback(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: False)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        await self._assert_agree()
        assert plan_cli._resolve_db_path() == Path.cwd() / "data" / "threads.db"


# --------------------------------------------------------------------------- structure


class TestStructure:
    def test_engine_is_library_only(self):
        tree = ast.parse(ENGINE_PATH.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                names = [n.id for n in ast.walk(node) if isinstance(n, ast.Name)]
                assert "__name__" not in names
        top_level = {
            n.name
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "main" not in top_level
        assert "parse_arguments" not in top_level

    @pytest.mark.parametrize("name", ["main", "run_dry_run", "run_execution"])
    def test_coroutine_functions(self, name):
        assert inspect.iscoroutinefunction(getattr(cli, name))

    def test_cli_binds_engine_as_module_alias(self):
        tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "app.orchestrator.foreman"
        assert cli.foreman_engine is foreman_engine

    def test_two_path_bootstrap_precedes_app_imports(self):
        source = CLI_PATH.read_text(encoding="utf-8")
        assert source.index('"core" / "src"') < source.index("load_dotenv()")
        assert source.index("load_dotenv()") < source.index("import app.")


class TestFacadeExports:
    @pytest.mark.parametrize(
        "name", ["run_foreman", "discover_milestones", "log_event", "MILESTONE_START",
                 "MILESTONE_END"]
    )
    def test_exports_registered_and_resolve(self, name):
        assert name in orchestrator_pkg._LAZY_IMPORTS
        assert hasattr(orchestrator_pkg, name)
        assert orchestrator_pkg._LAZY_IMPORTS[name].startswith("app.orchestrator.")

    def test_engine_export_paths(self):
        lazy = orchestrator_pkg._LAZY_IMPORTS
        assert lazy["run_foreman"] == lazy["discover_milestones"] == "app.orchestrator.foreman"
        for name in ("log_event", "MILESTONE_START", "MILESTONE_END"):
            assert lazy[name] == "app.orchestrator.observability"

    @pytest.mark.parametrize(
        "name",
        ["init_project", "start_target_runtime", "BootstrapError", "BlueprintValidationError"],
    )
    def test_earlier_exports_remain(self, name):
        assert name in orchestrator_pkg._LAZY_IMPORTS
        assert hasattr(orchestrator_pkg, name)
