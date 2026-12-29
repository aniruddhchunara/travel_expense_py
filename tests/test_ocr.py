from io import BytesIO
import json

import httpx

from backend.config import get_settings
from backend.core.security import SESSION_COOKIE, create_session_token
from backend.models import User
from backend.services.ocr import parse_receipt_text


def test_parse_receipt_text_extracts_fields() -> None:
    sample = """
    TAX INVOICE
    Blue Tokai Coffee Roasters
    Date: 21/12/2026
    Cold Brew        250.00
    Croissant        180.00
    Sub Total        430.00
    GST 5%            21.50
    Grand Total      ₹451.50
    """
    parsed = parse_receipt_text(sample)
    assert parsed["title"] == "Blue Tokai Coffee Roasters"
    assert parsed["amount"] == "451.50"
    assert parsed["currency"] == "INR"
    assert parsed["date"] == "2026-12-21"
    assert parsed["category"] == "food"


def test_parse_receipt_text_transport_and_usd() -> None:
    sample = """
    Uber Airport Ride
    2026-12-23
    Total Due: $42.75 USD
    """
    parsed = parse_receipt_text(sample)
    assert parsed["title"] == "Uber Airport Ride"
    assert parsed["amount"] == "42.75"
    assert parsed["currency"] == "USD"
    assert parsed["date"] == "2026-12-23"
    assert parsed["category"] == "transport"


def test_receipt_scan_route_guards_and_text_fallback(client, db_session, auth_headers_or_cookies, trip_and_expense, monkeypatch) -> None:
    trip_id, _ = trip_and_expense
    outsider = User(email="ocr-out@example.com", full_name="OCR Outsider", home_currency="INR")
    db_session.add(outsider)
    db_session.commit()

    # Logged out rejected
    client.cookies.clear()
    assert client.post(f"/trips/{trip_id}/receipts/scan", data={"raw_text": "Cafe\nTotal 100"}).status_code == 401

    # Outsider blocked
    client.cookies.set(SESSION_COOKIE, create_session_token(outsider.id))
    assert client.post(f"/trips/{trip_id}/receipts/scan", data={"raw_text": "Cafe\nTotal 100"}).status_code == 403

    # Authorized editor: raw_text works without API key
    client.cookies.update(auth_headers_or_cookies["cookies"])
    r_text = client.post(
        f"/trips/{trip_id}/receipts/scan",
        data={"raw_text": "Taj Hotel Stay\n22 Dec 2026\nGrand Total INR 4,200.00"},
    )
    assert r_text.status_code == 200
    body = r_text.json()
    assert body["source"] == "text"
    assert body["title"] == "Taj Hotel Stay"
    assert body["amount"] == "4200.00"
    assert body["currency"] == "INR"
    assert body["date"] == "2026-12-22"
    assert body["category"] == "stay"

    # Invalid file type rejected
    r_bad = client.post(
        f"/trips/{trip_id}/receipts/scan",
        files={"file": ("note.txt", BytesIO(b"hello"), "text/plain")},
    )
    assert r_bad.status_code == 400

    # Without GEMINI_API_KEY returns helpful 503
    monkeypatch.setenv("GEMINI_API_KEY", "")
    get_settings.cache_clear()
    try:
        r_unconf = client.post(
            f"/trips/{trip_id}/receipts/scan",
            files={"file": ("bill.jpg", BytesIO(b"\xff\xd8\xff\xe0img"), "image/jpeg")},
        )
        assert r_unconf.status_code == 503
        assert "GEMINI_API_KEY" in r_unconf.json()["detail"]
    finally:
        get_settings.cache_clear()


def test_receipt_scan_with_mocked_gemini(client, auth_headers_or_cookies, trip_and_expense, monkeypatch) -> None:
    trip_id, _ = trip_and_expense
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    get_settings.cache_clear()
    client.cookies.update(auth_headers_or_cookies["cookies"])

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            payload = {
                "title": "Beach Shack Dinner",
                "amount": "1,350.50",
                "currency": "inr",
                "date": "24/12/2026",
                "category": "food",
            }
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, params=None, json=None):
            assert params == {"key": "fake-gemini-key"}
            return _FakeResp()

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    try:
        res = client.post(
            f"/trips/{trip_id}/receipts/scan",
            files={"file": ("dinner.jpg", BytesIO(b"\xff\xd8\xff\xe0bill"), "image/jpeg")},
        )
        assert res.status_code == 200
        assert res.json() == {
            "source": "gemini",
            "title": "Beach Shack Dinner",
            "amount": "1350.50",
            "currency": "INR",
            "date": "2026-12-24",
            "category": "food",
        }
    finally:
        get_settings.cache_clear()
