"""Observability event logger: the sole Foreman on-disk artifact (`.claude/{thread_id}.jsonl`)."""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MILESTONE_START = "MILESTONE_START"
MILESTONE_END = "MILESTONE_END"


async def log_event(project_path: str | Path, thread_id: str, event_type: str, payload: dict) -> None:
    """Append one flat-spread JSONL event to `{project_path}/.claude/{thread_id}.jsonl`.

    Serialization errors propagate; disk I/O errors are logged and suppressed.
    """
    log_dir = Path(project_path) / ".claude"
    log_file = log_dir / f"{thread_id}.jsonl"
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    entry = {
        "timestamp": timestamp,
        "thread_id": thread_id,
        "event_type": event_type,
        **payload,
    }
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
