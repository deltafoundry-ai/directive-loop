"""Bootstrap: instantiate a new project under ``<framework_root>/data/<name>``.

Phases 1-6 of ``init_project``. Phase 4.5 and Phase 7 are retired. Only stdlib
modules are imported at module scope (no YAML here; see the import-safety rule).
"""
import asyncio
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

_TEMPLATED_SUFFIXES = {".yml", ".yaml", ".toml", ".md"}
_PLACEHOLDER = "{{PROJECT_NAME}}"


class BlueprintValidationError(Exception):
    """Raised when the blueprint (template compose file) structure is invalid."""


class BootstrapError(Exception):
    """Raised at the named bootstrap failure sites only (not a generic wrapper)."""


def _is_running_in_container() -> bool:
    """True when ``/.dockerenv`` exists: the sole context-detection mechanism."""
    return Path("/.dockerenv").exists()


def _framework_root() -> Path:
    """Resolve the framework root: env override, then ``/app``, then the cwd."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if Path("/app").exists():
        return Path("/app")
    return Path.cwd()


def _validate_compose(compose_text: str) -> None:
    """Line-level text scan of a compose file (never a YAML parse)."""
    section: str | None = None  # the current top-level key
    seen_services = False
    seen_delta = False
    for line in compose_text.splitlines():
        stripped = line.strip()
        if _PLACEHOLDER in line and not stripped.startswith("name:"):
            raise BlueprintValidationError(
                f"{_PLACEHOLDER} is allowed only on the top-level name: line, found: {stripped}"
            )
        if not stripped:
            continue
        if not line[0].isspace():
            if stripped.startswith("#"):
                continue  # a column-0 comment neither opens nor closes a section
            if stripped.startswith("services:"):
                section = "services"
                seen_services = True
            else:
                section = "other"
            continue
        if section == "services" and stripped == "delta:":
            seen_delta = True
    if not seen_services:
        raise BlueprintValidationError("Compose file has no top-level services: section")
    if not seen_delta:
        raise BlueprintValidationError("Compose file has no delta service under services:")


def _template_project_name(target_dir: Path, name: str) -> None:
    for path in target_dir.rglob("*"):
        if path.suffix not in _TEMPLATED_SUFFIXES or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if _PLACEHOLDER in text:
            path.write_text(text.replace(_PLACEHOLDER, name), encoding="utf-8")


def _replicate_asset_trees(source_root: Path, target_dir: Path) -> None:
    for tree in _REPLICATED_ASSET_TREES:
        src_tree = source_root / tree
        dst_tree = target_dir / tree
        if not src_tree.exists():
            logger.info("Replication source absent, skipping: %s", src_tree)
            continue
        if dst_tree.exists():
            shutil.rmtree(dst_tree)
        shutil.copytree(src_tree, dst_tree)


def _filter_hook_settings(config: dict) -> dict:
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return config
    cleaned: dict = {}
    for event, entries in hooks.items():
        kept_entries = []
        for entry in entries if isinstance(entries, list) else []:
            items = entry.get("hooks") if isinstance(entry, dict) else None
            if not isinstance(items, list):
                continue
            kept = [
                item
                for item in items
                if not (isinstance(item, dict) and _GUARD_HOOK in str(item.get("command", "")))
            ]
            if kept:
                kept_entries.append({**entry, "hooks": kept})
        if kept_entries:
            cleaned[event] = kept_entries
    return {**config, "hooks": cleaned}


def _install_satellite_run_files(framework_root: Path, source_root: Path, target_dir: Path) -> None:
    """Phase 4.6: event hook, build fence and source record for a satellite build."""
    hook_source_dir = framework_root / _HOOK_SOURCE
    required = ("settings.json", *_HOOK_FILES)
    if not all((hook_source_dir / fname).is_file() for fname in required):
        logger.info("Event hook source absent, skipping: %s", hook_source_dir)
    else:
        hook_target_dir = target_dir / ".claude"
        hook_target_dir.mkdir(parents=True, exist_ok=True)
        for fname in _HOOK_FILES:
            (hook_target_dir / fname).write_bytes((hook_source_dir / fname).read_bytes())
        config = json.loads((hook_source_dir / "settings.json").read_text(encoding="utf-8"))
        config = _filter_hook_settings(config)
        (hook_target_dir / "settings.json").write_text(
            json.dumps(config, indent=2) + "\n", encoding="utf-8"
        )
    (target_dir / ".ai").mkdir(parents=True, exist_ok=True)
    (target_dir / _SOURCE_RECORD).write_text(f"{source_root.resolve()}\n", encoding="utf-8")


async def init_project(
    name: str, template: str = "epoch-framework", source: str | None = None
) -> Path:
    """Instantiate ``<framework_root>/data/<name>`` and return that (unresolved) path."""
    framework_root = _framework_root()
    source_root = framework_root if source is None else Path(source)
    if source is not None:
        if not source_root.is_dir():
            raise BootstrapError(f"Source root is not a directory: {source_root}")
        if source_root.resolve() == framework_root.resolve():
            raise BootstrapError(
                f"{source_root} is the framework root: a framework build takes no --source; omit it"
            )

    # Phase 1: blueprint structure validation (text scan only).
    template_dir = source_root / "scaffold" / template
    if template_dir.is_dir():
        compose_file = template_dir / "docker-compose.yml"
        if source is None or compose_file.is_file():
            if not compose_file.is_file():
                raise BlueprintValidationError(f"Template has no docker-compose.yml: {template_dir}")
            _validate_compose(compose_file.read_text(encoding="utf-8"))

    # Phase 2: blueprint replication.
    target_dir = framework_root / "data" / name
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if template_dir.is_dir():
        shutil.copytree(template_dir, target_dir)
    else:
        target_dir.mkdir(parents=True)
        logger.info("Template subdirectory absent, creating bare project: %s", template_dir)

    # Phase 3: identity templating ({{PROJECT_NAME}} only).
    _template_project_name(target_dir, name)

    # Phase 4: asset-tree self-replication (Phase 4.5 retired).
    _replicate_asset_trees(source_root, target_dir)

    # Phase 4.6: satellite build run files.
    if source is not None:
        _install_satellite_run_files(framework_root, source_root, target_dir)

    # Phase 5: an empty .env, overwriting any copy.
    (target_dir / ".env").write_bytes(b"")

    # Phase 6: git init (never commits).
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
        raise BootstrapError(
            f"git init failed in {target_dir} (exit {proc.returncode}): "
            f"{stderr.decode('utf-8', errors='replace').strip()}"
        )
    return target_dir


def _translate_to_host_path(project_path: Path) -> Path:
    """Map a container ``/app/...`` path to the host path the Docker daemon sees."""
    if str(project_path).startswith("/app/"):
        host_root = os.environ.get("HOST_PROJECT_ROOT")
        if not host_root:
            raise BootstrapError(
                "HOST_PROJECT_ROOT environment variable is required to translate "
                "container paths for the Docker daemon."
            )
        return Path(host_root) / project_path.relative_to("/app")
    return project_path


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines; strip one layer of matching surrounding quotes."""
    values: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def _read_project_name(compose_path: Path) -> str:
    """Return the top-level ``name:`` of a compose file."""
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


async def _kill_group_and_reap(proc: asyncio.subprocess.Process) -> None:
    """Kill the child's whole process group, then reap the child (bounded to 2 s)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except asyncio.TimeoutError:
        pass


async def start_target_runtime(project_path: Path) -> None:
    """Launch the target's compose stack and poll until its ``delta`` container is Up."""
    project_path = project_path.resolve()
    project_name = _read_project_name(project_path / "docker-compose.yml")

    # Read-only fail-loud .env mount guard (operator hygiene, not the mount mechanism).
    host_project_root = _translate_to_host_path(project_path)
    env_path = project_path / ".env"
    problem: str | None = None
    if not env_path.is_file():
        problem = "Target .env file is missing"
    else:
        env_vars = _parse_env_file(env_path)
        if not env_vars.get("HOST_PROJECT_ROOT"):
            problem = "Target .env file does not set HOST_PROJECT_ROOT"
        elif Path(env_vars["HOST_PROJECT_ROOT"]) != host_project_root:
            problem = (
                f"Target .env sets HOST_PROJECT_ROOT to {env_vars['HOST_PROJECT_ROOT']}, "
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

    # docker compose up, bounded; its process group is killed when the wait ends early.
    if _is_running_in_container():
        compose_cwd = str(project_path.resolve())
    else:
        compose_cwd = str(_translate_to_host_path(project_path))
    env = {**os.environ, "HOST_PROJECT_ROOT": str(host_project_root)}
    proc = await asyncio.create_subprocess_exec(
        "docker", "compose", "up", "-d", "--build",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=compose_cwd,
        env=env,
        start_new_session=True,
    )
    try:
        _stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=_COMPOSE_UP_TIMEOUT_SECONDS
        )
    except asyncio.CancelledError:
        await _kill_group_and_reap(proc)
        raise
    except asyncio.TimeoutError:
        await _kill_group_and_reap(proc)
        timed_out = True
    else:
        timed_out = False
    if timed_out:
        raise BootstrapError(
            f"`docker compose up` did not finish within {_COMPOSE_UP_TIMEOUT_SECONDS} seconds."
        )
    if proc.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(f"`docker compose up` failed (exit {proc.returncode}): {stderr}")

    # Health check: poll `docker ps` for an Up status.
    for _attempt in range(_HEALTH_CHECK_ATTEMPTS):
        poll_proc = await asyncio.create_subprocess_exec(
            "docker", "ps", "--filter", f"name={project_name}-delta", "--format", "{{.Status}}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout_bytes: bytes | None = None
        try:
            stdout_bytes, _poll_stderr = await asyncio.wait_for(
                poll_proc.communicate(), timeout=_DOCKER_PS_TIMEOUT_SECONDS
            )
        except asyncio.CancelledError:
            await _kill_group_and_reap(poll_proc)
            raise
        except asyncio.TimeoutError:
            await _kill_group_and_reap(poll_proc)
        if stdout_bytes is not None and "Up" in stdout_bytes.decode("utf-8", errors="replace"):
            logger.info("Target container %s-delta is up.", project_name)
            return None
        await asyncio.sleep(2)
    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status "
        f"after {_HEALTH_CHECK_ATTEMPTS} attempts."
    )
