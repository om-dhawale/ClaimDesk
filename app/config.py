from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    local_data_dir: Path = Path(".local_data")
    storage_backend: str = "local"  # "local" (SQLite + disk) or "gcp" (Firestore + GCS)
    gcs_bucket_name: str = ""
    gcp_project_id: str = ""
    firestore_database: str = "(default)"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    gemini_fallback_models: str = "gemini-2.5-flash,gemini-2.5-flash-lite"
    gemini_live_model: str = "gemini-live-1"
    gemini_live_fallback_models: str = (
        "gemini-2.5-flash-native-audio-preview-12-2025,gemini-2.0-flash-live-001"
    )

    groq_api_key: str = ""
    groq_vision_model: str = "meta-llama/llama-4-scout-17b-16e-instruct"
    groq_fallback_models: str = "meta-llama/llama-4-maverick-17b-128e-instruct"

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

    @staticmethod
    def _build_chain(primary: str, fallbacks_csv: str) -> list[str]:
        seen: set[str] = set()
        chain: list[str] = []
        for raw in [primary, *fallbacks_csv.split(",")]:
            name = raw.strip()
            if name and name not in seen:
                seen.add(name)
                chain.append(name)
        return chain

    @property
    def gemini_model_chain(self) -> list[str]:
        return self._build_chain(self.gemini_model, self.gemini_fallback_models)

    @property
    def gemini_live_model_chain(self) -> list[str]:
        return self._build_chain(self.gemini_live_model, self.gemini_live_fallback_models)

    @property
    def groq_model_chain(self) -> list[str]:
        return self._build_chain(self.groq_vision_model, self.groq_fallback_models)


@lru_cache
def get_settings() -> Settings:
    return Settings()
