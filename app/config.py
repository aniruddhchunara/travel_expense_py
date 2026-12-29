from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict

_WEAK_SECRET_KEYS = {"", "change-me-in-production", "dev-secret", "secret", "changeme"}


class Settings(BaseSettings):
    app_name: str = "TravelExpense"
    app_env: str = "dev"
    database_url: str = "sqlite:///./travel_ledger.db"
    default_base_currency: str = "INR"
    fx_api_timeout_seconds: float = 5.0
    secret_key: str = "change-me-in-production"
    upload_dir: str = "./uploads"
    supabase_url: str | None = None
    supabase_service_key: str | None = None
    supabase_storage_bucket: str = "travelexpense-uploads"
    public_base_url: str | None = None
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-2.5-flash"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_use_tls: bool = True

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def supabase_storage_enabled(self) -> bool:
        return bool((self.supabase_url or "").strip() and (self.supabase_service_key or "").strip())

    @property
    def ocr_enabled(self) -> bool:
        return bool((self.gemini_api_key or "").strip())

    @property
    def smtp_enabled(self) -> bool:
        return bool((self.smtp_host or "").strip())

    @property
    def normalized_database_url(self) -> str:
        if self.database_url.startswith("postgres://"):
            return self.database_url.replace("postgres://", "postgresql://", 1)
        return self.database_url


def validate_production_settings(settings: Settings) -> None:
    """Refuse to start in production with a default or short SECRET_KEY."""
    if settings.app_env.strip().lower() not in ("prod", "production"):
        return
    key = (settings.secret_key or "").strip()
    if key.lower() in _WEAK_SECRET_KEYS or len(key) < 32:
        raise RuntimeError(
            "Weak or default SECRET_KEY in production. "
            "Set a random SECRET_KEY with at least 32 characters in your environment."
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()