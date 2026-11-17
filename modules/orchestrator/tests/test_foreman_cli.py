"""Tests for the Foreman CLI wrapper (``scripts/foreman.py``)."""

import ast
import inspect
import logging
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.core.config_loader as config_loader
import app.orchestrator as orchestrator_pkg
import app.orchestrator.foreman as foreman_engine
from scripts import foreman as foreman_cli
from scripts import plan as plan_cli

SCRIPT_PATH = Path(foreman_cli.__file__).resolve()
THREAD = "11111111-2222-3333-4444-555555555555"
CANONICAL_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
ENGINE_PACKAGE = foreman_engine.__name__.rpartition(".")[0]
_REAL_RUN_FOREMAN = foreman_engine.run_foreman  # captured before any patching


@pytest.fixture(autouse=True)
def _fenced_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def target(tmp_path):
    """An existing target ``data/demo`` with an empty milestones directory."""
    milestones = tmp_path / "data" / "demo" / ".ai" / "milestones"
    milestones.mkdir(parents=True)
    return tmp_path / "data" / "demo"


@pytest.fixture
def fake_foreman():
    with patch.object(
        foreman_engine, "run_foreman", new=AsyncMock(return_value=0)
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def clean_logging():
    """Save and restore the logger state ``setup_logging`` mutates."""
    root = logging.getLogger()
    engine_pkg = logging.getLogger(ENGINE_PACKAGE)
    saved = (
        root.level,
        list(root.handlers),
        engine_pkg.level,
        foreman_cli.logger.level,
        foreman_cli.logger.propagate,
        list(foreman_cli.logger.handlers),
    )
    root.handlers = []
    foreman_cli.logger.handlers = []
    yield
    root.setLevel(saved[0])
    root.handlers = saved[1]
    engine_pkg.setLevel(saved[2])
    foreman_cli.logger.setLevel(saved[3])
    foreman_cli.logger.propagate = saved[4]
    foreman_cli.logger.handlers = saved[5]


def _fresh_setup_logging():
    """Run ``setup_logging`` against a root with no handlers.

    pytest installs its own capture handlers on root during each test phase, which
    would make ``basicConfig`` a no-op; production starts with a bare root.
    """
    logging.getLogger().handlers = []
    return foreman_cli.setup_logging()


def _argv(*extra):
    return ["--thread", THREAD, "--build", "demo", *extra]


def _write_milestones(target, numbers):
    for n in numbers:
        (target / ".ai" / "milestones" / f"MILESTONE_{n}.md").write_text("x")


class TestParseArguments:
    def test_defaults(self):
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

    @pytest.mark.parametrize(
        "argv",
        [["--build", "demo"], ["--thread", THREAD], []],
    )
    def test_missing_required_exits_2(self, argv, capsys):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(argv)
        assert excinfo.value.code == 2

    def test_thread_id_alias(self):
        args = foreman_cli.parse_arguments(["--thread-id", THREAD, "--build", "demo"])
        assert args.thread == THREAD

    @pytest.mark.parametrize("flag", ["--effort", "--phase1-effort"])
    def test_effort_choices_enforced(self, flag, capsys):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(_argv(flag, "extreme"))
        assert excinfo.value.code == 2

    def test_valid_effort_values_accepted(self):
        args = foreman_cli.parse_arguments(
            _argv("--effort", "high", "--phase1-effort", "medium")
        )
        assert (args.effort, args.phase1_effort) == ("high", "medium")

    def test_no_short_model_flag(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(_argv("-m", "test"))
        assert excinfo.value.code == 2

    def test_project_flag_is_refused_with_a_hint(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(["--thread", THREAD, "--project", "demo"])
        assert excinfo.value.code == 2
        assert "did you mean --build demo?" in capsys.readouterr().err

    def test_project_equals_form_is_refused_too(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(["--thread", THREAD, "--project=demo"])
        assert excinfo.value.code == 2
        assert "did you mean --build demo?" in capsys.readouterr().err

    def test_help_lists_build_as_a_visible_row(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            foreman_cli.parse_arguments(["--help"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)

    def test_parse_is_given_argv_verbatim(self):
        args = foreman_cli.parse_arguments(_argv("--dry-run", "--container", "box"))
        assert args.dry_run is True
        assert args.container == "box"


class TestValidateThreadId:
    def test_valid_uuid_passes(self):
        assert foreman_cli.validate_thread_id(THREAD) is None

    def test_invalid_uuid_raises(self):
        with pytest.raises(ValueError, match="Invalid thread UUID: nope"):
            foreman_cli.validate_thread_id("nope")


class TestLoadPhase1ModelMap:
    def test_none_returns_none(self):
        assert foreman_cli.load_phase1_model_map(None) is None

    def test_normalizes_keys(self, tmp_path):
        path = tmp_path / "map.json"
        path.write_text(
            '{"1": "model-a", "10": "model-b", "default": "model-d", "_note": 1}'
        )
        assert foreman_cli.load_phase1_model_map(str(path)) == {
            1: "model-a",
            10: "model-b",
            "default": "model-d",
        }

    def test_missing_path(self, tmp_path):
        missing = tmp_path / "nope.json"
        with pytest.raises(ValueError, match="nope.json"):
            foreman_cli.load_phase1_model_map(str(missing))

    def test_directory_path(self, tmp_path):
        with pytest.raises(ValueError, match=re.escape(str(tmp_path))):
            foreman_cli.load_phase1_model_map(str(tmp_path))

    def test_non_utf8(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_bytes(b"\xff\xfe{}")
        with pytest.raises(ValueError, match="bad.json"):
            foreman_cli.load_phase1_model_map(str(path))

    def test_invalid_json(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("{not json")
        with pytest.raises(ValueError, match="bad.json"):
            foreman_cli.load_phase1_model_map(str(path))

    def test_non_dict_top_level(self, tmp_path):
        path = tmp_path / "list.json"
        path.write_text('["a"]')
        with pytest.raises(ValueError, match="list.json"):
            foreman_cli.load_phase1_model_map(str(path))

    def test_non_string_value_names_key_and_path(self, tmp_path):
        path = tmp_path / "v.json"
        path.write_text('{"1": 5}')
        with pytest.raises(ValueError) as excinfo:
            foreman_cli.load_phase1_model_map(str(path))
        assert "'1'" in str(excinfo.value)
        assert "v.json" in str(excinfo.value)

    def test_bad_key_names_key_and_path(self, tmp_path):
        path = tmp_path / "k.json"
        path.write_text('{"abc": "m"}')
        with pytest.raises(ValueError) as excinfo:
            foreman_cli.load_phase1_model_map(str(path))
        assert "'abc'" in str(excinfo.value)
        assert "k.json" in str(excinfo.value)

    def test_comment_key_value_is_not_validated(self, tmp_path):
        path = tmp_path / "c.json"
        path.write_text('{"_note": {"nested": true}, "2": "m"}')
        assert foreman_cli.load_phase1_model_map(str(path)) == {2: "m"}


class TestSetupLogging:
    def test_engine_logger_enabled_for_info_and_warning(self, clean_logging):
        foreman_cli.setup_logging()
        engine = logging.getLogger(foreman_engine.__name__)
        assert engine.isEnabledFor(logging.INFO)
        assert engine.isEnabledFor(logging.WARNING)

    def test_engine_package_level_is_info(self, clean_logging):
        foreman_cli.setup_logging()
        assert logging.getLogger(ENGINE_PACKAGE).level == logging.INFO

    def test_root_is_error_and_third_party_quiet(self, clean_logging):
        _fresh_setup_logging()
        assert logging.getLogger().level == logging.ERROR
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    def test_root_and_script_handlers_stream_to_stderr(self, clean_logging):
        log = _fresh_setup_logging()
        root_handlers = logging.getLogger().handlers
        assert len(root_handlers) == 1
        assert root_handlers[0].stream is sys.stderr
        assert len(log.handlers) == 1
        assert log.handlers[0].stream is sys.stderr
        assert type(log.handlers[0]) is logging.StreamHandler

    def test_formatters_are_symmetric(self, clean_logging):
        log = _fresh_setup_logging()
        root_fmt = logging.getLogger().handlers[0].formatter
        script_fmt = log.handlers[0].formatter
        assert root_fmt._fmt == foreman_cli._LOG_FORMAT
        assert script_fmt._fmt == foreman_cli._LOG_FORMAT
        assert root_fmt.datefmt == foreman_cli._LOG_DATEFMT
        assert script_fmt.datefmt == foreman_cli._LOG_DATEFMT

    def test_repeated_calls_do_not_stack_handlers(self, clean_logging):
        for _ in range(3):
            log = foreman_cli.setup_logging()
        assert len(log.handlers) == 1

    def test_returns_module_logger_info_no_propagation(self, clean_logging):
        log = foreman_cli.setup_logging()
        assert log is foreman_cli.logger
        assert log.level == logging.INFO
        assert log.propagate is False

    def test_live_subprocess_engine_info_reaches_stderr(self, tmp_path):
        code = textwrap.dedent(
            f"""
            import importlib.util, logging, sys
            spec = importlib.util.spec_from_file_location("cli_under_test", {str(SCRIPT_PATH)!r})
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.setup_logging()
            logging.getLogger("app.orchestrator.foreman").info("ENGINE-SENTINEL")
            logging.getLogger("httpx").info("HTTPX-SENTINEL")
            """
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["DELTA_FRAMEWORK_ROOT"] = str(tmp_path)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, proc.stderr
        assert "ENGINE-SENTINEL" in proc.stderr
        assert "HTTPX-SENTINEL" not in proc.stderr
        assert "ENGINE-SENTINEL" not in proc.stdout
        assert " - app.orchestrator.foreman - INFO - ENGINE-SENTINEL" in proc.stderr


class TestScriptProcess:
    def _run(self, tmp_path, *args):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["DELTA_FRAMEWORK_ROOT"] = str(tmp_path)
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_help_exits_zero_with_build_row(self, tmp_path):
        proc = self._run(tmp_path, "--help")
        assert proc.returncode == 0, proc.stderr
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", proc.stdout, re.MULTILINE)

    def test_project_is_refused(self, tmp_path):
        proc = self._run(tmp_path, "--project", "demo")
        assert proc.returncode == 2
        assert proc.stderr.rstrip().endswith("did you mean --build demo?")

    def test_dry_run_prints_plan(self, tmp_path):
        milestones = tmp_path / "data" / "demo" / ".ai" / "milestones"
        milestones.mkdir(parents=True)
        (milestones / "MILESTONE_3.md").write_text("x")
        proc = self._run(
            tmp_path,
            "--thread",
            "00000000-0000-0000-0000-000000000000",
            "--build",
            "demo",
            "--dry-run",
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == "Execution plan for project 'demo':\n  3. MILESTONE_3.md\n"

    def test_bootstrap_is_two_path_and_loads_dotenv(self):
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        assert 'str(_HERE.parent / "src")' in source
        assert 'str(_HERE.parent.parent / "core" / "src")' in source
        assert source.index("sys.path.insert") < source.index("load_dotenv()")
        assert source.index("load_dotenv()") < source.index("import app.")
        assert "from app.orchestrator.foreman import" not in source


class TestProjectNameRegex:
    def test_canonical_pattern_matches_plan(self):
        assert foreman_cli._PROJECT_NAME_RE.pattern == CANONICAL_PATTERN
        assert foreman_cli._PROJECT_NAME_RE.pattern == plan_cli._PROJECT_NAME_RE.pattern

    @pytest.mark.parametrize(
        "name",
        [".", "..", "...", ".hidden", "a..b", "a/b", "a\\b", "a b", "a:b", "demo\n", ""],
    )
    def test_bad_names_rejected(self, name):
        assert foreman_cli._PROJECT_NAME_RE.match(name) is None

    @pytest.mark.parametrize("name", ["demo", "a.b", "a_b-c", "_x", "-x", "9"])
    def test_good_names_accepted(self, name):
        assert foreman_cli._PROJECT_NAME_RE.match(name) is not None

    def test_trailing_newline_distinguishes_z_from_dollar(self):
        assert re.match(r"^[a-z]+$", "demo\n") is not None
        assert foreman_cli._PROJECT_NAME_RE.match("demo") is not None
        assert foreman_cli._PROJECT_NAME_RE.match("demo\n") is None


class TestCheckOrder:
    async def test_absent_exits_1_without_value_error(
        self, target, fake_foreman, caplog
    ):
        rc = await foreman_cli.main(["--thread", THREAD, "--build", "absent"])
        assert rc == 1
        fake_foreman.assert_not_awaited()

    async def test_absent_message(self, target, fake_foreman, clean_logging, capsys):
        rc = await foreman_cli.main(["--thread", THREAD, "--build", "absent"])
        assert rc == 1
        assert "Project directory not found" in capsys.readouterr().err

    async def test_dotdot_exists_and_raises_value_error(self, target, fake_foreman):
        # data/.. is the framework root, which exists.
        with pytest.raises(ValueError, match=r"Invalid project name: \.\."):
            await foreman_cli.main(["--thread", THREAD, "--build", ".."])
        fake_foreman.assert_not_awaited()

    async def test_a_dotdot_b_exits_1_existence_runs_first(
        self, target, fake_foreman, clean_logging, capsys
    ):
        assert not foreman_cli._PROJECT_NAME_RE.match("a..b")
        rc = await foreman_cli.main(["--thread", THREAD, "--build", "a..b"])
        assert rc == 1
        assert "Project directory not found" in capsys.readouterr().err

    async def test_invalid_thread_raises(self, target, fake_foreman):
        with pytest.raises(ValueError, match="Invalid thread UUID"):
            await foreman_cli.main(["--thread", "nope", "--build", "demo"])


class TestDryRun:
    async def test_logs_dry_run_line_at_info(self, target):
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        log = logging.getLogger("test_foreman_cli.dry_run")
        log.setLevel(logging.INFO)
        log.propagate = False
        log.handlers = [_Capture()]
        rc = await foreman_cli.run_dry_run(THREAD, "demo", log)
        assert rc == 0
        assert [(r.levelno, r.getMessage()) for r in records] == [
            (logging.INFO, f"Dry run for thread {THREAD} against {target}")
        ]

    async def test_milestone_number_not_position(self, target, capsys):
        _write_milestones(target, [2, 10, 1])
        rc = await foreman_cli.run_dry_run(THREAD, "demo", logging.getLogger("x"))
        assert rc == 0
        assert capsys.readouterr().out == (
            "Execution plan for project 'demo':\n"
            "  1. MILESTONE_1.md\n"
            "  2. MILESTONE_2.md\n"
            "  10. MILESTONE_10.md\n"
        )

    async def test_discover_called_positionally_with_project_path_keyword(
        self, target
    ):
        with patch.object(
            foreman_engine, "discover_milestones", return_value=[]
        ) as spy:
            await foreman_cli.run_dry_run(THREAD, "demo", logging.getLogger("x"))
        spy.assert_called_once()
        args, kwargs = spy.call_args
        assert args == (target / ".ai" / "milestones",)
        assert kwargs == {"project_path": target}

    async def test_cursor_filters_the_plan(self, target, capsys):
        _write_milestones(target, [1, 2, 3])
        (target / ".ai" / "foreman_state.json").write_text(
            '{"last_processed_milestone": 1}'
        )
        await foreman_cli.run_dry_run(THREAD, "demo", logging.getLogger("x"))
        assert capsys.readouterr().out == (
            "Execution plan for project 'demo':\n"
            "  2. MILESTONE_2.md\n"
            "  3. MILESTONE_3.md\n"
        )

    async def test_main_dry_run_never_runs_the_engine(
        self, target, fake_foreman, capsys
    ):
        rc = await foreman_cli.main(_argv("--dry-run"))
        assert rc == 0
        assert "Execution plan for project 'demo':" in capsys.readouterr().out
        fake_foreman.assert_not_awaited()


class TestExecution:
    async def test_container_none_is_forwarded_verbatim(self, fake_foreman):
        rc = await foreman_cli.run_execution(
            THREAD, "demo", None, "m", 5, None, None, logging.getLogger("x")
        )
        assert rc == 0
        assert fake_foreman.await_args.kwargs["container_name"] is None

    def test_run_execution_source_has_no_default_container_name(self):
        tree = ast.parse(textwrap.dedent(inspect.getsource(foreman_cli.run_execution)))
        func = tree.body[0]
        if (
            func.body
            and isinstance(func.body[0], ast.Expr)
            and isinstance(func.body[0].value, ast.Constant)
            and isinstance(func.body[0].value.value, str)
        ):
            func.body = func.body[1:]
        assert "delta-1" not in ast.unparse(func)

    async def test_container_value_is_forwarded(self, fake_foreman):
        await foreman_cli.run_execution(
            THREAD, "demo", "box", "m", 5, None, None, logging.getLogger("x")
        )
        assert fake_foreman.await_args.kwargs["container_name"] == "box"

    async def test_logger_is_not_forwarded_and_kwargs_are_valid(self, fake_foreman):
        await foreman_cli.run_execution(
            THREAD,
            "demo",
            None,
            "m",
            5,
            "p1",
            {1: "a"},
            logging.getLogger("x"),
            effort="high",
            phase1_effort="low",
        )
        kwargs = fake_foreman.await_args.kwargs
        assert "logger" not in kwargs
        assert fake_foreman.await_args.args == ()
        params = set(inspect.signature(_REAL_RUN_FOREMAN).parameters)
        assert set(kwargs) <= params
        assert {
            "model",
            "timeout",
            "phase1_model",
            "phase1_model_map",
            "effort",
            "phase1_effort",
        } <= set(kwargs)
        assert kwargs["effort"] == "high"
        assert kwargs["phase1_effort"] == "low"

    async def test_start_and_finish_lines_and_return(self, fake_foreman):
        fake_foreman.return_value = 7
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        log = logging.getLogger("test_foreman_cli.exec")
        log.setLevel(logging.INFO)
        log.propagate = False
        log.handlers = [_Capture()]
        rc = await foreman_cli.run_execution(
            THREAD, "demo", "box", "m", 9, None, None, log, effort="high"
        )
        assert rc == 7
        assert records == [
            f"Starting foreman for project 'demo' (thread={THREAD}, container=box, "
            "model=m, effort=high, phase1_effort=default, timeout=9s)",
            "Foreman finished with exit code 7",
        ]

    def test_coroutine_functions(self):
        assert inspect.iscoroutinefunction(foreman_cli.main)
        assert inspect.iscoroutinefunction(foreman_cli.run_dry_run)
        assert inspect.iscoroutinefunction(foreman_cli.run_execution)


class TestMainForwarding:
    async def test_no_container_forwards_none(self, target, fake_foreman):
        await foreman_cli.main(_argv())
        assert fake_foreman.await_args.kwargs["container_name"] is None

    async def test_container_forwarded_by_value(self, target, fake_foreman):
        await foreman_cli.main(_argv("--container", "box"))
        assert fake_foreman.await_args.kwargs["container_name"] == "box"

    async def test_effort_flags_forwarded(self, target, fake_foreman):
        await foreman_cli.main(_argv("--effort", "high", "--phase1-effort", "medium"))
        kwargs = fake_foreman.await_args.kwargs
        assert kwargs["effort"] == "high"
        assert kwargs["phase1_effort"] == "medium"

    async def test_phase1_flags_forwarded_and_exit_code_returned(
        self, target, fake_foreman, tmp_path
    ):
        fake_foreman.return_value = 7
        map_file = tmp_path / "map.json"
        map_file.write_text('{"1": "model-a", "_note": 1}')
        rc = await foreman_cli.main(
            _argv(
                "--phase1-model",
                "model-p1",
                "--phase1-model-map",
                str(map_file),
                "--model",
                "gate-model",
                "--timeout",
                "9",
            )
        )
        assert rc == 7
        kwargs = fake_foreman.await_args.kwargs
        assert kwargs["thread_id"] == THREAD
        assert kwargs["project_name"] == "demo"
        assert kwargs["model"] == "gate-model"
        assert kwargs["timeout"] == 9
        assert kwargs["phase1_model"] == "model-p1"
        assert kwargs["phase1_model_map"] == {1: "model-a"}
        assert kwargs["container_name"] is None

    async def test_bad_model_map_fails_loud_before_engine(
        self, target, fake_foreman, tmp_path
    ):
        with pytest.raises(ValueError):
            await foreman_cli.main(
                _argv("--phase1-model-map", str(tmp_path / "missing.json"))
            )
        fake_foreman.assert_not_awaited()


class TestCrossCliResolverAgreement:
    """plan.py, the engine and the CLI wrapper must resolve the same threads.db."""

    @staticmethod
    def _cli_db_path(project_name="demo"):
        # Mirrors the CLI's derivation: root from the engine, then the milestones
        # dir <root>/data/<project>/.ai/milestones, read back via parents[2].
        root = foreman_engine._resolve_project_root()
        milestones_dir = root / "data" / project_name / ".ai" / "milestones"
        assert milestones_dir.parents[3] == root
        return milestones_dir.parents[2] / "threads.db"

    def _agree(self, expected_root):
        expected = expected_root / "data" / "threads.db"
        assert plan_cli._resolve_db_path() == expected
        assert foreman_engine._resolve_project_root() / "data" / "threads.db" == expected
        assert self._cli_db_path() == expected
        assert expected.is_absolute()

    def test_env_tier(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        self._agree(tmp_path)

    def test_app_tier(self, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: True)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        self._agree(Path("/app"))

    def test_cwd_tier(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: False)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        self._agree(tmp_path)

    async def test_cli_dry_run_uses_engine_root(self, target, capsys):
        # main() resolves through the engine, so patching the engine moves the CLI.
        with patch.object(
            foreman_engine, "_resolve_project_root", return_value=target.parents[1]
        ) as spy:
            rc = await foreman_cli.main(_argv("--dry-run"))
        assert rc == 0
        assert spy.called


class TestEngineLibraryOnly:
    def test_no_main_guard_main_or_parse_arguments(self):
        tree = ast.parse(Path(foreman_engine.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
                left = node.test.left
                assert not (isinstance(left, ast.Name) and left.id == "__name__")
        top_level = {
            n.name
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "main" not in top_level
        assert "parse_arguments" not in top_level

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
        ],
    )
    def test_facade_exports(self, name):
        assert name in orchestrator_pkg._LAZY_IMPORTS
        assert getattr(orchestrator_pkg, name) is not None
