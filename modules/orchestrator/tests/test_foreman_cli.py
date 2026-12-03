"""Tests for the Foreman CLI (`scripts/foreman.py`, §4.9 + §4.10)."""
import ast
import inspect
import io
import logging
import os
import re
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.core.config_loader as config_loader
import app.orchestrator as orchestrator_pkg
import app.orchestrator.foreman as foreman_engine
import scripts.foreman as cli
import scripts.plan as plan_cli

CLI_SCRIPT = Path(cli.__file__).resolve()
THREAD = "00000000-0000-0000-0000-000000000000"


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    """Point the engine at a tmp framework root; never touch the real /app/data."""
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture(autouse=True)
def clean_logging():
    """Restore root and script/engine logger state around every test."""
    root = logging.getLogger()
    module_logger = logging.getLogger(cli.__name__)
    engine_logger = logging.getLogger(foreman_engine.__name__.rpartition(".")[0])
    saved = (
        root.level, list(root.handlers),
        module_logger.level, list(module_logger.handlers), module_logger.propagate,
        engine_logger.level,
    )
    module_logger.handlers = []
    yield
    for handler in list(root.handlers):
        if handler not in saved[1] and not type(handler).__module__.startswith("_pytest"):
            root.removeHandler(handler)
    root.setLevel(saved[0])
    module_logger.handlers = saved[3]
    module_logger.setLevel(saved[2])
    module_logger.propagate = saved[4]
    engine_logger.setLevel(saved[5])


@pytest.fixture
def build(framework_root):
    """An existing build `demo` with milestones 1..3 and no cursor."""
    project = framework_root / "data" / "demo"
    milestones = project / ".ai" / "milestones"
    milestones.mkdir(parents=True)
    for n in (1, 2, 3):
        (milestones / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
    return project


def fresh_setup_logging() -> logging.Logger:
    """Run setup_logging() as production does: on a root with no handlers.

    pytest's logging plugin keeps its own handlers on root, which would make
    `basicConfig` a no-op; set them aside for the call and put them back.
    """
    root = logging.getLogger()
    pytest_handlers = list(root.handlers)
    root.handlers = []
    try:
        return cli.setup_logging()
    finally:
        root.handlers = root.handlers + pytest_handlers


def base(*extra: str, build_name: str = "demo") -> list[str]:
    return ["--thread", THREAD, "--build", build_name, *extra]


# --------------------------------------------------------------------------
# Logging invariants
# --------------------------------------------------------------------------
class TestLogging:
    def test_engine_logger_enabled_for_info_and_warning(self):
        fresh_setup_logging()
        engine_logger = logging.getLogger(foreman_engine.__name__)
        assert engine_logger.isEnabledFor(logging.INFO)
        assert engine_logger.isEnabledFor(logging.WARNING)

    def test_engine_package_level_is_info(self):
        fresh_setup_logging()
        package = foreman_engine.__name__.rpartition(".")[0]
        assert package == "app.orchestrator"
        assert logging.getLogger(package).level == logging.INFO

    def test_root_stays_error_and_third_party_quiet(self):
        fresh_setup_logging()
        assert logging.getLogger().level == logging.ERROR
        assert logging.getLogger("httpx").isEnabledFor(logging.INFO) is False

    def test_root_and_script_handlers_stream_to_stderr(self):
        module_logger = fresh_setup_logging()
        script_handler = module_logger.handlers[0]
        assert script_handler.stream is sys.stderr
        root_streams = [
            h.stream for h in logging.getLogger().handlers if isinstance(h, logging.StreamHandler)
        ]
        assert root_streams
        assert any(stream is sys.stderr for stream in root_streams)

    def test_formatters_are_symmetric(self):
        module_logger = fresh_setup_logging()
        script_handler = module_logger.handlers[0]
        assert script_handler.formatter._fmt == cli._LOG_FORMAT
        root_formats = [
            h.formatter._fmt
            for h in logging.getLogger().handlers
            if h.formatter is not None and isinstance(h, logging.StreamHandler)
        ]
        assert cli._LOG_FORMAT in root_formats
        assert script_handler.formatter.datefmt == cli._LOG_DATEFMT

    def test_repeated_calls_do_not_stack_handlers(self):
        fresh_setup_logging()
        fresh_setup_logging()
        module_logger = fresh_setup_logging()
        assert len(module_logger.handlers) == 1

    def test_preexisting_handler_is_preserved(self):
        module_logger = logging.getLogger(cli.__name__)
        null = logging.NullHandler()
        module_logger.addHandler(null)
        fresh_setup_logging()
        assert module_logger.handlers == [null]

    def test_returns_module_logger_at_info_without_propagation(self):
        result = fresh_setup_logging()
        assert result is cli.logger
        assert result.level == logging.INFO
        assert result.propagate is False

    def test_live_subprocess_engine_info_reaches_stderr(self, tmp_path):
        code = textwrap.dedent(
            f"""
            import importlib.util, logging
            spec = importlib.util.spec_from_file_location("foreman_cli_live", {str(CLI_SCRIPT)!r})
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.setup_logging()
            logging.getLogger("app.orchestrator.foreman").info("ENGINE-SENTINEL")
            logging.getLogger("httpx").info("THIRD-PARTY-SENTINEL")
            """
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert "ENGINE-SENTINEL" in result.stderr
        assert "THIRD-PARTY-SENTINEL" not in result.stderr
        assert "ENGINE-SENTINEL" not in result.stdout
        assert re.search(
            r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d - app\.orchestrator\.foreman - INFO - ENGINE-SENTINEL$",
            result.stderr,
            re.MULTILINE,
        )


# --------------------------------------------------------------------------
# Bootstrap source properties
# --------------------------------------------------------------------------
class TestBootstrapSource:
    def test_ordering_insert_then_dotenv_then_app_import(self):
        source = CLI_SCRIPT.read_text(encoding="utf-8")
        insert = source.index("sys.path.insert")
        dotenv_call = source.index("load_dotenv()")
        first_app = source.index("import app.")
        assert insert < dotenv_call < first_app

    def test_two_path_bootstrap(self):
        source = CLI_SCRIPT.read_text(encoding="utf-8")
        assert '_HERE.parent / "src"' in source
        assert '_HERE.parent.parent / "core" / "src"' in source
        assert "Path(__file__).parent.parent.parent" not in source

    def test_engine_called_only_through_alias(self):
        tree = ast.parse(CLI_SCRIPT.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "app.orchestrator.foreman"

    def test_project_name_regex_byte_identical_to_plan(self):
        assert cli._PROJECT_NAME_RE.pattern == plan_cli._PROJECT_NAME_RE.pattern
        assert cli._PROJECT_NAME_RE.pattern == r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


# --------------------------------------------------------------------------
# Argument parsing
# --------------------------------------------------------------------------
class TestParseArguments:
    def test_defaults(self):
        args = cli.parse_arguments(base())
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

    def test_thread_id_alias(self):
        other = str(uuid.uuid4())
        args = cli.parse_arguments(["--thread-id", other, "--build", "demo"])
        assert args.thread == other

    @pytest.mark.parametrize(
        "argv",
        [["--build", "demo"], ["--thread", THREAD], []],
    )
    def test_missing_required_exits_2(self, argv, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.parse_arguments(argv)
        assert exc.value.code == 2

    @pytest.mark.parametrize("flag", ["--effort", "--phase1-effort"])
    def test_invalid_effort_rejected(self, flag, capsys):
        with pytest.raises(SystemExit):
            cli.parse_arguments(base(flag, "extreme"))

    def test_valid_effort_levels(self):
        args = cli.parse_arguments(base("--effort", "high", "--phase1-effort", "low"))
        assert (args.effort, args.phase1_effort) == ("high", "low")

    @pytest.mark.parametrize("level", list(config_loader.CLAUDE_EFFORT_LEVELS))
    def test_every_level_accepted_for_phase1_effort(self, level):
        assert cli.parse_arguments(base("--phase1-effort", level)).phase1_effort == level

    def test_short_model_flag_prohibited(self, capsys):
        with pytest.raises(SystemExit):
            cli.parse_arguments(base("-m", "x"))

    def test_help_lists_build(self, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.parse_arguments(["--help"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)

    async def test_project_refused_before_thread_validation(self, capsys):
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
            with pytest.raises(SystemExit) as exc:
                await cli.main(["--thread", "notauuid", "--project", "demo"])
        assert exc.value.code == 2
        assert capsys.readouterr().err.rstrip().endswith("did you mean --build demo?")
        rf.assert_not_awaited()

    def test_project_equals_form_refused(self, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.parse_arguments(["--project=demo", "--thread", THREAD])
        assert exc.value.code == 2
        assert "did you mean --build demo?" in capsys.readouterr().err

    def test_validate_thread_id(self):
        cli.validate_thread_id(THREAD)
        with pytest.raises(ValueError):
            cli.validate_thread_id("notauuid")


# --------------------------------------------------------------------------
# Phase-1 model map loader
# --------------------------------------------------------------------------
class TestLoadPhase1ModelMap:
    def test_none_returns_none(self):
        assert cli.load_phase1_model_map(None) is None

    def test_normalizes_keys(self, tmp_path):
        path = tmp_path / "m.json"
        path.write_text('{"1": "a", "10": "b", "default": "d", "_note": 5}', encoding="utf-8")
        assert cli.load_phase1_model_map(str(path)) == {1: "a", 10: "b", "default": "d"}

    def test_directory_raises_naming_path(self, tmp_path):
        with pytest.raises(ValueError, match=re.escape(str(tmp_path))):
            cli.load_phase1_model_map(str(tmp_path))

    def test_missing_file_raises_naming_path(self, tmp_path):
        missing = tmp_path / "nope.json"
        with pytest.raises(ValueError, match=re.escape(str(missing))):
            cli.load_phase1_model_map(str(missing))

    def test_non_utf8_raises_naming_path(self, tmp_path):
        path = tmp_path / "m.json"
        path.write_bytes(b"\xff\xfe{}")
        with pytest.raises(ValueError, match=re.escape(str(path))):
            cli.load_phase1_model_map(str(path))

    def test_malformed_json_raises_naming_path(self, tmp_path):
        path = tmp_path / "m.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValueError, match=re.escape(str(path))):
            cli.load_phase1_model_map(str(path))

    def test_non_object_raises_naming_path(self, tmp_path):
        path = tmp_path / "m.json"
        path.write_text('["a"]', encoding="utf-8")
        with pytest.raises(ValueError, match=re.escape(str(path))):
            cli.load_phase1_model_map(str(path))

    def test_non_string_value_names_path_and_key(self, tmp_path):
        path = tmp_path / "m.json"
        path.write_text('{"3": 7}', encoding="utf-8")
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(path))
        assert str(path) in str(exc.value) and "3" in str(exc.value)

    def test_unknown_key_names_path_and_key(self, tmp_path):
        path = tmp_path / "m.json"
        path.write_text('{"bogus": "m"}', encoding="utf-8")
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(path))
        assert str(path) in str(exc.value) and "bogus" in str(exc.value)

    def test_comment_key_value_not_validated(self, tmp_path):
        path = tmp_path / "m.json"
        path.write_text('{"_c": {"x": 1}, "2": "m"}', encoding="utf-8")
        assert cli.load_phase1_model_map(str(path)) == {2: "m"}


# --------------------------------------------------------------------------
# Check order and bare-name validation
# --------------------------------------------------------------------------
class TestCheckOrder:
    async def test_absent_build_exits_1(self, capsys):
        assert await cli.main(base(build_name="absent")) == 1
        assert "Project directory not found" in capsys.readouterr().err

    async def test_dotdot_raises_value_error_from_regex(self):
        with pytest.raises(ValueError, match="Invalid project name"):
            await cli.main(base(build_name=".."))

    async def test_a_dot_dot_b_reports_missing_directory_not_value_error(self, capsys):
        assert await cli.main(base(build_name="a..b")) == 1
        assert "Project directory not found" in capsys.readouterr().err

    async def test_invalid_thread_checked_before_directory(self):
        with pytest.raises(ValueError):
            await cli.main(["--thread", "notauuid", "--build", "absent"])

    @pytest.mark.parametrize(
        "name", ["..", ".", "...", ".hidden", "a..b", "/", "\\", "a b", "a:b", "name\n", ""]
    )
    def test_regex_rejects(self, name):
        assert cli._PROJECT_NAME_RE.match(name) is None

    @pytest.mark.parametrize("name", ["demo", "a.b", "dl-54-1", "A_b", "0x"])
    def test_regex_accepts(self, name):
        assert cli._PROJECT_NAME_RE.match(name) is not None

    def test_trailing_newline_distinguishes_z_from_dollar(self):
        assert re.match(cli._PROJECT_NAME_RE.pattern.replace(r"\Z", "$"), "name\n")
        assert cli._PROJECT_NAME_RE.match("name\n") is None


# --------------------------------------------------------------------------
# Dry run
# --------------------------------------------------------------------------
class TestDryRun:
    async def test_logs_at_info_on_passed_logger(self, build, caplog):
        test_logger = logging.getLogger("dry.test")
        with caplog.at_level(logging.INFO, logger="dry.test"):
            assert await cli.run_dry_run(THREAD, "demo", test_logger) == 0
        records = [r for r in caplog.records if r.name == "dry.test"]
        assert [r.levelno for r in records] == [logging.INFO]
        assert records[0].getMessage() == f"Dry run for thread {THREAD} against {build}"

    async def test_numbers_come_from_filenames_not_position(self, build, capsys):
        milestones = build / ".ai" / "milestones"
        for p in milestones.iterdir():
            p.unlink()
        for n in (2, 10, 1):
            (milestones / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        assert await cli.run_dry_run(THREAD, "demo", logging.getLogger("t")) == 0
        lines = capsys.readouterr().out.splitlines()
        assert lines == [
            "Execution plan for project 'demo':",
            "  1. MILESTONE_1.md",
            "  2. MILESTONE_2.md",
            "  10. MILESTONE_10.md",
        ]

    async def test_discover_called_positionally_with_project_path_keyword(self, build):
        with patch.object(
            foreman_engine, "discover_milestones", wraps=foreman_engine.discover_milestones
        ) as spy:
            await cli.run_dry_run(THREAD, "demo", logging.getLogger("t"))
        args, kwargs = spy.call_args
        assert args == (build / ".ai" / "milestones",)
        assert kwargs == {"project_path": build}

    async def test_cursor_filters_plan(self, build, capsys):
        (build / ".ai" / "foreman_state.json").write_text(
            '{"last_processed_milestone": 1}', encoding="utf-8"
        )
        await cli.run_dry_run(THREAD, "demo", logging.getLogger("t"))
        assert capsys.readouterr().out.splitlines() == [
            "Execution plan for project 'demo':",
            "  2. MILESTONE_2.md",
            "  3. MILESTONE_3.md",
        ]

    async def test_main_dry_run_returns_0_without_run_foreman(self, build, capsys):
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=9)) as rf:
            assert await cli.main(base("--dry-run")) == 0
        rf.assert_not_awaited()
        assert "Execution plan for project 'demo':" in capsys.readouterr().out


# --------------------------------------------------------------------------
# Live execution and forwarding
# --------------------------------------------------------------------------
class TestExecution:
    async def test_container_name_forwarded_by_value(self, build):
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
            await cli.main(base("--container", "box"))
        assert rf.await_args.kwargs["container_name"] == "box"

    async def test_container_none_forwarded_verbatim(self, build):
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
            await cli.main(base())
        assert rf.await_args.kwargs["container_name"] is None

    async def test_run_execution_forwards_none_container(self):
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
            await cli.run_execution(
                THREAD, "demo", None, "m", 5, None, None, logging.getLogger("t")
            )
        assert rf.await_args.kwargs["container_name"] is None

    def test_run_execution_source_has_no_default_container(self):
        tree = ast.parse(textwrap.dedent(inspect.getsource(cli.run_execution)))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                node.body = node.body[1:] or [ast.Pass()]
        assert "delta-1" not in ast.unparse(tree)

    def test_run_execution_signature(self):
        params = inspect.signature(cli.run_execution).parameters
        positional = [
            p for p in params.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        kwonly = [p for p in params.values() if p.kind is p.KEYWORD_ONLY]
        assert len(positional) == 8
        assert [(p.name, p.default) for p in kwonly] == [("effort", None), ("phase1_effort", None)]

    async def test_forwarded_kwargs_are_subset_of_engine_parameters(self):
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
            await cli.run_execution(
                THREAD, "demo", None, "m", 5, "p", {1: "a"}, logging.getLogger("t"),
                effort="high", phase1_effort="low",
            )
        forwarded = set(rf.await_args.kwargs)
        engine_params = set(inspect.signature(_real_run_foreman).parameters)
        assert forwarded <= engine_params
        assert {
            "model", "timeout", "phase1_model", "phase1_model_map", "effort", "phase1_effort"
        } <= forwarded
        assert "logger" not in forwarded
        assert rf.await_args.args == ()

    async def test_main_forwards_values(self, build, tmp_path):
        map_file = tmp_path / "map.json"
        map_file.write_text('{"1": "model-a", "_note": 1}', encoding="utf-8")
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=7)) as rf:
            code = await cli.main(
                base(
                    "--phase1-model", "model-p1", "--phase1-model-map", str(map_file),
                    "--model", "gate-model", "--timeout", "9",
                    "--effort", "high", "--phase1-effort", "medium",
                )
            )
        assert code == 7
        kwargs = rf.await_args.kwargs
        assert kwargs["thread_id"] == THREAD
        assert kwargs["project_name"] == "demo"
        assert kwargs["model"] == "gate-model"
        assert kwargs["timeout"] == 9
        assert kwargs["phase1_model"] == "model-p1"
        assert kwargs["phase1_model_map"] == {1: "model-a"}
        assert kwargs["container_name"] is None
        assert kwargs["effort"] == "high"
        assert kwargs["phase1_effort"] == "medium"

    async def test_exit_code_returned_and_logged(self, build, capsys):
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=7)):
            assert await cli.main(base()) == 7
        err = capsys.readouterr().err
        assert "Foreman finished with exit code 7" in err
        assert "Starting foreman for project 'demo'" in err

    async def test_startup_line_names_defaults(self, caplog):
        test_logger = logging.getLogger("exec.test")
        with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)):
            with caplog.at_level(logging.INFO, logger="exec.test"):
                await cli.run_execution(THREAD, "demo", None, "m", 5, None, None, test_logger)
        assert (
            f"Starting foreman for project 'demo' (thread={THREAD}, container=None, model=m, "
            "effort=default, phase1_effort=default, timeout=5s)"
        ) in caplog.messages

    def test_functions_are_coroutines(self):
        assert inspect.iscoroutinefunction(cli.main)
        assert inspect.iscoroutinefunction(cli.run_dry_run)
        assert inspect.iscoroutinefunction(cli.run_execution)


_real_run_foreman = foreman_engine.run_foreman


# --------------------------------------------------------------------------
# Structural separation and facade
# --------------------------------------------------------------------------
class TestStructure:
    def test_engine_is_library_only(self):
        tree = ast.parse(Path(foreman_engine.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
                left = node.test.left
                assert not (isinstance(left, ast.Name) and left.id == "__name__")
        top_names = {
            n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "main" not in top_names
        assert "parse_arguments" not in top_names

    @pytest.mark.parametrize(
        "name",
        ["run_foreman", "discover_milestones", "log_event", "MILESTONE_START", "MILESTONE_END"],
    )
    def test_facade_exports_resolve(self, name):
        assert name in orchestrator_pkg._LAZY_IMPORTS
        assert orchestrator_pkg._LAZY_IMPORTS[name].startswith("app.orchestrator.")
        assert getattr(orchestrator_pkg, name) is not None

    def test_earlier_exports_remain(self):
        for name in ("init_project", "start_target_runtime", "BlueprintValidationError", "BootstrapError"):
            assert name in orchestrator_pkg._LAZY_IMPORTS
            assert getattr(orchestrator_pkg, name) is not None


# --------------------------------------------------------------------------
# B-5 cross-CLI resolver agreement
# --------------------------------------------------------------------------
class TestCrossCliResolverAgreement:
    @staticmethod
    def _cli_db_path(project: str = "demo") -> Path:
        """Derive the CLI's db path the way `run_dry_run` resolves its milestones dir."""
        project_path = foreman_engine._resolve_project_root() / "data" / project
        milestones_dir = project_path / ".ai" / "milestones"
        return milestones_dir.parents[2] / "threads.db"

    def _assert_agree(self, expected_root: Path):
        plan_db = plan_cli._resolve_db_path()
        engine_db = foreman_engine._resolve_project_root() / "data" / "threads.db"
        cli_db = self._cli_db_path()
        assert plan_db == engine_db == cli_db == expected_root / "data" / "threads.db"
        assert plan_db.is_absolute()
        milestones_dir = foreman_engine._resolve_project_root() / "data" / "demo" / ".ai" / "milestones"
        assert milestones_dir.parents[3] == expected_root

    def test_env_root(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        self._assert_agree(tmp_path)

    def test_app_root(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        with patch.object(plan_cli, "_app_root_exists", return_value=True), patch.object(
            foreman_engine, "_app_root_exists", return_value=True
        ):
            self._assert_agree(Path("/app"))

    def test_cwd_fallback(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        with patch.object(plan_cli, "_app_root_exists", return_value=False), patch.object(
            foreman_engine, "_app_root_exists", return_value=False
        ):
            self._assert_agree(Path.cwd())
