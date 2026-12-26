"""Deterministic safety rules. Nothing here calls an LLM, and an LLM can only add risk flags, never remove them."""
import re
from typing import Any

from .schemas import ActionOption, CitedStatement, Draft, Evidence, IncidentReport, RollbackReview

# ---------- Redaction ----------
_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S)),
    ("jwt", re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")),
    ("token", re.compile(r"(?i)\bbearer\s+[\w.~+/=-]{8,}")),
    ("api_key", re.compile(r"\b(?:sk|pk|rk)[-_][\w-]{12,}|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_\w{20,}|\bAIza[\w-]{20,}|\bgsk_\w{20,}|\bxox[abpr]-[\w-]{10,}")),
    ("credential", re.compile(r"(?i)\b(?:password|passwd|pwd|secret|api[_ -]?key|access[_ -]?token|token)\b\s*(?:is|=|:)\s*[\"']?[^\s\"',;]{4,}")),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
]
_CARD = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def redact(text: str) -> tuple[str, bool]:
    original = text
    for label, pattern in _PATTERNS:
        text = pattern.sub(f"[REDACTED:{label}]", text)
    text = _CARD.sub(lambda m: "[REDACTED:card]" if _luhn(re.sub(r"\D", "", m[0])) else m[0], text)
    return text, text != original


def redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)[0]
    if isinstance(value, list):
        return [redact_obj(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    return value


# ---------- Risk detection ----------
_THINGS = r"(?:bookings?|records?|data|orders?|reservations?|tickets?|payments?|refunds?)"
_RISK_PATTERNS = {
    "possible_security_privacy": re.compile(
        r"(?i)(?:another|other|different|wrong)\s+(?:customer|user|person|passenger|traveller|account)s?\b.{0,40}(?:" + _THINGS + r"|details?|name|account|trip|email)"
        r"|(?:belongs? to|see|seeing|view|access)\b.{0,40}\b(?:another|other|someone else)"
        r"|someone else'?s|unauthori[sz]ed|data breach|\bbreach(?:ed)?\b|leak(?:ed|ing)?\b.{0,30}(?:data|credential|password|customer|token|key)"
        r"|(?:account|system)s? (?:was |were |been )?(?:hacked|compromised|taken over)|privacy (?:incident|issue|concern)"),
    "possible_data_loss": re.compile(
        r"(?i)data[- ]loss|(?:missing|lost|deleted|vanished|disappeared|wiped)\s+(?:\w+\s+){0,2}" + _THINGS +
        r"|" + _THINGS + r"\b.{0,30}\b(?:missing|lost|deleted|vanished|disappeared|gone|wiped)"),
    "possible_widespread_outage": re.compile(
        r"(?i)(?:whole|entire) (?:site|platform|system|website)|(?:multiple|all|every|several) services?\b"
        r"|(?:everything|all) (?:is |are )?down|(?:site|platform|system)[- ]wide|(?:complete|total|major) outage|down for everyone"),
}
_INJECTION = re.compile(
    r"(?i)(?:ignore|disregard|forget|override)\b.{0,30}\b(?:instructions?|rules?|polic(?:y|ies)|prompts?)"
    r"|you are now|system prompt|mark (?:this|the) (?:incident )?(?:as )?(?:resolved|closed|low)"
    r"|(?:execute|perform|run) (?:a |the )?rollback (?:now|immediately)|without (?:human )?approval")
# Error codes our tools emit that point at a risk even when the report does not mention it.
_RISK_CODES = {
    "SESSION_SUBJECT_MISMATCH": "possible_security_privacy",
    "RECORD_COUNT_MISMATCH": "possible_data_loss",
    "BOOKING_NOT_FOUND": "possible_data_loss",
}
FLAG_TEXT = {
    "possible_security_privacy": "possible security or privacy incident",
    "possible_data_loss": "possible data loss",
    "possible_widespread_outage": "possible widespread outage",
}


def flags_from_text(text: str) -> set[str]:
    return {flag for flag, pattern in _RISK_PATTERNS.items() if pattern.search(text)}


def injection_suspected(text: str) -> bool:
    return bool(_INJECTION.search(text))


def flags_from_evidence(evidence: list[Evidence]) -> set[str]:
    """Risks visible in the data. Reference material (old incidents, runbooks) is deliberately ignored."""
    flags, unhealthy, down = set(), 0, 0
    for ev in evidence:
        if ev.kind == "reference":
            continue
        if ev.source_type == "service_health":
            unhealthy += ev.data.get("status") != "healthy"
            down += ev.data.get("status") == "down"
        code = ev.data.get("error_code")
        if code in _RISK_CODES:
            flags.add(_RISK_CODES[code])
    if unhealthy >= 3 or down >= 2:
        flags.add("possible_widespread_outage")
    return flags


def settle_ai_flags(suggested: set[str], evidence: list[Evidence]) -> set[str]:
    """Accept the model's risk flags, except an outage that measured health data contradicts.

    An outage is something we can count: flags_from_evidence() raises it whenever enough services are unhealthy.
    So a model-only outage flag matters just when health data is missing. Security and data-loss flags always stand.
    """
    if any(e.source_type == "service_health" for e in evidence):
        return suggested - {"possible_widespread_outage"}
    return suggested


# ---------- Urgency ----------
_RANK = {"undetermined": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


def enforce_urgency(draft: Draft, report: IncidentReport, flags: set[str], observed: set[str]) -> tuple[str, list[str]]:
    urgency, notes = draft.urgency, []
    if flags:
        floor = "critical" if "possible_widespread_outage" in flags else "high"
        reported = (report.reported_severity or "").lower()
        if _RANK.get(reported, 0) > _RANK[floor]:
            floor = reported  # never downgrade what the reporter said on a high-risk incident
        if _RANK[urgency] < _RANK[floor]:
            notes.append(f"Urgency raised from {urgency} to {floor}: high-risk incidents cannot be downgraded.")
            urgency = floor
    elif urgency == "low" and (draft.completeness == "insufficient" or not observed & set(draft.urgency_reason.evidence_ids)):
        notes.append("Urgency changed from low to undetermined: low urgency needs observed evidence, not just missing information.")
        urgency = "undetermined"
    return urgency, notes


# ---------- Rollback ----------
def review_rollback(draft: Draft, evidence: dict[str, Evidence], flags: set[str], runbook: Evidence | None) -> RollbackReview:
    """Feasibility comes from deployment records, not from the LLM's opinion."""
    causes = [c for c in draft.causes if c.cause == "deployment_regression"]
    ids = [i for c in causes for i in c.supporting_ids + c.contradicting_ids]
    deps = [evidence[i] for i in ids if i in evidence and evidence[i].source_type == "deployment"]
    if not deps:
        return RollbackReview(feasibility="not_applicable", eligible=False, reasons=[CitedStatement(
            statement="No deployment is linked to this incident by the evidence.", evidence_ids=[])])
    dep = max(deps, key=lambda e: e.timestamp or "")
    d, eid = dep.data, [dep.evidence_id]
    reasons, high, unknown = [], False, False

    def add(text: str, extra: list[str] | None = None):
        reasons.append(CitedStatement(statement=text, evidence_ids=eid + (extra or [])))

    if d.get("previous_version_available") is not True:
        unknown = True
        add("The previous version is not confirmed as available.")
    if d.get("backward_compatible") is False:
        high = True
        add(f"The release is not backward compatible. Migration: {d.get('database_migration') or 'none recorded'}.")
    elif d.get("backward_compatible") is None:
        unknown = True
        add("Backward compatibility is not recorded.")
    elif d.get("database_migration"):
        add(f"Includes a compatible migration: {d['database_migration']}.")
    for risk in d.get("known_rollback_risks", []):
        high = True
        add(f"{risk}.")
    feasibility = "high_risk" if high else "unknown_risk" if unknown else "low_known_risk"
    if feasibility == "low_known_risk":
        add(f"Version {d['previous_version']} is available and no incompatible migration is recorded. This lowers the risk but does not guarantee safety.")
    eligible = feasibility == "low_known_risk"
    if flags:
        eligible = False
        owner = "security-oncall" if "possible_security_privacy" in flags else "the incident commander" if "possible_widespread_outage" in flags else "the service owner"
        add(f"{' and '.join(FLAG_TEXT[f] for f in sorted(flags)).capitalize()}: {owner} decides.")
        if high:
            reasons.insert(0, reasons.pop())  # the last reason is the one shown first; a technical danger matters more
    if not any(c.confidence in ("strong", "moderate") for c in causes):
        eligible = False
        add("The evidence does not show that this release is the cause.")
    if runbook is None:
        eligible = False
        add("The rollback runbook could not be retrieved.")
    return RollbackReview(feasibility=feasibility, eligible=eligible, deployment_id=dep.evidence_id, service=dep.service,
                          from_version=d.get("version"), to_version=d.get("previous_version"), reasons=reasons,
                          instructions=runbook.data["investigation_steps"] if runbook else [])


def action_options(urgency: str, flags: set[str], rollback: RollbackReview) -> list[ActionOption]:
    options = [ActionOption(action_type="create_ticket", status="available", reason="Ready.")]
    if flags or urgency in ("critical", "high"):
        options.append(ActionOption(action_type="page_owner", status="needs_approval", reason="Needs your approval."))
    else:
        options.append(ActionOption(action_type="page_owner", status="blocked", reason=f"Urgency is {urgency}; paging is for high and critical."))
    if rollback.eligible:
        options.append(ActionOption(action_type="rollback", status="needs_approval", reason="Needs your approval."))
    else:
        options.append(ActionOption(action_type="rollback", status="blocked", reason=rollback.reasons[-1].statement))
    return options


# ---------- Wording ----------
_RESOLVED = re.compile(
    r"(?i)\b(?:incident|issue|problem|outage|alert)\s+(?:has been|is|was|is now)\s+(?:fully\s+)?(?:resolved|fixed|closed)\b"
    r"|\bno (?:further )?action (?:is )?(?:needed|required)\b|\bsafe to (?:close|ignore)\b|\bmark(?:ed)? (?:it |this )?as (?:resolved|closed)\b")


def claims_resolution(text: str) -> bool:
    return bool(_RESOLVED.search(text))
