"""Bootstrap core: instantiate a new project directory from a scaffold template.

``init_project`` runs six sequential phases (validate, replicate, template,
replicate asset trees, create ``.env``, ``git init``) and never commits.

Only standard-library modules are imported at module scope; container-only
dependencies (for example ``yaml``) must be imported lazily inside functions.
"""
import asyncio
import json
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

_PLACEHOLDER = "{{PROJECT_NAME}}"
_TEMPLATED_SUFFIXES = {".yml", ".yaml", ".toml", ".md"}

_REPLICATED_ASSET_TREES = ("blueprints", "scaffold")

_HOOK_SOURCE = Path("scaffold") / "epoch-framework" / ".claude"
_HOOK_FILES = ("log_event.py", "fence.py")
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"

_HEALTH_CHECK_ATTEMPTS = 30
_HEALTH_CHECK_INTERVAL_SECONDS = 2
_CONTAINER_APP_PREFIX = "/app/"


class BlueprintValidationError(Exception):
    """Raised when blueprint structure or the compose template is invalid."""


class BootstrapError(Exception):
    """Raised at named raise sites only; never a catch-all for OSError."""


def _is_running_in_container() -> bool:
    """Return True when the process runs inside a Docker container."""
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    """Resolve the framework root: env override, then /app, then cwd."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if Path("/app").exists():
        return Path("/app")
    return Path.cwd()


def _validate_compose_template(compose_path: Path) -> None:
    """Line-level text scan of a compose template (never a YAML parse)."""
    lines = compose_path.read_text(encoding="utf-8").splitlines()

    for line in lines:
        if _PLACEHOLDER in line and not line.strip().startswith("name:"):
            raise BlueprintValidationError(
                f"{_PLACEHOLDER} may appear only on the top-level name: line "
                f"of {compose_path}; found: {line.strip()}"
            )

    services_index = None
    for index, line in enumerate(lines):
        if line.startswith("services:"):
            services_index = index
            break
    if services_index is None:
        raise BlueprintValidationError(
            f"No top-level 'services:' key in {compose_path}"
        )

    for line in lines[services_index + 1:]:
        stripped = line.strip()
        if not stripped:
            continue
        is_top_level = not line[0].isspace() and not stripped.startswith("#")
        if is_top_level:
            break
        if stripped == "delta:":
            return
    raise BlueprintValidationError(
        f"No 'delta' service under 'services:' in {compose_path}"
    )


def _strip_guard_hooks(config: dict) -> dict:
    """Remove every hook naming the guard, then emptied entries and events."""
    hooks_by_event = config.get("hooks")
    if not isinstance(hooks_by_event, dict):
        return config
    kept_events: dict = {}
    for event, entries in hooks_by_event.items():
        kept_entries = []
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                entry["hooks"] = [
                    hook
                    for hook in entry["hooks"]
                    if _GUARD_HOOK not in str(hook.get("command", ""))
                ]
                if not entry["hooks"]:
                    continue
            kept_entries.append(entry)
        if kept_entries:
            kept_events[event] = kept_entries
    config["hooks"] = kept_events
    return config


async def init_project(
    name: str, template: str = "epoch-framework", source: str | None = None
) -> Path:
    """Create ``<framework_root>/data/<name>`` from a scaffold template."""
    framework_root = _framework_root()
    source_root = framework_root if source is None else Path(source)
    if source is not None and not source_root.is_dir():
        raise BootstrapError(f"Source root is not a directory: {source_root}")

    template_dir = source_root / "scaffold" / template
    target_dir = framework_root / "data" / name

    # Phase 1: blueprint structure validation
    if template_dir.is_dir():
        compose_path = template_dir / "docker-compose.yml"
        if compose_path.exists():
            _validate_compose_template(compose_path)
        elif source is None:
            raise BlueprintValidationError(
                f"Template is missing docker-compose.yml: {compose_path}"
            )

    # Phase 2: blueprint replication
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if not template_dir.is_dir():
        target_dir.mkdir(parents=True)
        logger.info(
            "Template subdirectory absent, creating bare project: %s", template_dir
        )
    else:
        shutil.copytree(template_dir, target_dir)

    # Phase 3: identity templating
    for path in target_dir.rglob("*"):
        if path.is_file() and path.suffix in _TEMPLATED_SUFFIXES:
            text = path.read_text(encoding="utf-8")
            if _PLACEHOLDER in text:
                path.write_text(text.replace(_PLACEHOLDER, name), encoding="utf-8")

    # Phase 4: asset-tree self-replication (Phase 4.5 is retired)
    for tree in _REPLICATED_ASSET_TREES:
        src = source_root / tree
        dst = target_dir / tree
        if not src.exists():
            logger.info("Replication source absent, skipping: %s", src)
            continue
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)

    # Phase 4.6: satellite run files (only when a source root is given)
    if source is not None:
        hook_source = framework_root / _HOOK_SOURCE
        required = ("settings.json", *_HOOK_FILES)
        if all((hook_source / filename).is_file() for filename in required):
            claude_dir = target_dir / ".claude"
            claude_dir.mkdir(parents=True, exist_ok=True)
            for filename in _HOOK_FILES:
                shutil.copyfile(hook_source / filename, claude_dir / filename)
            config = json.loads((hook_source / "settings.json").read_text(encoding="utf-8"))
            config = _strip_guard_hooks(config)
            (claude_dir / "settings.json").write_text(
                json.dumps(config, indent=2) + "\n", encoding="utf-8"
            )
        else:
            logger.info("Event hook source absent, skipping: %s", hook_source)
        (target_dir / ".ai").mkdir(parents=True, exist_ok=True)
        (target_dir / _SOURCE_RECORD).write_text(
            f"{source_root.resolve()}\n", encoding="utf-8"
        )

    # Phase 5: empty environment file
    (target_dir / ".env").write_bytes(b"")

    # Phase 6: git initialization (never commits)
    process = await asyncio.create_subprocess_exec(
        "git", "init",
        cwd=str(target_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        decoded_stderr = stderr.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"git init failed in {target_dir} (exit {process.returncode}): {decoded_stderr}"
        )

    return target_dir


def _read_project_name(compose_path: Path) -> str:
    """Return the top-level ``name:`` of a compose file (container-only yaml)."""
    import yaml

    text = compose_path.read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` "
            f"field; got: {actual!r}"
        )
    return actual


def _translate_to_host_path(project_path: Path) -> Path:
    """Map a container ``/app/...`` path to the host path; pass others through."""
    text = str(project_path)
    if not text.startswith(_CONTAINER_APP_PREFIX):
        return project_path
    host_root = os.environ.get("HOST_PROJECT_ROOT")
    if not host_root:
        raise BootstrapError(
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )
    return Path(host_root) / text[len(_CONTAINER_APP_PREFIX):]


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines; the last declaration of a key wins."""
    parsed: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        parsed[key] = value
    return parsed


def _check_env_mount(project_path: Path, host_project_root: Path) -> None:
    """Read-only guard: the target's ``.env`` must name its own host root."""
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
            f"{problem}: {env_path}. Target '{project_path.name}' must set "
            f"HOST_PROJECT_ROOT to its own host-absolute root, exactly: "
            f"{host_project_root}. Copy .env.example to .env and set that value. "
            "It is the HOST_PROJECT_ROOT the target container receives in its "
            "own environment via `env_file`, and the one a manual "
            "`docker compose` run from the target directory interpolates into "
            "the volume paths."
        )


async def start_target_runtime(project_path: Path) -> None:
    """Start the target's compose project and wait for its container to be Up."""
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
        "docker", "compose", "up", "-d", "--build",
        cwd=str(compose_cwd),
        env={**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _stdout_bytes, stderr_bytes = await process.communicate()
    if process.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"`docker compose up` failed (exit {process.returncode}): {stderr}"
        )

    for _attempt in range(_HEALTH_CHECK_ATTEMPTS):
        poll = await asyncio.create_subprocess_exec(
            "docker", "ps",
            "--filter", f"name={project_name}-delta",
            "--format", "{{.Status}}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, _stderr_bytes = await poll.communicate()
        if "Up" in stdout_bytes.decode("utf-8", errors="replace"):
            logger.info("Target container %s-delta is up.", project_name)
            return
        await asyncio.sleep(_HEALTH_CHECK_INTERVAL_SECONDS)

    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status after "
        f"{_HEALTH_CHECK_ATTEMPTS} attempts."
    )
