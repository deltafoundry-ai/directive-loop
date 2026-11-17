"""Project bootstrap: ``init_project`` and its helpers.

Only stdlib imports live at module scope. YAML parsing is deferred to
function bodies (M7); Phase 1 validation here is a line-level text scan.
"""

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

_REPLICATED_ASSET_TREES = ("blueprints", "scaffold")
_TEMPLATED_SUFFIXES = {".yml", ".yaml", ".toml", ".md"}
_PLACEHOLDER = "{{PROJECT_NAME}}"

_HOOK_SOURCE = Path("scaffold") / "epoch-framework" / ".claude"
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"


class BlueprintValidationError(Exception):
    """Raised when blueprint structure is invalid."""


class BootstrapError(Exception):
    """Raised at the named bootstrap failure sites only."""


def _is_running_in_container() -> bool:
    """True when the process runs inside a container (``/.dockerenv`` exists)."""
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    """Resolve the framework root: env override, then ``/app``, then cwd."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if Path("/app").exists():
        return Path("/app")
    return Path.cwd()


def _validate_compose(compose_path: Path) -> None:
    """Line-level scan of a template compose file. Never parses YAML."""
    in_services = False
    found_delta = False
    for line in compose_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if _PLACEHOLDER in line and not stripped.startswith("name:"):
            raise BlueprintValidationError(
                f"{_PLACEHOLDER} is only allowed on the top-level name: line: {line!r}"
            )
        top_level = bool(line) and not line[0].isspace() and not line.startswith("#")
        if top_level:
            in_services = stripped.startswith("services:")
        elif in_services and stripped == "delta:":
            found_delta = True
    if not found_delta:
        raise BlueprintValidationError(
            f"{compose_path} must define a 'delta' service under a top-level 'services:' key"
        )


def _install_event_hook(framework_root: Path, project_dir: Path) -> None:
    """Phase 4.6: install the factory's event hook (never the shell guard)."""
    hook_dir = framework_root / _HOOK_SOURCE
    log_event = hook_dir / "log_event.py"
    settings = hook_dir / "settings.json"
    if not (log_event.is_file() and settings.is_file()):
        logger.info("Event hook source absent, skipping: %s", hook_dir)
        return

    claude_dir = project_dir / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "log_event.py").write_bytes(log_event.read_bytes())

    config = json.loads(settings.read_text(encoding="utf-8"))
    hooks = config.get("hooks", {})
    for event in list(hooks):
        kept_entries = []
        for entry in hooks[event]:
            entry["hooks"] = [
                h for h in entry.get("hooks", []) if _GUARD_HOOK not in h.get("command", "")
            ]
            if entry["hooks"]:
                kept_entries.append(entry)
        if kept_entries:
            hooks[event] = kept_entries
        else:
            del hooks[event]
    (claude_dir / "settings.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )


async def init_project(
    name: str, template: str = "epoch-framework", source: str | None = None
) -> Path:
    """Bootstrap ``<framework_root>/data/<name>`` and return that path.

    The returned path is built from ``_framework_root()`` and never resolved.
    """
    framework_root = _framework_root()
    source_root = framework_root if source is None else Path(source)
    if source is not None and not source_root.is_dir():
        raise BootstrapError(f"Source root is not a directory: {source_root}")

    project_dir = framework_root / "data" / name
    template_dir = source_root / "scaffold" / template

    # Phase 1: blueprint structure validation (text scan only).
    if template_dir.is_dir():
        compose = template_dir / "docker-compose.yml"
        if compose.is_file():
            _validate_compose(compose)
        elif source is None:
            raise BlueprintValidationError(
                f"Template {template_dir} is missing docker-compose.yml"
            )

    # Phase 2: blueprint replication.
    if project_dir.exists():
        raise BootstrapError(f"Project directory already exists: {project_dir}")
    if template_dir.is_dir():
        shutil.copytree(template_dir, project_dir)
    else:
        project_dir.mkdir(parents=True)
        logger.info("Template subdirectory absent, creating bare project: %s", template_dir)

    # Phase 3: identity templating ({{PROJECT_NAME}} only).
    for path in project_dir.rglob("*"):
        if path.is_file() and path.suffix in _TEMPLATED_SUFFIXES:
            text = path.read_text(encoding="utf-8")
            if _PLACEHOLDER in text:
                path.write_text(text.replace(_PLACEHOLDER, name), encoding="utf-8")

    # Phase 4: asset-tree self-replication.
    for tree in _REPLICATED_ASSET_TREES:
        src = source_root / tree
        dst = project_dir / tree
        if not src.is_dir():
            logger.info("Replication source absent, skipping: %s", src)
            continue
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)

    # Phase 4.6: satellite run files (only when a source root was given).
    if source is not None:
        _install_event_hook(framework_root, project_dir)
        (project_dir / _SOURCE_RECORD).parent.mkdir(parents=True, exist_ok=True)
        (project_dir / _SOURCE_RECORD).write_text(f"{source_root.resolve()}\n", encoding="utf-8")

    # Phase 5: environment file.
    (project_dir / ".env").touch()

    # Phase 6: git init (never commits).
    process = await asyncio.create_subprocess_exec(
        "git",
        "init",
        cwd=str(project_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_bytes = await process.communicate()
    if process.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"git init failed in {project_dir} (exit {process.returncode}): {stderr}"
        )

    return project_dir


_HEALTH_CHECK_ATTEMPTS = 30
_HEALTH_CHECK_INTERVAL_SECONDS = 2


def _read_project_name(compose_path: Path) -> str:
    """Return the compose file's top-level string ``name:`` (YAML imported lazily)."""
    import yaml

    with compose_path.open(encoding="utf-8") as f:
        document = yaml.safe_load(f)
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` field; got: {actual!r}"
        )
    return actual


def _translate_to_host_path(project_path: Path) -> Path:
    """Map a container ``/app/...`` path to its host path; pass anything else through."""
    text = str(project_path)
    if not text.startswith("/app/"):
        return project_path
    host_root = os.environ.get("HOST_PROJECT_ROOT")
    if not host_root:
        raise BootstrapError(
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )
    return Path(host_root) / text[len("/app/") :]


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` declarations; a later declaration of a key wins."""
    declarations: dict[str, str] = {}
    with env_path.open(encoding="utf-8") as f:
        text = f.read()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        declarations[key.strip()] = _strip_matching_quotes(value.strip())
    return declarations


def _check_env_mount(project_path: Path, host_project_root: Path) -> None:
    """Read-only operator-hygiene guard: the target's ``.env`` must name its own root."""
    env_path = project_path / ".env"
    problem = None
    if not env_path.is_file():
        problem = "Target .env file is missing"
    else:
        host_root = _parse_env_file(env_path).get("HOST_PROJECT_ROOT")
        if not host_root:
            problem = "Target .env file does not set HOST_PROJECT_ROOT"
        elif Path(host_root) != host_project_root:
            problem = (
                f"Target .env sets HOST_PROJECT_ROOT to {host_root}, "
                "which is not this target's own root"
            )
    if problem is not None:
        raise BootstrapError(
            f"{problem}: {env_path}. Target '{project_path.name}' must set HOST_PROJECT_ROOT "
            f"to its own host-absolute root, exactly: {host_project_root}. "
            "Copy .env.example to .env and set that value. It is the HOST_PROJECT_ROOT the "
            "target container receives in its own environment via `env_file`, and the one a "
            "manual `docker compose` run from the target directory interpolates into the "
            "volume paths."
        )


async def start_target_runtime(project_path: Path) -> None:
    """Bring up the target's compose project and poll until its container is Up."""
    project_path = project_path.resolve()

    compose_path = project_path / "docker-compose.yml"
    project_name = _read_project_name(compose_path)

    host_project_root = _translate_to_host_path(project_path)
    _check_env_mount(project_path, host_project_root)

    if _is_running_in_container():
        compose_cwd = project_path.resolve()
    else:
        compose_cwd = _translate_to_host_path(project_path)

    process = await asyncio.create_subprocess_exec(
        "docker",
        "compose",
        "up",
        "-d",
        "--build",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(compose_cwd),
        env={**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)},
    )
    _, stderr_bytes = await process.communicate()
    if process.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(f"`docker compose up` failed (exit {process.returncode}): {stderr}")

    for _ in range(_HEALTH_CHECK_ATTEMPTS):
        poll = await asyncio.create_subprocess_exec(
            "docker",
            "ps",
            "--filter",
            f"name={project_name}-delta",
            "--format",
            "{{.Status}}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, _ = await poll.communicate()
        status = stdout_bytes.decode("utf-8", errors="replace")
        if "Up" in status:
            logger.info("Target container %s-delta is up.", project_name)
            return
        await asyncio.sleep(_HEALTH_CHECK_INTERVAL_SECONDS)

    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status "
        f"after {_HEALTH_CHECK_ATTEMPTS} attempts."
    )
