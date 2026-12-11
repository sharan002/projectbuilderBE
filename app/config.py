from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

# When running locally (outside Docker), load .env into os.environ so the Anthropic SDK
# sees ANTHROPIC_API_KEY. Checks the current folder, then the project root (one level
# above backend/). Variables already set (e.g. by docker compose) are never overridden.
load_dotenv(Path.cwd() / ".env")
load_dotenv(Path(__file__).resolve().parents[2] / ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # MongoDB
    mongo_url: str = "mongodb://localhost:27017"
    mongo_db: str = "ai_project_builder"

    # Claude. Credentials come from ANTHROPIC_API_KEY (read by the SDK itself).
    claude_model: str = "claude-opus-5-5"
    # low | medium | high | xhigh | max. "high" is a good balance for multi-file code generation.
    claude_effort: str = "high"
    claude_max_tokens: int = 64000
    # Server-side refusal fallback (beta). Set to false if your account/platform rejects it.
    claude_use_fallbacks: bool = True

    # Agent loop limits
    max_agent_turns: int = 90
    max_finish_nudges: int = 4

    # Optional: let the agent run `docker compose build` on the generated project before finishing.
    # Requires the Docker socket to be mounted into the backend container (see docker-compose.buildcheck.yml).
    enable_docker_build_check: bool = False
    docker_build_timeout_seconds: int = 900

    cors_origins: str = "*"


@lru_cache
def get_settings() -> Settings:
    return Settings()
