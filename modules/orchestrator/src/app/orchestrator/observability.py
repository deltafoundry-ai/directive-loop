"""Observability event logger - flat JSONL append to ``{project_path}/.claude/{thread_id}.jsonl``."""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# @incident: cde-38-10 SD-03b close D-M13-1 (name-equals-value; pinned to prevent drift)
MILESTONE_START = "MILESTONE_START"
MILESTONE_END = "MILESTONE_END"


async def log_event(
    project_path: str | Path, thread_id: str, event_type: str, payload: dict
) -> None:
    """Append one flat JSONL event; disk faults are logged and suppressed."""
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    entry = {
        "timestamp": timestamp,
        "thread_id": thread_id,
        "event_type": event_type,
        **payload,
    }

    log_dir = Path(project_path) / ".claude"
    log_file = log_dir / f"{thread_id}.jsonl"

    # Serialize BEFORE any file I/O: a TypeError propagates and leaves no file behind.
    line = json.dumps(entry) + "\n"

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
