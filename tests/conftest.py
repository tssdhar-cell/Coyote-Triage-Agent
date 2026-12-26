import json
import time

import pytest
from fastapi.testclient import TestClient

from app.database import Database
from app.llm import LLMClient, LLMError
from app.main import create_app
from app.schemas import IncidentReport
from app.service import AssessmentService
from app.tools import load_scenario


def statement(text, *ids):
    return {"statement": text, "evidence_ids": list(ids)}


def cause(kind, confidence, supporting=(), contradicting=()):
    return {"cause": kind, "service": None, "explanation": "test", "confidence": confidence, "supporting_ids": list(supporting), "contradicting_ids": list(contradicting)}


def call(tool, **kw):
    return {"tool": tool, "service": None, "query": None, "test_name": None, **kw}


class FakeProvider:
    """Scripted model. Defaults are harmless; tests override them, usually to misbehave."""
    name, model = "fake", "fake-1"

    def __init__(self, classification=None, steps=None, draft=None, fail=None, raw=None):
        self.classification = {"affected_services": [], "nature": ["unknown"], "urgency": "low", "safety_flags": [], "missing_information": [], "reason": "x", **(classification or {})}
        self.steps, self.fail, self.raw, self.prompts = list(steps or []), fail, raw, []
        self.draft = {"title": "Title", "summary": "Summary", "nature": ["functional_bug"], "impact_scope": "unknown", "completeness": "partial", "urgency": "low",
                      "urgency_reason": statement("reason"), "safety_flags": [], "affected_services": [], "affected_customers": "Unknown", "findings": [], "causes": [],
                      "conflicting_information": [], "missing_information": [], "next_steps": [], "related_reports": [], **(draft or {})}

    def complete(self, system, user, schema, name):
        self.prompts.append((name, user))
        if self.fail:
            raise LLMError(self.fail)
        if self.raw is not None:
            return self.raw
        if name == "InitialClassification":
            return json.dumps(self.classification)
        if name == "InvestigationStep":
            calls = self.steps.pop(0) if self.steps else []
            return json.dumps({"possible_explanations": [], "decision_summary": "d", "enough_evidence": not calls, "tool_calls": calls})
        return json.dumps(self.draft)


REGRESSION = {"steps": [[call("run_diagnostic_test", test_name="international_checkout_test"), call("get_service_logs", service="payment")]],
              "draft": {"urgency": "high", "affected_services": ["payment"], "findings": [statement("International checkout fails.", "TEST-PAY-INTL")],
                        "causes": [cause("deployment_regression", "strong", ["DEP-PAY-1", "TEST-PAY-INTL"])]}}


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "t.db")


@pytest.fixture
def triage(db):
    """Run one assessment with scripted providers; returns the stored row."""
    def go(scenario, *providers, **report):
        service = AssessmentService(db, LLMClient(list(providers), retry_wait=0))
        rep = IncidentReport(**{**load_scenario(scenario)["demo_report"], **report})
        aid = service.create(scenario, rep)
        service.run(aid, scenario, rep)
        return service.get(aid)
    return go


@pytest.fixture
def client(db):
    with TestClient(create_app(db, LLMClient([FakeProvider(**REGRESSION)], retry_wait=0))) as c:
        yield c


@pytest.fixture
def completed(client):
    r = client.post("/api/assessments", json={"scenario_id": "payment_regression", "report": load_scenario("payment_regression")["demo_report"]})
    assert r.status_code == 202
    for _ in range(100):
        row = client.get(f"/api/assessments/{r.json()['assessment_id']}").json()
        if row["status"] != "running":
            break
        time.sleep(0.05)
    assert row["status"] == "completed", row
    return row
