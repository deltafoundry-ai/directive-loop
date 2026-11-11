"""Bootstrap engine: instantiate a new Phoenix Factory target project.

Only stdlib imports sit at module scope. Container-only dependencies (``yaml``,
``aiosqlite``, ...) must never be imported here at module level, so that this module
imports cleanly on the host.
"""

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

_REPLICATED_ASSET_TREES = ("blueprints", "scaffold")
_HOOK_SOURCE = Path("scaffold") / "epoch-framework" / ".claude"
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"

_TEMPLATED_SUFFIXES = {".yml", ".yaml", ".toml", ".md"}
_PLACEHOLDER = "{{PROJECT_NAME}}"


class BlueprintValidationError(Exception):
    """Raised when blueprint structure is invalid."""


class BootstrapError(Exception):
    """Raised at the named bootstrap raise sites only; never a catch-all wrapper."""


def _is_running_in_container() -> bool:
    """Return True when the process runs inside a Docker container."""
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    """Resolve the framework root: env override, then ``/app``, then the cwd."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if Path("/app").exists():
        return Path("/app")
    return Path.cwd()


def _validate_compose(compose_path: Path) -> None:
    """Line-level scan of a template compose file (never a YAML parse)."""
    in_services = False
    found_delta = False
    for line in compose_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if _PLACEHOLDER in line and not stripped.startswith("name:"):
            raise BlueprintValidationError(
                f"{_PLACEHOLDER} may appear only on the top-level name: line "
                f"of {compose_path}: {stripped}"
            )
        if not stripped:
            continue
        if not line[0].isspace() and not stripped.startswith("#"):
            # A top-level key opens (and closes) a section.
            in_services = stripped.startswith("services:")
            continue
        if in_services and stripped == "delta:":
            found_delta = True
    if not found_delta:
        raise BlueprintValidationError(
            f"docker-compose.yml has no 'delta' service under services: {compose_path}"
        )


def _install_event_hook(framework_root: Path, target_dir: Path) -> None:
    """Phase 4.6: install the factory event hook, without the shell guard."""
    hook_src_dir = framework_root / _HOOK_SOURCE
    log_event_src = hook_src_dir / "log_event.py"
    settings_src = hook_src_dir / "settings.json"
    if not log_event_src.is_file() or not settings_src.is_file():
        logger.info("Event hook source absent, skipping: %s", hook_src_dir)
        return

    target_claude_dir = target_dir / ".claude"
    target_claude_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(log_event_src, target_claude_dir / "log_event.py")

    config = json.loads(settings_src.read_text(encoding="utf-8"))
    hooks_by_event = config.get("hooks", {})
    for event in list(hooks_by_event):
        entries = []
        for entry in hooks_by_event[event]:
            kept = [
                hook
                for hook in entry.get("hooks", [])
                if _GUARD_HOOK not in hook.get("command", "")
            ]
            if kept:
                entries.append({**entry, "hooks": kept})
        if entries:
            hooks_by_event[event] = entries
        else:
            del hooks_by_event[event]
    (target_claude_dir / "settings.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )


async def init_project(
    name: str, template: str = "epoch-framework", source: str | None = None
) -> Path:
    """Create ``<framework_root>/data/<name>`` from a scaffold template.

    Returns the project directory, built from ``_framework_root()`` and never resolved.
    """
    framework_root = _framework_root()
    project_dir = framework_root / "data" / name
    source_root = framework_root if source is None else Path(source)
    if source is not None and not source_root.is_dir():
        raise BootstrapError(f"Source root is not a directory: {source_root}")

    template_dir = source_root / "scaffold" / template

    # Phase 1 - blueprint structure validation (before anything is created).
    if template_dir.is_dir():
        compose_path = template_dir / "docker-compose.yml"
        if source is None:
            if not compose_path.is_file():
                raise BlueprintValidationError(
                    f"Template has no docker-compose.yml: {template_dir}"
                )
            _validate_compose(compose_path)
        elif compose_path.is_file():
            _validate_compose(compose_path)

    # Phase 2 - blueprint replication.
    target_dir = project_dir
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if template_dir.is_dir():
        shutil.copytree(template_dir, target_dir)
    else:
        target_dir.mkdir(parents=True)
        logger.info(
            "Template subdirectory absent, creating bare project: %s", template_dir
        )

    # Phase 3 - identity templating.
    for path in target_dir.rglob("*"):
        if path.is_file() and path.suffix in _TEMPLATED_SUFFIXES:
            text = path.read_text(encoding="utf-8")
            if _PLACEHOLDER in text:
                path.write_text(text.replace(_PLACEHOLDER, name), encoding="utf-8")

    # Phase 4 - asset-tree self-replication.
    for tree_name in _REPLICATED_ASSET_TREES:
        tree_src = source_root / tree_name
        tree_dst = target_dir / tree_name
        if tree_src.exists():
            if tree_dst.exists():
                shutil.rmtree(tree_dst)
            shutil.copytree(tree_src, tree_dst)
        else:
            logger.info("Replication source absent, skipping: %s", tree_src)

    # Phase 4.6 - satellite run files.
    if source is not None:
        _install_event_hook(framework_root, target_dir)
        record_path = target_dir / _SOURCE_RECORD
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(f"{source_root.resolve()}\n", encoding="utf-8")

    # Phase 5 - environment file.
    open(target_dir / ".env", "w").close()

    # Phase 6 - git initialization (never commits).
    process = await asyncio.create_subprocess_exec(
        "git",
        "init",
        cwd=str(target_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        raise BootstrapError(
            f"git init failed in {target_dir} (exit {process.returncode}): "
            f"{stderr.decode('utf-8', errors='replace').strip()}"
        )

    return project_dir


_HEALTH_CHECK_ATTEMPTS = 30
_APP_PREFIX = "/app/"


def _translate_to_host_path(project_path: Path) -> Path:
    """Map a container ``/app/`` path to the host path the Docker daemon can see."""
    if not str(project_path).startswith(_APP_PREFIX):
        return project_path
    host_root = os.environ.get("HOST_PROJECT_ROOT")
    if not host_root:
        raise BootstrapError(
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )
    return Path(host_root) / str(project_path)[len(_APP_PREFIX) :]


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines; every declaration is stored, the last one wins."""
    parsed: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        parsed[key] = value
    return parsed


def _read_project_name(compose_path: Path) -> str:
    """Read the top-level ``name:`` of a compose file."""
    import yaml

    document = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str):
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` "
            f"field; got: {actual!r}"
        )
    return actual


async def start_target_runtime(project_path: Path) -> None:
    """Start the target's container and wait until it reports ``Up``."""
    project_path = project_path.resolve()
    compose_path = project_path / "docker-compose.yml"
    project_name = _read_project_name(compose_path)

    host_project_root = _translate_to_host_path(project_path)

    # Fail-loud .env hygiene guard (read-only; runs before any subprocess).
    env_path = project_path / ".env"
    problem = ""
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
    if problem:
        raise BootstrapError(
            f"{problem}: {env_path}. Target '{project_path.name}' must set "
            f"HOST_PROJECT_ROOT to its own host-absolute root, exactly: "
            f"{host_project_root}. Copy .env.example to .env and set that value. "
            "It is the HOST_PROJECT_ROOT the target container receives in its own "
            "environment via `env_file`, and the one a manual `docker compose` run "
            "from the target directory interpolates into the volume paths."
        )

    if _is_running_in_container():
        cwd = str(project_path.resolve())
    else:
        cwd = str(host_project_root)

    proc = await asyncio.create_subprocess_exec(
        "docker",
        "compose",
        "up",
        "-d",
        "--build",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env={**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)},
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(f"`docker compose up` failed (exit {proc.returncode}): {stderr}")

    for attempt in range(_HEALTH_CHECK_ATTEMPTS):
        poll_proc = await asyncio.create_subprocess_exec(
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
        stdout_bytes, _ = await poll_proc.communicate()
        if "Up" in stdout_bytes.decode("utf-8", errors="replace"):
            logger.info("Target container %s-delta is up.", project_name)
            return
        await asyncio.sleep(2)

    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status after "
        f"{_HEALTH_CHECK_ATTEMPTS} attempts."
    )
