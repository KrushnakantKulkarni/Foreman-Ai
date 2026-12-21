from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    environment: str = "local"
    database_url: str = "postgresql+psycopg://foreman:foreman@db:5432/foreman"
    log_level: str = "DEBUG"
    SECRET_KEY: str  # No default — must be set in .env; app will fail to start if missing

    openai_api_key: str | None = None
    llm_model: str | None = None

    langfuse_enabled: bool = False
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_host: str = "https://cloud.langfuse.com"

    audit_enabled: bool = False
    audit_data_dir: str = "~/.foreman/audit"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

settings = Settings()
