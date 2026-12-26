"""HTTP API and the one-page UI."""
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from . import config
from .actions import ActionError, ActionService
from .database import Database
from .llm import LLMClient
from .schemas import ActionRecord, ApproveRequest, AssessmentRecord, AssessmentRequest, Evidence, ProposeRequest, Ticket
from .service import AssessmentService
from .tools import load_scenario, scenario_ids

logging.basicConfig(level=logging.INFO, format="%(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


def create_app(db: Database | None = None, llm: LLMClient | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = db or Database()
        app.state.assessments = AssessmentService(app.state.db, llm or LLMClient())
        app.state.actions = ActionService(app.state.db)
        yield

    app = FastAPI(title="Incident Triage Assistant", description="All data and actions are mock. The assistant advises; people decide.", lifespan=lifespan)

    @app.exception_handler(ActionError)
    def action_error(_: Request, e: ActionError):
        return JSONResponse({"detail": str(e)}, status_code=e.status_code)

    def record(aid: str) -> dict:
        row = app.state.assessments.get(aid)
        if row is None:
            raise HTTPException(404, "Assessment not found")
        return row

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(config.ROOT / "app" / "static" / "index.html")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "llm_providers": [f"{p.name}:{p.model}" for p in app.state.assessments.llm.providers]}

    @app.get("/api/scenarios")
    def scenarios() -> list[dict[str, Any]]:
        return [{k: load_scenario(i)[k] for k in ("scenario_id", "title", "description", "demo_report")} for i in scenario_ids()]

    @app.get("/api/scenarios/{scenario_id}")
    def scenario(scenario_id: str) -> dict[str, Any]:
        try:
            return load_scenario(scenario_id)
        except KeyError:
            raise HTTPException(404, "Scenario not found") from None

    @app.post("/api/assessments", status_code=202, response_model=AssessmentRecord)
    def start(body: AssessmentRequest, background: BackgroundTasks, x_correlation_id: str = Header("", max_length=80)):
        """Starts the investigation and returns at once. Poll GET /api/assessments/{id}; early warnings appear there first."""
        try:
            aid = app.state.assessments.create(body.scenario_id, body.report)
        except KeyError:
            raise HTTPException(404, "Scenario not found") from None
        background.add_task(app.state.assessments.run, aid, body.scenario_id, body.report, x_correlation_id)
        return record(aid)

    @app.get("/api/assessments/{aid}", response_model=AssessmentRecord)
    def get_assessment(aid: str):
        return record(aid)

    @app.get("/api/assessments/{aid}/evidence", response_model=list[Evidence])
    def evidence(aid: str):
        record(aid)
        return [r["body"] for r in app.state.db.rows("SELECT body FROM evidence WHERE assessment_id=?", (aid,))]

    @app.get("/api/assessments/{aid}/trace")
    def trace(aid: str) -> list[dict[str, Any]]:
        record(aid)
        return app.state.db.rows("SELECT * FROM trace WHERE assessment_id=? ORDER BY seq", (aid,))

    @app.post("/api/assessments/{aid}/tickets", response_model=Ticket)
    def ticket(aid: str):
        return app.state.actions.create_ticket(aid)

    @app.post("/api/assessments/{aid}/actions/propose", response_model=ActionRecord)
    def propose(aid: str, body: ProposeRequest):
        return app.state.actions.propose(aid, body.action_type)

    @app.post("/api/actions/{action_id}/approve", response_model=ActionRecord)
    def approve(action_id: str, body: ApproveRequest):
        return app.state.actions.approve(action_id, body.approved_by, body.params_hash)

    @app.post("/api/actions/{action_id}/execute", response_model=ActionRecord)
    def execute(action_id: str):
        return app.state.actions.execute(action_id)

    return app


app = create_app()
