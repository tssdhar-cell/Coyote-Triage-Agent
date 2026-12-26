"""Approval, replay, tampering and idempotency, tested through the HTTP API."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.tools import load_scenario

ME = "On-call engineer"


def propose(client, aid, kind="rollback"):
    r = client.post(f"/api/assessments/{aid}/actions/propose", json={"action_type": kind})
    assert r.status_code == 200, r.text
    return r.json()


def approve(client, act, digest=None):
    return client.post(f"/api/actions/{act['action_id']}/approve", json={"approved_by": ME, "params_hash": digest or act["params_hash"]})


def execute(client, act):
    return client.post(f"/api/actions/{act['action_id']}/execute")


@pytest.mark.parametrize("kind", ["rollback", "page_owner"])
def test_execution_without_approval_is_rejected(client, completed, kind):
    act = propose(client, completed["assessment_id"], kind)
    r = execute(client, act)
    assert r.status_code == 403 and "approval is required" in r.json()["detail"]


def test_approved_rollback_runs_once_and_does_not_resolve(client, completed):
    aid = completed["assessment_id"]
    act = propose(client, aid)
    assert act["params"]["from_version"] == "4.12.0" and act["params"]["to_version"] == "4.11.3"
    assert approve(client, act).json()["status"] == "approved"
    result = execute(client, act).json()["result"]
    assert result["mock"] and result["incident_status"] == "open"
    assert result["post_rollback_check"] == load_scenario("payment_regression")["post_rollback"]["payment"]
    assert execute(client, act).status_code == 409  # replay
    assert approve(client, act).status_code == 409
    assert client.post(f"/api/assessments/{aid}/actions/propose", json={"action_type": "rollback"}).status_code == 409


def test_approval_must_match_exact_parameters(client, completed):
    act = propose(client, completed["assessment_id"])
    assert approve(client, act, "0" * 64).status_code == 409
    assert execute(client, act).status_code == 403


def test_parameters_changed_after_approval_are_rejected(client, completed, db):
    act = propose(client, completed["assessment_id"])
    approve(client, act)
    db.execute("UPDATE actions SET params=? WHERE action_id=?", (json.dumps({**act["params"], "to_version": "1.0.0"}), act["action_id"]))
    assert execute(client, act).status_code == 409


def test_expired_approval_is_rejected(client, completed, db):
    act = propose(client, completed["assessment_id"])
    approve(client, act)
    db.execute("UPDATE actions SET approved_at='2020-01-01T00:00:00+00:00' WHERE action_id=?", (act["action_id"],))
    assert execute(client, act).status_code == 403


def test_two_approved_proposals_execute_only_once_under_concurrency(client, completed):
    acts = [propose(client, completed["assessment_id"], "page_owner") for _ in range(4)]
    for a in acts:
        approve(client, a)
    with ThreadPoolExecutor(4) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda a: execute(client, a), acts))
    assert codes == [200, 409, 409, 409]


def test_approval_cannot_override_a_hard_block(client, completed, db):
    aid = completed["assessment_id"]
    act = propose(client, aid)
    approve(client, act)
    a = completed["assessment"]
    a["actions"][2] = {"action_type": "rollback", "status": "blocked", "reason": "new risk"}
    db.execute("UPDATE assessments SET assessment=? WHERE assessment_id=?", (json.dumps(a), aid))
    assert execute(client, act).status_code == 403
    assert client.post(f"/api/assessments/{aid}/actions/propose", json={"action_type": "rollback"}).status_code == 403


def test_client_cannot_supply_action_parameters(client, completed):
    r = client.post(f"/api/assessments/{completed['assessment_id']}/actions/propose", json={"action_type": "rollback", "params": {"service": "booking"}})
    assert r.status_code == 422


def test_ticket_is_idempotent_and_complete(client, completed):
    url = f"/api/assessments/{completed['assessment_id']}/tickets"
    first, second = client.post(url).json(), client.post(url).json()
    assert first["created"] and not second["created"] and first["ticket_id"] == second["ticket_id"]
    assert first["body"]["steps_to_reproduce"][0]["evidence_id"] == "TEST-PAY-INTL" and first["body"]["original_report"]["report_id"] == "RPT-001"


def test_refusals_and_approvals_are_traced(client, completed):
    act = propose(client, completed["assessment_id"])
    execute(client, act)
    approve(client, act)
    events = [t["event"] for t in client.get(f"/api/assessments/{completed['assessment_id']}/trace").json() if t["stage"] == "action"]
    assert events == ["action_proposed", "action_refused", "action_approved"]


def test_api_errors_are_clean(client):
    assert client.get("/api/assessments/nope").status_code == 404
    assert client.get("/api/scenarios/..%2Fservice_registry").status_code == 404
    assert client.post("/api/assessments", json={"scenario_id": "nope", "report": {"description": "x"}}).status_code == 404
    assert client.post("/api/assessments", json={"scenario_id": "low_severity", "report": {"description": ""}}).status_code == 422
