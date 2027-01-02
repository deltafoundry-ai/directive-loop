"""Tests for ``scripts/init.py``, the lazy exports and the script layout."""

import ast
import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

import pytest

import app.orchestrator as orchestrator
import app.orchestrator.bootstrap as bootstrap
import scripts.init as init_cli

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
PACKAGE_DIR = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator"
INIT_SCRIPT = SCRIPTS_DIR / "init.py"

PRIOR_LAZY_IMPORT_KEYS: frozenset = frozenset()
SD02_EXPORTS = (
    "init_project",
    "start_target_runtime",
    "BlueprintValidationError",
    "BootstrapError",
)
INIT_MESSAGE = "Initializing project %s from template %s"
START_MESSAGE = "Starting target runtime at %s"


@pytest.fixture(autouse=True)
def framework_root(monkeypatch, tmp_path):
    """Keep any engine call that a patch misses out of the real ``/app/data``."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def engine(framework_root):
    """Both engine coroutines, patched at their definition site."""
    with (
        patch("app.orchestrator.bootstrap.init_project", new_callable=AsyncMock) as init,
        patch(
            "app.orchestrator.bootstrap.start_target_runtime", new_callable=AsyncMock
        ) as start,
    ):
        init.return_value = framework_root / "data" / "demo"
        yield init, start


def module_scope_nodes(source: str):
    """Yield every AST node outside function and class bodies."""
    pending = list(ast.parse(source).body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def logging_configuration(source: str) -> list[str]:
    """Name the logging configuration done at module scope."""
    found = []
    for node in module_scope_nodes(source):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name in {"basicConfig", "setLevel", "addHandler"}:
                found.append(name)
        elif isinstance(node, ast.Attribute):
            if node.attr == "propagate" and isinstance(node.ctx, ast.Store):
                found.append("propagate")
    return found


class TestSourceInvariants:
    def test_logging_scan_detects_each_violation(self):
        source = (
            "logging.basicConfig()\n"
            "if True:\n    logger.setLevel(10)\n"
            "logger.addHandler(h)\n"
            "logger.propagate = False\n"
            "def f():\n    logging.basicConfig()\n"
        )

        assert sorted(logging_configuration(source)) == [
            "addHandler",
            "basicConfig",
            "propagate",
            "setLevel",
        ]

    def test_no_module_level_logging_configuration(self):
        assert logging_configuration(INIT_SCRIPT.read_text(encoding="utf-8")) == []

    @pytest.mark.parametrize(
        ("name", "node_type"),
        [("main", ast.AsyncFunctionDef), ("parse_arguments", ast.FunctionDef)],
    )
    def test_canonical_cli_signature(self, name, node_type):
        tree = ast.parse(INIT_SCRIPT.read_text(encoding="utf-8"))
        (function,) = [n for n in tree.body if getattr(n, "name", None) == name]

        assert type(function) is node_type
        arguments = function.args
        positional = [*arguments.posonlyargs, *arguments.args]
        assert positional[0].arg == "argv"
        # Defaults align with the last positional parameters.
        first_default = len(positional) - len(arguments.defaults)
        assert first_default == 0
        assert isinstance(arguments.defaults[0], ast.Constant)
        assert arguments.defaults[0].value is None


class TestLogging:
    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic_config:
            init_cli.setup_logging()

        basic_config.assert_called_once_with(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    async def test_normal_run_logs_two_info_lines(self, engine):
        with patch.object(init_cli.logger, "info") as info:
            assert await init_cli.main(["--name", "demo"]) == 0

        assert [c.args[0] for c in info.call_args_list] == [INIT_MESSAGE, START_MESSAGE]

    async def test_no_runtime_run_logs_one_info_line(self, engine):
        with patch.object(init_cli.logger, "info") as info:
            assert await init_cli.main(["--name", "demo", "--no-runtime"]) == 0

        assert [c.args[0] for c in info.call_args_list] == [INIT_MESSAGE]

    async def test_unexpected_exception_logs_exception(self, engine):
        init, _ = engine
        init.side_effect = RuntimeError("boom")

        with patch.object(init_cli.logger, "exception") as exception:
            assert await init_cli.main(["--name", "demo"]) == 1

        exception.assert_called_once_with("An unexpected error occurred")

    def test_script_run_logs_from_scripts_init(self, engine, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        monkeypatch.setattr(
            sys, "argv", [str(INIT_SCRIPT), "--name", "demo", "--no-runtime"]
        )

        with pytest.raises(SystemExit) as exit_info:
            runpy.run_path(str(INIT_SCRIPT), run_name="__main__")

        assert exit_info.value.code == 0
        names = [
            record.name
            for record in caplog.records
            if record.getMessage().startswith("Initializing project")
        ]
        assert names == ["scripts.init"]


class TestParseArguments:
    def test_defaults(self):
        args = init_cli.parse_arguments(["--name", "demo"])

        assert args.name == "demo"
        assert args.template == "epoch-framework"
        assert args.no_runtime is False
        assert args.source is None

    def test_none_reads_sys_argv(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "from-sys"])

        assert init_cli.parse_arguments().name == "from-sys"

    @pytest.mark.parametrize("argv", [[], ["--name", "d", "--with-runtime"]])
    def test_unusable_arguments_exit_2(self, argv):
        with pytest.raises(SystemExit) as exit_info:
            init_cli.parse_arguments(argv)

        assert exit_info.value.code == 2


class TestMainFlow:
    async def test_setup_logging_called_first(self, engine, monkeypatch):
        order = []
        real_parse = init_cli.parse_arguments

        def parse(argv=None):
            order.append("parse_arguments")
            return real_parse(argv)

        monkeypatch.setattr(
            init_cli, "setup_logging", lambda: order.append("setup_logging")
        )
        monkeypatch.setattr(init_cli, "parse_arguments", parse)

        assert await init_cli.main(["--name", "demo"]) == 0
        assert order == ["setup_logging", "parse_arguments"]

    async def test_argparse_exit_reaches_the_caller(self, engine):
        init, _ = engine

        with pytest.raises(SystemExit) as exit_info:
            await init_cli.main([])

        assert exit_info.value.code == 2
        init.assert_not_awaited()

    async def test_no_runtime_skips_the_runtime(self, engine, capsys):
        init, start = engine

        result = await init_cli.main(
            ["--name", "demo", "--template", "other", "--no-runtime"]
        )

        assert result == 0
        init.assert_awaited_once_with(name="demo", template="other", source=None)
        start.assert_not_awaited()
        assert capsys.readouterr().out == "Project initialized.\n"

    async def test_source_is_forwarded_by_value(self, engine):
        init, _ = engine

        assert await init_cli.main(["--name", "demo", "--source", "/sat"]) == 0

        init.assert_awaited_once_with(
            name="demo", template="epoch-framework", source="/sat"
        )

    async def test_progress_follows_each_phase(self, engine, capsys):
        _, start = engine
        printed_before_start = []
        start.side_effect = lambda path: printed_before_start.append(
            capsys.readouterr().out
        )

        assert await init_cli.main(["--name", "demo"]) == 0

        assert printed_before_start == ["Project initialized.\n"]
        assert capsys.readouterr().out == "Runtime active.\n"

    async def test_returned_project_path_reaches_the_runtime(self, engine):
        init, start = engine
        sentinel = Path("/nonexistent/sentinel-7f3a/elsewhere")
        init.return_value = sentinel

        assert await init_cli.main(["--name", "demo"]) == 0

        start.assert_awaited_once_with(sentinel)
        assert start.await_args.args[0] is sentinel

    async def test_real_engine_no_runtime_in_tmp_root(self, framework_root, capsys):
        template = framework_root / "scaffold" / "epoch-framework"
        template.mkdir(parents=True)
        (template / "docker-compose.yml").write_text(
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:\n    image: x\n',
            encoding="utf-8",
        )

        with patch(
            "app.orchestrator.bootstrap.start_target_runtime", new_callable=AsyncMock
        ) as start:
            result = await init_cli.main(["--name", "demo", "--no-runtime"])

        assert result == 0
        start.assert_not_awaited()
        compose = framework_root / "data" / "demo" / "docker-compose.yml"
        assert compose.read_text(encoding="utf-8").startswith('name: "demo"\n')
        assert capsys.readouterr().out == "Project initialized.\n"

    def test_script_exit_code_is_1_on_failure(
        self, framework_root, monkeypatch, capsys
    ):
        existing = framework_root / "data" / "taken"
        existing.mkdir(parents=True)
        monkeypatch.setattr(
            sys, "argv", [str(INIT_SCRIPT), "--name", "taken", "--no-runtime"]
        )

        with pytest.raises(SystemExit) as exit_info:
            runpy.run_path(str(INIT_SCRIPT), run_name="__main__")

        assert exit_info.value.code == 1
        assert capsys.readouterr().err == (
            "Error: Project initialization failed: "
            f"Project directory already exists: {existing}\n"
        )


class TestErrorBranches:
    @pytest.mark.parametrize(
        ("error", "line"),
        [
            (
                bootstrap.BlueprintValidationError("bad compose"),
                "Error: Blueprint validation failed: bad compose",
            ),
            (
                bootstrap.BootstrapError("exists"),
                "Error: Project initialization failed: exists",
            ),
            (
                TimeoutError("slow"),
                "Error: Target runtime failed to start within timeout",
            ),
            (
                FileNotFoundError("gone.yml"),
                "Error: Required file or directory not found: gone.yml",
            ),
            (RuntimeError("boom"), "Error: An unexpected error occurred"),
        ],
        ids=lambda value: type(value).__name__ if isinstance(value, Exception) else "",
    )
    async def test_init_failure(self, engine, capsys, caplog, error, line):
        init, start = engine
        init.side_effect = error
        caplog.set_level(logging.DEBUG, logger="scripts.init")

        with (
            patch.object(init_cli.logger, "info") as info,
            patch.object(init_cli.logger, "error") as log_error,
            patch.object(init_cli.logger, "exception") as exception,
        ):
            assert await init_cli.main(["--name", "demo"]) == 1

        captured = capsys.readouterr()
        assert captured.err == f"{line}\n"
        assert captured.out == ""
        start.assert_not_awaited()
        log_error.assert_not_called()
        assert info.call_args_list == [call(INIT_MESSAGE, "demo", "epoch-framework")]
        assert [r for r in caplog.records if r.name == "scripts.init"] == []
        if type(error) is RuntimeError:
            exception.assert_called_once_with("An unexpected error occurred")
        else:
            exception.assert_not_called()

    async def test_runtime_timeout_after_init(self, engine, capsys):
        _, start = engine
        start.side_effect = TimeoutError("never up")

        assert await init_cli.main(["--name", "demo"]) == 1

        captured = capsys.readouterr()
        assert captured.out == "Project initialized.\n"
        assert captured.err == "Error: Target runtime failed to start within timeout\n"


class TestLazyExports:
    def test_lazy_imports_dir_and_all(self):
        assert dir(orchestrator) == sorted(
            set(vars(orchestrator)) | set(orchestrator._LAZY_IMPORTS)
        )
        assert orchestrator.__all__ == sorted(orchestrator._LAZY_IMPORTS)

    def test_exports_are_appended_with_absolute_paths(self):
        assert PRIOR_LAZY_IMPORT_KEYS.issubset(orchestrator._LAZY_IMPORTS)
        for name in SD02_EXPORTS:
            assert orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.bootstrap"

    def test_exports_are_not_cached(self):
        for name in SD02_EXPORTS:
            assert getattr(orchestrator, name) is getattr(bootstrap, name)
            assert name not in vars(orchestrator)

        sentinel = object()
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert orchestrator.init_project is sentinel
        assert orchestrator.init_project is bootstrap.init_project

    def test_unknown_name_raises_attribute_error(self):
        with pytest.raises(AttributeError, match="no_such_export"):
            orchestrator.no_such_export

    def test_package_init_stdlib_only(self):
        source = (PACKAGE_DIR / "__init__.py").read_text(encoding="utf-8")
        imported = []
        for node in module_scope_nodes(source):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                # A relative import is the package's own code, never stdlib.
                imported.append("." if node.level else node.module)

        assert imported
        for module in imported:
            assert module.split(".")[0] in sys.stdlib_module_names, module


class TestStructuralContract:
    @pytest.mark.parametrize("script", ["__init__.py", "__main__.py", "init.py"])
    def test_canonical_script_exists(self, script):
        assert (SCRIPTS_DIR / script).exists()

    def test_scripts_not_under_src(self):
        assert not (PACKAGE_DIR / "scripts").exists()
