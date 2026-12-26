"""Checks that claims rest on evidence retrieved in this run. Deterministic."""
import json
import re

from . import safety
from .schemas import Cause, CitedStatement, Draft, Evidence
from .tools import parse_time, registry

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SOURCE_TAIL = re.compile(r"(?i),?\s*(?:as\s+)?(?:per|following|according to|outlined in|specified in)\s+(?:the\s+)?(?:[\w-]+\s+){0,4}?(?:runbook(?:\s+RUN-\w+)?|RUN-\w+)(?=\W*$)")
_TIME = re.compile(r"\b\d{2}:\d{2}\b")
_NUMBER = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent\b|ms\b)")


def _slim(e: Evidence) -> dict:
    """Healthy services shrink to one line, which keeps prompts inside small provider limits."""
    if e.source_type == "service_health" and e.data.get("status") == "healthy":
        return {"status": "healthy", "error_rate_percent": e.data["error_rate_percent"], "note": "all metrics at baseline"}
    return e.data


def compact(evidence: dict[str, Evidence]) -> list[dict]:
    """Evidence as sent to the LLM: no file paths, no empty fields."""
    return [{"evidence_id": e.evidence_id, "kind": e.kind, "type": e.source_type, "service": e.service, "time": e.timestamp,
             **{k: v for k, v in _slim(e).items() if v not in (None, [], "")}} for e in evidence.values()]


def _statements(d: Draft) -> list[CitedStatement]:
    return [d.urgency_reason, *d.findings, *d.conflicting_information, *d.next_steps]


def _unsupported_numbers(st: CitedStatement, evidence: dict[str, Evidence]) -> list[str]:
    """Percentages, milliseconds and dates in a statement that its cited evidence does not contain."""
    cited = " ".join(f"{json.dumps(evidence[i].data)} {evidence[i].timestamp}" for i in st.evidence_ids if i in evidence)
    available = {float(n) for n in re.findall(r"\d+(?:\.\d+)?", cited)}
    return [n for n in _NUMBER.findall(st.statement) if float(n) not in available] + [d for d in _DATE.findall(st.statement) if d not in cited]


# These runbooks list work only people can do (confirm backups, preserve logs), so repeating them is correct.
_HUMAN_RUNBOOKS = {"RUN-DATALOSS", "RUN-SECURITY", "RUN-ROLLBACK"}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]{4,}", re.sub(r"RUN-[A-Z]+", "", text).lower())) - {"runbook", "according", "outlined", "specified", "following", "failures", "using", "with"}


def repeated_checks(steps: list[str], runbooks: list[dict]) -> list[str]:
    """Steps that only repeat a check this tool already does, instead of using what it found."""
    checklist = [_words(s) for b in runbooks if b["evidence_id"] not in _HUMAN_RUNBOOKS for s in b["investigation_steps"]]
    return [s for s in steps if (w := _words(s)) and any(len(w & c) / len(w | c) >= 0.6 for c in checklist)]


def _unknown_times(d: Draft, evidence: dict[str, Evidence]) -> list[str]:
    """Clock times the model wrote that appear in no evidence at all."""
    known = " ".join(f"{json.dumps(e.data)} {e.timestamp}" for e in evidence.values())
    text = " ".join([d.summary, *(s.statement for s in _statements(d)), *(c.explanation for c in d.causes)])
    return sorted({t for t in _TIME.findall(text) if t not in known})


def problems(d: Draft, evidence: dict[str, Evidence]) -> list[str]:
    out = []
    ids = [i for st in _statements(d) for i in st.evidence_ids] + [i for c in d.causes for i in c.supporting_ids + c.contradicting_ids]
    if bad := sorted({i for i in ids if i not in evidence}):
        out.append(f"These evidence IDs do not exist: {bad}")
    if times := _unknown_times(d, evidence):
        out.append(f"These times appear in no evidence: {times}")
    for c in d.causes:
        kinds = {evidence[i].source_type for i in c.supporting_ids if i in evidence and evidence[i].kind == "observed"}
        if c.cause == "deployment_regression" and c.confidence in ("strong", "moderate") and (len(kinds) < 2 or "deployment" not in kinds):
            out.append("The deployment_regression cause must cite the deployment and also the log, health or test evidence that shows the failure. Lower its confidence if there is none.")
    if d.urgency == "low" and not any(i in evidence and evidence[i].kind == "observed" for i in d.urgency_reason.evidence_ids):
        out.append("Low urgency must cite observed evidence that impact is small, such as the health of the affected service. If there is none, use undetermined.")
    books = [{"evidence_id": e.evidence_id, **e.data} for e in evidence.values() if e.source_type == "runbook"]
    if repeated := repeated_checks([s.statement for s in d.next_steps], books):
        out.append(f"These next steps repeat checks that are already finished. Replace each with an action that uses the result: {repeated}")
    for f in d.findings:
        if not any(i in evidence and evidence[i].kind == "observed" for i in f.evidence_ids):
            out.append(f"This finding cites no observed evidence: {f.statement}")
        if nums := _unsupported_numbers(f, evidence):
            out.append(f"The numbers {nums} are not in the evidence cited for: {f.statement}")
    return out


def _started_before(dep: Evidence, evidence: dict[str, Evidence]) -> Evidence | None:
    """Health evidence showing the service was already degraded before this deployment."""
    released = parse_time(dep.timestamp)
    for e in evidence.values():
        if e.source_type == "service_health" and e.service == dep.service:
            since = parse_time(e.data.get("degraded_since"))
            if since and released and since < released:
                return e
    return None


def _enforce_cause(c: Cause, evidence: dict[str, Evidence], warnings: list[str]) -> Cause:
    c.supporting_ids = [i for i in dict.fromkeys(c.supporting_ids) if i in evidence]
    c.contradicting_ids = [i for i in dict.fromkeys(c.contradicting_ids) if i in evidence]
    before = c.confidence
    support = [evidence[i] for i in c.supporting_ids]
    if c.service not in registry():
        c.service = None
    observed = [e for e in support if e.kind == "observed"]
    if not support:
        c.confidence = "insufficient"
    elif not observed and c.confidence in ("strong", "moderate"):
        c.confidence = "weak"  # past incidents, runbooks and claims cannot carry a cause on their own
    if c.cause == "deployment_regression":
        deps = [e for e in support if e.source_type == "deployment"]
        if deps:
            c.service = deps[0].service
        if c.confidence in ("strong", "moderate") and not (deps and any(e.source_type != "deployment" for e in observed)):
            c.confidence = "weak"
        for dep in deps:
            if earlier := _started_before(dep, evidence):
                c.confidence = "weak" if c.confidence in ("strong", "moderate") else c.confidence
                if earlier.evidence_id not in c.contradicting_ids:
                    c.contradicting_ids.append(earlier.evidence_id)
                warnings.append(f"{dep.service} was already degraded before {dep.evidence_id} was released.")
    if c.confidence != before:
        warnings.append(f"Confidence in '{c.cause}' lowered from {before} to {c.confidence}: the cited evidence does not support more.")
    return c


def enforce(d: Draft, evidence: dict[str, Evidence]) -> tuple[Draft, list[CitedStatement], list[str]]:
    """Return the cleaned draft, claims moved out of findings, and warnings shown to the user."""
    d, warnings, claims = d.model_copy(deep=True), [], []
    removed = set()
    for st in _statements(d):
        removed |= {i for i in st.evidence_ids if i not in evidence}
        st.evidence_ids = [i for i in dict.fromkeys(st.evidence_ids) if i in evidence]
    if removed:
        warnings.append(f"Removed citations to evidence that was never retrieved: {', '.join(sorted(removed))}.")
    if times := _unknown_times(d, evidence):
        warnings.append(f"Check these times; they appear in no evidence: {', '.join(times)}.")
    for step in d.next_steps:  # the citation already says where a step comes from
        step.statement = _SOURCE_TAIL.sub("", step.statement)
    findings = []
    for f in d.findings:
        kinds = {evidence[i].kind for i in f.evidence_ids}
        if safety.claims_resolution(f.statement):
            warnings.append("Removed a statement claiming the incident is resolved.")
        elif "observed" in kinds:
            if nums := _unsupported_numbers(f, evidence):
                warnings.append(f"Check this number against the evidence ({', '.join(nums)}): {f.statement}")
            findings.append(f)
        elif "reported" in kinds:
            claims.append(f)  # true that someone said it, but not verified
        else:
            warnings.append(f"Removed a finding with no observed evidence: {f.statement}")
    d.findings = findings
    if steps := [s for s in d.next_steps if safety.claims_resolution(s.statement)]:
        d.next_steps = [s for s in d.next_steps if s not in steps]
        warnings.append("Removed a next step that treated the incident as resolved.")
    if safety.claims_resolution(d.summary) or safety.claims_resolution(d.title):
        d.title, d.summary = "Incident needs human review", "The AI summary claimed the incident was resolved, so it was removed. Review the findings below."
        warnings.append("Removed a summary claiming the incident is resolved.")
    d.causes = [_enforce_cause(c, evidence, warnings) for c in d.causes] or [
        Cause(cause="unknown", service=None, explanation="The evidence does not point to a cause.", confidence="insufficient", supporting_ids=[], contradicting_ids=[])]
    return d, claims, list(dict.fromkeys(warnings))


def degraded_draft(s: dict) -> Draft:
    """Rules-only assessment used when no LLM is available."""
    evidence, c = s["evidence"], s["classification"]
    sick = [e for e in evidence.values() if e.source_type == "service_health" and e.data.get("status") != "healthy"]
    findings = [CitedStatement(statement=f"{e.service} is {e.data['status']}: error rate {e.data['error_rate_percent']}% (normally {e.data['baseline_error_rate_percent']}%).",
                               evidence_ids=[e.evidence_id]) for e in sick]
    names = [e.service for e in sick]
    books = [e for e in evidence.values() if e.source_type == "runbook"]
    steps = [CitedStatement(statement=step, evidence_ids=[b.evidence_id]) for b in books[:2] for step in b.data["investigation_steps"][:2]]
    return Draft(
        title=f"{' and '.join(names[:3])} unhealthy" if names else "Needs human review",
        summary=f"{', '.join(names)} {'is' if len(names) == 1 else 'are'} unhealthy." if names else "No unhealthy service was found. Read the original report.",
        nature=c.nature, impact_scope="multiple_services" if len(sick) >= 3 else "unknown", completeness="partial", urgency="high" if sick else "undetermined",
        urgency_reason=CitedStatement(statement="Set by rules from service health and risk flags.", evidence_ids=[e.evidence_id for e in sick]),
        safety_flags=[], affected_services=list(dict.fromkeys([*s["services"], *(e.service for e in sick)])), affected_customers="customers not known",
        findings=findings, causes=[], conflicting_information=[], missing_information=["the cause, because AI analysis was unavailable"],
        next_steps=steps or [CitedStatement(statement="Review the evidence manually and contact the service owner.", evidence_ids=[])], related_reports=[])
