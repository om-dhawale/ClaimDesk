from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    local_data_dir: Path = Path(".local_data")

    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    gemini_live_model: str = "gemini-live-1"
    gemini_tts_model: str = "gemini-2.5-flash-preview-tts"
    gemini_tts_voice: str = "Kore"

    max_file_size_mb: int = 8
    max_total_upload_mb: int = 24
    rx_bill_max_days: int = 7
    bill_math_tolerance: Decimal = Decimal("1.00")

    session_secret: str = "change-this-session-secret"
    reviewer_username: str = "reviewer"
    reviewer_password: str = "reviewer123"

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def max_total_upload_bytes(self) -> int:
        return self.max_total_upload_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
