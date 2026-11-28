from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration comes from environment variables or a local .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- service ---
    app_name: str = "ai-service-kit"
    app_version: str = "0.1.0"
    environment: str = "dev"          # dev | staging | prod
    max_input_chars: int = 4000       # used later for the size limit
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # --- LLM (Groq) ---
    # SecretStr hides the value in logs, repr() and error messages.
    groq_api_key: SecretStr = SecretStr("")
    groq_model: str = "openai/gpt-oss-120b"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    llm_timeout_seconds: float = 20.0
    llm_max_retries: int = 2            # extra attempts after the first call
    llm_max_output_tokens: int = 300    # cap on the AI's answer length
    llm_temperature: float = 0.0        # 0 = most repeatable, best for classification

     # --- security (Step 7) ---
    # "name:key,name2:key2". Empty + ENVIRONMENT=dev -> endpoint is open (warning at startup).
    # Empty + ENVIRONMENT=prod -> the server refuses to start.
    api_keys: SecretStr = SecretStr("")
    max_body_bytes: int = Field(32768, gt=0)            # biggest request body we will read
    rate_limit_per_minute: int = Field(20, gt=0)        # requests per client per minute
    daily_token_budget: int = Field(100_000, gt=0)      # AI tokens per client per UTC day
    request_deadline_seconds: float = Field(25.0, gt=0) # total time allowed for one ticket


@lru_cache
def get_settings() -> Settings:
    return Settings()