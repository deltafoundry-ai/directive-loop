"""Tests for the Foreman CLI (``scripts/foreman.py``) and the ``app.orchestrator`` facade exports.

Every test that resolves a target replaces ``foreman_engine._resolve_project_root`` with its own
``tmp_path`` (the ``framework_root`` fixture), and ``run_foreman`` is always an ``AsyncMock``, so no
test touches the live ``/app/data`` or runs a milestone. The autouse ``_isolate_logging`` fixture
restores every logger ``setup_logging()`` touches.
"""
import ast
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import app.core.config_loader as config_loader
import app.orchestrator as orchestrator_pkg
import app.orchestrator.foreman as foreman_engine
import scripts.foreman as foreman_cli
import scripts.plan as plan_cli

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
FOREMAN_SCRIPT = ORCHESTRATOR_MODULE_DIR / "scripts" / "foreman.py"
ENGINE_SOURCE = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "foreman.py"
BLUEPRINTS_DIR = ORCHESTRATOR_MODULE_DIR.parents[1] / "blueprints"

CANONICAL_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
HELP_BUILD_ROW = re.compile(r"^  (?:-\w, )?--build(?![\w-])", re.MULTILINE)
THREAD = str(uuid.UUID("12345678-1234-5678-1234-567812345678"))
ENGINE_PACKAGE = foreman_engine.__name__.rpartition(".")[0]
RUN_FOREMAN_PARAMS = set(inspect.signature(foreman_engine.run_foreman).parameters)


# --- fixtures --------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_logging():
    """Start each test with no script handler; restore every logger setup_logging touches."""
    script_logger = foreman_cli.logger
    root = logging.getLogger()
    engine_pkg_logger = logging.getLogger(ENGINE_PACKAGE)
    saved = (
        list(script_logger.handlers),
        script_logger.level,
        script_logger.propagate,
        list(root.handlers),
        root.level,
        engine_pkg_logger.level,
    )
    script_logger.handlers = []
    yield
    script_logger.handlers = saved[0]
    script_logger.setLevel(saved[1])
    script_logger.propagate = saved[2]
    root.handlers = saved[3]
    root.setLevel(saved[4])
    engine_pkg_logger.setLevel(saved[5])


@pytest.fixture
def bare_root() -> logging.Logger:
    """The root logger; ``_isolate_logging`` restores its handlers and level afterwards."""
    return logging.getLogger()


def _setup_on_bare_root() -> logging.Logger:
    """Strip root's handlers, then run ``setup_logging()`` as in a fresh production process.

    pytest attaches its capture handlers to root after fixture setup, so the strip must run in the
    test body; with them present ``basicConfig`` would be a no-op.
    """
    logging.getLogger().handlers = []
    return foreman_cli.setup_logging()


@pytest.fixture
def framework_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "fw"
    (root / "data").mkdir(parents=True)
    monkeypatch.setattr(foreman_engine, "_resolve_project_root", lambda: root)
    return root


@pytest.fixture
def target(framework_root: Path) -> Path:
    """An existing ``data/demo`` target with an empty milestones directory."""
    project_path = framework_root / "data" / "demo"
    (project_path / ".ai" / "milestones").mkdir(parents=True)
    return project_path


@pytest.fixture
def run_foreman(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(name="run_foreman", return_value=0)
    monkeypatch.setattr(foreman_engine, "run_foreman", mock)
    return mock


def _write_milestones(project_path: Path, numbers: list[int]) -> None:
    milestones_dir = project_path / ".ai" / "milestones"
    milestones_dir.mkdir(parents=True, exist_ok=True)
    for n in numbers:
        (milestones_dir / f"MILESTONE_{n}.md").write_text(f"### Milestone {n}: T\n", encoding="utf-8")


def _model_map_file(tmp_path: Path, content: object) -> Path:
    path = tmp_path / "map.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def source_without_docstrings(func) -> str:
    """Return ``func``'s source with every docstring removed (prose may name proscribed forms)."""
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


def _child_env(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["DELTA_BLUEPRINTS_DIR"] = str(BLUEPRINTS_DIR)
    env.update(extra)
    return env


# --- cross-CLI resolver agreement --------------------------------------------------------------


class TestCrossCliResolverAgreement:
    """plan.py, the engine and the CLI wrapper resolve the same shared DB under every tier."""

    async def _cli_db_path(self, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        spy = Mock(name="discover_milestones", return_value=[])
        monkeypatch.setattr(foreman_engine, "discover_milestones", spy)
        await foreman_cli.run_dry_run(THREAD, "demo", logging.getLogger("test.cli"))
        milestones_dir = spy.call_args.args[0]
        return milestones_dir.parents[3], milestones_dir.parents[2] / "threads.db"

    async def _assert_agree(self, monkeypatch: pytest.MonkeyPatch, expected_root: Path) -> None:
        cli_root, cli_db = await self._cli_db_path(monkeypatch)
        engine_db = foreman_engine._resolve_project_root() / "data" / "threads.db"
        plan_db = plan_cli._resolve_db_path()
        assert plan_db == engine_db == cli_db == expected_root / "data" / "threads.db"
        assert cli_root == expected_root
        assert cli_db.is_absolute()

    async def test_env_tier(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: True)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        await self._assert_agree(monkeypatch, tmp_path)

    async def test_app_tier(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: True)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        await self._assert_agree(monkeypatch, Path("/app"))

    async def test_cwd_tier(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: False)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        await self._assert_agree(monkeypatch, tmp_path)


# --- setup_logging -------------------------------------------------------------------------------


class TestSetupLogging:
    def test_engine_logger_enabled_for_info_and_warning(self, bare_root: logging.Logger) -> None:
        _setup_on_bare_root()
        engine_logger = logging.getLogger(foreman_engine.__name__)
        assert engine_logger.isEnabledFor(logging.INFO)
        assert engine_logger.isEnabledFor(logging.WARNING)
        assert engine_logger.getEffectiveLevel() == logging.INFO

    def test_engine_package_level_is_info(self, bare_root: logging.Logger) -> None:
        _setup_on_bare_root()
        assert logging.getLogger(ENGINE_PACKAGE).level == logging.INFO
        assert ENGINE_PACKAGE == "app.orchestrator"

    def test_root_stays_error_and_third_party_quiet(self, bare_root: logging.Logger) -> None:
        _setup_on_bare_root()
        assert logging.getLogger().level == logging.ERROR
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    def test_root_and_script_handlers_stream_to_stderr(self, bare_root: logging.Logger) -> None:
        script_logger = _setup_on_bare_root()
        assert len(bare_root.handlers) == 1
        root_stream = bare_root.handlers[0].stream
        script_stream = script_logger.handlers[0].stream
        assert root_stream is sys.stderr
        assert script_stream is sys.stderr
        assert root_stream is script_stream

    def test_formatters_are_symmetric(self, bare_root: logging.Logger) -> None:
        script_logger = _setup_on_bare_root()
        assert foreman_cli._LOG_FORMAT == "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
        assert foreman_cli._LOG_DATEFMT == "%Y-%m-%d %H:%M:%S"
        root_formatter = bare_root.handlers[0].formatter
        script_formatter = script_logger.handlers[0].formatter
        assert root_formatter._fmt == foreman_cli._LOG_FORMAT
        assert script_formatter._fmt == foreman_cli._LOG_FORMAT
        assert root_formatter.datefmt == foreman_cli._LOG_DATEFMT
        assert script_formatter.datefmt == foreman_cli._LOG_DATEFMT

    def test_repeated_calls_do_not_stack_handlers(self, bare_root: logging.Logger) -> None:
        for _ in range(3):
            _setup_on_bare_root()
        assert len(foreman_cli.logger.handlers) == 1

    def test_existing_handler_is_preserved(self, bare_root: logging.Logger) -> None:
        null_handler = logging.NullHandler()
        foreman_cli.logger.addHandler(null_handler)
        _setup_on_bare_root()
        assert foreman_cli.logger.handlers == [null_handler]

    def test_returns_module_logger_at_info_without_propagation(self, bare_root: logging.Logger) -> None:
        returned = _setup_on_bare_root()
        assert returned is foreman_cli.logger
        assert returned.level == logging.INFO
        assert returned.propagate is False

    def test_live_subprocess_engine_info_reaches_stderr(self, tmp_path: Path) -> None:
        code = textwrap.dedent(
            f"""
            import logging, sys
            sys.path.insert(0, {str(ORCHESTRATOR_MODULE_DIR)!r})
            import scripts.foreman as cli
            cli.setup_logging()
            logging.getLogger(cli.foreman_engine.__name__).info("ENGINE_SENTINEL_7f3a")
            logging.getLogger("httpx").info("THIRD_PARTY_SENTINEL_7f3a")
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            env=_child_env(),
        )
        assert result.returncode == 0, result.stderr
        assert "ENGINE_SENTINEL_7f3a" in result.stderr
        assert "ENGINE_SENTINEL_7f3a" not in result.stdout
        assert "THIRD_PARTY_SENTINEL_7f3a" not in result.stderr
        assert "THIRD_PARTY_SENTINEL_7f3a" not in result.stdout
        engine_line = next(line for line in result.stderr.splitlines() if "ENGINE_SENTINEL_7f3a" in line)
        assert re.match(
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} - app\.orchestrator\.foreman - INFO - ENGINE_SENTINEL_7f3a$",
            engine_line,
        ), engine_line


# --- load_phase1_model_map -----------------------------------------------------------------------


class TestLoadPhase1ModelMap:
    def test_none_returns_none(self) -> None:
        assert foreman_cli.load_phase1_model_map(None) is None

    def test_valid_map(self, tmp_path: Path) -> None:
        path = _model_map_file(
            tmp_path, {"1": "model-a", "12": "model-b", "default": "model-d", "_comment": 1}
        )
        result = foreman_cli.load_phase1_model_map(str(path))
        assert result == {1: "model-a", 12: "model-b", "default": "model-d"}
        assert all(isinstance(k, int) for k in result if k != "default")

    def test_int_coercion_of_non_canonical_numerals(self, tmp_path: Path) -> None:
        path = _model_map_file(tmp_path, {"01": "model-a"})
        assert foreman_cli.load_phase1_model_map(str(path)) == {1: "model-a"}

    def test_missing_file(self, tmp_path: Path) -> None:
        path = tmp_path / "absent.json"
        with pytest.raises(ValueError, match=re.escape(str(path))):
            foreman_cli.load_phase1_model_map(str(path))

    def test_directory(self, tmp_path: Path) -> None:
        path = tmp_path / "a_dir"
        path.mkdir()
        with pytest.raises(ValueError, match=re.escape(str(path))):
            foreman_cli.load_phase1_model_map(str(path))

    def test_non_utf8(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.json"
        path.write_bytes(b"\xff\xfe{}")
        with pytest.raises(ValueError, match=re.escape(str(path))):
            foreman_cli.load_phase1_model_map(str(path))

    def test_malformed_json(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.json"
        path.write_text('{"1": "model-a",', encoding="utf-8")
        with pytest.raises(ValueError, match=re.escape(str(path))):
            foreman_cli.load_phase1_model_map(str(path))

    def test_non_object_root(self, tmp_path: Path) -> None:
        path = _model_map_file(tmp_path, ["model-a"])
        with pytest.raises(ValueError, match=re.escape(str(path))):
            foreman_cli.load_phase1_model_map(str(path))

    def test_non_string_value(self, tmp_path: Path) -> None:
        path = _model_map_file(tmp_path, {"1": 5})
        with pytest.raises(ValueError, match=re.escape(str(path))) as exc_info:
            foreman_cli.load_phase1_model_map(str(path))
        assert "'1'" in str(exc_info.value)

    def test_unknown_key(self, tmp_path: Path) -> None:
        path = _model_map_file(tmp_path, {"first": "model-a"})
        with pytest.raises(ValueError, match=re.escape(str(path))) as exc_info:
            foreman_cli.load_phase1_model_map(str(path))
        assert "'first'" in str(exc_info.value)


# --- parse_arguments -----------------------------------------------------------------------------


class TestParseArguments:
    def test_defaults(self) -> None:
        args = foreman_cli.parse_arguments(["--thread", THREAD, "--build", "demo"])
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

    @pytest.mark.parametrize("flag", ["--thread", "--thread-id"])
    def test_thread_aliases(self, flag: str) -> None:
        args = foreman_cli.parse_arguments([flag, THREAD, "--build", "demo"])
        assert args.thread == THREAD

    @pytest.mark.parametrize(
        "argv",
        [["--build", "demo"], ["--thread", THREAD], []],
        ids=["no-thread", "no-build", "neither"],
    )
    def test_missing_required(self, argv: list[str]) -> None:
        with pytest.raises(SystemExit) as exc_info:
            foreman_cli.parse_arguments(argv)
        assert exc_info.value.code == 2

    @pytest.mark.parametrize("flag", ["--effort", "--phase1-effort"])
    def test_effort_choices_enforced(self, flag: str) -> None:
        with pytest.raises(SystemExit) as exc_info:
            foreman_cli.parse_arguments(["--thread", THREAD, "--build", "demo", flag, "extreme"])
        assert exc_info.value.code == 2

    @pytest.mark.parametrize("level", config_loader.CLAUDE_EFFORT_LEVELS)
    def test_phase1_effort_accepts_every_level(self, level: str) -> None:
        args = foreman_cli.parse_arguments(
            ["--thread", THREAD, "--build", "demo", "--phase1-effort", level]
        )
        assert args.phase1_effort == level

    def test_effort_pair(self) -> None:
        args = foreman_cli.parse_arguments(
            ["--thread", THREAD, "--build", "demo", "--effort", "high", "--phase1-effort", "low"]
        )
        assert (args.effort, args.phase1_effort) == ("high", "low")

    def test_no_short_model_alias(self) -> None:
        with pytest.raises(SystemExit):
            foreman_cli.parse_arguments(["--thread", THREAD, "--build", "demo", "-m", "x"])

    def test_other_flags_parse(self) -> None:
        args = foreman_cli.parse_arguments(
            [
                "--thread", THREAD, "--build", "demo", "--container", "box", "--model", "m",
                "--phase1-model", "p1", "--phase1-model-map", "map.json", "--timeout", "9",
                "--dry-run",
            ]
        )
        assert (args.container, args.model, args.phase1_model, args.phase1_model_map) == (
            "box", "m", "p1", "map.json",
        )
        assert args.timeout == 9
        assert args.dry_run is True

    async def test_project_flag_refused_before_thread_check(
        self, capsys: pytest.CaptureFixture, run_foreman: AsyncMock
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            await foreman_cli.main(["--thread", "notauuid", "--project", "demo"])
        assert exc_info.value.code == 2
        assert "did you mean --build demo?" in capsys.readouterr().err
        run_foreman.assert_not_awaited()

    def test_help_lists_build_row(self, capsys: pytest.CaptureFixture) -> None:
        with pytest.raises(SystemExit) as exc_info:
            foreman_cli.parse_arguments(["--help"])
        assert exc_info.value.code == 0
        out = capsys.readouterr().out
        assert HELP_BUILD_ROW.search(out), out
        assert "--project" not in out

    def test_help_subprocess_without_pythonpath(self, tmp_path: Path) -> None:
        """The two-path bootstrap alone makes the script importable from any cwd."""
        result = subprocess.run(
            [sys.executable, str(FOREMAN_SCRIPT), "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            env=_child_env(),
        )
        assert result.returncode == 0, result.stderr
        assert HELP_BUILD_ROW.search(result.stdout), result.stdout


# --- validation and check order -----------------------------------------------------------------


class TestValidation:
    def test_valid_uuid_passes(self) -> None:
        foreman_cli.validate_thread_id(THREAD)

    def test_invalid_uuid_raises(self) -> None:
        with pytest.raises(ValueError):
            foreman_cli.validate_thread_id("notauuid")

    async def test_main_invalid_uuid_raises(self, target: Path, run_foreman: AsyncMock) -> None:
        with pytest.raises(ValueError):
            await foreman_cli.main(["--thread", "notauuid", "--build", "demo"])
        run_foreman.assert_not_awaited()

    def test_pattern_byte_identical_to_plan(self) -> None:
        assert foreman_cli._PROJECT_NAME_RE.pattern == CANONICAL_PATTERN
        assert foreman_cli._PROJECT_NAME_RE.pattern == plan_cli._PROJECT_NAME_RE.pattern

    @pytest.mark.parametrize(
        "name",
        [".", "..", "...", ".hidden", "a..b", "a/b", "a\\b", "a b", " a", "a:b", "name\n", ""],
    )
    def test_regex_rejects(self, name: str) -> None:
        assert foreman_cli._PROJECT_NAME_RE.match(name) is None

    @pytest.mark.parametrize("name", ["name", "dl-53-1", "a.b", "_x", "-x", "A_b.c-9"])
    def test_regex_accepts(self, name: str) -> None:
        assert foreman_cli._PROJECT_NAME_RE.match(name) is not None

    async def test_absent_target_exits_1(
        self, framework_root: Path, run_foreman: AsyncMock, capsys: pytest.CaptureFixture
    ) -> None:
        rc = await foreman_cli.main(["--thread", THREAD, "--build", "absent"])
        assert rc == 1
        assert "Project directory not found" in capsys.readouterr().err
        run_foreman.assert_not_awaited()

    async def test_parent_reference_passes_dir_check_then_fails_regex(
        self, framework_root: Path, run_foreman: AsyncMock
    ) -> None:
        assert (framework_root / "data" / "..").is_dir()
        with pytest.raises(ValueError, match="Invalid project name"):
            await foreman_cli.main(["--thread", THREAD, "--build", ".."])
        run_foreman.assert_not_awaited()

    async def test_existence_check_precedes_regex(
        self, framework_root: Path, run_foreman: AsyncMock, capsys: pytest.CaptureFixture
    ) -> None:
        assert foreman_cli._PROJECT_NAME_RE.match("a..b") is None
        rc = await foreman_cli.main(["--thread", THREAD, "--build", "a..b"])
        assert rc == 1
        assert "Project directory not found" in capsys.readouterr().err
        run_foreman.assert_not_awaited()


# --- run_dry_run ---------------------------------------------------------------------------------


class TestDryRun:
    def test_is_coroutine_function(self) -> None:
        assert inspect.iscoroutinefunction(foreman_cli.run_dry_run)

    async def test_logs_dry_run_line(self, target: Path, caplog: pytest.LogCaptureFixture) -> None:
        test_logger = logging.getLogger("test.foreman_cli.dry_run")
        with caplog.at_level(logging.INFO, logger=test_logger.name):
            await foreman_cli.run_dry_run(THREAD, "demo", test_logger)
        records = [
            r for r in caplog.records
            if r.name == test_logger.name and r.levelno == logging.INFO
        ]
        assert [r.getMessage() for r in records] == [f"Dry run for thread {THREAD} against {target}"]

    async def test_discover_called_with_positional_dir_and_keyword_project(
        self, target: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spy = Mock(name="discover_milestones", return_value=[])
        monkeypatch.setattr(foreman_engine, "discover_milestones", spy)
        await foreman_cli.run_dry_run(THREAD, "demo", logging.getLogger("test.cli"))
        spy.assert_called_once_with(target / ".ai" / "milestones", project_path=target)

    async def test_prints_milestone_numbers_not_positions(
        self, target: Path, capsys: pytest.CaptureFixture
    ) -> None:
        _write_milestones(target, [2, 10, 1])
        rc = await foreman_cli.run_dry_run(THREAD, "demo", logging.getLogger("test.cli"))
        assert rc == 0
        assert capsys.readouterr().out.splitlines() == [
            "Execution plan for project 'demo':",
            "  1. MILESTONE_1.md",
            "  2. MILESTONE_2.md",
            "  10. MILESTONE_10.md",
        ]

    async def test_cursor_filters_processed_milestones(
        self, target: Path, capsys: pytest.CaptureFixture
    ) -> None:
        _write_milestones(target, [1, 2, 3])
        (target / ".ai" / "foreman_state.json").write_text(
            json.dumps({"last_processed_milestone": 1}), encoding="utf-8"
        )
        await foreman_cli.run_dry_run(THREAD, "demo", logging.getLogger("test.cli"))
        assert capsys.readouterr().out.splitlines() == [
            "Execution plan for project 'demo':",
            "  2. MILESTONE_2.md",
            "  3. MILESTONE_3.md",
        ]

    async def test_main_dry_run_dispatch(
        self, target: Path, run_foreman: AsyncMock, capsys: pytest.CaptureFixture
    ) -> None:
        _write_milestones(target, [1])
        rc = await foreman_cli.main(["--thread", THREAD, "--build", "demo", "--dry-run"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "Execution plan for project 'demo':" in out
        assert "  1. MILESTONE_1.md" in out
        run_foreman.assert_not_awaited()


# --- run_execution and main forwarding ----------------------------------------------------------


class TestExecutionForwarding:
    def test_coroutine_functions(self) -> None:
        assert inspect.iscoroutinefunction(foreman_cli.main)
        assert inspect.iscoroutinefunction(foreman_cli.run_dry_run)
        assert inspect.iscoroutinefunction(foreman_cli.run_execution)

    async def test_container_none_is_forwarded_verbatim(self, run_foreman: AsyncMock) -> None:
        await foreman_cli.run_execution(
            THREAD, "demo", None, "m", 9, None, None, logging.getLogger("test.cli")
        )
        assert run_foreman.await_args.kwargs["container_name"] is None
        assert "delta-1" not in source_without_docstrings(foreman_cli.run_execution)

    async def test_source_helper_strips_docstring_only(self) -> None:
        def sample():
            """mentions delta-1"""
            return "delta-1"

        stripped = source_without_docstrings(sample)
        assert "mentions" not in stripped
        assert "delta-1" in stripped

    async def test_logs_start_and_finish_lines(
        self, run_foreman: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        run_foreman.return_value = 3
        test_logger = logging.getLogger("test.foreman_cli.exec")
        with caplog.at_level(logging.INFO, logger=test_logger.name):
            rc = await foreman_cli.run_execution(
                THREAD, "demo", "box", "m1", 9, "p1", None, test_logger,
                effort="high", phase1_effort=None,
            )
        assert rc == 3
        messages = [r.getMessage() for r in caplog.records if r.name == test_logger.name]
        assert messages == [
            f"Starting foreman for project 'demo' (thread={THREAD}, container=box, model=m1, "
            f"effort=high, phase1_effort=default, timeout=9s)",
            "Foreman finished with exit code 3",
        ]
        assert all(r.levelno == logging.INFO for r in caplog.records if r.name == test_logger.name)

    async def test_forwarded_kwargs_are_subset_of_run_foreman_signature(
        self, run_foreman: AsyncMock
    ) -> None:
        await foreman_cli.run_execution(
            THREAD, "demo", None, "m", 9, None, None, logging.getLogger("test.cli"),
            effort="low", phase1_effort="max",
        )
        assert run_foreman.await_args.args == ()
        forwarded = set(run_foreman.await_args.kwargs)
        assert "thread_id" in RUN_FOREMAN_PARAMS
        assert forwarded <= RUN_FOREMAN_PARAMS
        assert "logger" not in forwarded
        assert {"model", "timeout", "phase1_model", "phase1_model_map", "effort", "phase1_effort"} <= forwarded

    async def test_main_without_container_forwards_none(
        self, target: Path, run_foreman: AsyncMock
    ) -> None:
        await foreman_cli.main(["--thread", THREAD, "--build", "demo"])
        assert run_foreman.await_args.kwargs["container_name"] is None

    async def test_main_container_box(self, target: Path, run_foreman: AsyncMock) -> None:
        await foreman_cli.main(["--thread", THREAD, "--build", "demo", "--container", "box"])
        assert run_foreman.await_args.kwargs["container_name"] == "box"

    async def test_main_forwards_effort_flags(self, target: Path, run_foreman: AsyncMock) -> None:
        await foreman_cli.main(
            ["--thread", THREAD, "--build", "demo", "--effort", "high", "--phase1-effort", "medium"]
        )
        kwargs = run_foreman.await_args.kwargs
        assert kwargs["effort"] == "high"
        assert kwargs["phase1_effort"] == "medium"

    async def test_main_forwards_by_value_and_returns_exit_code(
        self, target: Path, run_foreman: AsyncMock, tmp_path: Path
    ) -> None:
        run_foreman.return_value = 7
        map_path = _model_map_file(tmp_path, {"1": "model-a", "_note": 1})
        assert "gate-model" != config_loader.get_default_claude_model()
        assert 9 != config_loader.get_foreman_timeout()
        rc = await foreman_cli.main(
            [
                "--thread", THREAD, "--build", "demo",
                "--phase1-model", "model-p1", "--phase1-model-map", str(map_path),
                "--model", "gate-model", "--timeout", "9",
            ]
        )
        assert rc == 7
        kwargs = run_foreman.await_args.kwargs
        assert kwargs["thread_id"] == THREAD
        assert kwargs["project_name"] == "demo"
        assert kwargs["model"] == "gate-model"
        assert kwargs["timeout"] == 9
        assert kwargs["phase1_model"] == "model-p1"
        assert kwargs["phase1_model_map"] == {1: "model-a"}
        assert kwargs["container_name"] is None

    async def test_main_logs_finish_line_to_stderr(
        self, target: Path, run_foreman: AsyncMock, capsys: pytest.CaptureFixture
    ) -> None:
        run_foreman.return_value = 7
        await foreman_cli.main(["--thread", THREAD, "--build", "demo"])
        captured = capsys.readouterr()
        assert "Foreman finished with exit code 7" in captured.err
        assert "Starting foreman for project 'demo'" in captured.err
        assert "Foreman finished" not in captured.out


# --- engine separation and facade exports -------------------------------------------------------


class TestEngineSeparationAndFacade:
    def test_engine_is_library_only(self) -> None:
        tree = ast.parse(ENGINE_SOURCE.read_text(encoding="utf-8"))
        top_level_defs = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "main" not in top_level_defs
        assert "parse_arguments" not in top_level_defs
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
                names = {o.id for o in operands if isinstance(o, ast.Name)}
                consts = {o.value for o in operands if isinstance(o, ast.Constant)}
                assert not ("__name__" in names and "__main__" in consts), ast.unparse(node)

    def test_library_only_walk_detects_main_guard(self) -> None:
        tree = ast.parse('if __name__ == "__main__":\n    pass\n')
        compares = [n for n in ast.walk(tree) if isinstance(n, ast.Compare)]
        assert compares and isinstance(compares[0].left, ast.Name)
        assert compares[0].left.id == "__name__"
        assert compares[0].comparators[0].value == "__main__"

    def test_cli_script_has_main_guard(self) -> None:
        tree = ast.parse(FOREMAN_SCRIPT.read_text(encoding="utf-8"))
        guards = [
            n for n in tree.body
            if isinstance(n, ast.If)
            and isinstance(n.test, ast.Compare)
            and isinstance(n.test.left, ast.Name)
            and n.test.left.id == "__name__"
        ]
        assert len(guards) == 1

    @pytest.mark.parametrize(
        ("name", "module"),
        [
            ("run_foreman", "app.orchestrator.foreman"),
            ("discover_milestones", "app.orchestrator.foreman"),
            ("log_event", "app.orchestrator.observability"),
            ("MILESTONE_START", "app.orchestrator.observability"),
            ("MILESTONE_END", "app.orchestrator.observability"),
        ],
    )
    def test_facade_exports(self, name: str, module: str) -> None:
        assert orchestrator_pkg._LAZY_IMPORTS[name] == module
        assert getattr(orchestrator_pkg, name) is getattr(sys.modules[module], name)

    @pytest.mark.parametrize("name", ["init_project", "start_target_runtime", "BootstrapError"])
    def test_bootstrap_exports_preserved(self, name: str) -> None:
        assert orchestrator_pkg._LAZY_IMPORTS[name] == "app.orchestrator.bootstrap"
        assert getattr(orchestrator_pkg, name) is not None

    def test_facade_import_subprocess(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from app.orchestrator import run_foreman, discover_milestones, log_event, "
                "MILESTONE_START, MILESTONE_END",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            env=dict(os.environ),
        )
        assert result.returncode == 0, result.stderr
