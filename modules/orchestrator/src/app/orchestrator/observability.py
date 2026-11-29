"""Observability event logger: per-thread JSONL telemetry for the milestone lifecycle.

Each event is appended as one flat JSON line to ``{project_path}/.claude/{thread_id}.jsonl``.
Payload keys are spread at the top level of the entry beside ``timestamp``, ``thread_id`` and
``event_type``. A disk fault drops the event with a warning; a serialization error surfaces.
"""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MILESTONE_START = "MILESTONE_START"
MILESTONE_END = "MILESTONE_END"


async def log_event(project_path: str | Path, thread_id: str, event_type: str, payload: dict) -> None:
    """Append one flat JSONL event to the thread's observability partition.

    Raises ``TypeError`` when the payload is not JSON-serializable, before touching the disk.
    ``IOError``/``OSError`` from creating the partition or appending the line are suppressed and
    logged as a warning; the event is dropped and the call returns ``None``.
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
    log_file = log_dir / f"{thread_id}.jsonl"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as handle:
            handle.write(line)
    except (IOError, OSError) as exc:
        logger.warning(
            "observability: could not append %s to %s (%s) — event dropped",
            event_type,
            log_dir,
            exc,
        )
