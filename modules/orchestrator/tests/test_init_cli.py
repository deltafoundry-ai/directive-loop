"""Tests for scripts/init.py, the lazy package exports and the structural contract (§4.3, §4.4.1, §4.5)."""
import ast
import importlib.util
import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.orchestrator
import app.orchestrator.bootstrap as bootstrap
from app.orchestrator.bootstrap import BlueprintValidationError, BootstrapError

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
INIT_PY = SCRIPTS_DIR / "init.py"
PACKAGE_INIT = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "__init__.py"

PRIOR_LAZY_IMPORT_KEYS = frozenset()
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
INIT_MSG = "Initializing project %s from template %s"
RUNTIME_MSG = "Starting target runtime at %s"


def _load_init():
    spec = importlib.util.spec_from_file_location("init_cli_under_test", INIT_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


init_cli = _load_init()


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def engine():
    """Patch both engine functions on the bootstrap module."""
    with patch.object(
        bootstrap, "init_project", new=AsyncMock(return_value=Path("/sentinel/demo"))
    ) as init_mock, patch.object(
        bootstrap, "start_target_runtime", new=AsyncMock(return_value=None)
    ) as start_mock:
        yield init_mock, start_mock


def _info_messages(caplog):
    return [
        r.msg
        for r in caplog.records
        if r.name == "scripts.init" and r.levelno == logging.INFO
    ]


def _toplevel_nodes(tree):
    """Yield every AST node reachable from top-level statements, excluding def/class bodies."""
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from ast.walk(stmt)


class TestStructuralContract:
    def test_scripts_not_under_src(self):
        assert not (
            ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "scripts"
        ).exists()

    def test_entry_points_exist(self):
        assert (SCRIPTS_DIR / "__init__.py").exists()
        assert (SCRIPTS_DIR / "__main__.py").exists()
        assert (SCRIPTS_DIR / "init.py").exists()


class TestLazyExports:
    def test_package_init_stdlib_only(self):
        tree = ast.parse(PACKAGE_INIT.read_text(encoding="utf-8"))
        imported = []
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                imported += [a.name for a in stmt.names]
            elif isinstance(stmt, ast.ImportFrom):
                assert stmt.level == 0
                imported.append(stmt.module)
        assert imported, "expected at least one import"
        for name in imported:
            root = name.split(".")[0]
            assert root != "app"
            assert root in sys.stdlib_module_names

    def test_lazy_imports_dir_and_all(self):
        pkg = app.orchestrator
        assert dir(pkg) == sorted(set(vars(pkg)) | set(pkg._LAZY_IMPORTS))
        assert pkg.__all__ == sorted(pkg._LAZY_IMPORTS)
        assert PRIOR_LAZY_IMPORT_KEYS <= set(pkg._LAZY_IMPORTS.keys())
        assert {
            "init_project",
            "start_target_runtime",
            "BlueprintValidationError",
            "BootstrapError",
        } <= set(pkg._LAZY_IMPORTS)

    def test_lazy_values_are_absolute_paths(self):
        for value in app.orchestrator._LAZY_IMPORTS.values():
            assert value.startswith("app.orchestrator.")
        for key in (
            "init_project",
            "start_target_runtime",
            "BlueprintValidationError",
            "BootstrapError",
        ):
            assert app.orchestrator._LAZY_IMPORTS[key] == "app.orchestrator.bootstrap"

    def test_exports_resolve_to_bootstrap_symbols(self):
        pkg = app.orchestrator
        assert pkg.init_project is bootstrap.init_project
        assert pkg.start_target_runtime is bootstrap.start_target_runtime
        assert pkg.BlueprintValidationError is BlueprintValidationError
        assert pkg.BootstrapError is BootstrapError

    def test_unknown_attribute_raises(self):
        with pytest.raises(AttributeError, match="no_such_symbol"):
            app.orchestrator.no_such_symbol

    def test_no_caching_and_mocks_visible(self):
        pkg = app.orchestrator
        for key in pkg._LAZY_IMPORTS:
            getattr(pkg, key)
            assert key not in vars(pkg)
        original = bootstrap.init_project
        sentinel = object()
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert pkg.init_project is sentinel
        assert pkg.init_project is original
        assert "init_project" not in vars(pkg)


class TestLogging:
    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic:
            init_cli.setup_logging()
        basic.assert_called_once_with(level=logging.INFO, format=LOG_FORMAT)

    def test_no_module_scope_logging_configuration(self):
        tree = ast.parse(INIT_PY.read_text(encoding="utf-8"))
        banned = {"basicConfig", "setLevel", "addHandler"}
        for node in _toplevel_nodes(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                assert name not in banned, f"module-scope call to {name}"
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            for t in targets:
                assert not (isinstance(t, ast.Attribute) and t.attr == "propagate")

    def test_logger_binding_literal(self):
        assert init_cli.logger.name == "scripts.init"
        assert 'logging.getLogger("scripts.init")' in INIT_PY.read_text(encoding="utf-8")

    async def test_normal_run_logs_two_info_lines(self, engine, caplog):
        caplog.set_level(logging.INFO)
        assert await init_cli.main(["--name", "demo"]) == 0
        assert _info_messages(caplog) == [INIT_MSG, RUNTIME_MSG]

    async def test_no_runtime_logs_one_info_line(self, engine, caplog):
        caplog.set_level(logging.INFO)
        assert await init_cli.main(["--name", "demo", "--no-runtime"]) == 0
        assert _info_messages(caplog) == [INIT_MSG]

    async def test_unexpected_exception_logs_exception(self, engine):
        init_mock, _ = engine
        init_mock.side_effect = RuntimeError("crash")
        with patch.object(init_cli.logger, "exception") as exc_log:
            assert await init_cli.main(["--name", "demo"]) == 1
        exc_log.assert_called_once_with("An unexpected error occurred")

    def test_main_guard_logger_is_scripts_init(self, engine, caplog, monkeypatch):
        caplog.set_level(logging.INFO)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_PY), run_name="__main__")
        assert exc.value.code == 0
        records = [r for r in caplog.records if r.msg == INIT_MSG]
        assert len(records) == 1
        assert records[0].name == "scripts.init"


class TestParseArguments:
    def test_defaults(self):
        args = init_cli.parse_arguments(["--name", "demo"])
        assert args.name == "demo"
        assert args.template == "epoch-framework"
        assert args.no_runtime is False
        assert args.source is None

    def test_all_flags(self):
        args = init_cli.parse_arguments(
            ["--name", "d", "--template", "t", "--no-runtime", "--source", "/s"]
        )
        assert (args.template, args.no_runtime, args.source) == ("t", True, "/s")

    def test_missing_name_exits_2(self, capsys):
        with pytest.raises(SystemExit) as exc:
            init_cli.parse_arguments([])
        assert exc.value.code == 2

    def test_no_with_runtime_flag(self):
        with pytest.raises(SystemExit) as exc:
            init_cli.parse_arguments(["--name", "d", "--with-runtime"])
        assert exc.value.code == 2

    def test_canonical_signatures(self):
        tree = ast.parse(INIT_PY.read_text(encoding="utf-8"))
        found = {}
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in (
                "main",
                "parse_arguments",
            ):
                found[stmt.name] = stmt
        assert isinstance(found["main"], ast.AsyncFunctionDef)
        assert isinstance(found["parse_arguments"], ast.FunctionDef)
        for fn in found.values():
            assert fn.args.args[0].arg == "argv"
            default = fn.args.defaults[0]
            assert isinstance(default, ast.Constant) and default.value is None


class TestMainFlow:
    async def test_setup_logging_called_first(self):
        order = []

        def fake_setup():
            order.append("setup")

        def fake_parse(argv=None):
            order.append("parse")
            raise SystemExit(0)

        with patch.object(init_cli, "setup_logging", fake_setup), patch.object(
            init_cli, "parse_arguments", fake_parse
        ):
            with pytest.raises(SystemExit):
                await init_cli.main(["--name", "demo"])
        assert order == ["setup", "parse"]

    async def test_template_and_no_runtime_forwarded(self, engine, capsys):
        init_mock, start_mock = engine
        rc = await init_cli.main(["--name", "demo", "--template", "other", "--no-runtime"])
        assert rc == 0
        init_mock.assert_awaited_once_with(name="demo", template="other", source=None)
        start_mock.assert_not_awaited()
        assert capsys.readouterr().out == "Project initialized.\n"

    async def test_source_forwarded_by_value(self, engine, capsys):
        init_mock, _ = engine
        assert await init_cli.main(["--name", "demo", "--source", "/sat"]) == 0
        init_mock.assert_awaited_once_with(
            name="demo", template="epoch-framework", source="/sat"
        )
        assert capsys.readouterr().out == "Project initialized.\nRuntime active.\n"

    async def test_sentinel_path_propagation(self, engine):
        init_mock, start_mock = engine
        sentinel = Path("/never/produced/by/engine")
        init_mock.return_value = sentinel
        assert await init_cli.main(["--name", "demo"]) == 0
        start_mock.assert_awaited_once()
        assert start_mock.await_args.args[0] is sentinel

    def test_main_guard_exits_with_main_return_code(self, monkeypatch, framework_root):
        (framework_root / "data" / "demo").mkdir(parents=True)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_PY), run_name="__main__")
        assert exc.value.code == 1

    def test_main_guard_source_text(self):
        assert "sys.exit(asyncio.run(main()))" in INIT_PY.read_text(encoding="utf-8")

    async def test_real_engine_no_runtime_in_tmp_root(self, framework_root, capsys):
        rc = await init_cli.main(["--name", "demo", "--no-runtime"])
        assert rc == 0
        target = framework_root / "data" / "demo"
        assert target.is_dir()
        assert (target / ".env").is_file()
        assert capsys.readouterr().out == "Project initialized.\n"


class TestErrorBranches:
    async def test_runtime_timeout_after_init(self, engine, capsys):
        _, start_mock = engine
        start_mock.side_effect = TimeoutError()
        assert await init_cli.main(["--name", "demo"]) == 1
        captured = capsys.readouterr()
        assert "Project initialized." in captured.out
        assert "Runtime active." not in captured.out
        assert captured.err == "Error: Target runtime failed to start within timeout\n"

    @pytest.mark.parametrize(
        "exc, expected_err, generic",
        [
            (BlueprintValidationError("syntax error"),
             "Error: Blueprint validation failed: syntax error\n", False),
            (BootstrapError("disk full"),
             "Error: Project initialization failed: disk full\n", False),
            (TimeoutError(),
             "Error: Target runtime failed to start within timeout\n", False),
            (FileNotFoundError("missing file"),
             "Error: Required file or directory not found: missing file\n", False),
            (RuntimeError("crash"),
             "Error: An unexpected error occurred\n", True),
        ],
    )
    async def test_error_table(self, engine, capsys, caplog, exc, expected_err, generic):
        init_mock, start_mock = engine
        init_mock.side_effect = exc
        caplog.set_level(logging.INFO)
        # exception() is replaced by a mock so its internal call to error() is not counted.
        with patch.object(init_cli.logger, "error") as err_log, patch.object(
            init_cli.logger, "exception"
        ) as exc_log:
            rc = await init_cli.main(["--name", "demo"])
        assert rc == 1
        captured = capsys.readouterr()
        assert captured.err == expected_err
        assert captured.out == ""
        err_log.assert_not_called()
        assert _info_messages(caplog) == [INIT_MSG]
        start_mock.assert_not_awaited()
        if generic:
            exc_log.assert_called_once_with("An unexpected error occurred")
        else:
            exc_log.assert_not_called()
