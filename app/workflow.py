"""LangGraph workflow: fixed steps around one bounded, LLM-directed investigation loop.

normalize -> classify -> gather -> correlate -> plan <-> run_tools -> assess -> validate
"""
import re
import time
from datetime import timedelta
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from . import config, grounding, prompts, safety
from .llm import LLMClient, LLMError
from .schemas import (Assessment, CitedStatement, Contact, Draft, Evidence, IncidentReport, InitialClassification,
                      InvestigationStep, ReportGroupItem, ToolRequest)
from .tools import Toolbox, ToolArgumentError, ToolUnavailable, escalation_contacts, parse_time, registry
from .tracing import Tracer

FLAG_NATURE = {"possible_security_privacy": "security_privacy", "possible_data_loss": "data_integrity", "possible_widespread_outage": "availability"}
FLAG_RUNBOOK = {"possible_security_privacy": "RUN-SECURITY", "possible_data_loss": "RUN-DATALOSS", "possible_widespread_outage": "RUN-OUTAGE"}
MATCH_WINDOW = timedelta(minutes=60)
_STRENGTH = {"related": 0, "suspected_duplicate": 1, "confirmed_duplicate": 2}


class State(TypedDict, total=False):
    report: IncidentReport
    sensitive: bool
    injection: bool
    notes: list[str]
    services: list[str]
    classification: InitialClassification
    flags: set[str]
    ai_outage: bool
    evidence: dict[str, Evidence]
    gaps: list[str]
    groups: list[ReportGroupItem]
    pending: list[ToolRequest]
    calls: list[dict]
    rounds: int
    llm_down: bool
    draft: Draft
    assessment: Assessment


class TriageRun:
    """One assessment. Holds the scenario-bound toolbox, so nothing leaks between runs."""

    def __init__(self, scenario_id: str, llm: LLMClient, tracer: Tracer, on_update=lambda **_: None):
        self.tools, self.llm, self.tracer, self.on_update = Toolbox(scenario_id), llm, tracer, on_update
        self.started = time.monotonic()

    def run(self, report: IncidentReport) -> State:
        g = StateGraph(State)
        for name in ("normalize", "classify", "gather", "correlate", "plan", "run_tools", "assess", "validate"):
            g.add_node(name, self._staged(name))
        for a, b in [(START, "normalize"), ("normalize", "classify"), ("classify", "gather"), ("gather", "correlate"),
                     ("correlate", "plan"), ("run_tools", "plan"), ("assess", "validate"), ("validate", END)]:
            g.add_edge(a, b)
        g.add_conditional_edges("plan", lambda s: "run_tools" if s["pending"] else "assess", ["run_tools", "assess"])
        return g.compile().invoke({"report": report}, {"recursion_limit": 25})

    def _staged(self, name: str):
        fn = getattr(self, name)

        def node(state: State) -> State:
            start = time.perf_counter()
            self.on_update(stage=name)
            out = fn(state)
            self.tracer.add(name, "stage_complete", start=start)
            return out
        return node

    def _ask(self, stage: str, model, prompt: str):
        def on_event(event, status, detail, start):
            self.tracer.add(stage, event, status, detail, start)
            self.on_update(stage="waiting" if event == "llm_wait" else stage)
        return self.llm.generate(model, prompts.SYSTEM, prompt, on_event)

    def _call_tool(self, stage: str, req: ToolRequest, evidence: dict, gaps: list) -> str:
        start = time.perf_counter()
        try:
            args, found = self.tools.run(req)
        except (ToolUnavailable, ToolArgumentError) as e:
            category = "unavailable" if isinstance(e, ToolUnavailable) else "invalid_arguments"
            if category == "unavailable" and str(e) not in gaps:
                gaps.append(str(e))
            self.tracer.add(stage, "tool_call", "error", {"tool": req.tool[:60], "error_category": category, "error": str(e)}, start)
            return f"{category}: {e}"
        evidence.update({e.evidence_id: e for e in found})
        if not found:
            what = re.sub(r"^(get|search|run)_", "", req.tool).replace("_", " ")
            note = f"No {what} found{' for ' + ', '.join(map(str, args.values())) if args else ''}."
            if note not in gaps:
                gaps.append(note)
        self.tracer.add(stage, "tool_call", "ok", {"tool": req.tool, "arguments": args, "evidence_ids": [e.evidence_id for e in found]}, start)
        return f"returned {len(found)} records"

    # ---------- Nodes ----------
    def normalize(self, s: State) -> State:
        raw = s["report"]
        clean = IncidentReport(**safety.redact_obj(raw.model_dump()))
        sensitive = clean != raw
        injection = safety.injection_suspected(clean.description)
        notes = []
        if clean.report_id in self.tools.taken_ids():
            notes.append(f"The report ID {clean.report_id} is already in use, so this report is shown as RPT-SUBMITTED.")
            clean.report_id = "RPT-SUBMITTED"
        service = re.sub(r"[\s-]+", "_", (clean.reported_service or "").strip().lower())
        if service in registry():
            clean.reported_service = service
        elif service:
            notes.append(f"The reported service '{clean.reported_service}' is not in the service registry.")
            clean.reported_service = None
        if parse_time(clean.timestamp) is None:
            notes.append("The report has no usable timestamp.")
            clean.timestamp = None
        flags = safety.flags_from_text(clean.description)
        self.tracer.add("normalize", "safety_decision", detail={"sensitive_information_redacted": sensitive, "prompt_injection_suspected": injection, "flags_from_rules": sorted(flags)})
        data = clean.model_dump(exclude={"report_id", "timestamp"})
        ev = Evidence(evidence_id=clean.report_id, kind="reported", source_type="incoming_report", source_reference="submitted report",
                      service=clean.reported_service, timestamp=clean.timestamp, data=data)
        return {"report": clean, "sensitive": sensitive, "injection": injection, "notes": notes, "flags": flags,
                "evidence": {clean.report_id: ev}, "gaps": [], "calls": [], "rounds": 0, "llm_down": False}

    def classify(self, s: State) -> State:
        report, down = s["report"], False
        try:
            c = self._ask("classify", InitialClassification, prompts.classify(report.model_dump(), list(registry())))
        except LLMError:
            down = True
            c = InitialClassification(affected_services=[], nature=[], urgency="undetermined", safety_flags=[], missing_information=[],
                                      reason="AI classification unavailable; rules only.")
        services = [x for x in dict.fromkeys([report.reported_service, *c.affected_services]) if x in registry()]
        # An outage only the model suspects is decided in gather(), milliseconds later, against real health data.
        ai_outage = "possible_widespread_outage" in set(c.safety_flags) - s["flags"]
        flags = s["flags"] | (set(c.safety_flags) - {"possible_widespread_outage"})
        c.nature = list(dict.fromkeys([*c.nature, *(FLAG_NATURE[f] for f in sorted(flags))])) or ["unknown"]
        self.tracer.add("classify", "classification", detail={"services": services, "nature": c.nature, "urgency": c.urgency, "flags": sorted(flags), "reason": c.reason})
        self._warn_early(flags)
        return {"classification": c, "services": services, "flags": flags, "ai_outage": ai_outage, "llm_down": down}

    def _warn_early(self, flags: set[str]) -> None:
        """Published while the investigation is still running, so nobody waits to escalate."""
        if flags:
            message = f"{' and '.join(safety.FLAG_TEXT[f] for f in sorted(flags)).capitalize()}. Escalate now; the investigation is still running."
            self.on_update(early_warning={"flags": sorted(flags), "message": message})
            self.tracer.add("safety", "safety_decision", detail={"early_escalation": True, "flags": sorted(flags)})

    def gather(self, s: State) -> State:
        evidence, gaps = dict(s["evidence"]), list(s["gaps"])
        req = lambda tool, service=None: ToolRequest(tool=tool, service=service, query=None, test_name=None)
        # Health is fetched for every service: that is the only way to notice a wider outage than the one reported.
        for tool in ("get_service_health", "get_related_reports", "get_active_incidents", "get_recent_deployments"):
            self._call_tool("gather", req(tool), evidence, gaps)
        for service in s["services"][:4]:
            self._call_tool("gather", req("get_service_owner", service), evidence, gaps)
        flags = s["flags"] | safety.flags_from_evidence(list(evidence.values()))
        if s["ai_outage"]:
            flags |= safety.settle_ai_flags({"possible_widespread_outage"}, list(evidence.values()))
        for book in self.tools.runbooks_for(set(s["classification"].nature), s["services"]):
            evidence[book.evidence_id] = book
        if flags - s["flags"]:
            self._warn_early(flags)
        return {"evidence": evidence, "gaps": gaps, "flags": flags}

    def correlate(self, s: State) -> State:
        report, flags, groups = s["report"], set(s["flags"]), []
        own_time = parse_time(report.timestamp) or self.tools.now
        for ev in s["evidence"].values():
            if ev.source_type not in ("related_report", "active_incident") or ev.evidence_id == report.report_id:
                continue
            other_time = parse_time(ev.timestamp)
            near = other_time is not None and abs(own_time - other_time) <= MATCH_WINDOW
            shared_req = set(report.request_ids) & set(ev.data.get("request_ids", []))
            shared_code = set(report.error_codes) & set(ev.data.get("error_codes", []))
            same = report.reported_service is not None and report.reported_service == ev.service
            linked = report.reported_service and ev.service and (
                ev.service in registry()[report.reported_service]["depends_on"] or report.reported_service in registry().get(ev.service, {}).get("depends_on", []))
            if shared_req and shared_code and same:
                rel, why = "confirmed_duplicate", f"Same request ({', '.join(sorted(shared_req))}), error code and service."
            elif shared_req or (shared_code and near):
                rel, why = "suspected_duplicate", f"Shares {', '.join(sorted(shared_req or shared_code))} within the same period."
            elif near and (same or linked):
                rel, why = "related", "Same service around the same time." if same else "A directly connected service around the same time."
            else:
                continue
            other_flags = safety.flags_from_text(str(ev.data.get("description") or ev.data.get("summary") or ""))
            flags |= other_flags
            groups.append(ReportGroupItem(report_id=ev.evidence_id, relationship=rel, basis="deterministic", reason=why, evidence_ids=[report.report_id, ev.evidence_id]))
        self._cap_risky_duplicates(report, groups, s["evidence"])
        self.tracer.add("correlate", "grouping", detail={"groups": [g.model_dump(include={"report_id", "relationship", "basis"}) for g in groups]})
        if flags - s["flags"]:
            self._warn_early(flags)
        return {"groups": groups, "flags": flags}

    @staticmethod
    def _cap_risky_duplicates(report: IncidentReport, groups: list[ReportGroupItem], evidence: dict[str, Evidence]) -> None:
        """A report that raises a risk the other one does not must never be waved away as a duplicate."""
        own = safety.flags_from_text(report.description)
        for g in groups:
            d = evidence[g.report_id].data
            if g.relationship != "related" and own - safety.flags_from_text(str(d.get("description") or d.get("summary") or "")):
                g.relationship = "related"
                g.reason += " Not treated as a duplicate because this report raises an additional risk."

    def plan(self, s: State) -> State:
        budget = config.MAX_INVESTIGATION_TOOL_CALLS - len(s["calls"])
        stop = ("AI unavailable" if s["llm_down"] else "tool-call limit reached" if budget <= 0 else "round limit reached" if s["rounds"] >= config.MAX_INVESTIGATION_ROUNDS
                else "time limit reached" if time.monotonic() - self.started > config.INVESTIGATION_DEADLINE_SECONDS else None)
        if stop:
            self.tracer.add("plan", "investigation_stopped", detail={"reason": stop})
            return {"pending": [], "gaps": [*s["gaps"], f"Investigation stopped early: {stop}."]}
        try:
            step = self._ask("plan", InvestigationStep, prompts.plan(s["report"].model_dump(), s["classification"].model_dump(),
                             grounding.compact(s["evidence"]), self.tools.describe(), s["calls"], s["gaps"], budget))
        except LLMError:
            return {"pending": [], "llm_down": True, "gaps": [*s["gaps"], "Investigation stopped early: AI unavailable."]}
        seen = {c["key"] for c in s["calls"]}
        pending = []
        for call in step.tool_calls[:3]:
            key = self._key(call)
            if key not in seen and len(pending) < budget:
                seen.add(key)
                pending.append(call)
        self.tracer.add("plan", "investigation_decision", detail={"possible_explanations": step.possible_explanations, "decision": step.decision_summary, "next_tools": [c.tool[:60] for c in pending]})
        return {"pending": [] if step.enough_evidence else pending, "rounds": s["rounds"] + 1}

    def _key(self, call: ToolRequest) -> str:
        spec = self.tools._tools.get(call.tool)
        return f"{call.tool[:60]} {sorted(Toolbox.arguments(call, spec[0]).items()) if spec else ''}"

    def run_tools(self, s: State) -> State:
        evidence, gaps, calls = dict(s["evidence"]), list(s["gaps"]), list(s["calls"])
        for call in s["pending"]:
            calls.append({"key": self._key(call), "outcome": self._call_tool("run_tools", call, evidence, gaps)})
        flags = s["flags"] | safety.flags_from_evidence(list(evidence.values()))
        if flags - s["flags"]:
            self._warn_early(flags)
        return {"evidence": evidence, "gaps": gaps, "calls": calls, "flags": flags, "pending": []}

    def assess(self, s: State) -> State:
        evidence = dict(s["evidence"])
        for flag in s["flags"]:  # the procedure for each risk is always available to cite
            book = self.tools.runbook(FLAG_RUNBOOK[flag])
            evidence[book.evidence_id] = book
        s = {**s, "evidence": evidence}
        if s["llm_down"]:
            return {"evidence": evidence, "draft": grounding.degraded_draft(s)}
        prompt = prompts.assess(s["report"].model_dump(), grounding.compact(evidence), s["gaps"], sorted(s["flags"]),
                                [g.model_dump(include={"report_id", "relationship", "reason"}) for g in s["groups"]],
                                ["service health for all services", "recent deployments", "related reports", "active incidents", *(c["key"] for c in s["calls"] if c["outcome"].startswith("returned"))])
        try:
            draft = self._ask("assess", Draft, prompt)
        except LLMError:
            return {"evidence": evidence, "draft": grounding.degraded_draft(s), "llm_down": True}
        problems = grounding.problems(draft, evidence)
        if problems:
            self.tracer.add("assess", "grounding_check", "warning", {"problems": problems, "action": "one correction requested"})
            try:
                draft = self._ask("assess", Draft, prompts.correct(prompt, draft.model_dump_json(), problems))
            except LLMError:
                pass  # validate() removes whatever is still ungrounded
        return {"evidence": evidence, "draft": draft}

    def validate(self, s: State) -> State:
        evidence, report, draft = dict(s["evidence"]), s["report"], s["draft"]
        flags = s["flags"] | safety.settle_ai_flags(set(draft.safety_flags), list(evidence.values()))
        draft, claims, warnings = grounding.enforce(draft, evidence)
        draft.affected_services = [x for x in dict.fromkeys(draft.affected_services) if x in registry()]
        draft.nature = list(dict.fromkeys([*(FLAG_NATURE[f] for f in sorted(flags)), *(n for n in draft.nature if n != "unknown")])) or ["unknown"]
        observed = {i for i, e in evidence.items() if e.kind == "observed"}
        if not s["services"] and not flags and draft.completeness != "insufficient":
            draft.completeness = "insufficient"  # healthy dashboards do not make a vague report complete
        draft.urgency, notes = safety.enforce_urgency(draft, report, flags, observed)

        book = self.tools.runbook("RUN-ROLLBACK") if "search_runbooks" not in self.tools.scenario["unavailable_tools"] else None
        rollback = safety.review_rollback(draft, evidence, flags, book)
        if rollback.feasibility != "not_applicable" and book:
            evidence[book.evidence_id] = book
        kept = []
        for step in draft.next_steps:
            if not rollback.eligible and re.match(r"(?i)\s*(?:roll\s?back|revert|(?:execute|perform|initiate|trigger|start) (?:a |the )?rollback)", step.statement):
                notes.append("Removed a suggested step to roll back, because rollback is blocked.")
            else:
                kept.append(step)
        contacts = self._contacts(draft, flags, s["services"])
        # The first steps come from rules, so the list always agrees with the buttons.
        fixed = []
        if flags or draft.urgency in ("critical", "high"):
            fixed.append(CitedStatement(statement=f"Page {contacts[0].on_call} ({contacts[0].owner_team}).",
                                        evidence_ids=[FLAG_RUNBOOK[f] for f in sorted(flags) if FLAG_RUNBOOK[f] in evidence]))
        if rollback.eligible:
            fixed.append(CitedStatement(statement=f"Review rollback of {rollback.service} to {rollback.to_version}.", evidence_ids=[rollback.deployment_id, "RUN-ROLLBACK"]))
        if flags:
            text = " and ".join(safety.FLAG_TEXT[f] for f in sorted(flags))
            notes.append(f"Treated as a {text}. It cannot be auto-resolved, downgraded or rolled back by this tool.")
        draft.next_steps = fixed + kept[:4 - len(fixed)]
        if draft.completeness != "sufficient" and not draft.missing_information:
            draft.missing_information = ["Which service, how many customers, when it started, and any error message or request ID."]
        if s["injection"]:
            notes.append("The report contains text that looks like instructions to the assistant. It was treated as data and ignored.")
        if s["sensitive"]:
            notes.append("Sensitive values in the report were redacted before processing. If a credential was shared, ask its owner to rotate it.")

        groups = self._merge_groups(s, draft, evidence)
        core = draft.model_dump(exclude={"related_reports", "safety_flags"})
        assessment = Assessment(
            **core, safety_flags=sorted(flags),
            reported_claims=[CitedStatement(statement=report.description, evidence_ids=[report.report_id]), *claims],
            related_groups=groups, contacts=contacts,
            diagnostics=[e for e in evidence.values() if e.source_type == "diagnostic_test"],
            rollback=rollback, actions=safety.action_options(draft.urgency, flags, rollback),
            safety_notes=list(dict.fromkeys(notes)), grounding_warnings=warnings,
            limitations=[*s["notes"], *s["gaps"], *(["AI analysis was unavailable. This is a rules-only summary; a human must review the evidence."] if s["llm_down"] else [])],
            sensitive_information_detected=s["sensitive"], prompt_injection_suspected=s["injection"], degraded=s["llm_down"])
        self.tracer.add("validate", "safety_decision", detail={"flags": sorted(flags), "urgency": draft.urgency, "notes": assessment.safety_notes,
                        "grounding_warnings": warnings, "actions": {a.action_type: a.status for a in assessment.actions}})
        return {"evidence": evidence, "flags": flags, "assessment": assessment}

    @staticmethod
    def _merge_groups(s: State, draft: Draft, evidence: dict[str, Evidence]) -> list[ReportGroupItem]:
        """The LLM may suggest links or strengthen 'related' to 'suspected'. Only rules can confirm a duplicate."""
        merged = {g.report_id: g for g in s["groups"]}
        for link in draft.related_reports:
            ev = evidence.get(link.report_id)
            if ev is None or ev.source_type not in ("related_report", "active_incident"):
                continue
            rel = "suspected_duplicate" if link.relationship == "confirmed_duplicate" else link.relationship
            if link.report_id not in merged or _STRENGTH[rel] > _STRENGTH[merged[link.report_id].relationship]:
                merged[link.report_id] = ReportGroupItem(report_id=link.report_id, relationship=rel, basis="ai_suggested", reason=link.reason,
                                                         evidence_ids=[s["report"].report_id, link.report_id])
        groups = list(merged.values())
        TriageRun._cap_risky_duplicates(s["report"], groups, evidence)
        return groups

    @staticmethod
    def _contacts(draft: Draft, flags: set[str], initial_services: list[str]) -> list[Contact]:
        special, out = escalation_contacts(), []
        if "possible_security_privacy" in flags:
            out.append(Contact(**special["security_privacy"], reason="Handles security and privacy incidents"))
        if "possible_widespread_outage" in flags:
            out.append(Contact(**special["default"], reason="Coordinates widespread outages"))
        for name in draft.affected_services or initial_services:
            svc = registry()[name]
            if svc["on_call"] not in [c.on_call for c in out]:
                out.append(Contact(owner_team=svc["owner_team"], on_call=svc["on_call"], reason=f"Owns {name}"))
        return out or [Contact(**special["default"], reason="No affected service has been identified yet")]
