"""Bootstrap engine: create a project from a scaffold template and start it."""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
from pathlib import Path

logger = logging.getLogger(__name__)

_REPLICATED_ASSET_TREES = ("blueprints", "scaffold")
_HOOK_SOURCE = Path("scaffold") / "epoch-framework" / ".claude"
_HOOK_FILES = ("log_event.py", "fence.py")
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"
_TEMPLATED_SUFFIXES = (".yml", ".yaml", ".toml", ".md")
_HEALTH_CHECK_ATTEMPTS = 30
_COMPOSE_UP_TIMEOUT_SECONDS = 900
_DOCKER_PS_TIMEOUT_SECONDS = 10


class BlueprintValidationError(Exception):
    """The scaffold template failed validation."""


class BootstrapError(Exception):
    """The project could not be bootstrapped."""


def _is_running_in_container() -> bool:
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if Path("/app").exists():
        return Path("/app")
    return Path.cwd()


def _validate_compose(compose_path: Path) -> None:
    """Check the compose template line by line, without parsing YAML."""
    if not compose_path.exists():
        raise BlueprintValidationError(f"Template has no compose file: {compose_path}")

    in_services = False
    has_delta = False
    for line in compose_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if "{{PROJECT_NAME}}" in line and not stripped.startswith("name:"):
            raise BlueprintValidationError(
                f"{{{{PROJECT_NAME}}}} is allowed only on a name: line, found: {stripped}"
            )
        is_top_level = (
            bool(stripped) and not line[0].isspace() and not stripped.startswith("#")
        )
        if is_top_level:
            in_services = stripped.startswith("services:")
        elif in_services and stripped == "delta:":
            has_delta = True

    if not has_delta:
        raise BlueprintValidationError(
            f"No delta service under services: in {compose_path}"
        )


def _install_hooks(framework_root: Path, target_dir: Path) -> None:
    """Install the factory's event hook and build fence, without the shell guard."""
    hook_source_dir = framework_root / _HOOK_SOURCE
    required = ("settings.json", *_HOOK_FILES)
    if not all((hook_source_dir / filename).is_file() for filename in required):
        logger.info("Event hook source absent, skipping: %s", hook_source_dir)
        return

    claude_dir = target_dir / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    for filename in _HOOK_FILES:
        shutil.copyfile(hook_source_dir / filename, claude_dir / filename)

    config = json.loads(
        (hook_source_dir / "settings.json").read_text(encoding="utf-8")
    )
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
    if "hooks" in config:
        config["hooks"] = events

    (claude_dir / "settings.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )


async def init_project(
    name: str, template: str = "epoch-framework", source: str | None = None
) -> Path:
    """Create `<framework_root>/data/<name>` from a template and `git init` it.

    With `source`, the template and asset trees come from that directory (a
    satellite build). Nothing is committed.
    """
    framework_root = _framework_root()
    source_root = framework_root if source is None else Path(source)
    target_dir = framework_root / "data" / name

    if source is not None:
        if not source_root.is_dir():
            raise BootstrapError(f"Source root is not a directory: {source_root}")
        if source_root.resolve() == framework_root.resolve():
            raise BootstrapError(
                f"{source_root} is the framework root: a framework build takes "
                "no --source; omit it"
            )

    # Phase 1: validate the template before anything is created.
    template_dir = source_root / "scaffold" / template
    if template_dir.is_dir():
        compose_path = template_dir / "docker-compose.yml"
        # A satellite template need not be a compose project.
        if source is None or compose_path.exists():
            _validate_compose(compose_path)

    # Phase 2: replicate the template.
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if not template_dir.is_dir():
        target_dir.mkdir(parents=True)
        logger.info(
            "Template subdirectory absent, creating bare project: %s", template_dir
        )
    else:
        shutil.copytree(template_dir, target_dir)

    # Phase 3: identity templating, on bytes so content and newlines survive.
    encoded_name = name.encode("utf-8")
    for path in target_dir.rglob("*"):
        if path.is_file() and path.suffix in _TEMPLATED_SUFFIXES:
            content = path.read_bytes()
            path.write_bytes(content.replace(b"{{PROJECT_NAME}}", encoded_name))

    # Phase 4: replicate each asset tree whole, after templating, so that the
    # trees keep their placeholders for the next generation.
    for tree in _REPLICATED_ASSET_TREES:
        source_path = source_root / tree
        dest_path = target_dir / tree
        if source_path.exists():
            if dest_path.exists():
                shutil.rmtree(dest_path)
            shutil.copytree(source_path, dest_path)
        else:
            logger.info("Replication source absent, skipping: %s", source_path)

    # Phase 4.6: satellite build run files.
    if source is not None:
        _install_hooks(framework_root, target_dir)
        record = target_dir / _SOURCE_RECORD
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(f"{source_root.resolve()}\n", encoding="utf-8")

    # Phase 5: an empty environment file, replacing any the template carried.
    (target_dir / ".env").write_bytes(b"")

    # Phase 6: git initialization.
    proc = await asyncio.create_subprocess_exec(
        "git",
        "init",
        cwd=str(target_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        stderr_text = stderr.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"git init failed in {target_dir} (exit {proc.returncode}): {stderr_text}"
        )

    return target_dir


def _translate_to_host_path(project_path: Path) -> Path:
    """Map a `/app/` container path to the path the Docker daemon sees."""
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
    """Read `KEY=value` declarations; a later one wins, even when empty."""
    entries = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = (part.strip() for part in stripped.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        entries[key] = value
    return entries


def _read_project_name(compose_path: Path) -> str:
    """Return the compose file's top-level `name:`."""
    import yaml  # deferred: the host imports this module without PyYAML

    document = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` "
            f"field; got: {actual!r}"
        )
    return actual.strip()


def _check_env_mount(project_path: Path, host_project_root: Path) -> None:
    """Fail unless the target's `.env` names the target's own root. Read-only."""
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
                f"Target .env sets HOST_PROJECT_ROOT to {host_root}, which is not "
                "this target's own root"
            )

    if problem:
        raise BootstrapError(
            f"{problem}: {env_path}. Target '{project_path.name}' must set "
            "HOST_PROJECT_ROOT to its own host-absolute root, exactly: "
            f"{host_project_root}. Copy .env.example to .env and set that value. "
            "It is the HOST_PROJECT_ROOT the target container receives in its own "
            "environment via `env_file`, and the one a manual `docker compose` run "
            "from the target directory interpolates into the volume paths."
        )


async def _communicate_bounded(
    proc: asyncio.subprocess.Process, timeout: float
) -> tuple[bytes, bytes]:
    """`communicate()` with a bound; a child left unfinished loses its group.

    The child must lead its own session, so that `proc.pid` is the group id:
    the Docker CLI's plugins are its children and hold the pipes open.
    """
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        raise


async def start_target_runtime(project_path: Path) -> None:
    """Start the target's containers and wait for its `delta` service to be up."""
    project_path = project_path.resolve()
    project_name = _read_project_name(project_path / "docker-compose.yml")

    # Computed once, so that the guard and the compose child cannot disagree.
    host_project_root = _translate_to_host_path(project_path)
    _check_env_mount(project_path, host_project_root)

    if _is_running_in_container():
        compose_cwd = str(project_path.resolve())
    else:
        compose_cwd = str(host_project_root)
    # Compose reads the process environment before `.env`, so an inherited
    # HOST_PROJECT_ROOT would mount some other tree into the target.
    child_env = {**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)}

    proc = await asyncio.create_subprocess_exec(
        "docker",
        "compose",
        "up",
        "-d",
        "--build",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=compose_cwd,
        env=child_env,
        start_new_session=True,
    )
    try:
        _, stderr_bytes = await _communicate_bounded(proc, _COMPOSE_UP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as error:
        raise BootstrapError(
            "`docker compose up` did not finish within "
            f"{_COMPOSE_UP_TIMEOUT_SECONDS} seconds."
        ) from error
    if proc.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"`docker compose up` failed (exit {proc.returncode}): {stderr}"
        )

    for _ in range(_HEALTH_CHECK_ATTEMPTS):
        proc = await asyncio.create_subprocess_exec(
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
            stdout, _ = await _communicate_bounded(proc, _DOCKER_PS_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            stdout = b""  # a poll that does not finish is a failed attempt
        if "Up" in stdout.decode("utf-8", errors="replace"):
            logger.info("Target container %s-delta is up.", project_name)
            return
        await asyncio.sleep(2)

    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status after "
        f"{_HEALTH_CHECK_ATTEMPTS} attempts."
    )
