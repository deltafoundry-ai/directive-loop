"""Bootstrap engine: create a project under ``<framework root>/data/`` and start it.

Container-only dependencies are never imported at module level: the host entry
points import this module.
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
_HOOK_FILES = ("log_event.py", "fence.py")
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"

_PLACEHOLDER = b"{{PROJECT_NAME}}"
_TEMPLATED_SUFFIXES = frozenset({".yml", ".yaml", ".toml", ".md"})

_HEALTH_CHECK_ATTEMPTS = 30


class BlueprintValidationError(Exception):
    """The blueprint structure is invalid."""


class BootstrapError(Exception):
    """A project could not be bootstrapped, for one of the named reasons."""


def _is_running_in_container() -> bool:
    """Return True inside a Docker container."""
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    """Return ``DELTA_FRAMEWORK_ROOT``, else ``/app`` if present, else the cwd."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if Path("/app").exists():
        return Path("/app")
    return Path.cwd()


def _validate_blueprint(template_dir: Path) -> None:
    """Check the template's compose file by scanning its lines.

    Raises:
        BlueprintValidationError: the file is missing, uses the project name
            outside ``name:``, or has no ``delta`` service.
    """
    compose_file = template_dir / "docker-compose.yml"
    if not compose_file.exists():
        raise BlueprintValidationError(f"Blueprint has no docker-compose.yml: {compose_file}")

    lines = compose_file.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, start=1):
        if "{{PROJECT_NAME}}" in line and not line.lstrip().startswith("name:"):
            raise BlueprintValidationError(
                f"{compose_file}:{number}: {{{{PROJECT_NAME}}}} is allowed only in 'name:'"
            )

    in_services = False
    for line in lines:
        stripped = line.strip()
        if stripped and not line[0].isspace() and not line.startswith("#"):
            in_services = stripped.startswith("services:")
        elif in_services and stripped == "delta:":
            return
    raise BlueprintValidationError(f"{compose_file}: no 'delta' service under 'services:'")


def _template_project_name(target_dir: Path, name: str) -> None:
    """Replace the project-name placeholder in the target's text configuration."""
    for path in target_dir.rglob("*"):
        if path.suffix not in _TEMPLATED_SUFFIXES or not path.is_file():
            continue
        content = path.read_bytes()
        if _PLACEHOLDER in content:
            path.write_bytes(content.replace(_PLACEHOLDER, name.encode("utf-8")))


def _replicate_asset_trees(source_root: Path, target_dir: Path) -> None:
    """Copy each replicated tree whole, replacing what the template put there."""
    for tree in _REPLICATED_ASSET_TREES:
        src_tree = source_root / tree
        dst_tree = target_dir / tree
        if not src_tree.exists():
            logger.info("Replication source absent, skipping: %s", str(src_tree))
            continue
        if dst_tree.exists():
            shutil.rmtree(dst_tree)
        shutil.copytree(src_tree, dst_tree)


def _install_event_hook(framework_root: Path, target_dir: Path) -> None:
    """Install the factory's event hook and build fence, without the shell guard."""
    hook_src_dir = framework_root / _HOOK_SOURCE
    required = ("settings.json", *_HOOK_FILES)
    if not all((hook_src_dir / filename).is_file() for filename in required):
        logger.info("Event hook source absent, skipping: %s", str(hook_src_dir))
        return

    target_claude_dir = target_dir / ".claude"
    target_claude_dir.mkdir(parents=True, exist_ok=True)
    for filename in _HOOK_FILES:
        shutil.copyfile(hook_src_dir / filename, target_claude_dir / filename)

    config = json.loads((hook_src_dir / "settings.json").read_text(encoding="utf-8"))
    events = {}
    for event, entries in config.get("hooks", {}).items():
        kept_entries = []
        for entry in entries:
            hooks = [
                hook
                for hook in entry.get("hooks", [])
                if _GUARD_HOOK not in hook.get("command", "")
            ]
            if hooks:
                kept_entries.append({**entry, "hooks": hooks})
        if kept_entries:
            events[event] = kept_entries
    config["hooks"] = events
    (target_claude_dir / "settings.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )


def _write_source_record(source_root: Path, target_dir: Path) -> None:
    """Record where a satellite build's sources came from."""
    record = target_dir / _SOURCE_RECORD
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(f"{source_root.resolve()}\n", encoding="utf-8")


async def _git_init(target_dir: Path) -> None:
    """Initialize an empty git repository; the scaffold commit is not made here."""
    proc = await asyncio.create_subprocess_exec(
        "git", "init",
        cwd=str(target_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        decoded_stderr = stderr.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"git init failed in {target_dir} (exit {proc.returncode}): {decoded_stderr}"
        )


async def init_project(
    name: str,
    template: str = "epoch-framework",
    source: str | None = None,
) -> Path:
    """Create the project ``<framework root>/data/<name>`` and return its path.

    Args:
        name: the project's directory name and ``{{PROJECT_NAME}}`` value.
        template: the profile under ``scaffold/``.
        source: a satellite's source root; the framework root when None.

    Raises:
        BlueprintValidationError: the template's compose file is invalid.
        BootstrapError: invalid ``source``, existing project, or failed
            ``git init``.
    """
    framework_root = _framework_root()
    source_root = framework_root if source is None else Path(source)
    if source is not None:
        if not source_root.is_dir():
            raise BootstrapError(f"Source root is not a directory: {source_root}")
        if source_root.resolve() == framework_root.resolve():
            raise BootstrapError(
                f"{source_root} is the framework root: "
                "a framework build takes no --source; omit it"
            )

    # Phase 1: validate. A satellite template may have no compose file.
    template_dir = source_root / "scaffold" / template
    if template_dir.is_dir() and (
        source is None or (template_dir / "docker-compose.yml").exists()
    ):
        _validate_blueprint(template_dir)

    # Phase 2: replicate the template.
    target_dir = framework_root / "data" / name
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if not template_dir.is_dir():
        target_dir.mkdir(parents=True)
        logger.info("Template subdirectory absent, creating bare project: %s", str(template_dir))
    else:
        shutil.copytree(template_dir, target_dir)

    # Phase 3: identity templating, before the asset trees keep their placeholders.
    _template_project_name(target_dir, name)

    # Phase 4: asset-tree self-replication.
    _replicate_asset_trees(source_root, target_dir)

    # Phase 4.6: satellite run files.
    if source is not None:
        _install_event_hook(framework_root, target_dir)
        _write_source_record(source_root, target_dir)

    # Phase 5: environment file.
    (target_dir / ".env").touch()

    # Phase 6: git repository.
    await _git_init(target_dir)

    return target_dir


def _read_project_name(compose_path: Path) -> str:
    """Return the stripped top-level ``name:`` of a compose file.

    Raises:
        FileNotFoundError: there is no compose file.
        BootstrapError: ``name:`` is missing, blank or not a string.
    """
    import yaml

    with compose_path.open(encoding="utf-8") as f:
        document = yaml.safe_load(f)
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` field; "
            f"got: {actual!r}"
        )
    return actual.strip()


def _translate_to_host_path(project_path: Path) -> Path:
    """Map an ``/app/`` path to its host path; return any other path unchanged.

    Raises:
        BootstrapError: an ``/app/`` path with no ``HOST_PROJECT_ROOT`` set.
    """
    if not str(project_path).startswith("/app/"):
        return project_path
    host_root = os.environ.get("HOST_PROJECT_ROOT")
    if not host_root:
        raise BootstrapError(
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )
    return Path(host_root) / str(project_path).removeprefix("/app/")


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Return the ``KEY=value`` declarations of an env file; the last one wins."""
    env_vars: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        env_vars[key.strip()] = value
    return env_vars


def _verify_env_mount(project_path: Path, host_project_root: Path) -> None:
    """Check, without writing, that the target's ``.env`` names its own root.

    Raises:
        BootstrapError: ``.env`` is not a regular file, does not set
            ``HOST_PROJECT_ROOT``, or sets it to another path.
    """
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
            "HOST_PROJECT_ROOT to its own host-absolute root, exactly: "
            f"{host_project_root}. Copy .env.example to .env and set that value. "
            "It is the HOST_PROJECT_ROOT the target container receives in its own "
            "environment via `env_file`, and the one a manual `docker compose` run "
            "from the target directory interpolates into the volume paths."
        )


async def start_target_runtime(project_path: Path) -> None:
    """Start the project's containers and wait for its ``delta`` service.

    Raises:
        FileNotFoundError: the project has no ``docker-compose.yml``.
        BootstrapError: invalid compose ``name:``, untranslatable path, bad
            ``.env``, or failed ``docker compose up``.
        TimeoutError: the container never reported an ``Up`` status.
    """
    project_path = project_path.resolve()
    project_name = _read_project_name(project_path / "docker-compose.yml")

    host_project_root = _translate_to_host_path(project_path)
    _verify_env_mount(project_path, host_project_root)

    compose_cwd = project_path.resolve() if _is_running_in_container() else host_project_root
    # Compose reads the process environment before `.env`, and an inherited
    # HOST_PROJECT_ROOT would mount the framework tree into the target.
    proc = await asyncio.create_subprocess_exec(
        "docker", "compose", "up", "-d", "--build",
        cwd=str(compose_cwd),
        env={**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(f"`docker compose up` failed (exit {proc.returncode}): {stderr}")

    for _attempt in range(_HEALTH_CHECK_ATTEMPTS):
        poll_proc = await asyncio.create_subprocess_exec(
            "docker", "ps", "--filter", f"name={project_name}-delta", "--format", "{{.Status}}",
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
