"""Tests for ``app.orchestrator.bootstrap`` and the shipped scaffold template (§4.1)."""

import ast
import asyncio
import configparser
import json
import logging
import os
import re
import shlex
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
    _framework_root,
    _is_running_in_container,
    _parse_env_file,
    _read_project_name,
    _translate_to_host_path,
    init_project,
    start_target_runtime,
)

# modules/orchestrator/tests/test_bootstrap.py -> framework root
REAL_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REAL_ROOT / "scaffold" / "epoch-framework"
LOGGER_NAME = bootstrap.__name__

REGISTERED_LINES = {
    "Replication source absent, skipping: %s",
    "Template subdirectory absent, creating bare project: %s",
    "Event hook source absent, skipping: %s",
    "Target container %s-delta is up.",
}

INVENTORY = [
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

VALID_COMPOSE = """name: "{{PROJECT_NAME}}"

services:
  delta:
    image: python:3.13
    command: tail -f /dev/null

networks:
  phoenix_network:
    driver: bridge
"""

HOST_ROOT_VAR = "${HOST_PROJECT_ROOT}"
SOCKET = "/var/run/docker.sock:/var/run/docker.sock"


# --------------------------------------------------------------------------- helpers


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def make_framework(root: Path, compose: str | None = VALID_COMPOSE) -> Path:
    """Seed a temporary framework root with scaffold/epoch-framework/ and blueprints/."""
    template = root / "scaffold" / "epoch-framework"
    template.mkdir(parents=True)
    if compose is not None:
        _write(template / "docker-compose.yml", compose)
    _write(template / "README.md", "# {{PROJECT_NAME}}\n")
    _write(template / "CLAUDE.md", "# General project file\n")
    _write(root / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", "persona\n")
    return root


class FakeProcess:
    def __init__(self, returncode: int, stderr: bytes):
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return b"", self._stderr


class GitRecorder:
    def __init__(self):
        self.calls: list[tuple[tuple, dict]] = []
        self.returncode = 0
        self.stderr = b""

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return FakeProcess(self.returncode, self.stderr)

    @property
    def argv(self):
        return [args for args, _ in self.calls]


@pytest.fixture
def fw(tmp_path, monkeypatch) -> Path:
    root = make_framework(tmp_path / "fw")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture
def git(monkeypatch) -> GitRecorder:
    recorder = GitRecorder()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", recorder)
    return recorder


def bootstrap_records(caplog):
    return [r for r in caplog.records if r.name == LOGGER_NAME and r.levelno == logging.INFO]


def fake_exists(monkeypatch, path: str, value: bool):
    real = Path.exists

    def exists(self, *args, **kwargs):
        if str(self) == path:
            return value
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)


# --------------------------------------------------------------- scaffold template §4.1


def _compose() -> dict:
    return yaml.safe_load((TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8"))


def _delta() -> dict:
    return _compose()["services"]["delta"]


def _dockerfile_lines() -> list[str]:
    return (TEMPLATE / "Dockerfile").read_text(encoding="utf-8").splitlines()


def forbidden_copy_lines(lines: list[str]) -> list[str]:
    """COPY/ADD lines whose source names ``blueprints`` or a ``data`` path, in any form."""
    flagged = []
    for line in lines:
        try:
            tokens = shlex.split(line, comments=True)
        except ValueError:
            continue
        if not tokens or tokens[0].upper() not in ("COPY", "ADD"):
            continue
        args = [t for t in tokens[1:] if not t.startswith("--")]
        for src in args[:-1]:
            src = src[2:] if src.startswith("./") else src
            if src.strip("/").split("/")[0] in ("blueprints", "data"):
                flagged.append(line)
                break
    return flagged


def copy_modules_workdirs(lines: list[str]) -> list[str]:
    workdir = "/"
    found = []
    for line in lines:
        stripped = line.strip()
        if stripped.upper().startswith("WORKDIR "):
            target = stripped.split(None, 1)[1].strip()
            workdir = target if target.startswith("/") else f"{workdir.rstrip('/')}/{target}"
        elif stripped.startswith("COPY modules/"):
            found.append(workdir)
    return found


def _has_namespace_statements(path: Path) -> bool:
    body = ast.parse(path.read_text(encoding="utf-8")).body
    dumps = [ast.dump(node) for node in body]
    wanted = [
        ast.dump(ast.parse(src).body[0])
        for src in ("from pkgutil import extend_path", "__path__ = extend_path(__path__, __name__)")
    ]
    return all(w in dumps for w in wanted)


def _pytest_asyncio_floor(pyproject: Path) -> tuple[int, int]:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    spec = data["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
    major, minor = re.search(r"(\d+)\.(\d+)", spec).groups()
    return int(major), int(minor)


class TestScaffoldTemplate:
    def test_inventory_has_24_files_and_all_exist(self):
        assert len(set(INVENTORY)) == 24
        missing = [p for p in INVENTORY if not (TEMPLATE / p).is_file()]
        assert missing == []

    # -- compose bullets 1-8, 11-14, 18
    def test_b01_project_name_only_in_name_field_service_is_delta(self):
        text = (TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8")
        assert text.count("{{PROJECT_NAME}}") == 1
        name_lines = [l for l in text.splitlines() if l.startswith("name:")]
        assert name_lines == ['name: "{{PROJECT_NAME}}"']
        assert list(_compose()["services"]) == ["delta"]

    def test_no_container_name(self):
        assert "container_name" not in _delta()
        assert "container_name" not in (TEMPLATE / "docker-compose.yml").read_text()

    def test_delta_volumes_hold_all_canonical_mounts(self):
        volumes = _delta()["volumes"]
        for expected in (
            f"{HOST_ROOT_VAR}/modules:/app/modules",
            f"{HOST_ROOT_VAR}/pytest.ini:/app/pytest.ini",
            f"{HOST_ROOT_VAR}/CLAUDE.md:/app/CLAUDE.md:ro",
            f"{HOST_ROOT_VAR}/.ai:/app/.ai",
            f"{HOST_ROOT_VAR}/blueprints:/app/blueprints",
            f"{HOST_ROOT_VAR}/scaffold:/app/scaffold",
            f"{HOST_ROOT_VAR}/data:/app/data",
            SOCKET,
        ):
            assert expected in volumes

    def test_volume_sources_use_host_project_root_except_socket(self):
        sources = [v.split(":", 1)[0] for v in _delta()["volumes"] if v != SOCKET]
        assert sources
        assert all(s.startswith(f"{HOST_ROOT_VAR}/") for s in sources)
        assert not any(s.startswith("./") for s in sources)
        assert "{{PROJECT_ROOT}}" not in (TEMPLATE / "docker-compose.yml").read_text()

    def test_env_file_init_command(self):
        delta = _delta()
        assert delta["env_file"] == [".env"]
        assert delta["init"] is True
        assert delta["command"] == "tail -f /dev/null"

    def test_network_and_environment(self):
        compose = _compose()
        assert compose["networks"]["phoenix_network"]["driver"] == "bridge"
        assert "phoenix_network" in _delta()["networks"]
        env = _delta()["environment"]
        for entry in (
            "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator",
            "DELTA_BLUEPRINTS_DIR=/app/blueprints",
            "PYTHONUNBUFFERED=1",
        ):
            assert entry in env

    # -- Dockerfile bullets 9-10
    def test_dockerfile_workdir_is_app_at_every_copy_modules_line(self):
        assert copy_modules_workdirs(_dockerfile_lines()) == ["/app"] * 3

    def test_workdir_walker_detects_a_missing_reset(self):
        lines = ["WORKDIR /app", "COPY modules/a ./", "WORKDIR /app/modules/a", "COPY modules/b ./"]
        assert copy_modules_workdirs(lines) == ["/app", "/app/modules/a"]

    def test_dockerfile_never_copies_blueprints_or_data(self):
        assert forbidden_copy_lines(_dockerfile_lines()) == []

    @pytest.mark.parametrize(
        "decoy",
        [
            "COPY --chown=x blueprints/ /app/blueprints",
            "ADD blueprints/ /app/blueprints",
            "COPY ./data/ /app/data",
        ],
    )
    def test_copy_check_reports_exactly_the_decoy(self, decoy):
        assert forbidden_copy_lines([*_dockerfile_lines(), decoy]) == [decoy]

    # -- pytest.ini / pyproject bullets 15-16
    def test_pytest_ini_values(self):
        parser = configparser.ConfigParser()
        parser.read(TEMPLATE / "pytest.ini")
        section = parser["pytest"]
        assert section["asyncio_mode"] == "auto"
        assert section["asyncio_default_fixture_loop_scope"] == "function"
        assert section["filterwarnings"] == "error"

    def test_pytest_asyncio_floor_is_at_least_0_24_as_a_tuple(self):
        for rel in ("pyproject.toml", "modules/core/pyproject.toml", "modules/orchestrator/pyproject.toml"):
            assert _pytest_asyncio_floor(TEMPLATE / rel) >= (0, 24)

    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_module_pyprojects_declare_packages(self, module):
        data = tomllib.loads((TEMPLATE / "modules" / module / "pyproject.toml").read_text())
        assert data["tool"]["poetry"]["packages"] == [{"include": "app", "from": "src"}]

    def test_root_pyproject_has_project_table_and_poetry_packages(self):
        data = tomllib.loads((TEMPLATE / "pyproject.toml").read_text())
        assert "project" in data
        assert data["tool"]["poetry"]["packages"]

    # -- .claude bullet 17
    def test_claude_dir_holds_settings_log_event_and_guard(self):
        for name in ("settings.json", "log_event.py", "guard_shell.py"):
            assert (TEMPLATE / ".claude" / name).is_file()

    # -- locks / gitignore
    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_module_lock_byte_equal_to_framework_lock(self, module):
        rel = Path("modules") / module / "poetry.lock"
        assert (TEMPLATE / rel).read_bytes() == (REAL_ROOT / rel).read_bytes()

    def test_gitignore_keeps_locks_and_ignores_env(self):
        lines = (TEMPLATE / ".gitignore").read_text().splitlines()
        live = [l for l in lines if l.strip() and not l.lstrip().startswith("#")]
        assert not any("poetry.lock" in l for l in live)
        assert ".env" in live

    # -- namespace packages §4.6
    @pytest.mark.parametrize(
        "base", [REAL_ROOT, TEMPLATE], ids=["framework", "template"]
    )
    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_namespace_statements_by_ast(self, base, module):
        assert _has_namespace_statements(base / "modules" / module / "src" / "app" / "__init__.py")

    def test_namespace_check_rejects_a_file_without_the_statements(self, tmp_path):
        bad = _write(tmp_path / "__init__.py", "# from pkgutil import extend_path\n")
        assert not _has_namespace_statements(bad)

    def test_root_pytest_ini_pythonpath_is_exact(self):
        parser = configparser.ConfigParser()
        parser.read(REAL_ROOT / "pytest.ini")
        assert (
            parser["pytest"]["pythonpath"]
            == "modules/core/src modules/orchestrator/src modules/orchestrator"
        )


# ------------------------------------------------------------------------- module guards


class TestNoModuleLevelYaml:
    def test_no_top_level_yaml_import(self):
        tree = ast.parse(Path(bootstrap.__file__).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                assert all(a.name.split(".")[0] != "yaml" for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "yaml"

    async def test_copytree_oserror_propagates_unwrapped(self, fw, git, monkeypatch):
        def boom(*args, **kwargs):
            raise OSError("disk exploded")

        monkeypatch.setattr(bootstrap.shutil, "copytree", boom)
        with pytest.raises(OSError, match="disk exploded") as excinfo:
            await init_project("proj")
        assert type(excinfo.value) is OSError
        assert not isinstance(excinfo.value, BootstrapError)

    def test_bootstrap_source_has_no_legacy_project_root_placeholder(self):
        assert "{{PROJECT_ROOT}}" not in Path(bootstrap.__file__).read_text(encoding="utf-8")


class TestContainerProbe:
    def test_true_when_dockerenv_exists(self, monkeypatch):
        fake_exists(monkeypatch, "/.dockerenv", True)
        assert _is_running_in_container() is True

    def test_false_when_dockerenv_absent_whatever_the_env(self, monkeypatch):
        fake_exists(monkeypatch, "/.dockerenv", False)
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "unix:///x")
        assert _is_running_in_container() is False


# ----------------------------------------------------------------------------- Phase 1


async def run_expecting_failure(name="proj"):
    with pytest.raises(BlueprintValidationError):
        await init_project(name)


class _ExplodingYaml:
    def __getattr__(self, attr):
        raise AssertionError(f"yaml.{attr} used during init_project")


class TestValidation:
    async def test_validation_does_not_parse_yaml(self, fw, git, monkeypatch):
        monkeypatch.setitem(sys.modules, "yaml", _ExplodingYaml())
        assert await init_project("proj") == fw / "data" / "proj"

    async def test_accepts_services_with_trailing_comment(self, tmp_path, monkeypatch, git):
        root = make_framework(
            tmp_path / "fw", VALID_COMPOSE.replace("services:", "services:  # comment")
        )
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        assert await init_project("proj") == root / "data" / "proj"

    @pytest.mark.parametrize(
        "compose",
        [
            'name: "{{PROJECT_NAME}}"\n  services:\n    delta:\n      image: x\n',
            'name: "{{PROJECT_NAME}}"\nservices:\n  delta-db:\n    image: x\n',
            'name: "{{PROJECT_NAME}}"\nservices:\n  other:\n    image: x\nnetworks:\n  delta:\n    driver: bridge\n',
            'name: "{{PROJECT_NAME}}"\nservices:\n  delta:  # trailing\n    image: x\n',
            'name: "{{PROJECT_NAME}}"\nservices:\n  other:\n    image: x\n',
        ],
        ids=["indented-services", "delta-db", "delta-under-networks", "delta-with-comment", "no-delta"],
    )
    async def test_invalid_compose_fails_and_creates_nothing(self, tmp_path, monkeypatch, git, compose):
        root = make_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        await run_expecting_failure()
        assert not (root / "data" / "proj").exists()
        assert git.calls == []

    async def test_column_zero_comment_between_services_and_delta_passes(self, tmp_path, monkeypatch, git):
        compose = 'name: "{{PROJECT_NAME}}"\nservices:\n# a comment\n  delta:\n    image: x\n'
        root = make_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        assert await init_project("proj") == root / "data" / "proj"

    async def test_placeholder_on_non_name_line_fails_and_creates_nothing(self, tmp_path, monkeypatch, git):
        compose = VALID_COMPOSE.replace("image: python:3.13", 'image: "{{PROJECT_NAME}}"')
        root = make_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        await run_expecting_failure()
        assert not (root / "data" / "proj").exists()
        assert git.calls == []

    async def test_missing_compose_without_source_raises(self, tmp_path, monkeypatch, git):
        root = make_framework(tmp_path / "fw", compose=None)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        await run_expecting_failure()
        assert not (root / "data" / "proj").exists()

    async def test_shipped_template_bootstraps_with_real_git(self, tmp_path, monkeypatch):
        root = tmp_path / "fw"
        shutil.copytree(
            TEMPLATE,
            root / "scaffold" / "epoch-framework",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        _write(root / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", "persona\n")
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        target = await init_project("shipped-proj")
        compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert 'name: "shipped-proj"' in compose
        assert "{{PROJECT_NAME}}" not in compose
        assert (target / ".git").is_dir()
        assert compose.index("\nservices:") < compose.index("\nnetworks:")


# ------------------------------------------------------------------------ Phases 2 and 3


class TestPhase2And3:
    async def test_existing_project_without_template_raises(self, tmp_path, monkeypatch, git):
        root = tmp_path / "fw"
        (root / "data" / "proj").mkdir(parents=True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        with pytest.raises(BootstrapError):
            await init_project("proj")
        assert git.calls == []

    async def test_existing_project_with_template_raises(self, fw, git):
        (fw / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError):
            await init_project("proj")

    async def test_missing_template_creates_bare_project_and_logs_absent_template(
        self, tmp_path, monkeypatch, git, caplog
    ):
        root = tmp_path / "fw"
        root.mkdir()
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        caplog.set_level(logging.INFO)
        target = await init_project("proj")
        assert target == root / "data" / "proj"
        assert target.is_dir()
        absent = root / "scaffold" / "epoch-framework"
        bare = [
            r for r in bootstrap_records(caplog)
            if r.msg == "Template subdirectory absent, creating bare project: %s"
        ]
        assert len(bare) == 1
        assert bare[0].args == (absent,)

    async def test_no_host_path_substitution(self, tmp_path, monkeypatch, git):
        compose = VALID_COMPOSE.replace(
            "    command: tail -f /dev/null\n",
            f"    command: tail -f /dev/null\n    volumes:\n      - {HOST_ROOT_VAR}/modules:/app/modules\n",
        )
        root = make_framework(tmp_path / "fw", compose)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")
        target = await init_project("proj")
        text = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert "/decoy/host/root" not in text
        assert f"{HOST_ROOT_VAR}/modules:/app/modules" in text

    async def test_templating_reaches_nested_files_and_exactly_the_suffix_set(self, fw, git):
        template = fw / "scaffold" / "epoch-framework"
        body = "id: {{PROJECT_NAME}}\n"
        _write(template / "root.yml", body)
        _write(template / "a" / "b" / "deep.yaml", body)
        _write(template / "conf.toml", body)
        _write(template / "sub" / "notes.md", body)
        _write(template / "code.py", body)
        _write(template / "plain.txt", body)
        target = await init_project("proj")
        for rel in ("root.yml", "a/b/deep.yaml", "conf.toml", "sub/notes.md"):
            assert (target / rel).read_text() == "id: proj\n"
        for rel in ("code.py", "plain.txt"):
            assert (target / rel).read_text() == body


# --------------------------------------------------------------------------------- Phase 4


class TestPhase4AssetTrees:
    def test_replicated_trees_constant(self):
        assert bootstrap._REPLICATED_ASSET_TREES == ("blueprints", "scaffold")

    async def test_unprescribed_subtrees_arrive(self, fw, git):
        _write(fw / "blueprints" / "never_prescribed_subtree" / "x.txt", "x")
        target = await init_project("proj")
        assert (target / "blueprints" / "never_prescribed_subtree" / "x.txt").read_text() == "x"

    async def test_every_tree_arrives(self, fw, git):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            _write(fw / tree / f"marker_{tree}.txt", tree)
        target = await init_project("proj")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / f"marker_{tree}.txt").read_text() == tree

    async def test_named_paths_arrive(self, fw, git):
        target = await init_project("proj")
        assert (target / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()

    async def test_placeholders_preserved_in_replicated_trees(self, fw, git):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            _write(fw / tree / "doc.md", "{{PROJECT_NAME}}\n")
        target = await init_project("proj")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / "doc.md").read_text() == "{{PROJECT_NAME}}\n"
        # Outside the replicated trees, no placeholder survives in templated files.
        for path in target.rglob("*"):
            rel = path.relative_to(target)
            if rel.parts[0] in bootstrap._REPLICATED_ASSET_TREES or rel.parts[0] == ".git":
                continue
            if path.is_file() and path.suffix in {".yml", ".yaml", ".toml", ".md"}:
                assert "{{PROJECT_NAME}}" not in path.read_text(), rel

    async def test_existing_target_tree_is_overwritten(self, fw, git):
        _write(fw / "scaffold" / "epoch-framework" / "blueprints" / "stale.txt", "stale")
        _write(fw / "blueprints" / "fresh.txt", "fresh")
        target = await init_project("proj")
        assert not (target / "blueprints" / "stale.txt").exists()
        assert (target / "blueprints" / "fresh.txt").read_text() == "fresh"

    async def test_missing_source_tree_logs_and_skips(self, fw, git, caplog):
        shutil.rmtree(fw / "blueprints")
        caplog.set_level(logging.INFO)
        target = await init_project("proj")
        assert not (target / "blueprints").exists()
        lines = [r for r in bootstrap_records(caplog) if r.msg == "Replication source absent, skipping: %s"]
        assert [r.args for r in lines] == [(fw / "blueprints",)]

    async def test_docs_do_not_travel(self, fw, git):
        _write(fw / "docs" / "guide.md", "guide")
        _write(fw / "README.md", "framework readme")
        target = await init_project("proj")
        assert not (target / "docs").exists()
        assert not list(target.rglob("guide.md"))
        assert (target / "README.md").read_text() != "framework readme"

    @pytest.mark.parametrize("persona", ["CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"])
    def test_engine_personas_cite_no_docs(self, persona):
        path = REAL_ROOT / "blueprints" / "personas" / persona
        assert path.is_file(), f"{path} is absent"
        assert re.findall(r"docs/[\w./-]*\.md", path.read_text(encoding="utf-8")) == []


class TestPhase45Retired:
    async def test_target_claude_md_is_template_copy(self, fw, git):
        target = await init_project("proj")
        template_bytes = (fw / "scaffold" / "epoch-framework" / "CLAUDE.md").read_bytes()
        persona = fw / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        assert (target / "CLAUDE.md").read_bytes() == template_bytes
        assert (target / "CLAUDE.md").read_bytes() != persona.read_bytes()
        assert (target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").read_bytes() == persona.read_bytes()
        assert not (target / "CLAUDE_CODING_AGENT.md").exists()

    def test_framework_claude_md_is_general_project_file(self):
        framework = REAL_ROOT / "CLAUDE.md"
        template = TEMPLATE / "CLAUDE.md"
        assert framework.is_file() and template.is_file()
        assert framework.read_bytes() == template.read_bytes()
        assert "You are the **Claude Coding Agent**" not in framework.read_text(encoding="utf-8")


# ------------------------------------------------------------------------- Phase 4.6


def seed_hook_source(root: Path, extra_guard_entry: bool = True) -> dict:
    hook_dir = root / "scaffold" / "epoch-framework" / ".claude"
    hook_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(TEMPLATE / ".claude" / "log_event.py", hook_dir / "log_event.py")
    config = json.loads((TEMPLATE / ".claude" / "settings.json").read_text(encoding="utf-8"))
    if extra_guard_entry:
        config["hooks"]["PreToolUse"].append(
            {
                "matcher": "Glob",
                "hooks": [{"type": "command", "command": "python3 .claude/guard_shell.py"}],
            }
        )
    (hook_dir / "settings.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return config


def commands(config: dict) -> list[tuple[str, str]]:
    return [
        (event, h["command"])
        for event, entries in config["hooks"].items()
        for entry in entries
        for h in entry["hooks"]
    ]


class TestPhase46SatelliteRunFiles:
    async def test_satellite_installs_pruned_hook_and_source_record(self, fw, git, tmp_path, monkeypatch):
        original = seed_hook_source(fw)
        sat = make_framework(tmp_path / "sat", compose=None)
        monkeypatch.chdir(tmp_path)
        target = await init_project("proj", source="sat")

        hook_dir = fw / "scaffold" / "epoch-framework" / ".claude"
        assert (target / ".claude" / "log_event.py").read_bytes() == (hook_dir / "log_event.py").read_bytes()
        assert not (target / ".claude" / "guard_shell.py").exists()
        installed = json.loads((target / ".claude" / "settings.json").read_text())
        expected = [c for c in commands(original) if "guard_shell.py" not in c[1]]
        assert commands(installed) == expected
        assert set(installed["hooks"]) == set(original["hooks"])
        assert all(e["matcher"] != "Glob" for e in installed["hooks"]["PreToolUse"] if "matcher" in e)
        assert (target / ".claude" / "settings.json").read_text() == json.dumps(installed, indent=2) + "\n"
        assert (target / ".ai" / "source_root").read_text() == f"{sat.resolve()}\n"

    async def test_missing_hook_source_logs_once_and_installs_nothing(self, fw, git, tmp_path, caplog):
        sat = make_framework(tmp_path / "sat", compose=None)
        caplog.set_level(logging.INFO)
        target = await init_project("proj", source=str(sat))
        assert not (target / ".claude").exists()
        lines = [r for r in bootstrap_records(caplog) if r.msg == "Event hook source absent, skipping: %s"]
        assert [r.args for r in lines] == [(fw / "scaffold" / "epoch-framework" / ".claude",)]

    async def test_factory_build_has_no_record_and_template_settings(self, fw, git):
        seed_hook_source(fw, extra_guard_entry=False)
        target = await init_project("proj")
        assert not (target / ".ai").exists()
        template_settings = fw / "scaffold" / "epoch-framework" / ".claude" / "settings.json"
        assert (target / ".claude" / "settings.json").read_bytes() == template_settings.read_bytes()


# ------------------------------------------------------------------------------ Phase 6


class TestPhase6GitInit:
    async def test_init_project_never_commits(self, fw, git):
        target = await init_project("proj")
        assert git.argv == [("git", "init")]
        kwargs = git.calls[0][1]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["cwd"] == str(target)

    async def test_git_failure_raises_bootstrap_error_with_exact_message(self, fw, git):
        git.returncode = 128
        git.stderr = b"fatal: boom\n"
        with pytest.raises(BootstrapError) as excinfo:
            await init_project("proj")
        target_dir = fw / "data" / "proj"
        assert str(excinfo.value) == f"git init failed in {target_dir} (exit 128): fatal: boom"

    async def test_init_project_logs_only_the_registered_info_lines(self, fw, git, caplog):
        caplog.set_level(logging.INFO)
        await init_project("proj")
        assert bootstrap_records(caplog) == []

        shutil.rmtree(fw / "data")
        shutil.rmtree(fw / "blueprints")
        shutil.rmtree(fw / "scaffold")
        await init_project("proj")
        records = bootstrap_records(caplog)
        assert records
        assert {r.msg for r in records} <= REGISTERED_LINES
        assert not any("initialized" in r.getMessage() for r in records)


class TestFrameworkRoot:
    def test_env_var_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        fake_exists(monkeypatch, "/app", True)
        assert _framework_root() == tmp_path

    def test_app_used_when_env_unset_and_app_exists(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        fake_exists(monkeypatch, "/app", True)
        assert _framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        fake_exists(monkeypatch, "/app", False)
        assert _framework_root() == tmp_path.resolve()

    def test_empty_env_var_falls_through_to_app(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        fake_exists(monkeypatch, "/app", True)
        assert _framework_root() == Path("/app")

    async def test_return_value_is_not_resolved(self, tmp_path, monkeypatch, git):
        real = make_framework(tmp_path / "real")
        link = tmp_path / "link"
        link.symlink_to(real)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        target = await init_project("proj")
        assert target == link / "data" / "proj"
        assert target != real / "data" / "proj"


# ---------------------------------------------------------------------- satellite source


class TestSatelliteSource:
    async def test_satellite_without_compose_builds(self, fw, git, tmp_path):
        _write(fw / "blueprints" / "framework_only.md", "framework")
        sat = tmp_path / "sat"
        _write(sat / "scaffold" / "epoch-framework" / "README.md", "# {{PROJECT_NAME}}\n")
        _write(sat / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md", "satellite persona\n")
        _write(sat / "scaffold" / "satellite_marker.txt", "sat")

        target = await init_project("proj", source=str(sat))

        assert target == fw / "data" / "proj"
        assert (target / "README.md").read_text() == "# proj\n"
        assert (target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").read_text() == "satellite persona\n"
        assert (target / "scaffold" / "satellite_marker.txt").is_file()
        assert not (target / "blueprints" / "framework_only.md").exists()
        assert not (target / "scaffold" / "epoch-framework" / "docker-compose.yml").exists()

    async def test_satellite_compose_without_delta_raises(self, fw, git, tmp_path):
        sat = tmp_path / "sat"
        _write(
            sat / "scaffold" / "epoch-framework" / "docker-compose.yml",
            'name: "{{PROJECT_NAME}}"\nservices:\n  other:\n    image: x\n',
        )
        with pytest.raises(BlueprintValidationError):
            await init_project("proj", source=str(sat))
        assert not (fw / "data" / "proj").exists()
        assert git.calls == []

    async def test_relative_source_is_recorded_resolved(self, fw, git, tmp_path, monkeypatch):
        _write(tmp_path / "rel_sat" / "scaffold" / "epoch-framework" / "README.md", "x\n")
        monkeypatch.chdir(tmp_path)
        target = await init_project("proj", source="rel_sat")
        assert (target / ".ai" / "source_root").read_text() == f"{(tmp_path / 'rel_sat').resolve()}\n"

    @pytest.mark.parametrize("kind", ["missing", "regular-file"])
    async def test_non_directory_source_raises_and_creates_nothing(self, fw, git, tmp_path, kind):
        source = tmp_path / "not_a_dir"
        if kind == "regular-file":
            source.write_text("file")
        with pytest.raises(BootstrapError) as excinfo:
            await init_project("proj", source=str(source))
        assert str(excinfo.value) == f"Source root is not a directory: {source}"
        assert not (fw / "data" / "proj").exists()
        assert git.calls == []


# ---------------------------------------------------------------- M7: runtime + health

APP_NAME = "tgt"
COMPOSE_NAME = "tgtproj"
COMPOSE_UP_ARGV = ("docker", "compose", "up", "-d", "--build")


class RuntimeProcess:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b""):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


class RuntimeRecorder:
    """Records every subprocess call; ``docker ps`` answers come from ``ps_script``."""

    def __init__(self):
        self.calls: list[tuple[tuple, dict]] = []
        self.up = RuntimeProcess()
        self.ps_script: list[RuntimeProcess] = [RuntimeProcess(0, b"Up 3 seconds\n")]

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args[:3] == ("docker", "compose", "up"):
            return self.up
        index = len(self.ps_calls) - 1
        return self.ps_script[min(index, len(self.ps_script) - 1)]

    @property
    def compose_calls(self):
        return [c for c in self.calls if c[0][:2] == ("docker", "compose")]

    @property
    def ps_calls(self):
        return [c for c in self.calls if c[0][:2] == ("docker", "ps")]


@pytest.fixture
def runtime(monkeypatch) -> RuntimeRecorder:
    recorder = RuntimeRecorder()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", recorder)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    fake_exists(monkeypatch, "/.dockerenv", False)
    return recorder


def make_target(tmp_path: Path, env_text: str | None = "", compose: str | None = None) -> Path:
    """A target under tmp_path. ``env_text=None`` writes no ``.env``; ``""`` means a valid one."""
    target = tmp_path / "data" / APP_NAME
    _write(
        target / "docker-compose.yml",
        compose or f"name: {COMPOSE_NAME}\nservices:\n  delta: {{}}\n",
    )
    if env_text == "":
        env_text = f"HOST_PROJECT_ROOT={target.resolve()}\n"
    if env_text is not None:
        _write(target / ".env", env_text)
    return target


def fake_app_resolve(monkeypatch, target: Path) -> str:
    """Make ``target`` report ``/app/data/<name>``; remap its file access back to ``target``."""
    real_resolve = Path.resolve
    real_open = Path.open
    real_is_file = Path.is_file
    fake = f"/app/data/{APP_NAME}"
    real_target = str(target.resolve())

    def remap(path: Path) -> Path:
        text = str(path)
        if text == fake or text.startswith(fake + "/"):
            return Path(real_target + text[len(fake) :])
        return path

    def resolve(self, *args, **kwargs):
        if str(self) in (real_target, str(target)):
            return Path(fake)
        if str(self) == fake:
            return self
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: real_open(remap(self), *a, **k))
    monkeypatch.setattr(Path, "is_file", lambda self: real_is_file(remap(self)))
    return fake


class TestContextAwareCwd:
    async def test_in_container_uses_resolved_path(self, tmp_path, runtime, monkeypatch):
        fake_exists(monkeypatch, "/.dockerenv", True)
        target = make_target(tmp_path)
        await start_target_runtime(target)
        assert runtime.compose_calls[0][1]["cwd"] == str(target.resolve())

    async def test_host_side_uses_translated_path(self, tmp_path, runtime, monkeypatch):
        target = make_target(tmp_path, env_text=f"HOST_PROJECT_ROOT=/host/root/data/{APP_NAME}\n")
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        fake_app_resolve(monkeypatch, target)
        await start_target_runtime(target)
        assert runtime.compose_calls[0][1]["cwd"] == f"/host/root/data/{APP_NAME}"

    async def test_relative_path_is_resolved_on_entry(self, tmp_path, runtime, monkeypatch):
        target = make_target(tmp_path)
        monkeypatch.chdir(tmp_path)
        await start_target_runtime(Path("data") / APP_NAME)
        assert runtime.compose_calls[0][1]["cwd"] == str(target.resolve())


class TestChildEnvironment:
    async def test_decoy_host_root_replaced_by_target_root(self, tmp_path, runtime, monkeypatch):
        target = make_target(tmp_path)
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/framework")
        await start_target_runtime(target)
        env = runtime.compose_calls[0][1]["env"]
        assert env["HOST_PROJECT_ROOT"] == str(target.resolve())
        assert env["HOST_PROJECT_ROOT"] != "/decoy/framework"

    async def test_in_container_app_path_env_carries_host_root(self, tmp_path, runtime, monkeypatch):
        fake_exists(monkeypatch, "/.dockerenv", True)
        target = make_target(tmp_path, env_text=f"HOST_PROJECT_ROOT=/host/root/data/{APP_NAME}\n")
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        fake = fake_app_resolve(monkeypatch, target)
        await start_target_runtime(target)
        kwargs = runtime.compose_calls[0][1]
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == f"/host/root/data/{APP_NAME}"
        assert kwargs["cwd"] == fake

    async def test_unrelated_env_var_survives(self, tmp_path, runtime, monkeypatch):
        target = make_target(tmp_path)
        monkeypatch.setenv("M7_UNRELATED_VAR", "kept")
        await start_target_runtime(target)
        assert runtime.compose_calls[0][1]["env"]["M7_UNRELATED_VAR"] == "kept"

    async def test_files_byte_identical_after_call(self, tmp_path, runtime):
        target = make_target(tmp_path)
        names = ("docker-compose.yml", ".env")
        before = [(target / n).read_bytes() for n in names]
        await start_target_runtime(target)
        assert [(target / n).read_bytes() for n in names] == before

    async def test_compose_argv_contains_no_host_root(self, tmp_path, runtime):
        # Concerns argv ONLY: the root travels in env=, so do not "fix" this by dropping env=.
        target = make_target(tmp_path)
        await start_target_runtime(target)
        assert runtime.compose_calls[0][0] == COMPOSE_UP_ARGV

    async def test_compose_subprocess_kwargs(self, tmp_path, runtime):
        target = make_target(tmp_path)
        await start_target_runtime(target)
        kwargs = runtime.compose_calls[0][1]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert isinstance(kwargs["cwd"], str)


class TestEnvMountGuard:
    async def test_missing_env_raises_before_compose(self, tmp_path, runtime):
        target = make_target(tmp_path, env_text=None)
        with pytest.raises(BootstrapError) as excinfo:
            await start_target_runtime(target)
        assert str(excinfo.value).startswith("Target .env file is missing")
        assert ".env.example" in str(excinfo.value)
        assert runtime.calls == []

    async def test_directory_env_raises_before_compose(self, tmp_path, runtime):
        target = make_target(tmp_path, env_text=None)
        (target / ".env").mkdir()
        with pytest.raises(BootstrapError) as excinfo:
            await start_target_runtime(target)
        assert str(excinfo.value).startswith("Target .env file is missing")
        assert runtime.calls == []

    @pytest.mark.parametrize(
        "content",
        [
            "",
            "OTHER=1\n",
            "HOST_PROJECT_ROOT=\n",
            'HOST_PROJECT_ROOT=""\n',
            "# HOST_PROJECT_ROOT=/somewhere\n",
        ],
    )
    async def test_unset_host_root_raises_before_compose(self, tmp_path, runtime, content):
        target = make_target(tmp_path)
        (target / ".env").write_text(content, encoding="utf-8")
        with pytest.raises(BootstrapError) as excinfo:
            await start_target_runtime(target)
        assert str(excinfo.value).startswith("Target .env file does not set HOST_PROJECT_ROOT")
        assert runtime.calls == []

    async def test_later_empty_declaration_wins(self, tmp_path, runtime):
        target = make_target(tmp_path)
        (target / ".env").write_text(
            f"HOST_PROJECT_ROOT={target.resolve()}\nHOST_PROJECT_ROOT=\n", encoding="utf-8"
        )
        with pytest.raises(BootstrapError) as excinfo:
            await start_target_runtime(target)
        assert str(excinfo.value).startswith("Target .env file does not set HOST_PROJECT_ROOT")
        assert runtime.calls == []

    async def test_wrong_basename_raises_before_compose(self, tmp_path, runtime):
        target = make_target(tmp_path)
        wrong = target.resolve().parent / "other"
        (target / ".env").write_text(f"HOST_PROJECT_ROOT={wrong}\n", encoding="utf-8")
        with pytest.raises(BootstrapError) as excinfo:
            await start_target_runtime(target)
        assert str(excinfo.value).startswith(f"Target .env sets HOST_PROJECT_ROOT to {wrong}")
        assert runtime.calls == []

    async def test_right_basename_wrong_prefix_raises_before_compose(self, tmp_path, runtime):
        target = make_target(tmp_path, env_text=f"HOST_PROJECT_ROOT=/wrong/prefix/{APP_NAME}\n")
        with pytest.raises(BootstrapError) as excinfo:
            await start_target_runtime(target)
        message = str(excinfo.value)
        assert message.startswith(f"Target .env sets HOST_PROJECT_ROOT to /wrong/prefix/{APP_NAME}")
        assert f"exactly: {target.resolve()}." in message
        assert runtime.calls == []

    async def test_quoted_value_is_accepted(self, tmp_path, runtime):
        target = make_target(tmp_path)
        (target / ".env").write_text(f'HOST_PROJECT_ROOT="{target.resolve()}"\n', encoding="utf-8")
        await start_target_runtime(target)
        assert len(runtime.compose_calls) == 1

    def test_parse_env_file_rules(self, tmp_path):
        path = _write(
            tmp_path / ".env",
            "\n# c\nnoequals\n A = 'x' \nB=\"y\"\nC='z\nD=\"'q'\"\nE=a=b\nA=\nF=\"\"v\"\"\n",
        )
        assert _parse_env_file(path) == {
            "A": "",
            "B": "y",
            "C": "'z",
            "D": "'q'",
            "E": "a=b",
            "F": '"v"',
        }


class TestTranslateToHostPath:
    def test_trailing_slash_handling(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert _translate_to_host_path(Path("/app/data/p")) == Path("/host/root/data/p")
        assert _translate_to_host_path(Path("/application/p")) == Path("/application/p")

    @pytest.mark.parametrize("value", [None, ""])
    def test_unset_or_empty_host_project_root_raises(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("HOST_PROJECT_ROOT", value)
        with pytest.raises(BootstrapError) as excinfo:
            _translate_to_host_path(Path("/app/data/p"))
        assert str(excinfo.value) == (
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )


class TestReadProjectName:
    def test_returns_name(self, tmp_path):
        path = _write(tmp_path / "docker-compose.yml", "name: abc\n")
        assert _read_project_name(path) == "abc"

    def test_missing_compose_file_raises_filenotfound(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            _read_project_name(tmp_path / "docker-compose.yml")

    def test_blank_or_whitespace_name_raises(self, tmp_path):
        path = _write(tmp_path / "docker-compose.yml", 'name: "   "\n')
        with pytest.raises(BootstrapError) as excinfo:
            _read_project_name(path)
        assert str(excinfo.value).endswith("got: '   '")

    def test_non_dict_compose_raises(self, tmp_path):
        path = _write(tmp_path / "docker-compose.yml", "")
        with pytest.raises(BootstrapError) as excinfo:
            _read_project_name(path)
        assert str(excinfo.value).endswith("got: None")

    async def test_missing_name_fails_before_any_subprocess(self, tmp_path, runtime):
        target = make_target(tmp_path, compose="services: {}\n")
        with pytest.raises(BootstrapError):
            await start_target_runtime(target)
        assert runtime.calls == []

    async def test_missing_compose_file_surfaces_filenotfound(self, tmp_path, runtime):
        target = make_target(tmp_path)
        (target / "docker-compose.yml").unlink()
        with pytest.raises(FileNotFoundError):
            await start_target_runtime(target)
        assert runtime.calls == []


class TestHealthCheck:
    async def test_immediate_up_logs_and_returns(self, tmp_path, runtime, caplog):
        caplog.set_level(logging.INFO)
        await start_target_runtime(make_target(tmp_path))
        records = bootstrap_records(caplog)
        assert [r.msg for r in records] == ["Target container %s-delta is up."]
        assert records[0].getMessage() == f"Target container {COMPOSE_NAME}-delta is up."
        assert len(runtime.ps_calls) == 1
        asyncio.sleep.assert_not_called()

    async def test_poll_arguments(self, tmp_path, runtime):
        await start_target_runtime(make_target(tmp_path))
        args, kwargs = runtime.ps_calls[0]
        assert list(args) == [
            "docker",
            "ps",
            "--filter",
            f"name={COMPOSE_NAME}-delta",
            "--format",
            "{{.Status}}",
        ]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert "shell" not in kwargs

    async def test_success_decided_on_stdout_alone(self, tmp_path, runtime):
        runtime.ps_script = [RuntimeProcess(1, b"Up 2 minutes\n", b"daemon grumbles")]
        await start_target_runtime(make_target(tmp_path))
        assert len(runtime.ps_calls) == 1

    async def test_poll_retries_until_up(self, tmp_path, runtime):
        runtime.ps_script = [
            RuntimeProcess(0, b""),
            RuntimeProcess(0, b"Exited (1)\n"),
            RuntimeProcess(0, b"Up 1s"),
        ]
        await start_target_runtime(make_target(tmp_path))
        assert len(runtime.ps_calls) == 3
        assert asyncio.sleep.await_args_list == [call(2)] * 2

    async def test_thirty_attempts_before_timeout(self, tmp_path, runtime):
        runtime.ps_script = [RuntimeProcess(0, b"")]
        with pytest.raises(TimeoutError) as excinfo:
            await start_target_runtime(make_target(tmp_path))
        assert str(excinfo.value) == (
            f"Container {COMPOSE_NAME}-delta did not report an 'Up' status after 30 attempts."
        )
        mock_sleep = asyncio.sleep
        assert mock_sleep.call_count == 30
        assert mock_sleep.await_args_list == [call(2)] * 30
        assert len(runtime.ps_calls) == 30

    async def test_compose_failure_raises_with_decoded_stderr(self, tmp_path, runtime):
        runtime.up = RuntimeProcess(17, b"", b"  boom \xff failure\n")
        with pytest.raises(BootstrapError) as excinfo:
            await start_target_runtime(make_target(tmp_path))
        assert str(excinfo.value) == "`docker compose up` failed (exit 17): boom � failure"
        assert runtime.ps_calls == []


class TestRuntimeModuleShape:
    def test_probe_is_single_sourced_at_module_scope(self):
        tree = ast.parse(Path(bootstrap.__file__).read_text(encoding="utf-8"))
        defs = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_is_running_in_container"
        ]
        assert len(defs) == 1
        assert defs[0] in tree.body
