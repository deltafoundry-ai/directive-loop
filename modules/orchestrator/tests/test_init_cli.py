"""Tests for the init CLI (``scripts/init.py``), lazy package exports and §4.5 script paths."""

import ast
import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.orchestrator
from app.orchestrator import _LAZY_IMPORTS, bootstrap
from scripts import init as init_cli

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
INIT_PY = SCRIPTS_DIR / "init.py"
PACKAGE_INIT = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "__init__.py"

PRIOR_LAZY_IMPORT_KEYS = frozenset()

INIT_LINE = "Initializing project %s from template %s"
RUNTIME_LINE = "Starting target runtime at %s"
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


@pytest.fixture(autouse=True)
def _fenced_framework_root(tmp_path, monkeypatch):
    """A test whose patch misses the engine writes into tmp_path, never /app/data."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))


@pytest.fixture
def engine():
    """Patch both engine entry points on the bootstrap module (the CLI's alias target)."""
    sentinel = Path("/sentinel/project")
    with patch(
        "app.orchestrator.bootstrap.init_project", new=AsyncMock(return_value=sentinel)
    ) as init, patch(
        "app.orchestrator.bootstrap.start_target_runtime", new=AsyncMock(return_value=None)
    ) as runtime:
        yield init, runtime, sentinel


def _cli_infos(caplog):
    return [
        r.msg for r in caplog.records if r.name == "scripts.init" and r.levelno == logging.INFO
    ]


class TestMainFlow:
    async def test_setup_logging_called_first(self, engine):
        order = []
        real_parse = init_cli.parse_arguments

        def fake_parse(argv=None):
            order.append("parse")
            return real_parse(argv)

        with patch.object(
            init_cli, "setup_logging", side_effect=lambda: order.append("setup")
        ), patch.object(init_cli, "parse_arguments", side_effect=fake_parse):
            assert await init_cli.main(["--name", "demo", "--no-runtime"]) == 0
        assert order == ["setup", "parse"]

    async def test_normal_run_calls_init_and_runtime(self, engine, capsys):
        init, runtime, sentinel = engine
        assert await init_cli.main(["--name", "demo"]) == 0
        init.assert_awaited_once()
        runtime.assert_awaited_once()
        assert capsys.readouterr().out == "Project initialized.\nRuntime active.\n"

    async def test_no_runtime_flag_skips_runtime(self, engine, capsys):
        init, runtime, _ = engine
        assert await init_cli.main(["--name", "demo", "--no-runtime"]) == 0
        init.assert_awaited_once()
        runtime.assert_not_called()
        out = capsys.readouterr().out
        assert out == "Project initialized.\n"
        assert "Runtime active." not in out

    async def test_project_path_propagated_verbatim(self, engine):
        init, runtime, sentinel = engine
        await init_cli.main(["--name", "demo"])
        (passed,), kwargs = runtime.await_args
        assert passed is sentinel
        assert kwargs == {}

    async def test_real_engine_no_runtime_in_tmp_root(self, tmp_path, capsys):
        assert await init_cli.main(["--name", "demo", "--no-runtime"]) == 0
        assert (tmp_path / "data" / "demo").is_dir()
        captured = capsys.readouterr()
        assert captured.out == "Project initialized.\n"
        assert captured.err == ""

    async def test_real_engine_failure_is_reported_on_stderr(self, tmp_path, capsys):
        (tmp_path / "data" / "demo").mkdir(parents=True)
        assert await init_cli.main(["--name", "demo", "--no-runtime"]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.startswith("Error: Project initialization failed: ")


class TestArgumentParsing:
    def test_defaults(self):
        args = init_cli.parse_arguments(["--name", "demo"])
        assert args.name == "demo"
        assert args.template == "epoch-framework"
        assert args.no_runtime is False
        assert args.source is None

    def test_name_required(self):
        with pytest.raises(SystemExit) as exc:
            init_cli.parse_arguments([])
        assert exc.value.code == 2

    def test_no_runtime_flag_parsed(self):
        assert init_cli.parse_arguments(["--name", "d", "--no-runtime"]).no_runtime is True

    async def test_template_and_defaults_forwarded(self, engine):
        init, _, _ = engine
        await init_cli.main(["--name", "demo", "--template", "other", "--no-runtime"])
        init.assert_awaited_once_with(name="demo", template="other", source=None)

    async def test_source_forwarded_by_value(self, engine):
        init, _, _ = engine
        await init_cli.main(["--name", "demo", "--source", "/sat"])
        init.assert_awaited_once_with(name="demo", template="epoch-framework", source="/sat")


class TestLogging:
    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic:
            init_cli.setup_logging()
        basic.assert_called_once_with(level=logging.INFO, format=LOG_FORMAT)

    async def test_normal_run_logs_two_info_lines(self, engine, caplog):
        caplog.set_level(logging.INFO, logger="scripts.init")
        await init_cli.main(["--name", "demo"])
        assert _cli_infos(caplog) == [INIT_LINE, RUNTIME_LINE]

    async def test_no_runtime_logs_one_info_line(self, engine, caplog):
        caplog.set_level(logging.INFO, logger="scripts.init")
        await init_cli.main(["--name", "demo", "--no-runtime"])
        assert _cli_infos(caplog) == [INIT_LINE]

    async def test_unexpected_exception_logs_exception(self, engine):
        init, _, _ = engine
        init.side_effect = RuntimeError("boom")
        with patch.object(init_cli.logger, "exception") as exc_log:
            assert await init_cli.main(["--name", "demo"]) == 1
        exc_log.assert_called_once_with("An unexpected error occurred")

    async def test_unexpected_exception_record_carries_traceback(self, engine, caplog):
        init, _, _ = engine
        init.side_effect = RuntimeError("boom")
        await init_cli.main(["--name", "demo"])
        errors = [r for r in caplog.records if r.name == "scripts.init" and r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].exc_info is not None
        assert errors[0].exc_info[0] is RuntimeError

    def test_logger_bound_to_scripts_init(self, engine, caplog, monkeypatch):
        assert init_cli.logger.name == "scripts.init"
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        caplog.set_level(logging.INFO, logger="scripts.init")
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_PY), run_name="__main__")
        assert exc.value.code == 0
        assert _cli_infos(caplog) == [INIT_LINE]
        assert all(r.name != "__main__" for r in caplog.records)


class TestErrorBranches:
    async def test_runtime_timeout_after_init(self, engine, capsys):
        _, runtime, _ = engine
        runtime.side_effect = TimeoutError()
        assert await init_cli.main(["--name", "demo"]) == 1
        captured = capsys.readouterr()
        assert "Project initialized." in captured.out
        assert "Runtime active." not in captured.out
        assert captured.err == "Error: Target runtime failed to start within timeout\n"

    @pytest.mark.parametrize(
        "exc, expected_err, generic",
        [
            (bootstrap.BlueprintValidationError("bad schema"),
             "Error: Blueprint validation failed: bad schema\n", False),
            (bootstrap.BootstrapError("disk full"),
             "Error: Project initialization failed: disk full\n", False),
            (TimeoutError(),
             "Error: Target runtime failed to start within timeout\n", False),
            (FileNotFoundError("template missing"),
             "Error: Required file or directory not found: template missing\n", False),
            (RuntimeError("unexpected crash"),
             "Error: An unexpected error occurred\n", True),
        ],
    )
    async def test_error_table(self, engine, capsys, caplog, exc, expected_err, generic):
        init, runtime, _ = engine
        init.side_effect = exc
        caplog.set_level(logging.INFO, logger="scripts.init")
        with patch.object(init_cli.logger, "error") as err_log, patch.object(
            init_cli.logger, "exception"
        ) as exc_log:
            assert await init_cli.main(["--name", "demo"]) == 1
        captured = capsys.readouterr()
        assert captured.err == expected_err
        assert captured.out == ""
        err_log.assert_not_called()
        assert _cli_infos(caplog) == [INIT_LINE]
        runtime.assert_not_called()
        if generic:
            exc_log.assert_called_once_with("An unexpected error occurred")
        else:
            exc_log.assert_not_called()


class TestLazyExports:
    def test_lazy_imports_dir_and_all(self):
        assert dir(app.orchestrator) == sorted(set(vars(app.orchestrator)) | set(_LAZY_IMPORTS))
        assert app.orchestrator.__all__ == sorted(_LAZY_IMPORTS)

    def test_lazy_imports_regression_anchor(self):
        assert PRIOR_LAZY_IMPORT_KEYS.issubset(set(_LAZY_IMPORTS.keys()))
        assert {
            "init_project", "start_target_runtime", "BlueprintValidationError", "BootstrapError",
        } <= set(_LAZY_IMPORTS)

    @staticmethod
    def _non_stdlib_imports(source: str) -> list[str]:
        bad = []
        for node in ast.parse(source).body:
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [("." * node.level) + (node.module or "")]
            else:
                continue
            for mod in mods:
                if mod.split(".")[0] not in sys.stdlib_module_names:
                    bad.append(mod)
        return bad

    def test_package_init_stdlib_only(self):
        assert self._non_stdlib_imports(PACKAGE_INIT.read_text(encoding="utf-8")) == []

    def test_stdlib_checker_can_fail(self):
        source = "import os\nimport app.core\nfrom app.orchestrator import x\nfrom . import y\n"
        assert self._non_stdlib_imports(source) == ["app.core", "app.orchestrator", "."]

    def test_lazy_import_resolution(self):
        bootstrap_names = [n for n, m in _LAZY_IMPORTS.items() if m == "app.orchestrator.bootstrap"]
        assert bootstrap_names
        for name in bootstrap_names:
            assert getattr(app.orchestrator, name) is getattr(bootstrap, name)
        assert app.orchestrator.init_project is bootstrap.init_project
        assert app.orchestrator.BootstrapError is bootstrap.BootstrapError

    def test_unknown_attribute_raises(self):
        with pytest.raises(AttributeError):
            app.orchestrator.no_such_symbol

    def test_no_caching_in_namespace(self):
        for name in _LAZY_IMPORTS:
            getattr(app.orchestrator, name)
            assert name not in vars(app.orchestrator)
        sentinel = MagicMock()
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert app.orchestrator.init_project is sentinel
        assert app.orchestrator.init_project is bootstrap.init_project

    def test_lazy_imports_all_absolute(self):
        for value in _LAZY_IMPORTS.values():
            assert value.startswith("app.orchestrator.")
            assert not value.startswith(".")


class TestMainGuard:
    def test_main_guard_propagates_exit_code(self, engine, monkeypatch):
        init, _, _ = engine
        init.side_effect = bootstrap.BootstrapError("exists")
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo"])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_PY), run_name="__main__")
        assert exc.value.code == 1


class TestStructuralContract:
    @pytest.mark.parametrize("script", ["__init__.py", "__main__.py", "init.py"])
    def test_canonical_scripts_exist(self, script):
        assert (SCRIPTS_DIR / script).exists()

    def test_scripts_not_under_src(self):
        assert not (ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "scripts").exists()
