"""Project bootstrapping engine: create a new target project under ``<framework_root>/data/``.

``init_project`` runs the sequential phases of Contract §4.2.1:

1. Blueprint structure validation (line-level text scan of the template compose; no YAML parse).
2. Blueprint replication (copy the template, or create a bare project when it is absent).
3. Identity templating (``{{PROJECT_NAME}}`` only, in ``.yml``/``.yaml``/``.toml``/``.md``).
4. Asset-tree self-replication (every tree in ``_REPLICATED_ASSET_TREES``, whole).
4.6. Satellite build run files (hooks and source record; only when ``source`` is given).
5. Environment file creation (an empty ``.env``).
6. Git initialization (``git init`` only; ``init_project`` never commits).

``start_target_runtime`` runs the sequential phases of Contract §4.2.2: path resolution, compose
project-name read, the read-only fail-loud ``.env`` mount guard, ``docker compose up`` with a
context-aware ``cwd`` and the target's own ``HOST_PROJECT_ROOT`` in the child environment, and
health-check polling of the target's ``delta`` container.

Only standard-library modules are imported at module scope: container-only dependencies are
imported inside the functions that need them.
"""
import asyncio
import json
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

_PLACEHOLDER = "{{PROJECT_NAME}}"
_TEMPLATED_SUFFIXES = frozenset({".yml", ".yaml", ".toml", ".md"})

_REPLICATED_ASSET_TREES = ("blueprints", "scaffold")

_HOOK_SOURCE = Path("scaffold") / "epoch-framework" / ".claude"
_HOOK_FILES = ("log_event.py", "fence.py")
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"

_HEALTH_CHECK_ATTEMPTS = 30
_HEALTH_CHECK_INTERVAL = 2


class BlueprintValidationError(Exception):
    pass


class BootstrapError(Exception):
    pass


def _is_running_in_container() -> bool:
    """Return True when the process runs inside a Docker container (``/.dockerenv`` exists)."""
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    """Resolve the framework root: ``DELTA_FRAMEWORK_ROOT``, then ``/app``, then the cwd."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if Path("/app").exists():
        return Path("/app")
    return Path.cwd()


def _validate_compose(compose_path: Path) -> None:
    """Phase 1: validate a template compose file by a line-level text scan.

    Raises ``BlueprintValidationError`` when ``{{PROJECT_NAME}}`` appears on a line other than
    ``name:``, or when no top-level ``services:`` section holds a ``delta:`` service.
    """
    lines = compose_path.read_text(encoding="utf-8").splitlines()

    for lineno, line in enumerate(lines, start=1):
        if _PLACEHOLDER in line and not line.strip().startswith("name:"):
            raise BlueprintValidationError(
                f"{compose_path}:{lineno}: {_PLACEHOLDER} is only allowed in the 'name:' field"
            )

    in_services = False
    found_delta = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if not line[0].isspace():
            if stripped.startswith("#"):
                # A column-0 comment neither opens nor closes a section.
                continue
            in_services = stripped.startswith("services:")
            continue
        if in_services and stripped == "delta:":
            found_delta = True
            break

    if not found_delta:
        raise BlueprintValidationError(
            f"{compose_path}: no 'delta' service under a top-level 'services:' section"
        )


def _filter_guard_hooks(config: dict) -> dict:
    """Remove every hook whose command names the shell guard, then prune emptied containers."""
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return config
    filtered: dict = {}
    for event, entries in hooks.items():
        kept_entries = []
        for entry in entries:
            kept_hooks = [
                hook
                for hook in entry.get("hooks", [])
                if _GUARD_HOOK not in str(hook.get("command", ""))
            ]
            if kept_hooks:
                kept_entries.append({**entry, "hooks": kept_hooks})
        if kept_entries:
            filtered[event] = kept_entries
    config["hooks"] = filtered
    return config


def _install_satellite_run_files(framework_root: Path, source_root: Path, target_dir: Path) -> None:
    """Phase 4.6: install the factory's event hook and build fence, and record the source root."""
    hook_src_dir = framework_root / _HOOK_SOURCE
    required = [hook_src_dir / "settings.json"] + [hook_src_dir / f for f in _HOOK_FILES]
    if not all(path.is_file() for path in required):
        logger.info("Event hook source absent, skipping: %s", hook_src_dir)
    else:
        target_claude_dir = target_dir / ".claude"
        target_claude_dir.mkdir(parents=True, exist_ok=True)
        for hook_file in _HOOK_FILES:
            shutil.copyfile(hook_src_dir / hook_file, target_claude_dir / hook_file)
        config = json.loads((hook_src_dir / "settings.json").read_text(encoding="utf-8"))
        config = _filter_guard_hooks(config)
        (target_claude_dir / "settings.json").write_text(
            json.dumps(config, indent=2) + "\n", encoding="utf-8"
        )

    record_path = target_dir / _SOURCE_RECORD
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_text(f"{source_root.resolve()}\n", encoding="utf-8")


async def init_project(name: str, template: str = "epoch-framework", source: str | None = None) -> Path:
    """Create a new project at ``<framework_root>/data/<name>`` and return that path.

    The template and every replicated asset tree come from ``source`` when it is given, and from
    the framework root otherwise. The project directory is never passed through ``.resolve()``.
    """
    framework_root = _framework_root()
    source_root = framework_root if source is None else Path(source)
    target_dir = framework_root / "data" / name

    if source is not None and not source_root.is_dir():
        raise BootstrapError(f"Source root is not a directory: {source_root}")

    template_dir = source_root / "scaffold" / template

    # Phase 1: blueprint structure validation.
    if template_dir.is_dir():
        compose_path = template_dir / "docker-compose.yml"
        if compose_path.exists():
            _validate_compose(compose_path)
        elif source is None:
            raise BlueprintValidationError(f"Template has no docker-compose.yml: {compose_path}")

    # Phase 2: blueprint replication.
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if not template_dir.is_dir():
        target_dir.mkdir(parents=True, exist_ok=False)
        logger.info("Template subdirectory absent, creating bare project: %s", template_dir)
    else:
        shutil.copytree(template_dir, target_dir)

    # Phase 3: identity templating ({{PROJECT_NAME}} only).
    for path in target_dir.rglob("*"):
        if not path.is_file() or path.suffix not in _TEMPLATED_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8")
        if _PLACEHOLDER in text:
            path.write_text(text.replace(_PLACEHOLDER, name), encoding="utf-8")

    # Phase 4: asset-tree self-replication, one whole tree per entry.
    for tree_name in _REPLICATED_ASSET_TREES:
        src_tree = source_root / tree_name
        dst_tree = target_dir / tree_name
        if not src_tree.is_dir():
            logger.info("Replication source absent, skipping: %s", src_tree)
            continue
        if dst_tree.exists():
            shutil.rmtree(dst_tree)
        shutil.copytree(src_tree, dst_tree)

    # Phase 4.6: satellite build run files.
    if source is not None:
        _install_satellite_run_files(framework_root, source_root, target_dir)

    # Phase 5: environment file creation.
    (target_dir / ".env").write_bytes(b"")

    # Phase 6: git initialization. init_project never commits.
    proc = await asyncio.create_subprocess_exec(
        "git", "init",
        cwd=str(target_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        decoded_stderr = stderr.decode("utf-8", errors="replace").strip()
        raise BootstrapError(f"git init failed in {target_dir} (exit {proc.returncode}): {decoded_stderr}")

    return target_dir


def _read_project_name(compose_path: Path) -> str:
    """Return the top-level ``name:`` of a compose file; raise ``BootstrapError`` when it is not a
    non-blank string. A missing compose file raises the standard ``FileNotFoundError``."""
    import yaml

    document = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` field; got: {actual!r}"
        )
    return actual


def _translate_to_host_path(project_path: Path) -> Path:
    """Map a container path under ``/app/`` to the host path under ``HOST_PROJECT_ROOT``.

    Any other path is returned unchanged, and ``HOST_PROJECT_ROOT`` is not read for it.
    """
    if str(project_path).startswith("/app/"):
        host_root = os.environ.get("HOST_PROJECT_ROOT")
        if not host_root:
            raise BootstrapError(
                "HOST_PROJECT_ROOT environment variable is required to translate container paths "
                "for the Docker daemon."
            )
        return Path(host_root) / project_path.relative_to("/app")
    return project_path


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse a ``.env`` file into its declarations; a later declaration of a key wins."""
    entries: dict[str, str] = {}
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
        entries[key] = value
    return entries


def _check_env_mount(project_path: Path, host_project_root: Path) -> None:
    """Read-only fail-loud guard: the target's ``.env`` must set ``HOST_PROJECT_ROOT`` to exactly
    ``host_project_root``. Raises ``BootstrapError`` otherwise; never writes the file."""
    env_path = project_path / ".env"
    problem: str | None = None
    if not env_path.is_file():
        problem = "Target .env file is missing"
    else:
        parsed = _parse_env_file(env_path)
        host_root = parsed.get("HOST_PROJECT_ROOT")
        if not host_root:
            problem = "Target .env file does not set HOST_PROJECT_ROOT"
        elif Path(host_root) != host_project_root:
            problem = f"Target .env sets HOST_PROJECT_ROOT to {host_root}, which is not this target's own root"
    if problem is not None:
        raise BootstrapError(
            f"{problem}: {env_path}. Target '{project_path.name}' must set HOST_PROJECT_ROOT to its "
            f"own host-absolute root, exactly: {host_project_root}. Copy .env.example to .env and set "
            f"that value. It is the HOST_PROJECT_ROOT the target container receives in its own "
            f"environment via `env_file`, and the one a manual `docker compose` run from the target "
            f"directory interpolates into the volume paths."
        )


async def start_target_runtime(project_path: Path) -> None:
    """Launch a target project's containers with ``docker compose up`` and wait until its
    ``<name>-delta`` container reports ``Up``.

    The compose file and ``.env`` are read, never written: the target's host root reaches Compose
    only through the child process environment.
    """
    # Step 1: path resolution.
    project_path = project_path.resolve()

    # Step 2: read the compose file and its project name.
    compose_path = project_path / "docker-compose.yml"
    project_name = _read_project_name(compose_path)

    # Step 3: fail-loud .env mount guard, against the one host root computed here.
    host_project_root = _translate_to_host_path(project_path)
    _check_env_mount(project_path, host_project_root)

    # Step 4: docker compose up, context-aware cwd, target root in the child environment.
    if _is_running_in_container():
        compose_cwd = project_path.resolve()
    else:
        compose_cwd = _translate_to_host_path(project_path)
    proc = await asyncio.create_subprocess_exec(
        "docker", "compose", "up", "-d", "--build",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(compose_cwd),
        env={**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)},
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(f"`docker compose up` failed (exit {proc.returncode}): {stderr}")

    # Step 5: health-check polling, decided on stdout alone.
    for _ in range(_HEALTH_CHECK_ATTEMPTS):
        proc = await asyncio.create_subprocess_exec(
            "docker", "ps", "--filter", f"name={project_name}-delta", "--format", "{{.Status}}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, _ = await proc.communicate()
        status = stdout_bytes.decode("utf-8", errors="replace")
        if "Up" in status:
            logger.info("Target container %s-delta is up.", project_name)
            return None
        await asyncio.sleep(_HEALTH_CHECK_INTERVAL)

    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status after {_HEALTH_CHECK_ATTEMPTS} attempts."
    )
