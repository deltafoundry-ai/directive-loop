"""Tests for the init CLI (scripts/init.py), lazy package exports and script placement (M8)."""

import ast
import importlib.util
import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.orchestrator as orchestrator_pkg
import app.orchestrator.bootstrap as bootstrap

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
INIT_PATH = SCRIPTS_DIR / "init.py"
PACKAGE_INIT = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "__init__.py"

PRIOR_LAZY_IMPORT_KEYS: frozenset[str] = frozenset()

_spec = importlib.util.spec_from_file_location("init_cli_under_test", INIT_PATH)
assert _spec is not None and _spec.loader is not None
init = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(init)

LOG_START = "Initializing project %s from template %s"
LOG_RUNTIME = "Starting target runtime at %s"
LOG_UNEXPECTED = "An unexpected error occurred"
FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    """Point the engine at a temporary root so a missed patch never writes to /app/data."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


def _scripts_init_infos(caplog) -> list[str]:
    return [
        r.msg
        for r in caplog.records
        if r.name == "scripts.init" and r.levelno == logging.INFO
    ]


class TestParseArguments:
    def test_defaults(self):
        args = init.parse_arguments(["--name", "demo"])
        assert args.name == "demo"
        assert args.template == "epoch-framework"
        assert args.no_runtime is False
        assert args.source is None

    def test_flags(self):
        args = init.parse_arguments(
            ["--name", "d", "--template", "t", "--no-runtime", "--source", "/sat"]
        )
        assert (args.template, args.no_runtime, args.source) == ("t", True, "/sat")

    def test_missing_name_exits_2(self, capsys):
        with pytest.raises(SystemExit) as exc:
            init.parse_arguments([])
        assert exc.value.code == 2

    def test_no_positive_runtime_flag(self, capsys):
        with pytest.raises(SystemExit) as exc:
            init.parse_arguments(["--name", "d", "--with-runtime"])
        assert exc.value.code == 2


class TestLogging:
    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic:
            init.setup_logging()
        basic.assert_called_once_with(level=logging.INFO, format=FORMAT)

    def test_no_module_level_logging_configuration(self):
        tree = ast.parse(INIT_PATH.read_text(encoding="utf-8"))
        offenders = []
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.Call):
                    func = node.func
                    fname = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                    if fname in {"basicConfig", "setLevel", "addHandler"}:
                        offenders.append(fname)
                if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for t in targets:
                        if isinstance(t, ast.Attribute) and t.attr == "propagate":
                            offenders.append("propagate")
        assert offenders == []

    def test_logger_named_scripts_init(self):
        assert init.logger.name == "scripts.init"


class TestMainFlow:
    async def test_setup_logging_called_first(self):
        order: list[str] = []
        real_parse = init.parse_arguments

        def fake_parse(argv=None):
            order.append("parse")
            return real_parse(argv)

        with (
            patch.object(init, "setup_logging", side_effect=lambda: order.append("setup")),
            patch.object(init, "parse_arguments", side_effect=fake_parse),
            patch("app.orchestrator.bootstrap.init_project", AsyncMock(return_value=Path("/x"))),
        ):
            assert await init.main(["--name", "demo", "--no-runtime"]) == 0
        assert order == ["setup", "parse"]

    async def test_real_engine_no_runtime_in_tmp_root(self, framework_root, capsys):
        rc = await init.main(["--name", "demo", "--no-runtime"])
        assert rc == 0
        assert (framework_root / "data" / "demo").is_dir()
        out = capsys.readouterr()
        assert out.out == "Project initialized.\n"
        assert out.err == ""

    async def test_result_propagation_forwards_sentinel(self, capsys):
        sentinel = Path("/sentinel/never/produced/by/the/engine")
        start = AsyncMock()
        with (
            patch("app.orchestrator.bootstrap.init_project", AsyncMock(return_value=sentinel)),
            patch("app.orchestrator.bootstrap.start_target_runtime", start),
        ):
            assert await init.main(["--name", "demo"]) == 0
        start.assert_awaited_once()
        assert start.await_args.args[0] is sentinel
        assert capsys.readouterr().out == "Project initialized.\nRuntime active.\n"

    async def test_no_runtime_skips_runtime(self, capsys):
        start = AsyncMock()
        with (
            patch("app.orchestrator.bootstrap.init_project", AsyncMock(return_value=Path("/x"))),
            patch("app.orchestrator.bootstrap.start_target_runtime", start),
        ):
            assert await init.main(["--name", "demo", "--no-runtime"]) == 0
        start.assert_not_called()
        assert capsys.readouterr().out == "Project initialized.\n"

    async def test_parameter_forwarding(self):
        mock = AsyncMock(return_value=Path("/x"))
        with patch("app.orchestrator.bootstrap.init_project", mock):
            await init.main(["--name", "demo", "--template", "other", "--no-runtime"])
        mock.assert_awaited_once_with(name="demo", template="other", source=None)

    async def test_source_forwarding_by_value(self):
        mock = AsyncMock(return_value=Path("/x"))
        with patch("app.orchestrator.bootstrap.init_project", mock):
            await init.main(["--name", "demo", "--source", "/sat", "--no-runtime"])
        mock.assert_awaited_once_with(name="demo", template="epoch-framework", source="/sat")


class TestLoggerLines:
    async def test_normal_run_infos(self, caplog):
        caplog.set_level(logging.INFO)
        with (
            patch("app.orchestrator.bootstrap.init_project", AsyncMock(return_value=Path("/x"))),
            patch("app.orchestrator.bootstrap.start_target_runtime", AsyncMock()),
        ):
            await init.main(["--name", "demo"])
        assert _scripts_init_infos(caplog) == [LOG_START, LOG_RUNTIME]

    async def test_no_runtime_infos(self, caplog):
        caplog.set_level(logging.INFO)
        with patch("app.orchestrator.bootstrap.init_project", AsyncMock(return_value=Path("/x"))):
            await init.main(["--name", "demo", "--no-runtime"])
        assert _scripts_init_infos(caplog) == [LOG_START]

    async def test_unexpected_error_logs_exception_once(self, capsys):
        with (
            patch("app.orchestrator.bootstrap.init_project", AsyncMock(side_effect=RuntimeError("boom"))),
            patch.object(init.logger, "exception") as exc_log,
        ):
            assert await init.main(["--name", "demo"]) == 1
        exc_log.assert_called_once_with(LOG_UNEXPECTED)
        assert capsys.readouterr().err == "Error: An unexpected error occurred\n"


ERROR_ROWS = [
    (bootstrap.BlueprintValidationError("bad"), "Error: Blueprint validation failed: bad\n"),
    (bootstrap.BootstrapError("nope"), "Error: Project initialization failed: nope\n"),
    (TimeoutError(), "Error: Target runtime failed to start within timeout\n"),
    (FileNotFoundError("gone"), "Error: Required file or directory not found: gone\n"),
    (RuntimeError("boom"), "Error: An unexpected error occurred\n"),
]


class TestErrorBranches:
    @pytest.mark.parametrize("exc,expected", ERROR_ROWS, ids=lambda v: type(v).__name__ if isinstance(v, Exception) else "")
    async def test_error_rows(self, exc, expected, capsys, caplog):
        caplog.set_level(logging.INFO)
        with (
            patch("app.orchestrator.bootstrap.init_project", AsyncMock(side_effect=exc)),
            patch.object(init.logger, "error") as err_log,
            patch.object(init.logger, "exception") as exc_log,
        ):
            rc = await init.main(["--name", "demo"])
        out = capsys.readouterr()
        assert rc == 1
        assert out.out == ""
        assert out.err == expected
        err_log.assert_not_called()
        assert _scripts_init_infos(caplog) == [LOG_START]
        if type(exc) is RuntimeError:
            exc_log.assert_called_once_with(LOG_UNEXPECTED)
        else:
            exc_log.assert_not_called()

    async def test_runtime_timeout_after_init(self, capsys):
        with (
            patch("app.orchestrator.bootstrap.init_project", AsyncMock(return_value=Path("/x"))),
            patch("app.orchestrator.bootstrap.start_target_runtime", AsyncMock(side_effect=TimeoutError())),
        ):
            assert await init.main(["--name", "demo"]) == 1
        out = capsys.readouterr()
        assert "Project initialized." in out.out
        assert "Runtime active." not in out.out
        assert out.err == "Error: Target runtime failed to start within timeout\n"


class TestMainGuard:
    def test_failing_main_exits_1(self, framework_root, monkeypatch, capsys):
        (framework_root / "data" / "demo").mkdir(parents=True)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_PATH), run_name="__main__")
        assert exc.value.code == 1
        assert capsys.readouterr().err.startswith("Error: Project initialization failed:")

    def test_main_run_logs_from_scripts_init(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_PATH), run_name="__main__")
        assert exc.value.code == 0
        assert _scripts_init_infos(caplog) == [LOG_START]


class TestLazyExports:
    def test_exports_resolve(self):
        for name in ("init_project", "start_target_runtime", "BlueprintValidationError", "BootstrapError"):
            assert getattr(orchestrator_pkg, name) is getattr(bootstrap, name)

    def test_unknown_attribute_raises(self):
        with pytest.raises(AttributeError):
            orchestrator_pkg.no_such_symbol

    def test_lazy_imports_dir_and_all(self):
        lazy = orchestrator_pkg._LAZY_IMPORTS
        assert dir(orchestrator_pkg) == sorted(set(vars(orchestrator_pkg)) | set(lazy))
        assert orchestrator_pkg.__all__ == sorted(lazy)
        assert "app.orchestrator.bootstrap" in set(lazy.values())

    def test_regression_anchor(self):
        assert PRIOR_LAZY_IMPORT_KEYS.issubset(orchestrator_pkg._LAZY_IMPORTS.keys())

    def test_package_init_stdlib_only(self):
        tree = ast.parse(PACKAGE_INIT.read_text(encoding="utf-8"))
        modules = []
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                modules += [a.name for a in stmt.names]
            elif isinstance(stmt, ast.ImportFrom):
                assert stmt.level == 0
                modules.append(stmt.module or "")
        assert modules
        for mod in modules:
            assert mod.split(".")[0] in sys.stdlib_module_names, mod

    def test_getattr_never_caches(self):
        for name in orchestrator_pkg._LAZY_IMPORTS:
            getattr(orchestrator_pkg, name)
            assert name not in vars(orchestrator_pkg)

    def test_patch_at_definition_site_is_visible(self):
        sentinel = object()
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert orchestrator_pkg.init_project is sentinel
        assert orchestrator_pkg.init_project is bootstrap.init_project


class TestStructuralContract:
    @pytest.mark.parametrize("filename", ["__init__.py", "__main__.py", "init.py"])
    def test_script_entry_points_exist(self, filename):
        assert (SCRIPTS_DIR / filename).is_file()

    def test_scripts_not_under_src(self):
        assert (ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "scripts").exists() is False
