"""Tests for app.orchestrator.bootstrap and the shipped scaffold template (M6)."""

import ast
import asyncio
import configparser
import json
import logging
import posixpath
import re
import shutil
import subprocess
import sys
import tomllib
import types
from pathlib import Path

import pytest

import app.orchestrator.bootstrap as bootstrap

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE_DIR = REPO_ROOT / "scaffold" / "epoch-framework"
TEMPLATE = "epoch-framework"
BOOTSTRAP_SOURCE = (
    REPO_ROOT / "modules" / "orchestrator" / "src" / "app" / "orchestrator" / "bootstrap.py"
)
LOGGER_NAME = bootstrap.logger.name

COMPOSE_OK = (
    'name: "{{PROJECT_NAME}}"\n'
    "\n"
    "services:\n"
    "  delta:\n"
    "    image: x\n"
    "    volumes:\n"
    "      - ${HOST_PROJECT_ROOT}/modules:/app/modules\n"
    "\n"
    "networks:\n"
    "  delta_network:\n"
    "    driver: bridge\n"
)

TEMPLATE_FILES = [
    "docker-compose.yml",
    "Dockerfile",
    "pyproject.toml",
    "pytest.ini",
    "modules/core/pyproject.toml",
    "modules/orchestrator/pyproject.toml",
    "poetry.lock",
    "modules/core/poetry.lock",
    "modules/orchestrator/poetry.lock",
    "modules/core/src/app/__init__.py",
    "modules/core/src/app/core/__init__.py",
    "modules/orchestrator/src/app/__init__.py",
    "modules/orchestrator/src/app/orchestrator/__init__.py",
    "CLAUDE.md",
    "README.md",
    ".gitignore",
    ".env.example",
    ".python-version",
    ".claude/settings.json",
    ".claude/log_event.py",
    ".claude/guard_shell.py",
    ".claude/fence.py",
    "scripts/verify.py",
    "modules/orchestrator/scripts/__init__.py",
    "modules/orchestrator/scripts/__main__.py",
]


# --------------------------------------------------------------------------- helpers


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def seed_template(template_dir: Path, compose: str | None = COMPOSE_OK) -> None:
    """Seed a minimal synthetic template (no placeholder outside compose `name:`)."""
    if compose is not None:
        _write(template_dir / "docker-compose.yml", compose)
    _write(template_dir / "CLAUDE.md", "# General project file (no role)\n")
    _write(template_dir / "pytest.ini", "[pytest]\n")


def seed_framework(root: Path, compose: str | None = COMPOSE_OK) -> Path:
    """Seed `scaffold/<template>/` and `blueprints/` under a temporary framework root."""
    seed_template(root / "scaffold" / TEMPLATE, compose)
    _write(root / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", "# framework persona\n")
    _write(root / "blueprints" / "only_framework.md", "framework only\n")
    return root


def seed_real_hooks(root: Path) -> Path:
    """Copy the shipped template's `.claude/` hook files into `root`'s template."""
    hook_dir = root / "scaffold" / TEMPLATE / ".claude"
    hook_dir.mkdir(parents=True, exist_ok=True)
    for filename in ("settings.json", "log_event.py", "fence.py", "guard_shell.py"):
        shutil.copyfile(TEMPLATE_DIR / ".claude" / filename, hook_dir / filename)
    return hook_dir


def seed_satellite(sat: Path) -> Path:
    """A satellite source root: a template without docker-compose.yml, its own persona."""
    _write(sat / "scaffold" / TEMPLATE / "README.md", "# {{PROJECT_NAME}} satellite\n")
    _write(sat / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", "# satellite persona\n")
    return sat


@pytest.fixture
def framework_root(tmp_path, monkeypatch):
    root = seed_framework(tmp_path / "fw")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture
def shipped_root(tmp_path, monkeypatch):
    """A temporary framework root holding the SHIPPED scaffold template."""
    root = tmp_path / "fw_shipped"
    shutil.copytree(
        TEMPLATE_DIR,
        root / "scaffold" / TEMPLATE,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(REPO_ROOT / "blueprints", root / "blueprints")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


class _FakeProc:
    def __init__(self, returncode: int, stderr: bytes) -> None:
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return b"", self._stderr


class GitRecorder:
    def __init__(self) -> None:
        self.argv: list[tuple] = []
        self.kwargs: list[dict] = []
        self.returncode = 0
        self.stderr = b""


@pytest.fixture
def git(monkeypatch):
    """Replace the subprocess launcher; record every call."""
    recorder = GitRecorder()

    async def fake_exec(*argv, **kwargs):
        recorder.argv.append(argv)
        recorder.kwargs.append(kwargs)
        return _FakeProc(recorder.returncode, recorder.stderr)

    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake_exec)
    return recorder


def run(coro):
    return asyncio.run(coro)


def bootstrap_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER_NAME]


def patch_app_exists(monkeypatch, app_exists: bool) -> None:
    real_exists = Path.exists

    def fake_exists(self, *args, **kwargs):
        if str(self) == "/app":
            return app_exists
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)


# ----------------------------------------------------------------- module-shape guards


class TestNoModuleLevelYaml:
    def test_no_yaml_import_in_top_level_statements(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                assert all(a.name.split(".")[0] != "yaml" for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "yaml"

    def test_top_level_imports_are_standard_library_only(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        imported = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert imported
        assert imported <= set(sys.stdlib_module_names)

    def test_copytree_oserror_propagates_unwrapped(self, framework_root, git, monkeypatch):
        boom = OSError("disk exploded")

        def fake_copytree(*args, **kwargs):
            raise boom

        monkeypatch.setattr(bootstrap.shutil, "copytree", fake_copytree)
        with pytest.raises(OSError) as exc:
            run(bootstrap.init_project("proj"))
        assert exc.value is boom
        assert not isinstance(exc.value, bootstrap.BootstrapError)
        assert git.argv == []

    def test_legacy_project_root_placeholder_absent_from_source(self):
        assert "{{PROJECT_ROOT}}" not in BOOTSTRAP_SOURCE.read_text(encoding="utf-8")

    def test_module_logger_is_bound_to_module_name(self):
        assert bootstrap.logger.name == bootstrap.__name__


class TestContainerDetection:
    def test_single_module_level_definition(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        defs = [
            n
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == "_is_running_in_container"
        ]
        assert len(defs) == 1
        assert defs[0] in tree.body

    @pytest.mark.parametrize("present", [True, False])
    def test_probes_dockerenv_marker(self, monkeypatch, present):
        probed = []

        def fake_exists(self, *args, **kwargs):
            probed.append(str(self))
            return present

        monkeypatch.setattr(Path, "exists", fake_exists)
        assert bootstrap._is_running_in_container() is present
        assert probed == ["/.dockerenv"]


# ------------------------------------------------------------------ _framework_root()


class TestFrameworkRoot:
    def test_env_var_wins(self, tmp_path, monkeypatch):
        patch_app_exists(monkeypatch, True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "explicit"))
        assert bootstrap._framework_root() == tmp_path / "explicit"

    def test_app_used_when_env_unset_and_app_exists(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        patch_app_exists(monkeypatch, True)
        result = bootstrap._framework_root()
        assert result == Path("/app")
        assert result != Path.cwd()

    def test_cwd_fallback_when_env_unset_and_app_absent(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        patch_app_exists(monkeypatch, False)
        assert bootstrap._framework_root() == Path.cwd()
        assert bootstrap._framework_root() == tmp_path.resolve()

    def test_empty_env_var_falls_through_to_app(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        patch_app_exists(monkeypatch, True)
        assert bootstrap._framework_root() == Path("/app")


# ---------------------------------------------------------------------- Phase 1


class TestValidation:
    def test_validation_does_not_parse_yaml(self, framework_root, git, monkeypatch):
        class Exploding(types.ModuleType):
            def __getattr__(self, attr):
                raise AssertionError(f"yaml.{attr} used during init_project")

        monkeypatch.setitem(sys.modules, "yaml", Exploding("yaml"))
        result = run(bootstrap.init_project("proj"))
        assert result == framework_root / "data" / "proj"

    def test_valid_compose_passes(self, framework_root, git):
        assert run(bootstrap.init_project("proj")).is_dir()

    def test_indented_services_fails(self, tmp_path, monkeypatch, git):
        compose = 'name: "{{PROJECT_NAME}}"\n\n  services:\n    delta:\n      image: x\n'
        root = seed_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        with pytest.raises(bootstrap.BlueprintValidationError):
            run(bootstrap.init_project("proj"))
        assert not (root / "data" / "proj").exists()

    def test_accepts_services_with_trailing_comment(self, tmp_path, monkeypatch, git):
        compose = (
            'name: "{{PROJECT_NAME}}"\n\nservices:  # the services\n  delta:\n    image: x\n'
        )
        root = seed_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        assert run(bootstrap.init_project("proj")).is_dir()

    def test_column_zero_comment_between_services_and_delta_passes(
        self, tmp_path, monkeypatch, git
    ):
        compose = (
            'name: "{{PROJECT_NAME}}"\n\nservices:\n# a comment is not a top-level key\n'
            "  delta:\n    image: x\n"
        )
        root = seed_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        assert run(bootstrap.init_project("proj")).is_dir()

    def test_delta_db_without_delta_fails(self, tmp_path, monkeypatch, git):
        compose = 'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta-db:\n    image: x\n'
        root = seed_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        with pytest.raises(bootstrap.BlueprintValidationError):
            run(bootstrap.init_project("proj"))
        assert not (root / "data" / "proj").exists()
        assert git.argv == []

    def test_delta_under_networks_alone_fails(self, tmp_path, monkeypatch, git):
        compose = (
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  web:\n    image: x\n\n'
            "networks:\n  delta:\n    driver: bridge\n"
        )
        root = seed_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        with pytest.raises(bootstrap.BlueprintValidationError):
            run(bootstrap.init_project("proj"))
        assert not (root / "data" / "proj").exists()

    def test_project_name_on_non_name_line_fails_and_leaves_nothing(
        self, tmp_path, monkeypatch, git
    ):
        compose = COMPOSE_OK.replace("image: x", 'image: "{{PROJECT_NAME}}"')
        root = seed_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        with pytest.raises(bootstrap.BlueprintValidationError):
            run(bootstrap.init_project("proj"))
        assert not (root / "data" / "proj").exists()

    def test_validation_failure_runs_no_git(self, tmp_path, monkeypatch, git):
        compose = 'name: "{{PROJECT_NAME}}"\n\nservices:\n  other:\n    image: x\n'
        root = seed_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        with pytest.raises(bootstrap.BlueprintValidationError):
            run(bootstrap.init_project("proj"))
        assert git.argv == []
        assert not (root / "data").exists()

    def test_missing_compose_in_existing_template_fails_without_source(
        self, tmp_path, monkeypatch, git
    ):
        root = seed_framework(tmp_path / "fw", compose=None)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        with pytest.raises(bootstrap.BlueprintValidationError):
            run(bootstrap.init_project("proj"))
        assert not (root / "data" / "proj").exists()

    def test_shipped_scaffold_succeeds(self, shipped_root, git):
        result = run(bootstrap.init_project("proj"))
        assert result == shipped_root / "data" / "proj"
        compose = (result / "docker-compose.yml").read_text(encoding="utf-8")
        assert 'name: "proj"' in compose.splitlines()
        assert "{{PROJECT_NAME}}" not in compose
        # The shipped compose has a top-level networks: after services:, which synthetic
        # fixtures often lack.
        lines = compose.splitlines()
        assert lines.index("services:") < lines.index("networks:")

    def test_scripts_package_files_reach_target(self, shipped_root, git):
        result = run(bootstrap.init_project("proj"))
        for filename in ("__init__.py", "__main__.py"):
            path = result / "modules" / "orchestrator" / "scripts" / filename
            assert path.is_file() and not path.is_symlink()


# ------------------------------------------------------------------ Phases 2 and 3


class TestPhase2Replication:
    def test_existing_project_dir_raises_with_zero_git(self, framework_root, git):
        target = framework_root / "data" / "proj"
        target.mkdir(parents=True)
        with pytest.raises(bootstrap.BootstrapError) as exc:
            run(bootstrap.init_project("proj"))
        assert str(exc.value) == f"Project directory already exists: {target}"
        assert git.argv == []

    def test_existing_dir_check_precedes_template_check(self, tmp_path, monkeypatch, git):
        root = tmp_path / "fw"
        (root / "data" / "proj").mkdir(parents=True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        with pytest.raises(bootstrap.BootstrapError) as exc:
            run(bootstrap.init_project("proj"))
        assert str(exc.value) == f"Project directory already exists: {root / 'data' / 'proj'}"
        assert git.argv == []

    def test_missing_template_creates_bare_project(self, framework_root, git, caplog):
        template_dir = framework_root / "scaffold" / TEMPLATE
        shutil.rmtree(template_dir)
        _write(framework_root / "scaffold" / "other" / "x.txt", "x")
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        result = run(bootstrap.init_project("proj"))
        assert result == framework_root / "data" / "proj"
        assert result.is_dir()
        assert not (result / "docker-compose.yml").exists()
        messages = [r.getMessage() for r in bootstrap_records(caplog)]
        # The %s is the ABSENT template directory, not the project.
        assert (
            f"Template subdirectory absent, creating bare project: {template_dir}" in messages
        )
        assert messages.count(
            f"Template subdirectory absent, creating bare project: {template_dir}"
        ) == 1
        assert git.argv == [("git", "init")]


class TestPhase3Templating:
    def test_templating_reaches_nested_files_and_exact_suffix_set(self, tmp_path, monkeypatch, git):
        root = seed_framework(tmp_path / "fw")
        template = root / "scaffold" / TEMPLATE
        body = "id: {{PROJECT_NAME}} end\n"
        for rel in ("extra.yml", "deep/er/b.yaml", "c.toml", "sub/d.md", "e.py", "f.txt"):
            _write(template / rel, body)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        target = run(bootstrap.init_project("myproj"))
        for rel in ("extra.yml", "deep/er/b.yaml", "c.toml", "sub/d.md"):
            assert (target / rel).read_text(encoding="utf-8") == "id: myproj end\n"
        for rel in ("e.py", "f.txt"):
            assert (target / rel).read_text(encoding="utf-8") == body
        assert (target / "docker-compose.yml").read_text(encoding="utf-8").startswith(
            'name: "myproj"\n'
        )

    def test_no_host_path_substitution(self, framework_root, git, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")
        target = run(bootstrap.init_project("proj"))
        compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert "/decoy/host/root" not in compose
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in compose


# ---------------------------------------------------------------------- Phase 4


class TestPhase4AssetTrees:
    def test_tuple_names_two_trees(self):
        assert bootstrap._REPLICATED_ASSET_TREES == ("blueprints", "scaffold")

    def test_destination_tree_is_overwritten(self, framework_root, git):
        _write(framework_root / "scaffold" / TEMPLATE / "blueprints" / "stale.txt", "stale")
        target = run(bootstrap.init_project("proj"))
        assert not (target / "blueprints" / "stale.txt").exists()
        assert (target / "blueprints" / "only_framework.md").read_text() == "framework only\n"

    def test_missing_source_tree_is_skipped_and_logged(self, framework_root, git, caplog):
        shutil.rmtree(framework_root / "blueprints")
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        target = run(bootstrap.init_project("proj"))
        assert not (target / "blueprints").exists()
        assert (target / "scaffold").is_dir()
        skipped = [
            r for r in bootstrap_records(caplog) if r.msg == "Replication source absent, skipping: %s"
        ]
        assert len(skipped) == 1
        assert skipped[0].getMessage() == (
            f"Replication source absent, skipping: {framework_root / 'blueprints'}"
        )

    def test_unprescribed_subtrees_arrive(self, framework_root, git):
        _write(framework_root / "blueprints" / "zz_never_prescribed" / "deep" / "f.txt", "hello")
        target = run(bootstrap.init_project("proj"))
        assert (target / "blueprints" / "zz_never_prescribed" / "deep" / "f.txt").read_text() == "hello"

    def test_every_tree_arrives(self, framework_root, git):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            _write(framework_root / tree / f"marker_{tree}.txt", tree)
        target = run(bootstrap.init_project("proj"))
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / f"marker_{tree}.txt").read_text() == tree

    def test_named_paths_arrive(self, framework_root, git):
        target = run(bootstrap.init_project("proj"))
        assert (target / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()

    def test_placeholders_preserved_in_replicated_trees(self, framework_root, git):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            _write(framework_root / tree / "ph.md", "keep {{PROJECT_NAME}} here\n")
        target = run(bootstrap.init_project("proj"))
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / "ph.md").read_text() == "keep {{PROJECT_NAME}} here\n"
        # The compose file inside the replicated scaffold keeps its placeholder, while the
        # templated copy at the target root does not.
        replicated = target / "scaffold" / TEMPLATE / "docker-compose.yml"
        assert "{{PROJECT_NAME}}" in replicated.read_text()
        assert "{{PROJECT_NAME}}" not in (target / "docker-compose.yml").read_text()

    @pytest.mark.parametrize("persona", ["CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"])
    def test_engine_personas_cite_no_docs(self, persona):
        path = REPO_ROOT / "blueprints" / "personas" / persona
        assert path.is_file(), f"{persona} is missing from the framework root"
        assert re.search(r"docs/\S*\.md", path.read_text(encoding="utf-8")) is None

    def test_docs_do_not_travel(self, framework_root, git):
        _write(framework_root / "docs" / "guide.md", "public document")
        _write(framework_root / "README.md", "framework readme")
        target = run(bootstrap.init_project("proj"))
        assert not (target / "docs").exists()
        assert not (target / "README.md").exists()


class TestPhase45Retired:
    def test_target_claude_md_is_template_copy(self, framework_root, git):
        target = run(bootstrap.init_project("proj"))
        template_claude = framework_root / "scaffold" / TEMPLATE / "CLAUDE.md"
        assert (target / "CLAUDE.md").read_bytes() == template_claude.read_bytes()
        persona = target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        assert persona.is_file()
        assert (target / "CLAUDE.md").read_bytes() != persona.read_bytes()

    def test_framework_claude_md_is_general_project_file(self):
        framework_claude = REPO_ROOT / "CLAUDE.md"
        template_claude = TEMPLATE_DIR / "CLAUDE.md"
        assert framework_claude.is_file(), "framework CLAUDE.md is absent"
        assert template_claude.is_file(), "template CLAUDE.md is absent"
        assert framework_claude.read_bytes() == template_claude.read_bytes()
        assert "You are the **Claude Coding Agent**" not in framework_claude.read_text(
            encoding="utf-8"
        )


# -------------------------------------------------------------------- Phase 4.6


def _commands(config: dict) -> list[str]:
    return [
        hook["command"]
        for entries in config["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
    ]


class TestPhase46Satellite:
    def _guard_extra(self, hook_dir: Path) -> dict:
        config = json.loads((hook_dir / "settings.json").read_text())
        config["hooks"]["PreToolUse"].append(
            {
                "matcher": "Extra",
                "hooks": [{"type": "command", "command": 'python3 "x/guard_shell.py"'}],
            }
        )
        (hook_dir / "settings.json").write_text(json.dumps(config, indent=2) + "\n")
        return json.loads(TEMPLATE_DIR.joinpath(".claude", "settings.json").read_text())

    def test_satellite_installs_sanitized_hooks(self, framework_root, tmp_path, git):
        hook_dir = seed_real_hooks(framework_root)
        factory_config = self._guard_extra(hook_dir)
        sat = seed_satellite(tmp_path / "sat")
        target = run(bootstrap.init_project("proj", source=str(sat)))
        claude = target / ".claude"
        for filename in ("log_event.py", "fence.py"):
            assert (claude / filename).read_bytes() == (TEMPLATE_DIR / ".claude" / filename).read_bytes()
        assert not (claude / "guard_shell.py").exists()
        text = (claude / "settings.json").read_text()
        assert "guard_shell.py" not in text
        satellite_config = json.loads(text)
        factory_non_guard = [c for c in _commands(factory_config) if "guard_shell.py" not in c]
        assert _commands(satellite_config) == factory_non_guard
        assert set(satellite_config["hooks"]) == set(factory_config["hooks"])
        assert not any(
            e.get("matcher") == "Extra" for e in satellite_config["hooks"]["PreToolUse"]
        )
        assert text == json.dumps(satellite_config, indent=2) + "\n"

    def test_emptied_entries_and_events_are_removed(self, framework_root, tmp_path, git):
        hook_dir = seed_real_hooks(framework_root)
        guard = 'python3 "x/guard_shell.py"'
        factory = {
            "hooks": {
                "Keep": [{"hooks": [{"command": "keep"}, {"command": guard}]}],
                "OnlyGuard": [{"hooks": [{"command": guard}]}],
            }
        }
        (hook_dir / "settings.json").write_text(json.dumps(factory))
        sat = seed_satellite(tmp_path / "sat")
        target = run(bootstrap.init_project("proj", source=str(sat)))
        text = (target / ".claude" / "settings.json").read_text()
        expected = {"hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}}
        assert json.loads(text) == expected
        assert text == json.dumps(expected, indent=2) + "\n"

    @pytest.mark.parametrize("missing", ["settings.json", "log_event.py", "fence.py", "<dir>"])
    def test_missing_hook_source_installs_nothing(
        self, framework_root, tmp_path, git, caplog, missing
    ):
        hook_dir = seed_real_hooks(framework_root)
        if missing == "<dir>":
            shutil.rmtree(hook_dir)
        else:
            (hook_dir / missing).unlink()
        sat = seed_satellite(tmp_path / "sat")
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        target = run(bootstrap.init_project("proj", source=str(sat)))
        assert not (target / ".claude").exists()
        lines = [
            r.getMessage()
            for r in bootstrap_records(caplog)
            if r.msg == "Event hook source absent, skipping: %s"
        ]
        assert lines == [f"Event hook source absent, skipping: {hook_dir}"]

    def test_factory_build_settings_equal_template_bytes(self, framework_root, git):
        seed_real_hooks(framework_root)
        target = run(bootstrap.init_project("proj"))
        assert (target / ".claude" / "settings.json").read_bytes() == (
            TEMPLATE_DIR / ".claude" / "settings.json"
        ).read_bytes()
        assert not (target / ".ai").exists()

    def test_source_root_record_resolves_relative_source(
        self, framework_root, tmp_path, git, monkeypatch
    ):
        seed_real_hooks(framework_root)
        seed_satellite(tmp_path / "sat")
        monkeypatch.chdir(tmp_path)
        target = run(bootstrap.init_project("proj", source="sat"))
        record = target / ".ai" / "source_root"
        assert record.read_text() == f"{(tmp_path / 'sat').resolve()}\n"
        assert (tmp_path / "sat").resolve().is_absolute()


class TestSourceRoot:
    def test_satellite_template_without_compose_builds(self, framework_root, tmp_path, git):
        sat = seed_satellite(tmp_path / "sat")
        target = run(bootstrap.init_project("proj", source=str(sat)))
        assert target == framework_root / "data" / "proj"
        assert (target / "README.md").read_text() == "# proj satellite\n"
        persona = target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        assert persona.read_text() == "# satellite persona\n"
        assert (target / "scaffold" / TEMPLATE / "README.md").is_file()
        assert not (target / "blueprints" / "only_framework.md").exists()
        assert not (target / "scaffold" / TEMPLATE / "docker-compose.yml").exists()
        assert not (sat / "data").exists()

    def test_satellite_compose_without_delta_fails(self, framework_root, tmp_path, git):
        sat = seed_satellite(tmp_path / "sat")
        _write(
            sat / "scaffold" / TEMPLATE / "docker-compose.yml",
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  other:\n    image: x\n',
        )
        with pytest.raises(bootstrap.BlueprintValidationError):
            run(bootstrap.init_project("proj", source=str(sat)))
        assert not (framework_root / "data" / "proj").exists()
        assert git.argv == []

    @pytest.mark.parametrize("kind", ["missing", "regular_file"])
    def test_source_not_a_directory(self, framework_root, tmp_path, git, kind):
        path = tmp_path / "not_a_dir"
        if kind == "regular_file":
            path.write_text("i am a file")
        with pytest.raises(bootstrap.BootstrapError) as exc:
            run(bootstrap.init_project("proj", source=str(path)))
        assert str(exc.value) == f"Source root is not a directory: {path}"
        assert not (framework_root / "data" / "proj").exists()
        assert git.argv == []


# ------------------------------------------------------------------ Phases 5 and 6


class TestPhase5EnvAndPhase6Git:
    def test_env_file_is_empty_regular_file(self, framework_root, git):
        target = run(bootstrap.init_project("proj"))
        env = target / ".env"
        assert env.is_file() and not env.is_symlink()
        assert env.stat().st_size == 0

    def test_git_init_only_never_commits(self, framework_root, git):
        target = run(bootstrap.init_project("proj"))
        assert git.argv == [("git", "init")]
        assert git.kwargs[0]["stdin"] == asyncio.subprocess.DEVNULL
        assert git.kwargs[0]["cwd"] == str(target)

    def test_git_init_failure_message_is_stripped(self, framework_root, git):
        git.returncode = 128
        git.stderr = b"fatal: boom\n"
        target = framework_root / "data" / "proj"
        with pytest.raises(bootstrap.BootstrapError) as exc:
            run(bootstrap.init_project("proj"))
        assert str(exc.value) == f"git init failed in {target} (exit 128): fatal: boom"

    def test_real_git_init_creates_repository_without_commits(self, framework_root):
        target = run(bootstrap.init_project("proj"))
        assert (target / ".git").is_dir()
        log = subprocess.run(
            ["git", "log"], cwd=target, capture_output=True, text=True, timeout=10
        )
        assert log.returncode != 0  # no commits exist

    def test_init_project_logs_only_the_registered_info_lines(
        self, framework_root, tmp_path, git, caplog
    ):
        registered = {
            "Replication source absent, skipping: %s",
            "Template subdirectory absent, creating bare project: %s",
            "Event hook source absent, skipping: %s",
            "Target container %s-delta is up.",
        }
        caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
        run(bootstrap.init_project("plain"))
        assert bootstrap_records(caplog) == []  # a normal run logs nothing, no completion line

        shutil.rmtree(framework_root / "blueprints")
        shutil.rmtree(framework_root / "scaffold" / TEMPLATE)
        sat = seed_satellite(tmp_path / "sat")
        run(bootstrap.init_project("sat1", source=str(sat)))
        run(bootstrap.init_project("bare"))
        records = bootstrap_records(caplog)
        assert records
        assert {r.msg for r in records} <= registered
        assert all(r.levelno == logging.INFO for r in records)
        assert not any("initialized" in r.getMessage().lower() for r in records)

    def test_return_is_not_resolved(self, tmp_path, monkeypatch, git):
        real = seed_framework(tmp_path / "real")
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        result = run(bootstrap.init_project("proj"))
        assert result == link / "data" / "proj"
        assert result != real / "data" / "proj"
        assert result.is_dir()

    def test_init_project_reads_root_through_framework_root(
        self, framework_root, git, monkeypatch
    ):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(bootstrap, "_framework_root", lambda: framework_root)
        result = run(bootstrap.init_project("proj"))
        assert result == framework_root / "data" / "proj"
        assert result.is_dir()


# ------------------------------------------------------------ scaffold verification


def _compose() -> dict:
    import yaml  # container-only dependency, deferred to the test that needs it

    text = (TEMPLATE_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)


def dockerfile_forbidden_copies(lines: list[str]) -> list[str]:
    """Return COPY/ADD lines naming `blueprints` or a `data/` path as a source, in any form."""
    joined: list[str] = []
    buffer = ""
    for raw in lines:
        if raw.rstrip().endswith("\\"):
            buffer += raw.rstrip()[:-1] + " "
            continue
        joined.append(buffer + raw)
        buffer = ""
    offenders = []
    for line in joined:
        tokens = line.split()
        if not tokens or tokens[0].upper() not in ("COPY", "ADD"):
            continue
        sources = [t for t in tokens[1:-1] if not t.startswith("--")]
        for src in sources:
            norm = posixpath.normpath(src)
            if norm == "blueprints" or norm.startswith("blueprints/") or norm == "data" or norm.startswith("data/"):
                offenders.append(line)
                break
    return offenders


def dockerfile_copy_workdirs(lines: list[str]) -> list[str]:
    """Return the current WORKDIR at each `COPY modules/` line, walking in order."""
    workdir = "/"
    seen = []
    for line in lines:
        stripped = line.strip()
        if stripped.upper().startswith("WORKDIR "):
            path = stripped.split(None, 1)[1].strip()
            workdir = posixpath.normpath(posixpath.join(workdir, path))
        elif stripped.startswith("COPY modules/"):
            seen.append(workdir)
    return seen


def _min_version(spec: str) -> tuple[int, int]:
    match = re.search(r"(\d+)\.(\d+)", spec)
    assert match, spec
    return int(match.group(1)), int(match.group(2))


class TestScaffoldTemplate:
    @pytest.mark.parametrize("rel", TEMPLATE_FILES)
    def test_inventory_file_exists(self, rel):
        assert (TEMPLATE_DIR / rel).is_file(), rel

    def test_inventory_arity(self):
        assert len(set(TEMPLATE_FILES)) == 25

    # -- docker-compose.yml bullets
    def test_b01_project_name_only_in_name_field_service_is_delta(self):
        text = (TEMPLATE_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        assert text.count("{{PROJECT_NAME}}") == 1
        holders = [ln for ln in text.splitlines() if "{{PROJECT_NAME}}" in ln]
        assert holders[0].startswith("name:")
        assert set(_compose()["services"]) == {"delta"}

    def test_b02_no_project_root_placeholder_uses_native_substitution(self):
        text = (TEMPLATE_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        assert "{{PROJECT_ROOT}}" not in text
        assert "${HOST_PROJECT_ROOT}" in text

    def test_b03_no_container_name(self):
        text = (TEMPLATE_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        assert "container_name" not in text
        assert "container_name" not in _compose()["services"]["delta"]

    def test_b04_volume_sources_use_host_project_root(self):
        volumes = _compose()["services"]["delta"]["volumes"]
        assert "/var/run/docker.sock:/var/run/docker.sock" in volumes
        for volume in volumes:
            source = volume.split(":")[0]
            if source == "/var/run/docker.sock":
                continue
            assert source.startswith("${HOST_PROJECT_ROOT}/"), volume
            assert not source.startswith("./")

    def test_b05_env_file(self):
        assert _compose()["services"]["delta"]["env_file"] == [".env"]

    def test_b06_ai_mount(self):
        assert "${HOST_PROJECT_ROOT}/.ai:/app/.ai" in _compose()["services"]["delta"]["volumes"]

    def test_b07_asset_and_data_mounts(self):
        volumes = _compose()["services"]["delta"]["volumes"]
        for mount in (
            "${HOST_PROJECT_ROOT}/blueprints:/app/blueprints",
            "${HOST_PROJECT_ROOT}/scaffold:/app/scaffold",
            "${HOST_PROJECT_ROOT}/data:/app/data",
        ):
            assert mount in volumes

    def test_b08_module_pytest_and_claude_mounts(self):
        volumes = _compose()["services"]["delta"]["volumes"]
        for mount in (
            "${HOST_PROJECT_ROOT}/modules:/app/modules",
            "${HOST_PROJECT_ROOT}/pytest.ini:/app/pytest.ini",
            "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro",
        ):
            assert mount in volumes

    def test_b11_delta_network_bridge(self):
        compose = _compose()
        assert compose["networks"]["delta_network"]["driver"] == "bridge"
        assert "delta_network" in compose["services"]["delta"]["networks"]

    def test_b12_docker_socket_mount(self):
        volumes = _compose()["services"]["delta"]["volumes"]
        assert "/var/run/docker.sock:/var/run/docker.sock" in volumes

    def test_b13_environment_entries(self):
        env = _compose()["services"]["delta"]["environment"]
        for entry in (
            "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator",
            "DELTA_BLUEPRINTS_DIR=/app/blueprints",
            "PYTHONUNBUFFERED=1",
        ):
            assert entry in env

    def test_b14_command(self):
        assert _compose()["services"]["delta"]["command"] == "tail -f /dev/null"

    def test_b18_init_true(self):
        assert _compose()["services"]["delta"]["init"] is True

    # -- Dockerfile bullets
    def test_b09_dockerfile_never_copies_blueprints_or_data(self):
        lines = (TEMPLATE_DIR / "Dockerfile").read_text(encoding="utf-8").splitlines()
        assert dockerfile_forbidden_copies(lines) == []
        for decoy in (
            "COPY --chown=x blueprints/ /app/blueprints",
            "ADD blueprints/ /app/blueprints",
            "COPY ./data/ /app/data",
        ):
            assert dockerfile_forbidden_copies([*lines, decoy]) == [decoy]

    def test_b10_workdir_is_app_at_every_modules_copy(self):
        lines = (TEMPLATE_DIR / "Dockerfile").read_text(encoding="utf-8").splitlines()
        workdirs = dockerfile_copy_workdirs(lines)
        assert len(workdirs) == 3
        assert workdirs == ["/app"] * 3

    def test_b10_walk_detects_a_missing_workdir_reset(self):
        broken = ["WORKDIR /app", "WORKDIR /app/modules/core", "COPY modules/ ./modules/"]
        assert dockerfile_copy_workdirs(broken) == ["/app/modules/core"]

    # -- pytest.ini / pyproject bullets
    def test_b15_pytest_ini_keys_and_asyncio_floor(self):
        parser = configparser.ConfigParser()
        parser.read(TEMPLATE_DIR / "pytest.ini", encoding="utf-8")
        section = parser["pytest"]
        assert section["asyncio_mode"] == "auto"
        assert section["asyncio_default_fixture_loop_scope"] == "function"
        assert section["filterwarnings"] == "error"
        for rel in ("pyproject.toml", "modules/core/pyproject.toml", "modules/orchestrator/pyproject.toml"):
            data = tomllib.loads((TEMPLATE_DIR / rel).read_text(encoding="utf-8"))
            spec = data["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
            assert _min_version(spec) >= (0, 24), rel

    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_b16_module_packages(self, module):
        data = tomllib.loads((TEMPLATE_DIR / "modules" / module / "pyproject.toml").read_text())
        assert data["tool"]["poetry"]["packages"] == [{"include": "app", "from": "src"}]

    def test_b17_claude_directory(self):
        names = {p.name for p in (TEMPLATE_DIR / ".claude").iterdir() if p.is_file()}
        assert {"settings.json", "log_event.py", "guard_shell.py", "fence.py"} <= names

    def test_root_pyproject_is_pep621_with_poetry_packages(self):
        data = tomllib.loads((TEMPLATE_DIR / "pyproject.toml").read_text(encoding="utf-8"))
        assert "project" in data
        assert "packages" in data["tool"]["poetry"]

    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_module_locks_match_framework_locks(self, module):
        template_lock = TEMPLATE_DIR / "modules" / module / "poetry.lock"
        framework_lock = REPO_ROOT / "modules" / module / "poetry.lock"
        assert framework_lock.is_file()
        assert template_lock.read_bytes() == framework_lock.read_bytes()

    def test_gitignore_ignores_env_and_not_poetry_lock(self):
        lines = (TEMPLATE_DIR / ".gitignore").read_text(encoding="utf-8").splitlines()
        active = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
        assert ".env" in active
        assert not any("poetry.lock" in ln for ln in active)

    # -- namespace packages and pytest.ini
    @pytest.mark.parametrize(
        "path",
        [
            REPO_ROOT / "modules" / "core" / "src" / "app" / "__init__.py",
            REPO_ROOT / "modules" / "orchestrator" / "src" / "app" / "__init__.py",
            TEMPLATE_DIR / "modules" / "core" / "src" / "app" / "__init__.py",
            TEMPLATE_DIR / "modules" / "orchestrator" / "src" / "app" / "__init__.py",
        ],
        ids=["fw-core", "fw-orchestrator", "tpl-core", "tpl-orchestrator"],
    )
    def test_namespace_init_declares_extend_path(self, path):
        module = ast.parse(path.read_text(encoding="utf-8"))
        dumped = [ast.dump(stmt) for stmt in module.body]
        for expected in (
            "from pkgutil import extend_path",
            "__path__ = extend_path(__path__, __name__)",
        ):
            assert ast.dump(ast.parse(expected).body[0]) in dumped

    def test_root_pytest_ini_pythonpath(self):
        parser = configparser.ConfigParser()
        parser.read(REPO_ROOT / "pytest.ini", encoding="utf-8")
        assert parser["pytest"]["pythonpath"] == (
            "modules/core/src modules/orchestrator/src modules/orchestrator"
        )

    def test_collect_only_collects_nothing_from_data(self):
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert [ln for ln in result.stdout.splitlines() if ln.startswith("data/")] == []


# ======================================================================== M7: runtime

from unittest.mock import call  # noqa: E402

TARGET_NAME = "demo"
COMPOSE_NAMED = f"name: {TARGET_NAME}\nservices:\n  delta:\n    image: x\n"
GUARD_RE = "Target .env file"


class _RuntimeProc:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


class RuntimeRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []
        self.compose_returncode = 0
        self.compose_stderr = b""
        self.poll_outputs: list[tuple[int, bytes]] = [(0, b"Up 2 seconds\n")]

    @property
    def compose_calls(self):
        return [c for c in self.calls if c[0][:2] == ("docker", "compose")]

    @property
    def poll_calls(self):
        return [c for c in self.calls if c[0][:2] == ("docker", "ps")]


@pytest.fixture
def runtime(monkeypatch):
    rec = RuntimeRecorder()

    async def fake_exec(*argv, **kwargs):
        rec.calls.append((argv, kwargs))
        if argv[:2] == ("docker", "compose"):
            return _RuntimeProc(rec.compose_returncode, b"", rec.compose_stderr)
        index = min(len(rec.poll_calls) - 1, len(rec.poll_outputs) - 1)
        code, out = rec.poll_outputs[index]
        return _RuntimeProc(code, out, b"")

    sleeper = _SleepRecorder()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(bootstrap.asyncio, "sleep", sleeper)
    rec.sleep = sleeper
    return rec


class _SleepRecorder:
    def __init__(self) -> None:
        self.await_args_list: list = []

    @property
    def call_count(self) -> int:
        return len(self.await_args_list)

    async def __call__(self, seconds):
        self.await_args_list.append(call(seconds))


def make_target(tmp_path: Path, env_text: str | None = "AUTO", compose: str = COMPOSE_NAMED) -> Path:
    target = tmp_path / "data" / TARGET_NAME
    target.mkdir(parents=True)
    (target / "docker-compose.yml").write_text(compose, encoding="utf-8")
    if env_text == "AUTO":
        env_text = f"HOST_PROJECT_ROOT={target.resolve()}\n"
    if env_text is not None:
        (target / ".env").write_text(env_text, encoding="utf-8")
    return target


@pytest.fixture
def host_branch(monkeypatch):
    monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: False)


@pytest.fixture
def fake_app_target(tmp_path, monkeypatch):
    """Make the tmp_path target report ``/app/data/<name>`` while its files stay under tmp_path."""
    target = (tmp_path / "data" / TARGET_NAME).absolute()
    app_path = Path("/app/data") / TARGET_NAME
    real_resolve, real_read_text, real_is_file = Path.resolve, Path.read_text, Path.is_file

    def remap(path):
        text = str(path)
        if text == str(app_path) or text.startswith(str(app_path) + "/"):
            return Path(str(target) + text[len(str(app_path)):])
        return path

    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, *a, **k: app_path if self == target or self == app_path else real_resolve(self, *a, **k),
    )
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: real_read_text(remap(self), *a, **k))
    monkeypatch.setattr(Path, "is_file", lambda self, *a, **k: real_is_file(remap(self), *a, **k))
    return target


class TestM7HelperInvariants:
    def test_single_helper_definition_is_module_level(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        defs = [
            n
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == "_is_running_in_container"
        ]
        assert len(defs) == 1 and defs[0] in tree.body

    def test_yaml_import_lives_inside_read_project_name(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        func = next(
            n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_read_project_name"
        )
        assert any(isinstance(n, ast.Import) and n.names[0].name == "yaml" for n in ast.walk(func))

    def test_maps_app_prefixed_path(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/app/data/demo")) == Path(
            "/host/root/data/demo"
        )

    @pytest.mark.parametrize("raw", ["/application/p", "/elsewhere/p"])
    def test_other_paths_pass_through_without_host_root(self, monkeypatch, raw):
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        assert bootstrap._translate_to_host_path(Path(raw)) == Path(raw)

    @pytest.mark.parametrize("value", [None, ""])
    def test_missing_or_empty_host_root_raises(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("HOST_PROJECT_ROOT", value)
        with pytest.raises(bootstrap.BootstrapError) as exc:
            bootstrap._translate_to_host_path(Path("/app/data/demo"))
        assert str(exc.value) == (
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )

    def test_parse_env_file_quoting(self, tmp_path):
        env = _write(
            tmp_path / ".env",
            "\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\nM='x\"\nN=\"'z'\"\n",
        )
        assert bootstrap._parse_env_file(env) == {
            "A": "b=c",
            "Q": "x",
            "D": "y",
            "M": "'x\"",
            "N": "'z'",
        }

    def test_parse_env_file_later_empty_declaration_wins(self, tmp_path):
        env = _write(tmp_path / ".env", "K=1\nK=\n")
        assert bootstrap._parse_env_file(env) == {"K": ""}


class TestReadProjectName:
    def test_returns_stripped_name(self, tmp_path):
        compose = _write(tmp_path / "c.yml", 'name: " demo "\n')
        assert bootstrap._read_project_name(compose) == "demo"

    def test_missing_file_propagates_unwrapped(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            bootstrap._read_project_name(tmp_path / "absent.yml")

    def test_whitespace_only_name_raises(self, tmp_path):
        compose = _write(tmp_path / "c.yml", 'name: "   "\n')
        with pytest.raises(bootstrap.BootstrapError) as exc:
            bootstrap._read_project_name(compose)
        assert str(exc.value).endswith("got: '   '")

    @pytest.mark.parametrize(
        "text", ["name: 5\n", "- a\n- b\n", "just a scalar\n", "services: {}\n", ""]
    )
    def test_non_string_name_raises(self, tmp_path, text):
        compose = _write(tmp_path / "c.yml", text)
        with pytest.raises(
            bootstrap.BootstrapError,
            match=r"Compose file at .* does not contain a string `name:` field; got: .*",
        ):
            bootstrap._read_project_name(compose)


class TestEnvMountGuard:
    def test_missing_env_raises_before_compose(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path, env_text=None)
        with pytest.raises(bootstrap.BootstrapError, match="Target .env file is missing"):
            run(bootstrap.start_target_runtime(target))
        assert runtime.calls == []

    @pytest.mark.parametrize(
        "env_text",
        [
            "",
            "OTHER=1\n",
            "HOST_PROJECT_ROOT=\n",
            'HOST_PROJECT_ROOT=""\n',
            "# HOST_PROJECT_ROOT=/somewhere\n",
        ],
    )
    def test_unset_host_root_raises_before_compose(self, tmp_path, runtime, host_branch, env_text):
        target = make_target(tmp_path, env_text=env_text)
        with pytest.raises(
            bootstrap.BootstrapError, match="Target .env file does not set HOST_PROJECT_ROOT"
        ):
            run(bootstrap.start_target_runtime(target))
        assert runtime.calls == []

    def test_wrong_basename_raises_before_compose(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path, env_text="HOST_PROJECT_ROOT=/host/other-name\n")
        with pytest.raises(bootstrap.BootstrapError, match="which is not this target's own root"):
            run(bootstrap.start_target_runtime(target))
        assert runtime.calls == []

    def test_right_basename_wrong_prefix_raises_before_compose(
        self, tmp_path, runtime, host_branch
    ):
        target = make_target(
            tmp_path, env_text=f"HOST_PROJECT_ROOT=/other/prefix/{TARGET_NAME}\n"
        )
        with pytest.raises(bootstrap.BootstrapError, match="which is not this target's own root"):
            run(bootstrap.start_target_runtime(target))
        assert runtime.calls == []

    def test_later_empty_declaration_wins(self, tmp_path, runtime, host_branch):
        root = (tmp_path / "data" / TARGET_NAME).resolve()
        target = make_target(tmp_path, env_text=f"HOST_PROJECT_ROOT={root}\nHOST_PROJECT_ROOT=\n")
        with pytest.raises(
            bootstrap.BootstrapError, match="Target .env file does not set HOST_PROJECT_ROOT"
        ):
            run(bootstrap.start_target_runtime(target))
        assert runtime.calls == []

    def test_directory_at_env_is_reported_missing(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path, env_text=None)
        (target / ".env").mkdir()
        with pytest.raises(bootstrap.BootstrapError, match="Target .env file is missing"):
            run(bootstrap.start_target_runtime(target))
        assert runtime.calls == []

    def test_error_template_equality(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path, env_text=None)
        root = target.resolve()
        with pytest.raises(bootstrap.BootstrapError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == (
            f"Target .env file is missing: {root / '.env'}. Target '{root.name}' must set "
            f"HOST_PROJECT_ROOT to its own host-absolute root, exactly: {root}. "
            "Copy .env.example to .env and set that value. It is the HOST_PROJECT_ROOT the "
            "target container receives in its own environment via `env_file`, and the one a "
            "manual `docker compose` run from the target directory interpolates into the "
            "volume paths."
        )

    def test_guard_runs_after_name_validation(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path, env_text=None, compose="services: {}\n")
        with pytest.raises(bootstrap.BootstrapError, match="does not contain a string `name:`"):
            run(bootstrap.start_target_runtime(target))


class TestComposeInvocation:
    def test_argv_only_carries_no_host_root(self, tmp_path, runtime, host_branch):
        """Concerns argv only: the root travels in ``env=``, so do not delete ``env=`` here."""
        target = make_target(tmp_path)
        run(bootstrap.start_target_runtime(target))
        (argv, _), = runtime.compose_calls
        assert argv == ("docker", "compose", "up", "-d", "--build")

    def test_compose_call_kwargs(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path)
        run(bootstrap.start_target_runtime(target))
        (_, kwargs), = runtime.compose_calls
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert isinstance(kwargs["cwd"], str)

    def test_compose_failure_raises_with_decoded_stderr(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path)
        runtime.compose_returncode = 17
        runtime.compose_stderr = b"  boom \xff failure\n"
        with pytest.raises(bootstrap.BootstrapError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == (
            "`docker compose up` failed (exit 17): boom \N{REPLACEMENT CHARACTER} failure"
        )
        assert runtime.poll_calls == []

    def test_decoy_host_root_replaced_by_target_root(
        self, tmp_path, runtime, host_branch, monkeypatch
    ):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/framework")
        target = make_target(tmp_path)
        run(bootstrap.start_target_runtime(target))
        (_, kwargs), = runtime.compose_calls
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == str(target.resolve())

    def test_in_container_app_path_env_carries_host_root(
        self, tmp_path, runtime, fake_app_target, monkeypatch
    ):
        monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: True)
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        make_target(tmp_path, env_text=f"HOST_PROJECT_ROOT=/host/root/data/{TARGET_NAME}\n")
        run(bootstrap.start_target_runtime(fake_app_target))
        (_, kwargs), = runtime.compose_calls
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == f"/host/root/data/{TARGET_NAME}"
        assert kwargs["cwd"] == f"/app/data/{TARGET_NAME}"

    def test_unrelated_env_var_survives(self, tmp_path, runtime, host_branch, monkeypatch):
        monkeypatch.setenv("M7_UNRELATED_VAR", "kept")
        target = make_target(tmp_path)
        run(bootstrap.start_target_runtime(target))
        (_, kwargs), = runtime.compose_calls
        assert kwargs["env"]["M7_UNRELATED_VAR"] == "kept"

    def test_files_byte_identical_after_call(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path)
        before = [(target / n).read_bytes() for n in ("docker-compose.yml", ".env")]
        run(bootstrap.start_target_runtime(target))
        after = [(target / n).read_bytes() for n in ("docker-compose.yml", ".env")]
        assert before == after


class TestContextAwareCwd:
    def test_host_side_uses_translated_path(
        self, tmp_path, runtime, fake_app_target, monkeypatch
    ):
        monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: False)
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        make_target(tmp_path, env_text=f"HOST_PROJECT_ROOT=/host/root/data/{TARGET_NAME}\n")
        run(bootstrap.start_target_runtime(fake_app_target))
        (_, kwargs), = runtime.compose_calls
        assert kwargs["cwd"] == f"/host/root/data/{TARGET_NAME}"

    def test_host_side_plain_target_uses_own_path(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path)
        run(bootstrap.start_target_runtime(target))
        (_, kwargs), = runtime.compose_calls
        assert kwargs["cwd"] == str(target.resolve())


class TestHealthCheck:
    def test_immediate_up_logs_and_returns(self, tmp_path, runtime, host_branch, caplog):
        target = make_target(tmp_path)
        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            assert run(bootstrap.start_target_runtime(target)) is None
        assert any(
            r.msg == "Target container %s-delta is up." and r.args == (TARGET_NAME,)
            for r in bootstrap_records(caplog)
        )
        assert runtime.sleep.call_count == 0

    def test_poll_arguments(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path)
        run(bootstrap.start_target_runtime(target))
        (argv, kwargs), = runtime.poll_calls
        assert argv == (
            "docker", "ps", "--filter", f"name={TARGET_NAME}-delta", "--format", "{{.Status}}"
        )
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE

    def test_success_decided_on_stdout_alone(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path)
        runtime.poll_outputs = [(1, b"Up 1 second\n")]
        assert run(bootstrap.start_target_runtime(target)) is None

    def test_retries_then_succeeds(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path)
        runtime.poll_outputs = [(0, b""), (0, b"Created\n"), (0, b"Up 1 second\n")]
        run(bootstrap.start_target_runtime(target))
        assert len(runtime.poll_calls) == 3
        assert runtime.sleep.await_args_list == [call(2)] * 2

    def test_timeout_after_30_attempts(self, tmp_path, runtime, host_branch):
        target = make_target(tmp_path)
        runtime.poll_outputs = [(0, b"")]
        with pytest.raises(TimeoutError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == (
            f"Container {TARGET_NAME}-delta did not report an 'Up' status after 30 attempts."
        )
        assert len(runtime.poll_calls) == 30
        assert runtime.sleep.call_count == 30
        assert runtime.sleep.await_args_list == [call(2)] * 30
