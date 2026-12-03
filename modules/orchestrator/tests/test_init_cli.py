"""Tests for the init CLI, lazy package exports and the scripts path registry (§4.3, §4.4.1, §4.5)."""
import ast
import argparse
import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.orchestrator
import app.orchestrator.bootstrap as bootstrap
import scripts.init as init_cli

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
PACKAGE_DIR = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator"
INIT_SCRIPT = SCRIPTS_DIR / "init.py"

LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
MSG_INIT = "Initializing project %s from template %s"
MSG_RUNTIME = "Starting target runtime at %s"
MSG_UNEXPECTED = "An unexpected error occurred"

PRIOR_LAZY_IMPORT_KEYS: frozenset[str] = frozenset()


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    """Keep every test out of the real /app/data."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def engine():
    """Patch both engine entry points at their origin; return (init, runtime)."""
    with patch(
        "app.orchestrator.bootstrap.init_project",
        new_callable=AsyncMock,
        return_value=Path("/sentinel/project"),
    ) as init_mock, patch(
        "app.orchestrator.bootstrap.start_target_runtime",
        new_callable=AsyncMock,
        return_value=None,
    ) as runtime_mock:
        yield init_mock, runtime_mock


def _init_infos(caplog) -> list[str]:
    return [
        r.msg
        for r in caplog.records
        if r.name == "scripts.init" and r.levelno == logging.INFO
    ]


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
        with pytest.raises(SystemExit) as excinfo:
            init_cli.parse_arguments([])
        assert excinfo.value.code == 2

    def test_no_positive_runtime_flag(self):
        with pytest.raises(SystemExit) as excinfo:
            init_cli.parse_arguments(["--name", "d", "--with-runtime"])
        assert excinfo.value.code == 2


class TestMainFlow:
    async def test_template_and_no_runtime_forwarded(self, engine):
        init_mock, runtime_mock = engine
        code = await init_cli.main(
            ["--name", "demo", "--template", "other", "--no-runtime"]
        )
        assert code == 0
        init_mock.assert_called_once_with(name="demo", template="other", source=None)
        runtime_mock.assert_not_called()

    async def test_source_forwarded_by_value(self, engine):
        init_mock, _ = engine
        await init_cli.main(["--name", "demo", "--source", "/sat", "--no-runtime"])
        init_mock.assert_called_once_with(
            name="demo", template="epoch-framework", source="/sat"
        )

    async def test_normal_run_stdout_and_runtime(self, engine, capsys):
        _, runtime_mock = engine
        code = await init_cli.main(["--name", "demo"])
        captured = capsys.readouterr()
        assert code == 0
        assert captured.out == "Project initialized.\nRuntime active.\n"
        assert captured.err == ""
        runtime_mock.assert_awaited_once()

    async def test_no_runtime_stdout(self, engine, capsys):
        code = await init_cli.main(["--name", "demo", "--no-runtime"])
        captured = capsys.readouterr()
        assert code == 0
        assert captured.out == "Project initialized.\n"
        assert "Runtime active." not in captured.out

    async def test_setup_logging_called_first(self, engine):
        order: list[str] = []

        def fake_setup() -> None:
            order.append("setup_logging")

        def fake_parse(argv=None):
            order.append("parse_arguments")
            return argparse.Namespace(
                name="demo", template="epoch-framework", no_runtime=True, source=None
            )

        with patch.object(init_cli, "setup_logging", fake_setup), patch.object(
            init_cli, "parse_arguments", fake_parse
        ):
            await init_cli.main(["--name", "demo"])
        assert order == ["setup_logging", "parse_arguments"]

    async def test_project_path_result_propagation(self, engine):
        init_mock, runtime_mock = engine
        sentinel = Path("/never/produced/by/the/engine")
        init_mock.return_value = sentinel
        await init_cli.main(["--name", "demo"])
        (received,), _ = runtime_mock.call_args
        assert received is sentinel

    async def test_real_engine_no_runtime_in_tmp_root(self, framework_root, capsys):
        code = await init_cli.main(["--name", "demo", "--no-runtime"])
        captured = capsys.readouterr()
        assert code == 0, captured.err
        assert (framework_root / "data" / "demo").is_dir()
        assert (framework_root / "data" / "demo" / ".env").is_file()
        assert captured.out == "Project initialized.\n"


class TestLogging:
    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic_config:
            init_cli.setup_logging()
        basic_config.assert_called_once_with(level=logging.INFO, format=LOG_FORMAT)

    def test_logger_named_literally(self):
        assert init_cli.logger.name == "scripts.init"

    async def test_normal_run_info_messages(self, engine, caplog):
        with caplog.at_level(logging.INFO, logger="scripts.init"):
            await init_cli.main(["--name", "demo"])
        assert _init_infos(caplog) == [MSG_INIT, MSG_RUNTIME]

    async def test_no_runtime_info_messages(self, engine, caplog):
        with caplog.at_level(logging.INFO, logger="scripts.init"):
            await init_cli.main(["--name", "demo", "--no-runtime"])
        assert _init_infos(caplog) == [MSG_INIT]

    async def test_unexpected_error_logs_exception_once(self, engine):
        init_mock, _ = engine
        init_mock.side_effect = RuntimeError("boom")
        with patch.object(init_cli, "logger") as mock_logger:
            code = await init_cli.main(["--name", "demo"])
        assert code == 1
        mock_logger.exception.assert_called_once_with(MSG_UNEXPECTED)

    def test_run_as_main_logs_under_scripts_init(
        self, engine, caplog, monkeypatch
    ):
        monkeypatch.setattr(
            sys, "argv", ["init.py", "--name", "demo", "--no-runtime"]
        )
        with caplog.at_level(logging.INFO):
            with pytest.raises(SystemExit) as excinfo:
                runpy.run_path(str(INIT_SCRIPT), run_name="__main__")
        assert excinfo.value.code == 0
        names = {r.name for r in caplog.records if "Initializing project" in r.msg}
        assert names == {"scripts.init"}

    def test_no_module_level_logging_configuration(self):
        tree = ast.parse(INIT_SCRIPT.read_text(encoding="utf-8"))
        forbidden_calls = {"basicConfig", "setLevel", "addHandler"}
        offenders: list[str] = []
        for stmt in tree.body:
            if isinstance(
                stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.Call):
                    func = node.func
                    name = getattr(func, "attr", getattr(func, "id", None))
                    if name in forbidden_calls:
                        offenders.append(name)
                if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Attribute) and target.attr == "propagate":
                            offenders.append("propagate")
        assert offenders == []


ERROR_CASES = [
    (
        lambda: bootstrap.BlueprintValidationError("invalid schema"),
        "Error: Blueprint validation failed: invalid schema\n",
        False,
    ),
    (
        lambda: bootstrap.BootstrapError("directory exists"),
        "Error: Project initialization failed: directory exists\n",
        False,
    ),
    (
        lambda: TimeoutError(),
        "Error: Target runtime failed to start within timeout\n",
        False,
    ),
    (
        lambda: FileNotFoundError("missing file"),
        "Error: Required file or directory not found: missing file\n",
        False,
    ),
    (
        lambda: RuntimeError("unexpected crash"),
        "Error: An unexpected error occurred\n",
        True,
    ),
]


class TestErrorBranches:
    @pytest.mark.parametrize("make_exc, expected_err, generic", ERROR_CASES)
    async def test_error_branch(self, engine, capsys, make_exc, expected_err, generic):
        init_mock, runtime_mock = engine
        init_mock.side_effect = make_exc()
        with patch.object(init_cli, "logger") as mock_logger:
            code = await init_cli.main(["--name", "demo"])
        captured = capsys.readouterr()
        assert code == 1
        assert captured.err == expected_err
        assert captured.out == ""
        mock_logger.error.assert_not_called()
        mock_logger.info.assert_called_once_with(MSG_INIT, "demo", "epoch-framework")
        if generic:
            mock_logger.exception.assert_called_once_with(MSG_UNEXPECTED)
        else:
            mock_logger.exception.assert_not_called()
        runtime_mock.assert_not_called()

    async def test_runtime_timeout_after_init(self, engine, capsys):
        _, runtime_mock = engine
        runtime_mock.side_effect = TimeoutError()
        code = await init_cli.main(["--name", "demo"])
        captured = capsys.readouterr()
        assert code == 1
        assert "Project initialized." in captured.out
        assert "Runtime active." not in captured.out
        assert captured.err == "Error: Target runtime failed to start within timeout\n"

    def test_main_guard_exits_with_code_one(self, engine, monkeypatch, capsys):
        init_mock, _ = engine
        init_mock.side_effect = bootstrap.BootstrapError("directory exists")
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo"])
        with pytest.raises(SystemExit) as excinfo:
            runpy.run_path(str(INIT_SCRIPT), run_name="__main__")
        assert excinfo.value.code == 1
        assert capsys.readouterr().err == (
            "Error: Project initialization failed: directory exists\n"
        )


class TestLazyExports:
    def test_package_init_stdlib_only(self):
        tree = ast.parse((PACKAGE_DIR / "__init__.py").read_text(encoding="utf-8"))
        imported: list[str] = []
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                imported.extend(alias.name for alias in stmt.names)
            elif isinstance(stmt, ast.ImportFrom):
                imported.append(stmt.module or "")
        assert imported, "expected the stdlib imports"
        for module in imported:
            assert module.split(".")[0] in sys.stdlib_module_names, module
            assert module.split(".")[0] != "app"

    def test_lazy_imports_dir_and_all(self):
        lazy = app.orchestrator._LAZY_IMPORTS
        assert dir(app.orchestrator) == sorted(set(vars(app.orchestrator)) | set(lazy))
        assert app.orchestrator.__all__ == sorted(lazy)

    def test_lazy_import_values_are_absolute(self):
        values = set(app.orchestrator._LAZY_IMPORTS.values())
        assert "app.orchestrator.bootstrap" in values
        assert all(v.startswith("app.orchestrator.") for v in values)

    def test_no_caching(self):
        for name in app.orchestrator.__all__:
            resolved = getattr(app.orchestrator, name)
            if app.orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.bootstrap":
                assert resolved is getattr(bootstrap, name)
            assert name not in vars(app.orchestrator)

    def test_patch_propagation(self):
        original = bootstrap.init_project
        sentinel = object()
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert app.orchestrator.init_project is sentinel
        assert app.orchestrator.init_project is original

    def test_unknown_attribute_raises(self):
        with pytest.raises(AttributeError) as excinfo:
            app.orchestrator.no_such_symbol
        assert "no_such_symbol" in str(excinfo.value)

    def test_regression_keys_retained(self):
        assert PRIOR_LAZY_IMPORT_KEYS.issubset(app.orchestrator._LAZY_IMPORTS)
        assert {
            "init_project",
            "start_target_runtime",
            "BlueprintValidationError",
            "BootstrapError",
        } <= set(app.orchestrator._LAZY_IMPORTS)


class TestStructuralContract:
    def test_scripts_not_under_src(self):
        assert not (PACKAGE_DIR / "scripts").exists()

    @pytest.mark.parametrize("name", ["__init__.py", "__main__.py", "init.py"])
    def test_canonical_script_paths_exist(self, name):
        assert (SCRIPTS_DIR / name).is_file()

    def test_init_script_signatures(self):
        tree = ast.parse(INIT_SCRIPT.read_text(encoding="utf-8"))
        funcs = {
            n.name: n
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert isinstance(funcs["main"], ast.AsyncFunctionDef)
        for name in ("parse_arguments", "main"):
            first = funcs[name].args.args[0]
            assert first.arg == "argv"
            assert funcs[name].args.defaults[0].value is None
