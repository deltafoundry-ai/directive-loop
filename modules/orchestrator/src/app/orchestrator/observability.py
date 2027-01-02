"""Foreman event log: one JSONL file per thread under ``{project}/.claude``."""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# The event types the framework emits; each value equals its name.
MILESTONE_START = "MILESTONE_START"
MILESTONE_END = "MILESTONE_END"


async def log_event(
    project_path: str | Path, thread_id: str, event_type: str, payload: dict
) -> None:
    """Append one event to ``{project_path}/.claude/{thread_id}.jsonl``.

    The payload keys are written at the top level of the entry. An I/O failure
    drops the event with a warning. A payload that JSON cannot serialize raises
    ``TypeError`` before anything touches the disk.
    """
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    entry = {
        "timestamp": timestamp,
        "thread_id": thread_id,
        "event_type": event_type,
        **payload,
    }
    line = json.dumps(entry) + "\n"
    log_dir = Path(project_path) / ".claude"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / f"{thread_id}.jsonl", "a", encoding="utf-8") as handle:
            handle.write(line)
    except (IOError, OSError) as exc:
        logger.warning(
            "observability: could not append %s to %s (%s) \N{EM DASH} event dropped",
            event_type,
            log_dir,
            exc,
        )
