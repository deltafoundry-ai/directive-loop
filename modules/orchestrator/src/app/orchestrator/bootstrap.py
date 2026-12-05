"""Bootstrap core: scaffold a new target project from the framework's template.

Only standard-library modules are imported at module scope. Container-only
dependencies (such as ``yaml``) must be imported inside the function bodies that
consume them, so this module stays importable on the host.
"""

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

# Asset trees replicated whole from the source root into every target (Phase 4).
_REPLICATED_ASSET_TREES = ("blueprints", "scaffold")

# Phase 4.6 (satellite builds): where the factory's hook files live, and which are installed.
_HOOK_SOURCE = Path("scaffold") / "epoch-framework" / ".claude"
_HOOK_FILES = ("log_event.py", "fence.py")
_GUARD_HOOK = "guard_shell.py"
_SOURCE_RECORD = Path(".ai") / "source_root"

# Phase 3: the only suffixes that receive identity templating.
_TEMPLATED_SUFFIXES = {".yml", ".yaml", ".toml", ".md"}

_PLACEHOLDER = "{{PROJECT_NAME}}"


class BlueprintValidationError(Exception):
    """Raised when the template structure or composition is invalid."""


class BootstrapError(Exception):
    """Raised at the named bootstrap failure sites only (not a filesystem wrapper)."""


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
    """Phase 1: line-level text scan of the template compose file (never a YAML parse)."""
    lines = compose_path.read_text(encoding="utf-8").splitlines()

    for line in lines:
        if _PLACEHOLDER in line and not line.strip().startswith("name:"):
            raise BlueprintValidationError(
                f"{_PLACEHOLDER} may appear only on the top-level name: line of "
                f"{compose_path}, found: {line.strip()}"
            )

    in_services = False
    found_services = False
    found_delta = False
    for line in lines:
        if line and not line[0].isspace():
            if line.startswith("#"):
                continue
            if in_services:
                break  # next top-level key ends the services block
            if line.startswith("services:"):
                in_services = True
                found_services = True
            continue
        if in_services and line.strip() == "delta:":
            found_delta = True
            break

    if not found_services:
        raise BlueprintValidationError(
            f"{compose_path} has no top-level services: key"
        )
    if not found_delta:
        raise BlueprintValidationError(
            f"{compose_path} does not define a delta service under services:"
        )


def _sanitize_settings(config: dict) -> dict:
    """Remove every hook whose command names the shell guard, pruning emptied entries/events."""
    hooks_by_event = config.get("hooks")
    if not isinstance(hooks_by_event, dict):
        return config
    for event in list(hooks_by_event):
        entries = hooks_by_event[event]
        if not isinstance(entries, list):
            continue
        kept_entries = []
        for entry in entries:
            hook_list = entry.get("hooks") if isinstance(entry, dict) else None
            if not isinstance(hook_list, list):
                kept_entries.append(entry)
                continue
            kept_hooks = [
                hook
                for hook in hook_list
                if not (isinstance(hook, dict) and _GUARD_HOOK in str(hook.get("command", "")))
            ]
            if hook_list and not kept_hooks:
                continue  # entry emptied by the removal
            entry["hooks"] = kept_hooks
            kept_entries.append(entry)
        if entries and not kept_entries:
            del hooks_by_event[event]  # event emptied by the removal
        else:
            hooks_by_event[event] = kept_entries
    return config


def _install_satellite_hooks(framework_root: Path, target_dir: Path) -> None:
    """Phase 4.6: install the factory's event hook and build fence into a satellite build."""
    source_hook_dir = framework_root / _HOOK_SOURCE
    required = ("settings.json", *_HOOK_FILES)
    if not all((source_hook_dir / filename).is_file() for filename in required):
        logger.info("Event hook source absent, skipping: %s", str(source_hook_dir))
        return

    claude_dir = target_dir / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    for filename in _HOOK_FILES:
        shutil.copyfile(source_hook_dir / filename, claude_dir / filename)

    config = json.loads((source_hook_dir / "settings.json").read_text(encoding="utf-8"))
    config = _sanitize_settings(config)
    (claude_dir / "settings.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )


async def init_project(
    name: str, template: str = "epoch-framework", source: str | None = None
) -> Path:
    """Create ``<framework_root>/data/<name>`` from the template (Phases 1-6).

    Returns the target directory, built from ``_framework_root()`` and never resolved.
    Never commits: ``git init`` is the only git subprocess.
    """
    framework_root = _framework_root()
    source_root = framework_root if source is None else Path(source)
    if source is not None and not source_root.is_dir():
        raise BootstrapError(f"Source root is not a directory: {source_root}")

    template_dir = source_root / "scaffold" / template
    target_dir = framework_root / "data" / name

    # Phase 1 - blueprint structure validation (creates nothing).
    if template_dir.is_dir():
        compose_path = template_dir / "docker-compose.yml"
        if compose_path.is_file():
            _validate_compose(compose_path)
        elif source is None:
            raise BlueprintValidationError(
                f"Template {template_dir} has no docker-compose.yml"
            )

    # Phase 2 - blueprint replication.
    if target_dir.exists():
        raise BootstrapError(f"Project directory already exists: {target_dir}")
    if template_dir.is_dir():
        shutil.copytree(template_dir, target_dir)
    else:
        target_dir.mkdir(parents=True, exist_ok=False)
        logger.info(
            "Template subdirectory absent, creating bare project: %s", str(template_dir)
        )

    # Phase 3 - identity templating ({{PROJECT_NAME}} only).
    for path in target_dir.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix not in _TEMPLATED_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8")
        if _PLACEHOLDER in text:
            path.write_text(text.replace(_PLACEHOLDER, name), encoding="utf-8")

    # Phase 4 - asset-tree self-replication (Phase 4.5 is retired).
    for tree in _REPLICATED_ASSET_TREES:
        src_tree = source_root / tree
        dst_tree = target_dir / tree
        if src_tree.is_dir():
            if dst_tree.exists():
                shutil.rmtree(dst_tree)
            shutil.copytree(src_tree, dst_tree)
        else:
            logger.info("Replication source absent, skipping: %s", str(src_tree))

    # Phase 4.6 - satellite build run files (only when a source is given).
    if source is not None:
        _install_satellite_hooks(framework_root, target_dir)
        (target_dir / _SOURCE_RECORD).parent.mkdir(parents=True, exist_ok=True)
        (target_dir / _SOURCE_RECORD).write_text(
            f"{source_root.resolve()}\n", encoding="utf-8"
        )

    # Phase 5 - empty environment file.
    (target_dir / ".env").write_bytes(b"")

    # Phase 6 - git initialisation (never commits).
    proc = await asyncio.create_subprocess_exec(
        "git",
        "init",
        cwd=str(target_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        stderr_text = stderr.decode("utf-8", errors="replace").strip()
        raise BootstrapError(
            f"git init failed in {target_dir} (exit {proc.returncode}): {stderr_text}"
        )

    return target_dir


_CONTAINER_ROOT_PREFIX = "/app/"

_HEALTH_CHECK_ATTEMPTS = 30


def _translate_to_host_path(project_path: Path) -> Path:
    """Map a container ``/app/`` path to the host path the Docker daemon can see."""
    path_str = str(project_path)
    if not path_str.startswith(_CONTAINER_ROOT_PREFIX):
        return project_path
    host_root = os.environ.get("HOST_PROJECT_ROOT")
    if not host_root:
        raise BootstrapError(
            "HOST_PROJECT_ROOT environment variable is required to translate "
            "container paths for the Docker daemon."
        )
    return Path(host_root) / path_str[len(_CONTAINER_ROOT_PREFIX):]


def _read_project_name(compose_path: Path) -> str:
    """Return the top-level ``name:`` of a compose file (``FileNotFoundError`` propagates)."""
    import yaml

    document = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    actual = document.get("name") if isinstance(document, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise BootstrapError(
            f"Compose file at {compose_path} does not contain a string `name:` field; "
            f"got: {actual!r}"
        )
    return actual.strip()


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines; later declarations win; one matching quote layer is stripped."""
    values: dict[str, str] = {}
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
        values[key] = value
    return values


async def start_target_runtime(project_path: Path) -> None:
    """Launch the target's compose stack and wait for its ``delta`` container to be up."""
    project_path = project_path.resolve()

    compose_path = project_path / "docker-compose.yml"
    project_name = _read_project_name(compose_path)

    host_project_root = _translate_to_host_path(project_path)
    env_path = project_path / ".env"

    def _guard_error(problem: str) -> BootstrapError:
        return BootstrapError(
            f"{problem}: {env_path}. Target '{project_path.name}' must set "
            f"HOST_PROJECT_ROOT to its own host-absolute root, exactly: {host_project_root}. "
            "Copy .env.example to .env and set that value. It is the HOST_PROJECT_ROOT the "
            "target container receives in its own environment via `env_file`, and the one a "
            "manual `docker compose` run from the target directory interpolates into the "
            "volume paths."
        )

    if not env_path.is_file():
        raise _guard_error("Target .env file is missing")
    env_vars = _parse_env_file(env_path)
    if "HOST_PROJECT_ROOT" not in env_vars or not env_vars["HOST_PROJECT_ROOT"].strip():
        raise _guard_error("Target .env file does not set HOST_PROJECT_ROOT")
    host_root = env_vars["HOST_PROJECT_ROOT"].strip()
    if Path(host_root) != host_project_root:
        raise _guard_error(
            f"Target .env sets HOST_PROJECT_ROOT to {host_root}, "
            "which is not this target's own root"
        )

    if _is_running_in_container():
        compose_cwd = project_path.resolve()
    else:
        compose_cwd = _translate_to_host_path(project_path)

    proc = await asyncio.create_subprocess_exec(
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
    _, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BootstrapError(f"`docker compose up` failed (exit {proc.returncode}): {stderr}")

    for _attempt in range(1, _HEALTH_CHECK_ATTEMPTS + 1):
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
        poll_stdout, _ = await poll_proc.communicate()
        if "Up" in poll_stdout.decode("utf-8", errors="replace"):
            logger.info("Target container %s-delta is up.", project_name)
            return None
        await asyncio.sleep(2)

    raise TimeoutError(
        f"Container {project_name}-delta did not report an 'Up' status after "
        f"{_HEALTH_CHECK_ATTEMPTS} attempts."
    )
