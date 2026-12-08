"""Runtime settings for the OpenStudio agent module (all overridable with environment variables)."""

import os
import shutil
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


MODULE_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = Path(os.getenv("OSM_RUNTIME_DIR", MODULE_ROOT / "runtime"))
PROJECTS_DIR = Path(os.getenv("OSM_PROJECTS_DIR", RUNTIME_DIR / "projects"))
WEATHER_DIR = Path(os.getenv("OSM_WEATHER_DIR", RUNTIME_DIR / "weather"))

# EnergyPlus executable used for simulations (the pip "openstudio" wheel does not ship EnergyPlus).
ENERGYPLUS_EXE = os.getenv("OSM_ENERGYPLUS_EXE") or shutil.which("energyplus") or ""
SIMULATION_TIMEOUT_S = int(os.getenv("OSM_SIMULATION_TIMEOUT_S", "900"))

# Weather: EPW/DDY files are looked up on climate.onebuilding.org from the H2K region + location.
WEATHER_BASE_URL = os.getenv(
    "OSM_WEATHER_BASE_URL",
    "https://climate.onebuilding.org/WMO_Region_4_North_and_Central_America/CAN_Canada",
)
WEATHER_AUTO_DOWNLOAD = _bool("OSM_WEATHER_AUTO_DOWNLOAD", True)

# Bedrock models per agent role. Override with the model / inference-profile IDs enabled in your account.
BEDROCK_REGION = os.getenv("OSM_BEDROCK_REGION", os.getenv("BEDROCK_REGION", "ca-central-1"))
MODEL_ROUTER = os.getenv("OSM_MODEL_ROUTER", "global.anthropic.claude-haiku-4-5-20251001-v1:0")
MODEL_FAST = os.getenv("OSM_MODEL_FAST", MODEL_ROUTER)
MODEL_MAIN = os.getenv("OSM_MODEL_MAIN", "global.anthropic.claude-sonnet-4-5-20250929-v1:0")
MODEL_COMPLEX = os.getenv("OSM_MODEL_COMPLEX", "global.anthropic.claude-opus-4-5-20251101-v1:0")
ROUTER_MODE = os.getenv("OSM_ROUTER_MODE", "llm")  # "llm" (fast-model triage) or "heuristic" (keywords, no tokens)
PROMPT_CACHE = _bool("OSM_PROMPT_CACHE", True)
AGENT_MAX_STEPS = int(os.getenv("OSM_AGENT_MAX_STEPS", "14"))
AGENT_MAX_TOKENS = int(os.getenv("OSM_AGENT_MAX_TOKENS", "2048"))
# Unset by default: newer Claude models (Sonnet/Opus 5.x) reject `temperature`.
AGENT_TEMPERATURE = float(os.environ["OSM_AGENT_TEMPERATURE"]) if os.getenv("OSM_AGENT_TEMPERATURE") else None
AGENT_HISTORY_TURNS = int(os.getenv("OSM_AGENT_HISTORY_TURNS", "6"))
TOOL_RESULT_MAX_CHARS = int(os.getenv("OSM_TOOL_RESULT_MAX_CHARS", "6000"))
# H2K upload: an LLM (MODEL_COMPLEX) infers the real plan shape / roofs / garage; off = equivalent rectangle.
GEOMETRY_AGENT = _bool("OSM_GEOMETRY_AGENT", True)
GEOMETRY_AGENT_MAX_TURNS = int(os.getenv("OSM_GEOMETRY_AGENT_MAX_TURNS", "8"))
BUILD_STALE_S = int(os.getenv("OSM_BUILD_STALE_S", "1200"))  # a "building" project older than this is failed
# Optional: let the agent talk to a remote MCP server instead of the in-process one.
MCP_SERVER_URL = os.getenv("OSM_MCP_SERVER_URL", "")

# Tools that are powerful/unsafe in a shared deployment.
ALLOW_PYTHON_TOOL = _bool("OSM_ALLOW_PYTHON_TOOL", False)
ALLOW_PATH_TOOLS = _bool("OSM_ALLOW_PATH_TOOLS", False)  # create_project_from_path (local stdio use only)
ENABLE_MCP_HTTP = _bool("OSM_ENABLE_MCP_HTTP", True)

# Cognito (same pool as the rest of the platform). Leave the pool ID empty to disable auth for local dev.
COGNITO_REGION = os.getenv("COGNITO_REGION", "ca-central-1")
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
COGNITO_APP_CLIENT_ID = os.getenv("COGNITO_APP_CLIENT_ID", "")
# Optional allow-list (comma-separated). Empty = every user of the pool may use the module.
ALLOWED_GROUPS = {g.strip() for g in os.getenv("OSM_ALLOWED_GROUPS", "").split(",") if g.strip()}
ALLOWED_EMAILS = {e.strip().lower() for e in os.getenv("OSM_ALLOWED_EMAILS", "").split(",") if e.strip()}

MAX_UPLOAD_MB = int(os.getenv("OSM_MAX_UPLOAD_MB", "20"))
SSE_HEARTBEAT_S = float(os.getenv("OSM_SSE_HEARTBEAT_S", "10"))
CORS_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "OSM_CORS_ORIGINS", "https://main.d2hvpyy9rpvb37.amplifyapp.com,http://localhost:8080"
    ).split(",")
    if o.strip()
]
