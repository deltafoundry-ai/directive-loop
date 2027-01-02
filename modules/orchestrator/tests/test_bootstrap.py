"""Tests for the scaffold template and ``app.orchestrator.bootstrap``."""

import ast
import asyncio
import configparser
import json
import logging
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import types
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, call

import pytest
import yaml

import app.orchestrator.bootstrap as bootstrap

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REPO_ROOT / "scaffold" / "epoch-framework"
BOOTSTRAP_SOURCE = (
    REPO_ROOT / "modules" / "orchestrator" / "src" / "app" / "orchestrator" / "bootstrap.py"
)
LOGGER_NAME = "app.orchestrator.bootstrap"
PERSONA = "CLAUDE_CODING_AGENT.md"
HOOK_NAMES = ("settings.json", "log_event.py", "fence.py")
SOCKET_MOUNT = "/var/run/docker.sock:/var/run/docker.sock"

VALID_COMPOSE = 'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:\n    image: x\n'
FRAMEWORK_SETTINGS = {
    "hooks": {
        "PreToolUse": [
            {
                "matcher": "Bash",
                "hooks": [
                    {"type": "command", "command": "python3 log_event.py"},
                    {"type": "command", "command": "python3 guard_shell.py"},
                ],
            }
        ]
    }
}

REQUIRED_TEMPLATE_FILES = (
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


def write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def bootstrap_records(caplog) -> list[logging.LogRecord]:
    """Return the INFO-and-above records of the module and of the root logger."""
    return [
        record
        for record in caplog.records
        if record.name in (LOGGER_NAME, "root") and record.levelno >= logging.INFO
    ]


@pytest.fixture
def framework_root(tmp_path, monkeypatch) -> Path:
    """A temporary framework root that ``init_project`` resolves to."""
    root = tmp_path / "framework"
    template = root / "scaffold" / "epoch-framework"
    write(template / "docker-compose.yml", VALID_COMPOSE)
    write(template / "README.md", "# {{PROJECT_NAME}}\n")
    write(template / "CLAUDE.md", "template general file\n")
    write(template / ".claude" / "settings.json", json.dumps(FRAMEWORK_SETTINGS))
    for hook in ("log_event.py", "fence.py", "guard_shell.py"):
        write(template / ".claude" / hook, f"# factory {hook}\n")
    write(root / "blueprints" / "personas" / PERSONA, "framework persona\n")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture
def template_dir(framework_root) -> Path:
    return framework_root / "scaffold" / "epoch-framework"


class GitRecorder:
    """Stands in for the subprocess calls and records each of them."""

    def __init__(self):
        self.calls: list[tuple[tuple, dict]] = []
        self.returncode = 0
        self.stderr = b""

    @property
    def argv(self) -> list[tuple]:
        return [args for args, _ in self.calls]

    async def exec(self, *args, **kwargs):
        self.calls.append((args, kwargs))

        async def communicate():
            return b"", self.stderr

        return types.SimpleNamespace(
            returncode=self.returncode, communicate=communicate
        )

    def other(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError(f"unexpected subprocess call: {args}")


@pytest.fixture
def git(monkeypatch) -> GitRecorder:
    recorder = GitRecorder()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", recorder.exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", recorder.other)
    monkeypatch.setattr(subprocess, "Popen", recorder.other)
    return recorder


# ---------------------------------------------------------------------------
# Scaffold template verification
# ---------------------------------------------------------------------------


def compose_text() -> str:
    return (TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8")


def compose_config() -> dict:
    return yaml.safe_load(compose_text())


def delta_service() -> dict:
    return compose_config()["services"]["delta"]


def host_mount(relative: str, suffix: str = "") -> str:
    return f"${{HOST_PROJECT_ROOT}}/{relative}:/app/{relative}{suffix}"


def dockerfile_instructions(lines: list[str]) -> list[str]:
    """Join continuation lines and drop comments and blanks."""
    instructions, pending = [], ""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            continue
        instructions.append(pending + stripped)
        pending = ""
    return instructions


def forbidden_copies(lines: list[str]) -> list[str]:
    """Return each COPY or ADD naming ``blueprints`` or ``data`` as a source."""
    hits = []
    for instruction in dockerfile_instructions(lines):
        keyword, _, rest = instruction.partition(" ")
        if keyword.upper() not in ("COPY", "ADD"):
            continue
        words = rest.split()
        while words and words[0].startswith("--"):
            words.pop(0)
        if words and words[0].startswith("["):
            words = json.loads(" ".join(words))
        for source in words[:-1]:
            parts = PurePosixPath(posixpath.normpath(source).lstrip("/")).parts
            if parts and parts[0] in ("blueprints", "data"):
                hits.append(instruction)
                break
    return hits


def gitignore_entries() -> list[str]:
    lines = (TEMPLATE / ".gitignore").read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line and not line.startswith("#")]


@pytest.mark.parametrize("relative", REQUIRED_TEMPLATE_FILES)
def test_required_template_file_exists(relative):
    assert (TEMPLATE / relative).is_file()


def test_required_template_inventory_has_25_rows():
    assert len(set(REQUIRED_TEMPLATE_FILES)) == 25


def test_b01_project_name_only_in_name_field_service_is_delta():
    text = compose_text()
    holding = [line for line in text.splitlines() if "{{PROJECT_NAME}}" in line]
    assert text.count("{{PROJECT_NAME}}") == 1
    assert holding[0].startswith("name:")
    assert list(compose_config()["services"]) == ["delta"]


def test_b02_host_mounts_use_host_project_root():
    sources = [
        volume.split(":")[0]
        for volume in delta_service()["volumes"]
        if volume != SOCKET_MOUNT
    ]
    assert sources
    assert all(source.startswith("${HOST_PROJECT_ROOT}/") for source in sources)
    assert "{{PROJECT_ROOT}}" not in compose_text()


def test_b03_no_container_name():
    for service in compose_config()["services"].values():
        assert "container_name" not in service


def test_b04_all_seven_project_mounts():
    volumes = delta_service()["volumes"]
    expected = [
        host_mount("modules"),
        host_mount("pytest.ini"),
        host_mount("CLAUDE.md", ":ro"),
        host_mount(".ai"),
        host_mount("blueprints"),
        host_mount("scaffold"),
        host_mount("data"),
    ]
    assert set(expected) <= set(volumes)
    assert not [volume for volume in volumes if volume.startswith("./")]


def test_b05_env_file():
    assert ".env" in delta_service()["env_file"]


def test_b06_ai_mount():
    volumes = delta_service()["volumes"]
    assert "${HOST_PROJECT_ROOT}/.ai:/app/.ai" in volumes
    assert "./.ai:/app/.ai" not in volumes


def test_b07_blueprints_scaffold_and_data_mounts():
    volumes = delta_service()["volumes"]
    assert "${HOST_PROJECT_ROOT}/blueprints:/app/blueprints" in volumes
    assert "${HOST_PROJECT_ROOT}/scaffold:/app/scaffold" in volumes
    assert "${HOST_PROJECT_ROOT}/data:/app/data" in volumes


def test_b08_modules_pytest_ini_and_claude_md_mounts():
    volumes = delta_service()["volumes"]
    assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in volumes
    assert "${HOST_PROJECT_ROOT}/pytest.ini:/app/pytest.ini" in volumes
    assert "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro" in volumes


def test_b09_dockerfile_copies_no_blueprints_or_data():
    lines = (TEMPLATE / "Dockerfile").read_text(encoding="utf-8").splitlines()
    assert forbidden_copies(lines) == []


@pytest.mark.parametrize(
    "decoy",
    [
        "COPY --chown=x blueprints/ /app/blueprints",
        "ADD blueprints/ /app/blueprints",
        "COPY ./data/ /app/data",
    ],
)
def test_b09_copy_check_reports_exactly_the_decoy(decoy):
    lines = (TEMPLATE / "Dockerfile").read_text(encoding="utf-8").splitlines()
    assert forbidden_copies([*lines, decoy]) == [decoy]


def test_b10_workdir_is_app_at_each_modules_copy():
    workdir, at_copies = "/", []
    lines = (TEMPLATE / "Dockerfile").read_text(encoding="utf-8").splitlines()
    for line in lines:
        if line.startswith("WORKDIR "):
            workdir = posixpath.join(workdir, line.split()[1])
        elif line.startswith("COPY modules/"):
            at_copies.append(workdir)
    assert at_copies == ["/app", "/app", "/app"]


def test_b11_delta_network_bridge():
    assert compose_config()["networks"]["delta_network"]["driver"] == "bridge"
    assert "delta_network" in delta_service()["networks"]


def test_b12_docker_socket_mount():
    assert SOCKET_MOUNT in delta_service()["volumes"]


def test_b13_environment_entries():
    environment = delta_service()["environment"]
    if isinstance(environment, list):
        environment = dict(entry.split("=", 1) for entry in environment)
    assert environment["PYTHONPATH"] == (
        "/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator"
    )
    assert environment["DELTA_BLUEPRINTS_DIR"] == "/app/blueprints"
    assert str(environment["PYTHONUNBUFFERED"]) == "1"


def test_b14_command():
    assert delta_service()["command"] == "tail -f /dev/null"


def test_b15_pytest_ini_settings():
    parser = configparser.ConfigParser()
    parser.read_string((TEMPLATE / "pytest.ini").read_text(encoding="utf-8"))
    assert parser["pytest"]["asyncio_mode"] == "auto"
    assert parser["pytest"]["asyncio_default_fixture_loop_scope"] == "function"
    assert parser["pytest"]["filterwarnings"] == "error"


@pytest.mark.parametrize(
    "relative",
    [
        "pyproject.toml",
        "modules/core/pyproject.toml",
        "modules/orchestrator/pyproject.toml",
    ],
)
def test_b15_pytest_asyncio_floor(relative):
    config = tomllib.loads((TEMPLATE / relative).read_text(encoding="utf-8"))
    spec = config["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
    major, minor = re.search(r"(\d+)(?:\.(\d+))?", spec).groups()
    assert (int(major), int(minor or 0)) >= (0, 24)


@pytest.mark.parametrize("module", ["core", "orchestrator"])
def test_b17_module_pyproject_packages(module):
    path = TEMPLATE / "modules" / module / "pyproject.toml"
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    assert {"include": "app", "from": "src"} in config["tool"]["poetry"]["packages"]


def test_b18_claude_directory_and_hook_registration():
    for name in ("settings.json", "log_event.py", "guard_shell.py", "fence.py"):
        assert (TEMPLATE / ".claude" / name).is_file()

    settings = json.loads(
        (TEMPLATE / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    tools_by_script: dict[str, set[str]] = {"guard_shell.py": set(), "fence.py": set()}
    for entry in settings["hooks"]["PreToolUse"]:
        for hook in entry["hooks"]:
            for script, tools in tools_by_script.items():
                if script in hook["command"]:
                    tools.update(entry["matcher"].split("|"))
    assert "Bash" in tools_by_script["guard_shell.py"]
    assert {
        "Bash",
        "Read",
        "Write",
        "Edit",
        "MultiEdit",
        "NotebookEdit",
        "Glob",
        "Grep",
    } <= tools_by_script["fence.py"]


def test_b19_init_true():
    assert delta_service()["init"] is True


@pytest.mark.parametrize("module", ["core", "orchestrator"])
def test_template_module_lock_equals_framework_lock(module):
    relative = Path("modules") / module / "poetry.lock"
    assert (TEMPLATE / relative).read_bytes() == (REPO_ROOT / relative).read_bytes()


def test_template_gitignore_keeps_locks():
    assert not [line for line in gitignore_entries() if "poetry.lock" in line]


def test_template_gitignore_ignores_env():
    assert ".env" in gitignore_entries()


def test_template_root_pyproject_is_pep621():
    config = tomllib.loads((TEMPLATE / "pyproject.toml").read_text(encoding="utf-8"))
    assert isinstance(config["project"], dict)
    assert "packages" in config["tool"]["poetry"]


# ---------------------------------------------------------------------------
# Namespace packages and root pytest configuration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "relative",
    [
        "modules/core/src/app/__init__.py",
        "modules/orchestrator/src/app/__init__.py",
        "scaffold/epoch-framework/modules/core/src/app/__init__.py",
        "scaffold/epoch-framework/modules/orchestrator/src/app/__init__.py",
    ],
)
def test_namespace_init_extends_path(relative):
    expected = ast.parse(
        "from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)"
    ).body
    source = (REPO_ROOT / relative).read_text(encoding="utf-8")
    body = [ast.dump(node) for node in ast.parse(source).body]
    for node in expected:
        assert ast.dump(node) in body


def test_root_pytest_ini_pythonpath():
    lines = (REPO_ROOT / "pytest.ini").read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("pythonpath")] == [
        "pythonpath = modules/core/src modules/orchestrator/src modules/orchestrator"
    ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def patch_exists(monkeypatch, path: str, value: bool) -> None:
    """Make ``Path.exists`` answer ``value`` for ``path`` only."""
    real_exists = Path.exists

    def exists(self, **kwargs):
        if str(self) == path:
            return value
        return real_exists(self, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)


class TestFrameworkRoot:
    def test_env_var_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == tmp_path

    def test_app_used_when_env_unset_and_app_exists(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        patch_exists(monkeypatch, "/app", False)
        assert bootstrap._framework_root() == tmp_path

    def test_empty_env_var_falls_through(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == Path("/app")

    async def test_init_project_uses_framework_root_only(
        self, framework_root, monkeypatch
    ):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(bootstrap, "_framework_root", lambda: framework_root)

        result = await bootstrap.init_project("proj")

        assert result == framework_root / "data" / "proj"
        assert result.is_dir()


@pytest.mark.parametrize("present", [True, False])
def test_is_running_in_container_probes_dockerenv(monkeypatch, present):
    monkeypatch.setenv("DOCKER_HOST", "tcp://decoy")
    monkeypatch.setenv("RUNNING_IN_DOCKER", "0" if present else "1")
    patch_exists(monkeypatch, "/.dockerenv", present)
    assert bootstrap._is_running_in_container() is present


async def test_return_value_is_not_resolved(framework_root, tmp_path, monkeypatch):
    link = tmp_path / "link"
    link.symlink_to(framework_root, target_is_directory=True)
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))

    result = await bootstrap.init_project("proj")

    assert result == link / "data" / "proj"


# ---------------------------------------------------------------------------
# Phase 1
# ---------------------------------------------------------------------------


class TestValidation:
    async def test_validation_does_not_parse_yaml(self, framework_root, monkeypatch):
        class ExplodingYaml(types.ModuleType):
            def __getattr__(self, attribute):
                raise AssertionError(f"yaml.{attribute} was used")

        monkeypatch.setitem(sys.modules, "yaml", ExplodingYaml("yaml"))

        result = await bootstrap.init_project("proj")

        assert result == framework_root / "data" / "proj"

    @pytest.mark.parametrize(
        "compose",
        [
            VALID_COMPOSE,
            VALID_COMPOSE.replace("services:\n", "services:  # comment\n"),
            VALID_COMPOSE.replace("services:\n", "services:\n# comment\n\n"),
        ],
        ids=["plain", "trailing-comment", "column-0-comment"],
    )
    async def test_accepted_compose(self, framework_root, template_dir, git, compose):
        write(template_dir / "docker-compose.yml", compose)

        result = await bootstrap.init_project("proj")

        assert result.is_dir()

    async def test_accepts_services_with_trailing_comment(
        self, framework_root, template_dir, git
    ):
        write(
            template_dir / "docker-compose.yml",
            'name: "{{PROJECT_NAME}}"\nservices:  # comment\n  delta:\n    image: x\n',
        )

        result = await bootstrap.init_project("proj")

        assert result == framework_root / "data" / "proj"

    @pytest.mark.parametrize(
        "compose",
        [
            'name: "{{PROJECT_NAME}}"\n\n  services:\n  delta:\n    image: x\n',
            VALID_COMPOSE.replace("  delta:\n", "  delta-db:\n"),
            'name: "{{PROJECT_NAME}}"\nservices:\n  db:\n    image: x\n'
            "networks:\n  delta:\n    driver: bridge\n",
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:  # c\n    image: x\n',
            VALID_COMPOSE.replace("image: x", 'image: "{{PROJECT_NAME}}"'),
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  web:\n    image: x\n',
        ],
        ids=[
            "indented-services",
            "delta-db",
            "delta-under-networks",
            "delta-with-comment",
            "placeholder-outside-name",
            "no-delta",
        ],
    )
    async def test_rejected_compose_creates_nothing(
        self, framework_root, template_dir, git, compose
    ):
        write(template_dir / "docker-compose.yml", compose)

        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")

        assert not (framework_root / "data").exists()
        assert git.calls == []

    async def test_missing_compose_without_source_is_rejected(
        self, framework_root, template_dir, git
    ):
        (template_dir / "docker-compose.yml").unlink()

        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")

        assert not (framework_root / "data").exists()
        assert git.calls == []

    async def test_shipped_template_bootstraps(self, framework_root, template_dir):
        shutil.rmtree(template_dir)
        shutil.copytree(TEMPLATE, template_dir)

        result = await bootstrap.init_project("proj")

        compose = (result / "docker-compose.yml").read_text(encoding="utf-8")
        assert 'name: "proj"' in compose
        assert "{{PROJECT_NAME}}" not in compose
        assert (result / ".git").is_dir()
        for script in ("__init__.py", "__main__.py"):
            assert (result / "modules" / "orchestrator" / "scripts" / script).is_file()


# ---------------------------------------------------------------------------
# Phase 2
# ---------------------------------------------------------------------------


class TestNoModuleLevelYaml:
    @staticmethod
    def top_level_imports(source: str) -> set[str]:
        """Return the root package of each top-level import statement."""
        names = set()
        for node in ast.parse(source).body:
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        return names

    def test_no_module_level_yaml_import(self):
        source = BOOTSTRAP_SOURCE.read_text(encoding="utf-8")
        assert "yaml" not in self.top_level_imports(source)

    def test_module_level_imports_are_standard_library(self):
        source = BOOTSTRAP_SOURCE.read_text(encoding="utf-8")
        assert self.top_level_imports(source) <= sys.stdlib_module_names

    def test_check_sees_top_level_imports_only(self):
        assert "yaml" in self.top_level_imports("import yaml\n")
        assert "yaml" in self.top_level_imports("from yaml import safe_load\n")
        assert "yaml" not in self.top_level_imports("def f():\n    import yaml\n")

    async def test_copytree_oserror_propagates_unwrapped(
        self, framework_root, monkeypatch
    ):
        failure = OSError("disk full")

        def fail(*args, **kwargs):
            raise failure

        monkeypatch.setattr(shutil, "copytree", fail)

        with pytest.raises(OSError) as caught:
            await bootstrap.init_project("proj")

        assert caught.value is failure


class TestPhase2:
    async def test_existing_directory_with_template(self, framework_root, git):
        (framework_root / "data" / "proj").mkdir(parents=True)

        with pytest.raises(bootstrap.BootstrapError) as caught:
            await bootstrap.init_project("proj")

        assert str(caught.value) == (
            f"Project directory already exists: {framework_root / 'data' / 'proj'}"
        )
        assert git.calls == []

    async def test_existing_directory_without_template(
        self, framework_root, template_dir, git
    ):
        shutil.rmtree(template_dir)
        (framework_root / "data" / "proj").mkdir(parents=True)

        with pytest.raises(bootstrap.BootstrapError):
            await bootstrap.init_project("proj")

        assert git.calls == []

    async def test_absent_template_creates_bare_project(
        self, framework_root, template_dir, caplog
    ):
        caplog.set_level(logging.INFO)
        shutil.rmtree(template_dir)

        result = await bootstrap.init_project("proj")

        assert result == framework_root / "data" / "proj"
        assert result.is_dir()
        assert [record.getMessage() for record in bootstrap_records(caplog)] == [
            f"Template subdirectory absent, creating bare project: {template_dir}"
        ]


# ---------------------------------------------------------------------------
# Phase 3
# ---------------------------------------------------------------------------


class TestPhase3:
    async def test_no_host_path_substitution(
        self, framework_root, template_dir, monkeypatch
    ):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")
        write(
            template_dir / "docker-compose.yml",
            VALID_COMPOSE + "    volumes:\n"
            "      - ${HOST_PROJECT_ROOT}/modules:/app/modules\n",
        )

        result = await bootstrap.init_project("proj")

        compose = (result / "docker-compose.yml").read_text(encoding="utf-8")
        assert "/decoy/host/root" not in compose
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in compose

    def test_legacy_project_root_placeholder_is_gone(self):
        assert "{{PROJECT_ROOT}}" not in BOOTSTRAP_SOURCE.read_text(encoding="utf-8")

    async def test_suffix_set_is_templated_recursively(
        self, framework_root, template_dir
    ):
        templated = ["extra.yml", "a/b/deep.yaml", "c/config.toml", "d/notes.md"]
        untouched = ["e/code.py", "f/notes.txt"]
        for relative in templated + untouched:
            write(template_dir / relative, "{{PROJECT_NAME}}\n")

        result = await bootstrap.init_project("proj")

        for relative in templated:
            assert (result / relative).read_bytes() == b"proj\n", relative
        for relative in untouched:
            assert (result / relative).read_bytes() == b"{{PROJECT_NAME}}\n", relative

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            (b"\xff {{PROJECT_NAME}}\r\n", b"\xff proj\r\n"),
            (b"{{PROJECT_NAME}} and {{PROJECT_NAME}}\n", b"proj and proj\n"),
        ],
    )
    async def test_bytes_are_replaced(
        self, framework_root, template_dir, content, expected
    ):
        write(template_dir / "notes.md", content)

        result = await bootstrap.init_project("proj")

        assert (result / "notes.md").read_bytes() == expected


# ---------------------------------------------------------------------------
# Phase 4
# ---------------------------------------------------------------------------


class TestPhase4AssetTrees:
    async def test_unprescribed_subtrees_arrive(self, framework_root):
        write(framework_root / "blueprints" / "zz_unprescribed" / "a.txt", "seeded")

        result = await bootstrap.init_project("proj")

        arrived = result / "blueprints" / "zz_unprescribed" / "a.txt"
        assert arrived.read_text(encoding="utf-8") == "seeded"

    async def test_every_tree_arrives(self, framework_root):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            write(framework_root / tree / "entry.txt", tree)

        result = await bootstrap.init_project("proj")

        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (result / tree / "entry.txt").read_text(encoding="utf-8") == tree

    async def test_named_paths_arrive(self, framework_root):
        result = await bootstrap.init_project("proj")

        assert (result / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()

    async def test_placeholders_preserved_in_replicated_trees(self, framework_root):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            write(framework_root / tree / "kept.md", "{{PROJECT_NAME}}\n")

        result = await bootstrap.init_project("proj")

        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (result / tree / "kept.md").read_bytes() == b"{{PROJECT_NAME}}\n"
        compose = result / "scaffold" / "epoch-framework" / "docker-compose.yml"
        assert compose.read_text(encoding="utf-8") == VALID_COMPOSE
        for path in result.rglob("*"):
            if path.relative_to(result).parts[0] in bootstrap._REPLICATED_ASSET_TREES:
                continue
            if path.suffix in (".yml", ".yaml", ".toml", ".md"):
                assert b"{{PROJECT_NAME}}" not in path.read_bytes(), path

    async def test_existing_destination_tree_is_replaced(
        self, framework_root, template_dir
    ):
        write(template_dir / "blueprints" / "stale.txt", "stale")

        result = await bootstrap.init_project("proj")

        assert not (result / "blueprints" / "stale.txt").exists()
        persona = result / "blueprints" / "personas" / PERSONA
        assert persona.read_text(encoding="utf-8") == "framework persona\n"

    async def test_absent_tree_is_skipped(self, framework_root, caplog):
        caplog.set_level(logging.INFO)
        shutil.rmtree(framework_root / "blueprints")

        result = await bootstrap.init_project("proj")

        assert not (result / "blueprints").exists()
        assert (result / "scaffold").is_dir()
        assert [record.getMessage() for record in bootstrap_records(caplog)] == [
            f"Replication source absent, skipping: {framework_root / 'blueprints'}"
        ]

    def test_engine_personas_cite_no_docs(self):
        for name in (PERSONA, "LEAD_SYSTEMS_ENGINEER.md"):
            text = (REPO_ROOT / "blueprints" / "personas" / name).read_text(
                encoding="utf-8"
            )
            assert re.findall(r"docs/[\w./-]*\.md", text) == [], name

    async def test_docs_do_not_travel(self, framework_root):
        write(framework_root / "docs" / "guide.md", "parent document")
        write(framework_root / "README.md", "parent readme")

        result = await bootstrap.init_project("proj")

        assert not (result / "docs").exists()
        assert (result / "README.md").read_text(encoding="utf-8") == "# proj\n"


class TestPhase45Retired:
    async def test_target_claude_md_is_template_copy(self, framework_root):
        result = await bootstrap.init_project("proj")

        assert (result / "CLAUDE.md").read_text(encoding="utf-8") == (
            "template general file\n"
        )

    def test_framework_claude_md_is_general_project_file(self):
        root_file = (REPO_ROOT / "CLAUDE.md").read_bytes()
        assert root_file == (TEMPLATE / "CLAUDE.md").read_bytes()
        assert b"You are the **Claude Coding Agent**" not in root_file


# ---------------------------------------------------------------------------
# Source root and Phase 4.6
# ---------------------------------------------------------------------------


def make_satellite(root: Path) -> Path:
    """A source checkout whose profile has no compose file."""
    profile = root / "scaffold" / "satellite-profile"
    write(profile / "README.md", "# {{PROJECT_NAME}}\n")
    write(profile / ".claude" / "log_event.py", "# satellite log_event\n")
    write(profile / ".claude" / "extra.txt", "kept")
    write(root / "blueprints" / "personas" / PERSONA, "satellite persona\n")
    return root


@pytest.fixture
def satellite(tmp_path) -> Path:
    return make_satellite(tmp_path / "satellite")


async def build_satellite(source: Path | str) -> Path:
    return await bootstrap.init_project(
        "proj", template="satellite-profile", source=str(source)
    )


class TestSourceRoot:
    async def test_satellite_without_compose_builds(self, framework_root, satellite):
        write(framework_root / "blueprints" / "framework_only.md", "factory")

        result = await build_satellite(satellite)

        assert result == framework_root / "data" / "proj"
        assert (result / "README.md").read_text(encoding="utf-8") == "# proj\n"
        persona = result / "blueprints" / "personas" / PERSONA
        assert persona.read_text(encoding="utf-8") == "satellite persona\n"
        assert (result / "scaffold" / "satellite-profile" / "README.md").is_file()
        assert not (result / "blueprints" / "framework_only.md").exists()
        assert not (result / "scaffold" / "epoch-framework").exists()

    async def test_satellite_with_invalid_compose_is_rejected(
        self, framework_root, satellite, git
    ):
        write(
            satellite / "scaffold" / "satellite-profile" / "docker-compose.yml",
            'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\n',
        )

        with pytest.raises(bootstrap.BlueprintValidationError):
            await build_satellite(satellite)

        assert not (framework_root / "data").exists()
        assert git.calls == []

    @pytest.mark.parametrize("kind", ["missing", "regular-file"])
    async def test_source_that_is_not_a_directory(
        self, framework_root, tmp_path, git, kind
    ):
        source = tmp_path / "not-a-directory"
        if kind == "regular-file":
            write(source, "file")

        with pytest.raises(bootstrap.BootstrapError) as caught:
            await bootstrap.init_project("proj", source=str(source))

        assert str(caught.value) == f"Source root is not a directory: {source}"
        assert not (framework_root / "data").exists()
        assert git.calls == []

    @pytest.mark.parametrize(
        "form", ["root", "symlink", "dot-dot", "real-path-of-linked-root"]
    )
    async def test_framework_root_as_source_is_refused(
        self, framework_root, tmp_path, monkeypatch, git, form
    ):
        link = tmp_path / "link"
        link.symlink_to(framework_root, target_is_directory=True)
        source = {
            "root": str(framework_root),
            "symlink": str(link),
            "dot-dot": f"{framework_root}/blueprints/..",
            "real-path-of-linked-root": str(framework_root),
        }[form]
        if form == "real-path-of-linked-root":
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        before = snapshot(framework_root)

        with pytest.raises(bootstrap.BootstrapError) as caught:
            await bootstrap.init_project("proj", source=source)

        assert str(caught.value) == (
            f"{Path(source)} is the framework root: "
            "a framework build takes no --source; omit it"
        )
        assert snapshot(framework_root) == before
        assert git.calls == []

    async def test_satellite_with_the_roots_basename_builds(
        self, framework_root, tmp_path
    ):
        other = make_satellite(tmp_path / "elsewhere" / framework_root.name)

        result = await build_satellite(other)

        assert result == framework_root / "data" / "proj"


class TestPhase46:
    @staticmethod
    def hook_dir(framework_root: Path) -> Path:
        return framework_root / "scaffold" / "epoch-framework" / ".claude"

    @staticmethod
    def seed_real_hooks(hook_dir: Path) -> None:
        for name in HOOK_NAMES:
            shutil.copyfile(TEMPLATE / ".claude" / name, hook_dir / name)

    @staticmethod
    def installed_settings(result: Path) -> dict:
        path = result / ".claude" / "settings.json"
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def commands(settings: dict) -> list[str]:
        return [
            hook["command"]
            for entries in settings["hooks"].values()
            for entry in entries
            for hook in entry["hooks"]
        ]

    async def test_hooks_and_fence_are_installed_without_the_guard(
        self, framework_root, satellite
    ):
        hook_dir = self.hook_dir(framework_root)
        self.seed_real_hooks(hook_dir)
        factory = json.loads((hook_dir / "settings.json").read_text(encoding="utf-8"))
        expected_commands = [
            command
            for command in self.commands(factory)
            if "guard_shell.py" not in command
        ]
        expected_events = list(factory["hooks"])
        extra = {"matcher": "Extra", "hooks": [{"command": "x/guard_shell.py"}]}
        factory["hooks"]["PreToolUse"].append(extra)
        write(hook_dir / "settings.json", json.dumps(factory))

        result = await build_satellite(satellite)

        claude = result / ".claude"
        for name in ("log_event.py", "fence.py"):
            assert (claude / name).read_bytes() == (hook_dir / name).read_bytes()
        settings = self.installed_settings(result)
        assert self.commands(settings) == expected_commands
        assert list(settings["hooks"]) == expected_events
        matchers = [entry.get("matcher") for entry in settings["hooks"]["PreToolUse"]]
        assert "Extra" not in matchers
        assert not (claude / "guard_shell.py").exists()
        assert (claude / "extra.txt").read_text(encoding="utf-8") == "kept"

    async def test_absent_hook_source_installs_nothing(
        self, framework_root, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)
        bare = tmp_path / "bare"
        write(bare / "blueprints" / "a.txt", "a")
        write(bare / "scaffold" / "p" / "README.md", "p")
        shutil.rmtree(self.hook_dir(framework_root))

        result = await bootstrap.init_project("proj", template="p", source=str(bare))

        assert not (result / ".claude").exists()
        assert [record.getMessage() for record in bootstrap_records(caplog)] == [
            f"Event hook source absent, skipping: {self.hook_dir(framework_root)}"
        ]

    @pytest.mark.parametrize("absent", HOOK_NAMES)
    async def test_any_absent_hook_file_installs_nothing(
        self, framework_root, tmp_path, caplog, absent
    ):
        caplog.set_level(logging.INFO)
        bare = tmp_path / "bare"
        write(bare / "blueprints" / "a.txt", "a")
        write(bare / "scaffold" / "p" / "README.md", "p")
        (self.hook_dir(framework_root) / absent).unlink()

        result = await bootstrap.init_project("proj", template="p", source=str(bare))

        assert not (result / ".claude").exists()
        assert [record.getMessage() for record in bootstrap_records(caplog)] == [
            f"Event hook source absent, skipping: {self.hook_dir(framework_root)}"
        ]

    async def test_factory_build_keeps_the_templates_settings(
        self, framework_root, template_dir
    ):
        self.seed_real_hooks(self.hook_dir(framework_root))

        result = await bootstrap.init_project("proj")

        assert (result / ".claude" / "settings.json").read_bytes() == (
            TEMPLATE / ".claude" / "settings.json"
        ).read_bytes()
        assert (result / ".claude" / "guard_shell.py").is_file()
        assert not (result / ".ai").exists()

    @pytest.mark.parametrize(
        ("factory", "expected"),
        [
            (
                {
                    "hooks": {
                        "Keep": [
                            {
                                "hooks": [
                                    {"command": "keep"},
                                    {"command": "x/guard_shell.py"},
                                ]
                            }
                        ],
                        "OnlyGuard": [{"hooks": [{"command": "x/guard_shell.py"}]}],
                    }
                },
                {"hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}},
            ),
            (
                {
                    "hooks": {
                        "Keep": [
                            {"hooks": [{"command": "keep"}]},
                            {"matcher": "X"},
                        ],
                        "Bare": [{"matcher": "X"}],
                        "Empty": [{"hooks": []}],
                    }
                },
                {"hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}},
            ),
        ],
        ids=["event-left-empty", "entry-without-hooks"],
    )
    async def test_empty_entries_and_events_are_removed(
        self, framework_root, satellite, factory, expected
    ):
        write(self.hook_dir(framework_root) / "settings.json", json.dumps(factory))

        result = await build_satellite(satellite)

        assert self.installed_settings(result) == expected

    async def test_shipped_settings_lose_only_the_guard(
        self, framework_root, satellite
    ):
        self.seed_real_hooks(self.hook_dir(framework_root))
        expected = json.loads(
            (TEMPLATE / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
        for entries in expected["hooks"].values():
            for entry in entries:
                entry["hooks"] = [
                    hook
                    for hook in entry["hooks"]
                    if "guard_shell.py" not in hook["command"]
                ]
                assert entry["hooks"]

        result = await build_satellite(satellite)

        assert self.installed_settings(result) == expected
        written = (result / ".claude" / "settings.json").read_text(encoding="utf-8")
        assert written == json.dumps(expected, indent=2) + "\n"

    async def test_source_record_holds_the_resolved_path(
        self, framework_root, satellite, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)

        result = await build_satellite("satellite")

        record = result / ".ai" / "source_root"
        assert record.read_text(encoding="utf-8") == f"{satellite.resolve()}\n"


# ---------------------------------------------------------------------------
# Phases 5 and 6
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("template_env", [None, "GOOGLE_API_KEY=probe"])
async def test_env_file_is_empty(framework_root, template_dir, template_env):
    if template_env is not None:
        write(template_dir / ".env", template_env)

    result = await bootstrap.init_project("proj")

    assert (result / ".env").is_file()
    assert (result / ".env").stat().st_size == 0


class TestPhase6GitInit:
    async def test_init_project_logs_only_the_registered_info_lines(
        self, framework_root, template_dir, satellite, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)

        await bootstrap.init_project("factory")
        await bootstrap.init_project(
            "satellite-build", template="satellite-profile", source=str(satellite)
        )
        assert bootstrap_records(caplog) == []

        empty = tmp_path / "empty"
        empty.mkdir()
        shutil.rmtree(framework_root / "scaffold")
        await bootstrap.init_project("bare", source=str(empty))

        records = bootstrap_records(caplog)
        assert {record.name for record in records} == {LOGGER_NAME}
        assert [record.msg for record in records] == [
            "Template subdirectory absent, creating bare project: %s",
            "Replication source absent, skipping: %s",
            "Replication source absent, skipping: %s",
            "Event hook source absent, skipping: %s",
        ]

    async def test_git_init_is_the_only_subprocess(self, framework_root, git):
        result = await bootstrap.init_project("proj")

        assert git.argv == [("git", "init")]
        kwargs = git.calls[0][1]
        assert kwargs["cwd"] == os.fspath(result)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE

    async def test_git_init_failure(self, framework_root, git):
        git.returncode = 128
        git.stderr = b"fatal: boom\n"
        target = framework_root / "data" / "proj"

        with pytest.raises(bootstrap.BootstrapError) as caught:
            await bootstrap.init_project("proj")

        assert str(caught.value) == (
            f"git init failed in {target} (exit 128): fatal: boom"
        )


# ---------------------------------------------------------------------------
# Runtime helpers
# ---------------------------------------------------------------------------


class TestSingleSourceContainerProbe:
    def test_exactly_one_definition_at_module_level(self):
        tree = ast.parse(BOOTSTRAP_SOURCE.read_text(encoding="utf-8"))
        definitions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_is_running_in_container"
        ]
        assert len(definitions) == 1
        assert definitions[0] in tree.body

    @pytest.mark.parametrize("present", [False, True])
    def test_dockerenv_decides_whatever_the_env_says(self, monkeypatch, present):
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        patch_exists(monkeypatch, "/.dockerenv", present)
        assert bootstrap._is_running_in_container() is present


MISSING_HOST_ROOT = (
    "HOST_PROJECT_ROOT environment variable is required to translate container "
    "paths for the Docker daemon."
)


class TestTranslateToHostPath:
    @pytest.mark.parametrize("path", ["/application/p", "/elsewhere/p"])
    def test_other_paths_pass_through_without_host_root(self, monkeypatch, path):
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        assert bootstrap._translate_to_host_path(Path(path)) == Path(path)

    def test_other_paths_ignore_a_set_host_root(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        path = Path("/application/p")
        assert bootstrap._translate_to_host_path(path) == path

    def test_app_path_is_rebased_on_host_root(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/app/data/p")) == Path(
            "/host/root/data/p"
        )

    @pytest.mark.parametrize("value", ["", None], ids=["empty", "unset"])
    def test_app_path_requires_host_root(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("HOST_PROJECT_ROOT", value)

        with pytest.raises(bootstrap.BootstrapError) as caught:
            bootstrap._translate_to_host_path(Path("/app/data/p"))

        assert str(caught.value) == MISSING_HOST_ROOT


class TestReadProjectName:
    @pytest.mark.parametrize(
        ("text", "got"),
        [
            ("name: 5\n", "5"),
            ("- a\n- b\n", "None"),
            ("just-a-scalar\n", "None"),
            ("services: {}\n", "None"),
            ("", "None"),
            ('name: "   "\n', "'   '"),
        ],
        ids=["number", "list", "scalar", "no-name", "empty-file", "blank"],
    )
    def test_unusable_name_raises(self, tmp_path, text, got):
        compose = write(tmp_path / "docker-compose.yml", text)

        with pytest.raises(bootstrap.BootstrapError) as caught:
            bootstrap._read_project_name(compose)

        assert str(caught.value) == (
            f"Compose file at {compose} does not contain a string `name:` field; "
            f"got: {got}"
        )

    def test_name_is_stripped(self, tmp_path):
        compose = write(tmp_path / "docker-compose.yml", 'name: " demo "\n')
        assert bootstrap._read_project_name(compose) == "demo"

    def test_absent_file_is_not_wrapped(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            bootstrap._read_project_name(tmp_path / "docker-compose.yml")


class TestParseEnvFile:
    def test_one_layer_of_matching_quotes_is_stripped(self, tmp_path):
        env = write(
            tmp_path / ".env",
            "\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\nM='x\"\n"
            "N=\"'z'\"\n",
        )
        assert bootstrap._parse_env_file(env) == {
            "A": "b=c",
            "Q": "x",
            "D": "y",
            "M": "'x\"",
            "N": "'z'",
        }

    def test_single_quote_character_is_kept(self, tmp_path):
        env = write(tmp_path / ".env", "K='\n")
        assert bootstrap._parse_env_file(env) == {"K": "'"}

    def test_later_declaration_wins_even_when_empty(self, tmp_path):
        env = write(tmp_path / ".env", "K=first\nK=\n")
        assert bootstrap._parse_env_file(env) == {"K": ""}


# ---------------------------------------------------------------------------
# start_target_runtime
# ---------------------------------------------------------------------------

COMPOSE_ARGV = ("docker", "compose", "up", "-d", "--build")
POLL_ARGV = (
    "docker",
    "ps",
    "--filter",
    "name=demo-delta",
    "--format",
    "{{.Status}}",
)
UP_MESSAGE = "Target container %s-delta is up."
NEVER_UP = "Container demo-delta did not report an 'Up' status after 30 attempts."
TARGET_COMPOSE = (
    'name: "demo"\nservices:\n  delta:\n    volumes:\n'
    "      - ${HOST_PROJECT_ROOT}/modules:/app/modules\n"
)


def env_problem(problem: str, root: Path, host_root: Path) -> str:
    return (
        f"{problem}: {root / '.env'}. Target '{root.name}' must set "
        "HOST_PROJECT_ROOT to its own host-absolute root, exactly: "
        f"{host_root}. Copy .env.example to .env and set that value. It is the "
        "HOST_PROJECT_ROOT the target container receives in its own environment "
        "via `env_file`, and the one a manual `docker compose` run from the "
        "target directory interpolates into the volume paths."
    )


@pytest.fixture
def target(tmp_path) -> Path:
    """A host-side target whose ``.env`` names its own root."""
    root = tmp_path.resolve() / "demo"
    write(root / "docker-compose.yml", TARGET_COMPOSE)
    write(root / ".env", f"# set by the operator\nHOST_PROJECT_ROOT={root}\n")
    return root


class DockerRecorder:
    """Stands in for ``docker``; each result is (returncode, stdout, stderr)."""

    def __init__(self):
        self.calls: list[tuple[tuple, dict]] = []
        self.compose = (0, b"", b"")
        self.poll = (0, b"Up 1 second\n", b"")

    @property
    def argv(self) -> list[tuple]:
        return [args for args, _ in self.calls]

    async def exec(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        code, stdout, stderr = self.compose if args[1] == "compose" else self.poll

        async def communicate():
            return stdout, stderr

        # No pid: an attempt to kill this stand-in fails loudly.
        return types.SimpleNamespace(returncode=code, communicate=communicate)


@pytest.fixture
def docker(monkeypatch) -> DockerRecorder:
    recorder = DockerRecorder()

    def refuse(*args, **kwargs):
        raise AssertionError(f"unexpected subprocess call: {args}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recorder.exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    return recorder


@pytest.fixture
def mock_sleep(monkeypatch) -> AsyncMock:
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return sleep


def set_in_container(monkeypatch, value: bool) -> None:
    monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: value)


def fake_app_path(monkeypatch, target: Path) -> Path:
    """Make ``target`` resolve to ``/app/data/<name>``; its files stay put."""
    app_path = Path("/app/data") / target.name
    real_resolve, real_is_file = Path.resolve, Path.is_file
    real_read_text = Path.read_text

    def located(path: Path) -> Path:
        if path.is_relative_to(app_path):
            return target / path.relative_to(app_path)
        return path

    def resolve(self, strict=False):
        if self in (target, app_path):
            return app_path
        return real_resolve(self, strict=strict)

    def is_file(self, **kwargs):
        return real_is_file(located(self), **kwargs)

    def read_text(self, *args, **kwargs):
        return real_read_text(located(self), *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(Path, "is_file", is_file)
    monkeypatch.setattr(Path, "read_text", read_text)
    return app_path


class TestReadBeforeGuard:
    async def test_invalid_name_fails_before_guard_and_subprocess(
        self, target, docker
    ):
        write(target / "docker-compose.yml", "name: 5\n")
        (target / ".env").unlink()

        with pytest.raises(bootstrap.BootstrapError, match="string `name:` field"):
            await bootstrap.start_target_runtime(target)

        assert docker.calls == []

    async def test_absent_compose_file_is_not_wrapped(self, target, docker):
        (target / "docker-compose.yml").unlink()

        with pytest.raises(FileNotFoundError):
            await bootstrap.start_target_runtime(target)

        assert docker.calls == []


class TestEnvMountGuard:
    @staticmethod
    async def assert_refused(target: Path, docker, problem: str) -> None:
        with pytest.raises(bootstrap.BootstrapError) as caught:
            await bootstrap.start_target_runtime(target)

        assert str(caught.value) == env_problem(problem, target, target)
        assert docker.calls == []

    async def test_missing_env_raises_before_compose(
        self, target, docker, monkeypatch
    ):
        set_in_container(monkeypatch, False)
        (target / ".env").unlink()

        await self.assert_refused(target, docker, "Target .env file is missing")

    async def test_directory_at_env_counts_as_missing(self, target, docker):
        (target / ".env").unlink()
        (target / ".env").mkdir()

        await self.assert_refused(target, docker, "Target .env file is missing")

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
    async def test_unset_host_root_raises_before_compose(
        self, target, docker, content
    ):
        write(target / ".env", content)

        await self.assert_refused(
            target, docker, "Target .env file does not set HOST_PROJECT_ROOT"
        )

    async def test_later_empty_declaration_wins(self, target, docker):
        write(target / ".env", f"HOST_PROJECT_ROOT={target}\nHOST_PROJECT_ROOT=\n")

        await self.assert_refused(
            target, docker, "Target .env file does not set HOST_PROJECT_ROOT"
        )

    @pytest.mark.parametrize("kind", ["wrong-basename", "wrong-prefix"])
    async def test_another_root_raises_before_compose(self, target, docker, kind):
        other = {
            "wrong-basename": target.parent / "other",
            "wrong-prefix": Path("/wrong/prefix") / target.name,
        }[kind]
        write(target / ".env", f"HOST_PROJECT_ROOT={other}\n")

        await self.assert_refused(
            target,
            docker,
            f"Target .env sets HOST_PROJECT_ROOT to {other}, "
            "which is not this target's own root",
        )


class TestComposeChild:
    @pytest.mark.parametrize("in_container", [True, False])
    async def test_decoy_host_root_replaced_by_target_root(
        self, target, docker, monkeypatch, in_container
    ):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/framework")
        set_in_container(monkeypatch, in_container)

        await bootstrap.start_target_runtime(target)

        assert docker.calls[0][1]["env"]["HOST_PROJECT_ROOT"] == str(target)

    async def test_in_container_app_path(self, target, docker, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/framework/root")
        set_in_container(monkeypatch, True)
        write(target / ".env", "HOST_PROJECT_ROOT=/framework/root/data/demo\n")
        fake_app_path(monkeypatch, target)

        await bootstrap.start_target_runtime(target)

        kwargs = docker.calls[0][1]
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == "/framework/root/data/demo"
        assert kwargs["cwd"] == "/app/data/demo"

    async def test_unrelated_env_var_survives(self, target, docker, monkeypatch):
        monkeypatch.setenv("DELTA_UNRELATED", "kept")

        await bootstrap.start_target_runtime(target)

        env = docker.calls[0][1]["env"]
        assert env["DELTA_UNRELATED"] == "kept"
        assert env["PATH"] == os.environ["PATH"]

    async def test_files_byte_identical_after_call(self, target, docker):
        paths = (target / "docker-compose.yml", target / ".env")
        before = [path.read_bytes() for path in paths]

        await bootstrap.start_target_runtime(target)

        assert [path.read_bytes() for path in paths] == before

    async def test_compose_argv_only(self, target, docker):
        """Concerns argv only: the host root travels in ``env=``, never here."""
        await bootstrap.start_target_runtime(target)

        assert docker.calls[0][0] == COMPOSE_ARGV

    async def test_compose_call_kwargs(self, target, docker):
        await bootstrap.start_target_runtime(target)

        kwargs = docker.calls[0][1]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True
        assert isinstance(kwargs["cwd"], str)

    async def test_relative_path_is_resolved_first(
        self, target, docker, monkeypatch
    ):
        monkeypatch.chdir(target.parent)

        await bootstrap.start_target_runtime(Path(target.name))

        kwargs = docker.calls[0][1]
        assert kwargs["cwd"] == str(target)
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == str(target)


class TestContextAwareCwd:
    async def test_host_side_uses_translated_path(
        self, target, docker, monkeypatch
    ):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        set_in_container(monkeypatch, False)
        write(target / ".env", "HOST_PROJECT_ROOT=/host/root/data/demo\n")
        fake_app_path(monkeypatch, target)

        await bootstrap.start_target_runtime(target)

        assert docker.calls[0][1]["cwd"] == "/host/root/data/demo"


class TestComposeFailure:
    async def test_compose_failure_raises_with_decoded_stderr(self, target, docker):
        docker.compose = (17, b"", b"  boom \xff failure\n")

        with pytest.raises(bootstrap.BootstrapError) as caught:
            await bootstrap.start_target_runtime(target)

        assert str(caught.value) == (
            "`docker compose up` failed (exit 17): "
            "boom \N{REPLACEMENT CHARACTER} failure"
        )
        assert docker.argv == [COMPOSE_ARGV]


class TestHealthCheck:
    async def test_immediate_up_logs_and_returns(
        self, target, docker, mock_sleep, caplog
    ):
        caplog.set_level(logging.INFO)

        await bootstrap.start_target_runtime(target)

        records = bootstrap_records(caplog)
        assert [(record.name, record.msg) for record in records] == [
            (LOGGER_NAME, UP_MESSAGE)
        ]
        assert records[0].getMessage() == "Target container demo-delta is up."
        assert docker.argv == [COMPOSE_ARGV, POLL_ARGV]
        assert mock_sleep.await_count == 0

    async def test_poll_arguments(self, target, docker):
        await bootstrap.start_target_runtime(target)

        args, kwargs = docker.calls[1]
        assert args == POLL_ARGV
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True
        assert "shell" not in kwargs

    async def test_success_decided_on_stdout_alone(
        self, target, docker, mock_sleep
    ):
        docker.poll = (1, b"Up 2 seconds\n", b"warning")

        await bootstrap.start_target_runtime(target)

        assert docker.argv == [COMPOSE_ARGV, POLL_ARGV]
        assert mock_sleep.await_count == 0

    async def test_up_on_stderr_is_not_success(self, target, docker, mock_sleep):
        docker.poll = (0, b"Exited (0)\n", b"Up")

        with pytest.raises(TimeoutError) as caught:
            await bootstrap.start_target_runtime(target)

        assert str(caught.value) == NEVER_UP

    async def test_exhaustion_sleeps_after_every_attempt(
        self, target, docker, mock_sleep
    ):
        docker.poll = (1, b"", b"cannot connect to the daemon")

        with pytest.raises(TimeoutError) as caught:
            await bootstrap.start_target_runtime(target)

        assert str(caught.value) == NEVER_UP
        assert mock_sleep.call_count == 30
        assert mock_sleep.await_args_list == [call(2)] * 30
        assert docker.argv == [COMPOSE_ARGV, *[POLL_ARGV] * 30]


# ---------------------------------------------------------------------------
# Bounded subprocesses, with real child processes standing in for docker
# ---------------------------------------------------------------------------

# Each leaves a background grandchild holding the pipes; "$PIDFILE" gets its pid.
HANGS = {
    "child-waits": 'sleep 30 & echo $! > "$PIDFILE"; wait',
    "child-exited": 'sleep 30 & echo $! > "$PIDFILE"; exit 0',
}
COMPOSE_TIMED_OUT = "`docker compose up` did not finish within 0.3 seconds."


def is_dead(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


class StandIns:
    """Runs a shell script in place of each ``docker`` call, same kwargs."""

    def __init__(self, directory: Path, real_exec):
        self.pidfile = directory / "grandchild.pid"
        self.real_exec = real_exec
        self.compose = "exit 0"
        self.polls = ["echo 'Up 1 second'"]
        self.argv: list[tuple] = []
        self.processes: list[asyncio.subprocess.Process] = []
        self.started = asyncio.Event()
        self.hang_wait = False

    def hang(self, kind: str) -> str:
        return HANGS[kind].replace("$PIDFILE", str(self.pidfile))

    async def exec(self, *args, **kwargs):
        self.argv.append(args)
        if args[1] == "compose":
            script = self.compose
        else:
            script = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        process = await self.real_exec("sh", "-c", script, **kwargs)
        self.processes.append(process)
        if self.hang_wait:
            process.wait = asyncio.Event().wait
        if script != "exit 0":
            self.started.set()
        return process

    def grandchild(self) -> int:
        return int(self.pidfile.read_text())

    async def assert_grandchild_dies(self) -> None:
        pid = self.grandchild()
        deadline = time.monotonic() + 3
        while not is_dead(pid):
            assert time.monotonic() < deadline, f"grandchild {pid} is alive"
            time.sleep(0.02)
        # The pipes reach end of file once no process holds them.
        for process in self.processes:
            for stream in (process.stdout, process.stderr):
                await asyncio.wait_for(stream.read(), timeout=2)


@pytest.fixture
def stand_ins(tmp_path, monkeypatch):
    recorder = StandIns(tmp_path, asyncio.create_subprocess_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", recorder.exec)
    yield recorder
    # Do not leave a sleeper behind when a test fails.
    if recorder.pidfile.exists() and not is_dead(recorder.grandchild()):
        os.kill(recorder.grandchild(), signal.SIGKILL)


class TestBoundedSubprocesses:
    def test_bounds(self):
        assert bootstrap._COMPOSE_UP_TIMEOUT_SECONDS == 900
        assert bootstrap._DOCKER_PS_TIMEOUT_SECONDS == 10
        assert bootstrap._HEALTH_CHECK_ATTEMPTS == 30

    @staticmethod
    async def assert_compose_times_out(target, stand_ins, monkeypatch, kind):
        monkeypatch.setattr(bootstrap, "_COMPOSE_UP_TIMEOUT_SECONDS", 0.3)
        stand_ins.compose = stand_ins.hang(kind)

        with pytest.raises(bootstrap.BootstrapError) as caught:
            await asyncio.wait_for(
                bootstrap.start_target_runtime(target), timeout=5
            )

        assert str(caught.value) == COMPOSE_TIMED_OUT
        assert stand_ins.argv == [COMPOSE_ARGV]
        await stand_ins.assert_grandchild_dies()

    @pytest.mark.parametrize("kind", HANGS)
    async def test_hanging_compose_is_killed(
        self, target, stand_ins, monkeypatch, kind
    ):
        await self.assert_compose_times_out(target, stand_ins, monkeypatch, kind)

    @pytest.mark.parametrize("kind", HANGS)
    async def test_hanging_poll_is_a_failed_poll(
        self, target, stand_ins, monkeypatch, mock_sleep, kind
    ):
        monkeypatch.setattr(bootstrap, "_DOCKER_PS_TIMEOUT_SECONDS", 0.3)
        stand_ins.polls = [stand_ins.hang(kind), "echo 'Up 1 second'"]

        await bootstrap.start_target_runtime(target)

        assert mock_sleep.await_args_list == [call(2)]
        assert stand_ins.argv == [COMPOSE_ARGV, POLL_ARGV, POLL_ARGV]
        await stand_ins.assert_grandchild_dies()

    @pytest.mark.parametrize("during", ["compose", "poll"])
    async def test_cancellation_kills_the_group(self, target, stand_ins, during):
        if during == "compose":
            stand_ins.compose = stand_ins.hang("child-waits")
        else:
            stand_ins.polls = [stand_ins.hang("child-waits")]
        task = asyncio.create_task(bootstrap.start_target_runtime(target))
        # Set only once create_subprocess_exec has returned the process.
        await asyncio.wait_for(stand_ins.started.wait(), timeout=5)
        deadline = time.monotonic() + 5
        while not (stand_ins.pidfile.exists() and stand_ins.pidfile.read_text()):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        await stand_ins.assert_grandchild_dies()

    async def test_lookup_error_from_killpg_is_suppressed(
        self, target, stand_ins, monkeypatch
    ):
        real_killpg = os.killpg

        def killpg(group, signal_number):
            real_killpg(group, signal_number)
            raise ProcessLookupError

        monkeypatch.setattr(os, "killpg", killpg)

        await self.assert_compose_times_out(
            target, stand_ins, monkeypatch, "child-waits"
        )

    async def test_reap_is_bounded(self, target, stand_ins, monkeypatch):
        stand_ins.hang_wait = True
        started = time.monotonic()

        await self.assert_compose_times_out(
            target, stand_ins, monkeypatch, "child-waits"
        )

        assert time.monotonic() - started < 5
