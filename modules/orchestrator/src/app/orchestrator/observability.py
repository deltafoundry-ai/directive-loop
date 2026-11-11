"""Observability event logger: flat-spread JSONL events, one file per thread."""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MILESTONE_START = "MILESTONE_START"
MILESTONE_END = "MILESTONE_END"


async def log_event(
    project_path: str | Path, thread_id: str, event_type: str, payload: dict
) -> None:
    """Append one flat JSONL event to ``{project_path}/.claude/{thread_id}.jsonl``.

    Serialization errors propagate; disk faults are logged and suppressed.
    """
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")  # UTC ISO-8601, Z-suffix (load-bearing literal)
    entry = {
        "timestamp": timestamp,
        "thread_id": thread_id,
        "event_type": event_type,
        **payload,
    }
    # Serialize BEFORE any filesystem work so a TypeError leaves nothing on disk.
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
        return
