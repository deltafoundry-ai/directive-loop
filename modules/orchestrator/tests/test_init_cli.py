"""Init CLI, lazy package exports and script placement tests."""

import ast
import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import app.orchestrator
import app.orchestrator.bootstrap as bootstrap
import scripts.init as init_cli

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ORCHESTRATOR_MODULE_DIR / "scripts"
INIT_SCRIPT = SCRIPTS_DIR / "init.py"
PACKAGE_INIT = ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "__init__.py"

INITIALIZING = "Initializing project %s from template %s"
STARTING = "Starting target runtime at %s"
UNEXPECTED = "An unexpected error occurred"

EXPORTS = (
    "init_project",
    "start_target_runtime",
    "BlueprintValidationError",
    "BootstrapError",
)
PRIOR_LAZY_IMPORT_KEYS: frozenset = frozenset()

INIT_TARGET = "app.orchestrator.bootstrap.init_project"
RUNTIME_TARGET = "app.orchestrator.bootstrap.start_target_runtime"

SENTINEL_PATH = Path("/sentinel/the-engine-could-never-build-this")


@pytest.fixture(autouse=True)
def isolated_framework_root(monkeypatch, tmp_path):
    """A test whose patch misses the engine writes here, never into /app/data."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))


@pytest.fixture
def engine():
    """Both engine functions patched at their defining module."""
    with (
        patch(INIT_TARGET, return_value=SENTINEL_PATH) as init_mock,
        patch(RUNTIME_TARGET, return_value=None) as runtime_mock,
    ):
        yield MagicMock(init_project=init_mock, start_target_runtime=runtime_mock)


def _info_messages(caplog, logger_name: str | None = None) -> list[str]:
    return [
        record.msg
        for record in caplog.records
        if record.levelno == logging.INFO
        and (logger_name is None or record.name == logger_name)
    ]


def _module_scope_nodes(tree: ast.Module):
    """Every node that runs at import time, function and class bodies excluded."""
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _logging_side_effects(source: str) -> list[str]:
    found = []
    for node in _module_scope_nodes(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "attr", getattr(func, "id", None))
            if name in {"basicConfig", "setLevel", "addHandler"}:
                found.append(name)
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "propagate"
            and isinstance(node.ctx, ast.Store)
        ):
            found.append("propagate")
    return found


def _module_scope_imports(source: str) -> list[str]:
    """Top-level package of each module-scope import; a relative one keeps its dot."""
    roots = []
    for node in _module_scope_nodes(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.extend(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.append("." if node.level else node.module.split(".")[0])
    return roots


class TestParseArguments:
    def test_defaults(self):
        args = init_cli.parse_arguments(["--name", "demo"])

        assert args.name == "demo"
        assert args.template == "epoch-framework"
        assert args.no_runtime is False
        assert args.source is None

    def test_name_is_required(self):
        with pytest.raises(SystemExit) as excinfo:
            init_cli.parse_arguments([])

        assert excinfo.value.code == 2

    def test_all_flags(self):
        args = init_cli.parse_arguments(
            ["--name", "d", "--template", "t", "--no-runtime", "--source", "/sat"]
        )

        assert (args.name, args.template, args.no_runtime, args.source) == (
            "d",
            "t",
            True,
            "/sat",
        )

    def test_none_reads_sys_argv(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "from-argv"])

        assert init_cli.parse_arguments().name == "from-argv"

    async def test_main_lets_argparse_exit_through(self, engine):
        with pytest.raises(SystemExit) as excinfo:
            await init_cli.main([])

        assert excinfo.value.code == 2
        engine.init_project.assert_not_called()


class TestMainFlow:
    async def test_no_runtime(self, engine, capsys):
        code = await init_cli.main(
            ["--name", "demo", "--template", "other", "--no-runtime"]
        )

        assert code == 0
        engine.init_project.assert_awaited_once_with(
            name="demo", template="other", source=None
        )
        engine.start_target_runtime.assert_not_called()
        assert capsys.readouterr().out == "Project initialized.\n"

    async def test_source_is_forwarded_by_value(self, engine):
        assert await init_cli.main(["--name", "demo", "--source", "/sat"]) == 0

        engine.init_project.assert_awaited_once_with(
            name="demo", template="epoch-framework", source="/sat"
        )

    async def test_runtime_run_prints_both_lines(self, engine, capsys):
        assert await init_cli.main(["--name", "demo"]) == 0

        captured = capsys.readouterr()
        assert captured.out == "Project initialized.\nRuntime active.\n"
        assert captured.err == ""

    async def test_engine_path_is_propagated_verbatim(self, engine):
        assert await init_cli.main(["--name", "demo"]) == 0

        engine.start_target_runtime.assert_awaited_once()
        assert engine.start_target_runtime.await_args.args[0] is SENTINEL_PATH

    async def test_setup_logging_called_first(self, engine):
        calls = MagicMock()
        calls.parse_arguments.return_value = init_cli.parse_arguments(
            ["--name", "demo", "--no-runtime"]
        )
        with (
            patch.object(init_cli, "setup_logging", calls.setup_logging),
            patch.object(init_cli, "parse_arguments", calls.parse_arguments),
        ):
            assert await init_cli.main(["--name", "demo"]) == 0

        assert [name for name, _, _ in calls.mock_calls] == [
            "setup_logging",
            "parse_arguments",
        ]

    async def test_real_engine_no_runtime_in_tmp_root(self, tmp_path, capsys):
        template = tmp_path / "scaffold" / "tpl"
        template.mkdir(parents=True)
        (template / "docker-compose.yml").write_text(
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:\n    image: x\n',
            encoding="utf-8",
        )

        code = await init_cli.main(
            ["--name", "demo", "--template", "tpl", "--no-runtime"]
        )

        captured = capsys.readouterr()
        assert (code, captured.err) == (0, "")
        assert captured.out == "Project initialized.\n"
        target = tmp_path / "data" / "demo"
        assert (target / ".git").is_dir()
        assert (target / "docker-compose.yml").read_text(encoding="utf-8").startswith(
            'name: "demo"'
        )


class TestErrorBranches:
    @pytest.mark.parametrize(
        ("error", "line"),
        [
            (
                bootstrap.BlueprintValidationError("no delta"),
                "Error: Blueprint validation failed: no delta\n",
            ),
            (
                bootstrap.BootstrapError("exists"),
                "Error: Project initialization failed: exists\n",
            ),
            (
                TimeoutError("ignored detail"),
                "Error: Target runtime failed to start within timeout\n",
            ),
            (
                FileNotFoundError("git"),
                "Error: Required file or directory not found: git\n",
            ),
            (RuntimeError("boom"), "Error: An unexpected error occurred\n"),
        ],
        ids=["blueprint", "bootstrap", "timeout", "file-not-found", "generic"],
    )
    async def test_error_row(self, engine, capsys, caplog, error, line):
        caplog.set_level(logging.INFO)
        engine.init_project.side_effect = error

        with (
            patch.object(init_cli.logger, "exception") as exception_mock,
            patch.object(init_cli.logger, "error") as error_mock,
        ):
            code = await init_cli.main(["--name", "demo"])

        captured = capsys.readouterr()
        assert code == 1
        assert captured.err == line
        assert captured.out == ""
        error_mock.assert_not_called()
        assert _info_messages(caplog) == [INITIALIZING]
        assert [r for r in caplog.records if r.levelno > logging.INFO] == []
        if isinstance(error, RuntimeError):
            exception_mock.assert_called_once_with(UNEXPECTED)
        else:
            exception_mock.assert_not_called()
        engine.start_target_runtime.assert_not_called()

    async def test_runtime_timeout_after_init(self, engine, capsys):
        engine.start_target_runtime.side_effect = TimeoutError("slow")

        assert await init_cli.main(["--name", "demo"]) == 1

        captured = capsys.readouterr()
        assert captured.out == "Project initialized.\n"
        assert captured.err == "Error: Target runtime failed to start within timeout\n"


class TestLogging:
    def test_setup_logging_configures_basic_config(self):
        with patch("logging.basicConfig") as basic_config:
            init_cli.setup_logging()

        basic_config.assert_called_once_with(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    async def test_info_messages_of_a_normal_run(self, engine, caplog):
        caplog.set_level(logging.INFO)

        assert await init_cli.main(["--name", "demo"]) == 0

        assert _info_messages(caplog, "scripts.init") == [INITIALIZING, STARTING]
        assert [r.args for r in caplog.records if r.name == "scripts.init"] == [
            ("demo", "epoch-framework"),
            (SENTINEL_PATH,),
        ]

    async def test_info_messages_without_runtime(self, engine, caplog):
        caplog.set_level(logging.INFO)

        assert await init_cli.main(["--name", "demo", "--no-runtime"]) == 0

        assert _info_messages(caplog, "scripts.init") == [INITIALIZING]

    def test_no_logging_configuration_at_module_scope(self):
        assert _logging_side_effects(INIT_SCRIPT.read_text(encoding="utf-8")) == []

    def test_module_scope_walk_detects_violations(self):
        source = (
            "import logging\n"
            "logging.basicConfig()\n"
            "if True:\n"
            "    logger.setLevel(10)\n"
            "    logger.addHandler(h)\n"
            "    logger.propagate = False\n"
            "def f():\n"
            "    logging.basicConfig()\n"
        )

        assert sorted(_logging_side_effects(source)) == [
            "addHandler",
            "basicConfig",
            "propagate",
            "setLevel",
        ]


class TestMainGuard:
    def test_failing_run_exits_one(self, tmp_path, monkeypatch, capsys):
        existing = tmp_path / "data" / "demo"
        existing.mkdir(parents=True)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])

        with pytest.raises(SystemExit) as excinfo:
            runpy.run_path(str(INIT_SCRIPT), run_name="__main__")

        assert excinfo.value.code == 1
        assert capsys.readouterr().err == (
            "Error: Project initialization failed: "
            f"Project directory already exists: {existing}\n"
        )

    def test_script_run_logs_as_scripts_init(self, engine, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        monkeypatch.setattr(sys, "argv", ["init.py", "--name", "demo", "--no-runtime"])

        with pytest.raises(SystemExit) as excinfo:
            runpy.run_path(str(INIT_SCRIPT), run_name="__main__")

        assert excinfo.value.code == 0
        assert [r.name for r in caplog.records if r.msg == INITIALIZING] == [
            "scripts.init"
        ]


class TestLazyExports:
    def test_new_exports_map_to_absolute_path(self):
        registry = app.orchestrator._LAZY_IMPORTS

        for name in EXPORTS:
            assert registry[name] == "app.orchestrator.bootstrap"
            assert getattr(app.orchestrator, name) is getattr(bootstrap, name)

    def test_no_prior_key_removed(self):
        assert PRIOR_LAZY_IMPORT_KEYS <= set(app.orchestrator._LAZY_IMPORTS)

    def test_lazy_imports_dir_and_all(self):
        registry = app.orchestrator._LAZY_IMPORTS

        assert set(EXPORTS) <= set(registry)
        assert app.orchestrator.__all__ == sorted(registry)
        assert dir(app.orchestrator) == sorted(
            set(vars(app.orchestrator)) | set(registry)
        )

    def test_resolution_is_not_cached(self):
        for name in EXPORTS:
            getattr(app.orchestrator, name)
            assert name not in vars(app.orchestrator)

        sentinel = object()
        with patch(INIT_TARGET, sentinel):
            assert app.orchestrator.init_project is sentinel
        assert app.orchestrator.init_project is bootstrap.init_project

    def test_unknown_attribute(self):
        with pytest.raises(AttributeError) as excinfo:
            app.orchestrator.__getattr__("no_such_export")

        assert str(excinfo.value) == (
            "module 'app.orchestrator' has no attribute 'no_such_export'"
        )

    def test_package_init_stdlib_only(self):
        roots = _module_scope_imports(PACKAGE_INIT.read_text(encoding="utf-8"))

        assert roots
        assert set(roots) <= sys.stdlib_module_names

    def test_import_walk_detects_non_stdlib(self):
        source = "import app.x\nif True:\n    from app.y import z\nfrom .b import c\n"

        roots = _module_scope_imports(source)

        assert sorted(roots) == [".", "app", "app"]


class TestStructuralContract:
    @pytest.mark.parametrize("script", ["__init__.py", "__main__.py", "init.py"])
    def test_script_at_canonical_path(self, script):
        assert (SCRIPTS_DIR / script).exists()

    def test_scripts_not_under_src(self):
        assert not (
            ORCHESTRATOR_MODULE_DIR / "src" / "app" / "orchestrator" / "scripts"
        ).exists()

    def test_cli_signatures(self):
        tree = ast.parse(INIT_SCRIPT.read_text(encoding="utf-8"))
        functions = {
            node.name: node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        assert isinstance(functions["main"], ast.AsyncFunctionDef)
        assert isinstance(functions["parse_arguments"], ast.FunctionDef)
        for name in ("main", "parse_arguments"):
            arguments = functions[name].args
            positional = arguments.posonlyargs + arguments.args
            assert positional[0].arg == "argv"
            # Defaults align with the last positional parameters.
            first_default = len(positional) - len(arguments.defaults)
            assert first_default == 0
            assert isinstance(arguments.defaults[0], ast.Constant)
            assert arguments.defaults[0].value is None
