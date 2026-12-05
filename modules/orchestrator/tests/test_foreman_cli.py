"""Tests for the Foreman CLI (scripts/foreman.py): M28, contract sections 4.9, 4.10 and 7.1."""

import ast
import importlib
import importlib.util
import inspect
import io
import json
import logging
import re
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.core.config_loader as config_loader
import app.orchestrator as orchestrator_pkg
import app.orchestrator.foreman as foreman_engine

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
FOREMAN_CLI_PATH = SCRIPTS_DIR / "foreman.py"
PLAN_PATH = SCRIPTS_DIR / "plan.py"
ENGINE_PATH = Path(foreman_engine.__file__)

_spec = importlib.util.spec_from_file_location("foreman_cli_under_test", FOREMAN_CLI_PATH)
assert _spec is not None and _spec.loader is not None
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

_plan_spec = importlib.util.spec_from_file_location("plan_cli_for_foreman_tests", PLAN_PATH)
assert _plan_spec is not None and _plan_spec.loader is not None
plan = importlib.util.module_from_spec(_plan_spec)
_plan_spec.loader.exec_module(plan)

_REAL_RUN_FOREMAN = foreman_engine.run_foreman

THREAD = str(uuid.uuid4())
CANONICAL_REGEX = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A framework root holding data/demo/.ai/milestones."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    (tmp_path / "data" / "demo" / ".ai" / "milestones").mkdir(parents=True)
    return tmp_path


@pytest.fixture
def run_foreman_mock(monkeypatch):
    mock = AsyncMock(return_value=0)
    monkeypatch.setattr(foreman_engine, "run_foreman", mock)
    return mock


@pytest.fixture
def restore_logging():
    """Undo the process-wide logging changes setup_logging makes."""
    root_logger = logging.getLogger()
    engine_pkg = logging.getLogger(foreman_engine.__name__.rpartition(".")[0])
    saved = (root_logger.level, list(root_logger.handlers), engine_pkg.level)
    saved_script = (cli.logger.level, cli.logger.propagate, list(cli.logger.handlers))
    yield
    root_logger.setLevel(saved[0])
    root_logger.handlers[:] = saved[1]
    engine_pkg.setLevel(saved[2])
    cli.logger.setLevel(saved_script[0])
    cli.logger.propagate = saved_script[1]
    cli.logger.handlers[:] = saved_script[2]


@pytest.fixture
def clean_logging(restore_logging):
    """Setup helper: pytest attaches its own root handlers during a test, so strip them
    before setup_logging lets basicConfig install the production handler."""
    yield _fresh_setup


def _fresh_setup():
    logging.getLogger().handlers[:] = []
    cli.logger.handlers[:] = []
    return cli.setup_logging()


def _write_milestones(root: Path, numbers, project: str = "demo") -> Path:
    mdir = root / "data" / project / ".ai" / "milestones"
    mdir.mkdir(parents=True, exist_ok=True)
    for n in numbers:
        (mdir / f"MILESTONE_{n}.md").write_text(f"# M{n}\n", encoding="utf-8")
    return mdir


def _strip_docstrings(tree: ast.AST) -> ast.AST:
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
    return tree


# ---------------------------------------------------------------------------
# 1. Source / bootstrap order
# ---------------------------------------------------------------------------


class TestSourceStructure:
    def test_bootstrap_order(self):
        tree = ast.parse(FOREMAN_CLI_PATH.read_text(encoding="utf-8"))
        insert_line = load_line = first_app_import = None
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "insert"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "path"
            ):
                insert_line = min(insert_line or node.lineno, node.lineno)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "load_dotenv":
                    load_line = node.lineno
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app."):
                first_app_import = min(first_app_import or node.lineno, node.lineno)
            if isinstance(node, ast.Import) and any(a.name.startswith("app.") for a in node.names):
                first_app_import = min(first_app_import or node.lineno, node.lineno)
        assert insert_line and load_line and first_app_import
        assert insert_line < load_line < first_app_import

    def test_two_path_bootstrap(self):
        source = FOREMAN_CLI_PATH.read_text(encoding="utf-8")
        assert '_HERE.parent / "src"' in source
        assert '_HERE.parent.parent / "core" / "src"' in source
        assert 'Path(__file__).parent.parent.parent / "src"' not in source

    def test_engine_is_library_only(self):
        tree = ast.parse(ENGINE_PATH.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.If):
                assert "__name__" not in ast.dump(node.test)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in {"main", "parse_arguments"}

    def test_run_execution_has_no_delta_1_literal(self):
        source = textwrap.dedent(inspect.getsource(cli.run_execution))
        tree = _strip_docstrings(ast.parse(source))
        assert "delta-1" not in ast.dump(tree)
        assert "delta-1" not in ast.unparse(tree)

    def test_docstring_strip_helper_removes_prose(self):
        tree = _strip_docstrings(ast.parse('def f():\n    """names delta-1"""\n    return 1\n'))
        assert "delta-1" not in ast.unparse(tree)

    @pytest.mark.parametrize("name", ["main", "run_dry_run", "run_execution"])
    def test_coroutine_functions(self, name):
        assert inspect.iscoroutinefunction(getattr(cli, name))

    def test_engine_called_through_module_alias(self):
        source = FOREMAN_CLI_PATH.read_text(encoding="utf-8")
        assert "from app.orchestrator.foreman import" not in source
        assert cli.foreman_engine is foreman_engine


class TestLazyExports:
    @pytest.mark.parametrize(
        "name",
        ["run_foreman", "discover_milestones", "log_event", "MILESTONE_START", "MILESTONE_END"],
    )
    def test_sd03b_symbols(self, name):
        assert name in orchestrator_pkg._LAZY_IMPORTS
        assert hasattr(orchestrator_pkg, name)

    def test_earlier_exports_remain(self):
        for name in ("init_project", "start_target_runtime", "BootstrapError"):
            assert name in orchestrator_pkg._LAZY_IMPORTS
            assert getattr(orchestrator_pkg, name) is not None


# ---------------------------------------------------------------------------
# 2. Logging
# ---------------------------------------------------------------------------


class TestSetupLogging:
    def test_engine_logger_enabled_for_info_and_warning(self, clean_logging):
        clean_logging()
        assert foreman_engine.logger.isEnabledFor(logging.INFO)
        assert foreman_engine.logger.isEnabledFor(logging.WARNING)

    def test_engine_package_level_is_info(self, clean_logging):
        clean_logging()
        package = foreman_engine.__name__.rpartition(".")[0]
        assert logging.getLogger(package).level == logging.INFO

    def test_root_error_and_third_party_quiet(self, clean_logging):
        clean_logging()
        assert logging.getLogger().level == logging.ERROR
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    def test_root_and_script_handlers_stream_to_stderr(self, clean_logging):
        clean_logging()
        root_handler = logging.getLogger().handlers[0]
        script_handler = cli.logger.handlers[0]
        assert root_handler.stream is sys.stderr
        assert script_handler.stream is sys.stderr

    def test_formatters_are_symmetric(self, clean_logging):
        clean_logging()
        root_handler = logging.getLogger().handlers[0]
        script_handler = cli.logger.handlers[0]
        assert root_handler.formatter._fmt == cli._LOG_FORMAT
        assert script_handler.formatter._fmt == cli._LOG_FORMAT
        assert root_handler.formatter.datefmt == cli._LOG_DATEFMT
        assert script_handler.formatter.datefmt == cli._LOG_DATEFMT

    def test_repeated_calls_do_not_stack_handlers(self, clean_logging):
        clean_logging()
        cli.setup_logging()
        cli.setup_logging()
        assert len(cli.logger.handlers) == 1

    def test_existing_handler_is_kept_alone(self, clean_logging):
        existing = logging.NullHandler()
        cli.logger.addHandler(existing)
        cli.setup_logging()
        assert cli.logger.handlers == [existing]

    def test_returns_module_logger_info_no_propagate(self, clean_logging):
        returned = clean_logging()
        assert returned is cli.logger
        assert returned.propagate is False
        assert returned.level == logging.INFO

    def test_log_constants(self):
        assert cli._LOG_FORMAT == "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
        assert cli._LOG_DATEFMT == "%Y-%m-%d %H:%M:%S"

    def test_live_subprocess_engine_info_reaches_stderr(self, tmp_path):
        driver = tmp_path / "driver.py"
        driver.write_text(
            textwrap.dedent(
                f"""
                import importlib.util, logging
                spec = importlib.util.spec_from_file_location("fcli", {str(FOREMAN_CLI_PATH)!r})
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                mod.setup_logging()
                mod.foreman_engine.logger.info("ENGINE-SENTINEL")
                logging.getLogger("httpx").info("THIRD-PARTY-SENTINEL")
                mod.logger.info("SCRIPT-SENTINEL")
                """
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, "-I", str(driver)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, proc.stderr
        assert "ENGINE-SENTINEL" in proc.stderr
        assert "SCRIPT-SENTINEL" in proc.stderr
        assert "THIRD-PARTY-SENTINEL" not in proc.stderr
        assert "THIRD-PARTY-SENTINEL" not in proc.stdout
        assert "ENGINE-SENTINEL" not in proc.stdout


# ---------------------------------------------------------------------------
# 3. Argument parsing
# ---------------------------------------------------------------------------


class TestParseArguments:
    def test_defaults(self):
        args = cli.parse_arguments(["--thread", THREAD, "--build", "demo"])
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

    @pytest.mark.parametrize(
        "argv",
        [["--build", "demo"], ["--thread", THREAD], []],
    )
    def test_missing_required_exits_2(self, argv):
        with pytest.raises(SystemExit) as exc:
            cli.parse_arguments(argv)
        assert exc.value.code == 2

    def test_thread_id_alias(self):
        a = cli.parse_arguments(["--thread", THREAD, "--build", "demo"])
        b = cli.parse_arguments(["--thread-id", THREAD, "--build", "demo"])
        assert a.thread == b.thread == THREAD

    @pytest.mark.parametrize("flag", ["--effort", "--phase1-effort"])
    def test_invalid_effort_rejected(self, flag):
        with pytest.raises(SystemExit):
            cli.parse_arguments(["--thread", THREAD, "--build", "demo", flag, "extreme"])

    @pytest.mark.parametrize("level", list(config_loader.CLAUDE_EFFORT_LEVELS))
    def test_phase1_effort_accepts_every_level(self, level):
        args = cli.parse_arguments(
            ["--thread", THREAD, "--build", "demo", "--phase1-effort", level]
        )
        assert args.phase1_effort == level

    def test_effort_and_phase1_effort_by_value(self):
        args = cli.parse_arguments(
            ["--thread", THREAD, "--build", "demo", "--effort", "high", "--phase1-effort", "low"]
        )
        assert (args.effort, args.phase1_effort) == ("high", "low")

    def test_no_short_model_alias(self):
        with pytest.raises(SystemExit):
            cli.parse_arguments(["--thread", THREAD, "--build", "demo", "-m", "x"])

    def test_help_lists_build_row(self, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.parse_arguments(["--help"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)

    def test_legacy_project_refused(self, root, run_foreman_mock, capsys, restore_logging):
        with pytest.raises(SystemExit) as exc:
            asyncio_run(cli.main(["--thread", "notauuid", "--project", "demo"]))
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert err.rstrip("\n").endswith("did you mean --build demo?")
        run_foreman_mock.assert_not_awaited()

    def test_legacy_project_with_build_suggests_build(self, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.parse_arguments(["--thread", THREAD, "--build", "b", "--project", "p"])
        assert exc.value.code == 2
        assert "did you mean --build b?" in capsys.readouterr().err


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 4. Project name validation and check order
# ---------------------------------------------------------------------------


class TestProjectName:
    def test_regex_canonical_and_matches_plan(self):
        assert cli._PROJECT_NAME_RE.pattern == CANONICAL_REGEX
        assert cli._PROJECT_NAME_RE.pattern == plan._PROJECT_NAME_RE.pattern

    @pytest.mark.parametrize(
        "name", ["..", ".", "...", ".hidden", "a..b", "name\n", "/foo", "foo/bar", "foo:bar",
                 "a b", " ", "\t", "foo\\bar", "naïve"],
    )
    def test_negative_names(self, name):
        assert cli._PROJECT_NAME_RE.match(name) is None

    @pytest.mark.parametrize("name", ["demo", "a.b", "dl-55-1", "x_y", "9", "a"])
    def test_positive_names(self, name):
        assert cli._PROJECT_NAME_RE.match(name) is not None

    def test_absent_dir_exits_1(self, root, run_foreman_mock, capsys, restore_logging):
        code = asyncio_run(cli.main(["--thread", THREAD, "--build", "absent"]))
        assert code == 1
        err = capsys.readouterr().err
        assert f"Project directory not found: {root / 'data' / 'absent'}" in err
        run_foreman_mock.assert_not_awaited()

    def test_dotdot_passes_existence_then_regex_raises(self, root, run_foreman_mock, restore_logging):
        with pytest.raises(ValueError, match="Invalid project name"):
            asyncio_run(cli.main(["--thread", THREAD, "--build", ".."]))
        run_foreman_mock.assert_not_awaited()

    def test_a_dotdot_b_exits_1_without_value_error(
        self, root, run_foreman_mock, capsys, restore_logging
    ):
        code = asyncio_run(cli.main(["--thread", THREAD, "--build", "a..b"]))
        assert code == 1
        assert "Project directory not found" in capsys.readouterr().err
        run_foreman_mock.assert_not_awaited()

    def test_bad_thread_id_raises_value_error(self, root, run_foreman_mock, restore_logging):
        with pytest.raises(ValueError):
            asyncio_run(cli.main(["--thread", "notauuid", "--build", "demo"]))
        run_foreman_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# 5. Phase-1 model map loader
# ---------------------------------------------------------------------------


class TestLoadPhase1ModelMap:
    def test_none(self):
        assert cli.load_phase1_model_map(None) is None

    def test_coerces_keys(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_text(json.dumps({"1": "a", "10": "b", "default": "d", "_note": 1}))
        assert cli.load_phase1_model_map(str(p)) == {1: "a", 10: "b", "default": "d"}

    def test_comment_key_value_not_validated(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_text(json.dumps({"_c": {"nested": [1]}, "2": "x"}))
        assert cli.load_phase1_model_map(str(p)) == {2: "x"}

    def test_nonexistent_file(self, tmp_path):
        p = tmp_path / "nope.json"
        with pytest.raises(ValueError, match=re.escape(str(p))):
            cli.load_phase1_model_map(str(p))

    def test_directory(self, tmp_path):
        with pytest.raises(ValueError, match=re.escape(str(tmp_path))):
            cli.load_phase1_model_map(str(tmp_path))

    def test_non_utf8(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_bytes(b"\xff\xfe{}")
        with pytest.raises(ValueError, match=re.escape(str(p))):
            cli.load_phase1_model_map(str(p))

    def test_malformed_json(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_text("{not json")
        with pytest.raises(ValueError, match=re.escape(str(p))):
            cli.load_phase1_model_map(str(p))

    def test_non_dict(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_text("[1, 2]")
        with pytest.raises(ValueError, match=re.escape(str(p))):
            cli.load_phase1_model_map(str(p))

    def test_non_string_value(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_text(json.dumps({"1": 5}))
        with pytest.raises(ValueError, match=re.escape(str(p))):
            cli.load_phase1_model_map(str(p))

    def test_unknown_key_named(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_text(json.dumps({"bogus": "x"}))
        with pytest.raises(ValueError) as exc:
            cli.load_phase1_model_map(str(p))
        assert "bogus" in str(exc.value)
        assert str(p) in str(exc.value)

    def test_validate_thread_id(self):
        cli.validate_thread_id(THREAD)
        with pytest.raises(ValueError):
            cli.validate_thread_id("notauuid")


# ---------------------------------------------------------------------------
# 6. Dry run
# ---------------------------------------------------------------------------


class TestDryRun:
    def test_logs_and_prints_by_number(self, root, run_foreman_mock, capsys, caplog):
        _write_milestones(root, [2, 10, 1])
        lg = logging.getLogger("dry-run-test")
        with caplog.at_level(logging.INFO, logger="dry-run-test"):
            code = asyncio_run(cli.run_dry_run(THREAD, "demo", lg))
        assert code == 0
        target = root / "data" / "demo"
        assert f"Dry run for thread {THREAD} against {target}" in caplog.text
        assert [r.levelno for r in caplog.records] == [logging.INFO]
        lines = capsys.readouterr().out.splitlines()
        assert lines == [
            "Execution plan for project 'demo':",
            "  1. MILESTONE_1.md",
            "  2. MILESTONE_2.md",
            "  10. MILESTONE_10.md",
        ]
        run_foreman_mock.assert_not_awaited()

    def test_spy_receives_dirs(self, root, monkeypatch):
        _write_milestones(root, [1])
        spy = MagicMock(return_value=[])
        monkeypatch.setattr(foreman_engine, "discover_milestones", spy)
        asyncio_run(cli.run_dry_run(THREAD, "demo", logging.getLogger("x")))
        target = root / "data" / "demo"
        spy.assert_called_once_with(target / ".ai" / "milestones", project_path=target)

    def test_cursor_filtered(self, root, capsys):
        _write_milestones(root, [1, 2, 3])
        target = root / "data" / "demo"
        (target / ".ai" / "state.json").parent.mkdir(parents=True, exist_ok=True)
        foreman_engine._write_state(target, {"last_processed_milestone": 1})
        asyncio_run(cli.run_dry_run(THREAD, "demo", logging.getLogger("x")))
        assert capsys.readouterr().out.splitlines() == [
            "Execution plan for project 'demo':",
            "  2. MILESTONE_2.md",
            "  3. MILESTONE_3.md",
        ]

    def test_main_dry_run_dispatch(self, root, run_foreman_mock, capsys, restore_logging):
        _write_milestones(root, [1])
        code = asyncio_run(cli.main(["--thread", THREAD, "--build", "demo", "--dry-run"]))
        assert code == 0
        assert "Execution plan for project 'demo':" in capsys.readouterr().out
        run_foreman_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# 7. Run execution and forwarding
# ---------------------------------------------------------------------------


class TestRunExecution:
    def test_container_none_forwarded_and_startup_logged(self, run_foreman_mock, caplog):
        lg = logging.getLogger("run-exec-test")
        with caplog.at_level(logging.INFO, logger="run-exec-test"):
            code = asyncio_run(
                cli.run_execution(
                    THREAD, "demo", None, "m", 30, None, None, lg,
                    effort="high", phase1_effort=None,
                )
            )
        assert code == 0
        assert run_foreman_mock.await_args.kwargs["container_name"] is None
        assert (
            f"Starting foreman for project 'demo' (thread={THREAD}, container=None, "
            f"model=m, effort=high, phase1_effort=default, timeout=30s)"
        ) in caplog.text
        assert "Foreman finished with exit code 0" in caplog.text

    def test_kwargs_subset_of_run_foreman_signature(self, run_foreman_mock):
        asyncio_run(
            cli.run_execution(
                THREAD, "demo", "box", "m", 5, "p", {1: "a"}, logging.getLogger("x"),
                effort="low", phase1_effort="max",
            )
        )
        forwarded = set(run_foreman_mock.await_args.kwargs)
        params = set(inspect.signature(_REAL_RUN_FOREMAN).parameters)
        assert forwarded <= params
        assert {"model", "timeout", "phase1_model", "phase1_model_map", "effort",
                "phase1_effort"} <= forwarded
        assert "logger" not in forwarded
        assert not run_foreman_mock.await_args.args

    def test_main_container_by_value(self, root, run_foreman_mock, restore_logging):
        asyncio_run(cli.main(["--thread", THREAD, "--build", "demo", "--container", "box"]))
        assert run_foreman_mock.await_args.kwargs["container_name"] == "box"

    def test_main_container_omitted_is_none(self, root, run_foreman_mock, restore_logging):
        asyncio_run(cli.main(["--thread", THREAD, "--build", "demo"]))
        assert run_foreman_mock.await_args.kwargs["container_name"] is None

    def test_main_forwards_effort_flags(self, root, run_foreman_mock, restore_logging):
        asyncio_run(
            cli.main(
                ["--thread", THREAD, "--build", "demo", "--effort", "high",
                 "--phase1-effort", "medium"]
            )
        )
        kwargs = run_foreman_mock.await_args.kwargs
        assert kwargs["effort"] == "high"
        assert kwargs["phase1_effort"] == "medium"

    def test_main_forwards_everything_and_returns_exit_code(
        self, root, run_foreman_mock, tmp_path, restore_logging, caplog
    ):
        run_foreman_mock.return_value = 7
        map_file = tmp_path / "map.json"
        map_file.write_text(json.dumps({"1": "model-a", "_note": 1}))
        with caplog.at_level(logging.INFO):
            code = asyncio_run(
                cli.main(
                    ["--thread", THREAD, "--build", "demo", "--phase1-model", "model-p1",
                     "--phase1-model-map", str(map_file), "--model", "gate-model",
                     "--timeout", "9"]
                )
            )
        assert code == 7
        kwargs = run_foreman_mock.await_args.kwargs
        assert kwargs["project_name"] == "demo"
        assert kwargs["thread_id"] == THREAD
        assert kwargs["model"] == "gate-model"
        assert kwargs["timeout"] == 9
        assert kwargs["phase1_model"] == "model-p1"
        assert kwargs["phase1_model_map"] == {1: "model-a"}
        assert kwargs["container_name"] is None

    def test_exit_code_logged(self, run_foreman_mock, caplog):
        run_foreman_mock.return_value = 2
        lg = logging.getLogger("exit-code-test")
        with caplog.at_level(logging.INFO, logger="exit-code-test"):
            code = asyncio_run(
                cli.run_execution(THREAD, "demo", None, "m", 1, None, None, lg)
            )
        assert code == 2
        assert "Foreman finished with exit code 2" in caplog.text

    def test_bad_model_map_raises_before_dispatch(
        self, root, run_foreman_mock, tmp_path, restore_logging
    ):
        with pytest.raises(ValueError):
            asyncio_run(
                cli.main(["--thread", THREAD, "--build", "demo", "--phase1-model-map",
                          str(tmp_path / "missing.json")])
            )
        run_foreman_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# 8. Cross-CLI resolver agreement
# ---------------------------------------------------------------------------


class TestCrossCliResolverAgreement:
    def _cli_db_path(self, monkeypatch) -> Path:
        """The DB path the CLI dry-run derives: ``milestones_dir.parents[2] / threads.db``."""
        seen = {}

        def spy(milestones_dir, project_path=None):
            seen["milestones_dir"] = milestones_dir
            return []

        monkeypatch.setattr(foreman_engine, "discover_milestones", spy)
        asyncio_run(cli.run_dry_run(THREAD, "demo", logging.getLogger("x")))
        milestones_dir = seen["milestones_dir"]
        assert milestones_dir.parents[3] == milestones_dir.parents[2].parent
        return milestones_dir.parents[2] / "threads.db"

    def _assert_agree(self, monkeypatch):
        plan_db = plan._resolve_db_path()
        engine_db = foreman_engine._resolve_project_root() / "data" / "threads.db"
        cli_db = self._cli_db_path(monkeypatch)
        assert plan_db.is_absolute()
        assert plan_db == engine_db == cli_db
        return plan_db

    def test_framework_root_env(self, tmp_path, monkeypatch):
        custom = tmp_path / "custom"
        custom.mkdir()
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(custom))
        monkeypatch.chdir(tmp_path)
        assert self._assert_agree(monkeypatch) == custom / "data" / "threads.db"

    def test_app_root(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(plan, "_app_root_exists", lambda: True)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: True)
        assert self._assert_agree(monkeypatch) == Path("/app/data/threads.db")

    def test_cwd_fallback(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(plan, "_app_root_exists", lambda: False)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: False)
        assert self._assert_agree(monkeypatch) == Path.cwd() / "data" / "threads.db"
        assert Path.cwd() == tmp_path.resolve() or Path.cwd() == tmp_path
