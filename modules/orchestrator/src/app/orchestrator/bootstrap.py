"""Project bootstrap: create a target project and start its runtime.

Only standard-library imports sit at module scope, so this module loads on a
host that has none of the container's dependencies.
"""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
from pathlib import Path

logger = logging.getLogger(__name__)

# The top-level asset trees every target receives whole.
_REPLICATED_ASSET_TREES = ("blueprints", "scaffold")
# Where a satellite build takes its event hook and build fence from.
_HOOK_SOURCE = Path("scaffold") / "epoch-framework" / ".claude"
_HOOK_FILES = ("log_event.py", "fence.py")
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"

_PLACEHOLDER = "{{PROJECT_NAME}}"
_TEMPLATED_SUFFIXES = frozenset({".yml", ".yaml", ".toml", ".md"})

_COMPOSE_UP_TIMEOUT_SECONDS = 900
_DOCKER_PS_TIMEOUT_SECONDS = 10
_HEALTH_CHECK_ATTEMPTS = 30


class BlueprintValidationError(Exception):
    """Raised when a blueprint template's structure is invalid."""


class BootstrapError(Exception):
    """Raised at the named failure sites of bootstrapping a project."""


def _is_running_in_container() -> bool:
    """Return whether this process runs inside a Docker container."""
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    """Return ``DELTA_FRAMEWORK_ROOT`` if set, else ``/app``, else the cwd."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    app_root = Path("/app")
    if app_root.exists():
        return app_root
    return Path.cwd()


def _validate_blueprint(template_dir: Path) -> None:
    """Check the template's compose file by scanning its lines.

    The placeholder may appear only on a ``name:`` line, and a ``delta:``
    service must sit under the top-level ``services:`` key.
    """
    compose = template_dir / "docker-compose.yml"
    if not compose.is_file():
        raise BlueprintValidationError(f"Template has no docker-compose.yml: {compose}")

    in_services = False
    has_delta = False
    for number, line in enumerate(compose.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if _PLACEHOLDER in line and not stripped.startswith("name:"):
            raise BlueprintValidationError(
                f"{compose}:{number}: {_PLACEHOLDER} is allowed only on a name: line"
            )
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace():
            in_services = stripped.startswith("services:")
        elif in_services and stripped == "delta:":
            has_delta = True

    if not has_delta:
        raise BlueprintValidationError(f"{compose}: no delta service under services:")


def _template_project_name(project_dir: Path, name: str) -> None:
    """Replace the project-name placeholder in every templated file."""
    for path in project_dir.rglob("*"):
        if path.suffix in _TEMPLATED_SUFFIXES and path.is_file():
            content = path.read_bytes()
            path.write_bytes(content.replace(_PLACEHOLDER.encode(), name.encode()))


def _replicate_asset_trees(source_root: Path, target_dir: Path) -> None:
    """Copy each asset tree whole, replacing any copy the template brought."""
    for tree in _REPLICATED_ASSET_TREES:
        source_tree = source_root / tree
        if not source_tree.exists():
            logger.info("Replication source absent, skipping: %s", source_tree)
            continue
        target_tree = target_dir / tree
        if target_tree.exists():
            shutil.rmtree(target_tree)
        shutil.copytree(source_tree, target_tree)


def _without_guard_hook(config: dict) -> dict:
    """Remove the shell guard's hooks, then any entry or event left empty."""
    events = config.get("hooks", {})
    for event, entries in list(events.items()):
        kept = []
        for entry in entries:
            hooks = [
                hook
                for hook in entry.get("hooks", [])
                if _GUARD_HOOK not in hook.get("command", "")
            ]
            if hooks:
                kept.append({**entry, "hooks": hooks})
        if kept:
            events[event] = kept
        else:
            del events[event]
    return config


def _install_hooks(framework_root: Path, target_dir: Path) -> None:
    """Install the factory's event hook and build fence, all files or none."""
    hook_dir = framework_root / _HOOK_SOURCE
    sources = ("settings.json", *_HOOK_FILES)
    if not all((hook_dir / source).is_file() for source in sources):
        logger.info("Event hook source absent, skipping: %s", hook_dir)
        return

    claude_dir = target_dir / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    for hook_file in _HOOK_FILES:
        shutil.copyfile(hook_dir / hook_file, claude_dir / hook_file)
    config = json.loads((hook_dir / "settings.json").read_text(encoding="utf-8"))
    (claude_dir / "settings.json").write_text(
        json.dumps(_without_guard_hook(config), indent=2) + "\n", encoding="utf-8"
    )


def _write_source_record(source_root: Path, target_dir: Path) -> None:
    """Record the resolved source checkout of a satellite build."""
    record = target_dir / _SOURCE_RECORD
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(f"{source_root.resolve()}\n", encoding="utf-8")


async def _git_init(target_dir: Path) -> None:
    """Initialise an empty repository in the target; nothing is committed."""
    process = await asyncio.create_subprocess_exec(
        "git",
        "init",
        cwd=str(target_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"git init failed in {target_dir} (exit {process.returncode}): {detail}"
        )


async def init_project(
    name: str, template: str = "epoch-framework", source: str | None = None
) -> Path:
    """Create the project ``<framework_root>/data/<name>`` and return its path.

    Args:
        name: Project name; it replaces ``{{PROJECT_NAME}}`` in the template.
        template: Directory under ``scaffold/`` to instantiate.
        source: Another checkout to take the template and asset trees from.
            Giving one makes this a satellite build.

    Raises:
        BlueprintValidationError: The template's compose file is invalid.
        BootstrapError: The project exists, ``source`` is unusable, or
            ``git init`` fails.
    """
    framework_root = _framework_root()
    if source is None:
        source_root = framework_root
    else:
        source_root = Path(source)
        if not source_root.is_dir():
            raise BootstrapError(f"Source root is not a directory: {source_root}")
        if source_root.resolve() == framework_root.resolve():
            raise BootstrapError(
                f"{source_root} is the framework root: "
                "a framework build takes no --source; omit it"
            )

    template_dir = source_root / "scaffold" / template
    target_dir = framework_root / "data" / name

    # Phase 1: a satellite's template need not have a compose file.
    if template_dir.is_dir() and (
        source is None or (template_dir / "docker-compose.yml").exists()
    ):
        _validate_blueprint(template_dir)

    # Phase 2
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if template_dir.is_dir():
        shutil.copytree(template_dir, target_dir)
    else:
        target_dir.mkdir(parents=True)
        logger.info(
            "Template subdirectory absent, creating bare project: %s", template_dir
        )

    # Phases 3 and 4: this order keeps the replicated trees' placeholders.
    _template_project_name(target_dir, name)
    _replicate_asset_trees(source_root, target_dir)

    # Phase 4.6
    if source is not None:
        _install_hooks(framework_root, target_dir)
        _write_source_record(source_root, target_dir)

    # Phase 5: written, not touched, so a copied .env is emptied.
    (target_dir / ".env").write_bytes(b"")

    # Phase 6
    await _git_init(target_dir)
    return target_dir


def _translate_to_host_path(project_path: Path) -> Path:
    """Map an ``/app/`` container path to the host path the Docker daemon sees.

    Any other path is returned unchanged, without reading the environment.
    """
    text = str(project_path)
    if not text.startswith("/app/"):
        return project_path
    host_root = os.environ.get("HOST_PROJECT_ROOT")
    if not host_root:
        raise BootstrapError(
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )
    return Path(host_root) / text.removeprefix("/app/")


def _read_project_name(compose_path: Path) -> str:
    """Return the compose file's top-level ``name:``, stripped."""
    import yaml

    document = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` "
            f"field; got: {actual!r}"
        )
    return actual.strip()


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Return a ``.env`` file's declarations; a later one of a key wins."""
    env_vars: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        env_vars[key.strip()] = value
    return env_vars


def _verify_env_file(project_path: Path, host_project_root: Path) -> None:
    """Fail unless the target's ``.env`` names its own host root; read only.

    This is operator hygiene: the mounts take their root from the environment
    given to the compose child.
    """
    env_path = project_path / ".env"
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
        else:
            return
    raise BootstrapError(
        f"{problem}: {env_path}. Target '{project_path.name}' must set "
        "HOST_PROJECT_ROOT to its own host-absolute root, exactly: "
        f"{host_project_root}. Copy .env.example to .env and set that value. It "
        "is the HOST_PROJECT_ROOT the target container receives in its own "
        "environment via `env_file`, and the one a manual `docker compose` run "
        "from the target directory interpolates into the volume paths."
    )


async def _communicate_bounded(
    process: asyncio.subprocess.Process, timeout: float
) -> tuple[bytes, bytes]:
    """Return ``communicate()``'s output, waiting at most ``timeout`` seconds.

    On timeout or cancellation, kill the child's process group, reap the child
    and re-raise. The child must have been started with its own session.
    """
    try:
        return await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        # The pid is the group id. The group may outlive the child, whose
        # plugins hold the pipes open.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=2)
        raise


async def start_target_runtime(project_path: Path) -> None:
    """Start a bootstrapped target's containers and wait until ``delta`` is up.

    Neither the compose file nor the ``.env`` is modified.

    Args:
        project_path: The target project's directory.

    Raises:
        FileNotFoundError: The target has no ``docker-compose.yml``.
        BootstrapError: The compose ``name:``, the ``.env`` or the host root is
            unusable, or ``docker compose up`` fails or does not finish.
        TimeoutError: The container never reported an ``Up`` status.
    """
    project_path = project_path.resolve()
    project_name = _read_project_name(project_path / "docker-compose.yml")

    host_project_root = _translate_to_host_path(project_path)
    _verify_env_file(project_path, host_project_root)

    # Inside a container the host path does not exist to change into.
    if _is_running_in_container():
        compose_cwd = project_path.resolve()
    else:
        compose_cwd = host_project_root

    process = await asyncio.create_subprocess_exec(
        "docker",
        "compose",
        "up",
        "-d",
        "--build",
        cwd=str(compose_cwd),
        # The process environment outranks .env, so the inherited root of the
        # caller must be replaced by the target's.
        env={**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _, stderr_bytes = await _communicate_bounded(
            process, _COMPOSE_UP_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError as error:
        raise BootstrapError(
            "`docker compose up` did not finish within "
            f"{_COMPOSE_UP_TIMEOUT_SECONDS} seconds."
        ) from error
    if process.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"`docker compose up` failed (exit {process.returncode}): {stderr}"
        )

    for _ in range(_HEALTH_CHECK_ATTEMPTS):
        process = await asyncio.create_subprocess_exec(
            "docker",
            "ps",
            "--filter",
            f"name={project_name}-delta",
            "--format",
            "{{.Status}}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout_bytes, _ = await _communicate_bounded(
                process, _DOCKER_PS_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            stdout_bytes = b""
        if "Up" in stdout_bytes.decode("utf-8", errors="replace"):
            logger.info("Target container %s-delta is up.", project_name)
            return
        await asyncio.sleep(2)

    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status after "
        f"{_HEALTH_CHECK_ATTEMPTS} attempts."
    )
