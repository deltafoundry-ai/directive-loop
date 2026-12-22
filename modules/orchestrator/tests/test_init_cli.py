"""Tests for the init CLI, the lazy package exports and the entry-point paths.

Every test runs with ``DELTA_FRAMEWORK_ROOT`` set to its ``tmp_path``, so a
patch that misses the engine still cannot write into the real ``data/``.
"""
import ast
import logging
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.orchestrator
import app.orchestrator.bootstrap as bootstrap
import scripts.init as init_cli

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
INIT_SCRIPT = SCRIPTS_DIR / "init.py"
PACKAGE_DIR = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator"

LOGGER_NAME = "scripts.init"
INITIALIZING = "Initializing project %s from template %s"
STARTING = "Starting target runtime at %s"
UNEXPECTED = "An unexpected error occurred"
PRIOR_LAZY_IMPORT_KEYS = frozenset()
EXPORTS = (
    "init_project",
    "start_target_runtime",
    "BlueprintValidationError",
    "BootstrapError",
)


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def engine(monkeypatch):
    """Both engine functions replaced by mocks on the defining module."""
    mocks = MagicMock()
    mocks.init_project = AsyncMock(return_value=Path("/nonexistent/demo"))
    mocks.start_target_runtime = AsyncMock(return_value=None)
    monkeypatch.setattr(bootstrap, "init_project", mocks.init_project)
    monkeypatch.setattr(bootstrap, "start_target_runtime", mocks.start_target_runtime)
    return mocks


def _info_messages(caplog) -> list[str]:
    return [
        record.msg
        for record in caplog.records
        if record.name == LOGGER_NAME and record.levelno == logging.INFO
    ]


class TestParseArguments:
    def test_defaults(self):
        args = init_cli.parse_arguments(["--name", "demo"])

        assert args.name == "demo"
        assert args.template == "epoch-framework"
        assert args.no_runtime is False
        assert args.source is None

    def test_missing_name_exits_two(self):
        with pytest.raises(SystemExit) as excinfo:
            init_cli.parse_arguments([])

        assert excinfo.value.code == 2

    def test_none_reads_sys_argv(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "from-argv", "--no-runtime"])

        args = init_cli.parse_arguments()

        assert (args.name, args.no_runtime) == ("from-argv", True)


class TestMainFlow:
    async def test_passes_template_and_skips_runtime(self, engine, capsys):
        code = await init_cli.main(["--name", "demo", "--template", "other", "--no-runtime"])

        assert code == 0
        engine.init_project.assert_awaited_once_with(name="demo", template="other", source=None)
        engine.start_target_runtime.assert_not_called()
        assert capsys.readouterr().out == "Project initialized.\n"

    async def test_source_is_forwarded_by_value(self, engine):
        code = await init_cli.main(["--name", "demo", "--source", "/sat", "--no-runtime"])

        assert code == 0
        engine.init_project.assert_awaited_once_with(
            name="demo", template="epoch-framework", source="/sat"
        )

    async def test_engine_path_is_propagated_to_runtime(self, engine):
        sentinel = Path("/nonexistent/sentinel-the-engine-could-not-build")
        engine.init_project.return_value = sentinel

        code = await init_cli.main(["--name", "demo"])

        assert code == 0
        engine.start_target_runtime.assert_awaited_once()
        assert engine.start_target_runtime.await_args.args[0] is sentinel

    async def test_each_message_follows_its_phase(self, engine, capsys):
        printed_before = {}

        async def fake_init(**kwargs):
            printed_before["init"] = capsys.readouterr().out
            return Path("/nonexistent/demo")

        async def fake_start(project_path):
            printed_before["runtime"] = capsys.readouterr().out

        engine.init_project.side_effect = fake_init
        engine.start_target_runtime.side_effect = fake_start

        assert await init_cli.main(["--name", "demo"]) == 0

        assert printed_before == {"init": "", "runtime": "Project initialized.\n"}
        assert capsys.readouterr().out == "Runtime active.\n"

    async def test_setup_logging_called_first(self, engine, monkeypatch):
        calls = []
        real_parse = init_cli.parse_arguments

        def recording_parse(argv=None):
            calls.append("parse_arguments")
            return real_parse(argv)

        monkeypatch.setattr(init_cli, "setup_logging", lambda: calls.append("setup_logging"))
        monkeypatch.setattr(init_cli, "parse_arguments", recording_parse)

        await init_cli.main(["--name", "demo", "--no-runtime"])

        assert calls == ["setup_logging", "parse_arguments"]

    async def test_real_engine_no_runtime_in_tmp_root(self, framework_root, capsys):
        code = await init_cli.main(["--name", "demo", "--no-runtime"])

        captured = capsys.readouterr()
        assert (code, captured.err) == (0, "")
        assert captured.out == "Project initialized.\n"
        assert (framework_root / "data" / "demo" / ".env").is_file()


ERROR_ROWS = [
    pytest.param(
        bootstrap.BlueprintValidationError("bad compose"),
        "Error: Blueprint validation failed: bad compose\n",
        id="blueprint",
    ),
    pytest.param(
        bootstrap.BootstrapError("already exists"),
        "Error: Project initialization failed: already exists\n",
        id="bootstrap",
    ),
    pytest.param(
        TimeoutError("never up"),
        "Error: Target runtime failed to start within timeout\n",
        id="timeout",
    ),
    pytest.param(
        FileNotFoundError("no compose file"),
        "Error: Required file or directory not found: no compose file\n",
        id="file-not-found",
    ),
    pytest.param(
        RuntimeError("boom"),
        "Error: An unexpected error occurred\n",
        id="generic",
    ),
]


class TestErrorBranches:
    @pytest.mark.parametrize(("error", "line"), ERROR_ROWS)
    async def test_error_row(self, error, line, engine, monkeypatch, capsys, caplog):
        caplog.set_level(logging.INFO)
        engine.init_project.side_effect = error
        log_error = MagicMock()
        log_exception = MagicMock()
        monkeypatch.setattr(init_cli.logger, "error", log_error)
        monkeypatch.setattr(init_cli.logger, "exception", log_exception)

        code = await init_cli.main(["--name", "demo"])

        captured = capsys.readouterr()
        assert code == 1
        assert captured.err == line
        assert captured.out == ""
        log_error.assert_not_called()
        assert [r.msg for r in caplog.records if r.levelno == logging.INFO] == [INITIALIZING]
        engine.start_target_runtime.assert_not_called()
        if type(error) is RuntimeError:
            log_exception.assert_called_once_with(UNEXPECTED)
        else:
            log_exception.assert_not_called()

    async def test_runtime_timeout_after_init(self, engine, capsys):
        engine.start_target_runtime.side_effect = TimeoutError("never up")

        code = await init_cli.main(["--name", "demo"])

        captured = capsys.readouterr()
        assert code == 1
        assert "Project initialized." in captured.out
        assert "Runtime active." not in captured.out
        assert captured.err == "Error: Target runtime failed to start within timeout\n"


class TestMainGuard:
    """``init.py`` executed as ``__main__``; synchronous, as it runs its own loop."""

    def _run_as_main(self, monkeypatch) -> int:
        monkeypatch.setattr(sys, "argv", [str(INIT_SCRIPT), "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as excinfo:
            runpy.run_path(str(INIT_SCRIPT), run_name="__main__")
        return excinfo.value.code

    def test_failure_exits_one(self, framework_root, monkeypatch, capsys):
        (framework_root / "data" / "demo").mkdir(parents=True)

        assert self._run_as_main(monkeypatch) == 1
        assert capsys.readouterr().err.startswith("Error: Project initialization failed: ")

    def test_success_exits_zero(self, monkeypatch):
        assert self._run_as_main(monkeypatch) == 0

    def test_record_comes_from_the_scripts_init_logger(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)

        self._run_as_main(monkeypatch)

        names = [r.name for r in caplog.records if r.msg.startswith("Initializing project")]
        assert names == [LOGGER_NAME]


class TestLogging:
    async def test_normal_run_logs_two_info_lines(self, engine, caplog):
        caplog.set_level(logging.INFO)

        await init_cli.main(["--name", "demo"])

        assert _info_messages(caplog) == [INITIALIZING, STARTING]

    async def test_no_runtime_run_logs_one_info_line(self, engine, caplog):
        caplog.set_level(logging.INFO)

        await init_cli.main(["--name", "demo", "--no-runtime"])

        assert _info_messages(caplog) == [INITIALIZING]

    async def test_unexpected_exception_logs_exception(self, engine, monkeypatch):
        engine.init_project.side_effect = RuntimeError("boom")
        log_exception = MagicMock()
        monkeypatch.setattr(init_cli.logger, "exception", log_exception)

        await init_cli.main(["--name", "demo"])

        log_exception.assert_called_once_with(UNEXPECTED)

    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic_config:
            init_cli.setup_logging()

        basic_config.assert_called_once_with(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )


def _module_scope_nodes(tree: ast.Module):
    """Every node of the top-level statements, function and class bodies excluded."""
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _logging_configuration(source: str) -> list[str]:
    found = []
    for node in _module_scope_nodes(ast.parse(source)):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", None))
            if called in {"basicConfig", "setLevel", "addHandler"}:
                found.append(called)
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "propagate"
            and isinstance(node.ctx, ast.Store)
        ):
            found.append(node.attr)
    return found


class TestScriptSource:
    def test_no_logging_configuration_at_module_scope(self):
        assert _logging_configuration(INIT_SCRIPT.read_text(encoding="utf-8")) == []

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("logging.basicConfig()", "basicConfig"),
            ("logger.setLevel(10)", "setLevel"),
            ("if True:\n    logger.addHandler(handler)", "addHandler"),
            ("logger.propagate = False", "propagate"),
        ],
    )
    def test_the_walk_detects_each_configuration(self, source, expected):
        assert _logging_configuration(source) == [expected]

    @pytest.mark.parametrize(
        ("name", "node_type"),
        [("main", ast.AsyncFunctionDef), ("parse_arguments", ast.FunctionDef)],
    )
    def test_canonical_signature(self, name, node_type):
        tree = ast.parse(INIT_SCRIPT.read_text(encoding="utf-8"))
        [function] = [n for n in tree.body if getattr(n, "name", None) == name]

        assert type(function) is node_type
        first = function.args.args[0]
        assert first.arg == "argv"
        # Defaults align with the end of the positional arguments.
        defaults = function.args.defaults
        assert len(defaults) == len(function.args.args)
        assert isinstance(defaults[0], ast.Constant) and defaults[0].value is None


class TestLazyExports:
    def test_registry_maps_exports_to_absolute_paths(self):
        registry = app.orchestrator._LAZY_IMPORTS

        assert PRIOR_LAZY_IMPORT_KEYS <= set(registry)
        for name in EXPORTS:
            assert registry[name] == "app.orchestrator.bootstrap"
        assert all(path.startswith("app.") for path in registry.values())

    @pytest.mark.parametrize("name", EXPORTS)
    def test_export_resolves_to_the_engine_symbol(self, name):
        assert getattr(app.orchestrator, name) is getattr(bootstrap, name)

    def test_lazy_imports_dir_and_all(self):
        registry = app.orchestrator._LAZY_IMPORTS

        assert dir(app.orchestrator) == sorted(set(vars(app.orchestrator)) | set(registry))
        assert app.orchestrator.__all__ == sorted(registry)

    def test_unknown_attribute_raises(self):
        with pytest.raises(AttributeError) as excinfo:
            app.orchestrator.no_such_symbol

        assert str(excinfo.value) == (
            "module 'app.orchestrator' has no attribute 'no_such_symbol'"
        )

    def test_exports_are_never_cached(self):
        for name in EXPORTS:
            getattr(app.orchestrator, name)
            assert name not in vars(app.orchestrator)

        original = app.orchestrator.init_project
        sentinel = object()
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert app.orchestrator.init_project is sentinel
        assert app.orchestrator.init_project is original

    def test_package_init_stdlib_only(self):
        tree = ast.parse((PACKAGE_DIR / "__init__.py").read_text(encoding="utf-8"))
        imported = []
        for node in _module_scope_nodes(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, "relative import at module scope"
                imported.append(node.module)

        assert imported
        assert {name.split(".")[0] for name in imported} <= sys.stdlib_module_names

    def test_public_functions_import_in_a_fresh_interpreter(self, tmp_path):
        result = subprocess.run(
            [sys.executable, "-c",
             "from app.orchestrator import init_project, start_target_runtime"],
            cwd=tmp_path, capture_output=True, text=True, timeout=10,
        )

        assert (result.returncode, result.stderr) == (0, "")


class TestStructuralContract:
    @pytest.mark.parametrize("script", ["__init__.py", "__main__.py", "init.py"])
    def test_canonical_script_exists(self, script):
        assert (SCRIPTS_DIR / script).is_file()

    def test_scripts_not_under_src(self):
        assert not (PACKAGE_DIR / "scripts").exists()
