"""Tests for the scaffold template and ``app.orchestrator.bootstrap``.

Every ``init_project`` run happens in a temporary framework root: the autouse
``framework_root`` fixture keeps the suite out of the real ``data/``.
"""
import ast
import json
import logging
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, MagicMock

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
LOGGER_NAME = "app.orchestrator.bootstrap"
PERSONA = Path("blueprints") / "personas" / "CLAUDE_CODING_AGENT.md"
HOST_PREFIX = "${HOST_PROJECT_ROOT}/"
DOCKER_SOCKET = "/var/run/docker.sock:/var/run/docker.sock"

COMPOSE = (
    'name: "{{PROJECT_NAME}}"\n'
    "\n"
    "services:\n"
    "  delta:\n"
    "    image: x\n"
    "    volumes:\n"
    "      - ${HOST_PROJECT_ROOT}/modules:/app/modules\n"
)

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


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch) -> Path:
    """A temporary framework root with a seeded template and ``blueprints/``."""
    root = tmp_path / "framework"
    template = root / "scaffold" / "epoch-framework"
    _write(template / "docker-compose.yml", COMPOSE)
    _write(template / "CLAUDE.md", "# General project file\n")
    _write(template / "modules" / "orchestrator" / "scripts" / "__init__.py", "")
    _write(template / "modules" / "orchestrator" / "scripts" / "__main__.py", "")
    (template / ".claude").mkdir()
    for filename in ("settings.json", "log_event.py", "guard_shell.py", "fence.py"):
        shutil.copyfile(TEMPLATE / ".claude" / filename, template / ".claude" / filename)
    _write(root / PERSONA, "You are the **Claude Coding Agent**.\n")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture
def template_dir(framework_root) -> Path:
    return framework_root / "scaffold" / "epoch-framework"


@pytest.fixture
def satellite(tmp_path) -> Path:
    """A satellite source root whose profile has no compose file."""
    root = tmp_path / "satellite"
    _write(root / "scaffold" / "sat-profile" / "README.md", "# {{PROJECT_NAME}}\n")
    _write(root / PERSONA, "satellite persona\n")
    return root


@pytest.fixture
def process_calls(monkeypatch) -> list[tuple[tuple, dict]]:
    """Record every child process, however it is started."""
    calls: list[tuple[tuple, dict]] = []
    real_init = subprocess.Popen.__init__

    def recording_init(self, args, *rest, **kwargs):
        calls.append((tuple(args), kwargs))
        real_init(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", recording_init)
    return calls


@pytest.fixture
def bootstrap_log(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    def records() -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.name == LOGGER_NAME]

    return records


async def _build_satellite(satellite: Path, name: str = "proj") -> Path:
    return await init_project(name, template="sat-profile", source=str(satellite))


# --- Scaffold template --------------------------------------------------------


def _compose() -> dict:
    return yaml.safe_load((TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8"))


def _delta() -> dict:
    return _compose()["services"]["delta"]


def _dockerfile_lines() -> list[str]:
    text = (TEMPLATE / "Dockerfile").read_text(encoding="utf-8")
    return text.replace("\\\n", " ").splitlines()


def _forbidden_copy_lines(lines: list[str]) -> list[str]:
    """Return the COPY/ADD lines that take ``blueprints`` or ``data`` as a source."""
    found = []
    for line in lines:
        tokens = line.split()
        if not tokens or tokens[0].upper() not in ("COPY", "ADD"):
            continue
        operands = [t.strip('[]",') for t in tokens[1:] if not t.startswith("--")]
        for source in operands[:-1]:
            if {"blueprints", "data"} & set(PurePosixPath(source).parts):
                found.append(line)
                break
    return found


def _toml(relative: str) -> dict:
    return tomllib.loads((TEMPLATE / relative).read_text(encoding="utf-8"))


class TestScaffoldTemplate:
    def test_inventory_all_25_files_exist(self):
        assert len(TEMPLATE_FILES) == 25
        missing = [name for name in TEMPLATE_FILES if not (TEMPLATE / name).is_file()]
        assert missing == []

    def test_b01_project_name_only_in_name_field_service_is_delta(self):
        text = (TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8")
        holding = [line for line in text.splitlines() if "{{PROJECT_NAME}}" in line]
        assert text.count("{{PROJECT_NAME}}") == 1
        assert holding[0].startswith("name:")
        assert set(_compose()["services"]) == {"delta"}

    def test_b02_b04_volume_sources_use_host_project_root(self):
        volumes = _delta()["volumes"]
        others = [entry for entry in volumes if entry != DOCKER_SOCKET]
        assert others
        assert [entry for entry in others if not entry.startswith(HOST_PREFIX)] == []
        text = (TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8")
        assert "{{PROJECT_ROOT}}" not in text
        assert not any(entry.startswith("./") for entry in volumes)

    def test_b03_no_container_name(self):
        assert all("container_name" not in service for service in _compose()["services"].values())

    def test_b05_env_file(self):
        assert _delta()["env_file"] == [".env"]

    def test_b06_ai_mount(self):
        assert f"{HOST_PREFIX}.ai:/app/.ai" in _delta()["volumes"]

    @pytest.mark.parametrize("tree", ["blueprints", "scaffold", "data"])
    def test_b07_asset_mounts(self, tree):
        assert f"{HOST_PREFIX}{tree}:/app/{tree}" in _delta()["volumes"]

    @pytest.mark.parametrize(
        "mount",
        ["modules:/app/modules", "pytest.ini:/app/pytest.ini", "CLAUDE.md:/app/CLAUDE.md:ro"],
    )
    def test_b08_source_mounts(self, mount):
        assert HOST_PREFIX + mount in _delta()["volumes"]

    def test_b09_dockerfile_copies_neither_blueprints_nor_data(self):
        assert _forbidden_copy_lines(_dockerfile_lines()) == []

    @pytest.mark.parametrize(
        "decoy",
        [
            "COPY --chown=x blueprints/ /app/blueprints",
            "ADD blueprints/ /app/blueprints",
            "COPY ./data/ /app/data",
        ],
    )
    def test_b09_check_reports_exactly_the_decoy(self, decoy):
        assert _forbidden_copy_lines([*_dockerfile_lines(), decoy]) == [decoy]

    def test_b10_workdir_is_app_at_every_module_copy(self):
        workdir = PurePosixPath("/")
        at_copy = []
        for line in _dockerfile_lines():
            if line.startswith("WORKDIR "):
                workdir = workdir / line.split()[1]
            elif line.startswith("COPY modules/"):
                at_copy.append(str(workdir))
        assert at_copy == ["/app", "/app", "/app"]

    def test_b11_bridge_network(self):
        assert _compose()["networks"]["delta_network"]["driver"] == "bridge"
        assert "delta_network" in _delta()["networks"]

    def test_b12_docker_socket_mount(self):
        assert DOCKER_SOCKET in _delta()["volumes"]

    def test_b13_environment(self):
        assert {
            "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator",
            "DELTA_BLUEPRINTS_DIR=/app/blueprints",
            "PYTHONUNBUFFERED=1",
        } <= set(_delta()["environment"])

    def test_b14_keepalive_command(self):
        assert _delta()["command"] == "tail -f /dev/null"

    def test_b15_pytest_ini(self):
        lines = (TEMPLATE / "pytest.ini").read_text(encoding="utf-8").splitlines()
        assert lines[0] == "[pytest]"
        settings = dict(line.split(" = ", 1) for line in lines if " = " in line)
        assert settings["asyncio_mode"] == "auto"
        assert settings["asyncio_default_fixture_loop_scope"] == "function"
        assert settings["filterwarnings"] == "error"

    @pytest.mark.parametrize(
        "relative",
        ["pyproject.toml", "modules/core/pyproject.toml", "modules/orchestrator/pyproject.toml"],
    )
    def test_b15_pytest_asyncio_floor(self, relative):
        spec = _toml(relative)["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
        major, minor = re.search(r"(\d+)\.(\d+)", spec).groups()
        assert (int(major), int(minor)) >= (0, 24)

    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_b16_module_packages(self, module):
        packages = _toml(f"modules/{module}/pyproject.toml")["tool"]["poetry"]["packages"]
        assert {"include": "app", "from": "src"} in packages

    @pytest.mark.parametrize(
        "filename", ["settings.json", "log_event.py", "guard_shell.py", "fence.py"]
    )
    def test_b17_claude_directory(self, filename):
        assert (TEMPLATE / ".claude" / filename).is_file()

    def test_b18_init_true(self):
        assert _delta()["init"] is True

    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_module_lock_equals_framework_lock(self, module):
        relative = Path("modules") / module / "poetry.lock"
        assert (TEMPLATE / relative).read_bytes() == (REPO_ROOT / relative).read_bytes()

    def test_gitignore_keeps_locks_and_ignores_env(self):
        lines = (TEMPLATE / ".gitignore").read_text(encoding="utf-8").splitlines()
        patterns = [line for line in lines if not line.startswith("#")]
        assert not any("poetry.lock" in line for line in patterns)
        assert ".env" in patterns

    def test_root_pyproject_tables(self):
        data = _toml("pyproject.toml")
        assert "project" in data
        assert data["tool"]["poetry"]["packages"]


# --- Module invariants --------------------------------------------------------


def _bootstrap_tree() -> ast.Module:
    return ast.parse(Path(bootstrap.__file__).read_text(encoding="utf-8"))


def _patch_exists(monkeypatch, target: str, present: bool) -> None:
    real_exists = Path.exists

    def fake_exists(self, *args, **kwargs):
        if str(self) == target:
            return present
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)


class TestContainerDetection:
    def test_single_module_level_definition(self):
        tree = _bootstrap_tree()

        def named(nodes):
            return [
                node
                for node in nodes
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "_is_running_in_container"
            ]

        assert len(named(ast.walk(tree))) == 1
        assert len(named(tree.body)) == 1

    def test_env_vars_do_not_count(self, monkeypatch):
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")
        _patch_exists(monkeypatch, "/.dockerenv", False)
        assert bootstrap._is_running_in_container() is False

    def test_dockerenv_marker(self, monkeypatch):
        monkeypatch.delenv("RUNNING_IN_DOCKER", raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        _patch_exists(monkeypatch, "/.dockerenv", True)
        assert bootstrap._is_running_in_container() is True


class TestNoModuleLevelYaml:
    def test_no_top_level_yaml_import(self):
        imported = []
        for node in _bootstrap_tree().body:
            if isinstance(node, ast.Import):
                imported += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
        assert not [name for name in imported if name.split(".")[0] == "yaml"]

    async def test_copytree_oserror_propagates_unwrapped(self, monkeypatch):
        error = OSError("disk full")
        monkeypatch.setattr(bootstrap.shutil, "copytree", MagicMock(side_effect=error))
        with pytest.raises(OSError) as exc:
            await init_project("proj")
        assert exc.value is error


class TestFrameworkRoot:
    def test_env_var_wins(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "override"))
        _patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == tmp_path / "override"

    def test_app_used_when_env_unset_and_app_exists(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        _patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        _patch_exists(monkeypatch, "/app", False)
        assert bootstrap._framework_root() == tmp_path

    def test_empty_env_var_falls_through(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        _patch_exists(monkeypatch, "/app", True)
        assert bootstrap._framework_root() == Path("/app")

    async def test_init_project_reads_root_only_through_helper(
        self, framework_root, monkeypatch
    ):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(bootstrap, "_framework_root", lambda: framework_root)
        result = await init_project("proj")
        assert result == framework_root / "data" / "proj"
        assert result.is_dir()


# --- Phase 1 ------------------------------------------------------------------


class TestValidation:
    async def test_validation_does_not_parse_yaml(self, framework_root, monkeypatch):
        class ExplodingYaml:
            def __getattr__(self, attribute):
                raise AssertionError(f"yaml.{attribute} was used")

        monkeypatch.setitem(sys.modules, "yaml", ExplodingYaml())
        assert await init_project("proj") == framework_root / "data" / "proj"

    async def test_accepts_services_with_trailing_comment(self, template_dir):
        _write(
            template_dir / "docker-compose.yml",
            COMPOSE.replace("services:\n", "services:  # comment\n"),
        )
        assert (await init_project("proj")).is_dir()

    async def test_accepts_column_zero_comment_inside_services(self, template_dir):
        _write(
            template_dir / "docker-compose.yml",
            COMPOSE.replace("services:\n", "services:\n# comment\n\n"),
        )
        assert (await init_project("proj")).is_dir()

    async def test_placeholder_outside_name_creates_nothing(
        self, framework_root, template_dir, process_calls
    ):
        _write(
            template_dir / "docker-compose.yml",
            COMPOSE.replace("image: x", 'image: "{{PROJECT_NAME}}"'),
        )
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert not (framework_root / "data" / "proj").exists()
        assert process_calls == []

    @pytest.mark.parametrize(
        "compose",
        [
            'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\n',
            'name: "{{PROJECT_NAME}}"\nx-outer:\n  services:\n    delta:\n      image: x\n',
            'name: "{{PROJECT_NAME}}"\nservices:\n  delta-db:\n    image: x\n',
            'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\n'
            "networks:\n  delta:\n",
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:  # c\n    image: x\n',
        ],
        ids=["no-delta", "indented-services", "delta-db", "under-networks", "delta-comment"],
    )
    async def test_rejects_compose_without_delta_service(
        self, framework_root, template_dir, process_calls, compose
    ):
        _write(template_dir / "docker-compose.yml", compose)
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert not (framework_root / "data" / "proj").exists()
        assert process_calls == []

    async def test_factory_template_without_compose_is_invalid(
        self, framework_root, template_dir
    ):
        (template_dir / "docker-compose.yml").unlink()
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert not (framework_root / "data" / "proj").exists()

    async def test_shipped_scaffold_bootstraps(self, framework_root, template_dir):
        shutil.rmtree(template_dir)
        shutil.copytree(TEMPLATE, template_dir)
        target = await init_project("proj")
        compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert 'name: "proj"' in compose
        assert "{{PROJECT_NAME}}" not in compose


# --- Phases 2 and 3 -----------------------------------------------------------


class TestPhase2Replication:
    async def test_existing_directory_is_refused(self, framework_root, process_calls):
        (framework_root / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError) as exc:
            await init_project("proj")
        assert str(exc.value) == (
            f"Project directory already exists: {framework_root / 'data' / 'proj'}"
        )
        assert process_calls == []

    async def test_existing_directory_without_template_is_refused(self, framework_root):
        (framework_root / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError):
            await init_project("proj", template="absent")

    async def test_absent_template_creates_bare_project(self, framework_root, bootstrap_log):
        target = await init_project("proj", template="absent")
        assert target == framework_root / "data" / "proj"
        assert target.is_dir()
        assert not (target / "docker-compose.yml").exists()
        assert (target / ".git").is_dir()
        assert [(r.levelno, r.getMessage()) for r in bootstrap_log()] == [
            (
                logging.INFO,
                "Template subdirectory absent, creating bare project: "
                f"{framework_root / 'scaffold' / 'absent'}",
            )
        ]

    async def test_scripts_package_arrives(self):
        target = await init_project("proj")
        scripts = target / "modules" / "orchestrator" / "scripts"
        assert (scripts / "__init__.py").is_file()
        assert (scripts / "__main__.py").is_file()

    async def test_returns_unresolved_path(self, framework_root, tmp_path, monkeypatch):
        link = tmp_path / "link"
        link.symlink_to(framework_root, target_is_directory=True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        assert await init_project("proj") == link / "data" / "proj"


class TestPhase3Templating:
    async def test_replaces_placeholder_in_configuration_suffixes_only(self, template_dir):
        templated = ["a.yml", "one/two/b.yaml", "c.toml", "sub/d.md"]
        untouched = ["e.py", "f.txt"]
        for relative in templated + untouched:
            _write(template_dir / relative, "{{PROJECT_NAME}} {{PROJECT_NAME}}\n")
        target = await init_project("proj")
        for relative in templated:
            assert (target / relative).read_text(encoding="utf-8") == "proj proj\n"
        for relative in untouched:
            assert (target / relative).read_text(encoding="utf-8") == (
                "{{PROJECT_NAME}} {{PROJECT_NAME}}\n"
            )

    async def test_no_host_path_substitution(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")
        target = await init_project("proj")
        compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert "/decoy/host/root" not in compose
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in compose

    def test_legacy_project_root_placeholder_is_gone(self):
        assert "{{PROJECT_ROOT}}" not in Path(bootstrap.__file__).read_text(encoding="utf-8")


# --- Phase 4 and 4.5 ----------------------------------------------------------


class TestPhase4AssetTrees:
    def test_tree_tuple(self):
        assert bootstrap._REPLICATED_ASSET_TREES == ("blueprints", "scaffold")

    async def test_unprescribed_subtrees_arrive(self, framework_root):
        _write(framework_root / "blueprints" / "novel" / "deep" / "x.bin", "novel")
        target = await init_project("proj")
        assert (target / "blueprints" / "novel" / "deep" / "x.bin").is_file()

    async def test_every_tree_arrives(self, framework_root):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            _write(framework_root / tree / "seeded.md", tree)
        target = await init_project("proj")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / "seeded.md").read_text(encoding="utf-8") == tree

    async def test_named_paths_arrive(self):
        target = await init_project("proj")
        assert (target / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()

    async def test_placeholders_preserved_in_replicated_trees(self, framework_root):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            _write(framework_root / tree / "keep.md", "{{PROJECT_NAME}}\n")
        target = await init_project("proj")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / "keep.md").read_text(encoding="utf-8") == (
                "{{PROJECT_NAME}}\n"
            )
        survivors = [
            path
            for path in target.rglob("*.yml")
            if path.relative_to(target).parts[0] not in bootstrap._REPLICATED_ASSET_TREES
            and "{{PROJECT_NAME}}" in path.read_text(encoding="utf-8")
        ]
        assert survivors == []

    async def test_existing_destination_tree_is_replaced(self, framework_root, template_dir):
        _write(template_dir / "blueprints" / "stale.txt", "stale")
        target = await init_project("proj")
        assert not (target / "blueprints" / "stale.txt").exists()
        assert (target / PERSONA).read_bytes() == (framework_root / PERSONA).read_bytes()

    async def test_absent_tree_is_skipped_and_logged(self, framework_root, bootstrap_log):
        shutil.rmtree(framework_root / "blueprints")
        target = await init_project("proj")
        assert not (target / "blueprints").exists()
        assert (target / "scaffold").is_dir()
        assert [r.getMessage() for r in bootstrap_log()] == [
            f"Replication source absent, skipping: {framework_root / 'blueprints'}"
        ]

    async def test_docs_do_not_travel(self, framework_root):
        _write(framework_root / "docs" / "guide.md", "public")
        _write(framework_root / "README.md", "parent readme")
        target = await init_project("proj")
        assert not (target / "docs").exists()
        assert not (target / "README.md").exists()

    @pytest.mark.parametrize(
        "persona", ["CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"]
    )
    def test_engine_personas_cite_no_docs(self, persona):
        text = (REPO_ROOT / "blueprints" / "personas" / persona).read_text(encoding="utf-8")
        assert re.findall(r"docs/[\w./-]*\.md", text) == []


class TestPhase45Retired:
    async def test_target_claude_md_is_template_copy(self, framework_root, template_dir):
        target = await init_project("proj")
        root_file = (target / "CLAUDE.md").read_bytes()
        assert root_file == (template_dir / "CLAUDE.md").read_bytes()
        assert root_file != (framework_root / PERSONA).read_bytes()
        assert (target / PERSONA).is_file()

    def test_framework_claude_md_is_general_project_file(self):
        text = (REPO_ROOT / "CLAUDE.md").read_bytes()
        assert text == (TEMPLATE / "CLAUDE.md").read_bytes()
        assert b"You are the **Claude Coding Agent**" not in text


# --- Satellite builds ---------------------------------------------------------


def _commands(config: dict) -> list[tuple[str, str]]:
    return [
        (event, hook["command"])
        for event, entries in config["hooks"].items()
        for entry in entries
        for hook in entry["hooks"]
    ]


class TestSatelliteSource:
    async def test_profile_without_compose_builds(self, framework_root, satellite):
        _write(framework_root / "blueprints" / "factory_only.md", "factory")
        target = await _build_satellite(satellite)
        assert target == framework_root / "data" / "proj"
        assert (target / "README.md").read_text(encoding="utf-8") == "# proj\n"
        assert (target / PERSONA).read_text(encoding="utf-8") == "satellite persona\n"
        assert (target / "scaffold" / "sat-profile" / "README.md").is_file()
        assert not (target / "blueprints" / "factory_only.md").exists()
        assert not (target / "scaffold" / "epoch-framework").exists()

    async def test_invalid_compose_fails_validation(self, framework_root, satellite):
        _write(
            satellite / "scaffold" / "sat-profile" / "docker-compose.yml",
            "services:\n  web:\n    image: x\n",
        )
        with pytest.raises(BlueprintValidationError):
            await _build_satellite(satellite)
        assert not (framework_root / "data" / "proj").exists()

    @pytest.mark.parametrize("kind", ["missing", "file"])
    async def test_source_must_be_a_directory(
        self, framework_root, tmp_path, process_calls, kind
    ):
        source = tmp_path / kind
        if kind == "file":
            _write(source, "x")
        with pytest.raises(BootstrapError) as exc:
            await init_project("proj", source=str(source))
        assert str(exc.value) == f"Source root is not a directory: {source}"
        assert not (framework_root / "data").exists()
        assert process_calls == []

    @pytest.mark.parametrize("form", ["path", "symlink", "dotdot", "real-behind-symlink"])
    async def test_framework_root_is_not_a_source(
        self, framework_root, tmp_path, monkeypatch, process_calls, form
    ):
        link = tmp_path / "link"
        link.symlink_to(framework_root, target_is_directory=True)
        source = {
            "path": str(framework_root),
            "symlink": str(link),
            "dotdot": f"{framework_root}/scaffold/..",
            "real-behind-symlink": str(framework_root),
        }[form]
        if form == "real-behind-symlink":
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        before = _snapshot(framework_root)
        with pytest.raises(BootstrapError) as exc:
            await init_project("proj", source=source)
        assert str(exc.value) == (
            f"{source} is the framework root: a framework build takes no --source; omit it"
        )
        assert _snapshot(framework_root) == before
        assert process_calls == []

    async def test_same_last_component_elsewhere_builds(self, tmp_path):
        source = tmp_path / "other" / "framework"
        _write(source / "scaffold" / "sat-profile" / "README.md", "x")
        assert (await _build_satellite(source)).is_dir()


class TestSatelliteRunFiles:
    async def test_hooks_installed_without_the_guard(
        self, template_dir, satellite
    ):
        hooks_dir = template_dir / ".claude"
        factory = json.loads((hooks_dir / "settings.json").read_text(encoding="utf-8"))
        expected = [c for c in _commands(factory) if "guard_shell.py" not in c[1]]
        assert len(expected) < len(_commands(factory))
        factory["hooks"]["Stop"].append(
            {"matcher": "Extra", "hooks": [{"command": "python3 guard_shell.py"}]}
        )
        _write(hooks_dir / "settings.json", json.dumps(factory))

        target = await _build_satellite(satellite)

        claude = target / ".claude"
        for filename in ("log_event.py", "fence.py"):
            assert (claude / filename).read_bytes() == (hooks_dir / filename).read_bytes()
        assert not (claude / "guard_shell.py").exists()
        written = (claude / "settings.json").read_text(encoding="utf-8")
        cleaned = json.loads(written)
        assert written == json.dumps(cleaned, indent=2) + "\n"
        assert _commands(cleaned) == expected
        assert list(cleaned["hooks"]) == list(factory["hooks"])
        assert all(e.get("matcher") != "Extra" for e in cleaned["hooks"]["Stop"])

    async def test_emptied_entries_and_events_are_removed(self, template_dir, satellite):
        guard = {"command": "python3 guard_shell.py"}
        _write(
            template_dir / ".claude" / "settings.json",
            json.dumps(
                {
                    "hooks": {
                        "Keep": [{"hooks": [{"command": "keep"}, guard]}],
                        "OnlyGuard": [{"hooks": [guard]}],
                    }
                }
            ),
        )
        target = await _build_satellite(satellite)
        settings = (target / ".claude" / "settings.json").read_text(encoding="utf-8")
        assert json.loads(settings) == {
            "hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}
        }

    @pytest.mark.parametrize("missing", ["all", "fence.py", "log_event.py", "settings.json"])
    async def test_incomplete_hook_source_installs_nothing(
        self, template_dir, satellite, bootstrap_log, missing
    ):
        hooks_dir = template_dir / ".claude"
        if missing == "all":
            shutil.rmtree(hooks_dir)
        else:
            (hooks_dir / missing).unlink()
        target = await _build_satellite(satellite)
        assert not (target / ".claude").exists()
        assert [r.getMessage() for r in bootstrap_log()] == [
            f"Event hook source absent, skipping: {hooks_dir}"
        ]

    async def test_factory_build_keeps_template_settings(self, template_dir):
        target = await init_project("proj")
        assert (target / ".claude" / "settings.json").read_bytes() == (
            template_dir / ".claude" / "settings.json"
        ).read_bytes()
        assert not (target / ".ai").exists()

    async def test_source_record_is_absolute(self, satellite, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        target = await init_project("proj", template="sat-profile", source="satellite")
        assert (target / ".ai" / "source_root").read_text(encoding="utf-8") == (
            f"{satellite.resolve()}\n"
        )


# --- Phases 5 and 6 -----------------------------------------------------------


class TestPhase5EnvFile:
    async def test_env_file_is_empty_regular_file(self):
        env_file = (await init_project("proj")) / ".env"
        assert env_file.is_file()
        assert env_file.stat().st_size == 0


class TestPhase6GitInit:
    async def test_git_init_is_the_only_subprocess(self, process_calls):
        target = await init_project("proj")
        assert [args for args, _ in process_calls] == [("git", "init")]
        kwargs = process_calls[0][1]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["cwd"] == str(target)
        assert (target / ".git").is_dir()

    async def test_git_init_failure(self, framework_root, monkeypatch):
        proc = MagicMock(returncode=128)
        proc.communicate = AsyncMock(return_value=(b"", b"fatal: boom\n"))
        monkeypatch.setattr(
            bootstrap.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)
        )
        with pytest.raises(BootstrapError) as exc:
            await init_project("proj")
        target_dir = framework_root / "data" / "proj"
        assert str(exc.value) == f"git init failed in {target_dir} (exit 128): fatal: boom"

    async def test_init_project_logs_only_the_registered_info_lines(
        self, satellite, template_dir, bootstrap_log
    ):
        await init_project("clean")
        assert bootstrap_log() == []

        shutil.rmtree(template_dir / ".claude")
        shutil.rmtree(satellite / "blueprints")
        await init_project("proj", template="absent", source=str(satellite))
        assert [(r.levelno, r.msg) for r in bootstrap_log()] == [
            (logging.INFO, "Template subdirectory absent, creating bare project: %s"),
            (logging.INFO, "Replication source absent, skipping: %s"),
            (logging.INFO, "Event hook source absent, skipping: %s"),
        ]


# --- Namespace packages and root configuration --------------------------------


@pytest.mark.parametrize(
    "relative",
    [
        "modules/core/src/app/__init__.py",
        "modules/orchestrator/src/app/__init__.py",
        "scaffold/epoch-framework/modules/core/src/app/__init__.py",
        "scaffold/epoch-framework/modules/orchestrator/src/app/__init__.py",
    ],
)
def test_namespace_package_extends_path(relative):
    body = ast.parse((REPO_ROOT / relative).read_text(encoding="utf-8")).body
    statements = {ast.dump(node) for node in body}
    expected = ast.parse(
        "from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)\n"
    ).body
    assert {ast.dump(node) for node in expected} <= statements


def test_root_pytest_ini_pythonpath():
    lines = (REPO_ROOT / "pytest.ini").read_text(encoding="utf-8").splitlines()
    assert (
        "pythonpath = modules/core/src modules/orchestrator/src modules/orchestrator" in lines
    )


# --- Target runtime -----------------------------------------------------------

GUARD_TAIL = (
    ". Copy .env.example to .env and set that value. It is the HOST_PROJECT_ROOT the "
    "target container receives in its own environment via `env_file`, and the one a "
    "manual `docker compose` run from the target directory interpolates into the "
    "volume paths."
)
MISSING = "Target .env file is missing"
UNSET = "Target .env file does not set HOST_PROJECT_ROOT"
NO_HOST_ROOT = (
    "HOST_PROJECT_ROOT environment variable is required to translate container paths "
    "for the Docker daemon."
)
COMPOSE_ARGV = ("docker", "compose", "up", "-d", "--build")
POLL_ARGV = ("docker", "ps", "--filter", "name=demo-delta", "--format", "{{.Status}}")


def _guard_message(problem: str, root: Path, host_root: Path | None = None) -> str:
    return (
        f"{problem}: {root / '.env'}. Target '{root.name}' must set HOST_PROJECT_ROOT "
        f"to its own host-absolute root, exactly: {host_root or root}{GUARD_TAIL}"
    )


def _elsewhere(value: object) -> str:
    return f"Target .env sets HOST_PROJECT_ROOT to {value}, which is not this target's own root"


class FakeDocker:
    """Stand in for ``create_subprocess_exec``; each result is (code, out, err)."""

    def __init__(self):
        self.calls: list[tuple[tuple, dict]] = []
        self.compose = (0, b"", b"")
        self.poll = (0, b"Up 3 seconds\n", b"")

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        code, out, err = self.compose if args[:2] == ("docker", "compose") else self.poll
        proc = MagicMock(returncode=code)
        proc.communicate = AsyncMock(return_value=(out, err))
        return proc

    def named(self, command: str) -> list[tuple[tuple, dict]]:
        return [call for call in self.calls if call[0][1] == command]


@pytest.fixture
def docker(monkeypatch) -> FakeDocker:
    fake = FakeDocker()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake)
    return fake


@pytest.fixture
def sleeps(monkeypatch) -> AsyncMock:
    fake = AsyncMock()
    monkeypatch.setattr(bootstrap.asyncio, "sleep", fake)
    return fake


@pytest.fixture
def target(tmp_path, monkeypatch, docker, sleeps) -> Path:
    """A valid host-side target whose directory name differs from its compose name."""
    _patch_exists(monkeypatch, "/.dockerenv", False)
    root = (tmp_path / "targets" / "demo-target").resolve()
    _write(root / "docker-compose.yml", "name: demo\nservices:\n  delta:\n    image: x\n")
    _write(root / ".env", f"HOST_PROJECT_ROOT={root}\n")
    return root


@pytest.fixture
def app_target(target, monkeypatch) -> Path:
    """Make ``target`` report ``/app/data/<name>``; its files stay under tmp_path."""
    app_root = Path("/app/data") / target.name
    real_resolve, real_stat, real_open = Path.resolve, Path.stat, Path.open

    def on_disk(path):
        if path.is_relative_to(app_root):
            return target / path.relative_to(app_root)
        return path

    def fake_resolve(self, strict=False):
        if self in (target, app_root):
            return app_root
        return real_resolve(self, strict=strict)

    def fake_stat(self, *args, **kwargs):
        return real_stat(on_disk(self), *args, **kwargs)

    def fake_open(self, *args, **kwargs):
        return real_open(on_disk(self), *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(Path, "open", fake_open)
    monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
    _write(target / ".env", f"HOST_PROJECT_ROOT=/host/root/data/{target.name}\n")
    return target


class TestRuntimeContextDetection:
    def test_socket_env_vars_do_not_count(self, monkeypatch):
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        _patch_exists(monkeypatch, "/.dockerenv", False)
        assert bootstrap._is_running_in_container() is False


class TestReadProjectName:
    async def test_absent_compose_raises_file_not_found(self, target, docker):
        (target / "docker-compose.yml").unlink()
        with pytest.raises(FileNotFoundError):
            await bootstrap.start_target_runtime(target)
        assert docker.calls == []

    def test_whitespace_name_is_rejected(self, tmp_path):
        path = _write(tmp_path / "docker-compose.yml", 'name: "   "\n')
        with pytest.raises(BootstrapError) as exc:
            bootstrap._read_project_name(path)
        assert str(exc.value) == (
            f"Compose file at {path} does not contain a string `name:` field; got: '   '"
        )

    @pytest.mark.parametrize(
        "text", ["name: 5\n", "- a\n- b\n", "scalar\n", "services: {}\n", ""]
    )
    def test_non_string_name_is_rejected(self, tmp_path, text):
        path = _write(tmp_path / "docker-compose.yml", text)
        with pytest.raises(BootstrapError) as exc:
            bootstrap._read_project_name(path)
        assert re.fullmatch(
            r"Compose file at .* does not contain a string `name:` field; got: .*",
            str(exc.value),
        )

    def test_name_is_stripped(self, tmp_path):
        path = _write(tmp_path / "docker-compose.yml", 'name: " demo "\n')
        assert bootstrap._read_project_name(path) == "demo"


class TestParseEnvFile:
    def test_matching_quotes_lose_one_layer(self, tmp_path):
        text = "\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\nM='x\"\nN=\"'z'\"\n"
        assert bootstrap._parse_env_file(_write(tmp_path / ".env", text)) == {
            "A": "b=c",
            "Q": "x",
            "D": "y",
            "M": "'x\"",
            "N": "'z'",
        }

    def test_single_quote_character_is_kept(self, tmp_path):
        assert bootstrap._parse_env_file(_write(tmp_path / ".env", "K='\n")) == {"K": "'"}

    def test_later_empty_declaration_overwrites(self, tmp_path):
        assert bootstrap._parse_env_file(_write(tmp_path / ".env", "K=a\nK=\n")) == {"K": ""}


class TestEnvMountGuard:
    async def _refused(self, target: Path, docker: FakeDocker) -> str:
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert docker.calls == []
        return str(exc.value)

    async def test_missing_env_raises_before_compose(self, target, docker):
        (target / ".env").unlink()
        assert await self._refused(target, docker) == _guard_message(MISSING, target)

    async def test_directory_at_env_is_reported_missing(self, target, docker):
        (target / ".env").unlink()
        (target / ".env").mkdir()
        assert await self._refused(target, docker) == _guard_message(MISSING, target)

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
    async def test_unset_host_root_raises_before_compose(self, target, docker, content):
        _write(target / ".env", content)
        assert await self._refused(target, docker) == _guard_message(UNSET, target)

    async def test_later_empty_declaration_wins(self, target, docker):
        _write(target / ".env", f"HOST_PROJECT_ROOT={target}\nHOST_PROJECT_ROOT=\n")
        assert await self._refused(target, docker) == _guard_message(UNSET, target)

    async def test_wrong_basename_raises_before_compose(self, target, docker):
        wrong = target.parent / "other"
        _write(target / ".env", f"HOST_PROJECT_ROOT={wrong}\n")
        assert await self._refused(target, docker) == _guard_message(_elsewhere(wrong), target)

    async def test_right_basename_wrong_prefix_raises_before_compose(self, target, docker):
        wrong = Path("/elsewhere") / target.name
        _write(target / ".env", f"HOST_PROJECT_ROOT={wrong}\n")
        assert await self._refused(target, docker) == _guard_message(_elsewhere(wrong), target)

    async def test_quoted_own_root_is_accepted(self, target, docker):
        _write(target / ".env", f'HOST_PROJECT_ROOT="{target}"\n')
        await bootstrap.start_target_runtime(target)
        assert len(docker.named("compose")) == 1


class TestTranslateToHostPath:
    @pytest.mark.parametrize("path", ["/application/p", "/elsewhere/p"])
    def test_other_paths_pass_through_without_the_variable(self, monkeypatch, path):
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        assert bootstrap._translate_to_host_path(Path(path)) == Path(path)

    def test_app_path_is_rebased(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/app/data/x")) == Path(
            "/host/root/data/x"
        )

    @pytest.mark.parametrize("value", [None, ""])
    def test_app_path_needs_the_variable(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("HOST_PROJECT_ROOT", value)
        with pytest.raises(BootstrapError) as exc:
            bootstrap._translate_to_host_path(Path("/app/data/x"))
        assert str(exc.value) == NO_HOST_ROOT


class TestComposeExecution:
    async def test_argv(self, target, docker):
        """About argv only: the host root travels in ``env=``, which stays."""
        await bootstrap.start_target_runtime(target)
        assert [args for args, _ in docker.named("compose")] == [COMPOSE_ARGV]
        assert docker.calls[0][0] == COMPOSE_ARGV

    async def test_streams_and_cwd(self, target, docker):
        await bootstrap.start_target_runtime(target)
        kwargs = docker.named("compose")[0][1]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["stderr"] == subprocess.PIPE
        assert isinstance(kwargs["cwd"], str)
        assert kwargs["cwd"] == str(target)

    async def test_relative_path_is_resolved(self, target, docker, monkeypatch):
        monkeypatch.chdir(target.parent)
        await bootstrap.start_target_runtime(Path(target.name))
        assert docker.named("compose")[0][1]["cwd"] == str(target)

    async def test_decoy_host_root_replaced_by_target_root(
        self, target, docker, monkeypatch
    ):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/framework")
        await bootstrap.start_target_runtime(target)
        assert docker.named("compose")[0][1]["env"]["HOST_PROJECT_ROOT"] == str(target)

    async def test_unrelated_env_var_survives(self, target, docker, monkeypatch):
        monkeypatch.setenv("DELTA_UNRELATED", "kept")
        await bootstrap.start_target_runtime(target)
        assert docker.named("compose")[0][1]["env"]["DELTA_UNRELATED"] == "kept"

    async def test_files_byte_identical_after_call(self, target, docker):
        before = _snapshot(target)
        await bootstrap.start_target_runtime(target)
        assert _snapshot(target) == before

    async def test_compose_failure_raises_with_decoded_stderr(self, target, docker):
        docker.compose = (17, b"", b"  boom \xff failure\n")
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == (
            "`docker compose up` failed (exit 17): boom \N{REPLACEMENT CHARACTER} failure"
        )
        assert docker.named("ps") == []


class TestContextAwareCwd:
    async def test_host_side_uses_translated_path(self, app_target, docker):
        await bootstrap.start_target_runtime(app_target)
        kwargs = docker.named("compose")[0][1]
        assert kwargs["cwd"] == f"/host/root/data/{app_target.name}"
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == f"/host/root/data/{app_target.name}"

    async def test_in_container_app_path_env_carries_host_root(
        self, app_target, docker, monkeypatch
    ):
        _patch_exists(monkeypatch, "/.dockerenv", True)
        await bootstrap.start_target_runtime(app_target)
        kwargs = docker.named("compose")[0][1]
        assert kwargs["cwd"] == f"/app/data/{app_target.name}"
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == f"/host/root/data/{app_target.name}"


class TestHealthCheck:
    TIMEOUT = "Container demo-delta did not report an 'Up' status after 30 attempts."

    async def test_immediate_up_logs_and_returns(
        self, target, docker, sleeps, bootstrap_log
    ):
        assert await bootstrap.start_target_runtime(target) is None
        assert [(r.levelno, r.msg, r.getMessage()) for r in bootstrap_log()] == [
            (
                logging.INFO,
                "Target container %s-delta is up.",
                "Target container demo-delta is up.",
            )
        ]
        assert len(docker.named("ps")) == 1
        sleeps.assert_not_awaited()

    async def test_poll_arguments(self, target, docker):
        await bootstrap.start_target_runtime(target)
        args, kwargs = docker.named("ps")[0]
        assert args == POLL_ARGV
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["stderr"] == subprocess.PIPE

    async def test_success_decided_on_stdout_alone(self, target, docker):
        docker.poll = (1, b"Up 2 seconds\n", b"some error")
        await bootstrap.start_target_runtime(target)
        assert len(docker.named("ps")) == 1

    async def test_up_on_stderr_only_times_out(self, target, docker, sleeps):
        docker.poll = (0, b"Exited (0)\n", b"Up")
        with pytest.raises(TimeoutError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == self.TIMEOUT
        assert len(docker.named("ps")) == 30
        assert [call.args for call in sleeps.await_args_list] == [(2,)] * 30
