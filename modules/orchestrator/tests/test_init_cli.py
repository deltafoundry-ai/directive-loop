"""Tests for the init CLI, the lazy package exports and the entry-point structural contract."""

import ast
import importlib.util
import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.orchestrator
from app.orchestrator import bootstrap

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
INIT_PATH = SCRIPTS_DIR / "init.py"
PACKAGE_INIT = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "__init__.py"

PRIOR_LAZY_IMPORT_KEYS: frozenset = frozenset()
NEW_LAZY_KEYS = {
    "init_project",
    "start_target_runtime",
    "BlueprintValidationError",
    "BootstrapError",
}

VALID_COMPOSE = """name: "{{PROJECT_NAME}}"

services:
  delta:
    image: example
"""


def _load_init_cli():
    spec = importlib.util.spec_from_file_location("init_cli_under_test", INIT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


init_cli = _load_init_cli()


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def engine():
    """Patch both engine entry points at their definition site."""
    with patch(
        "app.orchestrator.bootstrap.init_project",
        new_callable=AsyncMock,
        return_value=Path("/custom/sentinel/path"),
    ) as init_mock, patch(
        "app.orchestrator.bootstrap.start_target_runtime", new_callable=AsyncMock
    ) as runtime_mock:
        yield init_mock, runtime_mock


@pytest.fixture
def mock_logger():
    with patch.object(init_cli, "logger", MagicMock()) as fake:
        yield fake


# ------------------------------------------------------------------ parse surface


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

    def test_name_required(self):
        with pytest.raises(SystemExit) as exc:
            init_cli.parse_arguments([])
        assert exc.value.code == 2


class TestForwarding:
    async def test_template_forwarded(self, engine):
        init_mock, runtime_mock = engine
        rc = await init_cli.main(
            ["--name", "demo", "--template", "other", "--no-runtime"]
        )
        assert rc == 0
        init_mock.assert_awaited_once_with(name="demo", template="other", source=None)
        runtime_mock.assert_not_awaited()

    async def test_source_forwarded_by_value(self, engine):
        init_mock, _ = engine
        await init_cli.main(["--name", "demo", "--source", "/sat", "--no-runtime"])
        init_mock.assert_awaited_once_with(
            name="demo", template="epoch-framework", source="/sat"
        )

    async def test_single_writer_path_propagation(self, engine):
        init_mock, runtime_mock = engine
        sentinel = Path("/custom/sentinel/path")
        init_mock.return_value = sentinel
        await init_cli.main(["--name", "demo"])
        runtime_mock.assert_awaited_once()
        assert runtime_mock.await_args.args[0] is sentinel


# ------------------------------------------------------------------ error branches


ERROR_ROWS = [
    (
        bootstrap.BlueprintValidationError("syntax error"),
        "Error: Blueprint validation failed: syntax error\n",
        False,
    ),
    (
        bootstrap.BootstrapError("disk failure"),
        "Error: Project initialization failed: disk failure\n",
        False,
    ),
    (
        TimeoutError(),
        "Error: Target runtime failed to start within timeout\n",
        False,
    ),
    (
        FileNotFoundError("missing file"),
        "Error: Required file or directory not found: missing file\n",
        False,
    ),
    (
        RuntimeError("unexpected boom"),
        "Error: An unexpected error occurred\n",
        True,
    ),
]


class TestErrorBranches:
    @pytest.mark.parametrize("exc,expected_err,is_generic", ERROR_ROWS)
    async def test_error_mapping(
        self, engine, mock_logger, capsys, exc, expected_err, is_generic
    ):
        init_mock, _ = engine
        init_mock.side_effect = exc
        rc = await init_cli.main(["--name", "demo"])
        captured = capsys.readouterr()
        assert rc == 1
        assert captured.err == expected_err
        assert captured.out == ""
        mock_logger.error.assert_not_called()
        assert [c.args[0] for c in mock_logger.info.call_args_list] == [
            "Initializing project %s from template %s"
        ]
        if is_generic:
            mock_logger.exception.assert_called_once_with(
                "An unexpected error occurred"
            )
        else:
            mock_logger.exception.assert_not_called()

    async def test_runtime_timeout_after_init(self, engine, capsys):
        _, runtime_mock = engine
        runtime_mock.side_effect = TimeoutError()
        rc = await init_cli.main(["--name", "demo"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "Project initialized." in captured.out
        assert "Runtime active." not in captured.out
        assert captured.err == "Error: Target runtime failed to start within timeout\n"


# ------------------------------------------------------------------ progress output


class TestProgress:
    async def test_normal_run_prints_in_order(self, engine, capsys):
        rc = await init_cli.main(["--name", "demo"])
        assert rc == 0
        captured = capsys.readouterr()
        assert captured.out == "Project initialized.\nRuntime active.\n"
        assert captured.err == ""

    async def test_no_runtime_run(self, engine, capsys):
        rc = await init_cli.main(["--name", "demo", "--no-runtime"])
        assert rc == 0
        captured = capsys.readouterr()
        assert captured.out == "Project initialized.\n"
        assert "Runtime active." not in captured.out


# ------------------------------------------------------------------ logging


class TestLogging:
    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic:
            init_cli.setup_logging()
        basic.assert_called_once_with(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    async def test_normal_run_logs_two_info_lines(self, engine, mock_logger):
        await init_cli.main(["--name", "demo"])
        assert [c.args[0] for c in mock_logger.info.call_args_list] == [
            "Initializing project %s from template %s",
            "Starting target runtime at %s",
        ]
        mock_logger.error.assert_not_called()

    async def test_no_runtime_logs_one_info_line(self, engine, mock_logger):
        await init_cli.main(["--name", "demo", "--no-runtime"])
        assert [c.args[0] for c in mock_logger.info.call_args_list] == [
            "Initializing project %s from template %s"
        ]

    async def test_unexpected_exception_logs_exception(self, engine, mock_logger):
        init_mock, _ = engine
        init_mock.side_effect = RuntimeError("boom")
        assert await init_cli.main(["--name", "demo"]) == 1
        mock_logger.exception.assert_called_once_with("An unexpected error occurred")

    def test_logger_name_is_literal(self):
        assert init_cli.logger.name == "scripts.init"

    def test_main_module_logs_from_scripts_init(self, caplog, monkeypatch, framework_root):
        (framework_root / "data" / "demo").mkdir(parents=True)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        with caplog.at_level(logging.INFO):
            with pytest.raises(SystemExit):
                runpy.run_path(str(INIT_PATH), run_name="__main__")
        records = [
            r for r in caplog.records if r.getMessage().startswith("Initializing project")
        ]
        assert len(records) == 1
        assert records[0].name == "scripts.init"


class TestMainFlow:
    async def test_setup_logging_called_first(self, engine):
        order: list[str] = []
        real_parse = init_cli.parse_arguments

        def fake_setup():
            order.append("setup_logging")

        def spy_parse(argv=None):
            order.append("parse_arguments")
            return real_parse(argv)

        with patch.object(init_cli, "setup_logging", fake_setup), patch.object(
            init_cli, "parse_arguments", spy_parse
        ):
            await init_cli.main(["--name", "demo", "--no-runtime"])
        assert order == ["setup_logging", "parse_arguments"]

    async def test_real_engine_no_runtime_in_tmp_root(
        self, framework_root, capsys
    ):
        template = framework_root / "scaffold" / "epoch-framework"
        template.mkdir(parents=True)
        (template / "docker-compose.yml").write_text(VALID_COMPOSE, encoding="utf-8")
        (framework_root / "blueprints").mkdir()
        (framework_root / "blueprints" / "note.md").write_text("x", encoding="utf-8")

        rc = await init_cli.main(["--name", "realdemo", "--no-runtime"])

        captured = capsys.readouterr()
        assert rc == 0, captured.err
        target = framework_root / "data" / "realdemo"
        assert target.is_dir()
        assert 'name: "realdemo"' in (target / "docker-compose.yml").read_text()
        assert (target / "blueprints" / "note.md").is_file()
        assert captured.out == "Project initialized.\n"


class TestMainGuard:
    def test_main_returning_one_exits_one(self, monkeypatch, framework_root):
        (framework_root / "data" / "demo").mkdir(parents=True)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_PATH), run_name="__main__")
        assert exc.value.code == 1


# ------------------------------------------------------------------ lazy exports


class TestLazyExports:
    def test_prior_keys_retained(self):
        assert PRIOR_LAZY_IMPORT_KEYS <= set(app.orchestrator._LAZY_IMPORTS)
        assert NEW_LAZY_KEYS <= set(app.orchestrator._LAZY_IMPORTS)

    def test_values_are_absolute(self):
        for value in app.orchestrator._LAZY_IMPORTS.values():
            assert value.startswith("app.")

    def test_lazy_imports_dir_and_all(self):
        lazy = app.orchestrator._LAZY_IMPORTS
        assert dir(app.orchestrator) == sorted(set(vars(app.orchestrator)) | set(lazy))
        assert app.orchestrator.__all__ == sorted(lazy)

    def test_package_init_stdlib_only(self):
        tree = ast.parse(PACKAGE_INIT.read_text(encoding="utf-8"))
        modules: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0
                modules.append(node.module)
        assert modules, "expected at least one stdlib import"
        for module in modules:
            assert module.split(".")[0] in sys.stdlib_module_names, module
            assert module.split(".")[0] != "app"

    def test_zero_caching(self):
        for name in NEW_LAZY_KEYS:
            getattr(app.orchestrator, name)
            assert name not in vars(app.orchestrator)

    def test_unknown_attribute_raises(self):
        with pytest.raises(AttributeError):
            app.orchestrator.no_such_symbol

    def test_dynamic_patch_passthrough(self):
        original = bootstrap.init_project
        sentinel = object()
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert app.orchestrator.init_project is sentinel
        assert app.orchestrator.init_project is original
        assert app.orchestrator.init_project is bootstrap.init_project


# ------------------------------------------------------------------ structural contract


class TestStructuralContract:
    def test_scripts_not_under_src(self):
        assert not (ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "scripts").exists()

    def test_sd02_scripts_exist(self):
        assert (SCRIPTS_DIR / "__init__.py").exists()
        assert (SCRIPTS_DIR / "__main__.py").exists()
        assert (SCRIPTS_DIR / "init.py").exists()
