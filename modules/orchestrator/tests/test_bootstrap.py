"""Tests for app.orchestrator.bootstrap and the scaffold template (§4.1, §4.2.1)."""
import ast
import asyncio
import configparser
import json
import logging
import re
import shlex
import shutil
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

import app.orchestrator.bootstrap as bootstrap
from app.orchestrator.bootstrap import (
    BlueprintValidationError,
    BootstrapError,
    init_project,
)

REAL_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REAL_ROOT / "scaffold" / "epoch-framework"
BOOTSTRAP_SRC = (
    REAL_ROOT / "modules" / "orchestrator" / "src" / "app" / "orchestrator" / "bootstrap.py"
)

VALID_COMPOSE = (
    'name: "{{PROJECT_NAME}}"\n'
    "\n"
    "services:\n"
    "  delta:\n"
    "    image: scratch\n"
    "    volumes:\n"
    "      - ${HOST_PROJECT_ROOT}/modules:/app/modules\n"
)

INFO_BARE = "Template subdirectory absent, creating bare project: %s"
INFO_TREE = "Replication source absent, skipping: %s"
INFO_HOOK = "Event hook source absent, skipping: %s"

# --------------------------------------------------------------- fixtures


def _seed_framework(root: Path) -> Path:
    template = root / "scaffold" / "epoch-framework"
    template.mkdir(parents=True)
    (template / "docker-compose.yml").write_text(VALID_COMPOSE, encoding="utf-8")
    (template / "CLAUDE.md").write_text("# General project file\n", encoding="utf-8")
    personas = root / "blueprints" / "personas"
    personas.mkdir(parents=True)
    (personas / "CLAUDE_CODING_AGENT.md").write_text("persona text\n", encoding="utf-8")
    return root


@pytest.fixture
def fw(tmp_path, monkeypatch):
    """A temporary framework root, seeded and wired through DELTA_FRAMEWORK_ROOT."""
    root = _seed_framework(tmp_path / "fw")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


class _FakeProcess:
    def __init__(self, returncode: int, stderr: bytes) -> None:
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return b"", self._stderr


class _GitRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.returncode = 0
        self.stderr = b""

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)
        return _FakeProcess(self.returncode, self.stderr)


@pytest.fixture
def git(monkeypatch):
    recorder = _GitRecorder()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", recorder)
    return recorder


def _records(caplog, msg: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.msg == msg]


def _patch_exists(monkeypatch, present: set[str]) -> None:
    """Make Path('/app') and Path('/.dockerenv') exist only if listed in present."""
    real_exists = Path.exists

    def fake_exists(self, *args, **kwargs):
        if str(self) in ("/app", "/.dockerenv"):
            return str(self) in present
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)


def _write_compose(root: Path, text: str) -> None:
    (root / "scaffold" / "epoch-framework" / "docker-compose.yml").write_text(
        text, encoding="utf-8"
    )


# ------------------------------------------------- scaffold template (§4.1)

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


def _logical_lines(text: str) -> list[str]:
    """Join backslash-continued Dockerfile lines into logical lines."""
    out: list[str] = []
    buffer = ""
    for raw in text.splitlines():
        if raw.rstrip().endswith("\\"):
            buffer += raw.rstrip()[:-1] + " "
            continue
        out.append(buffer + raw)
        buffer = ""
    if buffer:
        out.append(buffer)
    return out


def _docker_source_violations(lines: list[str]) -> list[str]:
    """Lines whose COPY/ADD sources name blueprints or data/ in any form."""
    bad = []
    for line in lines:
        stripped = line.strip()
        if not re.match(r"(?i)^(COPY|ADD)\s", stripped):
            continue
        tokens = [t for t in shlex.split(stripped)[1:] if not t.startswith("--")]
        for source in tokens[:-1]:
            normalized = source
            while normalized.startswith("./"):
                normalized = normalized[2:]
            normalized = normalized.lstrip("/")
            if normalized.split("/")[0] in {"blueprints", "data"}:
                bad.append(line)
                break
    return bad


def _copy_modules_workdirs(lines: list[str]) -> list[str | None]:
    """The current WORKDIR at each line starting `COPY modules/`, in order."""
    workdir = None
    seen = []
    for line in lines:
        stripped = line.strip()
        if stripped.upper().startswith("WORKDIR "):
            workdir = stripped.split(None, 1)[1]
        elif stripped.startswith("COPY modules/"):
            seen.append(workdir)
    return seen


def _asyncio_floor_ok(spec) -> bool:
    if isinstance(spec, dict):
        spec = spec["version"]
    match = re.match(r"^\s*(?:\^|~=|~|>=|==)?\s*(\d+)\.(\d+)", spec)
    assert match, spec
    return (int(match.group(1)), int(match.group(2))) >= (0, 24)


def _gitignore_lines(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_scaffold_template_file_inventory():
    assert len(TEMPLATE_FILES) == 25
    missing = [f for f in TEMPLATE_FILES if not (TEMPLATE / f).is_file()]
    assert missing == []


def test_scaffold_template_must_bullets():
    text = (TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8")
    compose = yaml.safe_load(text)
    delta = compose["services"]["delta"]
    volumes = delta["volumes"]

    # 1: {{PROJECT_NAME}} only in the top-level name: field
    placeholder_lines = [ln for ln in text.splitlines() if "{{PROJECT_NAME}}" in ln]
    assert len(placeholder_lines) == 1 and placeholder_lines[0].startswith("name:")
    # 2: service hardcoded as delta
    assert list(compose["services"]) == ["delta"]
    # 3: no container_name
    assert "container_name" not in delta and "container_name" not in text
    # 4: env_file
    assert delta["env_file"] == [".env"]
    # 5: absolute-host .ai mount, not relative
    assert "${HOST_PROJECT_ROOT}/.ai:/app/.ai" in volumes
    assert "./.ai:/app/.ai" not in volumes
    # 6: three mounts
    for entry in (
        "${HOST_PROJECT_ROOT}/blueprints:/app/blueprints",
        "${HOST_PROJECT_ROOT}/scaffold:/app/scaffold",
        "${HOST_PROJECT_ROOT}/data:/app/data",
    ):
        assert entry in volumes
    # 7: three mounts
    for entry in (
        "${HOST_PROJECT_ROOT}/modules:/app/modules",
        "${HOST_PROJECT_ROOT}/pytest.ini:/app/pytest.ini",
        "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro",
    ):
        assert entry in volumes
    # 8: delta_network bridge, attached
    assert compose["networks"]["delta_network"]["driver"] == "bridge"
    assert "delta_network" in delta["networks"]
    # 9: docker socket system mount; every other source is host-rooted
    assert "/var/run/docker.sock:/var/run/docker.sock" in volumes
    for volume in volumes:
        source = volume.split(":")[0]
        assert source == "/var/run/docker.sock" or source.startswith("${HOST_PROJECT_ROOT}/")
    assert "{{PROJECT_ROOT}}" not in text
    # 10: environment entries
    for entry in (
        "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator",
        "DELTA_BLUEPRINTS_DIR=/app/blueprints",
        "PYTHONUNBUFFERED=1",
    ):
        assert entry in delta["environment"]
    # 11, 12
    assert delta["command"] == "tail -f /dev/null"
    assert delta["init"] is True

    dockerfile = _logical_lines((TEMPLATE / "Dockerfile").read_text(encoding="utf-8"))
    # 13
    assert _docker_source_violations(dockerfile) == []
    # 14
    assert _copy_modules_workdirs(dockerfile) == ["/app", "/app", "/app"]

    # 15
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string((TEMPLATE / "pytest.ini").read_text(encoding="utf-8"))
    assert parser["pytest"]["asyncio_mode"] == "auto"
    assert parser["pytest"]["asyncio_default_fixture_loop_scope"] == "function"
    assert parser["pytest"]["filterwarnings"] == "error"

    # 16
    for rel in ("pyproject.toml", "modules/core/pyproject.toml", "modules/orchestrator/pyproject.toml"):
        data = tomllib.loads((TEMPLATE / rel).read_text(encoding="utf-8"))
        dev = data["tool"]["poetry"]["group"]["dev"]["dependencies"]
        assert _asyncio_floor_ok(dev["pytest-asyncio"]), rel
    # 17
    for rel in ("modules/core/pyproject.toml", "modules/orchestrator/pyproject.toml"):
        data = tomllib.loads((TEMPLATE / rel).read_text(encoding="utf-8"))
        assert data["tool"]["poetry"]["packages"] == [{"include": "app", "from": "src"}]
    # 18
    for name in ("settings.json", "log_event.py", "guard_shell.py", "fence.py"):
        assert (TEMPLATE / ".claude" / name).is_file()


def test_asyncio_floor_compares_as_major_minor_not_string():
    assert _asyncio_floor_ok("^1.4")
    assert _asyncio_floor_ok("^0.24")
    assert _asyncio_floor_ok("^0.100")  # "0.100" < "0.24" as a string
    assert not _asyncio_floor_ok("^0.23")
    assert not _asyncio_floor_ok(">=0.9")


def test_dockerfile_no_copy_blueprints_or_data():
    shipped = _logical_lines((TEMPLATE / "Dockerfile").read_text(encoding="utf-8"))
    assert _docker_source_violations(shipped) == []
    for decoy in (
        "COPY --chown=x blueprints/ /app/blueprints",
        "ADD blueprints/ /app/blueprints",
        "COPY ./data/ /app/data",
    ):
        assert _docker_source_violations(shipped + [decoy]) == [decoy]


def test_dockerfile_workdir_check_can_fail():
    lines = [
        "WORKDIR /app",
        "COPY modules/core/pyproject.toml ./modules/core/",
        "WORKDIR /app/modules/core",
        "COPY modules/ ./modules/",
    ]
    assert _copy_modules_workdirs(lines) == ["/app", "/app/modules/core"]


@pytest.mark.parametrize("module", ["core", "orchestrator"])
def test_module_locks_byte_identical(module):
    framework_lock = REAL_ROOT / "modules" / module / "poetry.lock"
    template_lock = TEMPLATE / "modules" / module / "poetry.lock"
    assert framework_lock.is_file() and template_lock.is_file()
    assert template_lock.read_bytes() == framework_lock.read_bytes()


def test_gitignore_lock_and_env():
    lines = _gitignore_lines((TEMPLATE / ".gitignore").read_text(encoding="utf-8"))
    assert not [ln for ln in lines if "poetry.lock" in ln]
    assert ".env" in lines
    # the helper discriminates: a comment is not a line, a prefix is not .env
    assert ".env" not in _gitignore_lines("# .env\n.env.local\n")
    assert "poetry.lock" in " ".join(_gitignore_lines("poetry.lock\n"))


def test_root_pyproject_pep621():
    data = tomllib.loads((TEMPLATE / "pyproject.toml").read_text(encoding="utf-8"))
    assert isinstance(data["project"], dict)
    assert "packages" in data["tool"]["poetry"]


def test_b01_project_name_only_in_name_field_service_is_delta():
    text = (TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8")
    assert text.count("{{PROJECT_NAME}}") == 1
    lines = [ln for ln in text.splitlines() if "{{PROJECT_NAME}}" in ln]
    assert len(lines) == 1 and lines[0].startswith("name:")
    assert list(yaml.safe_load(text)["services"]) == ["delta"]


def test_shipped_template_pytest_ini_keys_by_value():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string((TEMPLATE / "pytest.ini").read_text(encoding="utf-8"))
    section = parser["pytest"]
    assert section["asyncio_mode"] == "auto"
    assert section["asyncio_default_fixture_loop_scope"] == "function"
    assert section["filterwarnings"] == "error"


# ----------------------------------------------- module-level yaml (§4.4.2)


def _top_level_yaml_imports(source: str) -> list[ast.stmt]:
    found = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import) and any(
            a.name.split(".")[0] == "yaml" for a in node.names
        ):
            found.append(node)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "yaml":
            found.append(node)
    return found


class TestNoModuleLevelYaml:
    def test_bootstrap_has_no_top_level_yaml_import(self):
        assert _top_level_yaml_imports(BOOTSTRAP_SRC.read_text(encoding="utf-8")) == []

    def test_guard_detects_decoys(self):
        assert _top_level_yaml_imports("import yaml\n")
        assert _top_level_yaml_imports("import yaml as y\n")
        assert _top_level_yaml_imports("from yaml import safe_load\n")
        assert not _top_level_yaml_imports("import os\ndef f():\n    import yaml\n")

    async def test_copytree_oserror_propagates_unwrapped(self, fw, git, monkeypatch):
        boom = OSError("disk on fire")

        def exploding_copytree(*args, **kwargs):
            raise boom

        monkeypatch.setattr(bootstrap.shutil, "copytree", exploding_copytree)
        with pytest.raises(OSError) as exc_info:
            await init_project("proj")
        assert exc_info.value is boom
        assert not isinstance(exc_info.value, BootstrapError)


# ------------------------------------------- container detection (§4.2)


def test_exactly_one_container_helper_at_module_scope():
    tree = ast.parse(BOOTSTRAP_SRC.read_text(encoding="utf-8"))
    defs = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "_is_running_in_container"
    ]
    assert len(defs) == 1
    assert defs[0] in tree.body


def test_container_helper_reflects_dockerenv(monkeypatch):
    assert bootstrap._is_running_in_container() is Path("/.dockerenv").exists()
    _patch_exists(monkeypatch, {"/.dockerenv"})
    assert bootstrap._is_running_in_container() is True
    _patch_exists(monkeypatch, set())
    monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    assert bootstrap._is_running_in_container() is False


# ------------------------------------------------ framework root (§4.2.1)


class TestFrameworkRoot:
    def test_env_var_wins(self, monkeypatch):
        _patch_exists(monkeypatch, {"/app"})
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "/some/override")
        assert bootstrap._framework_root() == Path("/some/override")

    def test_app_used_when_env_unset_and_app_exists(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        _patch_exists(monkeypatch, {"/app"})
        assert bootstrap._framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        _patch_exists(monkeypatch, set())
        assert bootstrap._framework_root() == tmp_path.resolve()

    def test_empty_env_var_falls_through(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        _patch_exists(monkeypatch, {"/app"})
        assert bootstrap._framework_root() == Path("/app")

    async def test_init_project_reads_root_only_through_helper(
        self, fw, git, monkeypatch
    ):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        monkeypatch.setattr(bootstrap, "_framework_root", lambda: fw)
        result = await init_project("proj")
        assert result == fw / "data" / "proj"
        assert result.is_dir()


# ------------------------------------------------ Phase 1 validation


class TestValidation:
    async def test_validation_does_not_parse_yaml(self, fw, git, monkeypatch):
        class Exploding:
            def __getattr__(self, name):
                raise AssertionError(f"yaml.{name} used during validation")

        monkeypatch.setitem(sys.modules, "yaml", Exploding())
        assert await init_project("proj") == fw / "data" / "proj"

    async def test_accepts_services_with_trailing_comment(self, fw, git):
        _write_compose(fw, VALID_COMPOSE.replace("services:", "services:  # comment"))
        assert await init_project("proj") == fw / "data" / "proj"

    async def test_validation_rejects_indented_services(self, fw, git):
        _write_compose(
            fw, 'name: "{{PROJECT_NAME}}"\n\n  services:\n    delta:\n      image: x\n'
        )
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert not (fw / "data" / "proj").exists()

    async def test_validation_accepts_column0_comment_between_services_and_delta(
        self, fw, git
    ):
        _write_compose(
            fw,
            'name: "{{PROJECT_NAME}}"\n\nservices:\n# a note\n  delta:\n    image: x\n',
        )
        assert await init_project("proj") == fw / "data" / "proj"

    async def test_validation_rejects_non_exact_delta(self, fw, git):
        _write_compose(
            fw, 'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta-db:\n    image: x\n'
        )
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert not (fw / "data" / "proj").exists()

    async def test_validation_rejects_delta_with_trailing_comment(self, fw, git):
        _write_compose(
            fw,
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:  # c\n    image: x\n',
        )
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")

    async def test_validation_rejects_delta_under_networks_only(self, fw, git):
        _write_compose(
            fw,
            'name: "{{PROJECT_NAME}}"\n\nservices:\n  web:\n    image: x\n'
            "networks:\n  delta:\n    driver: bridge\n",
        )
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert not (fw / "data" / "proj").exists()

    async def test_validation_placeholder_on_non_name_line(self, fw, git):
        _write_compose(
            fw, VALID_COMPOSE.replace("image: scratch", 'image: "{{PROJECT_NAME}}"')
        )
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert not (fw / "data" / "proj").exists()

    async def test_validation_failure_runs_no_git(self, fw, git):
        _write_compose(fw, 'name: "{{PROJECT_NAME}}"\n\nservices:\n  web:\n    image: x\n')
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert git.calls == []
        assert not (fw / "data" / "proj").exists()

    async def test_missing_compose_without_source_raises(self, fw, git):
        (fw / "scaffold" / "epoch-framework" / "docker-compose.yml").unlink()
        with pytest.raises(BlueprintValidationError):
            await init_project("proj")
        assert not (fw / "data" / "proj").exists()

    async def test_bootstrap_from_shipped_scaffold(self, fw, git):
        shutil.rmtree(fw / "scaffold")
        shutil.copytree(
            REAL_ROOT / "scaffold",
            fw / "scaffold",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shipped = (TEMPLATE / "docker-compose.yml").read_text(encoding="utf-8")
        assert shipped.index("\nnetworks:") > shipped.index("\nservices:")
        target = await init_project("shipped-proj")
        compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert 'name: "shipped-proj"' in compose.splitlines()
        assert "{{PROJECT_NAME}}" not in compose
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in compose


# ------------------------------------------ Phases 2-4 replication, templating


class TestReplication:
    async def test_existing_project_dir_raises_bootstrap_error(self, fw, git):
        (fw / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError) as exc:
            await init_project("proj")
        assert str(exc.value) == f"Project directory already exists: {fw / 'data' / 'proj'}"
        assert git.calls == []

    async def test_existing_project_dir_without_template_raises(self, fw, git):
        shutil.rmtree(fw / "scaffold" / "epoch-framework")
        (fw / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError) as exc:
            await init_project("proj")
        assert str(exc.value) == f"Project directory already exists: {fw / 'data' / 'proj'}"

    async def test_missing_template_subdir_creates_bare_project(self, fw, git, caplog):
        shutil.rmtree(fw / "scaffold" / "epoch-framework")
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        target = await init_project("proj")
        assert target.is_dir()
        records = _records(caplog, INFO_BARE)
        assert len(records) == 1
        assert records[0].getMessage() == (
            f"Template subdirectory absent, creating bare project: "
            f"{fw / 'scaffold' / 'epoch-framework'}"
        )

    async def test_identity_templating_scope_and_extensions(self, fw, git):
        template = fw / "scaffold" / "epoch-framework"
        files = {
            "conf.toml": "name = '{{PROJECT_NAME}}'\n",
            "sub/deeper/stuff.yaml": "n: {{PROJECT_NAME}}\n",
            "docs/guide.md": "# {{PROJECT_NAME}}\n",
            "mod.py": "NAME = '{{PROJECT_NAME}}'\n",
            "notes.txt": "{{PROJECT_NAME}}\n",
        }
        for rel, body in files.items():
            path = template / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        target = await init_project("my-proj")
        assert "name: \"my-proj\"" in (target / "docker-compose.yml").read_text()
        assert (target / "conf.toml").read_text() == "name = 'my-proj'\n"
        assert (target / "sub/deeper/stuff.yaml").read_text() == "n: my-proj\n"
        assert (target / "docs/guide.md").read_text() == "# my-proj\n"
        assert (target / "mod.py").read_text() == files["mod.py"]
        assert (target / "notes.txt").read_text() == files["notes.txt"]

    async def test_no_host_path_substitution(self, fw, git, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/root")
        target = await init_project("proj")
        compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        assert "/decoy/host/root" not in compose
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in compose
        assert "{{PROJECT_ROOT}}" not in BOOTSTRAP_SRC.read_text(encoding="utf-8")

    async def test_unprescribed_subtrees_arrive(self, fw, git):
        deep = fw / "blueprints" / "never_prescribed_subtree" / "deep"
        deep.mkdir(parents=True)
        (deep / "file.txt").write_text("x", encoding="utf-8")
        target = await init_project("proj")
        assert (target / "blueprints" / "never_prescribed_subtree" / "deep" / "file.txt").read_text() == "x"

    async def test_every_tree_arrives(self, fw, git):
        assert bootstrap._REPLICATED_ASSET_TREES == ("blueprints", "scaffold")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            (fw / tree / f"marker_{tree}.txt").write_text(tree, encoding="utf-8")
        target = await init_project("proj")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / f"marker_{tree}.txt").read_text() == tree

    async def test_named_paths_arrive(self, fw, git):
        target = await init_project("proj")
        assert (target / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()

    async def test_override_semantics(self, fw, git):
        template = fw / "scaffold" / "epoch-framework"
        (template / "blueprints").mkdir()
        (template / "blueprints" / "stale.txt").write_text("stale", encoding="utf-8")
        target = await init_project("proj")
        assert not (target / "blueprints" / "stale.txt").exists()
        assert (target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").read_text() == "persona text\n"

    async def test_missing_asset_tree_skips_and_logs(self, fw, git, caplog):
        shutil.rmtree(fw / "blueprints")
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        target = await init_project("proj")
        assert not (target / "blueprints").exists()
        assert (target / "scaffold").is_dir()
        records = _records(caplog, INFO_TREE)
        assert len(records) == 1
        assert records[0].getMessage() == (
            f"Replication source absent, skipping: {fw / 'blueprints'}"
        )

    async def test_docs_do_not_travel(self, fw, git):
        (fw / "docs").mkdir()
        (fw / "docs" / "secret_doc.md").write_text("doc", encoding="utf-8")
        (fw / "README.md").write_text("readme", encoding="utf-8")
        target = await init_project("proj")
        assert not (target / "docs").exists()
        assert not list(target.rglob("secret_doc.md"))
        assert not (target / "README.md").exists()

    def test_engine_personas_cite_no_docs(self):
        pattern = re.compile(r"docs/[^\s`'\")]*\.md")
        assert pattern.search("see docs/guide.md for more")  # detector can fail
        for persona in ("CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"):
            path = REAL_ROOT / "blueprints" / "personas" / persona
            assert path.is_file(), f"{persona} absent"
            assert pattern.findall(path.read_text(encoding="utf-8")) == []

    async def test_placeholders_preserved_in_replicated_trees(self, fw, git):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            (fw / tree / "ph.md").write_text("{{PROJECT_NAME}}\n", encoding="utf-8")
        target = await init_project("proj")
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / "ph.md").read_text() == "{{PROJECT_NAME}}\n"
        replicated_compose = target / "scaffold" / "epoch-framework" / "docker-compose.yml"
        assert "{{PROJECT_NAME}}" in replicated_compose.read_text()
        assert "{{PROJECT_NAME}}" not in (target / "docker-compose.yml").read_text()

    async def test_target_claude_md_is_template_copy(self, fw, git):
        target = await init_project("proj")
        template_bytes = (fw / "scaffold" / "epoch-framework" / "CLAUDE.md").read_bytes()
        persona_bytes = (fw / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").read_bytes()
        assert (target / "CLAUDE.md").read_bytes() == template_bytes
        assert (target / "CLAUDE.md").read_bytes() != persona_bytes

    def test_framework_claude_md_is_general_project_file(self):
        framework = REAL_ROOT / "CLAUDE.md"
        assert framework.is_file() and (TEMPLATE / "CLAUDE.md").is_file()
        assert framework.read_bytes() == (TEMPLATE / "CLAUDE.md").read_bytes()
        assert "You are the **Claude Coding Agent**" not in framework.read_text(encoding="utf-8")

    async def test_scripts_directory_stubs_arrive(self, fw, git):
        scripts = fw / "scaffold" / "epoch-framework" / "modules" / "orchestrator" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "__init__.py").write_text('"""pkg"""\n', encoding="utf-8")
        (scripts / "__main__.py").write_text('"""stub"""\n', encoding="utf-8")
        target = await init_project("proj")
        for stub in ("__init__.py", "__main__.py"):
            assert (target / "modules" / "orchestrator" / "scripts" / stub).is_file()


# ------------------------------------------------- Phase 4.6 satellites


def _make_satellite(tmp_path: Path, with_compose: bool = False, compose: str = VALID_COMPOSE) -> Path:
    sat = tmp_path / "sat"
    template = sat / "scaffold" / "epoch-framework"
    template.mkdir(parents=True)
    (template / "README.md").write_text("# {{PROJECT_NAME}}\n", encoding="utf-8")
    (template / "SAT_ONLY.txt").write_text("sat", encoding="utf-8")
    if with_compose:
        (template / "docker-compose.yml").write_text(compose, encoding="utf-8")
    personas = sat / "blueprints" / "personas"
    personas.mkdir(parents=True)
    (personas / "CLAUDE_CODING_AGENT.md").write_text("satellite persona\n", encoding="utf-8")
    return sat


def _seed_hooks(fw: Path, settings: dict | None = None, extra_guard_entry: bool = False) -> Path:
    hooks = fw / "scaffold" / "epoch-framework" / ".claude"
    hooks.mkdir(parents=True, exist_ok=True)
    for name in ("log_event.py", "fence.py", "guard_shell.py", "settings.json"):
        shutil.copyfile(TEMPLATE / ".claude" / name, hooks / name)
    if settings is not None:
        (hooks / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    elif extra_guard_entry:
        config = json.loads((hooks / "settings.json").read_text(encoding="utf-8"))
        config["hooks"]["PreToolUse"].append(
            {"matcher": "Extra", "hooks": [{"type": "command", "command": "python3 guard_shell.py"}]}
        )
        (hooks / "settings.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    return hooks


def _commands(config: dict) -> list[str]:
    return [
        hook["command"]
        for entries in config["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
    ]


class TestSatellite:
    async def test_invalid_source_root_raises(self, fw, git, tmp_path):
        regular = tmp_path / "a_file"
        regular.write_text("x", encoding="utf-8")
        for bad in (tmp_path / "does_not_exist", regular):
            with pytest.raises(BootstrapError) as exc:
                await init_project("proj", source=str(bad))
            assert str(exc.value) == f"Source root is not a directory: {bad}"
            assert not (fw / "data" / "proj").exists()
            assert not (fw / "data").exists()
        assert git.calls == []

    async def test_satellite_without_compose_builds(self, fw, git, tmp_path):
        sat = _make_satellite(tmp_path)
        (fw / "blueprints" / "only_framework.txt").write_text("fw", encoding="utf-8")
        target = await init_project("proj", source=str(sat))
        assert target == fw / "data" / "proj"
        assert (target / "README.md").read_text() == "# proj\n"
        assert (target / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md").read_text() == "satellite persona\n"
        assert (target / "scaffold" / "epoch-framework" / "SAT_ONLY.txt").is_file()
        assert not (target / "blueprints" / "only_framework.txt").exists()
        assert not (target / "scaffold" / "epoch-framework" / "docker-compose.yml").exists()
        assert not (sat / "data").exists()

    async def test_satellite_with_compose_lacking_delta_raises(self, fw, git, tmp_path):
        sat = _make_satellite(
            tmp_path,
            with_compose=True,
            compose='name: "{{PROJECT_NAME}}"\n\nservices:\n  web:\n    image: x\n',
        )
        with pytest.raises(BlueprintValidationError):
            await init_project("proj", source=str(sat))
        assert not (fw / "data" / "proj").exists()
        assert git.calls == []

    async def test_satellite_hooks_installed_and_guard_stripped(self, fw, git, tmp_path):
        hooks = _seed_hooks(fw, extra_guard_entry=True)
        sat = _make_satellite(tmp_path)
        target = await init_project("proj", source=str(sat))
        claude = target / ".claude"
        assert (claude / "log_event.py").read_bytes() == (hooks / "log_event.py").read_bytes()
        assert (claude / "fence.py").read_bytes() == (hooks / "fence.py").read_bytes()
        assert not (claude / "guard_shell.py").exists()

        factory = json.loads((TEMPLATE / ".claude" / "settings.json").read_text())
        satellite = json.loads((claude / "settings.json").read_text())
        assert (claude / "settings.json").read_text().endswith("}\n")
        assert (claude / "settings.json").read_text() == json.dumps(satellite, indent=2) + "\n"
        assert _commands(satellite) == [c for c in _commands(factory) if "guard_shell.py" not in c]
        assert set(satellite["hooks"]) == set(factory["hooks"])
        assert not any(e.get("matcher") == "Extra" for e in satellite["hooks"]["PreToolUse"])
        assert not any("guard_shell.py" in c for c in _commands(satellite))

    async def test_satellite_emptied_entries_and_events_removed(self, fw, git, tmp_path):
        guard = 'python3 "$CLAUDE_PROJECT_DIR/.claude/guard_shell.py"'
        _seed_hooks(
            fw,
            settings={
                "hooks": {
                    "Keep": [{"hooks": [{"command": "keep"}, {"command": guard}]}],
                    "OnlyGuard": [{"hooks": [{"command": guard}]}],
                }
            },
        )
        target = await init_project("proj", source=str(_make_satellite(tmp_path)))
        assert json.loads((target / ".claude" / "settings.json").read_text()) == {
            "hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}
        }

    async def test_factory_build_settings_equal_template_bytes(self, fw, git):
        hooks = _seed_hooks(fw, extra_guard_entry=True)
        target = await init_project("proj")
        assert (target / ".claude" / "settings.json").read_bytes() == (hooks / "settings.json").read_bytes()
        assert (target / ".claude" / "guard_shell.py").is_file()

    async def test_satellite_missing_hook_source_logs_and_skips(self, fw, git, tmp_path, caplog):
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        target = await init_project("proj", source=str(_make_satellite(tmp_path)))
        assert not (target / ".claude").exists()
        records = _records(caplog, INFO_HOOK)
        assert len(records) == 1
        assert records[0].getMessage() == (
            f"Event hook source absent, skipping: {fw / 'scaffold' / 'epoch-framework' / '.claude'}"
        )

    async def test_satellite_fence_alone_absent_installs_nothing(self, fw, git, tmp_path, caplog):
        hooks = _seed_hooks(fw)
        (hooks / "fence.py").unlink()
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        target = await init_project("proj", source=str(_make_satellite(tmp_path)))
        assert not (target / ".claude").exists()
        assert len(_records(caplog, INFO_HOOK)) == 1

    async def test_satellite_source_record_written(self, fw, git, tmp_path, monkeypatch):
        sat = _make_satellite(tmp_path)
        monkeypatch.chdir(tmp_path)
        target = await init_project("proj", source="sat")
        assert (target / ".ai" / "source_root").read_text() == f"{sat.resolve()}\n"

    async def test_factory_build_has_no_ai_dir(self, fw, git):
        target = await init_project("proj")
        assert not (target / ".ai").exists()


# ------------------------------------------------------- Phases 5 and 6


class TestPhase6GitInit:
    async def test_phase5_empty_env_file(self, fw, git):
        target = await init_project("proj")
        env = target / ".env"
        assert env.is_file() and not env.is_symlink()
        assert env.stat().st_size == 0

    async def test_init_project_never_commits(self, fw, git):
        await init_project("proj")
        assert git.calls == [("git", "init")]

    async def test_real_git_init_creates_repository(self, fw):
        target = await init_project("proj")
        assert (target / ".git").is_dir()

    async def test_git_init_failure_raises(self, fw, git):
        git.returncode = 128
        git.stderr = b"fatal: boom\n"
        with pytest.raises(BootstrapError) as exc:
            await init_project("proj")
        assert str(exc.value) == (
            f"git init failed in {fw / 'data' / 'proj'} (exit 128): fatal: boom"
        )

    async def test_init_project_logs_only_the_registered_info_lines(self, fw, git, caplog):
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        await init_project("quiet")
        assert [r for r in caplog.records if r.name == bootstrap.logger.name] == []

        shutil.rmtree(fw / "scaffold" / "epoch-framework")
        shutil.rmtree(fw / "blueprints")
        await init_project("noisy")
        registered = {INFO_BARE, INFO_TREE, INFO_HOOK, "Target container %s-delta is up."}
        own = [r for r in caplog.records if r.name == bootstrap.logger.name]
        assert own and all(r.levelno == logging.INFO for r in own)
        assert {r.msg for r in own} <= registered

    async def test_init_project_return_value_unresolved(self, tmp_path, monkeypatch, git):
        real = _seed_framework(tmp_path / "real_root")
        link = tmp_path / "link_root"
        link.symlink_to(real, target_is_directory=True)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        result = await init_project("proj")
        assert result == link / "data" / "proj"
        assert result != real / "data" / "proj"
        assert (real / "data" / "proj").is_dir()


# ----------------------------------------------- namespace packages (§4.6)

NAMESPACE_FILES = [
    REAL_ROOT / "modules" / "core" / "src" / "app" / "__init__.py",
    REAL_ROOT / "modules" / "orchestrator" / "src" / "app" / "__init__.py",
    TEMPLATE / "modules" / "core" / "src" / "app" / "__init__.py",
    TEMPLATE / "modules" / "orchestrator" / "src" / "app" / "__init__.py",
]


def _has_extend_path(source: str) -> bool:
    expected = [
        ast.dump(n)
        for n in ast.parse(
            "from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)\n"
        ).body
    ]
    present = [ast.dump(n) for n in ast.parse(source).body]
    return all(e in present for e in expected)


def test_namespace_packages_ast():
    assert len(NAMESPACE_FILES) == 4
    for path in NAMESPACE_FILES:
        assert path.is_file(), path
        assert _has_extend_path(path.read_text(encoding="utf-8")), path


def test_namespace_check_is_parse_based():
    commented = (
        "# from pkgutil import extend_path\n"
        "# __path__ = extend_path(__path__, __name__)\n"
        'DOC = "from pkgutil import extend_path"\n'
    )
    assert not _has_extend_path(commented)
    assert _has_extend_path(
        "from pkgutil import extend_path\n__path__ = extend_path( __path__ , __name__ )\n"
    )


def test_root_pytest_ini_pythonpath():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string((REAL_ROOT / "pytest.ini").read_text(encoding="utf-8"))
    value = parser["pytest"]["pythonpath"]
    assert value == "modules/core/src modules/orchestrator/src modules/orchestrator"
    entries = value.split()
    assert len(entries) == 3
    assert "modules/core" not in entries


# ------------------------------------------- runtime integration (§4.2.2)

COMPOSE_ARGV = ("docker", "compose", "up", "-d", "--build")
ENV_TEMPLATE = (
    "{problem}: {env_path}. Target '{name}' must set HOST_PROJECT_ROOT to its own "
    "host-absolute root, exactly: {root}. Copy .env.example to .env and set that "
    "value. It is the HOST_PROJECT_ROOT the target container receives in its own "
    "environment via `env_file`, and the one a manual `docker compose` run from the "
    "target directory interpolates into the volume paths."
)
RUNTIME_COMPOSE = 'name: "proj"\n\nservices:\n  delta:\n    image: scratch\n'


class _RuntimeProcess:
    def __init__(self, returncode: int, stdout: bytes, stderr: bytes) -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


class _Runtime:
    """Records every subprocess call and sleep; answers compose and docker ps."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []
        self.sleeps: list[float] = []
        self.compose_returncode = 0
        self.compose_stderr = b""
        self.ps_returncode = 0
        self.ps_stdout = b"Up 1 second\n"
        self.ps_stderr = b""
        self.ps_script: list[bytes] = []  # per-poll stdout, consumed first

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args[:2] == ("docker", "compose"):
            return _RuntimeProcess(self.compose_returncode, b"", self.compose_stderr)
        stdout = self.ps_script.pop(0) if self.ps_script else self.ps_stdout
        return _RuntimeProcess(self.ps_returncode, stdout, self.ps_stderr)

    async def sleep(self, seconds):
        self.sleeps.append(seconds)

    @property
    def compose_calls(self) -> list[tuple[tuple, dict]]:
        return [c for c in self.calls if c[0][:2] == ("docker", "compose")]

    @property
    def ps_calls(self) -> list[tuple[tuple, dict]]:
        return [c for c in self.calls if c[0][:2] == ("docker", "ps")]


@pytest.fixture
def runtime(monkeypatch):
    recorder = _Runtime()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", recorder)
    monkeypatch.setattr(bootstrap.asyncio, "sleep", recorder.sleep)
    monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: False)
    return recorder


@pytest.fixture
def target(tmp_path) -> Path:
    """A host-side target under tmp_path whose .env names its own resolved root."""
    root = (tmp_path / "data" / "proj").resolve()
    root.mkdir(parents=True)
    (root / "docker-compose.yml").write_text(RUNTIME_COMPOSE, encoding="utf-8")
    (root / ".env").write_text(f"HOST_PROJECT_ROOT={root}\n", encoding="utf-8")
    return root


def _app_path_class(real_target: Path, fake: str):
    """A Path whose str() is an /app/ path while file operations reach real_target."""
    real_text = str(real_target)

    class _AppPath(type(Path())):
        def __str__(self):
            return fake + super().__str__()[len(real_text):]

        def __fspath__(self):
            return super().__str__()

    return _AppPath


def _fake_app_resolve(monkeypatch, real_target: Path, fake: str = "/app/data/proj"):
    """Fake Path.resolve so real_target reports an /app/-prefixed path."""
    app_path = _app_path_class(real_target, fake)
    real_resolve = Path.resolve

    def fake_resolve(self, *args, **kwargs):
        if isinstance(self, app_path):
            return self
        if real_resolve(self) == real_target:
            return app_path(real_target)
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    return app_path


class TestSingleContainerHelper:
    def test_single_module_level_definition(self):
        tree = ast.parse(BOOTSTRAP_SRC.read_text(encoding="utf-8"))
        defs = [
            n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == "_is_running_in_container"
        ]
        assert len(defs) == 1 and defs[0] in tree.body

    def test_detector_can_fail_on_a_duplicate(self):
        source = (
            "def _is_running_in_container():\n    return True\n"
            "async def start_target_runtime():\n"
            "    def _is_running_in_container():\n        return False\n"
        )
        tree = ast.parse(source)
        defs = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_is_running_in_container"
        ]
        assert len(defs) == 2

    def test_start_target_runtime_calls_the_shared_helper(self):
        tree = ast.parse(BOOTSTRAP_SRC.read_text(encoding="utf-8"))
        fn = next(
            n for n in tree.body
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "start_target_runtime"
        )
        called = {
            n.func.id for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert "_is_running_in_container" in called


class TestReadProjectName:
    def test_returns_name(self, tmp_path):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text('name: "proj"\nservices: {}\n', encoding="utf-8")
        assert bootstrap._read_project_name(compose) == "proj"

    def test_missing_file_raises_unwrapped(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            bootstrap._read_project_name(tmp_path / "docker-compose.yml")

    @pytest.mark.parametrize(
        "text",
        ["name: 5\n", "- a\n- b\n", "just a scalar\n", "services: {}\n", ""],
    )
    def test_non_string_name_raises(self, tmp_path, text):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text(text, encoding="utf-8")
        with pytest.raises(
            BootstrapError,
            match=r"Compose file at .* does not contain a string `name:` field; got: .*",
        ):
            bootstrap._read_project_name(compose)

    def test_whitespace_name_raises_like_missing(self, tmp_path):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text('name: "   "\nservices: {}\n', encoding="utf-8")
        with pytest.raises(BootstrapError) as exc:
            bootstrap._read_project_name(compose)
        assert str(exc.value) == (
            f"Compose file at {compose} does not contain a string `name:` field; "
            "got: '   '"
        )

    def test_missing_name_message_ends_with_none(self, tmp_path):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services: {}\n", encoding="utf-8")
        with pytest.raises(BootstrapError) as exc:
            bootstrap._read_project_name(compose)
        assert str(exc.value).endswith("got: None")


class TestTranslateToHostPath:
    def test_app_prefix_is_translated(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/app/data/p")) == Path(
            "/host/root/data/p"
        )

    def test_application_prefix_passes_through(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/application/p")) == Path(
            "/application/p"
        )

    @pytest.mark.parametrize("path", ["/application/p", "/elsewhere/p", "/app"])
    def test_pass_through_never_reads_host_root(self, monkeypatch, path):
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        assert bootstrap._translate_to_host_path(Path(path)) == Path(path)

    @pytest.mark.parametrize("value", [None, ""])
    def test_unset_or_empty_host_root_raises_for_app_path(self, monkeypatch, value):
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


class TestParseEnvFile:
    def test_comments_equals_and_quotes_by_value(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text(
            "\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\nM='x\"\nN=\"'z'\"\n",
            encoding="utf-8",
        )
        assert bootstrap._parse_env_file(env) == {
            "A": "b=c", "Q": "x", "D": "y", "M": "'x\"", "N": "'z'",
        }

    def test_later_declaration_wins_even_when_empty(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("K=first\nK=\nJ=1\nJ=2\n", encoding="utf-8")
        assert bootstrap._parse_env_file(env) == {"K": "", "J": "2"}

    def test_lone_quote_character_is_preserved(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("K='\n", encoding="utf-8")
        assert bootstrap._parse_env_file(env) == {"K": "'"}


class TestEnvMountGuard:
    async def test_missing_env_raises_before_compose(self, target, runtime):
        (target / ".env").unlink()
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == ENV_TEMPLATE.format(
            problem="Target .env file is missing",
            env_path=target / ".env",
            name="proj",
            root=target,
        )
        assert runtime.calls == []

    async def test_directory_at_env_raises_missing_before_compose(self, target, runtime):
        (target / ".env").unlink()
        (target / ".env").mkdir()
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value).startswith("Target .env file is missing: ")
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
    async def test_unset_host_root_raises_before_compose(self, target, runtime, content):
        (target / ".env").write_text(content, encoding="utf-8")
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == ENV_TEMPLATE.format(
            problem="Target .env file does not set HOST_PROJECT_ROOT",
            env_path=target / ".env",
            name="proj",
            root=target,
        )
        assert runtime.calls == []

    async def test_later_empty_declaration_wins(self, target, runtime):
        (target / ".env").write_text(
            f"HOST_PROJECT_ROOT={target}\nHOST_PROJECT_ROOT=\n", encoding="utf-8"
        )
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value).startswith(
            "Target .env file does not set HOST_PROJECT_ROOT: "
        )
        assert runtime.calls == []

    async def test_wrong_basename_raises_before_compose(self, target, runtime):
        (target / ".env").write_text("HOST_PROJECT_ROOT=/x/other\n", encoding="utf-8")
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == ENV_TEMPLATE.format(
            problem=(
                "Target .env sets HOST_PROJECT_ROOT to /x/other, "
                "which is not this target's own root"
            ),
            env_path=target / ".env",
            name="proj",
            root=target,
        )
        assert runtime.calls == []

    async def test_right_basename_wrong_prefix_raises_before_compose(
        self, target, runtime
    ):
        (target / ".env").write_text(
            "HOST_PROJECT_ROOT=/some/other/prefix/proj\n", encoding="utf-8"
        )
        with pytest.raises(BootstrapError, match="which is not this target's own root"):
            await bootstrap.start_target_runtime(target)
        assert runtime.calls == []

    async def test_compose_name_is_validated_before_env_and_subprocess(
        self, target, runtime
    ):
        (target / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        (target / ".env").unlink()
        with pytest.raises(BootstrapError, match="string `name:` field"):
            await bootstrap.start_target_runtime(target)
        assert runtime.calls == []

    async def test_missing_compose_raises_file_not_found(self, target, runtime):
        (target / "docker-compose.yml").unlink()
        with pytest.raises(FileNotFoundError):
            await bootstrap.start_target_runtime(target)
        assert runtime.calls == []

    async def test_relative_path_is_resolved_on_entry(self, target, runtime, monkeypatch):
        monkeypatch.chdir(target.parent)
        await bootstrap.start_target_runtime(Path("proj"))
        (args, kwargs), = runtime.compose_calls
        assert kwargs["cwd"] == str(target)


class TestContextAwareCwd:
    async def test_in_container_cwd_is_resolved_container_path(
        self, target, runtime, monkeypatch
    ):
        monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: True)
        await bootstrap.start_target_runtime(target)
        (args, kwargs), = runtime.compose_calls
        assert kwargs["cwd"] == str(target)
        assert isinstance(kwargs["cwd"], str)

    async def test_host_side_uses_translated_path(self, target, runtime, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        (target / ".env").write_text(
            "HOST_PROJECT_ROOT=/host/root/data/proj\n", encoding="utf-8"
        )
        _fake_app_resolve(monkeypatch, target)
        await bootstrap.start_target_runtime(target)
        (args, kwargs), = runtime.compose_calls
        assert kwargs["cwd"] == "/host/root/data/proj"
        assert isinstance(kwargs["cwd"], str)


class TestChildEnvironment:
    async def test_decoy_host_root_replaced_by_target_root(
        self, target, runtime, monkeypatch
    ):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/framework/root")
        await bootstrap.start_target_runtime(target)
        (args, kwargs), = runtime.compose_calls
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == str(target)

    async def test_in_container_app_path_env_carries_host_root(
        self, target, runtime, monkeypatch
    ):
        monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: True)
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        (target / ".env").write_text(
            "HOST_PROJECT_ROOT=/host/root/data/proj\n", encoding="utf-8"
        )
        _fake_app_resolve(monkeypatch, target)
        await bootstrap.start_target_runtime(target)
        (args, kwargs), = runtime.compose_calls
        assert kwargs["env"]["HOST_PROJECT_ROOT"] == "/host/root/data/proj"
        assert kwargs["cwd"] == "/app/data/proj"

    async def test_unrelated_env_var_survives(self, target, runtime, monkeypatch):
        monkeypatch.setenv("SOME_UNRELATED_VAR", "kept")
        await bootstrap.start_target_runtime(target)
        (args, kwargs), = runtime.compose_calls
        assert kwargs["env"]["SOME_UNRELATED_VAR"] == "kept"

    async def test_files_byte_identical_after_call(self, target, runtime):
        compose_before = (target / "docker-compose.yml").read_bytes()
        env_before = (target / ".env").read_bytes()
        await bootstrap.start_target_runtime(target)
        assert (target / "docker-compose.yml").read_bytes() == compose_before
        assert (target / ".env").read_bytes() == env_before

    async def test_compose_argv_only_carries_no_host_root(self, target, runtime):
        # Concerns argv only: the root travels in env=, which this test must not drop.
        await bootstrap.start_target_runtime(target)
        (args, kwargs), = runtime.compose_calls
        assert args == COMPOSE_ARGV

    async def test_compose_call_stream_kwargs(self, target, runtime):
        await bootstrap.start_target_runtime(target)
        (args, kwargs), = runtime.compose_calls
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert isinstance(kwargs["cwd"], str)

    async def test_compose_failure_raises_with_decoded_stderr(self, target, runtime):
        runtime.compose_returncode = 17
        runtime.compose_stderr = b"  boom \xff failure\n"
        with pytest.raises(BootstrapError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == "`docker compose up` failed (exit 17): boom � failure"
        assert runtime.ps_calls == []


class TestHealthCheck:
    async def test_poll_arguments(self, target, runtime):
        await bootstrap.start_target_runtime(target)
        (args, kwargs), = runtime.ps_calls
        assert args == (
            "docker", "ps", "--filter", "name=proj-delta", "--format", "{{.Status}}",
        )
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE

    async def test_success_decided_on_stdout_alone(self, target, runtime):
        runtime.ps_returncode = 1
        runtime.ps_stdout = b"Up 3 seconds\n"
        assert await bootstrap.start_target_runtime(target) is None
        assert len(runtime.ps_calls) == 1
        assert runtime.sleeps == []

    async def test_immediate_up_logs_and_returns(self, target, runtime, caplog):
        caplog.set_level(logging.INFO, logger=bootstrap.logger.name)
        await bootstrap.start_target_runtime(target)
        records = _records(caplog, "Target container %s-delta is up.")
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].getMessage() == "Target container proj-delta is up."
        assert runtime.sleeps == []

    async def test_retries_with_two_second_sleeps_until_up(self, target, runtime):
        runtime.ps_script = [b"", b"Exited (1)\n", b"Up 1 second\n"]
        await bootstrap.start_target_runtime(target)
        assert len(runtime.ps_calls) == 3
        assert runtime.sleeps == [2, 2]

    async def test_thirty_attempts_then_timeout(self, target, runtime):
        runtime.ps_stdout = b""
        with pytest.raises(TimeoutError) as exc:
            await bootstrap.start_target_runtime(target)
        assert str(exc.value) == (
            "Container proj-delta did not report an 'Up' status after 30 attempts."
        )
        assert len(runtime.ps_calls) == 30
        assert runtime.sleeps == [2] * 30
        assert bootstrap._HEALTH_CHECK_ATTEMPTS == 30

    async def test_up_in_stderr_does_not_count(self, target, runtime):
        runtime.ps_stdout = b"Exited (0)\n"
        runtime.ps_stderr = b"Up"
        with pytest.raises(TimeoutError):
            await bootstrap.start_target_runtime(target)
