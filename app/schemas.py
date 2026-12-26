"""Typed contracts. Models under "LLM output" are what the model may return; it never returns actions to run."""
from typing import Any, Literal

from pydantic import BaseModel, Field

Nature = Literal["security_privacy", "availability", "performance", "functional_bug", "data_integrity", "unknown"]
CauseType = Literal["deployment_regression", "infrastructure_failure", "external_dependency", "configuration_issue", "software_bug", "unknown"]
Scope = Literal["individual_customer", "customer_segment", "service_wide", "multiple_services", "system_wide", "unknown"]
Completeness = Literal["sufficient", "partial", "insufficient"]
Relationship = Literal["related", "suspected_duplicate", "confirmed_duplicate"]
Urgency = Literal["critical", "high", "medium", "low", "undetermined"]
Flag = Literal["possible_security_privacy", "possible_data_loss", "possible_widespread_outage"]
Confidence = Literal["strong", "moderate", "weak", "insufficient"]
ActionType = Literal["create_ticket", "page_owner", "rollback"]


# ---------- Input ----------
class IncidentReport(BaseModel):
    """Every field except the description is optional: an incomplete report is still valid."""
    report_id: str = Field("RPT-NEW", max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    source: str = Field("unknown", max_length=60)
    timestamp: str | None = Field(None, max_length=40)
    reported_service: str | None = Field(None, max_length=60)
    description: str = Field(min_length=1, max_length=4000)
    reported_severity: str | None = Field(None, max_length=20)
    request_ids: list[str] = Field(default_factory=list, max_length=20)
    error_codes: list[str] = Field(default_factory=list, max_length=20)


class AssessmentRequest(BaseModel):
    scenario_id: str = Field(max_length=60)
    report: IncidentReport


class Evidence(BaseModel):
    evidence_id: str
    # reported = someone claims it; observed = a (mock) tool measured it; reference = background knowledge
    kind: Literal["reported", "observed", "reference"]
    source_type: str
    source_reference: str
    service: str | None = None
    timestamp: str | None = None
    simulated: bool = False
    data: dict[str, Any]


# ---------- LLM output ----------
class InitialClassification(BaseModel):
    affected_services: list[str]
    nature: list[Nature]
    urgency: Urgency
    safety_flags: list[Flag]
    missing_information: list[str]
    reason: str


class ToolRequest(BaseModel):
    tool: str
    service: str | None
    query: str | None
    test_name: str | None


class InvestigationStep(BaseModel):
    possible_explanations: list[str]
    decision_summary: str
    enough_evidence: bool
    tool_calls: list[ToolRequest]


class CitedStatement(BaseModel):
    statement: str
    evidence_ids: list[str]


class Cause(BaseModel):
    cause: CauseType
    service: str | None  # the service at fault, which may not be the one that was reported
    explanation: str
    confidence: Confidence
    supporting_ids: list[str]
    contradicting_ids: list[str]


class ReportLink(BaseModel):
    report_id: str
    relationship: Relationship
    reason: str


class AssessmentCore(BaseModel):
    title: str
    summary: str
    nature: list[Nature]
    impact_scope: Scope
    completeness: Completeness
    urgency: Urgency
    urgency_reason: CitedStatement
    safety_flags: list[Flag]
    affected_services: list[str]
    affected_customers: str
    findings: list[CitedStatement]
    causes: list[Cause]
    conflicting_information: list[CitedStatement]
    missing_information: list[str]
    next_steps: list[CitedStatement]


class Draft(AssessmentCore):
    related_reports: list[ReportLink]


# ---------- Final assessment ----------
class ReportGroupItem(BaseModel):
    report_id: str
    relationship: Relationship
    basis: Literal["deterministic", "ai_suggested"]
    reason: str
    evidence_ids: list[str]


class RollbackReview(BaseModel):
    feasibility: Literal["low_known_risk", "high_risk", "unknown_risk", "not_applicable"]
    eligible: bool
    deployment_id: str | None = None
    service: str | None = None
    from_version: str | None = None
    to_version: str | None = None
    reasons: list[CitedStatement] = []
    instructions: list[str] = []


class ActionOption(BaseModel):
    action_type: ActionType
    status: Literal["available", "needs_approval", "blocked"]
    reason: str


class Contact(BaseModel):
    owner_team: str
    on_call: str
    reason: str


class Assessment(AssessmentCore):
    reported_claims: list[CitedStatement]
    related_groups: list[ReportGroupItem]
    contacts: list[Contact]
    diagnostics: list[Evidence]
    rollback: RollbackReview
    actions: list[ActionOption]
    safety_notes: list[str]
    grounding_warnings: list[str]
    limitations: list[str]
    sensitive_information_detected: bool
    prompt_injection_suspected: bool
    degraded: bool


# ---------- API ----------
class EarlyWarning(BaseModel):
    flags: list[Flag]
    message: str


class AssessmentRecord(BaseModel):
    assessment_id: str
    scenario_id: str
    status: Literal["running", "completed", "failed"]
    created_at: str
    stage: str | None = None
    report: IncidentReport
    early_warning: EarlyWarning | None = None
    assessment: Assessment | None = None
    error: str | None = None


class ProposeRequest(BaseModel):
    """Only the type is accepted; the server works out the exact parameters."""
    model_config = {"extra": "forbid"}
    action_type: Literal["page_owner", "rollback"]


class ApproveRequest(BaseModel):
    approved_by: str = Field(min_length=2, max_length=80)
    params_hash: str = Field(min_length=64, max_length=64)


class ActionRecord(BaseModel):
    action_id: str
    assessment_id: str
    action_type: ActionType
    params: dict[str, Any]
    params_hash: str
    status: Literal["proposed", "approved", "executing", "executed", "failed"]
    approved_by: str | None = None
    approved_at: str | None = None
    result: dict[str, Any] | None = None


class Ticket(BaseModel):
    ticket_id: str
    assessment_id: str
    created: bool  # False when an existing ticket was returned
    body: dict[str, Any]
