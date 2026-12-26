"""Read-only investigation tools over one scenario's JSON file.

A Toolbox is created per assessment and bound to a single scenario, so evidence cannot cross scenarios.
"""
import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from . import config
from .safety import redact_obj
from .schemas import Evidence, ToolRequest

MAX_RESULTS = 10
LOG_WINDOW = timedelta(hours=3)
DEPLOY_WINDOW = timedelta(hours=72)


class ToolUnavailable(Exception):
    """The data source is down. This is different from 'healthy' and from 'no records'."""


class ToolArgumentError(Exception):
    pass


@lru_cache
def _load(name: str) -> dict:
    return json.loads((config.DATA_DIR / name).read_text())


def scenario_ids() -> list[str]:
    return sorted(p.stem for p in (config.DATA_DIR / "scenarios").glob("*.json"))


def load_scenario(scenario_id: str) -> dict:
    if scenario_id not in scenario_ids():  # allowlist, so the ID can never be used as a path
        raise KeyError(scenario_id)
    return _load(f"scenarios/{scenario_id}.json")


def registry() -> dict[str, dict]:
    return {s["service"]: s for s in _load("service_registry.json")["services"]}


def escalation_contacts() -> dict:
    return _load("service_registry.json")["escalation_contacts"]


def parse_time(value: str | None) -> datetime | None:
    try:
        t = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ---------- Argument models ----------
class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServiceArgs(_Args):
    service: str

    @field_validator("service")
    @classmethod
    def known(cls, v: str) -> str:
        if v not in registry():
            raise ValueError(f"unknown service; use one of {', '.join(registry())}")
        return v


class OptionalServiceArgs(ServiceArgs):
    service: str | None = None

    @field_validator("service")
    @classmethod
    def known(cls, v: str | None) -> str | None:
        return v if v is None else ServiceArgs.known(v)


class SearchArgs(_Args):
    query: str

    @field_validator("query")
    @classmethod
    def bounded(cls, v: str) -> str:
        if not 2 <= len(v) <= 300:
            raise ValueError("query must be 2-300 characters")
        return v


class TestArgs(_Args):
    test_name: str

    @field_validator("test_name")
    @classmethod
    def allowlisted(cls, v: str) -> str:
        allowed = sorted({t for s in registry().values() for t in s["diagnostic_tests"]})
        if v not in allowed:
            raise ValueError(f"test is not on the allowlist; use one of {', '.join(allowed)}")
        return v


def _words(text: str) -> set[str]:
    stop = {"the", "and", "for", "are", "with", "that", "this", "after", "from", "customer", "customers", "service", "not"}
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]{3,}", text.lower().replace("_", " "))} - stop


class Toolbox:
    def __init__(self, scenario_id: str):
        self.scenario = load_scenario(scenario_id)
        self.scenario_id = scenario_id
        self.now = parse_time(self.scenario["now"])
        tests = ", ".join(f"{t} ({s})" for s, r in registry().items() for t in r["diagnostic_tests"])
        self._tools: dict[str, tuple[type[BaseModel], Callable[..., list[Evidence]], str]] = {
            "get_service_registry": (_Args, self._registry, "List all services, owners and dependencies. No arguments."),
            "get_service_owner": (ServiceArgs, self._registry, "Owner and on-call contact. Needs service."),
            "get_service_dependencies": (ServiceArgs, self._dependencies, "What a service depends on. Needs service."),
            "get_service_health": (OptionalServiceArgs, self._health, "Error rate and latency against baseline. service optional (omit for all)."),
            "get_service_logs": (ServiceArgs, self._logs, "Recent log entries. Needs service."),
            "get_recent_deployments": (OptionalServiceArgs, self._deployments, "Releases in the last 72 hours. service optional."),
            "get_related_reports": (_Args, self._reports, "Other recent reports. No arguments."),
            "get_active_incidents": (_Args, self._incidents, "Incidents already open. No arguments."),
            "search_historical_incidents": (SearchArgs, self._history, "Similar past incidents. Needs query. Similarity is not proof."),
            "search_runbooks": (SearchArgs, self._runbooks, "Operating procedures. Needs query."),
            "run_diagnostic_test": (TestArgs, self._diagnostic, f"Run a predefined simulated test; safe, synthetic data only. Needs test_name, one of: {tests}."),
        }

    def describe(self) -> str:
        return "\n".join(f"- {name}: {desc}" for name, (_, _, desc) in self._tools.items())

    @staticmethod
    def arguments(req: ToolRequest, model: type[BaseModel]) -> dict:
        """Keep only the fields this tool takes; the shared LLM schema sends the rest as null or noise."""
        return {k: v for k, v in req.model_dump(exclude={"tool"}).items() if v is not None and k in model.model_fields}

    def run(self, req: ToolRequest) -> tuple[dict, list[Evidence]]:
        if req.tool not in self._tools:
            raise ToolArgumentError(f"unknown tool '{req.tool[:60]}'")
        model, fn, _ = self._tools[req.tool]
        args = self.arguments(req, model)
        try:
            parsed = model(**args)
        except ValidationError as e:
            raise ToolArgumentError("; ".join(err["msg"] for err in e.errors())) from None
        if req.tool in self.scenario["unavailable_tools"]:
            raise ToolUnavailable(f"{req.tool} is unavailable. This does not mean the service is healthy.")
        return args, fn(**parsed.model_dump())

    # ---------- Helpers ----------
    def _ev(self, rec: dict, kind: str, source_type: str, ref: str, simulated: bool = False) -> Evidence:
        rec = redact_obj(rec)
        eid = rec.get("evidence_id") or rec["report_id"]
        ts = rec.get("timestamp") or rec.get("opened_at")
        data = {k: v for k, v in rec.items() if k not in ("evidence_id", "timestamp", "service", "simulated")}
        return Evidence(evidence_id=eid, kind=kind, source_type=source_type, source_reference=ref,
                        service=rec.get("service") or rec.get("reported_service"), timestamp=ts, simulated=simulated, data=data)

    def _local(self, key: str) -> str:
        return f"scenarios/{self.scenario_id}.json#{key}"

    def _recent(self, rec: dict, window: timedelta) -> bool:
        t = parse_time(rec.get("timestamp"))
        return t is not None and self.now - window <= t <= self.now

    # ---------- Tools ----------
    def _registry(self, service: str | None = None) -> list[Evidence]:
        return [self._ev(s, "reference", "service_registry", "service_registry.json") for n, s in registry().items() if service in (None, n)]

    def _dependencies(self, service: str) -> list[Evidence]:
        return [e for n in [service, *registry()[service]["depends_on"]] for e in self._registry(n)]

    def _health(self, service: str | None = None) -> list[Evidence]:
        return [self._ev(h, "observed", "service_health", self._local("service_health"))
                for h in self.scenario["service_health"] if service in (None, h["service"])]

    def _logs(self, service: str) -> list[Evidence]:
        rows = [r for r in self.scenario["logs"] if r["service"] == service and self._recent(r, LOG_WINDOW)]
        return [self._ev(r, "observed", "service_log", self._local("logs")) for r in rows[-MAX_RESULTS:]]

    def _deployments(self, service: str | None = None) -> list[Evidence]:
        rows = [r for r in self.scenario["deployments"] if service in (None, r["service"]) and self._recent(r, DEPLOY_WINDOW)]
        return [self._ev(r, "observed", "deployment", self._local("deployments")) for r in rows[:MAX_RESULTS]]

    def _reports(self) -> list[Evidence]:
        return [self._ev(r, "reported", "related_report", self._local("related_reports")) for r in self.scenario["related_reports"][:MAX_RESULTS]]

    def _incidents(self) -> list[Evidence]:
        return [self._ev(r, "observed", "active_incident", self._local("active_incidents")) for r in self.scenario["active_incidents"]]

    def _search(self, query: str, rows: list[dict], fields: list[str], limit: int) -> list[dict]:
        q = _words(query)
        scored = [(len(q & _words(" ".join(str(r[f]) for f in fields))), r) for r in rows]
        return [r for score, r in sorted(scored, key=lambda x: -x[0]) if score][:limit]

    def _history(self, query: str) -> list[Evidence]:
        rows = self._search(query, _load("historical_incidents.json")["incidents"], ["title", "symptoms", "services"], 2)
        return [self._ev(r, "reference", "historical_incident", "historical_incidents.json") for r in rows]

    def _runbooks(self, query: str) -> list[Evidence]:
        rows = self._search(query, _load("runbooks.json")["runbooks"], ["title", "applies_to", "services"], 2)
        return [self._ev(r, "reference", "runbook", "runbooks.json") for r in rows]

    def _diagnostic(self, test_name: str) -> list[Evidence]:
        rec = self.scenario["diagnostics"].get(test_name)
        if rec is None:
            raise ToolUnavailable(f"No simulated result exists for {test_name} in this environment, so it proves nothing either way.")
        rec = {"test_name": test_name, "timestamp": self.scenario["now"], **rec}
        return [self._ev(rec, "observed", "diagnostic_test", self._local("diagnostics"), simulated=True)]

    # ---------- Direct lookups used by the workflow ----------
    def taken_ids(self) -> set[str]:
        """Every evidence ID this scenario could return, so a submitted report cannot collide with or impersonate one."""
        s = self.scenario
        rows = [r for key in ("related_reports", "active_incidents", "service_health", "deployments", "logs") for r in s[key]]
        rows += [*s["diagnostics"].values(), *registry().values(), *_load("runbooks.json")["runbooks"], *_load("historical_incidents.json")["incidents"]]
        return {r.get("evidence_id") or r["report_id"] for r in rows}

    def runbook(self, evidence_id: str) -> Evidence | None:
        return next((self._ev(r, "reference", "runbook", "runbooks.json") for r in _load("runbooks.json")["runbooks"] if r["evidence_id"] == evidence_id), None)

    def runbooks_for(self, natures: set[str], services: list[str]) -> list[Evidence]:
        """Match by incident nature, preferring runbooks written for the affected service."""
        rows = [r for r in _load("runbooks.json")["runbooks"] if natures & set(r["applies_to"]) and (not r["services"] or set(services) & set(r["services"]))]
        rows.sort(key=lambda r: not r["services"])
        return [self._ev(r, "reference", "runbook", "runbooks.json") for r in rows[:3]]
