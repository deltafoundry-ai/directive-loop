"""Tests for the bootstrap core and the in-place verification of the scaffold template."""

import ast
import asyncio
import configparser
import json
import logging
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest
import yaml

from app.orchestrator import bootstrap
from app.orchestrator.bootstrap import (
    BlueprintValidationError,
    BootstrapError,
    init_project,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REPO_ROOT / "scaffold" / "epoch-framework"
BOOTSTRAP_LOGGER = "app.orchestrator.bootstrap"

REGISTERED_INFO_LINES = {
    "Replication source absent, skipping: %s",
    "Template subdirectory absent, creating bare project: %s",
    "Event hook source absent, skipping: %s",
    "Target container %s-delta is up.",
}

PERSONA_MARKER = "You are the **Claude Coding Agent**"

VALID_COMPOSE = """name: "{{PROJECT_NAME}}"

services:
  delta:
    image: example
    volumes:
      - ${HOST_PROJECT_ROOT}/modules:/app/modules
    networks:
      - phoenix_network

networks:
  phoenix_network:
    driver: bridge
"""


# --------------------------------------------------------------------------- fixtures


class GitRecorder:
    """Stand-in for ``asyncio.create_subprocess_exec`` that records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.kwargs: list[dict] = []
        self.returncode = 0
        self.stdout = b""
        self.stderr = b""

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)
        self.kwargs.append(kwargs)
        recorder = self

        class _Process:
            returncode = recorder.returncode

            async def communicate(self):
                return recorder.stdout, recorder.stderr

        return _Process()


def _seed_root(root: Path, compose: str = VALID_COMPOSE) -> None:
    template = root / "scaffold" / "epoch-framework"
    template.mkdir(parents=True)
    (template / "docker-compose.yml").write_text(compose)
    (template / "CLAUDE.md").write_text("# General project file\n")
    personas = root / "blueprints" / "personas"
    personas.mkdir(parents=True)
    (personas / "CLAUDE_CODING_AGENT.md").write_text(f"{PERSONA_MARKER}\n")


@pytest.fixture
def framework_root_real_git(tmp_path, monkeypatch) -> Path:
    """A temporary framework root; ``git`` is NOT faked."""
    root = tmp_path / "fw"
    _seed_root(root)
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture
def git(monkeypatch) -> GitRecorder:
    recorder = GitRecorder()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", recorder)
    return recorder


@pytest.fixture
def framework_root(framework_root_real_git, git) -> Path:
    """A temporary framework root with ``git`` faked and recorded."""
    return framework_root_real_git


def _write_compose(root: Path, text: str) -> None:
    (root / "scaffold" / "epoch-framework" / "docker-compose.yml").write_text(text)


def _copy_shipped_template(dst: Path) -> None:
    shutil.copytree(TEMPLATE, dst, ignore=shutil.ignore_patterns("__pycache__"))


def _patch_exists(monkeypatch, forced: dict[str, bool]) -> None:
    original = Path.exists

    def fake_exists(self, *args, **kwargs):
        if str(self) in forced:
            return forced[str(self)]
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)


def _bootstrap_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == BOOTSTRAP_LOGGER]


# --------------------------------------------------------------------------- helpers under test of the tests


def _top_level_imports(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def _forbidden_copy_sources(lines: list[str]) -> list[str]:
    """Return every COPY/ADD line that names ``blueprints`` or ``data/`` as a source."""
    offenders = []
    for line in lines:
        tokens = line.split()
        if not tokens or tokens[0].upper() not in {"COPY", "ADD"}:
            continue
        args = [t for t in tokens[1:] if not t.startswith("--")]
        for src in args[:-1]:
            norm = src[2:] if src.startswith("./") else src
            first = norm.split("/")[0]
            if first in {"blueprints", "data"}:
                offenders.append(line)
                break
    return offenders


def _version_floor(spec: str) -> tuple[int, int]:
    match = re.search(r"(\d+)\.(\d+)", spec)
    assert match, spec
    return int(match.group(1)), int(match.group(2))


def _compose() -> dict:
    return yaml.safe_load((TEMPLATE / "docker-compose.yml").read_text())


def _delta() -> dict:
    return _compose()["services"]["delta"]


def _dockerfile_lines() -> list[str]:
    return (TEMPLATE / "Dockerfile").read_text().splitlines()


# --------------------------------------------------------------------------- module guards


class TestNoModuleLevelYaml:
    def test_no_top_level_yaml_import(self):
        source = Path(bootstrap.__file__).read_text()
        imports = _top_level_imports(source)
        assert "yaml" not in imports
        assert "aiosqlite" not in imports

    def test_detector_can_fail(self):
        assert "yaml" in _top_level_imports("import yaml\n")
        assert "yaml" in _top_level_imports("from yaml import safe_load\n")
        assert "yaml" not in _top_level_imports("def f():\n    import yaml\n")

    def test_copytree_oserror_propagates_unwrapped(self, framework_root, monkeypatch):
        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(bootstrap.shutil, "copytree", boom)
        with pytest.raises(OSError) as exc:
            asyncio.run(init_project("proj"))
        assert not isinstance(exc.value, BootstrapError)
        assert str(exc.value) == "disk full"


class TestModuleSurface:
    def test_constants(self):
        assert bootstrap._REPLICATED_ASSET_TREES == ("blueprints", "scaffold")
        assert bootstrap._HOOK_SOURCE == Path("scaffold/epoch-framework/.claude")
        assert bootstrap._GUARD_HOOK == "guard_shell.py"
        assert bootstrap._SOURCE_RECORD == Path(".ai/source_root")

    def test_exceptions_are_plain_exceptions(self):
        assert issubclass(BlueprintValidationError, Exception)
        assert issubclass(BootstrapError, Exception)
        assert not issubclass(BootstrapError, BlueprintValidationError)

    def test_logger_binding(self):
        assert bootstrap.logger.name == BOOTSTRAP_LOGGER

    def test_container_probe_true(self, monkeypatch):
        _patch_exists(monkeypatch, {"/.dockerenv": True})
        assert bootstrap._is_running_in_container() is True

    def test_container_probe_false_ignores_env_vars(self, monkeypatch):
        _patch_exists(monkeypatch, {"/.dockerenv": False})
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "unix:///x")
        assert bootstrap._is_running_in_container() is False


class TestFrameworkRoot:
    def test_env_var_wins(self, tmp_path, monkeypatch):
        _patch_exists(monkeypatch, {"/app": True})
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "x"))
        assert bootstrap._framework_root() == tmp_path / "x"

    def test_app_used_when_env_unset_and_app_exists(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        _patch_exists(monkeypatch, {"/app": True})
        assert bootstrap._framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        _patch_exists(monkeypatch, {"/app": False})
        assert bootstrap._framework_root() == Path.cwd()
        assert bootstrap._framework_root() != Path("/app")

    def test_empty_env_var_falls_through(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        _patch_exists(monkeypatch, {"/app": True})
        assert bootstrap._framework_root() == Path("/app")


# --------------------------------------------------------------------------- scaffold verification

REQUIRED_TEMPLATE_FILES = [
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
    "scripts/verify.py",
    "modules/orchestrator/scripts/__init__.py",
    "modules/orchestrator/scripts/__main__.py",
]

CANONICAL_MOUNTS = [
    "${HOST_PROJECT_ROOT}/modules:/app/modules",
    "${HOST_PROJECT_ROOT}/pytest.ini:/app/pytest.ini",
    "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro",
    "${HOST_PROJECT_ROOT}/.ai:/app/.ai",
    "${HOST_PROJECT_ROOT}/blueprints:/app/blueprints",
    "${HOST_PROJECT_ROOT}/scaffold:/app/scaffold",
    "${HOST_PROJECT_ROOT}/data:/app/data",
]


class TestScaffoldTemplateVerification:
    def test_all_24_required_files_exist(self):
        assert len(REQUIRED_TEMPLATE_FILES) == 24
        missing = [f for f in REQUIRED_TEMPLATE_FILES if not (TEMPLATE / f).is_file()]
        assert missing == []

    # bullet 1
    def test_b01_project_name_only_in_name_field_service_is_delta(self):
        text = (TEMPLATE / "docker-compose.yml").read_text()
        assert text.count("{{PROJECT_NAME}}") == 1
        lines = [ln for ln in text.splitlines() if "{{PROJECT_NAME}}" in ln]
        assert len(lines) == 1 and lines[0].startswith("name:")
        assert list(_compose()["services"]) == ["delta"]

    # bullets 2 + 4
    def test_b02_b04_volume_sources_use_host_project_root(self):
        text = (TEMPLATE / "docker-compose.yml").read_text()
        assert "{{PROJECT_ROOT}}" not in text
        volumes = _delta()["volumes"]
        for volume in volumes:
            if volume == "/var/run/docker.sock:/var/run/docker.sock":
                continue
            source = volume.split(":")[0]
            assert source.startswith("${HOST_PROJECT_ROOT}/"), volume
            assert not source.startswith("./"), volume
        for mount in CANONICAL_MOUNTS:
            assert mount in volumes, mount

    # bullet 3
    def test_b03_no_container_name(self):
        assert "container_name" not in _delta()
        assert "container_name" not in (TEMPLATE / "docker-compose.yml").read_text()

    # bullet 5
    def test_b05_env_file(self):
        assert _delta()["env_file"] == [".env"]

    # bullet 6
    def test_b06_ai_mount(self):
        volumes = _delta()["volumes"]
        assert "${HOST_PROJECT_ROOT}/.ai:/app/.ai" in volumes
        assert "./.ai:/app/.ai" not in volumes

    # bullet 7
    def test_b07_blueprints_scaffold_data_mounts(self):
        volumes = _delta()["volumes"]
        for mount in (
            "${HOST_PROJECT_ROOT}/blueprints:/app/blueprints",
            "${HOST_PROJECT_ROOT}/scaffold:/app/scaffold",
            "${HOST_PROJECT_ROOT}/data:/app/data",
        ):
            assert mount in volumes, mount

    # bullet 8
    def test_b08_modules_pytest_claude_mounts(self):
        volumes = _delta()["volumes"]
        for mount in (
            "${HOST_PROJECT_ROOT}/modules:/app/modules",
            "${HOST_PROJECT_ROOT}/pytest.ini:/app/pytest.ini",
            "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro",
        ):
            assert mount in volumes, mount

    # bullet 9
    def test_b09_dockerfile_copies_no_blueprints_or_data(self):
        lines = _dockerfile_lines()
        assert _forbidden_copy_sources(lines) == []
        for decoy in (
            "COPY --chown=x blueprints/ /app/blueprints",
            "ADD blueprints/ /app/blueprints",
            "COPY ./data/ /app/data",
        ):
            assert _forbidden_copy_sources(lines + [decoy]) == [decoy]

    # bullet 10
    def test_b10_workdir_is_app_at_every_copy_modules_line(self):
        workdir = "/"
        copy_modules = 0
        for line in _dockerfile_lines():
            tokens = line.split()
            if not tokens:
                continue
            if tokens[0].upper() == "WORKDIR":
                workdir = tokens[1]
            elif tokens[0].upper() == "COPY" and line.split()[1].startswith("modules/"):
                copy_modules += 1
                assert workdir == "/app", line
        assert copy_modules == 3

    # bullet 11
    def test_b11_phoenix_network(self):
        compose = _compose()
        assert compose["networks"]["phoenix_network"]["driver"] == "bridge"
        assert "phoenix_network" in _delta()["networks"]

    # bullet 12
    def test_b12_docker_socket(self):
        assert "/var/run/docker.sock:/var/run/docker.sock" in _delta()["volumes"]

    # bullet 13
    def test_b13_environment(self):
        env = _delta()["environment"]
        assert (
            "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator"
            in env
        )
        assert "DELTA_BLUEPRINTS_DIR=/app/blueprints" in env
        assert "PYTHONUNBUFFERED=1" in env

    # bullet 14
    def test_b14_command(self):
        assert _delta()["command"] == "tail -f /dev/null"

    # bullet 15
    def test_b15_template_pytest_ini(self):
        parser = configparser.ConfigParser()
        parser.read(TEMPLATE / "pytest.ini")
        section = parser["pytest"]
        assert section["asyncio_mode"] == "auto"
        assert section["asyncio_default_fixture_loop_scope"] == "function"
        assert section["filterwarnings"] == "error"

    def test_b15_pytest_asyncio_floor(self):
        for rel in ("pyproject.toml", "modules/core/pyproject.toml", "modules/orchestrator/pyproject.toml"):
            data = tomllib.loads((TEMPLATE / rel).read_text())
            spec = data["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
            assert _version_floor(spec) >= (0, 24), rel

    def test_version_floor_compares_as_tuples(self):
        assert _version_floor("^1.4") >= (0, 24)
        assert _version_floor(">=0.100") >= (0, 24)  # a string compare would fail this
        assert not _version_floor("^0.23") >= (0, 24)

    # bullet 16
    def test_b16_module_packages(self):
        for rel in ("modules/core/pyproject.toml", "modules/orchestrator/pyproject.toml"):
            data = tomllib.loads((TEMPLATE / rel).read_text())
            assert data["tool"]["poetry"]["packages"] == [{"include": "app", "from": "src"}], rel

    # bullet 17
    def test_b17_claude_dir(self):
        for name in ("settings.json", "log_event.py", "guard_shell.py"):
            assert (TEMPLATE / ".claude" / name).is_file(), name

    # bullet 18
    def test_b18_init_true(self):
        assert _delta()["init"] is True

    # lock files, gitignore, root pyproject
    def test_module_locks_match_framework(self):
        for module in ("core", "orchestrator"):
            template_lock = (TEMPLATE / "modules" / module / "poetry.lock").read_bytes()
            framework_lock = (REPO_ROOT / "modules" / module / "poetry.lock").read_bytes()
            assert template_lock == framework_lock, module
        assert (TEMPLATE / "poetry.lock").is_file()

    def test_gitignore_lines(self):
        lines = [
            ln.strip()
            for ln in (TEMPLATE / ".gitignore").read_text().splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert not [ln for ln in lines if "poetry.lock" in ln]
        assert ".env" in lines

    def test_root_pyproject_is_pep621(self):
        data = tomllib.loads((TEMPLATE / "pyproject.toml").read_text())
        assert "project" in data
        assert "packages" in data["tool"]["poetry"]


class TestRootPytestIni:
    def test_pythonpath_exact(self):
        parser = configparser.ConfigParser()
        parser.read(REPO_ROOT / "pytest.ini")
        entries = parser["pytest"]["pythonpath"].split()
        assert entries == ["modules/core/src", "modules/orchestrator/src", "modules/orchestrator"]
        assert "modules/core" not in entries


class TestNamespacePackages:
    PATHS = [
        REPO_ROOT / "modules/core/src/app/__init__.py",
        REPO_ROOT / "modules/orchestrator/src/app/__init__.py",
        TEMPLATE / "modules/core/src/app/__init__.py",
        TEMPLATE / "modules/orchestrator/src/app/__init__.py",
    ]

    @pytest.mark.parametrize("path", PATHS, ids=lambda p: str(p.relative_to(REPO_ROOT)))
    def test_extend_path_statements(self, path):
        body = [ast.dump(n) for n in ast.parse(path.read_text()).body]
        for stmt in (
            "from pkgutil import extend_path",
            "__path__ = extend_path(__path__, __name__)",
        ):
            assert ast.dump(ast.parse(stmt).body[0]) in body, stmt

    def test_ast_check_ignores_comments(self, tmp_path):
        commented = "# from pkgutil import extend_path\n# __path__ = extend_path(__path__, __name__)\n"
        body = [ast.dump(n) for n in ast.parse(commented).body]
        assert ast.dump(ast.parse("from pkgutil import extend_path").body[0]) not in body


# --------------------------------------------------------------------------- Phase 1


class TestPhase1Validation:
    def _fails(self, framework_root, git, compose: str):
        _write_compose(framework_root, compose)
        with pytest.raises(BlueprintValidationError):
            asyncio.run(init_project("proj"))
        assert not (framework_root / "data" / "proj").exists()
        assert git.calls == []

    def test_validation_does_not_parse_yaml(self, framework_root, monkeypatch):
        class Exploding:
            def __getattr__(self, name):
                raise AssertionError(f"yaml.{name} touched")

        monkeypatch.setitem(sys.modules, "yaml", Exploding())
        result = asyncio.run(init_project("proj"))
        assert result == framework_root / "data" / "proj"

    def test_accepts_services_with_trailing_comment(self, framework_root):
        _write_compose(framework_root, VALID_COMPOSE.replace("services:", "services:  # comment"))
        assert asyncio.run(init_project("proj")) == framework_root / "data" / "proj"

    def test_indented_services_fails(self, framework_root, git):
        self._fails(framework_root, git, 'name: "{{PROJECT_NAME}}"\nx:\n  services:\n    delta:\n      image: a\n')

    def test_column0_comment_between_services_and_delta_passes(self, framework_root):
        _write_compose(
            framework_root,
            'name: "{{PROJECT_NAME}}"\nservices:\n# a comment\n  delta:\n    image: a\n',
        )
        assert asyncio.run(init_project("proj")).is_dir()

    def test_delta_db_fails(self, framework_root, git):
        self._fails(framework_root, git, 'name: "{{PROJECT_NAME}}"\nservices:\n  delta-db:\n    image: a\n')

    def test_delta_with_trailing_comment_fails(self, framework_root, git):
        self._fails(framework_root, git, 'name: "{{PROJECT_NAME}}"\nservices:\n  delta:  # c\n    image: a\n')

    def test_delta_under_networks_alone_fails(self, framework_root, git):
        self._fails(
            framework_root,
            git,
            'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: a\nnetworks:\n  delta:\n    driver: bridge\n',
        )

    def test_placeholder_on_non_name_line_fails(self, framework_root, git):
        self._fails(
            framework_root,
            git,
            VALID_COMPOSE.replace("image: example", 'image: "{{PROJECT_NAME}}"'),
        )

    def test_no_delta_service_fails_without_git(self, framework_root, git):
        self._fails(framework_root, git, 'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: a\n')

    def test_missing_compose_without_source_fails(self, framework_root, git):
        (framework_root / "scaffold/epoch-framework/docker-compose.yml").unlink()
        with pytest.raises(BlueprintValidationError):
            asyncio.run(init_project("proj"))
        assert not (framework_root / "data" / "proj").exists()

    def test_shipped_template_boots_cleanly(self, framework_root, monkeypatch):
        shutil.rmtree(framework_root / "scaffold" / "epoch-framework")
        _copy_shipped_template(framework_root / "scaffold" / "epoch-framework")
        result = asyncio.run(init_project("myproj"))
        compose = (result / "docker-compose.yml").read_text()
        assert 'name: "myproj"' in compose
        assert "{{PROJECT_NAME}}" not in compose
        # the shipped compose has a top-level networks: after services:
        assert compose.index("\nservices:") < compose.index("\nnetworks:")


# --------------------------------------------------------------------------- Phase 2


class TestPhase2Replication:
    def test_existing_target_raises(self, framework_root, git):
        target = framework_root / "data" / "proj"
        target.mkdir(parents=True)
        with pytest.raises(BootstrapError) as exc:
            asyncio.run(init_project("proj"))
        assert str(exc.value) == f"Project directory already exists: {target}"
        assert git.calls == []

    def test_existing_target_with_absent_template_raises(self, framework_root):
        (framework_root / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError):
            asyncio.run(init_project("proj", template="no-such-template"))

    def test_missing_template_creates_bare_project(self, framework_root, caplog):
        caplog.set_level(logging.INFO)
        result = asyncio.run(init_project("proj", template="no-such-template"))
        assert result.is_dir()
        absent = framework_root / "scaffold" / "no-such-template"
        records = [
            r for r in _bootstrap_records(caplog)
            if r.msg == "Template subdirectory absent, creating bare project: %s"
        ]
        assert len(records) == 1
        assert records[0].getMessage() == f"Template subdirectory absent, creating bare project: {absent}"
        assert records[0].levelno == logging.INFO

    def test_template_is_copied(self, framework_root):
        result = asyncio.run(init_project("proj"))
        assert (result / "CLAUDE.md").read_text() == "# General project file\n"


# --------------------------------------------------------------------------- Phase 3


class TestPhase3Templating:
    def test_nested_files_and_exact_suffix_set(self, framework_root):
        template = framework_root / "scaffold" / "epoch-framework"
        (template / "a" / "b").mkdir(parents=True)
        (template / "sub").mkdir()
        files = {
            "a/b/nested.yaml": "n: {{PROJECT_NAME}}\n",
            "conf.toml": 'name = "{{PROJECT_NAME}}"\n',
            "sub/notes.md": "# {{PROJECT_NAME}}\n",
            "script.py": "X = '{{PROJECT_NAME}}'\n",
            "notes.txt": "{{PROJECT_NAME}}\n",
        }
        for rel, text in files.items():
            (template / rel).write_text(text)
        result = asyncio.run(init_project("proj"))
        assert "{{PROJECT_NAME}}" not in (result / "docker-compose.yml").read_text()
        assert (result / "a/b/nested.yaml").read_text() == "n: proj\n"
        assert (result / "conf.toml").read_text() == 'name = "proj"\n'
        assert (result / "sub/notes.md").read_text() == "# proj\n"
        assert (result / "script.py").read_text() == files["script.py"]
        assert (result / "notes.txt").read_text() == files["notes.txt"]

    def test_no_host_path_substitution(self, framework_root, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")
        result = asyncio.run(init_project("proj"))
        compose = (result / "docker-compose.yml").read_text()
        assert "/decoy/host/root" not in compose
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in compose

    def test_legacy_project_root_placeholder_absent_from_source(self):
        assert "{{PROJECT_ROOT}}" not in Path(bootstrap.__file__).read_text()


# --------------------------------------------------------------------------- Phase 4


class TestPhase4AssetTrees:
    def test_unprescribed_subtrees_arrive(self, framework_root):
        (framework_root / "blueprints" / "brand_new_subtree").mkdir()
        (framework_root / "blueprints" / "brand_new_subtree" / "x.txt").write_text("x")
        result = asyncio.run(init_project("proj"))
        assert (result / "blueprints" / "brand_new_subtree" / "x.txt").read_text() == "x"

    def test_every_tree_arrives(self, framework_root):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            (framework_root / tree / "seed_marker.txt").write_text(tree)
        result = asyncio.run(init_project("proj"))
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (result / tree / "seed_marker.txt").read_text() == tree

    def test_named_paths_arrive(self, framework_root):
        result = asyncio.run(init_project("proj"))
        assert (result / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()

    def test_placeholders_preserved_in_replicated_trees(self, framework_root):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            (framework_root / tree / "tmpl.md").write_text("{{PROJECT_NAME}}\n")
        result = asyncio.run(init_project("proj"))
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (result / tree / "tmpl.md").read_text() == "{{PROJECT_NAME}}\n"
        replicated = (result / "scaffold/epoch-framework/docker-compose.yml").read_text()
        assert "{{PROJECT_NAME}}" in replicated

    def test_docs_do_not_travel(self, framework_root):
        (framework_root / "docs").mkdir()
        (framework_root / "docs" / "secret_doc.md").write_text("doc")
        (framework_root / "README.md").write_text("readme")
        result = asyncio.run(init_project("proj"))
        assert not (result / "docs").exists()
        assert not list(result.rglob("secret_doc.md"))
        assert not (result / "README.md").exists()

    @pytest.mark.parametrize("persona", ["CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"])
    def test_engine_personas_cite_no_docs(self, persona):
        path = REPO_ROOT / "blueprints" / "personas" / persona
        assert path.is_file(), f"{path} is absent"
        assert re.findall(r"docs/[\w\-./]+\.md", path.read_text()) == []

    def test_missing_asset_tree_logs_and_continues(self, framework_root, caplog):
        caplog.set_level(logging.INFO)
        shutil.rmtree(framework_root / "blueprints")
        result = asyncio.run(init_project("proj"))
        assert not (result / "blueprints").exists()
        assert (result / "scaffold").is_dir()
        records = [
            r for r in _bootstrap_records(caplog)
            if r.msg == "Replication source absent, skipping: %s"
        ]
        assert len(records) == 1
        assert records[0].getMessage() == (
            f"Replication source absent, skipping: {framework_root / 'blueprints'}"
        )

    def test_existing_destination_tree_is_removed_first(self, framework_root):
        stale = framework_root / "scaffold" / "epoch-framework" / "blueprints"
        stale.mkdir()
        (stale / "stale.txt").write_text("stale")
        result = asyncio.run(init_project("proj"))
        assert not (result / "blueprints" / "stale.txt").exists()
        assert (result / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").is_file()


# --------------------------------------------------------------------------- Phase 4.5


class TestPhase45Retired:
    def test_target_claude_md_is_template_copy(self, framework_root):
        result = asyncio.run(init_project("proj"))
        template_text = (framework_root / "scaffold/epoch-framework/CLAUDE.md").read_text()
        assert (result / "CLAUDE.md").read_text() == template_text
        persona = result / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        assert persona.is_file()
        assert (result / "CLAUDE.md").read_text() != persona.read_text()

    def test_framework_claude_md_is_general_project_file(self):
        framework_md = REPO_ROOT / "CLAUDE.md"
        template_md = TEMPLATE / "CLAUDE.md"
        assert framework_md.is_file() and template_md.is_file()
        assert framework_md.read_bytes() == template_md.read_bytes()
        assert PERSONA_MARKER not in framework_md.read_text()


# --------------------------------------------------------------------------- Phase 4.6


def _hook_commands(config: dict) -> list[str]:
    return [
        hook["command"]
        for entries in config["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
    ]


def _seed_hook_source(root: Path, extra_guard_entry: bool = False) -> dict:
    hook_dir = root / "scaffold" / "epoch-framework" / ".claude"
    hook_dir.mkdir(parents=True)
    for name in ("log_event.py", "settings.json", "guard_shell.py"):
        shutil.copyfile(TEMPLATE / ".claude" / name, hook_dir / name)
    config = json.loads((hook_dir / "settings.json").read_text())
    if extra_guard_entry:
        config["hooks"]["Stop"].append(
            {"hooks": [{"type": "command", "command": 'python3 "$X/.claude/guard_shell.py"'}]}
        )
        (hook_dir / "settings.json").write_text(json.dumps(config, indent=2) + "\n")
    return config


def _make_satellite(tmp_path: Path) -> Path:
    sat = tmp_path / "sat"
    (sat / "scaffold" / "epoch-framework").mkdir(parents=True)
    (sat / "scaffold" / "epoch-framework" / "README.md").write_text("# {{PROJECT_NAME}}\n")
    (sat / "blueprints" / "personas").mkdir(parents=True)
    (sat / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").write_text("satellite persona\n")
    return sat


class TestPhase46SatelliteRunFiles:
    def test_satellite_installs_event_hook_without_guard(self, framework_root, tmp_path):
        factory = _seed_hook_source(framework_root, extra_guard_entry=True)
        sat = _make_satellite(tmp_path)
        result = asyncio.run(init_project("child", source=str(sat)))
        claude = result / ".claude"
        assert (claude / "log_event.py").read_bytes() == (TEMPLATE / ".claude/log_event.py").read_bytes()
        assert not (claude / "guard_shell.py").exists()
        text = (claude / "settings.json").read_text()
        config = json.loads(text)
        assert text == json.dumps(config, indent=2) + "\n"
        assert "guard_shell.py" not in text
        original = json.loads((TEMPLATE / ".claude/settings.json").read_text())
        expected = [c for c in _hook_commands(original) if "guard_shell.py" not in c]
        assert _hook_commands(config) == expected
        assert list(config["hooks"]) == list(original["hooks"])
        assert list(factory["hooks"]) == list(config["hooks"])
        assert len(config["hooks"]["Stop"]) == len(original["hooks"]["Stop"])

    def test_emptied_entry_and_event_are_removed(self, framework_root, tmp_path):
        hook_dir = framework_root / "scaffold/epoch-framework/.claude"
        hook_dir.mkdir(parents=True)
        (hook_dir / "log_event.py").write_text("# log\n")
        guard = 'python3 "$X/.claude/guard_shell.py"'
        (hook_dir / "settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "Keep": [{"hooks": [{"command": "keep"}, {"command": guard}]}],
                        "OnlyGuard": [{"hooks": [{"command": guard}]}],
                    }
                }
            )
        )
        sat = _make_satellite(tmp_path)
        result = asyncio.run(init_project("child", source=str(sat)))
        config = json.loads((result / ".claude/settings.json").read_text())
        assert config == {"hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}}

    def test_absent_hook_source_logs_once_and_creates_no_claude_dir(
        self, framework_root, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)
        sat = _make_satellite(tmp_path)
        result = asyncio.run(init_project("child", source=str(sat)))
        assert not (result / ".claude").exists()
        records = [
            r for r in _bootstrap_records(caplog)
            if r.msg == "Event hook source absent, skipping: %s"
        ]
        assert len(records) == 1
        assert records[0].getMessage() == (
            f"Event hook source absent, skipping: {framework_root / bootstrap._HOOK_SOURCE}"
        )

    def test_factory_build_settings_equal_template_bytes(self, framework_root):
        _seed_hook_source(framework_root)
        result = asyncio.run(init_project("proj"))
        assert (result / ".claude/settings.json").read_bytes() == (
            framework_root / "scaffold/epoch-framework/.claude/settings.json"
        ).read_bytes()
        assert (result / ".claude/guard_shell.py").is_file()

    def test_source_record_relative_source(self, framework_root, tmp_path, monkeypatch):
        sat = _make_satellite(tmp_path)
        monkeypatch.chdir(tmp_path)
        result = asyncio.run(init_project("child", source="sat"))
        assert (result / ".ai" / "source_root").read_text() == f"{sat.resolve()}\n"

    def test_factory_build_has_no_ai_dir(self, framework_root):
        result = asyncio.run(init_project("proj"))
        assert not (result / ".ai").exists()


# --------------------------------------------------------------------------- Phase 5 / 6


class TestPhase5EnvFile:
    def test_empty_env_file_created(self, framework_root):
        result = asyncio.run(init_project("proj"))
        env = result / ".env"
        assert env.is_file()
        assert env.stat().st_size == 0


class TestPhase6GitInit:
    def test_init_project_never_commits(self, framework_root, git):
        result = asyncio.run(init_project("proj"))
        assert git.calls == [("git", "init")]
        kwargs = git.kwargs[0]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["cwd"] == str(result)

    def test_real_git_init_creates_repository(self, framework_root_real_git):
        result = asyncio.run(init_project("proj"))
        assert (result / ".git").is_dir()

    def test_init_project_logs_only_the_registered_info_lines(
        self, framework_root, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)
        asyncio.run(init_project("clean"))
        assert _bootstrap_records(caplog) == []  # no completion line

        caplog.clear()
        shutil.rmtree(framework_root / "blueprints")
        sat = _make_satellite(tmp_path)
        asyncio.run(init_project("a", template="no-such-template"))
        asyncio.run(init_project("b", source=str(sat)))
        records = _bootstrap_records(caplog)
        assert records
        assert {r.msg for r in records} <= REGISTERED_INFO_LINES
        assert {r.msg for r in records} == {
            "Replication source absent, skipping: %s",
            "Template subdirectory absent, creating bare project: %s",
            "Event hook source absent, skipping: %s",
        }
        assert all(r.levelno == logging.INFO for r in records)

    def test_git_init_failure_message(self, framework_root, git):
        git.returncode = 128
        git.stderr = b"fatal: boom\n"
        target_dir = framework_root / "data" / "proj"
        with pytest.raises(BootstrapError) as exc:
            asyncio.run(init_project("proj"))
        assert str(exc.value) == f"git init failed in {target_dir} (exit 128): fatal: boom"

    def test_return_is_not_resolved(self, tmp_path, monkeypatch, git):
        real = tmp_path / "real"
        _seed_root(real)
        link = tmp_path / "link"
        os.symlink(real, link)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        result = asyncio.run(init_project("proj"))
        assert result == link / "data" / "proj"
        assert result != real / "data" / "proj"
        assert (real / "data" / "proj").is_dir()


# --------------------------------------------------------------------------- source root


class TestSourceRoot:
    def test_satellite_without_compose_builds(self, framework_root, tmp_path):
        (framework_root / "blueprints" / "only_framework.txt").write_text("fw")
        (framework_root / "scaffold/epoch-framework/framework_only.txt").write_text("fw")
        sat = _make_satellite(tmp_path)
        result = asyncio.run(init_project("child", source=str(sat)))
        assert result == framework_root / "data" / "child"
        assert result != sat / "data" / "child"
        assert (result / "README.md").read_text() == "# child\n"
        persona = result / "blueprints/personas/CLAUDE_CODING_AGENT.md"
        assert persona.read_text() == "satellite persona\n"
        assert (result / "scaffold/epoch-framework/README.md").is_file()
        assert not (result / "blueprints/only_framework.txt").exists()
        assert not (result / "scaffold/epoch-framework/framework_only.txt").exists()
        assert not (result / "scaffold/epoch-framework/docker-compose.yml").exists()
        assert not (sat / "data").exists()

    def test_satellite_compose_without_delta_fails(self, framework_root, tmp_path, git):
        sat = _make_satellite(tmp_path)
        (sat / "scaffold/epoch-framework/docker-compose.yml").write_text(
            'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: a\n'
        )
        with pytest.raises(BlueprintValidationError):
            asyncio.run(init_project("child", source=str(sat)))
        assert not (framework_root / "data" / "child").exists()
        assert git.calls == []

    def test_satellite_compose_with_delta_is_validated_and_builds(self, framework_root, tmp_path):
        sat = _make_satellite(tmp_path)
        (sat / "scaffold/epoch-framework/docker-compose.yml").write_text(VALID_COMPOSE)
        result = asyncio.run(init_project("child", source=str(sat)))
        assert 'name: "child"' in (result / "docker-compose.yml").read_text()

    @pytest.mark.parametrize("kind", ["missing", "regular_file"])
    def test_source_not_a_directory(self, framework_root, tmp_path, git, kind):
        path = tmp_path / "nope"
        if kind == "regular_file":
            path.write_text("i am a file")
        with pytest.raises(BootstrapError) as exc:
            asyncio.run(init_project("child", source=str(path)))
        assert str(exc.value) == f"Source root is not a directory: {Path(str(path))}"
        assert not (framework_root / "data" / "child").exists()
        assert not (framework_root / "data").exists()
        assert git.calls == []


# --------------------------------------------------------------------------- runtime

TARGET_NAME = "tgt"


class DockerRecorder:
    """Stand-in for ``asyncio.create_subprocess_exec``: tells compose from ``docker ps``."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.kwargs: list[dict] = []
        self.compose_rc = 0
        self.compose_stderr = b""
        self.ps_stdout = b"Up 2 seconds\n"
        self.ps_script: list[bytes] = []  # consumed first, one entry per poll
        self.ps_rc = 0

    @property
    def compose_calls(self) -> list[int]:
        return [i for i, a in enumerate(self.calls) if a[:2] == ("docker", "compose")]

    @property
    def ps_calls(self) -> list[int]:
        return [i for i, a in enumerate(self.calls) if a[:2] == ("docker", "ps")]

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)
        self.kwargs.append(kwargs)
        is_compose = args[:2] == ("docker", "compose")
        rc = self.compose_rc if is_compose else self.ps_rc
        if is_compose:
            out = b""
        else:
            out = self.ps_script.pop(0) if self.ps_script else self.ps_stdout
        err = self.compose_stderr if is_compose else b""

        class _Process:
            returncode = rc

            async def communicate(self):
                return out, err

        return _Process()


@pytest.fixture
def docker(monkeypatch) -> DockerRecorder:
    recorder = DockerRecorder()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", recorder)
    return recorder


@pytest.fixture
def mock_sleep(monkeypatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(bootstrap.asyncio, "sleep", mock)
    return mock


def _make_target(tmp_path: Path, env: str | None = "", name: str = TARGET_NAME) -> Path:
    """A target under ``tmp_path``; ``env`` of ``None`` writes no ``.env``.

    An ``env`` containing ``{root}`` gets the target's own resolved root substituted.
    """
    target = tmp_path / "data" / name
    target.mkdir(parents=True)
    (target / "docker-compose.yml").write_text(f'name: "{name}"\nservices:\n  delta:\n    image: x\n')
    if env is not None:
        (target / ".env").write_text(env.replace("{root}", str(target.resolve())))
    return target


@pytest.fixture
def target(tmp_path) -> Path:
    return _make_target(tmp_path, env="HOST_PROJECT_ROOT={root}\n")


@pytest.fixture
def in_container(monkeypatch):
    def _set(value: bool) -> None:
        monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: value)

    return _set


class _FakeAppPath(type(Path())):
    """Reports an ``/app/`` path, but joins land on the real files under ``tmp_path``."""

    real: Path

    def __truediv__(self, other):
        return type(self).real / other


def _fake_app_resolve(monkeypatch, real_target: Path) -> Path:
    """Make ``real_target.resolve()`` report ``/app/data/<name>``; return that path."""
    app_path = _FakeAppPath(f"/app/data/{real_target.name}")
    _FakeAppPath.real = real_target.resolve()
    original = Path.resolve

    def fake_resolve(self, *args, **kwargs):
        if isinstance(self, _FakeAppPath):
            return self
        if str(self) == str(real_target):
            return app_path
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    return app_path


class TestReadProjectName:
    def test_missing_compose_raises_file_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError) as exc:
            bootstrap._read_project_name(tmp_path / "docker-compose.yml")
        assert not isinstance(exc.value, BootstrapError)

    def test_reads_string_name(self, tmp_path):
        path = tmp_path / "docker-compose.yml"
        path.write_text('name: "abc"\nservices: {}\n')
        assert bootstrap._read_project_name(path) == "abc"

    @pytest.mark.parametrize("text", ["- a\n- b\n", "just a scalar\n", "services: {}\n", "name: 5\n", ""])
    def test_non_string_name_raises(self, tmp_path, text):
        path = tmp_path / "docker-compose.yml"
        path.write_text(text)
        with pytest.raises(BootstrapError, match=r"Compose file at .* does not contain a string `name:` field; got: .*"):
            bootstrap._read_project_name(path)

    def test_missing_compose_propagates_from_start(self, tmp_path, docker):
        with pytest.raises(FileNotFoundError):
            asyncio.run(bootstrap.start_target_runtime(tmp_path))
        assert docker.calls == []


class TestTranslateToHostPath:
    def test_application_prefix_passes_through(self, monkeypatch):
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        assert bootstrap._translate_to_host_path(Path("/application/p")) == Path("/application/p")

    def test_non_app_path_passes_through(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/elsewhere/p")) == Path("/elsewhere/p")

    @pytest.mark.parametrize("value", [None, ""])
    def test_app_path_without_host_root_raises(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("HOST_PROJECT_ROOT", value)
        with pytest.raises(BootstrapError) as exc:
            bootstrap._translate_to_host_path(Path("/app/data/p"))
        assert str(exc.value) == (
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )

    def test_app_path_is_translated(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/app/data/p")) == Path("/host/root/data/p")


class TestParseEnvFile:
    def _parse(self, tmp_path, text):
        path = tmp_path / ".env"
        path.write_text(text)
        return bootstrap._parse_env_file(path)

    def test_basic_rules(self, tmp_path):
        text = "\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\nM='x\"\nN=\"'z'\"\n"
        assert self._parse(tmp_path, text) == {
            "A": "b=c",
            "Q": "x",
            "D": "y",
            "M": "'x\"",
            "N": "'z'",
        }

    def test_later_declaration_wins_even_when_empty(self, tmp_path):
        assert self._parse(tmp_path, "K=1\nK=\n") == {"K": ""}


class TestEnvMountGuard:
    def _run_raises(self, target, docker, match):
        with pytest.raises(BootstrapError, match=match) as exc:
            asyncio.run(bootstrap.start_target_runtime(target))
        assert docker.calls == []
        return str(exc.value)

    def test_missing_env_raises_before_compose(self, tmp_path, docker):
        target = _make_target(tmp_path, env=None)
        message = self._run_raises(target, docker, r"^Target \.env file is missing:")
        assert message.startswith("Target .env file is missing:")

    def test_directory_env_raises_before_compose(self, tmp_path, docker):
        target = _make_target(tmp_path, env=None)
        (target / ".env").mkdir()
        with pytest.raises(BootstrapError) as exc:
            asyncio.run(bootstrap.start_target_runtime(target))
        assert str(exc.value).startswith("Target .env file is missing:")
        assert docker.calls == []

    @pytest.mark.parametrize(
        "content",
        ["", "OTHER=1\n", "HOST_PROJECT_ROOT=\n", 'HOST_PROJECT_ROOT=""\n', "# HOST_PROJECT_ROOT=/somewhere\n"],
    )
    def test_unset_host_root_raises_before_compose(self, tmp_path, docker, content):
        target = _make_target(tmp_path, env=content)
        self._run_raises(target, docker, r"^Target \.env file does not set HOST_PROJECT_ROOT:")

    def test_later_empty_declaration_wins(self, tmp_path, docker):
        target = _make_target(tmp_path, env="HOST_PROJECT_ROOT={root}\nHOST_PROJECT_ROOT=\n")
        self._run_raises(target, docker, r"^Target \.env file does not set HOST_PROJECT_ROOT")

    def test_wrong_basename_raises_before_compose(self, tmp_path, docker):
        target = _make_target(tmp_path, env="HOST_PROJECT_ROOT=/some/other/path\n")
        self._run_raises(target, docker, r"^Target \.env sets HOST_PROJECT_ROOT to /some/other/path")

    def test_right_basename_wrong_prefix_raises_before_compose(self, tmp_path, docker):
        target = _make_target(tmp_path, env=f"HOST_PROJECT_ROOT=/wrong/prefix/{TARGET_NAME}\n")
        self._run_raises(target, docker, r"^Target \.env sets HOST_PROJECT_ROOT to /wrong/prefix/tgt")

    def test_matching_env_passes_the_guard(self, target, docker, mock_sleep):
        asyncio.run(bootstrap.start_target_runtime(target))
        assert len(docker.compose_calls) == 1

    def test_message_is_verbatim(self, tmp_path, docker):
        target = _make_target(tmp_path, env=None)
        root = target.resolve()
        message = self._run_raises(target, docker, "missing")
        assert message == (
            f"Target .env file is missing: {root / '.env'}. Target '{TARGET_NAME}' must set "
            f"HOST_PROJECT_ROOT to its own host-absolute root, exactly: {root}. "
            "Copy .env.example to .env and set that value. "
            "It is the HOST_PROJECT_ROOT the target container receives in its own "
            "environment via `env_file`, and the one a manual `docker compose` run "
            "from the target directory interpolates into the volume paths."
        )


class TestComposeExecution:
    def _compose_kwargs(self, docker) -> dict:
        return docker.kwargs[docker.compose_calls[0]]

    def test_decoy_host_root_replaced_by_target_root(self, target, docker, mock_sleep, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy")
        asyncio.run(bootstrap.start_target_runtime(target))
        env = self._compose_kwargs(docker)["env"]
        assert env["HOST_PROJECT_ROOT"] == str(target.resolve())
        assert env["HOST_PROJECT_ROOT"] != "/decoy"

    def test_in_container_app_path_env_carries_host_root(
        self, tmp_path, docker, mock_sleep, monkeypatch, in_container
    ):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        real = _make_target(tmp_path, env="HOST_PROJECT_ROOT=/host/root/data/tgt\n")
        _fake_app_resolve(monkeypatch, real)
        in_container(True)
        asyncio.run(bootstrap.start_target_runtime(real))
        kwargs = self._compose_kwargs(docker)
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == "/host/root/data/tgt"
        assert kwargs["cwd"] == "/app/data/tgt"

    def test_unrelated_env_var_survives(self, target, docker, mock_sleep, monkeypatch):
        monkeypatch.setenv("M7_UNRELATED_VAR", "kept")
        asyncio.run(bootstrap.start_target_runtime(target))
        assert self._compose_kwargs(docker)["env"]["M7_UNRELATED_VAR"] == "kept"

    def test_files_byte_identical_after_call(self, target, docker, mock_sleep):
        before = {n: (target / n).read_bytes() for n in ("docker-compose.yml", ".env")}
        asyncio.run(bootstrap.start_target_runtime(target))
        assert {n: (target / n).read_bytes() for n in before} == before

    def test_compose_argv_contains_no_host_root(self, target, docker, mock_sleep):
        # Concerns argv ONLY: the root travels in env=, so do not delete env= to "fix" this.
        asyncio.run(bootstrap.start_target_runtime(target))
        assert docker.calls[docker.compose_calls[0]] == ("docker", "compose", "up", "-d", "--build")

    def test_compose_call_kwargs(self, target, docker, mock_sleep):
        asyncio.run(bootstrap.start_target_runtime(target))
        kwargs = self._compose_kwargs(docker)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert isinstance(kwargs["cwd"], str)

    def test_compose_failure_raises_with_decoded_stderr(self, target, docker, mock_sleep):
        docker.compose_rc = 17
        docker.compose_stderr = b"  boom \xff failure\n"
        with pytest.raises(BootstrapError) as exc:
            asyncio.run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == "`docker compose up` failed (exit 17): boom � failure"
        assert docker.ps_calls == []

    def test_relative_path_is_resolved(self, target, docker, mock_sleep, monkeypatch, in_container):
        in_container(True)
        monkeypatch.chdir(target.parent)
        asyncio.run(bootstrap.start_target_runtime(Path(TARGET_NAME)))
        assert self._compose_kwargs(docker)["cwd"] == str(target.resolve())


class TestContextAwareCwd:
    def test_host_side_uses_translated_path(self, tmp_path, docker, mock_sleep, monkeypatch, in_container):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        real = _make_target(tmp_path, env="HOST_PROJECT_ROOT=/host/root/data/tgt\n")
        _fake_app_resolve(monkeypatch, real)
        in_container(False)
        asyncio.run(bootstrap.start_target_runtime(real))
        kwargs = docker.kwargs[docker.compose_calls[0]]
        assert kwargs["cwd"] == "/host/root/data/tgt"
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == "/host/root/data/tgt"

    def test_in_container_plain_path_uses_container_path(self, target, docker, mock_sleep, in_container):
        in_container(True)
        asyncio.run(bootstrap.start_target_runtime(target))
        assert docker.kwargs[docker.compose_calls[0]]["cwd"] == str(target.resolve())


class TestHealthCheck:
    def test_immediate_up_logs_and_returns(self, target, docker, mock_sleep, caplog):
        caplog.set_level(logging.INFO)
        docker.ps_stdout = b"Up 2 seconds\n"
        asyncio.run(bootstrap.start_target_runtime(target))
        records = [r for r in _bootstrap_records(caplog) if r.msg == "Target container %s-delta is up."]
        assert len(records) == 1
        assert records[0].getMessage() == f"Target container {TARGET_NAME}-delta is up."
        assert records[0].levelno == logging.INFO
        assert len(docker.ps_calls) == 1
        mock_sleep.assert_not_called()

    def test_poll_arguments(self, target, docker, mock_sleep):
        asyncio.run(bootstrap.start_target_runtime(target))
        idx = docker.ps_calls[0]
        assert docker.calls[idx] == (
            "docker", "ps", "--filter", f"name={TARGET_NAME}-delta", "--format", "{{.Status}}",
        )
        kwargs = docker.kwargs[idx]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE

    def test_success_decided_on_stdout_alone(self, target, docker, mock_sleep):
        docker.ps_rc = 1
        docker.ps_stdout = b"Up 1 second\n"
        asyncio.run(bootstrap.start_target_runtime(target))
        assert len(docker.ps_calls) == 1

    def test_succeeds_after_failed_polls(self, target, docker, mock_sleep):
        docker.ps_script = [b"", b"Created\n", b"Up 3 seconds\n"]
        asyncio.run(bootstrap.start_target_runtime(target))
        assert len(docker.ps_calls) == 3
        assert mock_sleep.await_args_list == [call(2)] * 2

    def test_timeout_raises_after_30_attempts(self, target, docker, mock_sleep):
        docker.ps_stdout = b"Exited (1) 5 seconds ago\n"
        with pytest.raises(TimeoutError) as exc:
            asyncio.run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == (
            f"Container {TARGET_NAME}-delta did not report an 'Up' status after 30 attempts."
        )
        assert len(docker.ps_calls) == 30
        assert mock_sleep.call_count == 30
        assert mock_sleep.await_args_list == [call(2)] * 30
