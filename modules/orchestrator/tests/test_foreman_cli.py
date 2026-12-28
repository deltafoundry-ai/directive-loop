"""Tests for scripts/foreman.py (Foreman CLI, §4.9) and the package facade (§4.10)."""
import ast
import asyncio
import importlib
import importlib.util
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.core.config_loader as config_loader
import app.orchestrator as orchestrator_pkg
import app.orchestrator.foreman as foreman_engine

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
FOREMAN_PY = SCRIPTS_DIR / "foreman.py"
PLAN_PY = SCRIPTS_DIR / "plan.py"
ENGINE_PY = Path(foreman_engine.__file__)
REAL_RUN_FOREMAN = foreman_engine.run_foreman


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cli = _load("foreman_cli", FOREMAN_PY)
plan = _load("plan_cli_for_foreman", PLAN_PY)

THREAD = str(uuid.uuid4())


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture
def clean_logging():
    """Yield a reset function giving setup_logging() a pristine root/engine/script logger.

    pytest attaches its capture handlers to root during the test call itself, after fixtures
    run, so a test calls the yielded function at its start. Everything is restored afterwards.
    """
    root = logging.getLogger()
    engine_pkg = logging.getLogger(foreman_engine.__name__.rpartition(".")[0])
    saved = (root.handlers[:], root.level, engine_pkg.level, cli.logger.handlers[:],
             cli.logger.level, cli.logger.propagate)

    def reset():
        root.handlers[:] = []
        root.setLevel(logging.WARNING)
        engine_pkg.setLevel(logging.NOTSET)
        cli.logger.handlers[:] = []

    yield reset
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    engine_pkg.setLevel(saved[2])
    cli.logger.handlers[:] = saved[3]
    cli.logger.setLevel(saved[4])
    cli.logger.propagate = saved[5]


@pytest.fixture
def records():
    """Capture what the CLI logger emits (it does not propagate to root)."""
    handler = _ListHandler()
    cli.logger.addHandler(handler)
    yield handler.messages
    cli.logger.removeHandler(handler)


@pytest.fixture
def run_foreman_mock():
    with patch("app.orchestrator.foreman.run_foreman", new_callable=AsyncMock) as mock:
        mock.return_value = 0
        yield mock


def make_project(root: Path, name: str = "demo", milestones=(), cursor=None) -> Path:
    project = root / "data" / name
    mdir = project / ".ai" / "milestones"
    mdir.mkdir(parents=True)
    for number in milestones:
        (mdir / f"MILESTONE_{number}.md").write_text(f"# {number}\n", encoding="utf-8")
    if cursor is not None:
        (project / ".ai" / "foreman_state.json").write_text(
            json.dumps({"last_processed_milestone": cursor}), encoding="utf-8"
        )
    return project


def run_main(argv):
    return asyncio.run(cli.main(argv))


# ---------------------------------------------------------------- 1. source invariants

def _first_lineno(tree, predicate):
    linenos = [n.lineno for n in ast.walk(tree) if predicate(n)]
    return min(linenos) if linenos else None


def test_bootstrap_order():
    tree = ast.parse(FOREMAN_PY.read_text(encoding="utf-8"))
    insert = _first_lineno(
        tree,
        lambda n: isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "insert"
        and ast.unparse(n.func.value) == "sys.path",
    )
    dotenv = _first_lineno(
        tree,
        lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "load_dotenv",
    )
    app_import = _first_lineno(
        tree,
        lambda n: (isinstance(n, ast.Import) and any(a.name.startswith("app.") for a in n.names))
        or (isinstance(n, ast.ImportFrom) and (n.module or "").startswith("app.")),
    )
    assert insert is not None and dotenv is not None and app_import is not None
    assert insert < dotenv < app_import


def test_bootstrap_injects_both_source_roots():
    source = FOREMAN_PY.read_text(encoding="utf-8")
    assert '_HERE.parent / "src"' in source
    assert '_HERE.parent.parent / "core" / "src"' in source


def test_engine_is_library_only():
    tree = ast.parse(ENGINE_PY.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name):
            assert node.left.id != "__name__"
    top_level = {
        n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "main" not in top_level
    assert "parse_arguments" not in top_level


def test_cli_is_coroutine_functions():
    assert inspect.iscoroutinefunction(cli.main)
    assert inspect.iscoroutinefunction(cli.run_dry_run)
    assert inspect.iscoroutinefunction(cli.run_execution)


def test_no_container_default_in_cli():
    tree = ast.parse(inspect.getsource(cli.run_execution).lstrip())
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    assert "delta-1" not in ast.unparse(tree)


def test_engine_calls_go_through_module_alias():
    source = FOREMAN_PY.read_text(encoding="utf-8")
    assert "from app.orchestrator.foreman import" not in source
    assert "import app.orchestrator.foreman as foreman_engine" in source
    assert "import app.core.config_loader as config_loader" in source


def test_script_has_module_scope_logger():
    assert cli.logger is logging.getLogger(cli.__name__)


# ---------------------------------------------------------------- 2. logging

def test_setup_logging_returns_module_logger(clean_logging):
    clean_logging()
    returned = cli.setup_logging()
    assert returned is cli.logger
    assert returned.level == logging.INFO


def test_script_logger_propagate_is_false(clean_logging):
    clean_logging()
    assert cli.setup_logging().propagate is False


def test_engine_logger_enabled_for_info_and_warning(clean_logging):
    clean_logging()
    cli.setup_logging()
    assert foreman_engine.logger.isEnabledFor(logging.INFO)
    assert foreman_engine.logger.isEnabledFor(logging.WARNING)
    assert foreman_engine.logger.getEffectiveLevel() == logging.INFO


def test_engine_package_level_is_info(clean_logging):
    clean_logging()
    cli.setup_logging()
    package = foreman_engine.__name__.rpartition(".")[0]
    assert package == "app.orchestrator"
    assert logging.getLogger(package).level == logging.INFO


def test_third_party_loggers_remain_quiet(clean_logging):
    clean_logging()
    cli.setup_logging()
    assert logging.getLogger().level == logging.ERROR
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


def test_root_and_script_handlers_stream_to_stderr(clean_logging):
    clean_logging()
    cli.setup_logging()
    root_handlers = [h for h in logging.getLogger().handlers if isinstance(h, logging.StreamHandler)]
    assert len(root_handlers) == 1
    assert root_handlers[0].stream is sys.stderr
    assert len(cli.logger.handlers) == 1
    assert cli.logger.handlers[0].stream is sys.stderr


def test_formatters_are_symmetric(clean_logging):
    clean_logging()
    cli.setup_logging()
    root_fmt = logging.getLogger().handlers[0].formatter
    script_fmt = cli.logger.handlers[0].formatter
    for formatter in (root_fmt, script_fmt):
        assert formatter._fmt == cli._LOG_FORMAT
        assert formatter.datefmt == cli._LOG_DATEFMT


def test_repeated_calls_do_not_stack_handlers(clean_logging):
    clean_logging()
    for _ in range(3):
        cli.setup_logging()
    assert len(cli.logger.handlers) == 1


def test_existing_null_handler_preserved(clean_logging):
    clean_logging()
    null = logging.NullHandler()
    cli.logger.addHandler(null)
    cli.setup_logging()
    assert cli.logger.handlers == [null]


def test_live_subprocess_engine_info_reaches_stderr(tmp_path):
    code = (
        "import importlib.util, logging, sys\n"
        f"spec = importlib.util.spec_from_file_location('foreman_live', {str(FOREMAN_PY)!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "m.setup_logging()\n"
        "m.foreman_engine.logger.info('ENGINE-SENTINEL')\n"
        "logging.getLogger('httpx').info('HTTPX-SENTINEL')\n"
        "m.logger.info('SCRIPT-SENTINEL')\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "ENGINE-SENTINEL" in result.stderr
    assert "SCRIPT-SENTINEL" in result.stderr
    assert "HTTPX-SENTINEL" not in result.stderr
    assert "ENGINE-SENTINEL" not in result.stdout
    # timestamped format on the engine line
    engine_line = next(l for l in result.stderr.splitlines() if "ENGINE-SENTINEL" in l)
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d - app\.orchestrator\.foreman - INFO - ", engine_line)


# ---------------------------------------------------------------- 3. argument parsing

def test_parse_defaults_from_config():
    args = cli.parse_arguments(["--thread", THREAD, "--build", "demo"])
    assert args.model == config_loader.get_default_claude_model()
    assert args.timeout == config_loader.get_foreman_timeout()
    assert args.effort == config_loader.get_default_claude_effort()
    assert args.container is None
    assert args.phase1_model is None
    assert args.phase1_model_map is None
    assert args.phase1_effort is None
    assert args.dry_run is False
    assert args.thread == THREAD and args.build == "demo"


def test_parse_defaults_read_config_dynamically():
    with patch.object(config_loader, "get_default_claude_model", return_value="patched-model"), \
         patch.object(config_loader, "get_foreman_timeout", return_value=4242), \
         patch.object(config_loader, "get_default_claude_effort", return_value="low"):
        args = cli.parse_arguments(["--thread", THREAD, "--build", "demo"])
    assert (args.model, args.timeout, args.effort) == ("patched-model", 4242, "low")


@pytest.mark.parametrize(
    "argv",
    [["--build", "demo"], ["--thread", THREAD], []],
    ids=["missing-thread", "missing-build", "missing-both"],
)
def test_missing_required_arguments(argv):
    with pytest.raises(SystemExit) as excinfo:
        cli.parse_arguments(argv)
    assert excinfo.value.code == 2


def test_thread_alias():
    args = cli.parse_arguments(["--thread-id", THREAD, "--build", "demo"])
    assert args.thread == THREAD


@pytest.mark.parametrize("flag", ["--effort", "--phase1-effort"])
def test_invalid_effort_levels(flag):
    with pytest.raises(SystemExit):
        cli.parse_arguments(["--thread", THREAD, "--build", "demo", flag, "extreme"])


@pytest.mark.parametrize("level", config_loader.CLAUDE_EFFORT_LEVELS)
def test_all_claude_effort_levels_accepted(level):
    args = cli.parse_arguments(
        ["--thread", THREAD, "--build", "demo", "--effort", "high", "--phase1-effort", level]
    )
    assert args.phase1_effort == level
    args = cli.parse_arguments(
        ["--thread", THREAD, "--build", "demo", "--effort", level, "--phase1-effort", "low"]
    )
    assert (args.effort, args.phase1_effort) == (level, "low")


def test_no_short_m_alias():
    with pytest.raises(SystemExit) as excinfo:
        cli.parse_arguments(["--thread", THREAD, "--build", "demo", "-m", "model-name"])
    assert excinfo.value.code == 2


def test_refusal_of_project_flag(capsys, run_foreman_mock):
    with pytest.raises(SystemExit) as excinfo:
        run_main(["--thread", "notauuid", "--project", "demo"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "did you mean --build demo?" in err
    run_foreman_mock.assert_not_awaited()


def test_refusal_of_project_equals_form(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.parse_arguments(["--thread", THREAD, "--project=demo"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "did you mean --build demo?" in err
    assert "unrecognized option --project" in err


def test_help_shows_visible_build(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.parse_arguments(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)
    assert "--project" not in out
    assert "--thread-id" in out


@pytest.mark.parametrize(
    "name",
    ["..", ".", "...", ".hidden", "a..b", "name\n", "foo/bar", "foo\\bar", "foo:bar", "foo bar"],
)
def test_project_name_regex_negative_cases(name):
    assert cli._PROJECT_NAME_RE.match(name) is None


@pytest.mark.parametrize("name", ["demo", "dl-58-1", "a.b", "A_b-c", "x"])
def test_project_name_regex_positive_cases(name):
    assert cli._PROJECT_NAME_RE.match(name) is not None


def test_project_name_regex_canonical_form():
    assert cli._PROJECT_NAME_RE.pattern == plan._PROJECT_NAME_RE.pattern
    assert cli._PROJECT_NAME_RE.pattern == r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


# ---------------------------------------------------------------- 4. model map loader

def test_none_path_returns_none():
    assert cli.load_phase1_model_map(None) is None


def test_missing_file_raises_value_error(tmp_path):
    path = tmp_path / "nope.json"
    with pytest.raises(ValueError, match=re.escape(str(path))):
        cli.load_phase1_model_map(str(path))


def test_directory_path_raises_value_error(tmp_path):
    with pytest.raises(ValueError, match=re.escape(str(tmp_path))):
        cli.load_phase1_model_map(str(tmp_path))


def test_non_utf8_raises_value_error(tmp_path):
    path = tmp_path / "map.json"
    path.write_bytes(b"\xff\xfe{}")
    with pytest.raises(ValueError, match=re.escape(str(path))) as excinfo:
        cli.load_phase1_model_map(str(path))
    assert "UTF-8" in str(excinfo.value)


def test_malformed_json_raises_value_error(tmp_path):
    path = tmp_path / "map.json"
    path.write_text("{not-json}", encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(str(path))):
        cli.load_phase1_model_map(str(path))


@pytest.mark.parametrize("content", ["[1, 2]", '"text"'])
def test_non_object_top_level_raises_value_error(tmp_path, content):
    path = tmp_path / "map.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(str(path))):
        cli.load_phase1_model_map(str(path))


def test_non_string_value_raises_value_error(tmp_path):
    path = tmp_path / "map.json"
    path.write_text('{"1": 5}', encoding="utf-8")
    with pytest.raises(ValueError) as excinfo:
        cli.load_phase1_model_map(str(path))
    assert "'1'" in str(excinfo.value) and str(path) in str(excinfo.value)


def test_invalid_key_raises_value_error(tmp_path):
    path = tmp_path / "map.json"
    path.write_text('{"foo": "sonnet"}', encoding="utf-8")
    with pytest.raises(ValueError) as excinfo:
        cli.load_phase1_model_map(str(path))
    assert "'foo'" in str(excinfo.value) and str(path) in str(excinfo.value)


def test_comment_keys_skipped_before_value_validation(tmp_path):
    path = tmp_path / "map.json"
    path.write_text('{"_note": 1, "2": "m"}', encoding="utf-8")
    assert cli.load_phase1_model_map(str(path)) == {2: "m"}


def test_valid_model_map(tmp_path):
    path = tmp_path / "map.json"
    path.write_text('{"1": "sonnet", "default": "haiku", "_comment": "note"}', encoding="utf-8")
    result = cli.load_phase1_model_map(str(path))
    assert result == {1: "sonnet", "default": "haiku"}
    assert isinstance(next(k for k in result if k != "default"), int)


# ---------------------------------------------------------------- 5. check order and dispatch

def test_validate_thread_id():
    assert cli.validate_thread_id(THREAD) is None
    with pytest.raises(ValueError, match="Invalid thread UUID: nope"):
        cli.validate_thread_id("nope")


def test_directory_check_precedes_regex_absent(records, run_foreman_mock):
    assert run_main(["--thread", THREAD, "--build", "absent"]) == 1
    assert any("Project directory not found" in m for m in records)
    run_foreman_mock.assert_not_awaited()


def test_directory_check_precedes_regex_dotdot(framework_root, run_foreman_mock):
    # data/.. is the framework root, which exists, so only the regex can refuse it.
    with pytest.raises(ValueError, match="Invalid project name"):
        run_main(["--thread", THREAD, "--build", ".."])
    run_foreman_mock.assert_not_awaited()


def test_directory_check_precedes_regex_a_dotdot_b(records, run_foreman_mock):
    # Fails the regex AND names no directory: only the existence-first order exits 1.
    assert run_main(["--thread", THREAD, "--build", "a..b"]) == 1
    assert any("Project directory not found" in m for m in records)
    run_foreman_mock.assert_not_awaited()


def test_invalid_thread_uuid(framework_root, run_foreman_mock):
    make_project(framework_root)
    with pytest.raises(ValueError, match="Invalid thread UUID"):
        run_main(["--thread", "not-a-uuid", "--build", "demo"])
    run_foreman_mock.assert_not_awaited()


def test_dry_run_dispatch(framework_root, run_foreman_mock, capsys, records):
    make_project(framework_root, milestones=(2, 10, 1))
    assert run_main(["--thread", THREAD, "--build", "demo", "--dry-run"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "Execution plan for project 'demo':",
        "  1. MILESTONE_1.md",
        "  2. MILESTONE_2.md",
        "  10. MILESTONE_10.md",
    ]
    target = framework_root / "data" / "demo"
    assert f"Dry run for thread {THREAD} against {target}" in records
    run_foreman_mock.assert_not_awaited()


def test_dry_run_discover_milestones_call_shape(framework_root):
    target = make_project(framework_root, milestones=(1,))
    with patch("app.orchestrator.foreman.discover_milestones", return_value=[]) as spy:
        asyncio.run(cli.run_dry_run(THREAD, "demo", logging.getLogger("spy")))
    spy.assert_called_once_with(target / ".ai" / "milestones", project_path=target)


def test_dry_run_respects_cursor(framework_root, capsys):
    make_project(framework_root, milestones=(1, 2, 3), cursor=1)
    asyncio.run(cli.run_dry_run(THREAD, "demo", logging.getLogger("spy")))
    assert capsys.readouterr().out.splitlines() == [
        "Execution plan for project 'demo':",
        "  2. MILESTONE_2.md",
        "  3. MILESTONE_3.md",
    ]


def test_run_dry_run_logs_info_on_given_logger(framework_root):
    target = make_project(framework_root)
    handler = _ListHandler()
    own = logging.getLogger("dry-run-own")
    own.setLevel(logging.INFO)
    own.propagate = False
    own.addHandler(handler)
    try:
        assert asyncio.run(cli.run_dry_run(THREAD, "demo", own)) == 0
    finally:
        own.removeHandler(handler)
    assert handler.messages == [f"Dry run for thread {THREAD} against {target}"]


def test_run_execution_logging_and_forwarding(run_foreman_mock):
    run_foreman_mock.return_value = 2
    handler = _ListHandler()
    own = logging.getLogger("exec-own")
    own.setLevel(logging.INFO)
    own.propagate = False
    own.addHandler(handler)
    try:
        result = asyncio.run(
            cli.run_execution(
                THREAD, "demo", "box", "m", 9, "p1", {1: "a"}, own,
                effort="high", phase1_effort="low",
            )
        )
    finally:
        own.removeHandler(handler)
    assert result == 2
    assert handler.messages[0] == (
        f"Starting foreman for project 'demo' (thread={THREAD}, container=box, model=m, "
        "effort=high, phase1_effort=low, timeout=9s)"
    )
    assert handler.messages[-1] == "Foreman finished with exit code 2"
    run_foreman_mock.assert_awaited_once_with(
        thread_id=THREAD, project_name="demo", container_name="box", model="m", timeout=9,
        phase1_model="p1", phase1_model_map={1: "a"}, effort="high", phase1_effort="low",
    )


def test_run_execution_startup_line_defaults(run_foreman_mock):
    handler = _ListHandler()
    own = logging.getLogger("exec-own-defaults")
    own.setLevel(logging.INFO)
    own.propagate = False
    own.addHandler(handler)
    try:
        asyncio.run(cli.run_execution(THREAD, "demo", None, "m", 5, None, None, own))
    finally:
        own.removeHandler(handler)
    assert "container=None" in handler.messages[0]
    assert "effort=default, phase1_effort=default, timeout=5s)" in handler.messages[0]


def test_cli_to_engine_kwargs_are_a_subset(run_foreman_mock):
    asyncio.run(
        cli.run_execution(THREAD, "demo", None, "m", 5, "p1", {1: "a"}, logging.getLogger("x"))
    )
    forwarded = set(run_foreman_mock.await_args.kwargs)
    engine_parameters = set(inspect.signature(REAL_RUN_FOREMAN).parameters)
    assert forwarded <= engine_parameters
    assert "logger" not in forwarded
    assert {"model", "timeout", "phase1_model", "phase1_model_map"} <= forwarded
    assert run_foreman_mock.await_args.kwargs["container_name"] is None


def test_main_forwards_container_unchanged_none(framework_root, run_foreman_mock):
    make_project(framework_root)
    assert run_main(["--thread", THREAD, "--build", "demo"]) == 0
    assert run_foreman_mock.await_args.kwargs["container_name"] is None


def test_main_forwards_container_box(framework_root, run_foreman_mock):
    make_project(framework_root)
    run_main(["--thread", THREAD, "--build", "demo", "--container", "box"])
    assert run_foreman_mock.await_args.kwargs["container_name"] == "box"


def test_main_forwards_effort_flags(framework_root, run_foreman_mock):
    make_project(framework_root)
    run_main(["--thread", THREAD, "--build", "demo", "--effort", "high", "--phase1-effort", "medium"])
    kwargs = run_foreman_mock.await_args.kwargs
    assert kwargs["effort"] == "high"
    assert kwargs["phase1_effort"] == "medium"


def test_main_forwards_values_and_returns_exit_code(framework_root, run_foreman_mock, tmp_path):
    make_project(framework_root)
    map_file = tmp_path / "map.json"
    map_file.write_text('{"1": "model-a", "_note": 1}', encoding="utf-8")
    run_foreman_mock.return_value = 7
    result = run_main([
        "--thread", THREAD, "--build", "demo",
        "--phase1-model", "model-p1", "--phase1-model-map", str(map_file),
        "--model", "gate-model", "--timeout", "9",
    ])
    assert result == 7
    kwargs = run_foreman_mock.await_args.kwargs
    assert kwargs["thread_id"] == THREAD
    assert kwargs["project_name"] == "demo"
    assert kwargs["model"] == "gate-model"
    assert kwargs["timeout"] == 9
    assert kwargs["phase1_model"] == "model-p1"
    assert kwargs["phase1_model_map"] == {1: "model-a"}
    assert kwargs["container_name"] is None


def test_main_bad_model_map_raises_before_dispatch(framework_root, run_foreman_mock, tmp_path):
    make_project(framework_root)
    with pytest.raises(ValueError, match="not found"):
        run_main(["--thread", THREAD, "--build", "demo", "--phase1-model-map", str(tmp_path / "x.json")])
    run_foreman_mock.assert_not_awaited()


# ---------------------------------------------------------------- 6. cross-CLI resolver agreement

def _assert_agreement(root_expected: Path | None = None):
    plan_db = plan._resolve_db_path()
    engine_db = foreman_engine._resolve_project_root() / "data" / "threads.db"
    seen: list[Path] = []

    def spy(milestones_dir, project_path=None):
        seen.append(Path(milestones_dir))
        return []

    with patch("app.orchestrator.foreman.discover_milestones", side_effect=spy):
        asyncio.run(cli.run_dry_run(THREAD, "proj", logging.getLogger("agree")))
    assert len(seen) == 1
    milestones_dir = seen[0]
    assert milestones_dir == milestones_dir.parents[3] / "data" / "proj" / ".ai" / "milestones"
    cli_db = milestones_dir.parents[2] / "threads.db"
    assert plan_db == engine_db == cli_db
    assert plan_db.is_absolute()
    if root_expected is not None:
        assert milestones_dir.parents[3] == root_expected


def test_cross_cli_resolver_agreement_env_root(framework_root):
    _assert_agreement(framework_root)


def test_cross_cli_resolver_agreement_app_root(tmp_path, monkeypatch):
    monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    with patch.object(plan, "_app_root_exists", return_value=True), \
         patch.object(foreman_engine, "_app_root_exists", return_value=True):
        _assert_agreement(Path("/app"))


def test_cross_cli_resolver_agreement_cwd_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    with patch.object(plan, "_app_root_exists", return_value=False), \
         patch.object(foreman_engine, "_app_root_exists", return_value=False):
        _assert_agreement(Path.cwd())


# ---------------------------------------------------------------- 7. facade exports

FACADE_EXPORTS = {
    "run_foreman": "app.orchestrator.foreman",
    "discover_milestones": "app.orchestrator.foreman",
    "log_event": "app.orchestrator.observability",
    "MILESTONE_START": "app.orchestrator.observability",
    "MILESTONE_END": "app.orchestrator.observability",
}


@pytest.mark.parametrize("name,module", sorted(FACADE_EXPORTS.items()))
def test_facade_lazy_imports_resolve(name, module):
    assert orchestrator_pkg._LAZY_IMPORTS[name] == module
    assert hasattr(orchestrator_pkg, name)
    assert getattr(orchestrator_pkg, name) is getattr(importlib.import_module(module), name)


def test_facade_import_statement_and_earlier_exports():
    from app.orchestrator import (  # noqa: F401
        MILESTONE_END, MILESTONE_START, discover_milestones, log_event, run_foreman,
    )
    for name in ("init_project", "start_target_runtime", "BootstrapError"):
        assert name in orchestrator_pkg._LAZY_IMPORTS
        assert getattr(orchestrator_pkg, name) is not None
