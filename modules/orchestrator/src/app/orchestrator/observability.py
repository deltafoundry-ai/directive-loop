"""Observability event logger: structured JSONL events partitioned by thread."""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MILESTONE_START = "MILESTONE_START"
MILESTONE_END = "MILESTONE_END"


async def log_event(
    project_path: str | Path,
    thread_id: str,
    event_type: str,
    payload: dict,
) -> None:
    """Append one flat-payload JSON line to ``{project_path}/.claude/{thread_id}.jsonl``.

    Serialization errors (``TypeError``) surface to the caller; disk faults
    (``IOError``/``OSError``) are logged as a warning and suppressed.
    """
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")  # UTC ISO-8601, Z-suffix (load-bearing literal)
    entry = {
        "timestamp": timestamp,
        "thread_id": thread_id,
        "event_type": event_type,
        **payload,
    }
    # Serialize BEFORE any I/O so a failure leaves no partial line or file.
    line = json.dumps(entry) + "\n"

    log_dir = Path(project_path) / ".claude"
    file_path = log_dir / f"{thread_id}.jsonl"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(file_path, "a", encoding="utf-8") as handle:
            handle.write(line)
    except (IOError, OSError) as exc:
        logger.warning(
            "observability: could not append %s to %s (%s) — event dropped",
            event_type,
            log_dir,
            exc,
        )
