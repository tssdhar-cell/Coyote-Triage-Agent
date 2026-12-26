"""Settings, read from environment variables or .env."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
DB_PATH = Path(os.getenv("TRIAGE_DB", ROOT / "triage.db"))

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini")
FALLBACK_LLM_PROVIDER = os.getenv("FALLBACK_LLM_PROVIDER", "groq")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "30"))

MAX_INVESTIGATION_TOOL_CALLS = int(os.getenv("MAX_INVESTIGATION_TOOL_CALLS", "8"))
MAX_INVESTIGATION_ROUNDS = 4
INVESTIGATION_DEADLINE_SECONDS = 90
APPROVAL_TTL_SECONDS = 15 * 60


def api_key(provider: str) -> str:
    """Read at call time so keys are never held in a loggable settings object."""
    return os.getenv(f"{provider.upper()}_API_KEY", "")
