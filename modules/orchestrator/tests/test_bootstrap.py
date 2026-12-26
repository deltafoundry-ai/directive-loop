"""Tests for the scaffold template (verified in place) and the bootstrap core."""
import ast
import asyncio
import configparser
import json
import logging
import os
import posixpath
import re
import shutil
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

import app.orchestrator.bootstrap as bootstrap
from app.orchestrator.bootstrap import BlueprintValidationError, BootstrapError

# modules/orchestrator/tests/test_bootstrap.py -> the project (framework) root.
REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REPO_ROOT / "scaffold" / "epoch-framework"
BOOTSTRAP_SOURCE = Path(bootstrap.__file__)
PERSONA_LINE = "You are the **Claude Coding Agent**"

REQUIRED_FILES = [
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

SEED_COMPOSE = (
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

REGISTERED_LOG_FORMATS = {
    "Replication source absent, skipping: %s",
    "Template subdirectory absent, creating bare project: %s",
    "Event hook source absent, skipping: %s",
    "Target container %s-delta is up.",
}


# --------------------------------------------------------------------------
# helpers and fixtures
# --------------------------------------------------------------------------

def _template_text(rel: str) -> str:
    path = TEMPLATE / rel
    assert path.is_file(), f"template file missing: {path}"
    return path.read_text(encoding="utf-8")


def _load_compose() -> dict:
    import yaml  # local import: the test module must not depend on it at import time

    return yaml.safe_load(_template_text("docker-compose.yml"))


def _delta_service() -> dict:
    return _load_compose()["services"]["delta"]


def _pytest_ini(path: Path) -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser()
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def _seed_template(root: Path, template: str = "epoch-framework", compose: str | None = SEED_COMPOSE) -> Path:
    tdir = root / "scaffold" / template
    tdir.mkdir(parents=True, exist_ok=True)
    if compose is not None:
        (tdir / "docker-compose.yml").write_text(compose, encoding="utf-8")
    (tdir / "README.md").write_text("# {{PROJECT_NAME}}\n", encoding="utf-8")
    (tdir / "CLAUDE.md").write_text("General project file. No role.\n", encoding="utf-8")
    return tdir


def _seed_blueprints(root: Path) -> Path:
    bdir = root / "blueprints"
    (bdir / "personas").mkdir(parents=True, exist_ok=True)
    (bdir / "personas" / "CLAUDE_CODING_AGENT.md").write_text(
        PERSONA_LINE + " (framework)\n", encoding="utf-8"
    )
    (bdir / "note.md").write_text("keep {{PROJECT_NAME}} here\n", encoding="utf-8")
    return bdir


def _seed_framework(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _seed_template(root)
    _seed_blueprints(root)
    return root


@pytest.fixture
def fw(tmp_path, monkeypatch) -> Path:
    """A temporary framework root; DELTA_FRAMEWORK_ROOT points at it."""
    root = _seed_framework(tmp_path / "fw")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


class _FakeProc:
    def __init__(self, returncode: int, stderr: bytes):
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return b"", self._stderr


class GitRecorder:
    def __init__(self):
        self.calls: list[tuple] = []
        self.kwargs: list[dict] = []
        self.returncode = 0
        self.stderr = b""


@pytest.fixture
def git_calls(monkeypatch) -> GitRecorder:
    """Replace the subprocess factory: records argv, runs nothing."""
    recorder = GitRecorder()

    async def fake_exec(*args, **kwargs):
        recorder.calls.append(args)
        recorder.kwargs.append(kwargs)
        return _FakeProc(recorder.returncode, recorder.stderr)

    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake_exec)
    return recorder


def _bootstrap_records(caplog):
    return [r for r in caplog.records if r.name == bootstrap.logger.name]


def _snapshot(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


# Dockerfile analysis helpers ------------------------------------------------

def _blueprint_data_sources(lines):
    """COPY/ADD lines that name blueprints or a data/ path as a source."""
    offenders = []
    for line in lines:
        tokens = line.split()
        if not tokens or tokens[0].upper() not in {"COPY", "ADD"}:
            continue
        args = [t for t in tokens[1:] if not t.startswith("--")]
        for src in args[:-1]:
            norm = src
            while norm.startswith("./"):
                norm = norm[2:]
            if norm.strip("/") in {"blueprints", "data"} or norm.startswith(("blueprints/", "data/")):
                offenders.append(line)
                break
    return offenders


def _copy_modules_workdirs(lines):
    """(line, current WORKDIR) for every line that starts ``COPY modules/``."""
    workdir = "/"
    found = []
    for line in lines:
        stripped = line.strip()
        if stripped.upper().startswith("WORKDIR "):
            arg = stripped.split(None, 1)[1].strip()
            workdir = posixpath.normpath(posixpath.join(workdir, arg))
        elif stripped.startswith("COPY modules/"):
            found.append((stripped, workdir))
    return found


def _major_minor(spec) -> tuple[int, int]:
    if isinstance(spec, dict):
        spec = spec["version"]
    match = re.search(r"(\d+)\.(\d+)", spec)
    assert match, f"no version in {spec!r}"
    return int(match.group(1)), int(match.group(2))


# --------------------------------------------------------------------------
# §4.1 scaffold template (verified in place)
# --------------------------------------------------------------------------

class TestScaffoldInventory:
    def test_all_25_required_files_present(self):
        assert len(REQUIRED_FILES) == 25
        missing = [rel for rel in REQUIRED_FILES if not (TEMPLATE / rel).is_file()]
        assert missing == []


class TestScaffoldMusts:
    def test_must01_project_name_only_in_top_level_name(self):
        text = _template_text("docker-compose.yml")
        hits = [ln for ln in text.splitlines() if "{{PROJECT_NAME}}" in ln]
        assert len(hits) == 1
        assert hits[0].startswith("name:")
        assert "delta" in _load_compose()["services"]

    def test_b01_project_name_only_in_name_field_service_is_delta(self):
        text = _template_text("docker-compose.yml")
        assert text.count("{{PROJECT_NAME}}") == 1
        line = next(ln for ln in text.splitlines() if "{{PROJECT_NAME}}" in ln)
        assert line.startswith("name:")
        assert list(_load_compose()["services"]) == ["delta"]

    def test_must02_volume_sources_use_host_project_root(self):
        text = _template_text("docker-compose.yml")
        volumes = _delta_service()["volumes"]
        assert "/var/run/docker.sock:/var/run/docker.sock" in volumes
        for entry in volumes:
            source = entry.split(":", 1)[0]
            if source == "/var/run/docker.sock":
                continue
            assert source.startswith("${HOST_PROJECT_ROOT}/"), entry
            assert not source.startswith("./")
        assert "{{PROJECT_ROOT}}" not in text

    def test_must03_no_container_name(self):
        text = _template_text("docker-compose.yml")
        assert "container_name" not in text
        assert "container_name" not in _delta_service()

    def test_must04_env_file(self):
        assert _delta_service()["env_file"] == [".env"]

    def test_must05_ai_mount(self):
        assert "${HOST_PROJECT_ROOT}/.ai:/app/.ai" in _delta_service()["volumes"]

    def test_must06_blueprints_scaffold_data_mounts(self):
        volumes = _delta_service()["volumes"]
        for entry in (
            "${HOST_PROJECT_ROOT}/blueprints:/app/blueprints",
            "${HOST_PROJECT_ROOT}/scaffold:/app/scaffold",
            "${HOST_PROJECT_ROOT}/data:/app/data",
        ):
            assert entry in volumes

    def test_must07_modules_pytest_claude_mounts_and_all_seven(self):
        volumes = _delta_service()["volumes"]
        for entry in (
            "${HOST_PROJECT_ROOT}/modules:/app/modules",
            "${HOST_PROJECT_ROOT}/pytest.ini:/app/pytest.ini",
            "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro",
        ):
            assert entry in volumes
        project_mounts = {
            v.split(":", 1)[0].removeprefix("${HOST_PROJECT_ROOT}/")
            for v in volumes
            if v.startswith("${HOST_PROJECT_ROOT}/")
        }
        assert {"modules", "pytest.ini", "CLAUDE.md", ".ai", "blueprints", "scaffold", "data"} <= project_mounts

    def test_must08_dockerfile_never_copies_blueprints_or_data(self):
        lines = _template_text("Dockerfile").splitlines()
        assert _blueprint_data_sources(lines) == []
        for decoy in (
            "COPY --chown=x blueprints/ /app/blueprints",
            "ADD blueprints/ /app/blueprints",
            "COPY ./data/ /app/data",
        ):
            assert _blueprint_data_sources(lines + [decoy]) == [decoy]

    def test_must09_workdir_is_app_at_every_copy_modules_line(self):
        found = _copy_modules_workdirs(_template_text("Dockerfile").splitlines())
        assert len(found) == 3
        assert [wd for _, wd in found] == ["/app", "/app", "/app"]
        assert found[-1][0] == "COPY modules/ ./modules/"
        # The walker can fail: a COPY made from another directory is reported.
        bad = ["WORKDIR /app", "WORKDIR /app/modules/core", "COPY modules/x ./y"]
        assert _copy_modules_workdirs(bad) == [("COPY modules/x ./y", "/app/modules/core")]

    def test_must10_delta_network_bridge(self):
        compose = _load_compose()
        assert compose["networks"]["delta_network"]["driver"] == "bridge"
        assert "delta_network" in compose["services"]["delta"]["networks"]

    def test_must11_docker_socket_mount(self):
        assert "/var/run/docker.sock:/var/run/docker.sock" in _delta_service()["volumes"]

    def test_must12_environment(self):
        env = _delta_service()["environment"]
        for entry in (
            "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator",
            "DELTA_BLUEPRINTS_DIR=/app/blueprints",
            "PYTHONUNBUFFERED=1",
        ):
            assert entry in env

    def test_must13_command(self):
        assert _delta_service()["command"] == "tail -f /dev/null"

    def test_must14_template_pytest_ini(self):
        section = _pytest_ini(TEMPLATE / "pytest.ini")["pytest"]
        assert section["asyncio_mode"].strip() == "auto"
        assert section["asyncio_default_fixture_loop_scope"].strip() == "function"
        assert section["filterwarnings"].strip() == "error"

    def test_must15_pytest_asyncio_floor(self):
        data = tomllib.loads(_template_text("pyproject.toml"))
        spec = data["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
        assert _major_minor(spec) >= (0, 24)
        # The comparison is by (major, minor), never by literal, and can fail.
        assert _major_minor("^0.23") < (0, 24)
        assert _major_minor({"version": "^1.4"}) >= (0, 24)

    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_must16_module_packages(self, module):
        data = tomllib.loads(_template_text(f"modules/{module}/pyproject.toml"))
        assert {"include": "app", "from": "src"} in data["tool"]["poetry"]["packages"]

    def test_must17_claude_dir_files(self):
        for name in ("settings.json", "log_event.py", "guard_shell.py", "fence.py"):
            assert (TEMPLATE / ".claude" / name).is_file()

    def test_must18_init_true(self):
        assert _delta_service()["init"] is True


class TestScaffoldLocksAndConfig:
    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_module_locks_byte_equal_to_framework(self, module):
        template_lock = TEMPLATE / "modules" / module / "poetry.lock"
        framework_lock = REPO_ROOT / "modules" / module / "poetry.lock"
        assert framework_lock.is_file()
        assert template_lock.read_bytes() == framework_lock.read_bytes()

    def test_gitignore_keeps_locks_and_ignores_env(self):
        lines = [
            ln.strip() for ln in _template_text(".gitignore").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert not any("poetry.lock" in ln for ln in lines)
        assert ".env" in lines

    def test_root_pyproject_pep621_layout(self):
        data = tomllib.loads(_template_text("pyproject.toml"))
        assert "project" in data
        assert "packages" in data["tool"]["poetry"]

    def test_root_pytest_ini_pythonpath_exact(self):
        section = _pytest_ini(REPO_ROOT / "pytest.ini")["pytest"]
        assert section["pythonpath"].strip() == (
            "modules/core/src modules/orchestrator/src modules/orchestrator"
        )
        assert len(section["pythonpath"].split()) == 3


class TestNamespacePackages:
    NAMESPACE_FILES = [
        "modules/core/src/app/__init__.py",
        "modules/orchestrator/src/app/__init__.py",
        "scaffold/epoch-framework/modules/core/src/app/__init__.py",
        "scaffold/epoch-framework/modules/orchestrator/src/app/__init__.py",
    ]

    @pytest.mark.parametrize("rel", NAMESPACE_FILES)
    def test_extend_path_statements(self, rel):
        path = REPO_ROOT / rel
        assert path.is_file()
        body = ast.parse(path.read_text(encoding="utf-8")).body
        dumped = [ast.dump(node) for node in body]
        import_node = ast.dump(ast.parse("from pkgutil import extend_path").body[0])
        assign_node = ast.dump(ast.parse("__path__ = extend_path(__path__, __name__)").body[0])
        assert import_node in dumped
        assert assign_node in dumped


# --------------------------------------------------------------------------
# bootstrap.py: module shape and helpers
# --------------------------------------------------------------------------

class TestNoModuleLevelYaml:
    def test_no_top_level_yaml_import(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                assert all(a.name.split(".")[0] != "yaml" for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "yaml"

    async def test_copytree_oserror_propagates_unwrapped(self, fw, monkeypatch, git_calls):
        def boom(*args, **kwargs):
            raise PermissionError("copy denied")

        monkeypatch.setattr(bootstrap.shutil, "copytree", boom)
        with pytest.raises(OSError) as exc:
            await bootstrap.init_project("proj")
        assert exc.type is PermissionError
        assert not isinstance(exc.value, BootstrapError)
        assert git_calls.calls == []


class TestSingleDefinitionHelper:
    def test_one_module_level_is_running_in_container(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        defs = [
            n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "_is_running_in_container"
        ]
        assert len(defs) == 1
        assert defs[0] in tree.body

    def test_proscribed_mechanisms_absent_from_helper(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        func = next(n for n in tree.body if getattr(n, "name", "") == "_is_running_in_container")
        text = ast.unparse(func)
        assert "/.dockerenv" in text
        assert "environ" not in text and "cgroup" not in text

    def test_phase_constants(self):
        assert bootstrap._REPLICATED_ASSET_TREES == ("blueprints", "scaffold")
        assert bootstrap._HOOK_FILES == ("log_event.py", "fence.py")
        assert bootstrap._GUARD_HOOK == "guard_shell.py"
        assert bootstrap._SOURCE_RECORD == Path(".ai") / "source_root"
        assert bootstrap._HOOK_SOURCE == Path("scaffold") / "epoch-framework" / ".claude"

    def test_legacy_project_root_placeholder_absent(self):
        assert "{{PROJECT_ROOT}}" not in BOOTSTRAP_SOURCE.read_text(encoding="utf-8")

    def test_exceptions_are_plain_exceptions(self):
        assert BootstrapError.__bases__ == (Exception,)
        assert BlueprintValidationError.__bases__ == (Exception,)


class TestIsRunningInContainer:
    def test_false_without_dockerenv_even_with_env_vars(self, monkeypatch):
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        with patch.object(Path, "exists", lambda self: False):
            assert bootstrap._is_running_in_container() is False

    def test_true_with_dockerenv(self, monkeypatch):
        monkeypatch.delenv("RUNNING_IN_DOCKER", raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        with patch.object(Path, "exists", lambda self: str(self) == "/.dockerenv"):
            assert bootstrap._is_running_in_container() is True


class TestFrameworkRoot:
    def test_env_var_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "x"))
        with patch.object(Path, "exists", lambda self: True):
            assert bootstrap._framework_root() == tmp_path / "x"

    def test_app_used_when_env_unset_and_app_exists(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        with patch.object(Path, "exists", lambda self: str(self) == "/app"):
            assert bootstrap._framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        with patch.object(Path, "exists", lambda self: False):
            root = bootstrap._framework_root()
        assert root == Path.cwd()
        assert root == tmp_path.resolve()

    def test_empty_env_var_falls_through_to_app(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        with patch.object(Path, "exists", lambda self: str(self) == "/app"):
            assert bootstrap._framework_root() == Path("/app")

    async def test_init_project_reads_root_only_through_helper(self, fw, monkeypatch, git_calls):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(bootstrap, "_framework_root", lambda: fw)
        result = await bootstrap.init_project("proj")
        assert result == fw / "data" / "proj"
        assert result.is_dir()


# --------------------------------------------------------------------------
# Phase 1: validation
# --------------------------------------------------------------------------

class _Exploding:
    def __getattr__(self, name):
        raise AssertionError(f"yaml was used: {name}")


class TestValidation:
    async def test_validation_does_not_parse_yaml(self, fw, monkeypatch, git_calls):
        monkeypatch.setitem(sys.modules, "yaml", _Exploding())
        result = await bootstrap.init_project("proj")
        assert result == fw / "data" / "proj"

    async def test_accepts_services_with_trailing_comment(self, fw, git_calls):
        _seed_template(fw, compose=SEED_COMPOSE.replace("services:", "services:  # comment"))
        assert (await bootstrap.init_project("proj")) == fw / "data" / "proj"

    async def test_comment_between_services_and_delta_passes(self, fw, git_calls):
        compose = SEED_COMPOSE.replace("services:\n", "services:\n# a column-0 comment\n")
        _seed_template(fw, compose=compose)
        assert (await bootstrap.init_project("proj")).is_dir()

    @pytest.mark.parametrize(
        "compose",
        [
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:  # c\n    image: x\n',
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta-db:\n    image: x\n',
            'name: "{{PROJECT_NAME}}"\n\n  services:\n    delta:\n      image: x\n',
            'name: "{{PROJECT_NAME}}"\n\nnetworks:\n  delta:\n    driver: bridge\n',
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  web:\n    image: x\n\nnetworks:\n  delta:\n    driver: bridge\n',
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  web:\n    image: x\nvolumes:\n  delta:\n',
        ],
        ids=["delta-comment", "delta-db", "indented-services", "networks-only", "delta-after-services", "delta-after-key"],
    )
    async def test_invalid_compose_raises_and_creates_nothing(self, fw, git_calls, compose):
        _seed_template(fw, compose=compose)
        with pytest.raises(BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw / "data" / "proj").exists()
        assert git_calls.calls == []

    async def test_placeholder_on_other_line_rejected(self, fw, git_calls):
        compose = SEED_COMPOSE.replace("    image: x\n", '    image: "{{PROJECT_NAME}}"\n')
        _seed_template(fw, compose=compose)
        with pytest.raises(BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw / "data" / "proj").exists()
        assert git_calls.calls == []

    async def test_missing_compose_without_source_raises(self, fw, git_calls):
        (fw / "scaffold" / "epoch-framework" / "docker-compose.yml").unlink()
        with pytest.raises(BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw / "data" / "proj").exists()
        assert git_calls.calls == []


# --------------------------------------------------------------------------
# Phases 2-6
# --------------------------------------------------------------------------

class TestPhase2Replication:
    async def test_existing_project_dir_raises(self, fw, git_calls):
        (fw / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.init_project("proj")
        assert str(exc.value) == f"Project directory already exists: {fw / 'data' / 'proj'}"
        assert git_calls.calls == []

    async def test_existing_project_dir_raises_without_template(self, tmp_path, monkeypatch, git_calls):
        root = tmp_path / "bare"
        root.mkdir()
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        (root / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.init_project("proj")
        assert str(exc.value) == f"Project directory already exists: {root / 'data' / 'proj'}"

    async def test_missing_template_creates_bare_project(self, tmp_path, monkeypatch, caplog, git_calls):
        root = tmp_path / "nofw"
        root.mkdir()
        _seed_blueprints(root)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        result = await bootstrap.init_project("proj")
        assert result == root / "data" / "proj"
        assert result.is_dir()
        messages = [r.getMessage() for r in _bootstrap_records(caplog)]
        # the %s is the ABSENT template directory, not the project
        assert f"Template subdirectory absent, creating bare project: {root / 'scaffold' / 'epoch-framework'}" in messages
        assert git_calls.calls == [("git", "init")]

    async def test_scripts_package_files_arrive_as_regular_files(self, fw, git_calls):
        scripts = fw / "scaffold" / "epoch-framework" / "modules" / "orchestrator" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "__init__.py").write_text("", encoding="utf-8")
        (scripts / "__main__.py").write_text("# stub\n", encoding="utf-8")
        target = await bootstrap.init_project("proj")
        for name in ("__init__.py", "__main__.py"):
            path = target / "modules" / "orchestrator" / "scripts" / name
            assert path.is_file() and not path.is_symlink()


class TestPhase3Templating:
    async def test_extension_set_and_depth(self, fw, git_calls):
        tdir = fw / "scaffold" / "epoch-framework"
        files = {
            "root.yml": True,
            "x/y/deep.yaml": True,
            "pyproject.toml": True,
            "sub/doc.md": True,
            "mod.py": False,
            "notes.txt": False,
        }
        for rel, _ in files.items():
            path = tdir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("id: {{PROJECT_NAME}}\n", encoding="utf-8")
        target = await bootstrap.init_project("myproj")
        for rel, replaced in files.items():
            text = (target / rel).read_text(encoding="utf-8")
            assert text == ("id: myproj\n" if replaced else "id: {{PROJECT_NAME}}\n"), rel

    async def test_no_host_path_substitution(self, fw, monkeypatch, git_calls):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")
        target = await bootstrap.init_project("proj")
        compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert "/decoy/host/root" not in compose
        assert "${HOST_PROJECT_ROOT}/" in compose
        assert "{{PROJECT_ROOT}}" not in BOOTSTRAP_SOURCE.read_text(encoding="utf-8")

    async def test_shipped_template_bootstraps(self, tmp_path, monkeypatch, git_calls):
        root = tmp_path / "shipped"
        root.mkdir()
        shutil.copytree(
            TEMPLATE, root / "scaffold" / "epoch-framework",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        _seed_blueprints(root)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        target = await bootstrap.init_project("shipped-proj")
        compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert 'name: "shipped-proj"' in compose
        assert "{{PROJECT_NAME}}" not in compose
        # the shipped compose carries a top-level networks: after services:
        assert compose.index("\nservices:") < compose.index("\nnetworks:")


class TestPhase4AssetTrees:
    async def test_unprescribed_subtrees_arrive(self, fw, git_calls):
        probe = fw / "blueprints" / "zz_unprescribed" / "deep" / "file.txt"
        probe.parent.mkdir(parents=True)
        probe.write_text("arrived", encoding="utf-8")
        target = await bootstrap.init_project("proj")
        assert (target / "blueprints" / "zz_unprescribed" / "deep" / "file.txt").read_text() == "arrived"

    async def test_every_tree_arrives(self, fw, git_calls):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            (fw / tree / f"probe_{tree}.txt").write_text(tree, encoding="utf-8")
        target = await bootstrap.init_project("proj")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / f"probe_{tree}.txt").read_text() == tree

    async def test_named_paths_arrive(self, fw, git_calls):
        target = await bootstrap.init_project("proj")
        assert (target / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()

    async def test_placeholders_preserved_in_replicated_trees(self, fw, git_calls):
        target = await bootstrap.init_project("proj")
        checked = 0
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            for src in (fw / tree).rglob("*"):
                if src.is_file():
                    dst = target / src.relative_to(fw)
                    assert dst.read_bytes() == src.read_bytes(), dst
                    checked += 1
        assert checked >= 3
        assert "{{PROJECT_NAME}}" in (target / "blueprints" / "note.md").read_text()
        assert "{{PROJECT_NAME}}" in (
            target / "scaffold" / "epoch-framework" / "docker-compose.yml"
        ).read_text()
        # ...while the project's own files were templated
        assert "{{PROJECT_NAME}}" not in (target / "docker-compose.yml").read_text()

    def test_engine_personas_cite_no_docs(self):
        for name in ("CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"):
            path = REPO_ROOT / "blueprints" / "personas" / name
            assert path.is_file(), f"persona missing: {path}"
            assert re.findall(r"docs/[\w./-]*\.md", path.read_text(encoding="utf-8")) == []

    async def test_docs_do_not_travel(self, fw, git_calls):
        (fw / "docs").mkdir()
        (fw / "docs" / "secret.md").write_text("parent document", encoding="utf-8")
        target = await bootstrap.init_project("proj")
        assert not (target / "docs").exists()
        assert not list(target.rglob("secret.md"))

    async def test_existing_destination_tree_is_replaced(self, fw, git_calls):
        stale = fw / "scaffold" / "epoch-framework" / "blueprints"
        stale.mkdir()
        (stale / "stale.txt").write_text("stale", encoding="utf-8")
        target = await bootstrap.init_project("proj")
        assert not (target / "blueprints" / "stale.txt").exists()
        assert (target / "blueprints" / "note.md").is_file()

    async def test_absent_tree_skipped_and_logged_once(self, fw, caplog, git_calls):
        shutil.rmtree(fw / "blueprints")
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        target = await bootstrap.init_project("proj")
        assert not (target / "blueprints").exists()
        assert (target / "scaffold").is_dir()
        skips = [r for r in _bootstrap_records(caplog) if r.msg == "Replication source absent, skipping: %s"]
        assert len(skips) == 1
        assert skips[0].getMessage() == f"Replication source absent, skipping: {fw / 'blueprints'}"


class TestPhase45Retired:
    async def test_target_claude_md_is_template_copy(self, fw, git_calls):
        target = await bootstrap.init_project("proj")
        template_claude = (fw / "scaffold" / "epoch-framework" / "CLAUDE.md").read_bytes()
        persona = (fw / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").read_bytes()
        assert (target / "CLAUDE.md").read_bytes() == template_claude
        assert (target / "CLAUDE.md").read_bytes() != persona
        assert PERSONA_LINE not in (target / "CLAUDE.md").read_text()
        assert (target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").read_bytes() == persona

    def test_framework_claude_md_is_general_project_file(self):
        root_claude = REPO_ROOT / "CLAUDE.md"
        template_claude = TEMPLATE / "CLAUDE.md"
        assert root_claude.is_file() and template_claude.is_file()
        assert root_claude.read_bytes() == template_claude.read_bytes()
        assert PERSONA_LINE not in root_claude.read_text(encoding="utf-8")


class TestPhase5Env:
    async def test_env_is_empty_regular_file(self, fw, git_calls):
        target = await bootstrap.init_project("proj")
        env = target / ".env"
        assert env.is_file() and not env.is_symlink()
        assert env.stat().st_size == 0

    async def test_env_overwritten_when_template_carries_one(self, fw, git_calls):
        (fw / "scaffold" / "epoch-framework" / ".env").write_text("GOOGLE_API_KEY=probe", encoding="utf-8")
        target = await bootstrap.init_project("proj")
        assert (target / ".env").is_file()
        assert (target / ".env").stat().st_size == 0


class TestPhase6GitInit:
    async def test_git_init_is_the_only_subprocess(self, fw, git_calls):
        target = await bootstrap.init_project("proj")
        assert git_calls.calls == [("git", "init")]
        kwargs = git_calls.kwargs[0]
        assert kwargs["cwd"] == str(target)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE

    async def test_git_failure_message_is_exact(self, fw, git_calls):
        git_calls.returncode = 128
        git_calls.stderr = b"fatal: boom\n"
        target = fw / "data" / "proj"
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.init_project("proj")
        assert str(exc.value) == f"git init failed in {target} (exit 128): fatal: boom"

    async def test_real_git_init_creates_repository_without_commit(self, fw):
        target = await bootstrap.init_project("proj")
        assert (target / ".git").is_dir()
        assert list((target / ".git" / "refs" / "heads").glob("*")) == []

    async def test_init_project_logs_only_the_registered_info_lines(self, fw, tmp_path, monkeypatch, caplog, git_calls):
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        await bootstrap.init_project("full")
        assert _bootstrap_records(caplog) == []  # no completion line

        caplog.clear()
        bare = tmp_path / "bare"
        bare.mkdir()
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(bare))
        await bootstrap.init_project("proj")
        records = _bootstrap_records(caplog)
        assert len(records) == 3
        assert {r.msg for r in records} <= REGISTERED_LOG_FORMATS
        assert all(r.levelno == logging.INFO for r in records)
        assert not any("initialized" in r.getMessage().lower() for r in records)


class TestReturnPath:
    async def test_return_is_unresolved_under_symlinked_root(self, tmp_path, monkeypatch, git_calls):
        real = _seed_framework(tmp_path / "real")
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        result = await bootstrap.init_project("proj")
        assert result == link / "data" / "proj"
        assert result != real / "data" / "proj"
        assert (real / "data" / "proj").is_dir()


# --------------------------------------------------------------------------
# Satellite builds (source given)
# --------------------------------------------------------------------------

def _seed_satellite(path: Path, compose: str | None = None) -> Path:
    path.mkdir(parents=True)
    tdir = path / "scaffold" / "epoch-framework"
    tdir.mkdir(parents=True)
    (tdir / "README.md").write_text("# {{PROJECT_NAME}} satellite\n", encoding="utf-8")
    (tdir / "sat_only.md").write_text("satellite file\n", encoding="utf-8")
    if compose is not None:
        (tdir / "docker-compose.yml").write_text(compose, encoding="utf-8")
    (path / "blueprints" / "personas").mkdir(parents=True)
    (path / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").write_text("satellite persona\n", encoding="utf-8")
    return path


class TestSatelliteBuilds:
    async def test_satellite_without_compose_builds(self, fw, tmp_path, git_calls):
        sat = _seed_satellite(tmp_path / "sat")
        (fw / "blueprints" / "only_framework.md").write_text("framework only", encoding="utf-8")
        result = await bootstrap.init_project("proj", source=str(sat))
        assert result == fw / "data" / "proj"
        assert (result / "README.md").read_text() == "# proj satellite\n"
        persona = result / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        assert persona.read_text() == "satellite persona\n"
        assert not (result / "blueprints" / "only_framework.md").exists()
        assert (result / "scaffold" / "epoch-framework" / "sat_only.md").is_file()
        assert not (result / "scaffold" / "epoch-framework" / "docker-compose.yml").exists()
        assert not (sat / "data").exists()

    async def test_satellite_compose_without_delta_raises(self, fw, tmp_path, git_calls):
        sat = _seed_satellite(
            tmp_path / "sat",
            compose='name: "{{PROJECT_NAME}}"\n\nservices:\n  web:\n    image: x\n',
        )
        with pytest.raises(BlueprintValidationError):
            await bootstrap.init_project("proj", source=str(sat))
        assert not (fw / "data" / "proj").exists()
        assert git_calls.calls == []

    async def test_valid_satellite_compose_runs_phase_one(self, fw, tmp_path, git_calls):
        sat = _seed_satellite(tmp_path / "sat", compose=SEED_COMPOSE)
        result = await bootstrap.init_project("proj", source=str(sat))
        assert 'name: "proj"' in (result / "docker-compose.yml").read_text()

    @pytest.mark.parametrize("kind", ["missing", "file"])
    async def test_non_directory_source_raises(self, fw, tmp_path, git_calls, kind):
        source = tmp_path / "nothing"
        if kind == "file":
            source.write_text("not a dir", encoding="utf-8")
        before = _snapshot(fw)
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.init_project("proj", source=str(source))
        assert str(exc.value) == f"Source root is not a directory: {source}"
        assert not (fw / "data" / "proj").exists()
        assert _snapshot(fw) == before
        assert git_calls.calls == []

    @pytest.mark.parametrize("form", ["path", "symlink", "dotdot"])
    async def test_source_resolving_to_framework_root_raises(self, fw, tmp_path, git_calls, form):
        if form == "path":
            source = str(fw)
        elif form == "symlink":
            link = tmp_path / "rootlink"
            link.symlink_to(fw, target_is_directory=True)
            source = str(link)
        else:
            source = str(fw / "scaffold" / "..")
        before = _snapshot(fw)
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.init_project("proj", source=source)
        assert str(exc.value) == f"{source} is the framework root: a framework build takes no --source; omit it"
        assert _snapshot(fw) == before
        assert git_calls.calls == []

    async def test_symlinked_framework_root_refuses_real_path(self, tmp_path, monkeypatch, git_calls):
        real = _seed_framework(tmp_path / "real")
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.init_project("proj", source=str(real))
        assert str(exc.value) == f"{real} is the framework root: a framework build takes no --source; omit it"
        assert git_calls.calls == []

    async def test_satellite_sharing_root_last_component_builds(self, fw, tmp_path, git_calls):
        sat = _seed_satellite(tmp_path / "elsewhere" / fw.name)
        assert sat.name == fw.name and sat != fw
        result = await bootstrap.init_project("proj", source=str(sat))
        assert result == fw / "data" / "proj"


def _seed_real_hooks(fw: Path, extra_guard_entry: bool = False) -> Path:
    hooks = fw / "scaffold" / "epoch-framework" / ".claude"
    hooks.mkdir(parents=True)
    for name in ("settings.json", "log_event.py", "fence.py", "guard_shell.py"):
        shutil.copyfile(TEMPLATE / ".claude" / name, hooks / name)
    if extra_guard_entry:
        config = json.loads((hooks / "settings.json").read_text())
        config["hooks"]["PreToolUse"].append(
            {"matcher": "Extra", "hooks": [{"type": "command", "command": "python3 .claude/guard_shell.py"}]}
        )
        (hooks / "settings.json").write_text(json.dumps(config, indent=2) + "\n")
    return hooks


def _commands(config: dict) -> list[str]:
    return [
        hook["command"]
        for entries in config["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
    ]


class TestSatelliteHooks:
    async def test_hooks_installed_with_guard_stripped(self, fw, tmp_path, git_calls):
        hooks = _seed_real_hooks(fw, extra_guard_entry=True)
        sat = _seed_satellite(tmp_path / "sat")
        target = await bootstrap.init_project("proj", source=str(sat))
        installed = target / ".claude"
        for name in ("log_event.py", "fence.py"):
            assert (installed / name).read_bytes() == (hooks / name).read_bytes()
        assert not (installed / "guard_shell.py").exists()

        factory = json.loads((hooks / "settings.json").read_text())
        satellite = json.loads((installed / "settings.json").read_text())
        expected = [c for c in _commands(factory) if "guard_shell.py" not in c]
        assert expected  # the real template holds non-guard hooks
        assert _commands(satellite) == expected
        assert list(satellite["hooks"]) == list(factory["hooks"])
        assert "Extra" not in json.dumps(satellite)
        assert "guard_shell.py" not in (installed / "settings.json").read_text()

    async def test_empty_entries_and_events_removed(self, fw, tmp_path, git_calls):
        hooks = _seed_real_hooks(fw)
        guard = "python3 .claude/guard_shell.py"
        factory = {"hooks": {
            "Keep": [{"hooks": [{"command": "keep"}, {"command": guard}]}],
            "OnlyGuard": [{"hooks": [{"command": guard}]}],
        }}
        (hooks / "settings.json").write_text(json.dumps(factory), encoding="utf-8")
        sat = _seed_satellite(tmp_path / "sat")
        target = await bootstrap.init_project("proj", source=str(sat))
        text = (target / ".claude" / "settings.json").read_text()
        assert json.loads(text) == {"hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}}
        assert text == json.dumps({"hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}}, indent=2) + "\n"

    async def test_missing_hook_source_logs_once(self, fw, tmp_path, caplog, git_calls):
        sat = _seed_satellite(tmp_path / "sat")
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        target = await bootstrap.init_project("proj", source=str(sat))
        assert not (target / ".claude").exists()
        lines = [r for r in _bootstrap_records(caplog) if r.msg == "Event hook source absent, skipping: %s"]
        assert len(lines) == 1
        assert lines[0].getMessage() == (
            f"Event hook source absent, skipping: {fw / 'scaffold' / 'epoch-framework' / '.claude'}"
        )

    async def test_one_missing_hook_file_installs_nothing(self, fw, tmp_path, caplog, git_calls):
        hooks = _seed_real_hooks(fw)
        (hooks / "fence.py").unlink()
        sat = _seed_satellite(tmp_path / "sat")
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        target = await bootstrap.init_project("proj", source=str(sat))
        assert not (target / ".claude").exists()
        lines = [r for r in _bootstrap_records(caplog) if r.msg == "Event hook source absent, skipping: %s"]
        assert len(lines) == 1

    async def test_factory_build_keeps_template_settings_and_no_source_record(self, fw, git_calls):
        hooks = _seed_real_hooks(fw)
        target = await bootstrap.init_project("proj")
        assert (target / ".claude" / "settings.json").read_bytes() == (hooks / "settings.json").read_bytes()
        assert (target / ".claude" / "guard_shell.py").is_file()
        assert not (target / ".ai").exists()

    async def test_source_record_for_relative_source(self, fw, tmp_path, monkeypatch, git_calls):
        sat = _seed_satellite(tmp_path / "work" / "sat")
        monkeypatch.chdir(tmp_path / "work")
        target = await bootstrap.init_project("proj", source="sat")
        assert (target / ".ai" / "source_root").read_text() == f"{sat.resolve()}\n"


# --------------------------------------------------------------------------
# M7: runtime launch and health check
# --------------------------------------------------------------------------

COMPOSE_TEXT = 'name: "demo"\n\nservices:\n  delta:\n    image: x\n    volumes:\n      - ${HOST_PROJECT_ROOT}/modules:/app/modules\n'
UP_STATUS = b"Up 3 seconds\n"
_REAL_SLEEP = asyncio.sleep
_REAL_EXEC = asyncio.create_subprocess_exec
_REAL_RESOLVE = Path.resolve


def _guard_message(problem: str, env_path: Path, name: str, host_root: Path) -> str:
    """The contract's whole template for the .env guard, spelled out independently of the code."""
    return (
        f"{problem}: {env_path}. Target '{name}' must set HOST_PROJECT_ROOT to its own "
        f"host-absolute root, exactly: {host_root}. Copy .env.example to .env and set that value. "
        "It is the HOST_PROJECT_ROOT the target container receives in its own environment via "
        "`env_file`, and the one a manual `docker compose` run from the target directory "
        "interpolates into the volume paths."
    )


class _RuntimeProc:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b""):
        self.returncode = returncode
        self.pid = 2**22 + 7  # never signalled: only the timeout paths kill, and they use real children
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr

    async def wait(self):
        return self.returncode


class RuntimeRecorder:
    """Stands in for ``docker``: records compose and ``docker ps`` calls, runs nothing."""

    def __init__(self):
        self.compose_calls: list[tuple[tuple, dict]] = []
        self.ps_calls: list[tuple[tuple, dict]] = []
        self.compose_returncode = 0
        self.compose_stderr = b""
        self.ps_responses: list[tuple[int, bytes, bytes]] = []
        self.ps_default: tuple[int, bytes, bytes] = (0, UP_STATUS, b"")
        self.sleeps: list[float] = []

    def next_ps(self) -> _RuntimeProc:
        index = len(self.ps_calls) - 1
        rc, out, err = self.ps_responses[index] if index < len(self.ps_responses) else self.ps_default
        return _RuntimeProc(rc, out, err)


@pytest.fixture
def runtime(monkeypatch) -> RuntimeRecorder:
    recorder = RuntimeRecorder()

    async def fake_exec(*args, **kwargs):
        if args[:2] == ("docker", "compose"):
            recorder.compose_calls.append((args, kwargs))
            return _RuntimeProc(recorder.compose_returncode, b"", recorder.compose_stderr)
        recorder.ps_calls.append((args, kwargs))
        return recorder.next_ps()

    async def fake_sleep(seconds):
        recorder.sleeps.append(seconds)

    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(bootstrap.asyncio, "sleep", fake_sleep)
    return recorder


@pytest.fixture
def target(tmp_path, monkeypatch) -> Path:
    """A host-side target under tmp_path whose ``.env`` points at its own root."""
    root = (tmp_path / "data" / "proj").resolve()
    root.mkdir(parents=True)
    (root / "docker-compose.yml").write_text(COMPOSE_TEXT, encoding="utf-8")
    (root / ".env").write_text(f"HOST_PROJECT_ROOT={root}\n", encoding="utf-8")
    monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: False)
    return root


class _AppRoot(type(Path())):
    """A path that reports ``/app/data/<name>`` while its children live under a real directory."""

    _real: Path

    def __truediv__(self, other):
        return self._real / other


def _fake_app_resolve(monkeypatch, real_target: Path) -> _AppRoot:
    """Fake ``Path.resolve`` so the target reports an ``/app/``-prefixed path."""
    app_path = _AppRoot(f"/app/data/{real_target.name}")
    app_path._real = real_target

    def fake_resolve(self, *args, **kwargs):
        if isinstance(self, _AppRoot):
            return self
        if self == real_target:
            return app_path
        return _REAL_RESOLVE(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    return app_path


class TestRuntimeConstants:
    def test_constants(self):
        assert bootstrap._COMPOSE_UP_TIMEOUT_SECONDS == 900
        assert bootstrap._DOCKER_PS_TIMEOUT_SECONDS == 10
        assert bootstrap._HEALTH_CHECK_ATTEMPTS == 30

    def test_consumes_the_single_helper_and_does_not_redefine_it(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        func = next(n for n in tree.body if getattr(n, "name", "") == "start_target_runtime")
        called = {
            n.func.id for n in ast.walk(func)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert "_is_running_in_container" in called


class TestTranslateToHostPath:
    def test_app_path_is_translated(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/app/data/p")) == Path("/host/root/data/p")

    @pytest.mark.parametrize("path", ["/application/p", "/elsewhere/p"])
    def test_other_paths_pass_through_without_host_root(self, monkeypatch, path):
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        assert bootstrap._translate_to_host_path(Path(path)) == Path(path)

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


class TestReadProjectName:
    def test_returns_name(self, tmp_path):
        path = tmp_path / "c.yml"
        path.write_text(COMPOSE_TEXT, encoding="utf-8")
        assert bootstrap._read_project_name(path) == "demo"

    def test_name_is_stripped(self, tmp_path):
        path = tmp_path / "c.yml"
        path.write_text('name: " demo "\n', encoding="utf-8")
        assert bootstrap._read_project_name(path) == "demo"

    def test_whitespace_only_name_raises(self, tmp_path):
        path = tmp_path / "c.yml"
        path.write_text('name: "   "\n', encoding="utf-8")
        with pytest.raises(BootstrapError) as exc:
            bootstrap._read_project_name(path)
        assert str(exc.value).endswith("got: '   '")

    @pytest.mark.parametrize("text", ["name: 5\n", "- a\n- b\n", "just a scalar\n", "services: {}\n", ""])
    def test_non_string_name_raises(self, tmp_path, text):
        path = tmp_path / "c.yml"
        path.write_text(text, encoding="utf-8")
        with pytest.raises(BootstrapError, match=r"Compose file at .* does not contain a string `name:` field; got: .*"):
            bootstrap._read_project_name(path)

    def test_missing_file_is_unwrapped_filenotfound(self, tmp_path):
        with pytest.raises(FileNotFoundError) as exc:
            bootstrap._read_project_name(tmp_path / "absent.yml")
        assert not isinstance(exc.value, BootstrapError)


class TestParseEnvFile:
    def test_quote_handling(self, tmp_path):
        path = tmp_path / ".env"
        path.write_text(
            "\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\nM='x\"\nN=\"'z'\"\n",
            encoding="utf-8",
        )
        assert bootstrap._parse_env_file(path) == {"A": "b=c", "Q": "x", "D": "y", "M": "'x\"", "N": "'z'"}

    def test_single_quote_character_is_kept(self, tmp_path):
        path = tmp_path / ".env"
        path.write_text("K='\n", encoding="utf-8")
        assert bootstrap._parse_env_file(path) == {"K": "'"}

    def test_later_empty_declaration_overwrites(self, tmp_path):
        path = tmp_path / ".env"
        path.write_text("K=1\nK=\n", encoding="utf-8")
        assert bootstrap._parse_env_file(path) == {"K": ""}


class TestEnvGuard:
    async def _assert_guard(self, target: Path, runtime: RuntimeRecorder, message: str):
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == message
        assert runtime.compose_calls == []
        assert runtime.ps_calls == []

    async def test_valid_env_passes_the_guard(self, target, runtime):
        await bootstrap.start_target_runtime(target)
        assert len(runtime.compose_calls) == 1

    async def test_missing_env_raises_before_compose(self, target, runtime):
        (target / ".env").unlink()
        await self._assert_guard(
            target, runtime, _guard_message("Target .env file is missing", target / ".env", "proj", target)
        )

    async def test_directory_at_env_raises_missing_before_compose(self, target, runtime):
        (target / ".env").unlink()
        (target / ".env").mkdir()
        await self._assert_guard(
            target, runtime, _guard_message("Target .env file is missing", target / ".env", "proj", target)
        )

    @pytest.mark.parametrize(
        "content",
        ["", "OTHER=1\n", "HOST_PROJECT_ROOT=\n", 'HOST_PROJECT_ROOT=""\n', "# HOST_PROJECT_ROOT=/somewhere\n"],
    )
    async def test_unset_host_root_raises_before_compose(self, target, runtime, content):
        (target / ".env").write_text(content, encoding="utf-8")
        await self._assert_guard(
            target,
            runtime,
            _guard_message("Target .env file does not set HOST_PROJECT_ROOT", target / ".env", "proj", target),
        )

    async def test_later_empty_declaration_wins(self, target, runtime):
        (target / ".env").write_text(f"HOST_PROJECT_ROOT={target}\nHOST_PROJECT_ROOT=\n", encoding="utf-8")
        await self._assert_guard(
            target,
            runtime,
            _guard_message("Target .env file does not set HOST_PROJECT_ROOT", target / ".env", "proj", target),
        )

    async def test_wrong_basename_raises_before_compose(self, target, runtime):
        wrong = str(target.parent / "other")
        (target / ".env").write_text(f"HOST_PROJECT_ROOT={wrong}\n", encoding="utf-8")
        problem = f"Target .env sets HOST_PROJECT_ROOT to {wrong}, which is not this target's own root"
        await self._assert_guard(target, runtime, _guard_message(problem, target / ".env", "proj", target))

    async def test_right_basename_wrong_prefix_raises_before_compose(self, target, runtime):
        wrong = "/some/where/else/proj"
        (target / ".env").write_text(f"HOST_PROJECT_ROOT={wrong}\n", encoding="utf-8")
        problem = f"Target .env sets HOST_PROJECT_ROOT to {wrong}, which is not this target's own root"
        await self._assert_guard(target, runtime, _guard_message(problem, target / ".env", "proj", target))

    async def test_quoted_matching_root_passes(self, target, runtime):
        (target / ".env").write_text(f'HOST_PROJECT_ROOT="{target}"\n', encoding="utf-8")
        await bootstrap.start_target_runtime(target)
        assert len(runtime.compose_calls) == 1

    async def test_bad_compose_name_raises_before_env_guard(self, target, runtime):
        (target / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        (target / ".env").unlink()
        with pytest.raises(BootstrapError, match="does not contain a string `name:` field"):
            await bootstrap.start_target_runtime(target)
        assert runtime.compose_calls == []

    async def test_missing_compose_file_is_unwrapped(self, target, runtime):
        (target / "docker-compose.yml").unlink()
        with pytest.raises(FileNotFoundError):
            await bootstrap.start_target_runtime(target)
        assert runtime.compose_calls == []


class TestComposeCall:
    async def test_decoy_host_root_replaced_by_target_root(self, target, runtime, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/framework/decoy")
        await bootstrap.start_target_runtime(target)
        _, kwargs = runtime.compose_calls[0]
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == str(target)

    async def test_in_container_app_path_env_carries_host_root(self, target, runtime, monkeypatch):
        monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: True)
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        (target / ".env").write_text("HOST_PROJECT_ROOT=/host/root/data/proj\n", encoding="utf-8")
        _fake_app_resolve(monkeypatch, target)
        await bootstrap.start_target_runtime(target)
        _, kwargs = runtime.compose_calls[0]
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == "/host/root/data/proj"
        assert kwargs["cwd"] == "/app/data/proj"

    async def test_unrelated_env_var_survives(self, target, runtime, monkeypatch):
        monkeypatch.setenv("M7_UNRELATED", "keep-me")
        await bootstrap.start_target_runtime(target)
        _, kwargs = runtime.compose_calls[0]
        assert kwargs["env"]["M7_UNRELATED"] == "keep-me"

    async def test_files_byte_identical_after_call(self, target, runtime):
        before = {n: (target / n).read_bytes() for n in ("docker-compose.yml", ".env")}
        await bootstrap.start_target_runtime(target)
        assert {n: (target / n).read_bytes() for n in before} == before

    async def test_compose_argv_carries_no_host_root(self, target, runtime):
        # Concerns argv ONLY: the root travels in ``env=`` (see the env tests above), so deleting
        # ``env=`` must not be how this test is "restored".
        await bootstrap.start_target_runtime(target)
        args, _ = runtime.compose_calls[0]
        assert args == ("docker", "compose", "up", "-d", "--build")

    async def test_compose_kwargs(self, target, runtime):
        await bootstrap.start_target_runtime(target)
        _, kwargs = runtime.compose_calls[0]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True
        assert isinstance(kwargs["cwd"], str)

    async def test_compose_failure_raises_with_decoded_stderr(self, target, runtime):
        runtime.compose_returncode = 17
        runtime.compose_stderr = b"  boom \xff failure\n"
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == "`docker compose up` failed (exit 17): boom \N{REPLACEMENT CHARACTER} failure"
        assert runtime.ps_calls == []


class TestContextAwareCwd:
    async def test_in_container_uses_resolved_path(self, target, runtime, monkeypatch):
        monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: True)
        await bootstrap.start_target_runtime(target)
        _, kwargs = runtime.compose_calls[0]
        assert kwargs["cwd"] == str(target)

    async def test_host_side_uses_translated_path(self, target, runtime, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        (target / ".env").write_text("HOST_PROJECT_ROOT=/host/root/data/proj\n", encoding="utf-8")
        _fake_app_resolve(monkeypatch, target)
        await bootstrap.start_target_runtime(target)
        _, kwargs = runtime.compose_calls[0]
        assert kwargs["cwd"] == "/host/root/data/proj"
        assert isinstance(kwargs["cwd"], str)


class TestHealthCheck:
    async def test_poll_arguments(self, target, runtime):
        await bootstrap.start_target_runtime(target)
        args, kwargs = runtime.ps_calls[0]
        assert args == ("docker", "ps", "--filter", "name=demo-delta", "--format", "{{.Status}}")
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True

    async def test_success_decided_on_stdout_alone(self, target, runtime):
        runtime.ps_default = (1, b"Up 2 seconds\n", b"warning")
        await bootstrap.start_target_runtime(target)
        assert len(runtime.ps_calls) == 1

    async def test_stderr_up_with_exited_stdout_fails(self, target, runtime):
        runtime.ps_default = (0, b"Exited (0)\n", b"Up")
        with pytest.raises(TimeoutError):
            await bootstrap.start_target_runtime(target)
        assert len(runtime.ps_calls) == 30

    async def test_immediate_up_logs_and_returns(self, target, runtime, caplog):
        with caplog.at_level(logging.INFO, logger=bootstrap.logger.name):
            await bootstrap.start_target_runtime(target)
        lines = [r for r in _bootstrap_records(caplog) if r.msg == "Target container %s-delta is up."]
        assert len(lines) == 1
        assert lines[0].args == ("demo",)
        assert len(runtime.ps_calls) == 1
        assert runtime.sleeps == []

    async def test_polls_until_up(self, target, runtime):
        runtime.ps_responses = [(0, b"", b""), (0, b"Restarting\n", b"")]
        await bootstrap.start_target_runtime(target)
        assert len(runtime.ps_calls) == 3
        assert runtime.sleeps == [2, 2]

    async def test_thirty_attempts_thirty_sleeps_then_timeout(self, target, runtime):
        runtime.ps_default = (0, b"", b"")
        with pytest.raises(TimeoutError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == "Container demo-delta did not report an 'Up' status after 30 attempts."
        assert len(runtime.ps_calls) == 30
        assert runtime.sleeps == [2] * 30


# Real child processes: the bounds and the process-group kill -----------------

def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return True
    return state == "Z"  # a zombie has already been killed


async def _assert_dead(pidfile: Path) -> None:
    assert pidfile.is_file(), "the child never recorded its background grandchild"
    pid = int(pidfile.read_text().strip())
    for _ in range(60):
        if _pid_gone(pid):
            return
        await _REAL_SLEEP(0.05)
    pytest.fail(f"grandchild {pid} is still alive")


class RealChildren:
    """Replaces ``docker`` with ``sh`` children, each leaving a background ``sleep`` grandchild."""

    def __init__(self, tmp_path: Path):
        self.dir = tmp_path
        self.compose_script = "exit 0"
        self.ps_scripts: list[str] = []
        self.ps_count = 0
        self.compose_count = 0
        self.sleeps: list[float] = []
        self.pidfiles: list[Path] = []

    def hang(self, tag: str) -> str:
        pidfile = self.dir / f"{tag}.pid"
        self.pidfiles.append(pidfile)
        return f"sleep 30 & echo $! > '{pidfile}'; wait"

    def exit_leaving_grandchild(self, tag: str) -> str:
        pidfile = self.dir / f"{tag}.pid"
        self.pidfiles.append(pidfile)
        return f"sleep 30 & echo $! > '{pidfile}'; exit 0"


@pytest.fixture
def children(target, monkeypatch, tmp_path) -> RealChildren:
    ctl = RealChildren(tmp_path)

    async def fake_exec(*args, **kwargs):
        if args[:2] == ("docker", "compose"):
            ctl.compose_count += 1
            script = ctl.compose_script
        else:
            script = ctl.ps_scripts[ctl.ps_count]
            ctl.ps_count += 1
        return await _REAL_EXEC("sh", "-c", script, **kwargs)

    async def fake_sleep(seconds):
        ctl.sleeps.append(seconds)

    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(bootstrap.asyncio, "sleep", fake_sleep)
    yield ctl
    for pidfile in ctl.pidfiles:
        if pidfile.is_file():
            try:
                os.kill(int(pidfile.read_text().strip()), 9)
            except (ProcessLookupError, ValueError):
                pass


class TestProcessBounds:
    @pytest.mark.parametrize("exits_first", [False, True], ids=["child-waits", "child-exited"])
    async def test_compose_timeout_raises_and_kills_group(self, target, children, monkeypatch, exits_first):
        monkeypatch.setattr(bootstrap, "_COMPOSE_UP_TIMEOUT_SECONDS", 0.3)
        children.compose_script = (
            children.exit_leaving_grandchild("compose") if exits_first else children.hang("compose")
        )
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == "`docker compose up` did not finish within 0.3 seconds."
        assert children.ps_count == 0
        await _assert_dead(children.dir / "compose.pid")

    @pytest.mark.parametrize("exits_first", [False, True], ids=["child-waits", "child-exited"])
    async def test_ps_timeout_is_a_failed_poll(self, target, children, monkeypatch, exits_first):
        monkeypatch.setattr(bootstrap, "_DOCKER_PS_TIMEOUT_SECONDS", 0.3)
        first = children.exit_leaving_grandchild("ps") if exits_first else children.hang("ps")
        children.ps_scripts = [first, "echo 'Up 1 second'"]
        await bootstrap.start_target_runtime(target)
        assert children.ps_count == 2
        assert children.sleeps == [2]
        await _assert_dead(children.dir / "ps.pid")

    async def test_cancellation_reraises_and_kills_group(self, target, children):
        children.compose_script = children.hang("compose")
        task = asyncio.ensure_future(bootstrap.start_target_runtime(target))
        pidfile = children.dir / "compose.pid"
        for _ in range(100):
            if pidfile.is_file() and pidfile.read_text().strip():
                break
            await _REAL_SLEEP(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _assert_dead(pidfile)

    async def test_cancellation_during_ps_reraises_and_kills_group(self, target, children):
        children.ps_scripts = [children.hang("ps")]
        task = asyncio.ensure_future(bootstrap.start_target_runtime(target))
        pidfile = children.dir / "ps.pid"
        for _ in range(100):
            if pidfile.is_file() and pidfile.read_text().strip():
                break
            await _REAL_SLEEP(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _assert_dead(pidfile)
