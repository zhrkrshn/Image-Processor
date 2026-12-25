from functools import lru_cache
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: Literal["development", "test", "production"] = "development"
    database_url: str = "postgresql+asyncpg://imgproc:imgproc@localhost:5432/imgproc"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "change-me"
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    access_token_expire_minutes: int = 60
    storage_backend: Literal["local"] = "local"
    local_storage_path: str = "./storage"
    max_upload_bytes: int = 10 * 1024 * 1024  # 10 MiB
    max_image_pixels: int = 40_000_000  # ~40 megapixels; guards against decompression bombs
    # A job stuck in "running" this long (worker died mid-task) may be picked up again.
    job_stale_after_seconds: int = 600
    job_time_limit_seconds: int = 300

    @property
    def sync_database_url(self) -> str:
        """The worker uses synchronous SQLAlchemy with psycopg."""
        return self.database_url.replace("+asyncpg", "+psycopg")

    @model_validator(mode="after")
    def _require_real_secret_in_production(self) -> "Settings":
        if self.app_env == "production" and (
            self.jwt_secret == "change-me" or len(self.jwt_secret) < 32
        ):
            raise ValueError("JWT_SECRET must be set to a random value of 32+ characters")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
