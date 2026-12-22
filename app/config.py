import json
import logging
import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# When running locally (outside Docker), load .env into os.environ so the Anthropic SDK
# sees ANTHROPIC_API_KEY. Checks the current folder, then the project root (one level
# above backend/). Variables already set (e.g. by docker compose) are never overridden.
load_dotenv(Path.cwd() / ".env")
load_dotenv(Path(__file__).resolve().parents[2] / ".env")

log = logging.getLogger("config")

EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Models that accept the server-side refusal fallback (`fallbacks: "default"`).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"}

# Approximate list prices in USD per million tokens: (input, output, cache read).
# Cache writes are billed at 1.25x input (5-minute TTL) or 2x input (1-hour TTL).
# Used only for the cost estimate shown in the UI; check current pricing on claude.com.
PRICING = {
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-fable-5-2": (8.0, 40.0, 0.20),
    "claude-fable-5-1": (10.0, 50.0, 0.25),
}
WEB_SEARCH_USD_PER_REQUEST = 0.01


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # MongoDB connection string: MONGO_URL, or MONGO_URI when MONGO_URL is not set.
    # Database: MONGO_DB, or "ai_project_builder" when MONGO_DB is unset or empty (see mongo_database()).
    mongo_url: str = Field("mongodb://localhost:27017", validation_alias=AliasChoices("mongo_url", "mongo_uri"))
    mongo_db: str = ""

    # Claude. Credentials come from ANTHROPIC_API_KEY (read by the SDK itself).
    claude_model: str = "claude-opus-5-5"
    # Extra models the counsellor may pick per run (comma-separated). The default model is always allowed.
    claude_model_choices: str = "claude-opus-5-5,claude-sonnet-5-5"
    # low | medium | high | xhigh | max. Default effort for full builds.
    claude_effort: str = "high"
    # Default effort for change requests, plans and questions (usually smaller tasks). Empty = same as builds.
    claude_edit_effort: str = "medium"
    claude_max_tokens: int = 64000
    # Server-side refusal fallback (beta). Set to false if your account/platform rejects it.
    claude_use_fallbacks: bool = True
    # Prompt-cache lifetime: "auto" (1h for builds, whose turns can run past 5 minutes; 5m otherwise), "5m" or "1h".
    claude_cache_ttl: str = "auto"

    # Server tools. When allowed, the counsellor can switch web search/fetch on per run.
    allow_web_tools: bool = True
    web_search_max_uses: int = 5
    web_fetch_max_uses: int = 3

    # Remote MCP servers Claude can call through the MCP connector, as a JSON list:
    # [{"name": "docs", "url": "https://example.com/mcp", "authorization_token": "...", "allowed_tools": ["search"]}]
    mcp_servers: str = ""

    # Agent loop limits
    max_agent_turns: int = 90
    max_finish_nudges: int = 4
    max_pause_resumes: int = 6

    # Project map sent at the start of change/plan/ask runs (characters).
    project_map_max_chars: int = 24000

    # Attachments (screenshots, PDFs, text) counsellors can add to a project or a change request.
    max_attachment_mb: int = 8
    max_attachments_per_run: int = 6

    # Optional: let the agent run `docker compose build` on the generated project before finishing.
    # Requires the Docker socket to be mounted into the backend container (see docker-compose.buildcheck.yml).
    enable_docker_build_check: bool = False
    docker_build_timeout_seconds: int = 900

    cors_origins: str = "*"

    # ---------------------------------------------------------------- student portal

    # Signs login cookies. Empty: a random secret is generated once and kept in MongoDB.
    app_secret: str = ""
    # Mark cookies Secure (set true when the app is served over HTTPS).
    cookie_secure: bool = False
    session_days: int = 14

    # Files (college templates, generated PPTs, reports, project ZIPs). S3 when USE_S3 is true,
    # otherwise the local folder STORAGE_DIR. S3 credentials come from AWS_ACCESS_KEY_ID /
    # AWS_SECRET_ACCESS_KEY (read by boto3 itself).
    use_s3: bool = False
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_prefix: str = "project-review-portal"
    storage_dir: str = str(Path(__file__).resolve().parents[1] / "storage")
    max_upload_mb: int = 50
    max_papers: int = 5

    # Model and effort used to write presentation and report content. Empty model = CLAUDE_MODEL.
    portal_model: str = ""
    portal_effort: str = "medium"

    # Reports are written by the first provider in this list that has credit left: when one runs out
    # (or fails) part-way, the next one continues. Providers: gemini, openai, claude.
    # Keys: GEMINI_API_KEY (or Gemini), OPENAI_API_KEY (or Chatgpt), ANTHROPIC_API_KEY.
    report_providers: str = "gemini,openai,claude"
    gemini_model: str = "gemini-flash-latest"
    openai_model: str = "gpt-4.1"
    # Generated reports are planned to reach at least this many pages (A4, 12 pt, 1.5 line spacing).
    report_min_pages: int = 50

    # Project assistant (chatbot in the student portal). Empty model = PORTAL_MODEL / CLAUDE_MODEL.
    assistant_model: str = ""
    assistant_effort: str = "medium"
    # Questions one team can ask per hour.
    assistant_hourly_limit: int = 60

    # Counsellors (signed in here or through the CRM) can't download team files or project ZIPs;
    # they check them with Preview. CRM admins can always download. Set true to allow counsellors.
    counsellor_downloads: bool = False

    # ---------------------------------------------------------------- CRM integration

    # Shared secret with the CRM backend (FYP_INTEGRATION_SECRET there). When set, the CRM works
    # the review flow for its users (header X-Integration-Key) and CRM admins open the builder
    # with single sign-on.
    crm_integration_secret: str = ""
    # CRM backend URL reachable from this server, e.g. http://crm-backend:4000. Used to check that a
    # student's lead is in the "Final Year Project" stage before they register or sign in.
    crm_api_url: str = ""
    # CRM address shown on the counsellor sign-in page ("Sign in through the CRM").
    crm_app_url: str = ""
    # Only students whose CRM lead is in the Final Year Project stage can register and sign in.
    crm_gate_students: bool = True
    # Username/password sign-in for counsellors: auto = off while the CRM integration is on.
    counsellor_password_login: str = "auto"

    # ---------------------------------------------------------------- derived helpers

    def crm_enabled(self) -> bool:
        return bool(self.crm_integration_secret.strip())

    def password_login_enabled(self) -> bool:
        value = self.counsellor_password_login.strip().lower()
        if value in ("true", "1", "yes", "on"):
            return True
        if value in ("false", "0", "no", "off"):
            return False
        return not self.crm_enabled()

    def student_passwords_enabled(self) -> bool:
        """Students sign in with phone + password sent by the CRM (and register only after signing in)
        while the CRM integration is on. Without the CRM: public registration and phone-only sign-in."""
        return self.crm_enabled()

    def student_gate_enabled(self) -> bool:
        return self.crm_enabled() and self.crm_gate_students and bool(self.crm_api_url.strip())

    def mongo_database(self) -> str:
        return self.mongo_db.strip() or "ai_project_builder"

    def content_model(self) -> str:
        return self.portal_model or self.claude_model

    @staticmethod
    def gemini_key() -> str:
        return _env_key("GEMINI_API_KEY", "Gemini", "GEMINI", "GOOGLE_API_KEY")

    @staticmethod
    def openai_key() -> str:
        return _env_key("Chatgpt", "CHATGPT", "OPENAI_API_KEY")

    def report_provider_order(self) -> list[str]:
        known = ("gemini", "openai", "claude")
        out = [p.strip().lower() for p in self.report_providers.split(",") if p.strip().lower() in known]
        return list(dict.fromkeys(out)) or list(known)

    def model_choices(self) -> list[str]:
        out = [self.claude_model]
        for m in self.claude_model_choices.split(","):
            m = m.strip()
            if m and m not in out:
                out.append(m)
        return out

    def default_effort(self, mode: str) -> str:
        if mode == "build":
            return self.claude_effort
        return self.claude_edit_effort or self.claude_effort

    def cache_ttl(self, mode: str) -> str:
        if self.claude_cache_ttl in ("5m", "1h"):
            return self.claude_cache_ttl
        return "1h" if mode == "build" else "5m"

    def mcp_server_list(self) -> list[dict]:
        if not self.mcp_servers.strip():
            return []
        try:
            data = json.loads(self.mcp_servers)
        except json.JSONDecodeError as e:
            log.error("MCP_SERVERS is not valid JSON (%s); MCP connectors disabled.", e)
            return []
        servers = []
        for s in data if isinstance(data, list) else []:
            if isinstance(s, dict) and s.get("name") and s.get("url"):
                servers.append(s)
        return servers


def _env_key(*names: str) -> str:
    """The first non-empty environment variable of these names (keys pasted into .env under any of them)."""
    for name in names:
        value = (os.environ.get(name) or "").strip().strip('"').strip("'")
        if value:
            return value
    return ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
