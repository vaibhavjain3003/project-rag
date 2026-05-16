from pydantic_settings import BaseSettings
from pydantic import Field


class Settings(BaseSettings):
    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

    # App
    app_env: str = "development"
    log_level: str = "INFO"

    # Database
    database_url: str = Field(
        ..., description="Async PostgreSQL URL (postgresql+asyncpg://...)"
    )
    database_url_sync: str = Field(
        default="",
        description="Sync PostgreSQL URL for Alembic (postgresql://...)",
    )

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Qdrant
    qdrant_host: str = "localhost"
    qdrant_port: int = 6333
    qdrant_api_key: str | None = None  # required for Qdrant Cloud, leave empty for local

    # S3 / MinIO
    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_bucket_name: str = "rag-documents"

    # OpenAI
    openai_api_key: str = Field(..., description="OpenAI API key for embeddings")

    # Anthropic (optional)
    anthropic_api_key: str = ""

    # Rate limiting defaults (overridden per-tier in token_bucket.py)
    rate_limit_requests_per_minute: int = 60
    default_max_documents: int = 10_000

    # OpenTelemetry
    otlp_endpoint: str = ""   # e.g. "http://jaeger:4317" — empty disables OTLP, uses console


settings = Settings()
