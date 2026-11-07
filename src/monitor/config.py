"""Настройки из .env через pydantic-settings."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "sqlite:///data/monitor.db"

    tg_api_id: int | None = None
    tg_api_hash: str | None = None
    tg_session_path: Path = Path("data/telegram")

    history_days: int = 30
    sources_file: Path = Path("sources.yaml")
    owner_tg_id: int | None = None

    data_dir: Path = Path("data")

    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None

    @property
    def blobs_dir(self) -> Path:
        return self.data_dir / "blobs"


@lru_cache
def get_settings() -> Settings:
    return Settings()
