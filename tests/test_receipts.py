from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.config import get_settings
from backend.core.security import SESSION_COOKIE, create_session_token, hash_password
from backend.database import Base, get_db
from backend.main import app
from backend.models import MemberRole, Receipt, Trip, TripMember, User
from backend.services.ledger import create_expense_idempotent


@pytest.fixture
def receipt_ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "receipts"))
    get_settings.cache_clear()

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def override_get_db():
        with TestingSession() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestingSession() as db:
            owner = User(
                email="owner@example.com",
                full_name="Owner",
                home_currency="INR",
                password_hash=hash_password("secret123"),
            )
            outsider = User(
                email="outsider@example.com",
                full_name="Outsider",
                home_currency="INR",
                password_hash=hash_password("secret123"),
            )
            trip = Trip(
                title="Goa Trip",
                base_currency="INR",
                start_date=date(2026, 12, 20),
                end_date=date(2026, 12, 25),
                budget_amount=Decimal("15000.00"),
            )
            db.add_all([owner, outsider, trip])
            db.flush()
            db.add(TripMember(trip_id=trip.id, user_id=owner.id, role=MemberRole.OWNER))
            db.commit()

            expense, _ = create_expense_idempotent(
                db,
                trip_id=trip.id,
                payer_id=owner.id,
                title="Seafood dinner",
                category="food",
                amount_orig=Decimal("1200.00"),
                currency_orig="INR",
                fx_rate_to_base=Decimal("1.0"),
                idempotency_key="rec-test-1",
            )
            owner_token = create_session_token(owner.id)
            outsider_token = create_session_token(outsider.id)
            yield {
                "client": TestClient(app),
                "session_factory": TestingSession,
                "trip_id": trip.id,
                "expense_id": expense.id,
                "owner_token": owner_token,
                "outsider_token": outsider_token,
            }
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


def test_receipt_rejects_invalid_mime_type(receipt_ctx) -> None:
    client = receipt_ctx["client"]
    client.cookies.set(SESSION_COOKIE, receipt_ctx["owner_token"])
    resp = client.post(
        f"/trips/{receipt_ctx['trip_id']}/expenses/{receipt_ctx['expense_id']}/receipt",
        files={"file": ("notes.txt", BytesIO(b"hello"), "text/plain")},
    )
    assert resp.status_code == 400
    assert "Unsupported receipt file type" in resp.json()["detail"]


def test_receipt_rejects_oversized_file(receipt_ctx) -> None:
    client = receipt_ctx["client"]
    client.cookies.set(SESSION_COOKIE, receipt_ctx["owner_token"])
    oversized = b"x" * (5 * 1024 * 1024 + 1)
    resp = client.post(
        f"/trips/{receipt_ctx['trip_id']}/expenses/{receipt_ctx['expense_id']}/receipt",
        files={"file": ("big.png", BytesIO(oversized), "image/png")},
    )
    assert resp.status_code == 400
    assert "5 MB" in resp.json()["detail"]


def test_receipt_accepts_valid_image_and_persists(receipt_ctx) -> None:
    client = receipt_ctx["client"]
    trip_id = receipt_ctx["trip_id"]
    expense_id = receipt_ctx["expense_id"]
    jpeg_bytes = b"\xff\xd8\xff\xe0test-jpeg"

    client.cookies.set(SESSION_COOKIE, receipt_ctx["owner_token"])
    resp = client.post(
        f"/trips/{trip_id}/expenses/{expense_id}/receipt",
        files={"file": ("bill.jpg", BytesIO(jpeg_bytes), "image/jpeg")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["expense_id"] == expense_id
    assert data["url"].startswith(f"/trips/{trip_id}/receipts/")

    with receipt_ctx["session_factory"]() as db:
        saved = db.query(Receipt).filter(Receipt.expense_id == expense_id).first()
        assert saved is not None
        assert saved.original_filename == "bill.jpg"

    # Authorized member can download; outsider is denied
    dl_ok = client.get(data["url"])
    assert dl_ok.status_code == 200
    assert dl_ok.content == jpeg_bytes

    client.cookies.set(SESSION_COOKIE, receipt_ctx["outsider_token"])
    assert client.get(data["url"]).status_code == 403


def test_receipt_gallery_lists_trip_receipts_and_blocks_outsiders(receipt_ctx) -> None:
    client = receipt_ctx["client"]
    trip_id = receipt_ctx["trip_id"]
    expense_id = receipt_ctx["expense_id"]

    # Unauthenticated blocked
    client.cookies.clear()
    assert client.get(f"/trips/{trip_id}/receipts").status_code in (401, 303)

    # Outsider blocked
    client.cookies.set(SESSION_COOKIE, receipt_ctx["outsider_token"])
    assert client.get(f"/trips/{trip_id}/receipts").status_code == 403

    # Empty state for member
    client.cookies.set(SESSION_COOKIE, receipt_ctx["owner_token"])
    r_empty = client.get(f"/trips/{trip_id}/receipts")
    assert r_empty.status_code == 200
    assert "No receipts uploaded yet" in r_empty.text

    # Upload image + PDF receipt
    assert (
        client.post(
            f"/trips/{trip_id}/expenses/{expense_id}/receipt",
            files={"file": ("dinner.jpg", BytesIO(b"\xff\xd8\xff\xe0img"), "image/jpeg")},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/trips/{trip_id}/expenses/{expense_id}/receipt",
            files={"file": ("invoice.pdf", BytesIO(b"%PDF-1.4"), "application/pdf")},
        ).status_code
        == 200
    )

    # Gallery shows both with lightbox preview
    r_gal = client.get(f"/trips/{trip_id}/receipts")
    assert r_gal.status_code == 200
    assert "dinner.jpg" in r_gal.text
    assert "invoice.pdf" in r_gal.text
    assert "PDF Document" in r_gal.text
    assert "data-lightbox-src=" in r_gal.text
