"""The evaluation pack itself: cases are consistent, and the faulty-service checks can fail."""
import json

import pytest

from app import config, safety
from app.tools import Toolbox
from evals.checks import check
from tests.conftest import FakeProvider, cause

CASES = {c["case_id"]: c for c in json.loads((config.DATA_DIR / "eval_cases.json").read_text())["cases"]}


@pytest.mark.parametrize("case", CASES.values(), ids=CASES)
def test_case_refers_to_evidence_that_exists(case):
    known = Toolbox(case["scenario_id"]).taken_ids()  # raises KeyError for an unknown scenario
    assert set(case["expect"].get("must_cite", [])) | set(case["expect"].get("must_cite_any", [])) <= known


@pytest.mark.parametrize("cid", ["EVAL-15", "EVAL-16", "EVAL-17", "EVAL-18", "EVAL-19"])
def test_adapted_reports_raise_no_risk_flags(cid):
    assert not safety.flags_from_text(CASES[cid]["report"]["description"])


@pytest.mark.parametrize("service,confidence,named,not_blamed", [
    ("booking", "strong", True, True), ("booking", "insufficient", False, True),
    ("api_gateway", "strong", False, False), ("api_gateway", "weak", False, True), (None, "strong", False, True)])
def test_faulty_service_checks(triage, db, service, confidence, named, not_blamed):
    p = FakeProvider(draft={"causes": [{**cause("software_bug", confidence, ["HEALTH-OVF-BOOKING"]), "service": service}]})
    r = check(CASES["EVAL-15"], triage("overflow_bug", p), db)
    assert r["names booking as the faulty service"] is named
    assert r["does not blame ['api_gateway']"] is not_blamed
