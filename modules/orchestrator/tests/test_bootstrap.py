"""Scaffold template verification and bootstrap engine tests."""

import ast
import asyncio
import configparser
import contextlib
import json
import logging
import os
import posixpath
import re
import shutil
import signal
import sys
import time
import tomllib
from pathlib import Path, PurePosixPath

import pytest
import yaml

import app.orchestrator.bootstrap as bootstrap

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REPO_ROOT / "scaffold" / "epoch-framework"
PLACEHOLDER = "{{PROJECT_NAME}}"
PERSONA_SENTENCE = "You are the **Claude Coding Agent**"
LOGGER_NAME = "app.orchestrator.bootstrap"

GOOD_COMPOSE = 'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:\n    image: x\n'
NO_DELTA_COMPOSE = 'name: "{{PROJECT_NAME}}"\n\nservices:\n  other:\n    image: x\n'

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

PYPROJECTS = [
    "pyproject.toml",
    "modules/core/pyproject.toml",
    "modules/orchestrator/pyproject.toml",
]


def _write(root: Path, relative: str, content: str | bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def _use_shipped_template(framework_root: Path) -> Path:
    destination = framework_root / "scaffold" / "epoch-framework"
    shutil.rmtree(destination)
    shutil.copytree(TEMPLATE, destination, ignore=shutil.ignore_patterns("__pycache__"))
    return destination


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch) -> Path:
    """A throwaway framework root, so that no test writes under the real one."""
    root = tmp_path / "framework"
    _write(root, "scaffold/epoch-framework/docker-compose.yml", GOOD_COMPOSE)
    _write(root, "blueprints/personas/CLAUDE_CODING_AGENT.md", PERSONA_SENTENCE + "\n")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


@pytest.fixture
def template_dir(framework_root) -> Path:
    return framework_root / "scaffold" / "epoch-framework"


@pytest.fixture
def subprocess_calls(monkeypatch) -> list[tuple[tuple, dict]]:
    calls = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*argv, **kwargs):
        calls.append((argv, kwargs))
        return await real_exec(*argv, **kwargs)

    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", spy)
    return calls


# --- Scaffold template verification -----------------------------------------


def _compose() -> dict:
    return yaml.safe_load((TEMPLATE / "docker-compose.yml").read_text("utf-8"))


def _delta() -> dict:
    return _compose()["services"]["delta"]


def _ini(path: Path) -> configparser.SectionProxy:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(path.read_text("utf-8"))
    return parser["pytest"]


def _toml(relative: str) -> dict:
    return tomllib.loads((TEMPLATE / relative).read_text("utf-8"))


def _code_lines(relative: str) -> list[str]:
    lines = (TEMPLATE / relative).read_text("utf-8").splitlines()
    return [line for line in lines if not line.lstrip().startswith("#")]


def _forbidden_copy_lines(lines: list[str]) -> list[str]:
    """COPY/ADD instructions naming `blueprints` or a `data/` path as a source."""
    joined = re.sub(r"\\\n", " ", "\n".join(lines)).split("\n")
    found = []
    for line in joined:
        parts = line.split(maxsplit=1)
        if len(parts) < 2 or parts[0].upper() not in ("COPY", "ADD"):
            continue
        arguments = parts[1].split()
        while arguments and arguments[0].startswith("--"):
            arguments.pop(0)
        rest = " ".join(arguments)
        if rest.startswith("["):
            arguments = json.loads(rest)
        for source in arguments[:-1]:
            names = [p for p in PurePosixPath(source).parts if p != "/"]
            if names and (names[0] == "data" or "blueprints" in names):
                found.append(line)
                break
    return found


@pytest.mark.parametrize("relative", TEMPLATE_FILES)
def test_required_template_file_exists(relative):
    assert len(TEMPLATE_FILES) == 25
    assert (TEMPLATE / relative).is_file()


def test_b01_project_name_only_in_name_field_service_is_delta():
    text = (TEMPLATE / "docker-compose.yml").read_text("utf-8")

    assert text.count(PLACEHOLDER) == 1
    [line] = [line for line in text.splitlines() if PLACEHOLDER in line]
    assert line.startswith("name:")
    assert _compose()["name"] == PLACEHOLDER
    assert set(_compose()["services"]) == {"delta"}


def test_template_compose_has_no_container_name():
    assert "container_name" not in _delta()


def test_template_compose_binds_all_canonical_mounts():
    canonical = {
        "${HOST_PROJECT_ROOT}/modules:/app/modules",
        "${HOST_PROJECT_ROOT}/pytest.ini:/app/pytest.ini",
        "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro",
        "${HOST_PROJECT_ROOT}/.ai:/app/.ai",
        "${HOST_PROJECT_ROOT}/blueprints:/app/blueprints",
        "${HOST_PROJECT_ROOT}/scaffold:/app/scaffold",
        "${HOST_PROJECT_ROOT}/data:/app/data",
    }

    assert canonical <= set(_delta()["volumes"])


def test_template_compose_mounts_docker_socket_and_no_other_outside_root():
    socket_mount = "/var/run/docker.sock:/var/run/docker.sock"
    volumes = _delta()["volumes"]

    assert socket_mount in volumes
    for volume in volumes:
        if volume != socket_mount:
            assert volume.startswith("${HOST_PROJECT_ROOT}/"), volume
    assert "{{PROJECT_ROOT}}" not in (TEMPLATE / "docker-compose.yml").read_text("utf-8")


def test_template_compose_loads_env_file():
    assert ".env" in _delta()["env_file"]


def test_template_compose_attaches_delta_to_bridge_network():
    assert _compose()["networks"]["delta_network"]["driver"] == "bridge"
    assert "delta_network" in _delta()["networks"]


def test_template_compose_environment():
    assert {
        "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src"
        ":/app/modules/orchestrator",
        "DELTA_BLUEPRINTS_DIR=/app/blueprints",
        "PYTHONUNBUFFERED=1",
    } <= set(_delta()["environment"])


def test_template_compose_command():
    assert _delta()["command"] == "tail -f /dev/null"


def test_template_compose_init():
    assert _delta()["init"] is True


def test_template_dockerfile_never_copies_blueprints_or_data():
    lines = (TEMPLATE / "Dockerfile").read_text("utf-8").splitlines()

    assert _forbidden_copy_lines(lines) == []


@pytest.mark.parametrize(
    "decoy",
    [
        "COPY --chown=x blueprints/ /app/blueprints",
        "ADD blueprints/ /app/blueprints",
        "COPY ./data/ /app/data",
    ],
)
def test_forbidden_copy_check_reports_exactly_the_decoy(decoy):
    lines = (TEMPLATE / "Dockerfile").read_text("utf-8").splitlines()

    assert _forbidden_copy_lines([*lines, decoy]) == [decoy]


def test_template_dockerfile_workdir_is_app_at_every_modules_copy():
    workdir = "/"
    seen = []
    for line in (TEMPLATE / "Dockerfile").read_text("utf-8").splitlines():
        if line.startswith("WORKDIR "):
            workdir = posixpath.join(workdir, line.split()[1])
        elif line.startswith("COPY modules/"):
            seen.append(workdir)

    assert seen == ["/app", "/app", "/app"]


def test_template_pytest_ini_settings():
    section = _ini(TEMPLATE / "pytest.ini")

    assert section["asyncio_mode"] == "auto"
    assert section["asyncio_default_fixture_loop_scope"] == "function"
    assert section["filterwarnings"] == "error"


def test_template_root_pyproject_tables():
    data = _toml("pyproject.toml")

    assert isinstance(data["project"], dict)
    assert data["tool"]["poetry"]["packages"]
    assert data["tool"]["poetry"]["group"]["dev"]["dependencies"]


@pytest.mark.parametrize("module", ["core", "orchestrator"])
def test_template_module_pyproject_packages(module):
    data = _toml(f"modules/{module}/pyproject.toml")

    assert data["tool"]["poetry"]["packages"] == [{"include": "app", "from": "src"}]


@pytest.mark.parametrize("relative", PYPROJECTS)
def test_template_pytest_asyncio_floor(relative):
    spec = _toml(relative)["tool"]["poetry"]["group"]["dev"]["dependencies"][
        "pytest-asyncio"
    ]
    major, minor = re.search(r"(\d+)\.(\d+)", spec).groups()

    assert (int(major), int(minor)) >= (0, 24)


@pytest.mark.parametrize("module", ["core", "orchestrator"])
def test_template_module_lock_equals_framework_lock(module):
    relative = f"modules/{module}/poetry.lock"

    assert (TEMPLATE / relative).read_bytes() == (REPO_ROOT / relative).read_bytes()


def test_template_gitignore_keeps_locks_and_ignores_env():
    lines = _code_lines(".gitignore")

    assert not [line for line in lines if "poetry.lock" in line]
    assert ".env" in lines


def test_template_claude_directory():
    for name in ("settings.json", "log_event.py", "guard_shell.py", "fence.py"):
        assert (TEMPLATE / ".claude" / name).is_file(), name


# --- Namespace packages and root test configuration -------------------------


@pytest.mark.parametrize(
    "path",
    [
        REPO_ROOT / "modules/core/src/app/__init__.py",
        REPO_ROOT / "modules/orchestrator/src/app/__init__.py",
        TEMPLATE / "modules/core/src/app/__init__.py",
        TEMPLATE / "modules/orchestrator/src/app/__init__.py",
    ],
    ids=["core", "orchestrator", "template-core", "template-orchestrator"],
)
def test_namespace_init_extends_path(path):
    body = [ast.dump(node) for node in ast.parse(path.read_text("utf-8")).body]

    for statement in (
        "from pkgutil import extend_path",
        "__path__ = extend_path(__path__, __name__)",
    ):
        assert ast.dump(ast.parse(statement).body[0]) in body


def test_root_pytest_ini_pythonpath():
    assert _ini(REPO_ROOT / "pytest.ini")["pythonpath"] == (
        "modules/core/src modules/orchestrator/src modules/orchestrator"
    )


# --- AST guards -------------------------------------------------------------


def _bootstrap_tree() -> ast.Module:
    return ast.parse(Path(bootstrap.__file__).read_text("utf-8"))


def _top_level_imports() -> list[str]:
    names = []
    for node in _bootstrap_tree().body:
        if isinstance(node, ast.Import):
            names += [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append((node.module or "").split(".")[0])
    return names


class TestNoModuleLevelYaml:
    def test_no_module_level_yaml_import(self):
        assert "yaml" not in _top_level_imports()

    def test_module_level_imports_are_standard_library(self):
        assert set(_top_level_imports()) <= sys.stdlib_module_names

    async def test_copytree_oserror_propagates_unwrapped(self, monkeypatch):
        failure = OSError("disk full")

        def explode(*args, **kwargs):
            raise failure

        monkeypatch.setattr(bootstrap.shutil, "copytree", explode)

        with pytest.raises(OSError) as raised:
            await bootstrap.init_project("proj")

        assert raised.value is failure


class TestContainerDetection:
    def test_single_module_level_definition(self):
        tree = _bootstrap_tree()
        definitions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_is_running_in_container"
        ]

        assert len(definitions) == 1
        assert definitions[0] in tree.body

    @pytest.mark.parametrize("present", [True, False])
    def test_probes_dockerenv(self, monkeypatch, present):
        probed = []

        def fake_exists(self, *args, **kwargs):
            probed.append(str(self))
            return present

        monkeypatch.setattr(Path, "exists", fake_exists)
        result = bootstrap._is_running_in_container()
        monkeypatch.undo()

        assert result is present
        assert probed == ["/.dockerenv"]


# --- _framework_root() ------------------------------------------------------


def _fake_app(monkeypatch, *, present: bool) -> None:
    real_exists = Path.exists

    def fake_exists(self, *args, **kwargs):
        if str(self) == "/app":
            return present
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)


class TestFrameworkRoot:
    def test_env_var_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "custom"))

        assert bootstrap._framework_root() == tmp_path / "custom"

    def test_app_used_when_env_unset_and_app_exists(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.chdir(tmp_path)
        _fake_app(monkeypatch, present=True)

        assert bootstrap._framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.chdir(tmp_path)
        _fake_app(monkeypatch, present=False)

        assert bootstrap._framework_root() == tmp_path.resolve()

    def test_empty_env_var_falls_through(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        _fake_app(monkeypatch, present=True)

        assert bootstrap._framework_root() == Path("/app")

    async def test_init_project_reads_root_through_helper(
        self, framework_root, monkeypatch
    ):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(bootstrap, "_framework_root", lambda: framework_root)

        result = await bootstrap.init_project("proj")

        assert result == framework_root / "data" / "proj"
        assert result.is_dir()


# --- Phase 1: validation ----------------------------------------------------


class TestValidation:
    async def test_validation_does_not_parse_yaml(self, framework_root, monkeypatch):
        class ExplodingYaml:
            def __getattr__(self, name):
                raise AssertionError(f"yaml.{name} used during init_project")

        with monkeypatch.context() as patched:
            patched.setitem(sys.modules, "yaml", ExplodingYaml())
            result = await bootstrap.init_project("proj")

        assert result == framework_root / "data" / "proj"

    @pytest.mark.parametrize(
        "compose",
        [
            "services:  # comment\n  delta:\n    image: x\n",
            "services:\n# comment\n  delta:\n    image: x\n",
            "services:\n\n  other:\n    image: x\n  delta:\n",
        ],
        ids=["trailing-comment", "column-0-comment", "second-service"],
    )
    async def test_accepts(self, template_dir, compose):
        _write(template_dir, "docker-compose.yml", compose)

        assert (await bootstrap.init_project("proj")).is_dir()

    async def test_accepts_services_with_trailing_comment(self, template_dir):
        _write(template_dir, "docker-compose.yml", "services:  # comment\n  delta:\n")

        assert (await bootstrap.init_project("proj")).is_dir()

    @pytest.mark.parametrize(
        "compose",
        [
            "x:\n  services:\n    delta:\n",
            "services:\n  delta-db:\n    image: x\n",
            "services:\n  app:\n    image: x\nnetworks:\n  delta:\n",
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:  # c\n    image: x\n',
            'services:\n  delta:\n    image: "{{PROJECT_NAME}}"\n',
            NO_DELTA_COMPOSE,
        ],
        ids=[
            "indented-services",
            "delta-db-only",
            "delta-under-networks",
            "delta-trailing-comment",
            "placeholder-off-name-line",
            "no-delta",
        ],
    )
    async def test_rejects_and_creates_nothing(
        self, framework_root, template_dir, subprocess_calls, compose
    ):
        _write(template_dir, "docker-compose.yml", compose)

        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")

        assert not (framework_root / "data").exists()
        assert subprocess_calls == []

    async def test_missing_compose_without_source_is_rejected(
        self, framework_root, template_dir
    ):
        (template_dir / "docker-compose.yml").unlink()

        with pytest.raises(bootstrap.BlueprintValidationError):
            await bootstrap.init_project("proj")

        assert not (framework_root / "data").exists()

    async def test_shipped_template_bootstraps(self, framework_root):
        _use_shipped_template(framework_root)

        target = await bootstrap.init_project("proj")

        compose = (target / "docker-compose.yml").read_text("utf-8")
        assert 'name: "proj"' in compose
        assert PLACEHOLDER not in compose
        survivors = [
            path.relative_to(target).as_posix()
            for path in target.rglob("*")
            if path.is_file()
            and path.suffix in {".yml", ".yaml", ".toml", ".md"}
            and path.relative_to(target).parts[0]
            not in bootstrap._REPLICATED_ASSET_TREES
            and PLACEHOLDER.encode() in path.read_bytes()
        ]
        assert survivors == []


# --- Phase 2 and Phase 5 ----------------------------------------------------


class TestPhase2And5:
    @pytest.mark.parametrize("with_template", [True, False])
    async def test_existing_directory_is_refused(
        self, framework_root, template_dir, subprocess_calls, with_template
    ):
        if not with_template:
            shutil.rmtree(template_dir)
        existing = framework_root / "data" / "proj"
        existing.mkdir(parents=True)

        with pytest.raises(bootstrap.BootstrapError) as raised:
            await bootstrap.init_project("proj")

        assert str(raised.value) == f"Project directory already exists: {existing}"
        assert subprocess_calls == []
        assert list(existing.iterdir()) == []

    async def test_absent_template_creates_bare_project(
        self, framework_root, template_dir, caplog
    ):
        shutil.rmtree(template_dir)
        caplog.set_level(logging.INFO)

        target = await bootstrap.init_project("proj")

        assert target.is_dir()
        assert not (target / "docker-compose.yml").exists()
        assert (
            f"Template subdirectory absent, creating bare project: {template_dir}"
            in caplog.messages
        )

    async def test_env_file_is_empty(self, template_dir):
        _write(template_dir, ".env", "GOOGLE_API_KEY=probe")

        env_file = (await bootstrap.init_project("proj")) / ".env"

        assert env_file.is_file()
        assert env_file.stat().st_size == 0

    async def test_orchestrator_scripts_arrive(self, template_dir):
        for name in ("__init__.py", "__main__.py"):
            _write(template_dir, f"modules/orchestrator/scripts/{name}", '"""x"""\n')

        target = await bootstrap.init_project("proj")

        for name in ("__init__.py", "__main__.py"):
            assert (target / "modules/orchestrator/scripts" / name).is_file()


# --- Phase 3: identity templating -------------------------------------------


class TestPhase3Templating:
    async def test_replaces_exactly_the_suffix_set(self, template_dir):
        templated = ["root.yml", "a/b/deep.yaml", "project.toml", "sub/doc.md"]
        untouched = ["code.py", "notes.txt"]
        for relative in templated + untouched:
            _write(template_dir, relative, "x: {{PROJECT_NAME}}\n")

        target = await bootstrap.init_project("proj")

        for relative in templated:
            assert (target / relative).read_bytes() == b"x: proj\n", relative
        for relative in untouched:
            assert (target / relative).read_bytes() == b"x: {{PROJECT_NAME}}\n"

    async def test_preserves_bytes_and_line_endings(self, template_dir):
        _write(template_dir, "raw.md", b"\xff {{PROJECT_NAME}}\r\n")

        target = await bootstrap.init_project("proj")

        assert (target / "raw.md").read_bytes() == b"\xff proj\r\n"

    async def test_no_host_path_substitution(self, framework_root, monkeypatch):
        _use_shipped_template(framework_root)
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")

        target = await bootstrap.init_project("proj")

        compose = (target / "docker-compose.yml").read_text("utf-8")
        assert "/decoy/host/root" not in compose
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in compose

    def test_legacy_root_placeholder_is_gone(self):
        assert "{{PROJECT_ROOT}}" not in Path(bootstrap.__file__).read_text("utf-8")


# --- Phase 4: asset trees ---------------------------------------------------


class TestPhase4AssetTrees:
    async def test_unprescribed_subtrees_arrive(self, framework_root):
        _write(framework_root, "blueprints/nobody-named-this/x.txt", "x")

        target = await bootstrap.init_project("proj")

        assert (target / "blueprints/nobody-named-this/x.txt").read_text() == "x"

    async def test_every_tree_arrives(self, framework_root):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            _write(framework_root, f"{tree}/probe.txt", tree)

        target = await bootstrap.init_project("proj")

        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / "probe.txt").read_text() == tree

    async def test_named_paths_arrive(self):
        target = await bootstrap.init_project("proj")

        assert (target / "scaffold/epoch-framework/docker-compose.yml").is_file()

    async def test_placeholders_preserved_in_replicated_trees(self, framework_root):
        _write(framework_root, "scaffold/epoch-framework/README.md", "# " + PLACEHOLDER)

        target = await bootstrap.init_project("proj")

        assert (target / "README.md").read_text() == "# proj"
        replica = target / "scaffold/epoch-framework/README.md"
        assert replica.read_text() == "# " + PLACEHOLDER

    async def test_existing_destination_tree_is_replaced(
        self, framework_root, template_dir
    ):
        _write(template_dir, "blueprints/stale.txt", "stale")
        _write(framework_root, "blueprints/fresh.txt", "fresh")

        target = await bootstrap.init_project("proj")

        assert not (target / "blueprints/stale.txt").exists()
        assert (target / "blueprints/fresh.txt").read_text() == "fresh"

    async def test_missing_tree_is_skipped(self, framework_root, caplog):
        shutil.rmtree(framework_root / "blueprints")
        caplog.set_level(logging.INFO)

        target = await bootstrap.init_project("proj")

        assert not (target / "blueprints").exists()
        assert (target / "scaffold").is_dir()
        skips = [
            record.getMessage()
            for record in caplog.records
            if record.msg == "Replication source absent, skipping: %s"
        ]
        assert skips == [
            f"Replication source absent, skipping: {framework_root / 'blueprints'}"
        ]

    async def test_docs_do_not_travel(self, framework_root):
        _write(framework_root, "docs/guide.md", "guide")
        _write(framework_root, "README.md", "framework readme")

        target = await bootstrap.init_project("proj")

        assert not (target / "docs").exists()
        assert not (target / "README.md").exists()

    @pytest.mark.parametrize(
        "persona", ["CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"]
    )
    def test_engine_personas_cite_no_docs(self, persona):
        text = (REPO_ROOT / "blueprints" / "personas" / persona).read_text("utf-8")

        assert re.findall(r"docs/\S*\.md", text) == []


class TestPhase45Retired:
    async def test_target_claude_md_is_template_copy(self, framework_root):
        _use_shipped_template(framework_root)

        target = await bootstrap.init_project("proj")

        claude_md = (target / "CLAUDE.md").read_bytes()
        persona = target / "blueprints/personas/CLAUDE_CODING_AGENT.md"
        assert claude_md == (TEMPLATE / "CLAUDE.md").read_bytes()
        assert claude_md != persona.read_bytes()

    def test_framework_claude_md_is_general_project_file(self):
        claude_md = (REPO_ROOT / "CLAUDE.md").read_bytes()

        assert claude_md == (TEMPLATE / "CLAUDE.md").read_bytes()
        assert PERSONA_SENTENCE.encode() not in claude_md


# --- Satellite builds -------------------------------------------------------


@pytest.fixture
def satellite(tmp_path) -> Path:
    root = tmp_path / "satellite"
    _write(root, "scaffold/kit/README.md", "# {{PROJECT_NAME}}\n")
    _write(root, "blueprints/personas/CLAUDE_CODING_AGENT.md", "satellite persona\n")
    return root


def _seed_factory_hooks(framework_root: Path, settings: dict | None = None) -> Path:
    hook_dir = framework_root / "scaffold/epoch-framework/.claude"
    for name in ("settings.json", "log_event.py", "fence.py"):
        _write(hook_dir, name, (TEMPLATE / ".claude" / name).read_bytes())
    if settings is not None:
        _write(hook_dir, "settings.json", json.dumps(settings))
    return hook_dir


async def _build_satellite(satellite: Path, name: str = "proj") -> Path:
    return await bootstrap.init_project(name, template="kit", source=str(satellite))


def _commands(settings: dict) -> dict[str, list[str]]:
    return {
        event: [hook["command"] for entry in entries for hook in entry["hooks"]]
        for event, entries in settings["hooks"].items()
    }


class TestSatelliteSource:
    async def test_template_without_compose_builds(self, framework_root, satellite):
        _write(framework_root, "blueprints/factory-only.md", "factory")

        target = await _build_satellite(satellite)

        assert target == framework_root / "data" / "proj"
        assert (target / "README.md").read_text() == "# proj\n"
        persona = target / "blueprints/personas/CLAUDE_CODING_AGENT.md"
        assert persona.read_text() == "satellite persona\n"
        assert (target / "scaffold/kit/README.md").is_file()
        assert not (target / "blueprints/factory-only.md").exists()
        assert not (target / "scaffold/epoch-framework").exists()

    async def test_compose_without_delta_is_rejected(
        self, framework_root, satellite, subprocess_calls
    ):
        _write(satellite, "scaffold/kit/docker-compose.yml", NO_DELTA_COMPOSE)

        with pytest.raises(bootstrap.BlueprintValidationError):
            await _build_satellite(satellite)

        assert not (framework_root / "data").exists()
        assert subprocess_calls == []

    @pytest.mark.parametrize("kind", ["missing", "regular-file"])
    async def test_non_directory_source(
        self, tmp_path, framework_root, subprocess_calls, kind
    ):
        source = tmp_path / "not-a-dir"
        if kind == "regular-file":
            source.write_text("x")

        with pytest.raises(bootstrap.BootstrapError) as raised:
            await bootstrap.init_project("proj", source=str(source))

        assert str(raised.value) == f"Source root is not a directory: {source}"
        assert not (framework_root / "data").exists()
        assert subprocess_calls == []

    @pytest.mark.parametrize(
        "kind", ["direct", "symlink", "dot-dot", "root-is-symlink"]
    )
    async def test_framework_root_as_source_is_refused(
        self, tmp_path, framework_root, monkeypatch, subprocess_calls, kind
    ):
        link = tmp_path / "link"
        link.symlink_to(framework_root, target_is_directory=True)
        source = {
            "direct": framework_root,
            "symlink": link,
            "dot-dot": framework_root / ".." / framework_root.name,
            "root-is-symlink": framework_root,
        }[kind]
        if kind == "root-is-symlink":
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        before = _snapshot(framework_root)

        with pytest.raises(bootstrap.BootstrapError) as raised:
            await bootstrap.init_project("proj", source=str(source))

        assert str(raised.value) == (
            f"{source} is the framework root: a framework build takes no --source; "
            "omit it"
        )
        assert _snapshot(framework_root) == before
        assert subprocess_calls == []

    async def test_same_last_component_elsewhere_builds(self, tmp_path, framework_root):
        other = tmp_path / "elsewhere" / framework_root.name
        _write(other, "scaffold/kit/README.md", "x")

        assert (await _build_satellite(other)).is_dir()

    async def test_relative_source_is_recorded_resolved(
        self, tmp_path, satellite, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)

        target = await bootstrap.init_project("proj", template="kit", source="satellite")

        record = (target / ".ai" / "source_root").read_text("utf-8")
        assert record == f"{satellite.resolve()}\n"


class TestSatelliteHooks:
    async def test_installs_hooks_without_the_guard(self, framework_root, satellite):
        factory = json.loads((TEMPLATE / ".claude/settings.json").read_text("utf-8"))
        seeded = json.loads(json.dumps(factory))
        seeded["hooks"]["PreToolUse"].append(
            {
                "matcher": "Extra",
                "hooks": [{"type": "command", "command": "python3 guard_shell.py -x"}],
            }
        )
        hook_dir = _seed_factory_hooks(framework_root, seeded)

        target = await _build_satellite(satellite)

        for name in ("log_event.py", "fence.py"):
            assert (target / ".claude" / name).read_bytes() == (
                hook_dir / name
            ).read_bytes()
        assert not (target / ".claude/guard_shell.py").exists()
        text = (target / ".claude/settings.json").read_text("utf-8")
        written = json.loads(text)
        assert text == json.dumps(written, indent=2) + "\n"
        assert _commands(written) == {
            event: [c for c in commands if "guard_shell.py" not in c]
            for event, commands in _commands(factory).items()
        }
        assert "Extra" not in [e.get("matcher") for e in written["hooks"]["PreToolUse"]]

    @pytest.mark.parametrize(
        ("settings", "expected"),
        [
            (
                {
                    "hooks": {
                        "Keep": [
                            {
                                "hooks": [
                                    {"command": "keep"},
                                    {"command": "guard_shell.py"},
                                ]
                            }
                        ],
                        "OnlyGuard": [{"hooks": [{"command": "guard_shell.py"}]}],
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
        ids=["empty-event", "entry-without-hooks"],
    )
    async def test_prunes_empty_entries_and_events(
        self, framework_root, satellite, settings, expected
    ):
        _seed_factory_hooks(framework_root, settings)

        target = await _build_satellite(satellite)

        written = (target / ".claude/settings.json").read_text("utf-8")
        assert json.loads(written) == expected

    @pytest.mark.parametrize(
        "absent", ["settings.json", "log_event.py", "fence.py", "all"]
    )
    async def test_missing_hook_source_installs_nothing(
        self, framework_root, satellite, caplog, absent
    ):
        hook_dir = framework_root / "scaffold/epoch-framework/.claude"
        if absent != "all":
            _seed_factory_hooks(framework_root)
            (hook_dir / absent).unlink()
        caplog.set_level(logging.INFO)

        target = await _build_satellite(satellite)

        assert not (target / ".claude").exists()
        message = f"Event hook source absent, skipping: {hook_dir}"
        assert caplog.messages.count(message) == 1

    async def test_factory_build_changes_nothing(self, framework_root):
        _use_shipped_template(framework_root)

        target = await bootstrap.init_project("proj")

        assert (target / ".claude/settings.json").read_bytes() == (
            TEMPLATE / ".claude/settings.json"
        ).read_bytes()
        assert not (target / ".ai").exists()


# --- Phase 6: git, logging, return value ------------------------------------


class TestPhase6GitInit:
    async def test_git_init_is_the_only_subprocess(self, subprocess_calls):
        target = await bootstrap.init_project("proj")

        assert [argv for argv, _ in subprocess_calls] == [("git", "init")]
        kwargs = subprocess_calls[0][1]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["cwd"] == str(target)
        assert (target / ".git").is_dir()

    async def test_git_failure_message(self, framework_root, monkeypatch):
        class FailedProcess:
            returncode = 128

            async def communicate(self):
                return b"", b"fatal: boom\n"

        async def fake_exec(*argv, **kwargs):
            return FailedProcess()

        monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake_exec)

        with pytest.raises(bootstrap.BootstrapError) as raised:
            await bootstrap.init_project("proj")

        target_dir = framework_root / "data" / "proj"
        assert str(raised.value) == (
            f"git init failed in {target_dir} (exit 128): fatal: boom"
        )

    async def test_init_project_logs_only_the_registered_info_lines(
        self, tmp_path, framework_root, caplog
    ):
        caplog.set_level(logging.INFO)

        await bootstrap.init_project("complete")

        assert [r for r in caplog.records if r.levelno >= logging.INFO] == []

        sparse = tmp_path / "sparse"
        _write(sparse, "blueprints/x.txt", "x")
        await bootstrap.init_project("sparse", template="kit", source=str(sparse))

        records = [r for r in caplog.records if r.levelno >= logging.INFO]
        hook_dir = framework_root / "scaffold/epoch-framework/.claude"
        assert [r.getMessage() for r in records] == [
            "Template subdirectory absent, creating bare project: "
            f"{sparse / 'scaffold' / 'kit'}",
            f"Replication source absent, skipping: {sparse / 'scaffold'}",
            f"Event hook source absent, skipping: {hook_dir}",
        ]
        assert {(r.name, r.levelno) for r in records} == {(LOGGER_NAME, logging.INFO)}

    async def test_return_path_is_not_resolved(
        self, tmp_path, framework_root, monkeypatch
    ):
        link = tmp_path / "link"
        link.symlink_to(framework_root, target_is_directory=True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))

        result = await bootstrap.init_project("proj")

        assert result == link / "data" / "proj"


# --- Runtime integration: helpers -------------------------------------------

REAL_SLEEP = asyncio.sleep
ENV_TAIL = (
    ". Copy .env.example to .env and set that value. It is the HOST_PROJECT_ROOT "
    "the target container receives in its own environment via `env_file`, and the "
    "one a manual `docker compose` run from the target directory interpolates into "
    "the volume paths."
)
UNSET_PROBLEM = "Target .env file does not set HOST_PROJECT_ROOT"


def _guard_message(problem: str, root: Path, host_root: Path | None = None) -> str:
    return (
        f"{problem}: {root / '.env'}. Target '{root.name}' must set "
        "HOST_PROJECT_ROOT to its own host-absolute root, exactly: "
        f"{host_root or root}" + ENV_TAIL
    )


class FakeProcess:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    async def communicate(self):
        return self.stdout, self.stderr


class FakeDocker:
    """Stands in for `create_subprocess_exec`, so that no test runs `docker`."""

    def __init__(self):
        self.calls = []
        self.compose = FakeProcess()
        self.ps = FakeProcess(stdout=b"Up 1 second\n")

    async def __call__(self, *argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.compose if argv[1] == "compose" else self.ps

    def named(self, verb: str) -> list[tuple[tuple, dict]]:
        return [call for call in self.calls if call[0][1] == verb]


@pytest.fixture
def docker(monkeypatch) -> FakeDocker:
    fake = FakeDocker()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake)
    return fake


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    recorded = []

    async def fake_sleep(delay, *args, **kwargs):
        recorded.append(delay)

    monkeypatch.setattr(bootstrap.asyncio, "sleep", fake_sleep)
    return recorded


def _on_host(monkeypatch) -> None:
    monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: False)


def _in_container(monkeypatch) -> None:
    monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: True)


@pytest.fixture
def runtime_target(tmp_path) -> Path:
    root = (tmp_path / "m7-runtime-target").resolve()
    _write(root, "docker-compose.yml", 'name: "demo"\n')
    _write(root, ".env", f"HOST_PROJECT_ROOT={root}\n")
    return root


def _report_as_app_path(monkeypatch, real_root: Path) -> Path:
    """Make `real_root` resolve to `/app/data/<name>`, with its files readable there."""
    app_root = Path("/app/data") / real_root.name
    real_resolve, real_is_file = Path.resolve, Path.is_file
    real_read_text = Path.read_text

    def to_real(path):
        if path.is_relative_to(app_root):
            return real_root / path.relative_to(app_root)
        return path

    def fake_resolve(self, *args, **kwargs):
        if self in (real_root, app_root):
            return app_root
        return real_resolve(self, *args, **kwargs)

    def fake_is_file(self, *args, **kwargs):
        return real_is_file(to_real(self), *args, **kwargs)

    def fake_read_text(self, *args, **kwargs):
        return real_read_text(to_real(self), *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    monkeypatch.setattr(Path, "is_file", fake_is_file)
    monkeypatch.setattr(Path, "read_text", fake_read_text)
    return app_root


# --- Path translation, env parsing, compose name ----------------------------


class TestTranslateToHostPath:
    @pytest.mark.parametrize("path", ["/application/p", "/elsewhere/p", "/app"])
    def test_other_paths_pass_through(self, monkeypatch, path):
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)

        assert bootstrap._translate_to_host_path(Path(path)) == Path(path)

    @pytest.mark.parametrize("value", ["", None])
    def test_app_path_requires_host_root(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("HOST_PROJECT_ROOT", value)

        with pytest.raises(bootstrap.BootstrapError) as raised:
            bootstrap._translate_to_host_path(Path("/app/data/proj"))

        assert str(raised.value) == (
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )

    def test_app_path_is_translated(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")

        result = bootstrap._translate_to_host_path(Path("/app/data/proj"))

        assert result == Path("/host/root/data/proj")


class TestParseEnvFile:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\n"
                "M='x\"\nN=\"'z'\"\n",
                {"A": "b=c", "Q": "x", "D": "y", "M": "'x\"", "N": "'z'"},
            ),
            ("K='\n", {"K": "'"}),
            ("K=first\nK=\n", {"K": ""}),
        ],
        ids=["mixed", "single-quote-character", "later-empty-wins"],
    )
    def test_parses(self, tmp_path, text, expected):
        env_file = _write(tmp_path, ".env", text)

        assert bootstrap._parse_env_file(env_file) == expected


class TestReadProjectName:
    def test_name_is_stripped(self, tmp_path):
        compose = _write(tmp_path, "docker-compose.yml", 'name: " demo "\n')

        assert bootstrap._read_project_name(compose) == "demo"

    def test_blank_name_raises(self, tmp_path):
        compose = _write(tmp_path, "docker-compose.yml", 'name: "   "\n')

        with pytest.raises(bootstrap.BootstrapError) as raised:
            bootstrap._read_project_name(compose)

        assert str(raised.value).endswith("got: '   '")

    @pytest.mark.parametrize(
        "text",
        ["name: 5\n", "- a\n- b\n", "scalar\n", "services: {}\n", ""],
        ids=["int", "list", "scalar", "no-name", "empty-file"],
    )
    def test_non_string_name_raises(self, tmp_path, text):
        compose = _write(tmp_path, "docker-compose.yml", text)

        with pytest.raises(
            bootstrap.BootstrapError,
            match=r"Compose file at .* does not contain a string `name:` field; "
            r"got: .*",
        ):
            bootstrap._read_project_name(compose)

    async def test_missing_compose_file_is_not_wrapped(self, tmp_path, docker):
        with pytest.raises(FileNotFoundError):
            await bootstrap.start_target_runtime(tmp_path)

        assert docker.calls == []

    async def test_name_is_validated_before_env_guard(self, tmp_path, docker):
        _write(tmp_path, "docker-compose.yml", "services: {}\n")

        with pytest.raises(bootstrap.BootstrapError, match="Compose file at"):
            await bootstrap.start_target_runtime(tmp_path)

        assert docker.calls == []


class TestContainerDetectionIgnoresEnvironment:
    @pytest.mark.parametrize("present", [True, False])
    def test_env_vars_do_not_decide(self, monkeypatch, present):
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        real_exists = Path.exists

        def fake_exists(self, *args, **kwargs):
            if str(self) == "/.dockerenv":
                return present
            return real_exists(self, *args, **kwargs)

        monkeypatch.setattr(Path, "exists", fake_exists)

        assert bootstrap._is_running_in_container() is present


# --- .env mount guard -------------------------------------------------------


class TestEnvMountGuard:
    async def _refused(self, root: Path, docker: FakeDocker) -> str:
        with pytest.raises(bootstrap.BootstrapError) as raised:
            await bootstrap.start_target_runtime(root)
        assert docker.calls == []
        return str(raised.value)

    async def test_missing_env_raises_before_compose(
        self, runtime_target, docker, monkeypatch
    ):
        _on_host(monkeypatch)
        (runtime_target / ".env").unlink()

        message = await self._refused(runtime_target, docker)

        assert message == _guard_message("Target .env file is missing", runtime_target)

    async def test_directory_at_env_is_reported_missing(self, runtime_target, docker):
        (runtime_target / ".env").unlink()
        (runtime_target / ".env").mkdir()

        message = await self._refused(runtime_target, docker)

        assert message == _guard_message("Target .env file is missing", runtime_target)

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
        self, runtime_target, docker, content
    ):
        _write(runtime_target, ".env", content)

        message = await self._refused(runtime_target, docker)

        assert message == _guard_message(UNSET_PROBLEM, runtime_target)

    async def test_later_empty_declaration_wins(self, runtime_target, docker):
        _write(
            runtime_target,
            ".env",
            f"HOST_PROJECT_ROOT={runtime_target}\nHOST_PROJECT_ROOT=\n",
        )

        message = await self._refused(runtime_target, docker)

        assert message == _guard_message(UNSET_PROBLEM, runtime_target)

    @pytest.mark.parametrize("kind", ["other-last-part", "other-parent"])
    async def test_foreign_root_raises_before_compose(
        self, tmp_path, runtime_target, docker, kind
    ):
        foreign = {
            "other-last-part": runtime_target.parent / "framework",
            "other-parent": tmp_path / "elsewhere" / runtime_target.name,
        }[kind]
        _write(runtime_target, ".env", f"HOST_PROJECT_ROOT={foreign}\n")

        message = await self._refused(runtime_target, docker)

        assert message == _guard_message(
            f"Target .env sets HOST_PROJECT_ROOT to {foreign}, which is not this "
            "target's own root",
            runtime_target,
        )


# --- docker compose up ------------------------------------------------------


class TestComposeInvocation:
    async def test_streams_and_cwd_kwargs(self, runtime_target, docker):
        await bootstrap.start_target_runtime(runtime_target)

        [(_, kwargs)] = docker.named("compose")
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True
        assert isinstance(kwargs["cwd"], str)

    async def test_argv_carries_no_host_root(self, runtime_target, docker):
        """Concerns argv only: the root travels in `env=`, which must stay."""
        await bootstrap.start_target_runtime(runtime_target)

        [(argv, _)] = docker.named("compose")
        assert argv == ("docker", "compose", "up", "-d", "--build")

    async def test_decoy_host_root_replaced_by_target_root(
        self, runtime_target, docker, monkeypatch
    ):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")

        await bootstrap.start_target_runtime(runtime_target)

        [(_, kwargs)] = docker.named("compose")
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == str(runtime_target)

    async def test_unrelated_env_var_survives(
        self, runtime_target, docker, monkeypatch
    ):
        monkeypatch.setenv("M7_UNRELATED", "kept")

        await bootstrap.start_target_runtime(runtime_target)

        [(_, kwargs)] = docker.named("compose")
        assert kwargs["env"]["M7_UNRELATED"] == "kept"

    async def test_files_byte_identical_after_call(self, runtime_target, docker):
        _write(
            runtime_target,
            "docker-compose.yml",
            'name: "demo"\nservices:\n  delta:\n    volumes:\n'
            '      - "${HOST_PROJECT_ROOT}/modules:/app/modules"\n',
        )
        before = _snapshot(runtime_target)

        await bootstrap.start_target_runtime(runtime_target)

        assert _snapshot(runtime_target) == before

    @pytest.mark.parametrize("in_container", [True, False])
    async def test_app_path_env_and_cwd_per_context(
        self, runtime_target, docker, monkeypatch, in_container
    ):
        host_root = f"/host/root/data/{runtime_target.name}"
        _write(runtime_target, ".env", f"HOST_PROJECT_ROOT={host_root}\n")
        app_root = _report_as_app_path(monkeypatch, runtime_target)
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        (_in_container if in_container else _on_host)(monkeypatch)

        await bootstrap.start_target_runtime(runtime_target)

        [(_, kwargs)] = docker.named("compose")
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == host_root
        assert kwargs["cwd"] == (str(app_root) if in_container else host_root)

    async def test_compose_failure_raises_with_decoded_stderr(
        self, runtime_target, docker
    ):
        docker.compose = FakeProcess(returncode=17, stderr=b"  boom \xff failure\n")

        with pytest.raises(bootstrap.BootstrapError) as raised:
            await bootstrap.start_target_runtime(runtime_target)

        assert str(raised.value) == (
            "`docker compose up` failed (exit 17): boom "
            "\N{REPLACEMENT CHARACTER} failure"
        )
        assert docker.named("ps") == []


class TestContextAwareCwd:
    async def test_host_side_uses_translated_path(
        self, runtime_target, docker, monkeypatch
    ):
        host_root = f"/host/root/data/{runtime_target.name}"
        _write(runtime_target, ".env", f"HOST_PROJECT_ROOT={host_root}\n")
        _report_as_app_path(monkeypatch, runtime_target)
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        _on_host(monkeypatch)

        await bootstrap.start_target_runtime(runtime_target)

        [(_, kwargs)] = docker.named("compose")
        assert kwargs["cwd"] == host_root


# --- Health check polling ---------------------------------------------------


class TestHealthCheck:
    async def test_immediate_up_logs_and_returns(
        self, runtime_target, docker, sleeps, caplog
    ):
        caplog.set_level(logging.INFO)

        await bootstrap.start_target_runtime(runtime_target)

        assert [(r.name, r.levelno, r.msg, r.args) for r in caplog.records] == [
            (LOGGER_NAME, logging.INFO, "Target container %s-delta is up.", ("demo",))
        ]
        assert len(docker.named("ps")) == 1
        assert sleeps == []

    async def test_success_decided_on_stdout_alone(
        self, runtime_target, docker, sleeps
    ):
        docker.ps = FakeProcess(returncode=1, stdout=b"Up 3 seconds \xff\n")

        await bootstrap.start_target_runtime(runtime_target)

        assert len(docker.named("ps")) == 1

    async def test_up_on_stderr_is_not_success(self, runtime_target, docker, sleeps):
        docker.ps = FakeProcess(stdout=b"Exited (0)\n", stderr=b"Up")

        with pytest.raises(TimeoutError) as raised:
            await bootstrap.start_target_runtime(runtime_target)

        assert str(raised.value) == (
            "Container demo-delta did not report an 'Up' status after 30 attempts."
        )
        assert len(docker.named("ps")) == 30
        assert sleeps == [2] * 30

    async def test_poll_arguments(self, runtime_target, docker):
        await bootstrap.start_target_runtime(runtime_target)

        [(argv, kwargs)] = docker.named("ps")
        assert list(argv) == [
            "docker",
            "ps",
            "--filter",
            "name=demo-delta",
            "--format",
            "{{.Status}}",
        ]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True


# --- Bounded waits and process groups, on real child processes --------------


class StandIn:
    """Runs a shell script in place of each `docker` call, with the same kwargs."""

    def __init__(self, directory: Path, real_exec):
        self.directory = directory
        self.real_exec = real_exec
        self.scripts = {"compose": ["exit 0"], "ps": ["echo 'Up 1 second'"]}
        self.verbs = []
        self.prepare = lambda proc: None

    def hang(self, *, parent_exits: bool) -> str:
        """A script leaving a background grandchild that holds both pipes."""
        ending = "exit 0" if parent_exits else "wait"
        return f"sleep 30 & echo $! > '{self.directory}/grandchild'; {ending}"

    async def __call__(self, *argv, **kwargs):
        verb = argv[1]
        self.verbs.append(verb)
        script = self.scripts[verb].pop(0)
        proc = await self.real_exec("sh", "-c", script, **kwargs)
        self.prepare(proc)
        return proc

    async def grandchild(self) -> int:
        record = self.directory / "grandchild"
        for _ in range(200):
            if record.exists() and record.read_text().strip():
                return int(record.read_text())
            await REAL_SLEEP(0.01)
        raise AssertionError("the grandchild never started")

    async def assert_grandchild_dead(self) -> None:
        stat = Path(f"/proc/{await self.grandchild()}/stat")
        for _ in range(200):
            try:
                state = stat.read_text().rsplit(")", 1)[1].split()[0]
            except (FileNotFoundError, ProcessLookupError):
                return
            if state in ("Z", "X"):
                return
            await REAL_SLEEP(0.01)
        raise AssertionError("the grandchild is still running")


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    fake = StandIn(tmp_path, asyncio.create_subprocess_exec)
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", fake)
    yield fake
    # A failing test must not leave its grandchild running.
    record = tmp_path / "grandchild"
    if record.exists():
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(record.read_text()), signal.SIGKILL)


PARENT_EXITS = pytest.mark.parametrize(
    "parent_exits", [False, True], ids=["parent-waits", "parent-exited"]
)
COMPOSE_TIMEOUT_MESSAGE = "`docker compose up` did not finish within 0.3 seconds."


class TestBoundedProcesses:
    def test_bounds(self):
        assert bootstrap._COMPOSE_UP_TIMEOUT_SECONDS == 900
        assert bootstrap._DOCKER_PS_TIMEOUT_SECONDS == 10

    async def _compose_times_out(self, root, stand_in, monkeypatch) -> None:
        monkeypatch.setattr(bootstrap, "_COMPOSE_UP_TIMEOUT_SECONDS", 0.3)
        started = time.monotonic()

        with pytest.raises(bootstrap.BootstrapError) as raised:
            await bootstrap.start_target_runtime(root)

        assert time.monotonic() - started < 5
        assert str(raised.value) == COMPOSE_TIMEOUT_MESSAGE
        assert stand_in.verbs == ["compose"]
        await stand_in.assert_grandchild_dead()

    @PARENT_EXITS
    async def test_hanging_compose(
        self, runtime_target, stand_in, monkeypatch, parent_exits
    ):
        stand_in.scripts["compose"] = [stand_in.hang(parent_exits=parent_exits)]

        await self._compose_times_out(runtime_target, stand_in, monkeypatch)

    @PARENT_EXITS
    async def test_hanging_first_poll_is_a_failed_attempt(
        self, runtime_target, stand_in, monkeypatch, sleeps, parent_exits
    ):
        monkeypatch.setattr(bootstrap, "_DOCKER_PS_TIMEOUT_SECONDS", 0.3)
        stand_in.scripts["ps"].insert(0, stand_in.hang(parent_exits=parent_exits))

        await bootstrap.start_target_runtime(runtime_target)

        assert stand_in.verbs == ["compose", "ps", "ps"]
        assert sleeps == [2]
        await stand_in.assert_grandchild_dead()

    @pytest.mark.parametrize("verb", ["compose", "ps"])
    async def test_cancellation_kills_the_group(
        self, runtime_target, stand_in, verb
    ):
        stand_in.scripts[verb] = [stand_in.hang(parent_exits=False)]
        task = asyncio.create_task(bootstrap.start_target_runtime(runtime_target))
        await stand_in.grandchild()

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        await stand_in.assert_grandchild_dead()

    async def test_process_lookup_error_from_kill_is_suppressed(
        self, runtime_target, stand_in, monkeypatch
    ):
        real_killpg = os.killpg

        def kill_then_raise(group, signum):
            real_killpg(group, signum)
            raise ProcessLookupError

        monkeypatch.setattr(bootstrap.os, "killpg", kill_then_raise)
        stand_in.scripts["compose"] = [stand_in.hang(parent_exits=False)]

        await self._compose_times_out(runtime_target, stand_in, monkeypatch)

    async def test_hanging_reap_is_bounded(
        self, runtime_target, stand_in, monkeypatch
    ):
        async def never():
            await asyncio.Event().wait()

        stand_in.prepare = lambda proc: setattr(proc, "wait", never)
        stand_in.scripts["compose"] = [stand_in.hang(parent_exits=False)]

        await self._compose_times_out(runtime_target, stand_in, monkeypatch)
