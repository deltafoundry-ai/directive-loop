"""Tests for the Foreman CLI wrapper (scripts/foreman.py) and the package facade."""
import ast
import asyncio
import importlib
import inspect
import json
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
import scripts.foreman as cli
import scripts.plan as plan_cli

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "foreman.py"
ENGINE = Path(__file__).resolve().parents[1] / "src" / "app" / "orchestrator" / "foreman.py"
THREAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture(autouse=True)
def isolated_logging():
    """Give every test a clean logging slate and restore the process state after."""
    root = logging.getLogger()
    engine_pkg = logging.getLogger(foreman_engine.__name__.rpartition(".")[0])
    saved = (
        list(root.handlers), root.level,
        list(cli.logger.handlers), cli.logger.level, cli.logger.propagate,
        engine_pkg.level,
    )
    root.handlers[:] = []
    cli.logger.handlers[:] = []
    try:
        yield
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        cli.logger.handlers[:] = saved[2]
        cli.logger.setLevel(saved[3])
        cli.logger.propagate = saved[4]
        engine_pkg.setLevel(saved[5])


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def demo(root):
    project = root / "data" / "demo"
    (project / ".ai" / "milestones").mkdir(parents=True)
    return project


def _run(coro):
    return asyncio.run(coro)


def _base(*extra):
    return ["--thread", THREAD, "--build", "demo", *extra]


# ---------- bootstrap / source shape ----------

def test_bootstrap_precedence_in_source():
    source = SCRIPT.read_text(encoding="utf-8")
    insert = source.index("sys.path.insert")
    dotenv = source.index("load_dotenv()")
    first_app = source.index("import app.")
    assert insert < dotenv < first_app


def test_two_path_bootstrap_present():
    source = SCRIPT.read_text(encoding="utf-8")
    assert '_HERE.parent.parent / "core" / "src"' in source
    assert '_HERE.parent / "src"' in source


def test_engine_bound_as_module_not_from_import():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "import app.orchestrator.foreman as foreman_engine" in source
    assert "from app.orchestrator.foreman import" not in source


def test_no_short_flag_m_in_source():
    assert '"-m"' not in SCRIPT.read_text(encoding="utf-8")


def test_project_name_regex_identical_to_plan():
    assert cli._PROJECT_NAME_RE.pattern == plan_cli._PROJECT_NAME_RE.pattern
    assert cli._PROJECT_NAME_RE.pattern == r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


@pytest.mark.parametrize(
    "bad", [".", "..", "...", ".hidden", "a..b", "name\n", "/", "\\", "a b", " ", "a:b", ""]
)
def test_project_name_regex_rejects(bad):
    assert cli._PROJECT_NAME_RE.match(bad) is None


@pytest.mark.parametrize("good", ["demo", "dl-57-1", "my_proj", "a.b", "A1"])
def test_project_name_regex_accepts(good):
    assert cli._PROJECT_NAME_RE.match(good) is not None


def test_module_coroutine_signatures():
    assert inspect.iscoroutinefunction(cli.main)
    assert inspect.iscoroutinefunction(cli.run_dry_run)
    assert inspect.iscoroutinefunction(cli.run_execution)


def test_run_execution_signature_shape():
    params = inspect.signature(cli.run_execution).parameters.values()
    positional = [p for p in params if p.kind is p.POSITIONAL_OR_KEYWORD]
    kwonly = [p for p in params if p.kind is p.KEYWORD_ONLY]
    assert len(positional) == 8
    assert [p.name for p in kwonly] == ["effort", "phase1_effort"]
    assert all(p.default is None for p in kwonly)


# ---------- resolver agreement (B-5 / C-009) ----------

def _cli_root_and_db(project="demo"):
    seen = {}

    def spy(milestones_dir, project_path=None):
        seen["dir"] = milestones_dir
        return []

    with patch.object(foreman_engine, "discover_milestones", side_effect=spy):
        _run(cli.run_dry_run(THREAD, project, logging.getLogger("t")))
    milestones_dir = seen["dir"]
    return milestones_dir.parents[3], milestones_dir.parents[2] / "threads.db"


def _assert_agreement(expected_root):
    cli_root, cli_db = _cli_root_and_db()
    engine_db = foreman_engine._resolve_project_root() / "data" / "threads.db"
    plan_db = plan_cli._resolve_db_path()
    assert cli_root == expected_root
    assert plan_db == engine_db == cli_db == expected_root / "data" / "threads.db"
    assert plan_db.is_absolute()


def test_resolver_agreement_framework_root(root, monkeypatch):
    monkeypatch.chdir(root)
    _assert_agreement(root)


def test_resolver_agreement_app_root(tmp_path, monkeypatch):
    monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: True)
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
    _assert_agreement(Path("/app"))


def test_resolver_agreement_cwd_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(foreman_engine, "_app_root_exists", lambda: False)
    monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
    _assert_agreement(Path.cwd())
    assert Path.cwd() == tmp_path.resolve()


# ---------- setup_logging ----------

def _setup_on_bare_root():
    """pytest keeps capture handlers on root during a test, which makes basicConfig a
    no-op; strip them so setup_logging runs as it does in a real process."""
    logging.getLogger().handlers[:] = []
    return cli.setup_logging()


def test_setup_logging_returns_module_logger():
    result = cli.setup_logging()
    assert result is cli.logger
    assert result.level == logging.INFO
    assert result.propagate is False


def test_engine_logger_enabled_for_info_and_warning():
    cli.setup_logging()
    engine_pkg = logging.getLogger(foreman_engine.__name__.rpartition(".")[0])
    assert engine_pkg.isEnabledFor(logging.INFO)
    assert engine_pkg.isEnabledFor(logging.WARNING)
    assert logging.getLogger(foreman_engine.__name__).isEnabledFor(logging.INFO)


def test_engine_package_level_is_info():
    cli.setup_logging()
    engine_pkg = foreman_engine.__name__.rpartition(".")[0]
    assert logging.getLogger(engine_pkg).level == logging.INFO


def test_root_error_and_third_party_quiet():
    _setup_on_bare_root()
    assert logging.getLogger().level == logging.ERROR
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


def test_root_and_script_handlers_stream_to_stderr():
    _setup_on_bare_root()
    root_handlers = logging.getLogger().handlers
    assert len(root_handlers) == 1 and len(cli.logger.handlers) == 1
    assert root_handlers[0].stream is sys.stderr
    assert cli.logger.handlers[0].stream is sys.stderr


def test_formatters_are_symmetric():
    _setup_on_bare_root()
    root_fmt = logging.getLogger().handlers[0].formatter
    script_fmt = cli.logger.handlers[0].formatter
    assert root_fmt._fmt == cli._LOG_FORMAT
    assert script_fmt._fmt == cli._LOG_FORMAT
    assert root_fmt.datefmt == cli._LOG_DATEFMT
    assert script_fmt.datefmt == cli._LOG_DATEFMT


def test_repeated_calls_do_not_stack_handlers():
    for _ in range(3):
        cli.setup_logging()
    assert len(cli.logger.handlers) == 1


def test_existing_null_handler_is_not_supplemented():
    existing = logging.NullHandler()
    cli.logger.addHandler(existing)
    cli.setup_logging()
    assert cli.logger.handlers == [existing]


def test_live_subprocess_engine_info_reaches_stderr(tmp_path):
    code = textwrap.dedent(
        f"""
        import importlib.util, logging
        spec = importlib.util.spec_from_file_location("foreman_cli_live", {str(SCRIPT)!r})
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.setup_logging()
        logging.getLogger("app.orchestrator.foreman").info("ENGINE-SENTINEL")
        logging.getLogger("httpx").info("THIRD-PARTY-SENTINEL")
        """
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "ENGINE-SENTINEL" in result.stderr
    assert "THIRD-PARTY-SENTINEL" not in result.stderr
    assert "ENGINE-SENTINEL" not in result.stdout


# ---------- validate_thread_id ----------

def test_validate_thread_id_accepts_uuid():
    assert cli.validate_thread_id(THREAD) is None


def test_validate_thread_id_rejects():
    with pytest.raises(ValueError, match="Invalid thread UUID: notauuid"):
        cli.validate_thread_id("notauuid")


# ---------- parse_arguments ----------

def test_defaults_with_only_required():
    args = cli.parse_arguments(_base())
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
    "argv", [["--build", "demo"], ["--thread", THREAD], []]
)
def test_missing_required_exits_2(argv):
    with pytest.raises(SystemExit) as exc:
        cli.parse_arguments(argv)
    assert exc.value.code == 2


def test_thread_id_alias():
    a = cli.parse_arguments(["--thread", THREAD, "--build", "demo"])
    b = cli.parse_arguments(["--thread-id", THREAD, "--build", "demo"])
    assert a.thread == b.thread == THREAD


@pytest.mark.parametrize("flag", ["--effort", "--phase1-effort"])
def test_bad_effort_rejected(flag):
    with pytest.raises(SystemExit) as exc:
        cli.parse_arguments(_base(flag, "extreme"))
    assert exc.value.code == 2


@pytest.mark.parametrize("level", config_loader.CLAUDE_EFFORT_LEVELS)
def test_phase1_effort_accepts_every_level(level):
    assert cli.parse_arguments(_base("--phase1-effort", level)).phase1_effort == level


def test_effort_and_phase1_effort_by_value():
    args = cli.parse_arguments(_base("--effort", "high", "--phase1-effort", "low"))
    assert (args.effort, args.phase1_effort) == ("high", "low")


def test_short_flag_m_rejected():
    with pytest.raises(SystemExit):
        cli.parse_arguments(_base("-m", "x"))


def test_help_shows_build_row(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.parse_arguments(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)
    assert "--project" not in out


def test_project_flag_rejected_before_thread_validation(root, capsys):
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
        with pytest.raises(SystemExit) as exc:
            _run(cli.main(["--thread", "notauuid", "--project", "demo"]))
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert err.rstrip("\n").endswith("did you mean --build demo?")
    rf.assert_not_awaited()


def test_project_flag_equals_form_rejected(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.parse_arguments(_base("--project=other"))
    assert exc.value.code == 2
    assert "did you mean --build other?" in capsys.readouterr().err


# ---------- load_phase1_model_map ----------

def test_map_none():
    assert cli.load_phase1_model_map(None) is None


def test_map_valid(tmp_path):
    f = tmp_path / "m.json"
    f.write_text(
        json.dumps({"1": "sonnet", "default": "haiku", "_comment": "notes", "_n": 1}),
        encoding="utf-8",
    )
    assert cli.load_phase1_model_map(str(f)) == {1: "sonnet", "default": "haiku"}


def test_map_missing_path(tmp_path):
    missing = tmp_path / "nope.json"
    with pytest.raises(ValueError, match=re.escape(str(missing))):
        cli.load_phase1_model_map(str(missing))


def test_map_directory(tmp_path):
    with pytest.raises(ValueError, match=re.escape(str(tmp_path))):
        cli.load_phase1_model_map(str(tmp_path))


def test_map_non_utf8(tmp_path):
    f = tmp_path / "bad.json"
    f.write_bytes(b"\xff\xfe{}")
    with pytest.raises(ValueError, match=re.escape(str(f))) as exc:
        cli.load_phase1_model_map(str(f))
    assert "UTF-8" in str(exc.value)


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '"str"', "7"])
def test_map_malformed_or_not_dict(tmp_path, content):
    f = tmp_path / "m.json"
    f.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(str(f))):
        cli.load_phase1_model_map(str(f))


def test_map_non_string_value(tmp_path):
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"1": 5}), encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(str(f))):
        cli.load_phase1_model_map(str(f))


def test_map_non_string_default(tmp_path):
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"default": 5}), encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(str(f))):
        cli.load_phase1_model_map(str(f))


def test_map_bad_key_names_path_and_key(tmp_path):
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"abc": "x"}), encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        cli.load_phase1_model_map(str(f))
    assert "abc" in str(exc.value)
    assert str(f) in str(exc.value)


# ---------- run_dry_run ----------

def _write_milestones(project, numbers):
    d = project / ".ai" / "milestones"
    d.mkdir(parents=True, exist_ok=True)
    for n in numbers:
        (d / f"MILESTONE_{n}.md").write_text(f"# {n}\n", encoding="utf-8")
    return d


def test_dry_run_prints_by_milestone_number(demo, capsys):
    _write_milestones(demo, [2, 10, 1])
    code = _run(cli.run_dry_run(THREAD, "demo", logging.getLogger("dry")))
    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "Execution plan for project 'demo':",
        "  1. MILESTONE_1.md",
        "  2. MILESTONE_2.md",
        "  10. MILESTONE_10.md",
    ]


def test_dry_run_uses_numbers_not_positions_with_cursor(demo, capsys):
    _write_milestones(demo, [1, 2, 3])
    foreman_engine._write_state(demo, {"last_processed_milestone": 1})
    assert foreman_engine._read_cursor(demo) == 1
    _run(cli.run_dry_run(THREAD, "demo", logging.getLogger("dry")))
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "Execution plan for project 'demo':",
        "  2. MILESTONE_2.md",
        "  3. MILESTONE_3.md",
    ]


def test_dry_run_discover_call_shape(demo):
    _write_milestones(demo, [1])
    real = foreman_engine.discover_milestones
    with patch.object(foreman_engine, "discover_milestones", side_effect=real) as spy:
        _run(cli.run_dry_run(THREAD, "demo", logging.getLogger("dry")))
    args, kwargs = spy.call_args
    assert args == (demo / ".ai" / "milestones",)
    assert kwargs == {"project_path": demo}


def test_dry_run_logs_at_info_on_passed_logger(demo, caplog):
    _write_milestones(demo, [1])
    log = logging.getLogger("dry-run-log-test")
    log.propagate = True
    with caplog.at_level(logging.INFO, logger="dry-run-log-test"):
        _run(cli.run_dry_run(THREAD, "demo", log))
    records = [r for r in caplog.records if r.name == "dry-run-log-test"]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].getMessage() == f"Dry run for thread {THREAD} against {demo}"


def test_dry_run_never_runs_foreman(demo):
    _write_milestones(demo, [1])
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
        assert _run(cli.run_dry_run(THREAD, "demo", logging.getLogger("dry"))) == 0
    rf.assert_not_awaited()


# ---------- run_execution ----------

def _strip_docstrings(source: str) -> str:
    tree = ast.parse(textwrap.dedent(source))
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


def test_run_execution_forwards_container_none_unchanged():
    log = logging.getLogger("exec")
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
        _run(cli.run_execution(THREAD, "demo", None, "m", 5, None, None, log))
    assert rf.await_args.kwargs["container_name"] is None
    assert "delta-1" not in _strip_docstrings(inspect.getsource(cli.run_execution))


def test_run_execution_forwards_exact_kwargs_and_no_logger():
    log = logging.getLogger("exec")
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=3)) as rf:
        code = _run(
            cli.run_execution(
                THREAD, "demo", "box", "m", 5, "p1", {1: "x"}, log,
                effort="high", phase1_effort="low",
            )
        )
    assert code == 3
    assert rf.await_args.args == ()
    kwargs = rf.await_args.kwargs
    assert kwargs == {
        "thread_id": THREAD, "project_name": "demo", "container_name": "box",
        "model": "m", "timeout": 5, "phase1_model": "p1", "phase1_model_map": {1: "x"},
        "effort": "high", "phase1_effort": "low",
    }
    assert set(kwargs) <= set(inspect.signature(foreman_engine.run_foreman).parameters)
    assert "logger" not in kwargs


def test_run_execution_log_lines():
    stream = []

    class _Capture(logging.Handler):
        def emit(self, record):
            stream.append((record.levelno, record.getMessage()))

    log = logging.getLogger("exec-lines")
    log.setLevel(logging.INFO)
    log.propagate = False
    log.addHandler(_Capture())
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=4)):
        _run(cli.run_execution(THREAD, "demo", "box", "mm", 9, None, None, log, effort="max"))
    assert stream == [
        (
            logging.INFO,
            f"Starting foreman for project 'demo' (thread={THREAD}, container=box, "
            "model=mm, effort=max, phase1_effort=default, timeout=9s)",
        ),
        (logging.INFO, "Foreman finished with exit code 4"),
    ]


# ---------- main ----------

def test_main_forwards_everything_by_value(demo, tmp_path):
    map_file = tmp_path / "map.json"
    map_file.write_text(json.dumps({"1": "model-a", "_note": 1}), encoding="utf-8")
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=7)) as rf:
        code = _run(
            cli.main(
                _base(
                    "--phase1-model", "model-p1", "--phase1-model-map", str(map_file),
                    "--model", "gate-model", "--timeout", "9",
                    "--effort", "high", "--phase1-effort", "medium",
                )
            )
        )
    assert code == 7
    kwargs = rf.await_args.kwargs
    assert kwargs["project_name"] == "demo"
    assert kwargs["thread_id"] == THREAD
    assert kwargs["model"] == "gate-model"
    assert kwargs["timeout"] == 9
    assert kwargs["phase1_model"] == "model-p1"
    assert kwargs["phase1_model_map"] == {1: "model-a"}
    assert kwargs["effort"] == "high"
    assert kwargs["phase1_effort"] == "medium"
    assert kwargs["container_name"] is None
    assert "logger" not in kwargs


def test_main_forwards_container_by_value(demo):
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
        _run(cli.main(_base("--container", "box")))
    assert rf.await_args.kwargs["container_name"] == "box"


def test_main_dry_run_dispatch(demo, capsys):
    _write_milestones(demo, [1])
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=9)) as rf:
        code = _run(cli.main(_base("--dry-run")))
    assert code == 0
    assert "Execution plan for project 'demo':" in capsys.readouterr().out
    rf.assert_not_awaited()


def test_main_absent_directory_exits_1(root, capsys):
    (root / "data").mkdir()
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
        code = _run(cli.main(["--thread", THREAD, "--build", "absent"]))
    assert code == 1
    err = capsys.readouterr().err
    assert "Project directory not found" in err
    assert "absent" in err
    rf.assert_not_awaited()


def test_main_existence_check_precedes_regex(root, capsys):
    (root / "data").mkdir()
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
        code = _run(cli.main(["--thread", THREAD, "--build", "a..b"]))
    assert code == 1
    assert "Project directory not found" in capsys.readouterr().err
    rf.assert_not_awaited()


def test_main_dotdot_directory_raises_value_error(root):
    (root / "data").mkdir()
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
        with pytest.raises(ValueError, match="Invalid project name: .."):
            _run(cli.main(["--thread", THREAD, "--build", ".."]))
    rf.assert_not_awaited()


def test_main_invalid_thread_raises_value_error(demo):
    with pytest.raises(ValueError, match="Invalid thread UUID"):
        _run(cli.main(["--thread", "notauuid", "--build", "demo"]))


def test_main_bad_map_raises_before_run(demo, tmp_path):
    with patch.object(foreman_engine, "run_foreman", new=AsyncMock(return_value=0)) as rf:
        with pytest.raises(ValueError, match="not found or is a directory"):
            _run(cli.main(_base("--phase1-model-map", str(tmp_path / "missing.json"))))
    rf.assert_not_awaited()


def test_script_help_via_subprocess(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert re.search(r"^  (?:-\w, )?--build(?![\w-])", result.stdout, re.MULTILINE)


# ---------- engine separation / facade ----------

def test_engine_is_library_only():
    tree = ast.parse(ENGINE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            names = [n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)]
            assert "__name__" not in names
    top = {
        n.name for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "main" not in top
    assert "parse_arguments" not in top


@pytest.mark.parametrize(
    "name",
    [
        "run_foreman", "discover_milestones", "log_event", "MILESTONE_START", "MILESTONE_END",
        "init_project", "start_target_runtime", "BlueprintValidationError", "BootstrapError",
    ],
)
def test_facade_exports_resolve(name):
    assert name in orchestrator_pkg._LAZY_IMPORTS
    assert getattr(orchestrator_pkg, name) is not None


def test_facade_export_sources():
    lazy = orchestrator_pkg._LAZY_IMPORTS
    assert lazy["run_foreman"] == "app.orchestrator.foreman"
    assert lazy["discover_milestones"] == "app.orchestrator.foreman"
    assert lazy["log_event"] == "app.orchestrator.observability"
    assert lazy["MILESTONE_START"] == "app.orchestrator.observability"
    assert lazy["MILESTONE_END"] == "app.orchestrator.observability"
    assert importlib.import_module("app.orchestrator").run_foreman is foreman_engine.run_foreman
