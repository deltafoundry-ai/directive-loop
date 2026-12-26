"""Guards for what this repository holds and no build writes: the personas, the template and the
manifest. A promotion keeps this file, and a release never publishes it."""
import fnmatch
import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PERSONAS = ROOT / "blueprints" / "personas"

# A kit placeholder: one of these words in capitals between double underscores. Built from its
# parts, so this file never holds a placeholder itself.
_PLACEHOLDER_RE = re.compile(
    "__(?:" + "|".join(["PROJECT", "DESCRIPTION", "PACKAGE", "PREFIX", "TEMPLATE"]) + ")__"
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _persona(name: str) -> str:
    return _flat((PERSONAS / name).read_text(encoding="utf-8"))


def _template() -> Path:
    templates = [p for p in sorted((ROOT / "scaffold").iterdir()) if p.is_dir()]
    assert len(templates) == 1, "scaffold/ holds exactly one template"
    return templates[0]


def _tracked() -> list[str]:
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, timeout=10, check=True,
        stdin=subprocess.DEVNULL,
    ).stdout.splitlines()
    assert tracked, "git lists no tracked path"
    return tracked


def test_setup_is_done():
    """No placeholder of the project kit is left in a tracked file or path (persona §0)."""
    left = []
    for name in _tracked():
        path = ROOT / name
        if _PLACEHOLDER_RE.search(name):
            left.append(name)
        elif path.is_file():
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if _PLACEHOLDER_RE.search(text):
                left.append(name)
    assert left == [], "setup is not done: fill in the kit's placeholders (PROJECT_ARCHITECT.md §0)"


# The duties every project architect carries for its own repository, one phrase per duty.
_ARCHITECT_DUTIES = [
    ("the declarations", "`.ai/DECLARATION_BACKLOG.md`"),
    ("the disposition labels", "`declined: interior — <why>`"),
    ("no declaration open at the next plan", "None is left open when the next build is planned"),
    ("the three counts", "amended, interior and interior reversals"),
    ("the ledger", "`.ai/AGILE_LEAF_LEDGER.md`"),
    ("discharge against git", "checked against git"),
    ("the pause dispositions", "*resumed unchanged* / *amended* / *hotfixed*"),
    ("the plan-warning dispositions", "`.ai/reports/PLAN_WARNINGS_<build>.md`"),
    ("the close packet's trailer", "`Close-Packet: <build>`"),
    ("the supersession sweep", "**Supersession sweep.**"),
    ("rationale in the sidecar", "never beside the rule"),
    ("the request inbox", "Read the inbox at each close packet"),
    ("the first build's review", "always gets the Mode 2 review"),
    ("the audit", "audit the directive set"),
    ("no review written by the architect", "you never review a build"),
    ("the interface", "The contract's §9 declares"),
    ("the framework root", "`--framework-root <directive-loop checkout>`"),
]


@pytest.mark.parametrize("duty, phrase", _ARCHITECT_DUTIES, ids=[d for d, _ in _ARCHITECT_DUTIES])
def test_the_project_architect_states_each_duty(duty, phrase):
    assert _flat(phrase) in _persona("PROJECT_ARCHITECT.md"), duty


# The coding persona is Directive Loop's, adapted to a host-direct build: the protocol stays, the
# container goes.
_CODING_KEPT = [
    "**Declare Your Drift.**",
    "**Cross-module observability.**",
    "**Consumer contracts.**",
    "**Cross-milestone signals.**",
    "**Live execution-boundary behavior.**",
    "OPERATOR REVIEW REQUESTED: <one line>",
    "**Read only your build.**",
    "Scratch files go in `$TMPDIR`",
    "`.venv/bin/pytest`",
    "**Build-Root Isolation (CRITICAL):**",
]
_CODING_DROPPED = ["docker compose", "/app/", "INTERFACE_CONTRACTS.md", "_LAZY_IMPORTS", "Dockerfile"]


@pytest.mark.parametrize("phrase", _CODING_KEPT)
def test_the_coding_persona_keeps(phrase):
    assert _flat(phrase) in _persona("CLAUDE_CODING_AGENT.md")


@pytest.mark.parametrize("phrase", _CODING_DROPPED)
def test_the_coding_persona_has_no_framework_only_rule(phrase):
    assert phrase not in _persona("CLAUDE_CODING_AGENT.md")


def _pyproject(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_the_template_is_host_direct():
    template = _template()
    assert (template / "CLAUDE.md").is_file()
    assert (template / "pyproject.toml").is_file()
    assert not (template / "docker-compose.yml").exists()


def test_the_fence_runs_before_every_bash_call():
    """`.claude/fence.py` refuses a shell inside one of this project's builds (CLAUDE.md)."""
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [hook["command"] for entry in settings["hooks"]["PreToolUse"]
                if "Bash" in entry.get("matcher", "").split("|") for hook in entry["hooks"]]
    assert any(".claude/fence.py" in command for command in commands)
    assert (ROOT / ".claude" / "fence.py").is_file()


def test_the_template_ships_its_package():
    """A build's editable install, made before any code is written, needs the package to exist."""
    include = _pyproject(_template() / "pyproject.toml")["tool"]["setuptools"]["packages"]["find"]["include"]
    assert (_template() / include[0].rstrip("*") / "__init__.py").is_file()


def test_the_template_ignores_the_builds_run_files_but_not_fixture_streams():
    lines = (_template() / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/.claude/" in lines and ".delta/" in lines
    assert ".claude/" not in lines and ".claude" not in lines


def test_the_template_installs_a_dev_extra_with_the_suite_tools():
    dev = " ".join(_pyproject(_template() / "pyproject.toml")["project"]["optional-dependencies"]["dev"])
    for tool in ("pytest", "pytest-timeout"):
        assert f"{tool}>=" in dev, tool


def test_the_root_matches_the_template_in_version_and_dependencies():
    root = _pyproject(ROOT / "pyproject.toml")["project"]
    template = _pyproject(_template() / "pyproject.toml")["project"]
    assert root["version"] == template["version"]
    assert root["dependencies"] == template["dependencies"]


def _manifest() -> dict:
    return tomllib.loads((ROOT / "hard-assets.toml").read_text(encoding="utf-8"))


def _first_rule(path: str) -> dict:
    return next(r for r in _manifest()["rule"] if any(fnmatch.fnmatchcase(path, p) for p in r["paths"]))


def test_the_manifest_is_a_projects():
    data = _manifest()
    assert set(data) <= {"satellite", "rule"}
    assert data["satellite"]["threshold"].strip()


def test_this_file_is_never_published_and_never_replaced():
    first = _first_rule("tests/test_parent_only.py")
    assert (first["promote"], first["source"], first["publish"]) == ("carry", "parent", False)


def test_the_package_and_its_suite_are_the_builds():
    """A promotion replaces the application and its tests with the build's, deletions included."""
    include = _pyproject(ROOT / "pyproject.toml")["tool"]["setuptools"]["packages"]["find"]["include"]
    package = include[0].rstrip("*")
    for path in (f"{package}/__init__.py", "tests/test_app.py"):
        rule = _first_rule(path)
        assert (rule["promote"], rule["source"], rule["publish"]) == ("drop", "build", True), path


def test_a_builds_records_stay_private():
    first = _first_rule(".ai/reports/builds/b-1/RETROSPECTIVE.md")
    assert (first["promote"], first["source"], first["publish"]) == ("carry", "parent", False)


def test_every_tracked_path_has_a_rule():
    patterns = [p for r in _manifest()["rule"] for p in r["paths"]]
    unmatched = [t for t in _tracked() if not any(fnmatch.fnmatchcase(t, p) for p in patterns)]
    assert unmatched == []
