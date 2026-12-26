"""Each trace event goes to SQLite (shown in the UI) and to stderr as one JSON line."""
import json
import logging
import time

from .database import Database
from .safety import redact_obj

log = logging.getLogger("triage")


class Tracer:
    def __init__(self, db: Database, assessment_id: str, correlation_id: str = ""):
        self.db, self.assessment_id, self.correlation_id = db, assessment_id, correlation_id or assessment_id

    def add(self, stage: str, event: str, status: str = "ok", detail: dict | None = None, start: float | None = None) -> None:
        detail = redact_obj(detail or {})
        ms = None if start is None else round((time.perf_counter() - start) * 1000)
        self.db.add_trace(self.assessment_id, stage, event, status, ms, {**detail, "correlation_id": self.correlation_id})
        log.info(json.dumps({"assessment_id": self.assessment_id, "correlation_id": self.correlation_id, "stage": stage,
                             "event": event, "status": status, "duration_ms": ms, **detail}))
