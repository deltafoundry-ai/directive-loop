"""Tests for app.orchestrator.bootstrap and the scaffold template (§4.1, §4.2.1, §4.4.2, §4.6)."""
import ast
import asyncio
import logging
import re
import shutil
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

import app.orchestrator.bootstrap as bootstrap
from app.orchestrator.bootstrap import BlueprintValidationError, BootstrapError

REAL_ROOT = Path(__file__).resolve().parents[3]
REAL_TEMPLATE = REAL_ROOT / "scaffold" / "epoch-framework"
BOOTSTRAP_SRC = Path(bootstrap.__file__)

GOOD_COMPOSE = 'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:\n    image: x\n'
INVENTORY = [
    "docker-compose.yml", "Dockerfile", "pyproject.toml", "pytest.ini",
    "modules/core/pyproject.toml", "modules/orchestrator/pyproject.toml",
    "poetry.lock", "modules/core/poetry.lock", "modules/orchestrator/poetry.lock",
    "modules/core/src/app/__init__.py", "modules/core/src/app/core/__init__.py",
    "modules/orchestrator/src/app/__init__.py",
    "modules/orchestrator/src/app/orchestrator/__init__.py",
    "CLAUDE.md", "README.md", ".gitignore", ".env.example", ".python-version",
    ".claude/settings.json", ".claude/log_event.py", ".claude/guard_shell.py",
    ".claude/fence.py", "scripts/verify.py",
    "modules/orchestrator/scripts/__init__.py", "modules/orchestrator/scripts/__main__.py",
]


class FakeProc:
    def __init__(self, returncode=0, stderr=b""):
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return b"", self._stderr


class Calls(list):
    state: dict


@pytest.fixture
def git_calls():
    """Replace the subprocess spawn; record the argv of every call."""
    calls = Calls()
    state = {"rc": 0, "stderr": b""}

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        return FakeProc(state["rc"], state["stderr"])

    with patch("app.orchestrator.bootstrap.asyncio.create_subprocess_exec", fake_exec):
        calls.state = state
        yield calls


def seed_template(root: Path, compose: str = GOOD_COMPOSE, template: str = "epoch-framework") -> Path:
    t = root / "scaffold" / template
    (t / "modules" / "orchestrator" / "scripts").mkdir(parents=True)
    (t / "docker-compose.yml").write_text(compose)
    (t / "CLAUDE.md").write_text("# {{PROJECT_NAME}} general file\n")
    (t / "modules" / "orchestrator" / "scripts" / "__init__.py").write_text('"""s"""\n')
    (t / "modules" / "orchestrator" / "scripts" / "__main__.py").write_text("print('x')\n")
    return t


@pytest.fixture
def fw(tmp_path, monkeypatch):
    """A temporary framework root seeded with scaffold/<template>/ and blueprints/."""
    root = tmp_path / "fw"
    seed_template(root)
    (root / "blueprints" / "personas").mkdir(parents=True)
    (root / "blueprints" / "personas" / "P.md").write_text("persona {{PROJECT_NAME}}\n")
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    return root


def run(coro):
    return asyncio.run(coro)


def project_dirs(root: Path):
    d = root / "data"
    return list(d.iterdir()) if d.exists() else []


# --------------------------------------------------------------------------- helpers

class TestFrameworkRoot:
    def test_env_var_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "custom"))
        assert bootstrap._framework_root() == tmp_path / "custom"

    @pytest.mark.parametrize("empty", [None, ""])
    def test_app_used_when_env_unset_and_app_exists(self, monkeypatch, tmp_path, empty):
        monkeypatch.chdir(tmp_path)
        if empty is None:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", empty)
        with patch.object(Path, "exists", lambda self: str(self) == "/app"):
            assert bootstrap._framework_root() == Path("/app")

    def test_cwd_fallback_when_env_unset_and_app_absent(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        with patch.object(Path, "exists", lambda self: False):
            assert bootstrap._framework_root() == Path.cwd()

    def test_init_project_reads_root_only_through_framework_root(self, fw, git_calls, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        with patch.object(bootstrap, "_framework_root", lambda: fw):
            result = run(bootstrap.init_project("proj"))
        assert result == fw / "data" / "proj"
        assert result.is_dir()


class TestIsRunningInContainer:
    def test_single_module_level_definition(self):
        tree = ast.parse(BOOTSTRAP_SRC.read_text())
        defs = [n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name == "_is_running_in_container"]
        assert len(defs) == 1
        assert defs[0] in tree.body

    def test_false_ignores_env_vars(self, monkeypatch):
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        with patch.object(Path, "exists", lambda self: False):
            assert bootstrap._is_running_in_container() is False

    def test_true_when_dockerenv_exists(self):
        seen = []

        def fake(self):
            seen.append(str(self))
            return True
        with patch.object(Path, "exists", fake):
            assert bootstrap._is_running_in_container() is True
        assert seen == ["/.dockerenv"]


class TestNoModuleLevelYaml:
    def test_no_top_level_yaml_import(self):
        for node in ast.parse(BOOTSTRAP_SRC.read_text()).body:
            if isinstance(node, ast.Import):
                assert all(a.name.split(".")[0] != "yaml" for a in node.names)
            if isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "yaml"

    def test_copytree_oserror_propagates_unwrapped(self, fw, git_calls):
        with patch("app.orchestrator.bootstrap.shutil.copytree", side_effect=OSError("disk full")):
            with pytest.raises(OSError) as exc:
                run(bootstrap.init_project("proj"))
        assert type(exc.value) is OSError
        assert not isinstance(exc.value, BootstrapError)


# --------------------------------------------------------------------------- scaffold template (§4.1)

def _read(rel: str) -> str:
    return (REAL_TEMPLATE / rel).read_text()


def _compose_lines(section="delta"):
    return _read("docker-compose.yml").splitlines()


def _delta_volumes() -> list[str]:
    vols, in_vols = [], False
    for line in _read("docker-compose.yml").splitlines():
        if line.startswith("    volumes:"):
            in_vols = True
            continue
        if in_vols:
            if line.startswith("      - "):
                vols.append(line[8:].strip())
            else:
                break
    return vols


def _dockerfile_source_violations(lines):
    bad = []
    for line in lines:
        tokens = line.split()
        if len(tokens) < 3 or tokens[0].upper() not in ("COPY", "ADD"):
            continue
        sources = [t for t in tokens[1:-1] if not t.startswith("--")]
        for s in sources:
            s = s[2:] if s.startswith("./") else s
            if s in ("blueprints", "data") or s.startswith(("blueprints/", "data/")):
                bad.append(line)
                break
    return bad


def _pytest_asyncio_floor(rel: str):
    data = tomllib.loads(_read(rel))
    spec = data["tool"]["poetry"]["group"]["dev"]["dependencies"]["pytest-asyncio"]
    m = re.search(r"(\d+)\.(\d+)", spec)
    return int(m.group(1)), int(m.group(2))


class TestScaffoldInventory:
    @pytest.mark.parametrize("rel", INVENTORY)
    def test_inventory_file_exists(self, rel):
        assert (REAL_TEMPLATE / rel).is_file(), rel

    def test_inventory_has_25_entries(self):
        assert len(set(INVENTORY)) == 25


class TestScaffoldMustBullets:
    def test_b01_project_name_only_in_name_field_service_is_delta(self):
        text = _read("docker-compose.yml")
        hits = [ln for ln in text.splitlines() if "{{PROJECT_NAME}}" in ln]
        assert len(hits) == 1 and hits[0].startswith("name:")
        services = []
        in_services = False
        for ln in text.splitlines():
            if ln and not ln[0].isspace() and not ln.startswith("#"):
                in_services = ln.startswith("services:")
            elif in_services and re.match(r"^  \S", ln) and not ln.strip().startswith("#"):
                services.append(ln.strip())
        assert services == ["delta:"]

    def test_b02_no_container_name(self):
        assert "container_name" not in _read("docker-compose.yml")

    def test_b03_env_file(self):
        assert re.search(r"^    env_file:\n      - \.env$", _read("docker-compose.yml"), re.M)

    def test_b04_to_b06_mounts(self):
        vols = _delta_volumes()
        for src, dst in [("modules", "modules"), ("pytest.ini", "pytest.ini"), (".ai", ".ai"),
                         ("blueprints", "blueprints"), ("scaffold", "scaffold"), ("data", "data")]:
            assert f"${{HOST_PROJECT_ROOT}}/{src}:/app/{dst}" in vols
        assert "${HOST_PROJECT_ROOT}/CLAUDE.md:/app/CLAUDE.md:ro" in vols

    def test_volume_sources(self):
        vols = _delta_volumes()
        assert "/var/run/docker.sock:/var/run/docker.sock" in vols
        sources = [v.split(":")[0] for v in vols if v != "/var/run/docker.sock:/var/run/docker.sock"]
        assert len(sources) == 7
        assert all(s.startswith("${HOST_PROJECT_ROOT}/") for s in sources)
        assert not any(v.startswith("./") for v in vols)
        assert "{{PROJECT_ROOT}}" not in _read("docker-compose.yml")

    def test_b07_network(self):
        text = _read("docker-compose.yml")
        assert re.search(r"^networks:\n  delta_network:\n    driver: bridge$", text, re.M)
        assert re.search(r"^    networks:\n      - delta_network$", text, re.M)

    def test_b09_to_b11_environment_command_init(self):
        text = _read("docker-compose.yml")
        for entry in (
            "PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator",
            "DELTA_BLUEPRINTS_DIR=/app/blueprints",
            "PYTHONUNBUFFERED=1",
        ):
            assert f"      - {entry}\n" in text
        assert "    command: tail -f /dev/null\n" in text
        assert "    init: true\n" in text

    def test_b12_dockerfile_no_blueprints_or_data_copy(self):
        lines = _read("Dockerfile").splitlines()
        assert _dockerfile_source_violations(lines) == []
        for decoy in ("COPY --chown=x blueprints/ /app/blueprints",
                      "ADD blueprints/ /app/blueprints", "COPY ./data/ /app/data"):
            assert _dockerfile_source_violations([*lines, decoy]) == [decoy]

    def test_b13_workdir_is_app_at_every_module_copy(self):
        workdir, count = None, 0
        for line in _read("Dockerfile").splitlines():
            s = line.strip()
            if s.startswith("WORKDIR "):
                workdir = s.split(None, 1)[1]
            if s.startswith("COPY modules/"):
                count += 1
                assert workdir == "/app", s
        assert count == 3

    def test_b14_pytest_ini(self):
        lines = {ln.split("=", 1)[0].strip(): ln.split("=", 1)[1].strip()
                 for ln in _read("pytest.ini").splitlines() if "=" in ln}
        assert lines["asyncio_mode"] == "auto"
        assert lines["asyncio_default_fixture_loop_scope"] == "function"
        assert lines["filterwarnings"] == "error"

    @pytest.mark.parametrize("rel", ["pyproject.toml", "modules/core/pyproject.toml",
                                     "modules/orchestrator/pyproject.toml"])
    def test_b15_pytest_asyncio_floor(self, rel):
        assert _pytest_asyncio_floor(rel) >= (0, 24)

    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_b16_packages_key(self, module):
        data = tomllib.loads(_read(f"modules/{module}/pyproject.toml"))
        assert data["tool"]["poetry"]["packages"] == [{"include": "app", "from": "src"}]

    def test_b17_claude_dir(self):
        for f in ("settings.json", "log_event.py", "guard_shell.py", "fence.py"):
            assert (REAL_TEMPLATE / ".claude" / f).is_file()

    @pytest.mark.parametrize("module", ["core", "orchestrator"])
    def test_b18_locks_byte_equal_framework(self, module):
        rel = f"modules/{module}/poetry.lock"
        assert (REAL_TEMPLATE / rel).read_bytes() == (REAL_ROOT / rel).read_bytes()

    def test_b18_gitignore(self):
        lines = [ln.strip() for ln in _read(".gitignore").splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        assert ".env" in lines
        assert not any("poetry.lock" in ln for ln in lines)

    def test_b18_root_pyproject_pep621(self):
        data = tomllib.loads(_read("pyproject.toml"))
        assert "project" in data
        assert "packages" in data["tool"]["poetry"]

    def test_root_pytest_ini_pythonpath(self):
        text = (REAL_ROOT / "pytest.ini").read_text()
        assert "pythonpath = modules/core/src modules/orchestrator/src modules/orchestrator\n" in text

    def test_claude_md_is_general_project_file_not_persona(self):
        persona = (REAL_ROOT / "blueprints/personas/CLAUDE_CODING_AGENT.md").read_text()
        assert persona.strip()
        assert (REAL_ROOT / "CLAUDE.md").read_bytes() == (REAL_TEMPLATE / "CLAUDE.md").read_bytes()


class TestNamespacePackages:
    @pytest.mark.parametrize("path", [
        REAL_ROOT / "modules/core/src/app/__init__.py",
        REAL_ROOT / "modules/orchestrator/src/app/__init__.py",
        REAL_TEMPLATE / "modules/core/src/app/__init__.py",
        REAL_TEMPLATE / "modules/orchestrator/src/app/__init__.py",
    ])
    def test_extend_path_statements(self, path):
        body = [ast.dump(n) for n in ast.parse(path.read_text()).body]
        assert ast.dump(ast.parse("from pkgutil import extend_path").body[0]) in body
        assert ast.dump(ast.parse("__path__ = extend_path(__path__, __name__)").body[0]) in body


# --------------------------------------------------------------------------- Phase 1

class TestValidation:
    def test_validation_does_not_parse_yaml(self, fw, git_calls, monkeypatch):
        class Exploding:
            def __getattr__(self, attr):
                raise AssertionError("yaml used")
        monkeypatch.setitem(sys.modules, "yaml", Exploding())
        assert run(bootstrap.init_project("proj")) == fw / "data" / "proj"

    def test_accepts_services_with_trailing_comment(self, fw, git_calls):
        (fw / "scaffold/epoch-framework/docker-compose.yml").write_text(
            GOOD_COMPOSE.replace("services:", "services:  # comment"))
        assert run(bootstrap.init_project("proj")).is_dir()

    @pytest.mark.parametrize("compose", [
        'name: "{{PROJECT_NAME}}"\nservices:\n  delta:\n    image: "{{PROJECT_NAME}}"\n',
        'name: "{{PROJECT_NAME}}"\n  services:\n  delta:\n    image: x\n',
        'name: "{{PROJECT_NAME}}"\nservices:\n  delta-db:\n    image: x\n',
        'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\nnetworks:\n  delta:\n    driver: bridge\n',
        'name: "{{PROJECT_NAME}}"\n\nservices:\n  delta:  # c\n    image: x\n',
        'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\n',
    ])
    def test_invalid_compose_raises_and_leaves_nothing(self, fw, git_calls, compose):
        (fw / "scaffold/epoch-framework/docker-compose.yml").write_text(compose)
        with pytest.raises(BlueprintValidationError):
            run(bootstrap.init_project("proj"))
        assert project_dirs(fw) == []
        assert git_calls == []

    def test_column0_comment_between_services_and_delta_passes(self, fw, git_calls):
        (fw / "scaffold/epoch-framework/docker-compose.yml").write_text(
            'name: "{{PROJECT_NAME}}"\nservices:\n# comment\n  delta:\n    image: x\n')
        assert run(bootstrap.init_project("proj")).is_dir()

    def test_missing_compose_without_source_raises(self, fw, git_calls):
        (fw / "scaffold/epoch-framework/docker-compose.yml").unlink()
        with pytest.raises(BlueprintValidationError):
            run(bootstrap.init_project("proj"))
        assert project_dirs(fw) == []

    def test_shipped_template_bootstraps(self, tmp_path, monkeypatch, git_calls):
        root = tmp_path / "shipped"
        shutil.copytree(REAL_TEMPLATE, root / "scaffold" / "epoch-framework",
                        ignore=shutil.ignore_patterns("__pycache__"))
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        target = run(bootstrap.init_project("shipped-proj"))
        compose = (target / "docker-compose.yml").read_text()
        assert compose.startswith('name: "shipped-proj"')
        assert "{{PROJECT_NAME}}" not in compose
        assert re.search(r"^networks:", compose, re.M)


# --------------------------------------------------------------------------- Phases 2 & 3

class TestPhase2And3:
    @pytest.mark.parametrize("with_template", [True, False])
    def test_existing_target_raises(self, fw, git_calls, with_template):
        if not with_template:
            shutil.rmtree(fw / "scaffold" / "epoch-framework")
        (fw / "data" / "proj").mkdir(parents=True)
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.init_project("proj"))
        assert str(exc.value) == f"Project directory already exists: {fw / 'data' / 'proj'}"
        assert git_calls == []

    def test_missing_template_creates_bare_project(self, fw, git_calls, caplog):
        shutil.rmtree(fw / "scaffold" / "epoch-framework")
        with caplog.at_level(logging.INFO, logger="app.orchestrator.bootstrap"):
            target = run(bootstrap.init_project("proj"))
        assert target == fw / "data" / "proj" and target.is_dir()
        msgs = [r.getMessage() for r in caplog.records if r.name == "app.orchestrator.bootstrap"]
        assert msgs.count(
            f"Template subdirectory absent, creating bare project: {fw / 'scaffold' / 'epoch-framework'}"
        ) == 1

    def test_phase3_templates_exact_suffix_set(self, fw, git_calls):
        t = fw / "scaffold" / "epoch-framework"
        (t / "a" / "b").mkdir(parents=True)
        (t / "sub").mkdir()
        files = {"root.yml": "x: {{PROJECT_NAME}}", "a/b/deep.yaml": "x: {{PROJECT_NAME}}",
                 "p.toml": 'n = "{{PROJECT_NAME}}"', "sub/d.md": "# {{PROJECT_NAME}}",
                 "code.py": "N = '{{PROJECT_NAME}}'", "note.txt": "{{PROJECT_NAME}}"}
        for rel, text in files.items():
            (t / rel).write_text(text)
        target = run(bootstrap.init_project("zed"))
        for rel in ("root.yml", "a/b/deep.yaml", "p.toml", "sub/d.md"):
            assert "{{PROJECT_NAME}}" not in (target / rel).read_text()
            assert "zed" in (target / rel).read_text()
        assert (target / "code.py").read_text() == files["code.py"]
        assert (target / "note.txt").read_text() == files["note.txt"]

    def test_no_host_path_substitution(self, fw, git_calls, monkeypatch):
        t = fw / "scaffold" / "epoch-framework"
        (t / "docker-compose.yml").write_text(
            GOOD_COMPOSE + "    volumes:\n      - ${HOST_PROJECT_ROOT}/modules:/app/modules\n")
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/host/path")
        target = run(bootstrap.init_project("proj"))
        text = (target / "docker-compose.yml").read_text()
        assert "/decoy/host/path" not in text
        assert "${HOST_PROJECT_ROOT}/modules:/app/modules" in text
        assert "{{PROJECT_ROOT}}" not in BOOTSTRAP_SRC.read_text()

    def test_scripts_stubs_arrive_as_regular_files(self, fw, git_calls):
        target = run(bootstrap.init_project("proj"))
        for f in ("__init__.py", "__main__.py"):
            p = target / "modules" / "orchestrator" / "scripts" / f
            assert p.is_file() and not p.is_symlink()


# --------------------------------------------------------------------------- Phase 4

class TestPhase4AssetTrees:
    def test_unprescribed_subtrees_arrive(self, fw, git_calls):
        (fw / "blueprints" / "brand_new_subtree").mkdir()
        (fw / "blueprints" / "brand_new_subtree" / "x.txt").write_text("hi")
        target = run(bootstrap.init_project("proj"))
        assert (target / "blueprints" / "brand_new_subtree" / "x.txt").read_text() == "hi"

    def test_every_tree_arrives(self, fw, git_calls):
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            (fw / tree).mkdir(exist_ok=True)
            (fw / tree / "seed_entry.txt").write_text(tree)
        target = run(bootstrap.init_project("proj"))
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert (target / tree / "seed_entry.txt").read_text() == tree

    def test_tuple_is_arity_two(self):
        assert bootstrap._REPLICATED_ASSET_TREES == ("blueprints", "scaffold")

    def test_named_paths_arrive(self, fw, git_calls):
        target = run(bootstrap.init_project("proj"))
        assert (target / "scaffold" / "epoch-framework" / "docker-compose.yml").is_file()

    def test_stale_blueprints_in_template_are_wiped(self, fw, git_calls):
        t = fw / "scaffold" / "epoch-framework"
        (t / "blueprints").mkdir()
        (t / "blueprints" / "stale.txt").write_text("stale")
        target = run(bootstrap.init_project("proj"))
        assert not (target / "blueprints" / "stale.txt").exists()
        assert (target / "blueprints" / "personas" / "P.md").is_file()

    def test_missing_asset_tree_skips_and_continues(self, fw, git_calls, caplog):
        shutil.rmtree(fw / "blueprints")
        with caplog.at_level(logging.INFO, logger="app.orchestrator.bootstrap"):
            target = run(bootstrap.init_project("proj"))
        assert not (target / "blueprints").exists()
        assert (target / "scaffold").is_dir()
        msgs = [r.getMessage() for r in caplog.records if r.name == "app.orchestrator.bootstrap"]
        assert msgs == [f"Replication source absent, skipping: {fw / 'blueprints'}"]

    def test_docs_do_not_travel(self, fw, git_calls):
        (fw / "docs").mkdir()
        (fw / "docs" / "guide.md").write_text("doc")
        (fw / "README.md").write_text("readme")
        target = run(bootstrap.init_project("proj"))
        assert not (target / "docs").exists()
        assert not (target / "README.md").exists()

    @pytest.mark.parametrize("persona", ["CLAUDE_CODING_AGENT.md", "LEAD_SYSTEMS_ENGINEER.md"])
    def test_engine_personas_cite_no_docs(self, persona):
        path = REAL_ROOT / "blueprints" / "personas" / persona
        assert path.is_file()
        assert not re.search(r"docs/\S+\.md", path.read_text())

    def test_placeholders_preserved_in_replicated_trees(self, fw, git_calls):
        (fw / "scaffold" / "epoch-framework" / "README.md").write_text("# {{PROJECT_NAME}}\n")
        target = run(bootstrap.init_project("proj"))
        for tree in bootstrap._REPLICATED_ASSET_TREES:
            assert any("{{PROJECT_NAME}}" in p.read_text() for p in (target / tree).rglob("*.md")), tree
        assert "{{PROJECT_NAME}}" not in (target / "CLAUDE.md").read_text()


class TestPhase45Retired:
    def test_target_claude_md_is_template_copy(self, tmp_path, monkeypatch, git_calls):
        root = tmp_path / "shipped"
        shutil.copytree(REAL_TEMPLATE, root / "scaffold" / "epoch-framework",
                        ignore=shutil.ignore_patterns("__pycache__"))
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        target = run(bootstrap.init_project("proj"))
        persona = (REAL_ROOT / "blueprints/personas/CLAUDE_CODING_AGENT.md").read_bytes()
        assert (target / "CLAUDE.md").read_bytes() == (REAL_TEMPLATE / "CLAUDE.md").read_bytes()
        assert (target / "CLAUDE.md").read_bytes() != persona

    def test_framework_claude_md_is_general_project_file(self):
        framework_md = REAL_ROOT / "CLAUDE.md"
        assert framework_md.is_file()
        assert framework_md.read_bytes() == (REAL_TEMPLATE / "CLAUDE.md").read_bytes()
        assert "You are the **Claude Coding Agent**" not in framework_md.read_text()


# --------------------------------------------------------------------------- Phase 4.6 + source root

HOOK_SETTINGS = '{"hooks": {"Keep": [{"hooks": [{"command": "keep"}, {"command": "python3 x/guard_shell.py"}]}], "OnlyGuard": [{"hooks": [{"command": "python3 guard_shell.py"}]}]}}'


def seed_hooks(root: Path, settings: str | None = None) -> Path:
    hook_dir = root / "scaffold" / "epoch-framework" / ".claude"
    hook_dir.mkdir(parents=True, exist_ok=True)
    for f in ("log_event.py", "fence.py", "guard_shell.py"):
        (hook_dir / f).write_bytes(f"# {f}\n".encode())
    (hook_dir / "settings.json").write_text(settings if settings is not None else HOOK_SETTINGS)
    return hook_dir


@pytest.fixture
def satellite(tmp_path):
    sat = tmp_path / "sat"
    (sat / "scaffold" / "epoch-framework").mkdir(parents=True)
    (sat / "scaffold" / "epoch-framework" / "NOTE.md").write_text("sat {{PROJECT_NAME}}\n")
    (sat / "blueprints" / "personas").mkdir(parents=True)
    (sat / "blueprints" / "personas" / "SAT_PERSONA.md").write_text("sat persona\n")
    return sat


class TestPhase46Satellite:
    def test_satellite_without_compose_builds(self, fw, satellite, git_calls):
        (fw / "blueprints" / "framework_only.md").write_text("fw")
        target = run(bootstrap.init_project("proj", source=str(satellite)))
        assert target == fw / "data" / "proj"
        assert (target / "NOTE.md").read_text() == "sat proj\n"
        assert (target / "blueprints" / "personas" / "SAT_PERSONA.md").is_file()
        assert (target / "scaffold" / "epoch-framework" / "NOTE.md").is_file()
        assert not (target / "blueprints" / "framework_only.md").exists()
        assert not (target / "blueprints" / "personas" / "P.md").exists()
        assert not (target / "scaffold" / "epoch-framework" / "docker-compose.yml").exists()
        assert not (satellite / "data").exists()

    def test_satellite_compose_without_delta_raises(self, fw, satellite, git_calls):
        (satellite / "scaffold/epoch-framework/docker-compose.yml").write_text(
            'name: "{{PROJECT_NAME}}"\nservices:\n  web:\n    image: x\n')
        with pytest.raises(BlueprintValidationError):
            run(bootstrap.init_project("proj", source=str(satellite)))
        assert project_dirs(fw) == [] and git_calls == []

    def test_hooks_installed_and_guard_removed(self, fw, satellite, git_calls):
        hook_dir = seed_hooks(fw)
        target = run(bootstrap.init_project("proj", source=str(satellite)))
        out = target / ".claude"
        assert (out / "log_event.py").read_bytes() == (hook_dir / "log_event.py").read_bytes()
        assert (out / "fence.py").read_bytes() == (hook_dir / "fence.py").read_bytes()
        assert not (out / "guard_shell.py").exists()
        import json
        assert json.loads((out / "settings.json").read_text()) == {
            "hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}}
        assert (out / "settings.json").read_text().endswith("}\n")

    def test_real_template_hooks_keep_non_guard_commands_in_order(self, fw, satellite, git_calls):
        import json
        real = REAL_TEMPLATE / ".claude"
        seed_hooks(fw, (real / "settings.json").read_text())
        data = json.loads((real / "settings.json").read_text())
        data["hooks"]["Extra"] = [{"hooks": [{"command": "python3 guard_shell.py"}]}]
        (fw / "scaffold/epoch-framework/.claude/settings.json").write_text(json.dumps(data))
        for f in ("log_event.py", "fence.py"):
            shutil.copyfile(real / f, fw / "scaffold/epoch-framework/.claude" / f)
        target = run(bootstrap.init_project("proj", source=str(satellite)))
        got = json.loads((target / ".claude/settings.json").read_text())

        def cmds(cfg):
            return [h["command"] for ev in cfg["hooks"].values() for e in ev for h in e["hooks"]
                    if "guard_shell.py" not in h["command"]]
        orig = json.loads((real / "settings.json").read_text())
        assert cmds(got) == cmds(orig)
        assert "Extra" not in got["hooks"]
        assert set(got["hooks"]) == set(orig["hooks"])
        assert (target / ".claude/log_event.py").read_bytes() == (real / "log_event.py").read_bytes()
        assert (target / ".claude/fence.py").read_bytes() == (real / "fence.py").read_bytes()

    def test_empty_entries_removed(self, fw, satellite, git_calls):
        import json
        seed_hooks(fw, '{"hooks": {"Keep": [{"hooks": [{"command": "keep"}]}, {"matcher": "X"}], '
                       '"Bare": [{"matcher": "X"}], "Empty": [{"hooks": []}]}}')
        target = run(bootstrap.init_project("proj", source=str(satellite)))
        assert json.loads((target / ".claude/settings.json").read_text()) == {
            "hooks": {"Keep": [{"hooks": [{"command": "keep"}]}]}}

    def test_no_hook_source_skips(self, fw, satellite, git_calls, caplog):
        with caplog.at_level(logging.INFO, logger="app.orchestrator.bootstrap"):
            target = run(bootstrap.init_project("proj", source=str(satellite)))
        assert not (target / ".claude").exists()
        hook_dir = fw / "scaffold" / "epoch-framework" / ".claude"
        msgs = [r.getMessage() for r in caplog.records]
        assert msgs.count(f"Event hook source absent, skipping: {hook_dir}") == 1

    @pytest.mark.parametrize("missing", ["settings.json", "log_event.py", "fence.py"])
    def test_any_missing_hook_file_skips(self, fw, satellite, git_calls, caplog, missing):
        hook_dir = seed_hooks(fw)
        (hook_dir / missing).unlink()
        with caplog.at_level(logging.INFO, logger="app.orchestrator.bootstrap"):
            target = run(bootstrap.init_project("proj", source=str(satellite)))
        assert not (target / ".claude").exists()
        msgs = [r.getMessage() for r in caplog.records]
        assert msgs.count(f"Event hook source absent, skipping: {hook_dir}") == 1

    def test_factory_build_has_template_settings_and_no_source_record(self, tmp_path, monkeypatch, git_calls):
        root = tmp_path / "shipped"
        shutil.copytree(REAL_TEMPLATE, root / "scaffold" / "epoch-framework",
                        ignore=shutil.ignore_patterns("__pycache__"))
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        target = run(bootstrap.init_project("proj"))
        assert (target / ".claude/settings.json").read_bytes() == (REAL_TEMPLATE / ".claude/settings.json").read_bytes()
        assert not (target / ".ai").exists()

    def test_relative_source_records_resolved_path(self, fw, satellite, git_calls, monkeypatch):
        monkeypatch.chdir(satellite.parent)
        target = run(bootstrap.init_project("proj", source="sat"))
        assert (target / ".ai" / "source_root").read_text() == f"{satellite.resolve()}\n"


class TestSourceRootErrors:
    @pytest.mark.parametrize("kind", ["missing", "file"])
    def test_non_directory_source(self, fw, git_calls, tmp_path, kind):
        bad = tmp_path / "nope"
        if kind == "file":
            bad.write_text("x")
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.init_project("proj", source=str(bad)))
        assert str(exc.value) == f"Source root is not a directory: {bad}"
        assert project_dirs(fw) == [] and git_calls == []

    @pytest.mark.parametrize("kind", ["direct", "symlink", "dotdot"])
    def test_source_resolving_to_framework_root(self, fw, git_calls, tmp_path, kind):
        if kind == "direct":
            src = fw
        elif kind == "symlink":
            src = tmp_path / "link"
            src.symlink_to(fw)
        else:
            src = fw / "blueprints" / ".."
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.init_project("proj", source=str(src)))
        assert str(exc.value) == (
            f"{src} is the framework root: a framework build takes no --source; omit it")
        assert project_dirs(fw) == [] and git_calls == []

    def test_symlinked_framework_root_real_path_refused(self, fw, git_calls, tmp_path, monkeypatch):
        link = tmp_path / "fwlink"
        link.symlink_to(fw)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.init_project("proj", source=str(fw)))
        assert str(exc.value) == (
            f"{fw} is the framework root: a framework build takes no --source; omit it")
        assert git_calls == []

    def test_satellite_with_framework_last_component_builds(self, fw, git_calls, tmp_path):
        sat = tmp_path / "elsewhere" / fw.name
        (sat / "scaffold" / "epoch-framework").mkdir(parents=True)
        target = run(bootstrap.init_project("proj", source=str(sat)))
        assert target == fw / "data" / "proj"


# --------------------------------------------------------------------------- Phases 5 & 6

class TestPhase5Env:
    def test_env_is_empty_regular_file_even_when_template_has_one(self, fw, git_calls):
        (fw / "scaffold/epoch-framework/.env").write_text("GOOGLE_API_KEY=probe")
        target = run(bootstrap.init_project("proj"))
        env = target / ".env"
        assert env.is_file() and not env.is_symlink()
        assert env.stat().st_size == 0


class TestPhase6GitInit:
    def test_phase6_git_init_only_inits(self, fw, git_calls):
        run(bootstrap.init_project("proj"))
        assert git_calls == [("git", "init")]

    def test_git_init_failure_message(self, fw, git_calls):
        git_calls.state.update(rc=128, stderr=b"fatal: boom\n")
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.init_project("proj"))
        assert str(exc.value) == f"git init failed in {fw / 'data' / 'proj'} (exit 128): fatal: boom"

    def test_real_git_init_creates_repo(self, fw):
        target = run(bootstrap.init_project("proj"))
        assert (target / ".git").is_dir()

    def test_init_project_logs_only_the_registered_info_lines(self, fw, git_calls, caplog):
        registered = (
            "Replication source absent, skipping: ",
            "Template subdirectory absent, creating bare project: ",
            "Event hook source absent, skipping: ",
        )
        shutil.rmtree(fw / "blueprints")
        with caplog.at_level(logging.INFO):
            run(bootstrap.init_project("proj"))
        infos = [r.getMessage() for r in caplog.records
                 if r.name == "app.orchestrator.bootstrap" and r.levelno == logging.INFO]
        assert infos and all(m.startswith(registered) for m in infos)
        assert not any("initialized" in m.lower() for m in infos)

    def test_return_value_is_not_resolved(self, fw, git_calls, tmp_path, monkeypatch):
        link = tmp_path / "link-root"
        link.symlink_to(fw)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(link))
        result = run(bootstrap.init_project("proj"))
        assert result == link / "data" / "proj"
        assert result != (fw / "data" / "proj")


# --------------------------------------------------------------------------- M7: runtime integration

import os  # noqa: E402
import signal  # noqa: E402
import time  # noqa: E402
from unittest.mock import AsyncMock, call  # noqa: E402

_REAL_EXEC = asyncio.create_subprocess_exec
_REAL_PATH_METHODS = {n: getattr(Path, n) for n in ("resolve", "is_file", "exists", "open")}
REPL = "\N{REPLACEMENT CHARACTER}"


def expected_guard_message(problem: str, root: Path, name: str | None = None) -> str:
    return (
        f"{problem}: {root / '.env'}. Target '{name or root.name}' must set HOST_PROJECT_ROOT to its "
        f"own host-absolute root, exactly: {root}. Copy .env.example to .env and set that value. "
        "It is the HOST_PROJECT_ROOT the target container receives in its own environment via "
        "`env_file`, and the one a manual `docker compose` run from the target directory "
        "interpolates into the volume paths."
    )


class DockerProc:
    pid = 2**22 + 12345  # never a live process group

    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self._out = stdout
        self._err = stderr

    async def communicate(self):
        return self._out, self._err

    async def wait(self):
        return self.returncode


class Docker:
    """Records every spawned docker call; scripted results for compose and for each ps poll."""

    def __init__(self):
        self.calls: list[tuple[tuple, dict]] = []
        self.compose = DockerProc()
        self.ps_results: list[DockerProc] = [DockerProc(stdout=b"Up 1 second\n")]

    @property
    def compose_calls(self):
        return [c for c in self.calls if c[0][1] == "compose"]

    @property
    def ps_calls(self):
        return [c for c in self.calls if c[0][1] == "ps"]

    async def spawn(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args[1] == "compose":
            return self.compose
        i = len(self.ps_calls) - 1
        return self.ps_results[min(i, len(self.ps_results) - 1)]


@pytest.fixture
def docker(monkeypatch):
    d = Docker()
    monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", d.spawn)
    return d


@pytest.fixture
def sleeps(monkeypatch):
    m = AsyncMock()
    monkeypatch.setattr(bootstrap.asyncio, "sleep", m)
    return m


@pytest.fixture
def in_container(monkeypatch):
    state = {"value": False}
    monkeypatch.setattr(bootstrap, "_is_running_in_container", lambda: state["value"])
    return state


def make_target(tmp_path: Path, env: str | None = "AUTO", compose: str = "name: demo\n") -> Path:
    target = (tmp_path / "tgt-proj").resolve()
    target.mkdir()
    (target / "docker-compose.yml").write_text(compose)
    if env == "AUTO":
        env = f"HOST_PROJECT_ROOT={target}\n"
    if env is not None:
        (target / ".env").write_text(env)
    return target


@pytest.fixture
def target(tmp_path, monkeypatch, in_container):
    monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
    return make_target(tmp_path)


@pytest.fixture
def app_target(tmp_path, monkeypatch, in_container):
    """A target whose files live under tmp_path but which reports an ``/app/data/<name>`` path."""
    real = (tmp_path / "real-proj").resolve()
    real.mkdir()
    fake = Path("/app/data/proj")
    (real / "docker-compose.yml").write_text("name: demo\n")
    (real / ".env").write_text("HOST_PROJECT_ROOT=/host/root/data/proj\n")
    monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")

    def remap(p):
        s = str(p)
        return real / Path(s).relative_to(fake) if s == str(fake) or s.startswith(str(fake) + "/") else p

    def fake_resolve(self, *a, **k):
        return fake if self == real else _REAL_PATH_METHODS["resolve"](self, *a, **k)

    for name in ("is_file", "exists", "open"):
        orig = _REAL_PATH_METHODS[name]
        monkeypatch.setattr(Path, name, lambda self, *a, _o=orig, **k: _o(remap(self), *a, **k))
    monkeypatch.setattr(Path, "resolve", fake_resolve)
    return real


class TestTranslateToHostPath:
    def test_prefix_checked_before_env_read(self, monkeypatch):
        monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        for p in ("/application/p", "/elsewhere/p", "/app"):
            assert bootstrap._translate_to_host_path(Path(p)) == Path(p)

    @pytest.mark.parametrize("value", [None, ""])
    def test_unset_or_empty_raises(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("HOST_PROJECT_ROOT", raising=False)
        else:
            monkeypatch.setenv("HOST_PROJECT_ROOT", value)
        with pytest.raises(BootstrapError) as exc:
            bootstrap._translate_to_host_path(Path("/app/data/p"))
        assert str(exc.value) == (
            "HOST_PROJECT_ROOT environment variable is required to translate container paths "
            "for the Docker daemon.")

    def test_maps_app_prefix(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        assert bootstrap._translate_to_host_path(Path("/app/data/p")) == Path("/host/root/data/p")


class TestReadProjectName:
    def test_missing_file_raises_file_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            bootstrap._read_project_name(tmp_path / "nope.yml")

    def test_returns_stripped_name(self, tmp_path):
        f = tmp_path / "c.yml"
        f.write_text('name: " demo "\n')
        assert bootstrap._read_project_name(f) == "demo"

    def test_blank_name_raises_with_repr(self, tmp_path):
        f = tmp_path / "c.yml"
        f.write_text('name: "   "\n')
        with pytest.raises(BootstrapError) as exc:
            bootstrap._read_project_name(f)
        assert str(exc.value).endswith("got: '   '")

    @pytest.mark.parametrize("text", ["name: 5\n", "- a\n- b\n", "just a scalar\n", "services: {}\n", ""])
    def test_non_string_name_raises(self, tmp_path, text):
        f = tmp_path / "c.yml"
        f.write_text(text)
        with pytest.raises(BootstrapError,
                           match=r"Compose file at .* does not contain a string `name:` field; got: .*"):
            bootstrap._read_project_name(f)


class TestParseEnvFile:
    def test_quote_and_comment_rules(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("\n# comment\nno equals here\n A = b=c \nQ='x'\nD=\"y\"\nM='x\"\nN=\"'z'\"\n")
        assert bootstrap._parse_env_file(f) == {"A": "b=c", "Q": "x", "D": "y", "M": "'x\"", "N": "'z'"}

    def test_single_quote_character_kept(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("K='\n")
        assert bootstrap._parse_env_file(f) == {"K": "'"}

    def test_later_empty_declaration_wins(self, tmp_path):
        f = tmp_path / ".env"
        f.write_text("H=/root\nH=\n")
        assert bootstrap._parse_env_file(f) == {"H": ""}


class TestEnvMountGuard:
    def test_missing_env_raises_before_compose(self, tmp_path, target, docker):
        (target / ".env").unlink()
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == expected_guard_message("Target .env file is missing", target)
        assert docker.calls == []

    def test_directory_env_raises_missing_before_compose(self, target, docker):
        (target / ".env").unlink()
        (target / ".env").mkdir()
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == expected_guard_message("Target .env file is missing", target)
        assert docker.calls == []

    @pytest.mark.parametrize("content", [
        "", "OTHER=1\n", "HOST_PROJECT_ROOT=\n", 'HOST_PROJECT_ROOT=""\n',
        "# HOST_PROJECT_ROOT=/somewhere\n"])
    def test_unset_host_root_raises_before_compose(self, target, docker, content):
        (target / ".env").write_text(content)
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == expected_guard_message("Target .env file does not set HOST_PROJECT_ROOT", target)
        assert docker.calls == []

    def test_later_empty_declaration_wins(self, target, docker):
        (target / ".env").write_text(f"HOST_PROJECT_ROOT={target}\nHOST_PROJECT_ROOT=\n")
        with pytest.raises(BootstrapError, match="Target .env file does not set HOST_PROJECT_ROOT"):
            run(bootstrap.start_target_runtime(target))
        assert docker.calls == []

    @pytest.mark.parametrize("which", ["basename", "prefix"])
    def test_wrong_root_raises_before_compose(self, target, docker, tmp_path, which):
        wrong = tmp_path / "other-name" if which == "basename" else Path("/elsewhere") / target.name
        (target / ".env").write_text(f"HOST_PROJECT_ROOT={wrong}\n")
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == expected_guard_message(
            f"Target .env sets HOST_PROJECT_ROOT to {wrong}, which is not this target's own root", target)
        assert docker.calls == []

    def test_missing_compose_file_propagates(self, target, docker):
        (target / "docker-compose.yml").unlink()
        with pytest.raises(FileNotFoundError):
            run(bootstrap.start_target_runtime(target))


class TestComposeInvocation:
    def test_argv_only_carries_no_host_root(self, target, docker, sleeps):
        # argv only: the root travels in env=, so do not "restore" this test by deleting env=.
        run(bootstrap.start_target_runtime(target))
        args, _ = docker.compose_calls[0]
        assert args == ("docker", "compose", "up", "-d", "--build")

    def test_compose_kwargs(self, target, docker, sleeps):
        run(bootstrap.start_target_runtime(target))
        _, kw = docker.compose_calls[0]
        assert kw["stdin"] == asyncio.subprocess.DEVNULL
        assert kw["stdout"] == asyncio.subprocess.PIPE
        assert kw["stderr"] == asyncio.subprocess.PIPE
        assert isinstance(kw["cwd"], str)
        assert kw["start_new_session"] is True

    def test_decoy_host_root_replaced_by_target_root(self, target, docker, sleeps, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/decoy/framework")
        run(bootstrap.start_target_runtime(target))
        assert docker.compose_calls[0][1]["env"]["HOST_PROJECT_ROOT"] == str(target)

    def test_unrelated_env_var_survives(self, target, docker, sleeps, monkeypatch):
        monkeypatch.setenv("M7_UNRELATED_PROBE", "kept")
        run(bootstrap.start_target_runtime(target))
        assert docker.compose_calls[0][1]["env"]["M7_UNRELATED_PROBE"] == "kept"

    def test_files_byte_identical_after_call(self, target, docker, sleeps):
        before = [(target / n).read_bytes() for n in ("docker-compose.yml", ".env")]
        run(bootstrap.start_target_runtime(target))
        assert [(target / n).read_bytes() for n in ("docker-compose.yml", ".env")] == before

    def test_compose_failure_raises_with_decoded_stderr(self, target, docker):
        docker.compose = DockerProc(returncode=17, stderr=b"  boom \xff failure\n")
        with pytest.raises(BootstrapError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == f"`docker compose up` failed (exit 17): boom {REPL} failure"
        assert docker.ps_calls == []


class TestContextAwareCwd:
    def test_in_container_app_path_env_carries_host_root(self, app_target, docker, sleeps, in_container):
        in_container["value"] = True
        run(bootstrap.start_target_runtime(app_target))
        _, kw = docker.compose_calls[0]
        assert kw["cwd"] == "/app/data/proj"
        assert kw["env"]["HOST_PROJECT_ROOT"] == "/host/root/data/proj"

    def test_host_side_uses_translated_path(self, app_target, docker, sleeps, in_container):
        in_container["value"] = False
        run(bootstrap.start_target_runtime(app_target))
        _, kw = docker.compose_calls[0]
        assert kw["cwd"] == "/host/root/data/proj"
        assert kw["env"]["HOST_PROJECT_ROOT"] == "/host/root/data/proj"

    def test_in_container_plain_path_cwd_is_container_path(self, target, docker, sleeps, in_container):
        in_container["value"] = True
        run(bootstrap.start_target_runtime(target))
        assert docker.compose_calls[0][1]["cwd"] == str(target)


class TestHealthCheck:
    def test_poll_arguments(self, target, docker, sleeps):
        run(bootstrap.start_target_runtime(target))
        args, kw = docker.ps_calls[0]
        assert args == ("docker", "ps", "--filter", "name=demo-delta", "--format", "{{.Status}}")
        assert kw["stdin"] == asyncio.subprocess.DEVNULL
        assert kw["stdout"] == asyncio.subprocess.PIPE
        assert kw["stderr"] == asyncio.subprocess.PIPE
        assert kw["start_new_session"] is True

    def test_immediate_up_logs_and_returns(self, target, docker, sleeps, caplog):
        with caplog.at_level(logging.INFO, logger="app.orchestrator.bootstrap"):
            assert run(bootstrap.start_target_runtime(target)) is None
        assert "Target container demo-delta is up." in [r.getMessage() for r in caplog.records]
        assert len(docker.ps_calls) == 1
        assert sleeps.await_count == 0

    def test_success_decided_on_stdout_alone(self, target, docker, sleeps):
        docker.ps_results = [DockerProc(returncode=1, stdout=b"Up 3 seconds\n")]
        run(bootstrap.start_target_runtime(target))
        assert len(docker.ps_calls) == 1

    def test_up_on_stderr_is_not_success(self, target, docker, sleeps):
        docker.ps_results = [DockerProc(stdout=b"Exited (0)\n", stderr=b"Up")]
        with pytest.raises(TimeoutError):
            run(bootstrap.start_target_runtime(target))

    def test_nonzero_poll_without_up_retries_then_succeeds(self, target, docker, sleeps):
        docker.ps_results = [DockerProc(returncode=1), DockerProc(stdout=b"Up 1 second\n")]
        run(bootstrap.start_target_runtime(target))
        assert len(docker.ps_calls) == 2
        assert sleeps.await_args_list == [call(2)]

    def test_thirty_failed_attempts_raise_timeout(self, target, docker, sleeps):
        docker.ps_results = [DockerProc(stdout=b"")]
        with pytest.raises(TimeoutError) as exc:
            run(bootstrap.start_target_runtime(target))
        assert str(exc.value) == "Container demo-delta did not report an 'Up' status after 30 attempts."
        assert len(docker.ps_calls) == 30
        assert sleeps.call_count == 30
        assert sleeps.await_args_list == [call(2)] * 30


# ---- bounded docker calls, with real child processes standing in for `docker`

def _shell_exec(scripts: dict, pidfile: Path):
    """Replacement spawn: run ``scripts[args[1]]`` (or a list per call) under ``sh -c``."""
    counts: dict[str, int] = {}

    async def spawn(*args, **kwargs):
        kind = args[1]
        script = scripts[kind]
        if isinstance(script, list):
            script = script[min(counts.get(kind, 0), len(script) - 1)]
        counts[kind] = counts.get(kind, 0) + 1
        return await _REAL_EXEC("sh", "-c", script.replace("PIDFILE", str(pidfile)), **{
            k: v for k, v in kwargs.items() if k not in ("cwd", "env")})
    return spawn


def _pid_dead(pid: int, wait: float = 3.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (OSError, IndexError):
            return True
        time.sleep(0.05)
    return False


def _grandchild(pidfile: Path) -> int:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        time.sleep(0.02)
    raise AssertionError("grandchild pid never written")


def run_settled(coro):
    """Run ``coro``, then let the loop close killed children's pipe transports before it ends."""
    async def settled():
        try:
            return await coro
        finally:
            await asyncio.sleep(0.2)
    return asyncio.run(settled())


HANG = "sleep 30& echo $! > PIDFILE; wait"
EXITED_HOLDER = "sleep 30 & echo $! > PIDFILE; exit 0"
UP = "echo 'Up 1 second'"


@pytest.fixture
def real_docker(monkeypatch, tmp_path):
    pidfile = tmp_path / "grandchild.pid"

    def install(scripts):
        monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", _shell_exec(scripts, pidfile))
    install.pidfile = pidfile
    return install


class TestTimeoutsAndProcessGroups:
    def test_constants(self):
        assert bootstrap._COMPOSE_UP_TIMEOUT_SECONDS == 900
        assert bootstrap._DOCKER_PS_TIMEOUT_SECONDS == 10
        assert bootstrap._HEALTH_CHECK_ATTEMPTS == 30

    @pytest.mark.parametrize("script", [HANG, EXITED_HOLDER])
    def test_compose_hang_raises_and_kills_group(self, target, real_docker, monkeypatch, script):
        monkeypatch.setattr(bootstrap, "_COMPOSE_UP_TIMEOUT_SECONDS", 0.3)
        spawned = []
        real_docker({"compose": script, "ps": UP})
        inner = bootstrap.asyncio.create_subprocess_exec

        async def watch(*a, **k):
            spawned.append(a[1])
            return await inner(*a, **k)
        monkeypatch.setattr(bootstrap.asyncio, "create_subprocess_exec", watch)
        with pytest.raises(BootstrapError) as exc:
            run_settled(bootstrap.start_target_runtime(target))
        assert str(exc.value) == "`docker compose up` did not finish within 0.3 seconds."
        assert spawned == ["compose"]
        assert _pid_dead(_grandchild(real_docker.pidfile))

    @pytest.mark.parametrize("script", [HANG, EXITED_HOLDER])
    def test_ps_hang_is_failed_poll(self, target, real_docker, monkeypatch, sleeps, script):
        monkeypatch.setattr(bootstrap, "_DOCKER_PS_TIMEOUT_SECONDS", 0.3)
        real_docker({"compose": "true", "ps": [script, UP]})
        run(bootstrap.start_target_runtime(target))
        assert sleeps.await_args_list == [call(2)]
        assert _pid_dead(_grandchild(real_docker.pidfile))

    def test_cancellation_during_compose_kills_group(self, target, real_docker):
        real_docker({"compose": HANG, "ps": UP})

        async def scenario():
            task = asyncio.ensure_future(bootstrap.start_target_runtime(target))
            deadline = time.monotonic() + 3
            while not real_docker.pidfile.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.05)
            task.cancel()
            await task
        with pytest.raises(asyncio.CancelledError):
            run_settled(scenario())
        assert _pid_dead(_grandchild(real_docker.pidfile))

    def test_killpg_process_lookup_error_suppressed(self, target, real_docker, monkeypatch):
        monkeypatch.setattr(bootstrap, "_COMPOSE_UP_TIMEOUT_SECONDS", 0.3)
        real_docker({"compose": HANG, "ps": UP})
        real_killpg = os.killpg

        def killpg_then_raise(pgid, sig):
            real_killpg(pgid, sig)
            raise ProcessLookupError

        monkeypatch.setattr(bootstrap.os, "killpg", killpg_then_raise)
        with pytest.raises(BootstrapError, match="did not finish within 0.3 seconds"):
            run_settled(bootstrap.start_target_runtime(target))
        assert _pid_dead(_grandchild(real_docker.pidfile))

    def test_hanging_wait_is_bounded_by_two_seconds(self, target, real_docker, monkeypatch):
        monkeypatch.setattr(bootstrap, "_COMPOSE_UP_TIMEOUT_SECONDS", 0.3)
        real_docker({"compose": HANG, "ps": UP})

        async def never(self):
            await asyncio.Event().wait()
        monkeypatch.setattr(asyncio.subprocess.Process, "wait", never)

        async def scenario():
            try:
                await bootstrap.start_target_runtime(target)
            finally:
                await asyncio.sleep(0.2)  # let the loop close the killed child's pipe transports
        start = time.monotonic()
        with pytest.raises(BootstrapError, match="did not finish within 0.3 seconds"):
            run_settled(scenario())
        assert time.monotonic() - start < 5
        assert _pid_dead(_grandchild(real_docker.pidfile))
