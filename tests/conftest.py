from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.config import get_settings
from backend.core.rate_limit import reset_rate_limits
from backend.core.security import SESSION_COOKIE, create_session_token, hash_password
from backend.core.telemetry import reset_telemetry
from backend.database import Base, get_db
from backend.main import app
from backend.models import Expense, ExpenseSplit, MemberRole, SplitType, Trip, TripMember, User


@pytest.fixture(autouse=True)
def _isolate_external_env(monkeypatch):
    """Keep tests isolated from external keys and rate-limit state."""
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("SMTP_HOST", "")
    reset_rate_limits()
    reset_telemetry()
    get_settings.cache_clear()
    yield
    reset_rate_limits()
    reset_telemetry()
    get_settings.cache_clear()


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    TestingSessionLocal = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    Base.metadata.create_all(bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def client(db_session):
    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture()
def auth_headers_or_cookies(db_session):
    user = User(
        email="tester@example.com",
        full_name="Test Traveler",
        home_currency="INR",
        password_hash=hash_password("secret123"),
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    token = create_session_token(user.id)
    return {"cookies": {SESSION_COOKIE: token}}


@pytest.fixture()
def trip_and_expense(db_session, auth_headers_or_cookies):
    owner = db_session.query(User).first()
    trip = Trip(
        title="Goa Test",
        base_currency="INR",
        start_date=date(2026, 12, 20),
        end_date=date(2026, 12, 25),
        budget_amount=Decimal("15000.00"),
    )
    db_session.add(trip)
    db_session.flush()

    db_session.add(TripMember(trip_id=trip.id, user_id=owner.id, role=MemberRole.OWNER))
    expense = Expense(
        trip_id=trip.id,
        payer_id=owner.id,
        title="Dinner",
        category="food",
        amount_orig=Decimal("600.00"),
        currency_orig="INR",
        fx_rate_to_base=Decimal("1.00000000"),
        amount_base=Decimal("600.00"),
        idempotency_key="conftest-exp-1",
    )
    db_session.add(expense)
    db_session.flush()
    db_session.add(
        ExpenseSplit(
            expense_id=expense.id,
            user_id=owner.id,
            split_type=SplitType.EQUAL,
            share_amount_base=Decimal("600.00"),
        )
    )
    db_session.commit()
    db_session.refresh(expense)
    return trip.id, expense.id
