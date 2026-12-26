"""Tests for the init CLI, the lazy package exports and the structural contract."""
import ast
import logging
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

import app.orchestrator
import app.orchestrator.bootstrap as bootstrap
import scripts.init as init_cli
from app.orchestrator import _LAZY_IMPORTS

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
INIT_SOURCE = SCRIPTS_DIR / "init.py"
PACKAGE_INIT = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "__init__.py"

PRIOR_LAZY_IMPORT_KEYS: frozenset = frozenset()

INIT_MSG = "Initializing project %s from template %s"
RUNTIME_MSG = "Starting target runtime at %s"


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    """Any unmocked engine call lands in tmp_path, never in the real /app/data."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


def _init_records(caplog) -> list[str]:
    return [
        r.msg
        for r in caplog.records
        if r.name == "scripts.init" and r.levelno == logging.INFO
    ]


def _top_level_nodes(path: Path) -> list[ast.AST]:
    """All AST nodes of the module's top-level statements, function/class bodies excluded."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes: list[ast.AST] = []

    def walk(node: ast.AST) -> None:
        nodes.append(node)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            walk(child)

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        walk(stmt)
    return nodes


class TestStructuralContract:
    def test_scripts_exist(self):
        assert (SCRIPTS_DIR / "__init__.py").exists()
        assert (SCRIPTS_DIR / "__main__.py").exists()
        assert (SCRIPTS_DIR / "init.py").exists()

    def test_scripts_not_under_src(self):
        assert not (ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "scripts").exists()


class TestLazyExports:
    def test_prior_keys_retained(self):
        assert PRIOR_LAZY_IMPORT_KEYS.issubset(_LAZY_IMPORTS.keys())

    def test_lazy_imports_absolute_paths(self):
        bootstrap_keys = {
            "init_project",
            "start_target_runtime",
            "BlueprintValidationError",
            "BootstrapError",
        }
        assert bootstrap_keys <= set(_LAZY_IMPORTS)
        assert {_LAZY_IMPORTS[k] for k in bootstrap_keys} == {"app.orchestrator.bootstrap"}
        assert all(v.startswith("app.orchestrator.") for v in _LAZY_IMPORTS.values())

    def test_lazy_imports_dir_and_all(self):
        assert dir(app.orchestrator) == sorted(set(vars(app.orchestrator)) | set(_LAZY_IMPORTS))
        assert app.orchestrator.__all__ == sorted(_LAZY_IMPORTS)

    def test_package_init_stdlib_only(self):
        tree = ast.parse(PACKAGE_INIT.read_text(encoding="utf-8"))
        imported: list[str] = []
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                imported.extend(alias.name for alias in stmt.names)
            elif isinstance(stmt, ast.ImportFrom):
                imported.append(stmt.module or "")
        assert imported  # the walk saw the imports it is meant to judge
        for module in imported:
            assert module.split(".")[0] != "app", module
            assert module.split(".")[0] in sys.stdlib_module_names, module

    def test_exports_resolve_to_bootstrap_symbols(self):
        for name, module_path in _LAZY_IMPORTS.items():
            if module_path == "app.orchestrator.bootstrap":
                assert getattr(app.orchestrator, name) is getattr(bootstrap, name)

    def test_getattr_unknown_raises(self):
        with pytest.raises(AttributeError, match="no attribute 'nope'"):
            app.orchestrator.nope

    def test_getattr_does_not_cache(self):
        for name in _LAZY_IMPORTS:
            getattr(app.orchestrator, name)
            assert name not in vars(app.orchestrator)

        original = bootstrap.init_project
        sentinel = object()
        with patch("app.orchestrator.bootstrap.init_project", sentinel):
            assert app.orchestrator.init_project is sentinel
        assert app.orchestrator.init_project is original


class TestParsing:
    def test_defaults(self):
        args = init_cli.parse_arguments(["--name", "demo"])
        assert args.name == "demo"
        assert args.template == "epoch-framework"
        assert args.no_runtime is False
        assert args.source is None

    def test_flags(self):
        args = init_cli.parse_arguments(
            ["--name", "demo", "--template", "t", "--no-runtime", "--source", "/sat"]
        )
        assert (args.template, args.no_runtime, args.source) == ("t", True, "/sat")

    def test_missing_name_exits_2(self):
        with pytest.raises(SystemExit) as exc:
            init_cli.parse_arguments([])
        assert exc.value.code == 2

    def test_canonical_signatures(self):
        tree = ast.parse(INIT_SOURCE.read_text(encoding="utf-8"))
        top = {
            n.name: n
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert isinstance(top["main"], ast.AsyncFunctionDef)
        assert type(top["parse_arguments"]) is ast.FunctionDef
        for name in ("main", "parse_arguments"):
            fn = top[name]
            assert fn.args.args[0].arg == "argv"
            default = fn.args.defaults[0]
            assert isinstance(default, ast.Constant) and default.value is None

    def test_help_runs_as_script(self, tmp_path):
        result = subprocess.run(
            [sys.executable, str(INIT_SOURCE), "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0
        for flag in ("--name", "--template", "--no-runtime", "--source"):
            assert flag in result.stdout


class TestLogging:
    def test_no_module_scope_logging_configuration(self):
        for node in _top_level_nodes(INIT_SOURCE):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                assert called not in {"basicConfig", "setLevel", "addHandler"}, called
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    assert not (isinstance(target, ast.Attribute) and target.attr == "propagate")

    def test_ast_walk_catches_module_scope_config(self, tmp_path):
        """The walk above can fail: a module-scope basicConfig is found by it."""
        bad = tmp_path / "bad.py"
        bad.write_text("import logging\nlogging.basicConfig(level=10)\n")
        calls = [n for n in _top_level_nodes(bad) if isinstance(n, ast.Call)]
        assert any(
            isinstance(c.func, ast.Attribute) and c.func.attr == "basicConfig" for c in calls
        )

    def test_logger_literal_name(self):
        assert init_cli.logger.name == "scripts.init"

    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic_config:
            init_cli.setup_logging()
        basic_config.assert_called_once_with(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    async def test_normal_run_info_records(self, caplog):
        caplog.set_level(logging.INFO, logger="scripts.init")
        with patch("app.orchestrator.bootstrap.init_project", new=AsyncMock(return_value=Path("/p"))), \
             patch("app.orchestrator.bootstrap.start_target_runtime", new=AsyncMock()):
            assert await init_cli.main(["--name", "demo"]) == 0
        assert _init_records(caplog) == [INIT_MSG, RUNTIME_MSG]

    async def test_no_runtime_info_records(self, caplog):
        caplog.set_level(logging.INFO, logger="scripts.init")
        runtime = AsyncMock()
        with patch("app.orchestrator.bootstrap.init_project", new=AsyncMock(return_value=Path("/p"))), \
             patch("app.orchestrator.bootstrap.start_target_runtime", new=runtime):
            assert await init_cli.main(["--name", "demo", "--no-runtime"]) == 0
        assert _init_records(caplog) == [INIT_MSG]
        runtime.assert_not_called()

    def test_run_as_main_logs_from_scripts_init(self, caplog, monkeypatch):
        caplog.set_level(logging.INFO)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_SOURCE), run_name="__main__")
        assert exc.value.code == 0
        names = [r.name for r in caplog.records if r.msg == INIT_MSG]
        assert names == ["scripts.init"]


class TestMainFlow:
    async def test_arguments_forwarded(self):
        init = AsyncMock(return_value=Path("/p"))
        with patch("app.orchestrator.bootstrap.init_project", new=init):
            rc = await init_cli.main(["--name", "demo", "--template", "other", "--no-runtime"])
        assert rc == 0
        init.assert_awaited_once_with(name="demo", template="other", source=None)

    async def test_source_forwarded_by_value(self):
        init = AsyncMock(return_value=Path("/p"))
        with patch("app.orchestrator.bootstrap.init_project", new=init):
            await init_cli.main(["--name", "demo", "--no-runtime", "--source", "/sat"])
        init.assert_awaited_once_with(name="demo", template="epoch-framework", source="/sat")

    async def test_setup_logging_called_first(self):
        order = MagicMock()
        order.parse.return_value = init_cli.parse_arguments(["--name", "demo", "--no-runtime"])
        with patch.object(init_cli, "setup_logging", order.setup), \
             patch.object(init_cli, "parse_arguments", order.parse), \
             patch("app.orchestrator.bootstrap.init_project", new=AsyncMock(return_value=Path("/p"))):
            await init_cli.main(["--name", "demo", "--no-runtime"])
        assert [c[0] for c in order.mock_calls[:2]] == ["setup", "parse"]

    async def test_project_path_propagated_verbatim(self, capsys):
        sentinel = Path("/sentinel/never/produced/by/the/engine")
        runtime = AsyncMock()
        with patch("app.orchestrator.bootstrap.init_project", new=AsyncMock(return_value=sentinel)), \
             patch("app.orchestrator.bootstrap.start_target_runtime", new=runtime):
            assert await init_cli.main(["--name", "demo"]) == 0
        runtime.assert_awaited_once()
        assert runtime.await_args.args[0] is sentinel
        assert capsys.readouterr().out == "Project initialized.\nRuntime active.\n"

    async def test_no_runtime_prints_only_initialized(self, capsys):
        runtime = AsyncMock()
        with patch("app.orchestrator.bootstrap.init_project", new=AsyncMock(return_value=Path("/p"))), \
             patch("app.orchestrator.bootstrap.start_target_runtime", new=runtime):
            await init_cli.main(["--name", "demo", "--no-runtime"])
        assert capsys.readouterr().out == "Project initialized.\n"
        runtime.assert_not_called()

    async def test_real_engine_no_runtime_in_tmp_root(self, framework_root, capsys):
        rc = await init_cli.main(["--name", "demo", "--no-runtime"])
        assert rc == 0
        assert capsys.readouterr().out == "Project initialized.\n"
        project = framework_root / "data" / "demo"
        assert (project / ".git").is_dir()
        assert (project / ".env").is_file()

    def test_main_guard_exits_1_on_failure(self, framework_root, monkeypatch, capsys):
        (framework_root / "data" / "demo").mkdir(parents=True)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(INIT_SOURCE), run_name="__main__")
        assert exc.value.code == 1
        assert capsys.readouterr().err.startswith("Error: Project initialization failed:")


ERROR_ROWS = [
    (
        bootstrap.BlueprintValidationError("bad"),
        "Error: Blueprint validation failed: bad\n",
        False,
    ),
    (bootstrap.BootstrapError("boom"), "Error: Project initialization failed: boom\n", False),
    (TimeoutError(), "Error: Target runtime failed to start within timeout\n", False),
    (
        FileNotFoundError("nope"),
        "Error: Required file or directory not found: nope\n",
        False,
    ),
    (RuntimeError("oops"), "Error: An unexpected error occurred\n", True),
]


class TestErrorBranches:
    @pytest.mark.parametrize("exc, stderr_line, is_generic", ERROR_ROWS)
    async def test_init_project_errors(self, exc, stderr_line, is_generic, capsys):
        with patch.object(init_cli, "logger") as log, \
             patch("app.orchestrator.bootstrap.init_project", new=AsyncMock(side_effect=exc)):
            rc = await init_cli.main(["--name", "demo"])
        captured = capsys.readouterr()
        assert rc == 1
        assert captured.err == stderr_line
        assert captured.out == ""
        log.error.assert_not_called()
        assert log.info.call_args_list == [call(INIT_MSG, "demo", "epoch-framework")]
        if is_generic:
            log.exception.assert_called_once_with("An unexpected error occurred")
        else:
            log.exception.assert_not_called()

    async def test_runtime_timeout_after_init(self, capsys):
        with patch("app.orchestrator.bootstrap.init_project", new=AsyncMock(return_value=Path("/p"))), \
             patch("app.orchestrator.bootstrap.start_target_runtime",
                   new=AsyncMock(side_effect=TimeoutError())):
            rc = await init_cli.main(["--name", "demo"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "Project initialized." in captured.out
        assert "Runtime active." not in captured.out
        assert captured.err == "Error: Target runtime failed to start within timeout\n"
