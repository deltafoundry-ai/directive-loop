"""Tests for ``app.orchestrator.bootstrap`` and the in-place verification of the scaffold template.

The scaffold template at ``scaffold/epoch-framework/`` is READ, never written, by these tests.
Every test that runs ``init_project`` points ``DELTA_FRAMEWORK_ROOT`` at a temporary framework
root under ``tmp_path`` (the ``fw_root`` fixture), so nothing is written under the live
``/app/data``.
"""
import ast
import asyncio
import configparser
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest
import yaml

import app.orchestrator.bootstrap as bootstrap

# The framework tree, read through the container mounts: tests/ -> orchestrator/ -> modules/ -> root.
REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REPO_ROOT / "scaffold" / "epoch-framework"

LOGGER_NAME = "app.orchestrator.bootstrap"
REGISTERED_INFO_LINES = {
    "Replication source absent, skipping: %s",
    "Template subdirectory absent, creating bare project: %s",
    "Event hook source absent, skipping: %s",
    "Target container %s-delta is up.",
}
PERSONA_MARKER = "You are the **Claude Coding Agent**"

TEMPLATE_FILES = (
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
)

CANONICAL_MOUNTS = ("modules", "pytest.ini", "CLAUDE.md", ".ai", "blueprints", "scaffold", "data")
DOCKER_SOCKET = "/var/run/docker.sock"

SYNTHETIC_COMPOSE = """name: "{{PROJECT_NAME}}"

services:
  delta:
    build: .
    volumes:
      - ${HOST_PROJECT_ROOT}/modules:/app/modules
"""
TEMPLATE_CLAUDE_MD = "# Project Instructions\n\nShared facts only; this file assigns no role.\n"
PERSONA_TEXT = f"# Persona\n\n{PERSONA_MARKER}.\n"


# --- helpers ----------------------------------------------------------------------------------


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _compose() -> dict:
    return yaml.safe_load(_read(TEMPLATE / "docker-compose.yml"))


def _non_comment_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def _mount_source(volume: str) -> str:
    return volume.split(":", 1)[0]


def _copy_modules_workdirs(lines: list[str]) -> list[str]:
    """Walk Dockerfile lines in order; return the current WORKDIR at every ``COPY modules/`` line."""
    workdir = "/"
    seen: list[str] = []
    for line in lines:
        tokens = line.split()
        if not tokens:
            continue
        instr = tokens[0].upper()
        if instr == "WORKDIR" and len(tokens) > 1:
            workdir = tokens[1]
        elif instr == "COPY" and line.strip().startswith("COPY modules/"):
            seen.append(workdir)
    return seen


_FORBIDDEN_SOURCE = re.compile(r"(^|/)(blueprints|data)(/|$)")


def _forbidden_copy_lines(lines: list[str]) -> list[str]:
    """Return every COPY/ADD line whose source names ``blueprints`` or a ``data/`` path."""
    hits: list[str] = []
    for line in lines:
        tokens = line.split()
        if not tokens or tokens[0].upper() not in ("COPY", "ADD"):
            continue
        args = [t for t in tokens[1:] if not t.startswith("--")]
        sources = [t.strip('[]",') for t in args[:-1]]
        if any(_FORBIDDEN_SOURCE.search(src) for src in sources):
            hits.append(line)
    return hits


def _version_floor(spec: str) -> tuple[int, int]:
    match = re.search(r"(\d+)\.(\d+)", spec)
    assert match is not None, f"unparseable version spec: {spec!r}"
    return int(match.group(1)), int(match.group(2))


def _pytest_section(path: Path) -> configparser.SectionProxy:
    parser = configparser.ConfigParser()
    parser.read(path, encoding="utf-8")
    return parser["pytest"]


def _hook_commands(config: dict) -> dict[str, list[str]]:
    return {
        event: [hook["command"] for entry in entries for hook in entry["hooks"]]
        for event, entries in config["hooks"].items()
    }


def _bootstrap_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER_NAME]


class _FakeProc:
    def __init__(self, returncode: int, stderr: bytes) -> None:
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", self._stderr


class GitRecorder:
    """Stands in for ``asyncio.create_subprocess_exec`` and records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []
        self.returncode = 0
        self.stderr = b""

    async def __call__(self, *args: str, **kwargs: object) -> _FakeProc:
        self.calls.append((args, kwargs))
        return _FakeProc(self.returncode, self.stderr)

    @property
    def argv(self) -> list[tuple]:
        return [args for args, _ in self.calls]


# --- fixtures ---------------------------------------------------------------------------------


@pytest.fixture
def fw_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary framework root seeded with ``scaffold/epoch-framework/`` and ``blueprints/``."""
    root = tmp_path / "framework"
    template = root / "scaffold" / "epoch-framework"
    _write(template / "docker-compose.yml", SYNTHETIC_COMPOSE)
    _write(template / "README.md", "# {{PROJECT_NAME}}\n")
    _write(template / "CLAUDE.md", TEMPLATE_CLAUDE_MD)
    _write(root / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", PERSONA_TEXT)
    _write(root / "blueprints" / "contracts" / "INTERFACE_CONTRACTS.md", "# Contracts\n")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch) -> GitRecorder:
    recorder = GitRecorder()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", recorder)
    return recorder


def _seed_real_hooks(fw: Path) -> Path:
    """Copy the shipped template's ``.claude/`` hook files into the temporary framework root."""
    dst = fw / "scaffold" / "epoch-framework" / ".claude"
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("settings.json", "log_event.py", "fence.py", "guard_shell.py"):
        shutil.copyfile(TEMPLATE / ".claude" / name, dst / name)
    return dst


def _make_satellite(base: Path, template: str = "satellite", compose: str | None = None) -> Path:
    sat = base / "sat"
    tdir = sat / "scaffold" / template
    _write(tdir / "README.md", "# {{PROJECT_NAME}} satellite\n")
    _write(tdir / "config" / "app.toml", 'name = "{{PROJECT_NAME}}"\n')
    if compose is not None:
        _write(tdir / "docker-compose.yml", compose)
    _write(sat / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", "# Satellite coding persona\n")
    return sat


# =============================================================================================
# §4.1 — scaffold template, verified in place
# =============================================================================================


def test_scaffold_template_file_inventory_all_25() -> None:
    assert len(TEMPLATE_FILES) == 25
    assert len(set(TEMPLATE_FILES)) == 25
    missing = [f for f in TEMPLATE_FILES if not (TEMPLATE / f).is_file()]
    assert missing == []


def test_scaffold_template_18_must_bullets() -> None:
    compose_text = _read(TEMPLATE / "docker-compose.yml")
    compose = _compose()
    delta = compose["services"]["delta"]
    volumes: list[str] = delta["volumes"]
    environment: list[str] = delta["environment"]

    # 1. {{PROJECT_NAME}} only in the top-level name:; the service is hardcoded `delta`.
    placeholder_lines = [line for line in compose_text.splitlines() if "{{PROJECT_NAME}}" in line]
    assert placeholder_lines == ['name: "{{PROJECT_NAME}}"']
    assert compose["name"] == "{{PROJECT_NAME}}"
    assert list(compose["services"]) == ["delta"]

    # 2. Host-absolute mounts use ${HOST_PROJECT_ROOT}; no {{PROJECT_ROOT}} placeholder.
    assert "{{PROJECT_ROOT}}" not in compose_text
    assert "${HOST_PROJECT_ROOT}" in compose_text

    # 3. No container_name anywhere.
    assert "container_name" not in compose_text

    # 4. Every project mount source starts ${HOST_PROJECT_ROOT}/; the socket is exempt; no ./ form;
    #    all seven canonical mounts present.
    for volume in volumes:
        source = _mount_source(volume)
        assert not source.startswith("./"), volume
        if source != DOCKER_SOCKET:
            assert source.startswith("${HOST_PROJECT_ROOT}/"), volume
    sources = {_mount_source(v) for v in volumes}
    for mount in CANONICAL_MOUNTS:
        assert f"${{HOST_PROJECT_ROOT}}/{mount}" in sources, mount

    # 5. env_file: [.env]
    assert delta["env_file"] == [".env"]

    # 6. .ai mount.
    assert "${HOST_PROJECT_ROOT}/.ai:/app/.ai" in volumes

    # 7. blueprints, scaffold, data mounts (arity 3).
    for mount in ("blueprints", "scaffold", "data"):
        assert f"${{HOST_PROJECT_ROOT}}/{mount}:/app/{mount}" in volumes

    # 8. modules, pytest.ini, CLAUDE.md (read-only) mounts (arity 3).
    assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in volumes
    assert "${HOST_PROJECT_ROOT}/pytest.ini:/app/pytest.ini" in volumes
    assert "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro" in volumes

    # 9. Dockerfile never COPYs/ADDs blueprints or data.
    docker_lines = _read(TEMPLATE / "Dockerfile").splitlines()
    assert _forbidden_copy_lines(docker_lines) == []

    # 10. WORKDIR is /app at every one of exactly three COPY modules/ lines.
    assert _copy_modules_workdirs(docker_lines) == ["/app", "/app", "/app"]

    # 11. delta_network bridge network, attached to delta.
    assert compose["networks"]["delta_network"]["driver"] == "bridge"
    assert "delta_network" in delta["networks"]

    # 12. Docker socket bind mount.
    assert f"{DOCKER_SOCKET}:{DOCKER_SOCKET}" in volumes

    # 13. environment entries.
    assert "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator" in environment
    assert "DELTA_BLUEPRINTS_DIR=/app/blueprints" in environment
    assert "PYTHONUNBUFFERED=1" in environment

    # 14. command: tail -f /dev/null
    assert delta["command"] == "tail -f /dev/null"

    # 15. pytest.ini keys and the pytest-asyncio floor.
    ini = _pytest_section(TEMPLATE / "pytest.ini")
    assert ini["asyncio_mode"] == "auto"
    assert ini["asyncio_default_fixture_loop_scope"] == "function"
    assert ini["filterwarnings"] == "error"
    pyproject = tomllib.loads(_read(TEMPLATE / "pyproject.toml"))
    spec = pyproject["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
    assert _version_floor(spec) >= (0, 24)

    # 16. Module pyprojects declare packages = [{include = "app", from = "src"}].
    for module in ("core", "orchestrator"):
        data = tomllib.loads(_read(TEMPLATE / "modules" / module / "pyproject.toml"))
        assert {"include": "app", "from": "src"} in data["tool"]["poetry"]["packages"], module

    # 17. .claude/ holds the four hook files.
    for name in ("settings.json", "log_event.py", "guard_shell.py", "fence.py"):
        assert (TEMPLATE / ".claude" / name).is_file(), name

    # 18. init: true
    assert delta["init"] is True


def test_template_dockerfile_workdir_and_no_copy_blueprints_data() -> None:
    lines = _read(TEMPLATE / "Dockerfile").splitlines()
    assert _copy_modules_workdirs(lines) == ["/app", "/app", "/app"]
    assert _forbidden_copy_lines(lines) == []

    # The walk can fail: a module COPY made from a module directory is reported.
    broken = ["WORKDIR /app", "COPY modules/core/pyproject.toml ./modules/core/", "WORKDIR /app/modules/core",
              "COPY modules/orchestrator/pyproject.toml ./modules/orchestrator/"]
    assert _copy_modules_workdirs(broken) == ["/app", "/app/modules/core"]

    # By value: each decoy appended to the shipped lines is exactly what the check reports.
    for decoy in (
        "COPY --chown=x blueprints/ /app/blueprints",
        "ADD blueprints/ /app/blueprints",
        "COPY ./data/ /app/data",
    ):
        assert _forbidden_copy_lines(lines + [decoy]) == [decoy]


def test_template_compose_properties() -> None:
    compose_text = _read(TEMPLATE / "docker-compose.yml")
    compose = _compose()
    delta = compose["services"]["delta"]
    volumes = delta["volumes"]

    assert [l for l in compose_text.splitlines() if "{{PROJECT_NAME}}" in l] == ['name: "{{PROJECT_NAME}}"']
    assert set(compose["services"]) == {"delta"}
    assert "container_name" not in compose_text
    assert delta["init"] is True
    assert delta["env_file"] == [".env"]

    assert f"{DOCKER_SOCKET}:{DOCKER_SOCKET}" in volumes
    for volume in volumes:
        if _mount_source(volume) != DOCKER_SOCKET:
            assert _mount_source(volume).startswith("${HOST_PROJECT_ROOT}/"), volume
    for mount in CANONICAL_MOUNTS:
        assert any(v.startswith(f"${{HOST_PROJECT_ROOT}}/{mount}:/app/{mount}") for v in volumes), mount
    assert "{{PROJECT_ROOT}}" not in compose_text

    env = dict(entry.split("=", 1) for entry in delta["environment"])
    assert env["PYTHONPATH"].split(":") == [
        "/app/modules/core/src",
        "/app/modules/orchestrator/src",
        "/app/modules/orchestrator",
    ]
    assert env["DELTA_BLUEPRINTS_DIR"] == "/app/blueprints"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert delta["command"] == "tail -f /dev/null"
    assert compose["networks"]["delta_network"]["driver"] == "bridge"
    assert "delta_network" in delta["networks"]


def test_template_pytest_ini_and_locks() -> None:
    ini = _pytest_section(TEMPLATE / "pytest.ini")
    assert ini["asyncio_mode"] == "auto"
    assert ini["asyncio_default_fixture_loop_scope"] == "function"
    assert ini["filterwarnings"] == "error"

    for pyproject_path in (
        TEMPLATE / "pyproject.toml",
        TEMPLATE / "modules" / "core" / "pyproject.toml",
        TEMPLATE / "modules" / "orchestrator" / "pyproject.toml",
    ):
        data = tomllib.loads(_read(pyproject_path))
        spec = data["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
        assert _version_floor(spec) >= (0, 24), pyproject_path
    # The floor is compared as (major, minor), never as a literal string.
    assert _version_floor("^0.23") < (0, 24)
    assert _version_floor("^1.4") >= (0, 24)

    for module in ("core", "orchestrator"):
        template_lock = (TEMPLATE / "modules" / module / "poetry.lock").read_bytes()
        framework_lock = (REPO_ROOT / "modules" / module / "poetry.lock").read_bytes()
        assert template_lock == framework_lock, module
    assert (TEMPLATE / "poetry.lock").is_file()

    gitignore = _non_comment_lines(_read(TEMPLATE / ".gitignore"))
    assert ".env" in gitignore
    assert not any("poetry.lock" in line for line in gitignore)

    root = tomllib.loads(_read(TEMPLATE / "pyproject.toml"))
    assert isinstance(root.get("project"), dict)
    assert "packages" in root["tool"]["poetry"]


# =============================================================================================
# §4.4.2 — module-level import guard; unwrapped filesystem errors
# =============================================================================================


class TestNoModuleLevelYaml:
    def test_no_module_level_yaml(self) -> None:
        source = Path(bootstrap.__file__).read_text(encoding="utf-8")
        top_level_modules: list[str] = []
        for node in ast.parse(source).body:
            if isinstance(node, ast.Import):
                top_level_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level_modules.append(node.module)
        roots = {name.split(".")[0] for name in top_level_modules}
        assert "yaml" not in roots
        assert "aiosqlite" not in roots
        assert roots <= set(sys.stdlib_module_names) | {"__future__"}

    async def test_copytree_oserror_propagates_unwrapped(
        self, fw_root: Path, git: GitRecorder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*args: object, **kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(bootstrap.shutil, "copytree", boom)
        with pytest.raises(OSError) as exc:
            await bootstrap.init_project("proj")
        assert type(exc.value) is OSError
        assert not isinstance(exc.value, bootstrap.BootstrapError)
        assert str(exc.value) == "disk full"
        assert git.calls == []


# =============================================================================================
# §4.2 preamble — framework root and container probe
# =============================================================================================


def _patch_exists(monkeypatch: pytest.MonkeyPatch, path: str, result: bool) -> None:
    original = Path.exists

    def fake_exists(self: Path, *args: object, **kwargs: object) -> bool:
        if str(self) == path:
            return result
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)


class TestFrameworkRoot:
    def test_env_var_wins(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "override"))
        _patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == tmp_path / "override"

    def test_app_used_when_env_unset_and_app_exists(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        _patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        _patch_exists(monkeypatch, "/app", False)
        assert bootstrap._framework_root() == tmp_path.resolve()

    def test_empty_env_var_falls_through(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        _patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == Path("/app")

    def test_no_resolve_of_override(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        assert bootstrap._framework_root() == link


class TestContainerProbe:
    def test_dockerenv_present(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_exists(monkeypatch, "/.dockerenv", True)
        assert bootstrap._is_running_in_container() is True

    def test_dockerenv_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_exists(monkeypatch, "/.dockerenv", False)
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        assert bootstrap._is_running_in_container() is False


# =============================================================================================
# §4.2.1 Phase 1 — validation
# =============================================================================================


def _set_compose(fw: Path, text: str) -> None:
    _write(fw / "scaffold" / "epoch-framework" / "docker-compose.yml", text)


class TestValidation:
    async def test_validation_does_not_parse_yaml(
        self, fw_root: Path, git: GitRecorder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class ExplodingYaml:
            def __getattr__(self, attr: str) -> object:
                raise AssertionError(f"yaml.{attr} used during validation")

        monkeypatch.setitem(sys.modules, "yaml", ExplodingYaml())
        result = await bootstrap.init_project("proj")
        assert result == fw_root / "data" / "proj"

    async def test_accepts_services_with_trailing_comment(self, fw_root: Path, git: GitRecorder) -> None:
        _set_compose(fw_root, 'name: "{{PROJECT_NAME}}"\nservices:  # the services\n  delta:\n    image: x\n')
        assert await bootstrap.init_project("proj") == fw_root / "data" / "proj"

    def test_b01_project_name_only_in_name_field_service_is_delta(self) -> None:
        compose_text = _read(TEMPLATE / "docker-compose.yml")
        hits = [line for line in compose_text.splitlines() if "{{PROJECT_NAME}}" in line]
        assert len(hits) == 1
        assert hits[0].startswith("name:")
        assert set(_compose()["services"]) == {"delta"}
        # The shipped compose passes the engine's own validator.
        bootstrap._validate_compose(TEMPLATE / "docker-compose.yml")

    async def test_placeholder_outside_name_rejected_and_nothing_created(
        self, fw_root: Path, git: GitRecorder
    ) -> None:
        _set_compose(fw_root, 'name: "{{PROJECT_NAME}}"\nservices:\n  delta:\n    image: "{{PROJECT_NAME}}"\n')
        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw_root / "data" / "proj").exists()
        assert git.calls == []

    async def test_no_delta_service_rejected_and_nothing_created(self, fw_root: Path, git: GitRecorder) -> None:
        _set_compose(fw_root, 'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\n')
        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw_root / "data" / "proj").exists()
        assert git.calls == []

    async def test_indented_services_fails(self, fw_root: Path, git: GitRecorder) -> None:
        _set_compose(fw_root, 'name: "{{PROJECT_NAME}}"\nx:\n  services:\n    delta:\n      image: x\n')
        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw_root / "data" / "proj").exists()

    async def test_column0_comment_between_services_and_delta_passes(
        self, fw_root: Path, git: GitRecorder
    ) -> None:
        _set_compose(fw_root, 'name: "{{PROJECT_NAME}}"\nservices:\n# a comment\n  delta:\n    image: x\n')
        assert await bootstrap.init_project("proj") == fw_root / "data" / "proj"

    async def test_delta_db_only_fails(self, fw_root: Path, git: GitRecorder) -> None:
        _set_compose(fw_root, 'name: "{{PROJECT_NAME}}"\nservices:\n  delta-db:\n    image: x\n')
        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw_root / "data" / "proj").exists()

    async def test_delta_with_trailing_comment_fails(self, fw_root: Path, git: GitRecorder) -> None:
        _set_compose(fw_root, 'name: "{{PROJECT_NAME}}"\nservices:\n  delta:  # main\n    image: x\n')
        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")

    async def test_delta_under_networks_alone_fails(self, fw_root: Path, git: GitRecorder) -> None:
        _set_compose(
            fw_root,
            'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\nnetworks:\n  delta:\n    driver: bridge\n',
        )
        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw_root / "data" / "proj").exists()

    async def test_missing_compose_in_factory_template_fails(self, fw_root: Path, git: GitRecorder) -> None:
        (fw_root / "scaffold" / "epoch-framework" / "docker-compose.yml").unlink()
        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")
        assert not (fw_root / "data" / "proj").exists()
        assert git.calls == []

    async def test_shipped_template_bootstraps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: GitRecorder
    ) -> None:
        root = tmp_path / "shipped"
        shutil.copytree(TEMPLATE, root / "scaffold" / "epoch-framework")
        _write(root / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", PERSONA_TEXT)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        result = await bootstrap.init_project("myproj")
        assert result == root / "data" / "myproj"
        compose_text = _read(result / "docker-compose.yml")
        assert 'name: "myproj"' in compose_text
        assert "{{PROJECT_NAME}}" not in compose_text


# =============================================================================================
# Phase 2 — replication
# =============================================================================================


class TestPhase2Replication:
    async def test_existing_project_directory_raises(self, fw_root: Path, git: GitRecorder) -> None:
        (fw_root / "data" / "proj").mkdir(parents=True)
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.init_project("proj")
        assert str(exc.value) == f"Project directory already exists: {fw_root / 'data' / 'proj'}"
        assert git.calls == []

    async def test_existing_project_directory_raises_without_template(
        self, fw_root: Path, git: GitRecorder
    ) -> None:
        shutil.rmtree(fw_root / "scaffold" / "epoch-framework")
        (fw_root / "data" / "proj").mkdir(parents=True)
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.init_project("proj")
        assert str(exc.value) == f"Project directory already exists: {fw_root / 'data' / 'proj'}"
        assert git.calls == []

    async def test_missing_template_creates_bare_project(
        self, fw_root: Path, git: GitRecorder, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        result = await bootstrap.init_project("proj", template="no-such-template")
        assert result == fw_root / "data" / "proj"
        assert result.is_dir()
        absent = fw_root / "scaffold" / "no-such-template"
        records = [
            r for r in _bootstrap_records(caplog)
            if r.msg == "Template subdirectory absent, creating bare project: %s"
        ]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].getMessage() == f"Template subdirectory absent, creating bare project: {absent}"
        assert git.argv == [("git", "init")]

    async def test_template_copied(self, fw_root: Path, git: GitRecorder) -> None:
        result = await bootstrap.init_project("proj")
        assert _read(result / "CLAUDE.md") == TEMPLATE_CLAUDE_MD
        assert (result / "docker-compose.yml").is_file()


# =============================================================================================
# Phase 3 — identity templating
# =============================================================================================


class TestPhase3Templating:
    async def test_templating_nested_files_and_exact_suffix_set(self, fw_root: Path, git: GitRecorder) -> None:
        tdir = fw_root / "scaffold" / "epoch-framework"
        _write(tdir / "root.yml", "id: {{PROJECT_NAME}}\n")
        _write(tdir / "a" / "b" / "deep.yaml", "id: {{PROJECT_NAME}}\n")
        _write(tdir / "conf.toml", 'name = "{{PROJECT_NAME}}"\n')
        _write(tdir / "docs" / "notes.md", "# {{PROJECT_NAME}}\n")
        _write(tdir / "code.py", 'NAME = "{{PROJECT_NAME}}"\n')
        _write(tdir / "sub" / "plain.txt", "{{PROJECT_NAME}}\n")

        target = await bootstrap.init_project("acme")
        assert _read(target / "root.yml") == "id: acme\n"
        assert _read(target / "a" / "b" / "deep.yaml") == "id: acme\n"
        assert _read(target / "conf.toml") == 'name = "acme"\n'
        assert _read(target / "docs" / "notes.md") == "# acme\n"
        assert _read(target / "code.py") == 'NAME = "{{PROJECT_NAME}}"\n'
        assert _read(target / "sub" / "plain.txt") == "{{PROJECT_NAME}}\n"

    async def test_no_host_path_substitution(
        self, fw_root: Path, git: GitRecorder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decoy = "/decoy/host/root-xyz"
        monkeypatch.setenv("HOST_PROJECT_ROOT", decoy)
        target = await bootstrap.init_project("proj")
        compose_text = _read(target / "docker-compose.yml")
        assert decoy not in compose_text
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in compose_text

    def test_legacy_project_root_placeholder_absent_from_source(self) -> None:
        assert "{{PROJECT_ROOT}}" not in Path(bootstrap.__file__).read_text(encoding="utf-8")


# =============================================================================================
# Phase 4 — asset-tree self-replication
# =============================================================================================


class TestPhase4AssetTrees:
    def test_tuple_is_blueprints_and_scaffold(self) -> None:
        assert bootstrap._REPLICATED_ASSET_TREES == ("blueprints", "scaffold")

    async def test_unprescribed_subtrees_arrive(self, fw_root: Path, git: GitRecorder) -> None:
        _write(fw_root / "blueprints" / "zz_unnamed_subtree" / "deep" / "file.md", "unprescribed\n")
        target = await bootstrap.init_project("proj")
        assert _read(target / "blueprints" / "zz_unnamed_subtree" / "deep" / "file.md") == "unprescribed\n"

    async def test_every_tree_arrives(self, fw_root: Path, git: GitRecorder) -> None:
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            _write(fw_root / tree / "seeded_entry" / "marker.txt", f"{tree}\n")
        target = await bootstrap.init_project("proj")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert _read(target / tree / "seeded_entry" / "marker.txt") == f"{tree}\n"

    async def test_named_paths_arrive(self, fw_root: Path, git: GitRecorder) -> None:
        target = await bootstrap.init_project("proj")
        assert (target / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()
        assert (target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").is_file()

    async def test_placeholders_preserved_in_replicated_trees(self, fw_root: Path, git: GitRecorder) -> None:
        _write(fw_root / "blueprints" / "meta" / "tpl.md", "# {{PROJECT_NAME}}\n")
        target = await bootstrap.init_project("proj")
        assert _read(target / "blueprints" / "meta" / "tpl.md") == "# {{PROJECT_NAME}}\n"
        assert "{{PROJECT_NAME}}" in _read(target / "scaffold" / "epoch-framework" / "docker-compose.yml")

        # Outside the replicated trees, no templated file keeps the placeholder.
        excluded = {target / tree for tree in bootstrap._REPLICATED_ASSET_TREES}
        for path in target.rglob("*"):
            if not path.is_file() or path.suffix not in {".yml", ".yaml", ".toml", ".md"}:
                continue
            if any(path.is_relative_to(tree) for tree in excluded):
                continue
            assert "{{PROJECT_NAME}}" not in _read(path), path

    async def test_stale_destination_tree_overwritten(self, fw_root: Path, git: GitRecorder) -> None:
        _write(fw_root / "scaffold" / "epoch-framework" / "blueprints" / "stale.txt", "stale\n")
        target = await bootstrap.init_project("proj")
        assert not (target / "blueprints" / "stale.txt").exists()
        assert _read(target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md") == PERSONA_TEXT

    async def test_missing_tree_logged_and_skipped(
        self, fw_root: Path, git: GitRecorder, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        shutil.rmtree(fw_root / "blueprints")
        target = await bootstrap.init_project("proj")
        assert target == fw_root / "data" / "proj"
        assert not (target / "blueprints").exists()
        assert (target / "scaffold").is_dir()
        records = [r for r in _bootstrap_records(caplog) if r.msg == "Replication source absent, skipping: %s"]
        assert len(records) == 1
        assert records[0].getMessage() == f"Replication source absent, skipping: {fw_root / 'blueprints'}"

    async def test_docs_do_not_travel(self, fw_root: Path, git: GitRecorder) -> None:
        _write(fw_root / "docs" / "GUIDE.md", "# Guide\n")
        target = await bootstrap.init_project("proj")
        assert not (target / "docs").exists()
        assert not list(target.rglob("GUIDE.md"))

    def test_engine_personas_cite_no_docs(self) -> None:
        pattern = re.compile(r"docs/[\w./-]*\.md")
        for persona in ("CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"):
            path = REPO_ROOT / "blueprints" / "personas" / persona
            assert path.is_file(), f"persona missing: {path}"
            assert pattern.findall(_read(path)) == [], persona


# =============================================================================================
# Phase 4.5 — retired
# =============================================================================================


class TestPhase45Retired:
    async def test_target_claude_md_is_template_copy(self, fw_root: Path, git: GitRecorder) -> None:
        target = await bootstrap.init_project("proj")
        text = _read(target / "CLAUDE.md")
        assert text == _read(fw_root / "scaffold" / "epoch-framework" / "CLAUDE.md")
        assert text != _read(fw_root / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert PERSONA_MARKER not in text

    def test_framework_claude_md_is_general_project_file(self) -> None:
        root_md = REPO_ROOT / "CLAUDE.md"
        template_md = TEMPLATE / "CLAUDE.md"
        assert root_md.is_file(), f"missing: {root_md}"
        assert template_md.is_file(), f"missing: {template_md}"
        assert root_md.read_bytes() == template_md.read_bytes()
        assert PERSONA_MARKER not in _read(root_md)


# =============================================================================================
# Phase 4.6 — satellite build run files
# =============================================================================================


class TestPhase46Satellite:
    async def test_satellite_hooks_installed_and_guard_filtered(
        self, fw_root: Path, git: GitRecorder, tmp_path: Path
    ) -> None:
        hook_dir = _seed_real_hooks(fw_root)
        factory = json.loads(_read(hook_dir / "settings.json"))
        guard_cmd = 'python3 "$CLAUDE_PROJECT_DIR/.claude/guard_shell.py"'
        seeded = json.loads(_read(hook_dir / "settings.json"))
        seeded["hooks"]["PreToolUse"].append(
            {"matcher": "Glob", "hooks": [{"type": "command", "command": guard_cmd}]}
        )
        _write(hook_dir / "settings.json", json.dumps(seeded, indent=2) + "\n")

        sat = _make_satellite(tmp_path)
        target = await bootstrap.init_project("proj", template="satellite", source=str(sat))

        claude = target / ".claude"
        for name in ("log_event.py", "fence.py"):
            assert (claude / name).read_bytes() == (TEMPLATE / ".claude" / name).read_bytes()
        assert not (claude / "guard_shell.py").exists()

        raw = _read(claude / "settings.json")
        installed = json.loads(raw)
        assert raw == json.dumps(installed, indent=2) + "\n"
        assert "guard_shell.py" not in raw

        expected = {
            event: [c for c in cmds if "guard_shell.py" not in c]
            for event, cmds in _hook_commands(factory).items()
        }
        assert _hook_commands(installed) == expected
        assert list(installed["hooks"]) == list(factory["hooks"])
        assert not any(entry.get("matcher") == "Glob" for entry in installed["hooks"]["PreToolUse"])
        # The non-guard hooks keep their other fields.
        fence_entry = installed["hooks"]["PreToolUse"][0]
        assert fence_entry == factory["hooks"]["PreToolUse"][0]

    async def test_emptied_event_removed(self, fw_root: Path, git: GitRecorder, tmp_path: Path) -> None:
        hook_dir = _seed_real_hooks(fw_root)
        guard = "python3 .claude/guard_shell.py"
        _write(
            hook_dir / "settings.json",
            json.dumps({
                "hooks": {
                    "Keep": [{"hooks": [{"command": "keep"}, {"command": guard}]}],
                    "OnlyGuard": [{"hooks": [{"command": guard}]}],
                }
            }),
        )
        sat = _make_satellite(tmp_path)
        target = await bootstrap.init_project("proj", template="satellite", source=str(sat))
        installed = json.loads(_read(target / ".claude" / "settings.json"))
        assert installed == {"hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}}

    async def test_missing_hook_source_logged_and_skipped(
        self, fw_root: Path, git: GitRecorder, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        sat = _make_satellite(tmp_path)
        target = await bootstrap.init_project("proj", template="satellite", source=str(sat))
        assert not (target / ".claude").exists()
        hook_dir = fw_root / "scaffold" / "epoch-framework" / ".claude"
        records = [r for r in _bootstrap_records(caplog) if r.msg == "Event hook source absent, skipping: %s"]
        assert len(records) == 1
        assert records[0].getMessage() == f"Event hook source absent, skipping: {hook_dir}"

    async def test_fence_alone_absent_skips(
        self, fw_root: Path, git: GitRecorder, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        hook_dir = _seed_real_hooks(fw_root)
        (hook_dir / "fence.py").unlink()
        sat = _make_satellite(tmp_path)
        target = await bootstrap.init_project("proj", template="satellite", source=str(sat))
        assert not (target / ".claude").exists()
        records = [r for r in _bootstrap_records(caplog) if r.msg == "Event hook source absent, skipping: %s"]
        assert len(records) == 1
        assert records[0].getMessage() == f"Event hook source absent, skipping: {hook_dir}"

    async def test_factory_build_settings_are_template_bytes(self, fw_root: Path, git: GitRecorder) -> None:
        hook_dir = _seed_real_hooks(fw_root)
        target = await bootstrap.init_project("proj")
        assert (target / ".claude" / "settings.json").read_bytes() == (hook_dir / "settings.json").read_bytes()
        assert (target / ".claude" / "guard_shell.py").is_file()

    async def test_source_record_written_for_relative_source(
        self, fw_root: Path, git: GitRecorder, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sat = _make_satellite(tmp_path)
        monkeypatch.chdir(tmp_path)
        target = await bootstrap.init_project("proj", template="satellite", source="sat")
        assert _read(target / ".ai" / "source_root") == f"{sat.resolve()}\n"

    async def test_factory_build_has_no_ai_dir(self, fw_root: Path, git: GitRecorder) -> None:
        target = await bootstrap.init_project("proj")
        assert not (target / ".ai").exists()

    async def test_satellite_without_compose_builds_from_source(
        self, fw_root: Path, git: GitRecorder, tmp_path: Path
    ) -> None:
        _write(fw_root / "blueprints" / "framework_only" / "only_here.md", "framework\n")
        sat = _make_satellite(tmp_path)
        result = await bootstrap.init_project("proj", template="satellite", source=str(sat))
        assert result == fw_root / "data" / "proj"
        assert _read(result / "README.md") == "# proj satellite\n"
        assert _read(result / "config" / "app.toml") == 'name = "proj"\n'
        assert _read(result / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md") == "# Satellite coding persona\n"
        assert (result / "scaffold" / "satellite").is_dir()
        assert not (result / "blueprints" / "framework_only").exists()
        assert not (result / "scaffold" / "epoch-framework").exists()
        assert git.argv == [("git", "init")]

    async def test_satellite_compose_without_delta_rejected(
        self, fw_root: Path, git: GitRecorder, tmp_path: Path
    ) -> None:
        sat = _make_satellite(tmp_path, compose='name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\n')
        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj", template="satellite", source=str(sat))
        assert not (fw_root / "data" / "proj").exists()
        assert git.calls == []

    @pytest.mark.parametrize("kind", ["missing", "regular_file"])
    async def test_source_not_a_directory(
        self, fw_root: Path, git: GitRecorder, tmp_path: Path, kind: str
    ) -> None:
        bad = tmp_path / "not-a-dir"
        if kind == "regular_file":
            bad.write_text("x", encoding="utf-8")
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.init_project("proj", source=str(bad))
        assert str(exc.value) == f"Source root is not a directory: {bad}"
        assert not (fw_root / "data" / "proj").exists()
        assert git.calls == []


# =============================================================================================
# Phase 5 — .env
# =============================================================================================


class TestPhase5Env:
    async def test_env_is_empty_regular_file(self, fw_root: Path, git: GitRecorder) -> None:
        target = await bootstrap.init_project("proj")
        env = target / ".env"
        assert env.is_file()
        assert not env.is_symlink()
        assert env.stat().st_size == 0


# =============================================================================================
# Phase 6 — git init
# =============================================================================================


class TestPhase6GitInit:
    async def test_init_project_never_commits(self, fw_root: Path, git: GitRecorder) -> None:
        target = await bootstrap.init_project("proj")
        assert git.argv == [("git", "init")]
        (_, kwargs), = git.calls
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["cwd"] == str(target)
        assert not any("commit" in args for args in git.argv)

    async def test_init_project_logs_only_the_registered_info_lines(
        self, fw_root: Path, git: GitRecorder, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
        shutil.rmtree(fw_root / "blueprints")
        await bootstrap.init_project("proj")
        await bootstrap.init_project("bare", template="absent-template")
        records = _bootstrap_records(caplog)
        assert records, "expected the registered skip/fallback lines"
        for record in records:
            assert record.levelno == logging.INFO
            assert record.msg in REGISTERED_INFO_LINES, record.msg
        assert not any("initialized" in r.getMessage().lower() for r in records)

    async def test_git_failure_raises_bootstrap_error(self, fw_root: Path, git: GitRecorder) -> None:
        git.returncode = 128
        git.stderr = b"fatal: boom\n"
        target_dir = fw_root / "data" / "proj"
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.init_project("proj")
        assert str(exc.value) == f"git init failed in {target_dir} (exit 128): fatal: boom"

    async def test_real_git_init(self, fw_root: Path) -> None:
        target = await bootstrap.init_project("proj")
        assert (target / ".git").is_dir()
        proc = await asyncio.create_subprocess_exec(
            "git", "rev-parse", "--verify", "HEAD",
            cwd=str(target),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=10)
        assert proc.returncode != 0  # no commit exists


# =============================================================================================
# Return path
# =============================================================================================


class TestReturnPathSymlink:
    async def test_return_path_not_resolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: GitRecorder
    ) -> None:
        real = tmp_path / "real_root"
        _write(real / "scaffold" / "epoch-framework" / "docker-compose.yml", SYNTHETIC_COMPOSE)
        _write(real / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", PERSONA_TEXT)
        link = tmp_path / "link_root"
        link.symlink_to(real)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        result = await bootstrap.init_project("proj")
        assert result == link / "data" / "proj"
        assert result != (link / "data" / "proj").resolve()
        assert (real / "data" / "proj").is_dir()


# =============================================================================================
# §4.6 — namespace packages and root pytest.ini
# =============================================================================================


class TestNamespacePackageAndPytest:
    NAMESPACE_FILES = (
        REPO_ROOT / "modules" / "core" / "src" / "app" / "__init__.py",
        REPO_ROOT / "modules" / "orchestrator" / "src" / "app" / "__init__.py",
        TEMPLATE / "modules" / "core" / "src" / "app" / "__init__.py",
        TEMPLATE / "modules" / "orchestrator" / "src" / "app" / "__init__.py",
    )

    @pytest.mark.parametrize("path", NAMESPACE_FILES, ids=lambda p: str(p.relative_to(REPO_ROOT)))
    def test_extend_path_statements(self, path: Path) -> None:
        expected = [
            ast.dump(node)
            for node in ast.parse("from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)\n").body
        ]
        body = [ast.dump(node) for node in ast.parse(_read(path)).body]
        for statement in expected:
            assert statement in body, path

    def test_extend_path_check_can_fail(self) -> None:
        body = [ast.dump(n) for n in ast.parse("# from pkgutil import extend_path\n__path__ = []\n").body]
        expected = ast.dump(ast.parse("from pkgutil import extend_path").body[0])
        assert expected not in body

    def test_root_pytest_ini_pythonpath(self) -> None:
        ini = _pytest_section(REPO_ROOT / "pytest.ini")
        assert ini["pythonpath"] == "modules/core/src modules/orchestrator/src modules/orchestrator"


# =============================================================================================
# §4.2.2 — start_target_runtime
# =============================================================================================

# The target directory and the compose project name differ on purpose: the poll filter and the
# log line must use the compose `name:`, the guard message the directory name.
TARGET_DIR_NAME = "m7-target"
COMPOSE_NAME = "m7-project"
TARGET_COMPOSE = f"""name: "{COMPOSE_NAME}"

services:
  delta:
    build: .
    env_file: .env
    volumes:
      - ${{HOST_PROJECT_ROOT}}/modules:/app/modules
"""
COMPOSE_ARGV = ("docker", "compose", "up", "-d", "--build")
PS_ARGV = ("docker", "ps", "--filter", f"name={COMPOSE_NAME}-delta", "--format", "{{.Status}}")
HOST_ROOT = "/host/root"
APP_TARGET = Path("/app/data") / TARGET_DIR_NAME
HOST_TARGET = f"{HOST_ROOT}/data/{TARGET_DIR_NAME}"
HOST_ROOT_ERROR = (
    "HOST_PROJECT_ROOT environment variable is required to translate container paths for the "
    "Docker daemon."
)


def _guard_message(problem: str, env_path: Path, name: str, host_project_root: object) -> str:
    """The contract's whole `.env` guard template, written out independently of the code."""
    return (
        f"{problem}: {env_path}. Target '{name}' must set HOST_PROJECT_ROOT to its own host-absolute "
        f"root, exactly: {host_project_root}. Copy .env.example to .env and set that value. It is "
        "the HOST_PROJECT_ROOT the target container receives in its own environment via `env_file`, "
        "and the one a manual `docker compose` run from the target directory interpolates into the "
        "volume paths."
    )


class _DockerProc:
    def __init__(self, returncode: int, stdout: bytes, stderr: bytes) -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr


class DockerRecorder:
    """Stands in for ``asyncio.create_subprocess_exec``: records each call and answers
    ``docker compose`` and ``docker ps`` separately. ``ps_stdout`` holds one entry per poll; the
    last entry repeats for every later poll."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []
        self.compose_returncode = 0
        self.compose_stderr = b""
        self.ps_stdout: list[bytes] = [b"Up 2 seconds\n"]
        self.ps_returncode = 0
        self.ps_stderr = b""
        self._polls = 0

    async def __call__(self, *args: str, **kwargs: object) -> _DockerProc:
        self.calls.append((args, kwargs))
        if args[:2] == ("docker", "compose"):
            return _DockerProc(self.compose_returncode, b"", self.compose_stderr)
        stdout = self.ps_stdout[min(self._polls, len(self.ps_stdout) - 1)]
        self._polls += 1
        return _DockerProc(self.ps_returncode, stdout, self.ps_stderr)

    @property
    def compose_calls(self) -> list[tuple[tuple, dict]]:
        return [(a, k) for a, k in self.calls if a[:2] == ("docker", "compose")]

    @property
    def ps_calls(self) -> list[tuple[tuple, dict]]:
        return [(a, k) for a, k in self.calls if a[:2] == ("docker", "ps")]


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> DockerRecorder:
    recorder = DockerRecorder()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", recorder)
    return recorder


@pytest.fixture
def mock_sleep(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    sleep = AsyncMock(return_value=None)
    monkeypatch.setattr(bootstrap.asyncio, "sleep", sleep)
    return sleep


def _make_target(base: Path, env_text: str | None, compose: str = TARGET_COMPOSE) -> Path:
    """A target under ``base``; ``env_text=None`` leaves ``.env`` absent."""
    target = base / TARGET_DIR_NAME
    _write(target / "docker-compose.yml", compose)
    if env_text is not None:
        _write(target / ".env", env_text)
    return target


def _own_env(target: Path) -> str:
    return f"HOST_PROJECT_ROOT={target.resolve()}\n"


def _fake_app_target(monkeypatch: pytest.MonkeyPatch, real: Path) -> Path:
    """Make the target at ``real`` (under ``tmp_path``) report ``/app/data/<name>`` from
    ``Path.resolve``. Reads of that ``/app`` path are redirected to ``real``, so no test touches
    the live ``/app/data``."""
    app = Path("/app/data") / real.name
    original_resolve = Path.resolve
    original_is_file = Path.is_file
    original_read_text = Path.read_text

    def redirect(path: Path) -> Path:
        if path == app or app in path.parents:
            return real / path.relative_to(app)
        return path

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == real or self == app:
            return app
        return original_resolve(self, strict=strict)

    def fake_is_file(self: Path, *args: object, **kwargs: object) -> bool:
        return original_is_file(redirect(self), *args, **kwargs)

    def fake_read_text(self: Path, *args: object, **kwargs: object) -> str:
        return original_read_text(redirect(self), *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    monkeypatch.setattr(Path, "is_file", fake_is_file)
    monkeypatch.setattr(Path, "read_text", fake_read_text)
    return app


class TestReadProjectName:
    def test_valid_compose_returns_name(self, tmp_path: Path) -> None:
        compose = _write(tmp_path / "docker-compose.yml", TARGET_COMPOSE)
        assert bootstrap._read_project_name(compose) == COMPOSE_NAME

    def test_missing_compose_propagates_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError) as exc:
            bootstrap._read_project_name(tmp_path / "docker-compose.yml")
        assert type(exc.value) is FileNotFoundError
        assert not isinstance(exc.value, bootstrap.BootstrapError)

    async def test_missing_compose_propagates_from_runtime(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = tmp_path / TARGET_DIR_NAME
        target.mkdir()
        with pytest.raises(FileNotFoundError) as exc:
            await bootstrap.start_target_runtime(target)
        assert type(exc.value) is FileNotFoundError
        assert docker.calls == []

    def test_whitespace_only_name_raises(self, tmp_path: Path) -> None:
        compose = _write(tmp_path / "docker-compose.yml", 'name: "   "\nservices: {}\n')
        with pytest.raises(bootstrap.BootstrapError) as exc:
            bootstrap._read_project_name(compose)
        assert str(exc.value).endswith("got: '   '")
        assert str(exc.value) == (
            f"Compose file at {compose} does not contain a string `name:` field; got: '   '"
        )

    @pytest.mark.parametrize(
        ("text", "got"),
        [
            ("name: 5\n", "5"),
            ("- a\n- b\n", "None"),
            ("just-a-scalar\n", "None"),
            ("services: {}\n", "None"),
            ("", "None"),
        ],
        ids=["int-name", "list", "scalar", "no-name", "empty"],
    )
    def test_non_string_name_raises(self, tmp_path: Path, text: str, got: str) -> None:
        compose = _write(tmp_path / "docker-compose.yml", text)
        with pytest.raises(
            bootstrap.BootstrapError,
            match=r"Compose file at .* does not contain a string `name:` field; got: .*",
        ) as exc:
            bootstrap._read_project_name(compose)
        assert str(exc.value).endswith(f"got: {got}")

    async def test_name_read_before_env_guard(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        # No .env at all: a bad compose name must be what raises, so the name is read first.
        target = _make_target(tmp_path, None, compose="services: {}\n")
        with pytest.raises(bootstrap.BootstrapError, match="does not contain a string `name:` field"):
            await bootstrap.start_target_runtime(target)
        assert docker.calls == []

    def test_yaml_imported_only_when_invoked(self, tmp_path: Path) -> None:
        compose = _write(tmp_path / "docker-compose.yml", TARGET_COMPOSE)
        src_root = Path(bootstrap.__file__).resolve().parents[2]
        script = (
            "import sys\n"
            "from pathlib import Path\n"
            "import app.orchestrator.bootstrap as b\n"
            "assert 'yaml' not in sys.modules, 'yaml imported when bootstrap was imported'\n"
            "name = b._read_project_name(Path(sys.argv[1]))\n"
            "assert 'yaml' in sys.modules, 'yaml not imported by _read_project_name'\n"
            "print(name)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(compose)],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(src_root)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == COMPOSE_NAME


class TestTranslateToHostPath:
    def test_app_prefix_maps_to_host_root(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOST_PROJECT_ROOT", HOST_ROOT)
        assert bootstrap._translate_to_host_path(APP_TARGET) == Path(HOST_TARGET)

    @pytest.mark.parametrize("path", ["/application/p", "/elsewhere/p"])
    def test_prefix_checked_before_env_read(self, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        assert bootstrap._translate_to_host_path(Path(path)) == Path(path)

    @pytest.mark.parametrize("path", ["/application/p", "/elsewhere/p"])
    def test_non_app_path_unchanged_with_host_root_set(
        self, monkeypatch: pytest.MonkeyPatch, path: str
    ) -> None:
        monkeypatch.setenv("HOST_PROJECT_ROOT", HOST_ROOT)
        assert bootstrap._translate_to_host_path(Path(path)) == Path(path)

    @pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
    def test_app_prefix_without_host_root_raises(
        self, monkeypatch: pytest.MonkeyPatch, value: str | None
    ) -> None:
        if value is None:
            monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("HOST_PROJECT_ROOT", value)
        with pytest.raises(bootstrap.BootstrapError) as exc:
            bootstrap._translate_to_host_path(APP_TARGET)
        assert str(exc.value) == HOST_ROOT_ERROR


class TestParseEnvFile:
    def test_matching_quotes_stripped_once(self, tmp_path: Path) -> None:
        env = _write(
            tmp_path / ".env",
            "\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\nM='x\"\nN=\"'z'\"\n",
        )
        assert bootstrap._parse_env_file(env) == {
            "A": "b=c", "Q": "x", "D": "y", "M": "'x\"", "N": "'z'"
        }

    def test_later_declaration_wins_even_empty(self, tmp_path: Path) -> None:
        env = _write(tmp_path / ".env", "K=first\nK=\n")
        assert bootstrap._parse_env_file(env) == {"K": ""}


class TestEnvMountGuard:
    async def test_missing_env_raises_before_compose(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = _make_target(tmp_path, None)
        root = target.resolve()
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == _guard_message(
            "Target .env file is missing", root / ".env", TARGET_DIR_NAME, root
        )
        assert docker.calls == []

    async def test_env_directory_raises_missing_not_is_a_directory(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = _make_target(tmp_path, None)
        (target / ".env").mkdir()
        root = target.resolve()
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert not isinstance(exc.value, IsADirectoryError)
        assert str(exc.value) == _guard_message(
            "Target .env file is missing", root / ".env", TARGET_DIR_NAME, root
        )
        assert docker.calls == []

    @pytest.mark.parametrize(
        "env_text",
        ["", "OTHER=1\n", "HOST_PROJECT_ROOT=\n", 'HOST_PROJECT_ROOT=""\n', "# HOST_PROJECT_ROOT=/somewhere\n"],
        ids=["empty", "other-only", "empty-value", "empty-quoted", "commented"],
    )
    async def test_unset_host_root_raises_before_compose(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock, env_text: str
    ) -> None:
        target = _make_target(tmp_path, env_text)
        root = target.resolve()
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == _guard_message(
            "Target .env file does not set HOST_PROJECT_ROOT", root / ".env", TARGET_DIR_NAME, root
        )
        assert docker.calls == []

    async def test_later_empty_declaration_wins(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = tmp_path / TARGET_DIR_NAME
        root = target.resolve()
        _make_target(tmp_path, f"HOST_PROJECT_ROOT={root}\nHOST_PROJECT_ROOT=\n")
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == _guard_message(
            "Target .env file does not set HOST_PROJECT_ROOT", root / ".env", TARGET_DIR_NAME, root
        )
        assert docker.calls == []

    async def test_wrong_basename_raises_before_compose(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = tmp_path / TARGET_DIR_NAME
        root = target.resolve()
        elsewhere = f"{root.parent}/some-other-target"
        _make_target(tmp_path, f"HOST_PROJECT_ROOT={elsewhere}\n")
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        problem = f"Target .env sets HOST_PROJECT_ROOT to {elsewhere}, which is not this target's own root"
        assert str(exc.value) == _guard_message(problem, root / ".env", TARGET_DIR_NAME, root)
        assert docker.calls == []

    async def test_right_basename_wrong_prefix_raises_before_compose(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = tmp_path / TARGET_DIR_NAME
        root = target.resolve()
        wrong = f"/wrong/prefix/{TARGET_DIR_NAME}"
        _make_target(tmp_path, f"HOST_PROJECT_ROOT={wrong}\n")
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        problem = f"Target .env sets HOST_PROJECT_ROOT to {wrong}, which is not this target's own root"
        assert str(exc.value) == _guard_message(problem, root / ".env", TARGET_DIR_NAME, root)
        assert docker.calls == []

    async def test_guard_message_equals_whole_template(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = _make_target(tmp_path, None)
        root = target.resolve()
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == (
            f"Target .env file is missing: {root / '.env'}. Target '{TARGET_DIR_NAME}' must set "
            f"HOST_PROJECT_ROOT to its own host-absolute root, exactly: {root}. Copy .env.example to "
            ".env and set that value. It is the HOST_PROJECT_ROOT the target container receives in "
            "its own environment via `env_file`, and the one a manual `docker compose` run from the "
            "target directory interpolates into the volume paths."
        )

    @pytest.mark.parametrize("quote", ["", '"', "'"], ids=["bare", "double", "single"])
    async def test_own_root_passes_guard(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock, quote: str
    ) -> None:
        target = tmp_path / TARGET_DIR_NAME
        root = target.resolve()
        _make_target(tmp_path, f"OTHER=1\nHOST_PROJECT_ROOT={quote}{root}{quote}\n")
        await bootstrap.start_target_runtime(target)
        assert len(docker.compose_calls) == 1

    async def test_app_target_guard_compares_translated_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        # The .env names the container path: right for the container, wrong for the daemon.
        monkeypatch.setenv("HOST_PROJECT_ROOT", HOST_ROOT)
        real = _make_target(tmp_path, f"HOST_PROJECT_ROOT={APP_TARGET}\n")
        app = _fake_app_target(monkeypatch, real)
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(real)
        problem = f"Target .env sets HOST_PROJECT_ROOT to {APP_TARGET}, which is not this target's own root"
        assert str(exc.value) == _guard_message(problem, app / ".env", TARGET_DIR_NAME, HOST_TARGET)
        assert docker.calls == []


class TestDockerComposeExecution:
    async def test_compose_argv_is_exact(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        # This test concerns argv ONLY. The host root travels in the child's `env=` (see the
        # env tests below); do not "restore" anything here by deleting `env=` from the call.
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        await bootstrap.start_target_runtime(target)
        (args, _), = docker.compose_calls
        assert args == COMPOSE_ARGV

    async def test_compose_call_kwargs(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        await bootstrap.start_target_runtime(target)
        (_, kwargs), = docker.compose_calls
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert isinstance(kwargs["cwd"], str)

    async def test_decoy_host_root_replaced_by_target_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/framework/root")
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        await bootstrap.start_target_runtime(target)
        (_, kwargs), = docker.compose_calls
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == str(target.resolve())
        assert kwargs["env"]["HOST_PROJECT_ROOT"] != "/decoy/framework/root"

    async def test_in_container_app_path_env_carries_host_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        monkeypatch.setenv("HOST_PROJECT_ROOT", HOST_ROOT)
        real = _make_target(tmp_path, f"HOST_PROJECT_ROOT={HOST_TARGET}\n")
        app = _fake_app_target(monkeypatch, real)
        _patch_exists(monkeypatch, "/.dockerenv", True)
        await bootstrap.start_target_runtime(real)
        (_, kwargs), = docker.compose_calls
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == HOST_TARGET
        assert kwargs["cwd"] == str(app)

    async def test_unrelated_env_var_survives(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        monkeypatch.setenv("M7_UNRELATED_VAR", "kept-value")
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        await bootstrap.start_target_runtime(target)
        (_, kwargs), = docker.compose_calls
        assert kwargs["env"]["M7_UNRELATED_VAR"] == "kept-value"
        assert kwargs["env"]["PATH"] == os.environ["PATH"]

    async def test_files_byte_identical_after_call(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = _make_target(tmp_path, "# target env\n" + _own_env(tmp_path / TARGET_DIR_NAME))
        compose_before = (target / "docker-compose.yml").read_bytes()
        env_before = (target / ".env").read_bytes()
        await bootstrap.start_target_runtime(target)
        assert (target / "docker-compose.yml").read_bytes() == compose_before
        assert (target / ".env").read_bytes() == env_before
        assert b"${HOST_PROJECT_ROOT}" in compose_before

    async def test_compose_failure_raises_with_decoded_stderr(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        docker.compose_returncode = 17
        docker.compose_stderr = b"  boom \xff failure\n"
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        with pytest.raises(bootstrap.BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == "`docker compose up` failed (exit 17): boom � failure"
        assert docker.ps_calls == []


class TestContextAwareCwd:
    async def test_host_side_uses_translated_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        monkeypatch.setenv("HOST_PROJECT_ROOT", HOST_ROOT)
        real = _make_target(tmp_path, f"HOST_PROJECT_ROOT={HOST_TARGET}\n")
        _fake_app_target(monkeypatch, real)
        _patch_exists(monkeypatch, "/.dockerenv", False)
        await bootstrap.start_target_runtime(real)
        (_, kwargs), = docker.compose_calls
        assert kwargs["cwd"] == HOST_TARGET
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == HOST_TARGET

    async def test_in_container_uses_resolved_container_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        monkeypatch.setenv("HOST_PROJECT_ROOT", HOST_ROOT)
        real = _make_target(tmp_path, f"HOST_PROJECT_ROOT={HOST_TARGET}\n")
        app = _fake_app_target(monkeypatch, real)
        _patch_exists(monkeypatch, "/.dockerenv", True)
        await bootstrap.start_target_runtime(real)
        (_, kwargs), = docker.compose_calls
        assert kwargs["cwd"] == str(app)

    async def test_relative_path_resolved_before_prefix_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        monkeypatch.chdir(tmp_path)
        _patch_exists(monkeypatch, "/.dockerenv", False)
        await bootstrap.start_target_runtime(Path(TARGET_DIR_NAME))
        (_, kwargs), = docker.compose_calls
        assert kwargs["cwd"] == str(target.resolve())


class TestHealthCheck:
    async def test_immediate_up_logs_and_returns(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        docker.ps_stdout = [b"Up 2 seconds\n"]
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        assert await bootstrap.start_target_runtime(target) is None
        up = [r for r in _bootstrap_records(caplog) if r.msg == "Target container %s-delta is up."]
        assert len(up) == 1
        assert up[0].levelno == logging.INFO
        assert up[0].getMessage() == f"Target container {COMPOSE_NAME}-delta is up."
        assert len(docker.ps_calls) == 1
        mock_sleep.assert_not_awaited()

    async def test_poll_arguments(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        docker.ps_stdout = [b"", b"Created\n", b"Up 1 second\n"]
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        await bootstrap.start_target_runtime(target)
        assert len(docker.ps_calls) == 3
        for args, kwargs in docker.ps_calls:
            assert args == PS_ARGV
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert kwargs["stdout"] == asyncio.subprocess.PIPE
            assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert mock_sleep.await_args_list == [call(2)] * 2

    async def test_success_decided_on_stdout_alone(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        docker.ps_stdout = [b"Up 3 seconds\n"]
        docker.ps_returncode = 1
        docker.ps_stderr = b"error: something went wrong\n"
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        assert await bootstrap.start_target_runtime(target) is None
        assert len(docker.ps_calls) == 1

    async def test_up_on_stderr_only_is_not_success(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        docker.ps_stdout = [b""]
        docker.ps_stderr = b"Up\n"
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        with pytest.raises(TimeoutError):
            await bootstrap.start_target_runtime(target)

    async def test_timeout_after_30_attempts(
        self, tmp_path: Path, docker: DockerRecorder, mock_sleep: AsyncMock
    ) -> None:
        docker.ps_stdout = [b"Created\n"]
        target = _make_target(tmp_path, _own_env(tmp_path / TARGET_DIR_NAME))
        with pytest.raises(TimeoutError) as exc:
            await bootstrap.start_target_runtime(target)
        assert type(exc.value) is TimeoutError
        assert str(exc.value) == (
            f"Container {COMPOSE_NAME}-delta did not report an 'Up' status after 30 attempts."
        )
        assert len(docker.ps_calls) == 30
        assert mock_sleep.call_count == 30
        assert mock_sleep.await_args_list == [call(2)] * 30
