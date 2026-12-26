"""Creates, runs and stores assessments."""
import json
import logging
import uuid

from .database import Database, now
from .llm import LLMClient
from .safety import redact_obj
from .schemas import IncidentReport
from .tools import load_scenario
from .tracing import Tracer
from .workflow import TriageRun

log = logging.getLogger("triage")


class AssessmentService:
    def __init__(self, db: Database, llm: LLMClient):
        self.db, self.llm = db, llm
        # Work does not survive a restart, so do not leave old runs looking active.
        db.execute("UPDATE assessments SET status='failed', error='The server restarted during this investigation' WHERE status='running'")

    def create(self, scenario_id: str, report: IncidentReport) -> str:
        load_scenario(scenario_id)  # raises KeyError for an unknown environment
        aid = f"ASM-{uuid.uuid4().hex[:10]}"
        # Only the redacted report is ever stored.
        self.db.execute("INSERT INTO assessments(assessment_id,scenario_id,status,created_at,stage,report) VALUES(?,?,'running',?,'queued',?)",
                        (aid, scenario_id, now(), json.dumps(redact_obj(report.model_dump()))))
        return aid

    def run(self, aid: str, scenario_id: str, report: IncidentReport, correlation_id: str = "") -> None:
        tracer = Tracer(self.db, aid, correlation_id)

        def update(stage: str | None = None, early_warning: dict | None = None):
            if stage:
                self.db.execute("UPDATE assessments SET stage=? WHERE assessment_id=?", (stage, aid))
            if early_warning:
                self.db.execute("UPDATE assessments SET early_warning=? WHERE assessment_id=?", (json.dumps(early_warning), aid))
        try:
            state = TriageRun(scenario_id, self.llm, tracer, update).run(report)
            with self.db.connect() as c:
                c.executemany("INSERT INTO evidence VALUES(?,?,?)", [(aid, i, e.model_dump_json()) for i, e in state["evidence"].items()])
                c.execute("UPDATE assessments SET status='completed', stage='done', assessment=? WHERE assessment_id=?", (state["assessment"].model_dump_json(), aid))
        except Exception as e:  # last resort: fail visibly instead of leaving the run hanging
            log.error(json.dumps({"assessment_id": aid, "event": "run_failed", "error_category": type(e).__name__}))
            self.db.execute("UPDATE assessments SET status='failed', error=? WHERE assessment_id=?",
                            (f"The investigation failed ({type(e).__name__}). Treat this incident as unassessed and review it manually.", aid))
            tracer.add("workflow", "run_failed", "error", {"error_category": type(e).__name__})

    def get(self, aid: str) -> dict | None:
        return self.db.row("SELECT * FROM assessments WHERE assessment_id=?", (aid,))
