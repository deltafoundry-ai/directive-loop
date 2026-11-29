"""Tests for the init CLI (``scripts/init.py``), the lazy ``app.orchestrator`` package exports and
the SD-02 structural contract.

Every test runs with ``DELTA_FRAMEWORK_ROOT`` pointed at its own ``tmp_path`` (the autouse
``_fenced_framework_root`` fixture), so a test whose patch misses the engine writes into the
temporary root and never into the live ``/app/data``.
"""
import argparse
import ast
import logging
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

import app.orchestrator
import app.orchestrator.bootstrap as bootstrap
import scripts.init as init_cli

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
INIT_SCRIPT = SCRIPTS_DIR / "init.py"
PACKAGE_INIT = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "__init__.py"

LOGGER_NAME = "scripts.init"
INIT_MSG = "Initializing project %s from template %s"
RUNTIME_MSG = "Starting target runtime at %s"
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

PRIOR_LAZY_IMPORT_KEYS: frozenset = frozenset()
NEW_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
}


@pytest.fixture(autouse=True)
def _fenced_framework_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


def _info_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.msg for r in caplog.records if r.name == LOGGER_NAME and r.levelno == logging.INFO]


@pytest.fixture
def engine(tmp_path: Path):
    """Patch both engine functions; ``init_project`` returns a path under the temporary root."""
    project_path = tmp_path / "data" / "demo"
    with patch.object(bootstrap, "init_project", new=AsyncMock(return_value=project_path)) as init_mock, \
            patch.object(bootstrap, "start_target_runtime", new=AsyncMock(return_value=None)) as runtime_mock:
        yield init_mock, runtime_mock, project_path


class TestParseArguments:
    def test_defaults(self) -> None:
        args = init_cli.parse_arguments(["--name", "demo"])
        assert args.name == "demo"
        assert args.template == "epoch-framework"
        assert args.no_runtime is False
        assert args.source is None

    def test_missing_name_exits_2(self) -> None:
        with pytest.raises(SystemExit) as excinfo:
            init_cli.parse_arguments([])
        assert excinfo.value.code == 2

    def test_all_flags(self) -> None:
        args = init_cli.parse_arguments(["--name", "x", "--template", "t", "--no-runtime", "--source", "/sat"])
        assert (args.name, args.template, args.no_runtime, args.source) == ("x", "t", True, "/sat")

    def test_help_lists_every_flag(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [sys.executable, str(INIT_SCRIPT), "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        for flag in ("--name", "--template", "--no-runtime", "--source"):
            assert flag in result.stdout


class TestMainFlow:
    async def test_custom_template_no_runtime(self, engine, capsys: pytest.CaptureFixture) -> None:
        init_mock, runtime_mock, _ = engine
        rc = await init_cli.main(["--name", "demo", "--template", "other", "--no-runtime"])
        assert rc == 0
        init_mock.assert_awaited_once_with(name="demo", template="other", source=None)
        runtime_mock.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == "Project initialized.\n"
        assert "Runtime active." not in captured.out
        assert captured.err == ""

    async def test_source_forwarded_by_value(self, engine) -> None:
        init_mock, _, _ = engine
        rc = await init_cli.main(["--name", "demo", "--source", "/sat"])
        assert rc == 0
        init_mock.assert_awaited_once_with(name="demo", template="epoch-framework", source="/sat")

    async def test_full_run_progress(self, engine, capsys: pytest.CaptureFixture) -> None:
        rc = await init_cli.main(["--name", "demo"])
        assert rc == 0
        captured = capsys.readouterr()
        assert captured.out == "Project initialized.\nRuntime active.\n"
        assert captured.err == ""

    async def test_project_path_propagated_verbatim(self, engine) -> None:
        init_mock, runtime_mock, _ = engine
        sentinel = Path("/sentinel/never/built/by/the/engine")
        init_mock.return_value = sentinel
        rc = await init_cli.main(["--name", "demo"])
        assert rc == 0
        runtime_mock.assert_awaited_once()
        (passed,), kwargs = runtime_mock.await_args
        assert passed is sentinel
        assert kwargs == {}

    async def test_setup_logging_called_first(self, engine) -> None:
        order: list[str] = []
        real_parse = init_cli.parse_arguments

        def fake_parse(argv: list[str] | None = None) -> argparse.Namespace:
            order.append("parse_arguments")
            return real_parse(argv)

        with patch.object(init_cli, "setup_logging", side_effect=lambda: order.append("setup_logging")), \
                patch.object(init_cli, "parse_arguments", side_effect=fake_parse):
            rc = await init_cli.main(["--name", "demo", "--no-runtime"])
        assert rc == 0
        assert order == ["setup_logging", "parse_arguments"]

    async def test_real_engine_no_runtime_in_tmp_root(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        with patch.object(bootstrap, "start_target_runtime", new=AsyncMock()) as runtime_mock:
            rc = await init_cli.main(["--name", "demo", "--no-runtime"])
        captured = capsys.readouterr()
        assert rc == 0, captured.err
        assert captured.out == "Project initialized.\n"
        project = tmp_path / "data" / "demo"
        assert project.is_dir()
        assert (project / ".git").is_dir()
        assert (project / ".env").is_file()
        runtime_mock.assert_not_called()


ERROR_ROWS = [
    pytest.param(
        bootstrap.BlueprintValidationError("bad compose"),
        "Error: Blueprint validation failed: bad compose\n",
        False,
        id="blueprint-validation",
    ),
    pytest.param(
        bootstrap.BootstrapError("dir exists"),
        "Error: Project initialization failed: dir exists\n",
        False,
        id="bootstrap",
    ),
    pytest.param(
        TimeoutError("too slow"),
        "Error: Target runtime failed to start within timeout\n",
        False,
        id="timeout",
    ),
    pytest.param(
        FileNotFoundError("no such file"),
        "Error: Required file or directory not found: no such file\n",
        False,
        id="file-not-found",
    ),
    pytest.param(
        RuntimeError("kaboom"),
        "Error: An unexpected error occurred\n",
        True,
        id="unexpected",
    ),
]


class TestErrorBranches:
    @pytest.mark.parametrize(("exc", "expected_err", "is_generic"), ERROR_ROWS)
    async def test_error_matrix(
        self,
        engine,
        exc: BaseException,
        expected_err: str,
        is_generic: bool,
        capsys: pytest.CaptureFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        init_mock, runtime_mock, _ = engine
        init_mock.side_effect = exc
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        with patch.object(init_cli.logger, "error") as error_spy, \
                patch.object(init_cli.logger, "exception") as exception_spy:
            rc = await init_cli.main(["--name", "demo"])

        assert rc == 1
        captured = capsys.readouterr()
        assert captured.err == expected_err
        assert captured.out == ""
        error_spy.assert_not_called()
        assert _info_messages(caplog) == [INIT_MSG]
        if is_generic:
            exception_spy.assert_called_once_with("An unexpected error occurred")
        else:
            exception_spy.assert_not_called()
        runtime_mock.assert_not_called()

    async def test_runtime_timeout_after_init(self, engine, capsys: pytest.CaptureFixture) -> None:
        _, runtime_mock, _ = engine
        runtime_mock.side_effect = TimeoutError("health check")
        rc = await init_cli.main(["--name", "demo"])
        assert rc == 1
        captured = capsys.readouterr()
        assert "Project initialized." in captured.out
        assert "Runtime active." not in captured.out
        assert captured.err == "Error: Target runtime failed to start within timeout\n"


class TestLogging:
    def test_setup_logging_configures_basic_config(self) -> None:
        with patch.object(logging, "basicConfig") as basic_config:
            init_cli.setup_logging()
        basic_config.assert_called_once_with(level=logging.INFO, format=LOG_FORMAT)

    def test_logger_bound_to_literal_name(self) -> None:
        assert init_cli.logger.name == LOGGER_NAME

    async def test_standard_run_info_messages(self, engine, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        rc = await init_cli.main(["--name", "demo"])
        assert rc == 0
        assert _info_messages(caplog) == [INIT_MSG, RUNTIME_MSG]

    async def test_no_runtime_info_messages(self, engine, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        rc = await init_cli.main(["--name", "demo", "--no-runtime"])
        assert rc == 0
        assert _info_messages(caplog) == [INIT_MSG]

    async def test_unexpected_exception_logged_once(self, engine) -> None:
        init_mock, _, _ = engine
        init_mock.side_effect = RuntimeError("kaboom")
        with patch.object(init_cli.logger, "exception") as exception_spy:
            rc = await init_cli.main(["--name", "demo"])
        assert rc == 1
        exception_spy.assert_called_once_with("An unexpected error occurred")

    def test_main_script_logs_from_scripts_init(
        self, engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        monkeypatch.setattr(sys, "argv", [str(INIT_SCRIPT), "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as excinfo:
            runpy.run_path(str(INIT_SCRIPT), run_name="__main__")
        assert excinfo.value.code == 0
        init_records = [r for r in caplog.records if r.msg == INIT_MSG]
        assert len(init_records) == 1
        assert init_records[0].name == LOGGER_NAME


class TestMainEntryPoint:
    def test_main_guard_propagates_exit_code_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        (tmp_path / "data" / "existing").mkdir(parents=True)
        monkeypatch.setattr(sys, "argv", [str(INIT_SCRIPT), "--name", "existing", "--no-runtime"])
        with pytest.raises(SystemExit) as excinfo:
            runpy.run_path(str(INIT_SCRIPT), run_name="__main__")
        assert excinfo.value.code == 1
        captured = capsys.readouterr()
        assert captured.err.startswith("Error: Project initialization failed: Project directory already exists")
        assert captured.out == ""


class TestLazyExports:
    def test_lazy_imports_dir_and_all(self) -> None:
        lazy = app.orchestrator._LAZY_IMPORTS
        assert dir(app.orchestrator) == sorted(set(vars(app.orchestrator)) | set(lazy))
        assert app.orchestrator.__all__ == sorted(lazy)

    def test_package_init_stdlib_only(self) -> None:
        tree = ast.parse(PACKAGE_INIT.read_text(encoding="utf-8"))
        roots: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                roots.extend(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, "relative import at module scope"
                roots.append((node.module or "").split(".")[0])
        assert roots, "expected the stdlib imports importlib and typing"
        assert "app" not in roots
        for root in roots:
            assert root in sys.stdlib_module_names, root

    def test_new_exports_registered_with_absolute_paths(self) -> None:
        lazy = app.orchestrator._LAZY_IMPORTS
        assert NEW_LAZY_IMPORTS.items() <= lazy.items()
        for module_path in lazy.values():
            assert not module_path.startswith(".")
            assert module_path.startswith("app.")

    def test_no_prior_key_removed(self) -> None:
        assert PRIOR_LAZY_IMPORT_KEYS <= app.orchestrator._LAZY_IMPORTS.keys()

    def test_exports_resolve_to_engine_objects(self) -> None:
        for name in NEW_LAZY_IMPORTS:
            assert getattr(app.orchestrator, name) is getattr(bootstrap, name)

    def test_exports_never_cached(self) -> None:
        for name in NEW_LAZY_IMPORTS:
            getattr(app.orchestrator, name)
        namespace = vars(app.orchestrator)
        for name in NEW_LAZY_IMPORTS:
            assert name not in namespace

    def test_patch_visible_through_package(self) -> None:
        original = bootstrap.init_project
        sentinel = Mock(name="init_project_sentinel")
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert app.orchestrator.init_project is sentinel
        assert app.orchestrator.init_project is original

    def test_unknown_attribute_raises(self) -> None:
        with pytest.raises(AttributeError, match="has no attribute 'not_an_export'"):
            app.orchestrator.not_an_export  # noqa: B018

    def test_from_import_succeeds(self, tmp_path: Path) -> None:
        code = (
            "from app.orchestrator import init_project, start_target_runtime, "
            "BlueprintValidationError, BootstrapError; "
            "assert all([init_project, start_target_runtime, BlueprintValidationError, BootstrapError])"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            env=dict(os.environ),
        )
        assert result.returncode == 0, result.stderr


class TestStructuralContract:
    def test_scripts_not_under_src(self) -> None:
        assert not (ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "scripts").exists()

    @pytest.mark.parametrize("script", ["__init__.py", "__main__.py", "init.py"])
    def test_canonical_scripts_exist(self, script: str) -> None:
        assert (SCRIPTS_DIR / script).exists()
