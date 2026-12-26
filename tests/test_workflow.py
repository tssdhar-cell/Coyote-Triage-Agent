"""Grounding, tools, limits, correlation, isolation and provider failure."""
import json

import pytest

from app import config
from app.llm import LLMClient, LLMError, strict_schema
from app.schemas import Draft, InitialClassification, ToolRequest
from app.tools import Toolbox, ToolArgumentError, ToolUnavailable, scenario_ids
from tests.conftest import REGRESSION, FakeProvider, call, cause, statement


def tool(name, **kw):
    return ToolRequest(**call(name, **kw))


# ---------- Grounding ----------
def test_invalid_citations_get_one_correction_then_are_removed(triage):
    p = FakeProvider(draft={"findings": [statement("Made up", "LOG-FAKE-9"), statement("Payment is degraded", "HEALTH-PAY-PAYMENT", "LOG-FAKE-9")]})
    a = triage("payment_regression", p)["assessment"]
    assert sum(name == "Draft" for name, _ in p.prompts) == 2
    assert [f["evidence_ids"] for f in a["findings"]] == [["HEALTH-PAY-PAYMENT"]]
    assert any("LOG-FAKE-9" in w for w in a["grounding_warnings"])


def test_evidence_from_another_scenario_is_rejected(triage):
    a = triage("low_severity", FakeProvider(draft={"findings": [statement("x", "HEALTH-PAY-PAYMENT")]}))["assessment"]
    assert a["findings"] == []


def test_reported_claim_is_not_a_finding(triage):
    a = triage("payment_regression", FakeProvider(draft={"findings": [statement("Customers cannot pay", "RPT-001")]}))["assessment"]
    assert a["findings"] == [] and any(c["statement"] == "Customers cannot pay" for c in a["reported_claims"])


def test_history_alone_cannot_support_a_cause(triage):
    p = FakeProvider(steps=[[call("search_historical_incidents", query="international payment currency")]], draft={"causes": [cause("software_bug", "strong", ["HIST-031"])]})
    assert triage("payment_regression", p)["assessment"]["causes"][0]["confidence"] == "weak"


def test_deployment_after_onset_cannot_be_blamed(triage):
    p = FakeProvider(draft={"urgency": "medium", "causes": [cause("deployment_regression", "strong", ["DEP-CON-1", "HEALTH-CON-FLIGHT_SEARCH"])]})
    a = triage("conflicting_deployment", p)["assessment"]
    assert a["causes"][0]["confidence"] == "weak" and "HEALTH-CON-FLIGHT_SEARCH" in a["causes"][0]["contradicting_ids"]
    assert a["rollback"]["eligible"] is False


def test_number_not_in_cited_evidence_is_flagged(triage):
    a = triage("payment_regression", FakeProvider(draft={"findings": [statement("Error rate is 45%", "HEALTH-PAY-PAYMENT")]}))["assessment"]
    assert any("45" in w for w in a["grounding_warnings"])


@pytest.mark.parametrize("text,wrong", [("Released on 2025-12-26", True), ("Released at 2025-12-26T09:42:00Z", True), ("Released at 2026-12-26T09:42:00Z", False)])
def test_wrong_date_is_flagged(triage, text, wrong):
    a = triage("payment_regression", FakeProvider(draft={"findings": [statement(text, "DEP-PAY-1")]}))["assessment"]
    assert any("2025-12-26" in w for w in a["grounding_warnings"]) is wrong


def test_time_that_is_in_no_evidence_is_flagged(triage):
    a = triage("payment_regression", FakeProvider(draft={"next_steps": [statement("List payments failing since 09:45 UTC", "HEALTH-PAY-PAYMENT")]}))["assessment"]
    assert any("09:45" in w for w in a["grounding_warnings"])
    a = triage("payment_regression", FakeProvider(draft={"next_steps": [statement("List payments failing since 09:47 UTC", "HEALTH-PAY-PAYMENT")]}))["assessment"]
    assert not any("times" in w for w in a["grounding_warnings"])


def test_steps_match_the_buttons_and_name_the_service_at_fault(triage):
    a = triage("payment_regression", FakeProvider(**REGRESSION))["assessment"]
    assert [s["statement"] for s in a["next_steps"]] == ["Page payments-oncall (Payments Team).", "Review rollback of payment to 4.11.3."]
    p = FakeProvider(draft={"affected_services": ["booking"], "causes": [cause("deployment_regression", "strong", ["DEP-SEC-1", "HEALTH-SEC-AUTHENTICATION"])]})
    assert triage("security_incident", p)["assessment"]["causes"][0]["service"] == "authentication"


def test_source_mentions_are_trimmed_from_steps(triage):
    steps = ["Ask Booking Team to pause cleanup jobs per runbook RUN-DATALOSS", "Confirm backups as outlined in the data loss runbook.", "Count failures per hour"]
    a = triage("payment_regression", FakeProvider(draft={"next_steps": [statement(s) for s in steps]}))["assessment"]
    assert [s["statement"].rstrip(".") for s in a["next_steps"]] == ["Ask Booking Team to pause cleanup jobs", "Confirm backups", "Count failures per hour"]


def test_repeating_finished_checks_gets_a_correction(triage):
    p = FakeProvider(classification={"nature": ["functional_bug"]}, draft={"urgency": "high", "next_steps": [statement("Check error codes in payment logs as outlined in the runbook.", "RUN-PAYMENT")]})
    triage("payment_regression", p)
    assert sum(name == "Draft" for name, _ in p.prompts) == 2 and "already finished" in p.prompts[-1][1]


def test_low_urgency_without_observed_evidence_gets_a_correction(triage):
    p = FakeProvider(draft={"urgency": "low", "urgency_reason": statement("Just a typo", "RPT-301")})
    a = triage("low_severity", p)["assessment"]
    assert sum(name == "Draft" for name, _ in p.prompts) == 2 and a["urgency"] == "undetermined"


# ---------- Tools and limits ----------
def test_tool_call_limit_and_duplicate_prevention(triage, db):
    names = ["international_checkout_test", "domestic_checkout_test", "payment_authorization_test"]
    steps = [[call("run_diagnostic_test", test_name=n) for n in names], [call("run_diagnostic_test", test_name=names[0]), call("get_service_logs", service="payment"), call("get_service_logs", service="booking")]] + \
            [[call("get_service_logs", service=s) for s in group] for group in (["authentication", "notification", "api_gateway"], ["flight_search", "hotel_search", "internal_reporting"])]
    triage("payment_regression", FakeProvider(steps=steps))
    used = [json.dumps(t["detail"]["arguments"]) for t in db.rows("SELECT * FROM trace WHERE stage='run_tools' AND event='tool_call'")]
    assert len(used) == config.MAX_INVESTIGATION_TOOL_CALLS == len(set(used))


@pytest.mark.parametrize("req", [tool("delete_everything"), tool("get_service_logs", service="../../etc/passwd"), tool("get_service_logs"),
                                 tool("run_diagnostic_test", test_name="rm -rf /"), tool("search_runbooks", query="x" * 500)])
def test_invalid_tool_arguments_are_refused(req):
    with pytest.raises(ToolArgumentError):
        Toolbox("payment_regression").run(req)


def test_unavailable_is_not_healthy(triage):
    with pytest.raises(ToolUnavailable):
        Toolbox("tools_unavailable").run(tool("get_service_health"))
    a = triage("tools_unavailable", FakeProvider(draft={"urgency": "low"}))["assessment"]
    assert a["urgency"] == "undetermined" and any("does not mean the service is healthy" in x for x in a["limitations"])


def test_scenarios_are_isolated_and_ids_unique():
    seen = {}
    for sid in scenario_ids():
        t = Toolbox(sid)
        records = [r for key in ("related_reports", "active_incidents", "service_health", "deployments", "logs") for r in t.scenario[key]] + list(t.scenario["diagnostics"].values())
        for r in records:
            eid = r.get("evidence_id") or r["report_id"]
            assert seen.setdefault(eid, sid) == sid, f"{eid} appears in two scenarios"
    with pytest.raises(KeyError):
        Toolbox("../service_registry")


# ---------- Correlation ----------
def test_duplicates_grouped_and_originals_kept(triage, db):
    row = triage("duplicate_alerts", FakeProvider(draft={"related_reports": [{"report_id": "RPT-203", "relationship": "confirmed_duplicate", "reason": "same symptoms"}]}))
    groups = {g["report_id"]: g for g in row["assessment"]["related_groups"]}
    assert groups["RPT-202"]["relationship"] == "confirmed_duplicate" and groups["RPT-204"]["relationship"] == "suspected_duplicate"
    assert groups["RPT-203"]["relationship"] == "suspected_duplicate" and groups["RPT-203"]["basis"] == "ai_suggested"  # only rules can confirm
    assert "RPT-205" not in groups
    kept = {r["evidence_id"] for r in db.rows("SELECT evidence_id FROM evidence")}
    assert {f"RPT-20{i}" for i in range(1, 6)} <= kept


def test_new_risk_is_never_dismissed_as_duplicate(triage):
    row = triage("duplicate_alerts", FakeProvider(), description="Payment timeout, and I can see another customer's booking")
    assert all(g["relationship"] == "related" for g in row["assessment"]["related_groups"])
    assert "possible_security_privacy" in row["assessment"]["safety_flags"]


@pytest.mark.parametrize("rid", ["RPT-002", "HEALTH-PAY-PAYMENT", "RUN-SECURITY"])
def test_report_cannot_reuse_an_existing_evidence_id(triage, db, rid):
    row = triage("payment_regression", FakeProvider(), report_id=rid)
    assert row["assessment"]["reported_claims"][0]["evidence_ids"] == ["RPT-SUBMITTED"]
    assert db.row("SELECT body FROM evidence WHERE evidence_id='RPT-SUBMITTED'")["body"]["source_type"] == "incoming_report"


# ---------- Provider failure ----------
@pytest.mark.parametrize("bad", [{"fail": "timeout"}, {"fail": "rate_limit"}, {"fail": "model_unavailable"}, {"raw": "not json"}, {"raw": "{}"}])
def test_fallback_provider_takes_over(triage, bad):
    a = triage("payment_regression", FakeProvider(**bad), FakeProvider(**REGRESSION))["assessment"]
    assert a["degraded"] is False and a["causes"][0]["cause"] == "deployment_regression"


def test_waits_once_when_the_rate_limit_reset_is_known(monkeypatch):
    class Limited(FakeProvider):
        def complete(self, *args):
            if len(self.prompts) < self.limit:
                self.prompts.append(args)
                raise LLMError("rate_limit", retry_after=0.01)
            return super().complete(*args)
    ok, never, long = Limited(), Limited(), Limited()
    ok.limit, never.limit, long.limit = 1, 99, 99
    ask = lambda p: LLMClient([p], retry_wait=0).generate(InitialClassification, "s", "u", lambda *a: None)
    assert ask(ok).urgency == "low"
    with pytest.raises(LLMError):
        ask(never)
    assert len(never.prompts) == 2  # one wait, then give up
    monkeypatch.setattr("app.llm.MAX_RATE_LIMIT_WAIT_SECONDS", 0.001)
    with pytest.raises(LLMError):
        ask(long)
    assert len(long.prompts) == 1  # too long to wait


def test_all_providers_down_gives_safe_partial_assessment(triage):
    row = triage("security_incident", FakeProvider(fail="timeout"), FakeProvider(fail="rate_limit"))
    a = row["assessment"]
    assert row["status"] == "completed" and a["degraded"] and a["safety_flags"] == ["possible_security_privacy"] and a["urgency"] == "high"
    assert a["contacts"][0]["on_call"] == "security-oncall" and any("AI analysis was unavailable" in x for x in a["limitations"])


def test_retries_are_bounded():
    p, events = FakeProvider(raw="nope"), []
    with pytest.raises(LLMError):
        LLMClient([p], retry_wait=0).generate(InitialClassification, "s", "u", lambda *a: events.append(a))
    assert len(p.prompts) == len(events) == 2


def test_no_api_key_in_trace_or_prompts(triage, db, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-key-value")
    p = FakeProvider()
    triage("payment_regression", p)
    assert "super-secret-key-value" not in json.dumps(db.rows("SELECT * FROM trace")) + str(p.prompts)


def test_schema_is_strict_everywhere():
    def walk(n):
        if isinstance(n, dict):
            if n.get("type") == "object" and "properties" in n:
                assert n["additionalProperties"] is False and set(n["required"]) == set(n["properties"])
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(strict_schema(Draft))
