"""Bootstrap core: the ``init_project`` workflow and shared environment helpers.

Top-level imports are stdlib only. Container-only dependencies (for example
PyYAML) must never be imported at module scope.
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

_COMPOSE_UP_TIMEOUT_SECONDS = 900
_DOCKER_PS_TIMEOUT_SECONDS = 10
_HEALTH_CHECK_ATTEMPTS = 30

_REPLICATED_ASSET_TREES = ("blueprints", "scaffold")
_HOOK_SOURCE = Path("scaffold") / "epoch-framework" / ".claude"
_HOOK_FILES = ("log_event.py", "fence.py")
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"

_PLACEHOLDER = "{{PROJECT_NAME}}"
_TEMPLATED_SUFFIXES = {".yml", ".yaml", ".toml", ".md"}


class BlueprintValidationError(Exception):
    """Raised when template structure or compose validation fails."""


class BootstrapError(Exception):
    """Raised at the named bootstrap raise sites only."""


def _is_running_in_container() -> bool:
    """Return True when the process runs inside a container (``/.dockerenv``)."""
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    """Resolve the framework root: env override, then ``/app``, then the cwd."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if Path("/app").exists():
        return Path("/app")
    return Path.cwd()


def _validate_compose(text: str) -> None:
    """Line-level scan of a compose file. Never parses YAML."""
    in_services = False
    found_delta = False
    for line in text.splitlines():
        stripped = line.strip()
        if _PLACEHOLDER in line and not stripped.startswith("name:"):
            raise BlueprintValidationError(
                f"{_PLACEHOLDER} may appear only on the top-level name: line: {stripped}"
            )
        if not stripped:
            continue
        indented = line[0] in " \t"
        if not indented:
            if stripped.startswith("#"):
                continue
            # A non-indented, non-blank, non-comment line opens a top-level key.
            in_services = stripped.startswith("services:")
            continue
        if in_services and stripped == "delta:":
            found_delta = True
    if not found_delta:
        raise BlueprintValidationError(
            "docker-compose.yml must define a top-level 'services:' block holding a 'delta:' service"
        )


def _install_event_hooks(framework_root: Path, target_dir: Path) -> None:
    """Phase 4.6: install the factory's event hook and build fence (satellite builds)."""
    hook_source = framework_root / _HOOK_SOURCE
    required = ("settings.json", *_HOOK_FILES)
    if not all((hook_source / name).is_file() for name in required):
        logger.info("Event hook source absent, skipping: %s", hook_source)
        return

    hook_target = target_dir / ".claude"
    hook_target.mkdir(parents=True, exist_ok=True)
    for name in _HOOK_FILES:
        shutil.copyfile(hook_source / name, hook_target / name)

    config = json.loads((hook_source / "settings.json").read_text(encoding="utf-8"))
    hooks_by_event = config.get("hooks", {})
    kept_events = {}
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
    if "hooks" in config:
        config["hooks"] = kept_events
    (hook_target / "settings.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )


async def init_project(
    name: str,
    template: str = "epoch-framework",
    source: str | None = None,
) -> Path:
    """Create ``<framework_root>/data/<name>`` from the scaffold template (phases 1-6)."""
    framework_root = _framework_root()
    source_root = framework_root if source is None else Path(source)
    target_dir = framework_root / "data" / name

    if source is not None:
        if not source_root.is_dir():
            raise BootstrapError(f"Source root is not a directory: {source_root}")
        if source_root.resolve() == framework_root.resolve():
            raise BootstrapError(
                f"{source_root} is the framework root: a framework build takes no --source; omit it"
            )

    template_dir = source_root / "scaffold" / template

    # Phase 1: blueprint structure validation (line scan, no YAML parsing).
    if template_dir.is_dir():
        compose_path = template_dir / "docker-compose.yml"
        if compose_path.is_file():
            _validate_compose(compose_path.read_text(encoding="utf-8"))
        elif source is None:
            raise BlueprintValidationError(f"Template is missing docker-compose.yml: {compose_path}")

    # Phase 2: blueprint replication.
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if not template_dir.is_dir():
        target_dir.mkdir(parents=True)
        logger.info("Template subdirectory absent, creating bare project: %s", template_dir)
    else:
        shutil.copytree(template_dir, target_dir)

    # Phase 3: identity templating.
    placeholder = _PLACEHOLDER.encode("utf-8")
    replacement = name.encode("utf-8")
    for path in target_dir.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix not in _TEMPLATED_SUFFIXES:
            continue
        data = path.read_bytes()
        if placeholder in data:
            path.write_bytes(data.replace(placeholder, replacement))

    # Phase 4: asset-tree self-replication.
    for tree in _REPLICATED_ASSET_TREES:
        src_tree = source_root / tree
        dst_tree = target_dir / tree
        if not src_tree.is_dir():
            logger.info("Replication source absent, skipping: %s", src_tree)
            continue
        if dst_tree.exists():
            shutil.rmtree(dst_tree)
        shutil.copytree(src_tree, dst_tree)

    # Phase 4.6: satellite build run files.
    if source is not None:
        _install_event_hooks(framework_root, target_dir)
        (target_dir / ".ai").mkdir(parents=True, exist_ok=True)
        (target_dir / _SOURCE_RECORD).write_text(f"{source_root.resolve()}\n", encoding="utf-8")

    # Phase 5: empty .env (overwrites any copy from the template).
    (target_dir / ".env").write_bytes(b"")

    # Phase 6: git init. Never commits.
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


def _translate_to_host_path(project_path: Path) -> Path:
    """Map a container ``/app/`` path to the host path the Docker daemon sees."""
    text = str(project_path)
    if not text.startswith("/app/"):
        return project_path
    host_root = os.environ.get("HOST_PROJECT_ROOT")
    if not host_root:
        raise BootstrapError(
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )
    return Path(host_root) / text[len("/app/"):]


def _read_project_name(compose_path: Path) -> str:
    """Return the top-level ``name:`` of a compose file."""
    import yaml  # local import: yaml must never load at module scope

    document = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` field; got: {actual!r}"
        )
    return actual.strip()


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines; every declaration is stored, the last one wins."""
    parsed: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        parsed[key] = value
    return parsed


async def _kill_group_and_reap(proc) -> None:
    """Kill the child's whole process group and reap the child.

    ``proc.pid`` is the group id because the child was started with
    ``start_new_session=True``. Neither error here may replace the one that
    ended the wait.
    """
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


async def _communicate_bounded(proc, timeout: float) -> tuple[bytes, bytes]:
    """``proc.communicate()`` bounded by ``timeout``; kills the group when the wait ends early."""
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _kill_group_and_reap(proc)
        raise
    except asyncio.CancelledError:
        await _kill_group_and_reap(proc)
        raise


async def start_target_runtime(project_path: Path) -> None:
    """Launch the target's compose stack and wait for its ``delta`` container to be Up."""
    # Step 1: path resolution.
    project_path = project_path.resolve()

    # Step 2: compose file.
    compose_path = project_path / "docker-compose.yml"
    project_name = _read_project_name(compose_path)

    # Step 3: read-only .env mount guard (operator hygiene, not the mount mechanism).
    host_project_root = _translate_to_host_path(project_path)
    env_path = project_path / ".env"
    problem = None
    if not env_path.is_file():
        problem = "Target .env file is missing"
    else:
        parsed = _parse_env_file(env_path)
        if "HOST_PROJECT_ROOT" not in parsed or not parsed["HOST_PROJECT_ROOT"]:
            problem = "Target .env file does not set HOST_PROJECT_ROOT"
        elif Path(parsed["HOST_PROJECT_ROOT"]) != host_project_root:
            problem = (
                f"Target .env sets HOST_PROJECT_ROOT to {parsed['HOST_PROJECT_ROOT']}, "
                "which is not this target's own root"
            )
    if problem:
        raise BootstrapError(
            f"{problem}: {env_path}. Target '{project_path.name}' must set HOST_PROJECT_ROOT "
            f"to its own host-absolute root, exactly: {host_project_root}. "
            "Copy .env.example to .env and set that value. It is the HOST_PROJECT_ROOT the "
            "target container receives in its own environment via `env_file`, and the one a "
            "manual `docker compose` run from the target directory interpolates into the "
            "volume paths."
        )

    # Step 4: docker compose up.
    if _is_running_in_container():
        compose_cwd = str(project_path.resolve())
    else:
        compose_cwd = str(_translate_to_host_path(project_path))
    env = {**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)}
    proc = await asyncio.create_subprocess_exec(
        "docker", "compose", "up", "-d", "--build",
        cwd=compose_cwd,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _stdout_bytes, stderr_bytes = await _communicate_bounded(proc, _COMPOSE_UP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        raise BootstrapError(
            f"`docker compose up` did not finish within {_COMPOSE_UP_TIMEOUT_SECONDS} seconds."
        ) from None
    if proc.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(f"`docker compose up` failed (exit {proc.returncode}): {stderr}")

    # Step 5: health check polling.
    for _attempt in range(_HEALTH_CHECK_ATTEMPTS):
        poll_proc = await asyncio.create_subprocess_exec(
            "docker", "ps", "--filter", f"name={project_name}-delta", "--format", "{{.Status}}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout_bytes, _poll_stderr = await _communicate_bounded(
                poll_proc, _DOCKER_PS_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            stdout_bytes = b""  # a poll that does not finish is a failed attempt
        if "Up" in stdout_bytes.decode("utf-8", errors="replace"):
            logger.info("Target container %s-delta is up.", project_name)
            return
        await asyncio.sleep(2)
    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status "
        f"after {_HEALTH_CHECK_ATTEMPTS} attempts."
    )
