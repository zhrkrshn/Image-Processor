from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: Literal["development", "test", "production"] = "development"
    database_url: str = "postgresql+asyncpg://imgproc:imgproc@localhost:5432/imgproc"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "change-me"
    storage_backend: Literal["local"] = "local"
    local_storage_path: str = "./storage"


@lru_cache
def get_settings() -> Settings:
    return Settings()
