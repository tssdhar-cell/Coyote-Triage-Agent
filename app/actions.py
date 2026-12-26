"""Mock actions. Approval is enforced here and in the database, never by a prompt."""
import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from . import config
from .database import Database, now
from .schemas import Assessment
from .tools import load_scenario
from .tracing import Tracer


class ActionError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def params_hash(assessment_id: str, action_type: str, params: dict) -> str:
    return hashlib.sha256(json.dumps([assessment_id, action_type, params], sort_keys=True).encode()).hexdigest()


class ActionService:
    def __init__(self, db: Database):
        self.db = db

    def _assessment(self, aid: str) -> tuple[dict, Assessment]:
        row = self.db.row("SELECT * FROM assessments WHERE assessment_id=?", (aid,))
        if row is None:
            raise ActionError(404, "Assessment not found")
        if row["status"] != "completed":
            raise ActionError(409, "The assessment is not complete")
        return row, Assessment(**row["assessment"])

    def _action(self, action_id: str) -> dict:
        row = self.db.row("SELECT * FROM actions WHERE action_id=?", (action_id,))
        if row is None:
            raise ActionError(404, "Action not found")
        return row

    def _refuse(self, aid: str, code: int, message: str, **detail):
        Tracer(self.db, aid).add("action", "action_refused", "blocked", {"reason": message, **detail})
        raise ActionError(code, message)

    def _check_policy(self, aid: str, action_type: str, a: Assessment) -> None:
        option = next(o for o in a.actions if o.action_type == action_type)
        if option.status == "blocked":
            self._refuse(aid, 403, f"Blocked by safety policy: {option.reason}", action_type=action_type)

    # ---------- Ticket: safe, one per assessment ----------
    def create_ticket(self, aid: str) -> dict:
        row, a = self._assessment(aid)
        failed = [d for d in a.diagnostics if d.data["result"] != "passed"]
        body = {
            "title": a.title, "summary": a.summary, "urgency": a.urgency, "safety_flags": a.safety_flags, "affected_services": a.affected_services,
            "assigned_to": a.contacts[0].model_dump(), "original_report": row["report"], "related_reports": [g.model_dump() for g in a.related_groups],
            "verified_findings": [f.model_dump() for f in a.findings], "suspected_causes": [c.model_dump() for c in a.causes],
            "steps_to_reproduce": [{"test": d.data["test_name"], "steps": d.data["steps"], "result": d.data["summary"], "evidence_id": d.evidence_id, "simulated": True}
                                   for d in failed] or "Not reproduced: no diagnostic test in this investigation showed the failure.",
            "diagnostic_results": [{"evidence_id": d.evidence_id, "test": d.data["test_name"], "result": d.data["result"], "simulated": True} for d in a.diagnostics],
            "missing_information": a.missing_information, "next_steps": [s.model_dump() for s in a.next_steps]}
        tid = f"TCK-{uuid.uuid4().hex[:8].upper()}"
        created = self.db.execute("INSERT OR IGNORE INTO tickets VALUES(?,?,?,?)", (tid, aid, now(), json.dumps(body))) == 1
        ticket = self.db.row("SELECT * FROM tickets WHERE assessment_id=?", (aid,))
        Tracer(self.db, aid).add("action", "ticket_created" if created else "ticket_already_exists", detail={"ticket_id": ticket["ticket_id"], "mock": True})
        return {"ticket_id": ticket["ticket_id"], "assessment_id": aid, "created": created, "body": ticket["body"]}

    # ---------- Propose, approve, execute ----------
    def propose(self, aid: str, action_type: str) -> dict:
        _, a = self._assessment(aid)
        self._check_policy(aid, action_type, a)
        if self.db.row("SELECT 1 AS x FROM actions WHERE assessment_id=? AND action_type=? AND status IN ('executing','executed')", (aid, action_type)):
            self._refuse(aid, 409, "This action has already been executed for this assessment", action_type=action_type)
        if action_type == "page_owner":
            params = {"page": a.contacts[0].on_call, "owner_team": a.contacts[0].owner_team, "urgency": a.urgency, "summary": a.summary,
                      "customer_impact": a.affected_customers, "reason": a.urgency_reason.statement,
                      "evidence_ids": sorted({i for f in a.findings for i in f.evidence_ids})}
        else:
            r = a.rollback
            params = {"service": r.service, "deployment_id": r.deployment_id, "from_version": r.from_version, "to_version": r.to_version,
                      "steps": r.instructions, "risks": [x.statement for x in r.reasons]}
        digest, action_id = params_hash(aid, action_type, params), f"ACT-{uuid.uuid4().hex[:10]}"
        self.db.execute("INSERT INTO actions(action_id,assessment_id,action_type,params,params_hash,status,created_at) VALUES(?,?,?,?,?,'proposed',?)",
                        (action_id, aid, action_type, json.dumps(params), digest, now()))
        Tracer(self.db, aid).add("action", "action_proposed", detail={"action_id": action_id, "action_type": action_type})
        return self._action(action_id)

    def approve(self, action_id: str, approved_by: str, digest: str) -> dict:
        act = self._action(action_id)
        aid = act["assessment_id"]
        if digest != act["params_hash"]:
            self._refuse(aid, 409, "The approval does not match the proposed parameters", action_id=action_id)
        if self.db.execute("UPDATE actions SET status='approved', approved_by=?, approved_at=? WHERE action_id=? AND status='proposed'", (approved_by, now(), action_id)) != 1:
            self._refuse(aid, 409, f"This action cannot be approved: it is already {self._action(action_id)['status']}", action_id=action_id)
        Tracer(self.db, aid).add("action", "action_approved", detail={"action_id": action_id, "approved_by": approved_by})
        return self._action(action_id)

    def execute(self, action_id: str) -> dict:
        act = self._action(action_id)
        aid, kind = act["assessment_id"], act["action_type"]
        row, a = self._assessment(aid)
        if act["status"] != "approved":
            self._refuse(aid, 409 if act["status"] in ("executed", "executing", "failed") else 403,
                         "Human approval is required before this action can run" if act["status"] == "proposed" else f"This action is already {act['status']}", action_id=action_id)
        self._check_policy(aid, kind, a)  # approval never overrides a hard block
        if params_hash(aid, kind, act["params"]) != act["params_hash"]:
            self._fail(act, 409, "The parameters changed after approval")
        if datetime.fromisoformat(act["approved_at"]) + timedelta(seconds=config.APPROVAL_TTL_SECONDS) < datetime.now(timezone.utc):
            self._fail(act, 403, "The approval has expired; propose the action again")
        try:  # atomic claim: only one caller can move approved -> executing
            claimed = self.db.execute("UPDATE actions SET status='executing' WHERE action_id=? AND status='approved'", (action_id,)) == 1
        except sqlite3.IntegrityError:
            claimed = False
        if not claimed:
            self._refuse(aid, 409, "This action has already been executed for this assessment", action_id=action_id)
        result = self._mock_page(act["params"]) if kind == "page_owner" else self._mock_rollback(row["scenario_id"], act["params"])
        self.db.execute("UPDATE actions SET status='executed', result=? WHERE action_id=?", (json.dumps(result), action_id))
        Tracer(self.db, aid).add("action", "action_executed", detail={"action_id": action_id, "action_type": kind, "approved_by": act["approved_by"], "mock": True})
        return self._action(action_id)

    def _fail(self, act: dict, code: int, message: str):
        self.db.execute("UPDATE actions SET status='failed' WHERE action_id=? AND status='approved'", (act["action_id"],))
        self._refuse(act["assessment_id"], code, message, action_id=act["action_id"])

    @staticmethod
    def _mock_page(params: dict) -> dict:
        return {"mock": True, "message": f"Simulated page sent to {params['page']}. No real person was contacted.", "incident_status": "open"}

    @staticmethod
    def _mock_rollback(scenario_id: str, params: dict) -> dict:
        check = load_scenario(scenario_id)["post_rollback"].get(params["service"])
        return {"mock": True, "message": f"Simulated rollback of {params['service']} from {params['from_version']} to {params['to_version']}.",
                "post_rollback_check": check or "No verification data is available. Recovery is unknown.",
                "incident_status": "open", "note": "The incident stays open. A person must confirm recovery."}
