import pytest
from fastapi.testclient import TestClient

from backend.config import Settings, validate_production_settings
from backend.main import app

client = TestClient(app)


def test_health_endpoint() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_production_secret_key_validation_and_db_url_normalization() -> None:
    # Dev allows default secret
    validate_production_settings(Settings(app_env="dev", secret_key="change-me-in-production"))

    # Prod rejects default or short secret
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        validate_production_settings(Settings(app_env="production", secret_key="change-me-in-production"))
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        validate_production_settings(Settings(app_env="prod", secret_key="too-short"))

    # Prod accepts strong 32+ char secret
    validate_production_settings(Settings(app_env="production", secret_key="x" * 40))

    # Normalizes legacy postgres:// URL scheme
    pg = Settings(database_url="postgres://user:pass@host:5432/db")
    assert pg.normalized_database_url == "postgresql://user:pass@host:5432/db"
    sq = Settings(database_url="sqlite:///./travel_ledger.db")
    assert sq.normalized_database_url == "sqlite:///./travel_ledger.db"