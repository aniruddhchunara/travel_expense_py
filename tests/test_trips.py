from datetime import date
from decimal import Decimal
from pathlib import Path

from app.core.security import SESSION_COOKIE, create_session_token
from app.models import Expense, ExpenseSplit, MemberRole, Receipt, Trip, TripMember, User


def test_edit_and_delete_trip_owner_only(client, db_session, auth_headers_or_cookies, trip_and_expense, tmp_path, monkeypatch) -> None:
    import app.routes.trips as trips_route

    trip_id, expense_id = trip_and_expense
    owner = db_session.query(User).first()
    editor = User(email="editor@example.com", full_name="Trip Editor", home_currency="INR")
    outsider = User(email="outsider@example.com", full_name="Trip Outsider", home_currency="INR")
    db_session.add_all([editor, outsider])
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=editor.id, role=MemberRole.EDITOR))

    # Ensure receipt file cleanup is tested safely inside tmp_path
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    receipt_file = upload_dir / "bill.jpg"
    receipt_file.write_bytes(b"fake-jpeg")
    rec = Receipt(
        expense_id=expense_id,
        storage_key="bill.jpg",
        original_filename="bill.jpg",
        content_type="image/jpeg",
    )
    db_session.add(rec)
    db_session.commit()

    class _FakeSettings:
        upload_dir = str(tmp_path / "uploads")
        public_base_url = None

    monkeypatch.setattr(trips_route, "get_settings", lambda: _FakeSettings())

    # Editor cannot edit or delete trip
    client.cookies.set(SESSION_COOKIE, create_session_token(editor.id))
    assert (
        client.post(
            f"/trips/{trip_id}/edit",
            data={
                "title": "Hijacked",
                "start_date": "2026-12-20",
                "end_date": "2026-12-25",
                "budget_amount": "1000.00",
            },
            follow_redirects=False,
        ).status_code
        == 403
    )
    assert client.post(f"/trips/{trip_id}/delete", follow_redirects=False).status_code == 403

    # Outsider cannot delete trip
    client.cookies.set(SESSION_COOKIE, create_session_token(outsider.id))
    assert client.post(f"/trips/{trip_id}/delete", follow_redirects=False).status_code == 403

    # Owner gets trip settings UI on detail page
    client.cookies.update(auth_headers_or_cookies["cookies"])
    detail_res = client.get(f"/trips/{trip_id}")
    assert detail_res.status_code == 200
    assert "Trip Settings" in detail_res.text
    assert "Delete Trip" in detail_res.text

    # Invalid date range rejected
    bad_dates = client.post(
        f"/trips/{trip_id}/edit",
        data={
            "title": "Goa Updated",
            "start_date": "2026-12-28",
            "end_date": "2026-12-20",
            "budget_amount": "18000.00",
        },
        follow_redirects=False,
    )
    assert bad_dates.status_code == 400

    # Changing currency after expenses exist is rejected
    bad_curr = client.post(
        f"/trips/{trip_id}/edit",
        data={
            "title": "Goa Updated",
            "start_date": "2026-12-20",
            "end_date": "2026-12-27",
            "budget_amount": "18000.00",
            "base_currency": "USD",
        },
        follow_redirects=False,
    )
    assert bad_curr.status_code == 400

    # Owner successfully edits trip
    ok_edit = client.post(
        f"/trips/{trip_id}/edit",
        data={
            "title": "Goa Extended",
            "start_date": "2026-12-20",
            "end_date": "2026-12-27",
            "budget_amount": "18000.00",
        },
        follow_redirects=False,
    )
    assert ok_edit.status_code == 303
    assert ok_edit.headers["location"] == f"/trips/{trip_id}?updated=1"

    db_session.expire_all()
    trip = db_session.get(Trip, trip_id)
    assert trip.title == "Goa Extended"
    assert trip.end_date == date(2026, 12, 27)
    assert trip.budget_amount == Decimal("18000.00")

    # Owner deletes trip -> cascades rows & removes receipt file from disk
    ok_del = client.post(f"/trips/{trip_id}/delete", follow_redirects=False)
    assert ok_del.status_code == 303
    assert ok_del.headers["location"] == "/trips"

    db_session.expire_all()
    assert db_session.get(Trip, trip_id) is None
    assert db_session.query(Expense).filter(Expense.trip_id == trip_id).count() == 0
    assert db_session.query(ExpenseSplit).count() == 0
    assert db_session.query(Receipt).count() == 0
    assert not Path(receipt_file).exists()


def test_signed_trip_invite_join_and_tamper_rejected(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from app.core.security import create_trip_invite_token

    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    friend = User(email="invitee@example.com", full_name="New Invitee", home_currency="INR")
    db_session.add(friend)
    db_session.commit()

    # Owner sees invite link & QR toggle in trip detail
    client.cookies.update(auth_headers_or_cookies["cookies"])
    detail = client.get(f"/trips/{trip_id}")
    assert detail.status_code == 200
    assert "invite-link-input" in detail.text
    assert "toggle-qr-btn" in detail.text

    # Tampered token & session token rejected (salt isolation)
    assert client.get("/trips/join/bad-token").status_code == 400
    session_tok = create_session_token(owner.id)
    assert client.get(f"/trips/join/{session_tok}").status_code == 400

    invite_tok = create_trip_invite_token(trip_id, "editor")

    # Logged-out visitor sees sign-in prompt preserving ?next=/trips/join/...
    client.cookies.clear()
    anon_view = client.get(f"/trips/join/{invite_tok}")
    assert anon_view.status_code == 200
    assert f"/auth/login?next=/trips/join/{invite_tok}" in anon_view.text

    # Login page echoes safe next path and rejects open redirects
    login_next = client.get(f"/auth/login?next=/trips/join/{invite_tok}")
    assert f'value="/trips/join/{invite_tok}"' in login_next.text
    evil_next = client.get("/auth/login?next=https://evil.example")
    assert "evil.example" not in evil_next.text

    # Signing in with valid next redirects straight back to invite page
    from app.core.security import hash_password
    friend.password_hash = hash_password("friendpass1")
    db_session.commit()
    login_redir = client.post(
        "/auth/login",
        data={"email": "invitee@example.com", "password": "friendpass1", "next": f"/trips/join/{invite_tok}"},
        follow_redirects=False,
    )
    assert login_redir.status_code == 303
    assert login_redir.headers["location"] == f"/trips/join/{invite_tok}"

    # Logged-in non-member previews and joins trip
    client.cookies.set(SESSION_COOKIE, create_session_token(friend.id))
    assert client.get(f"/trips/{trip_id}").status_code == 403

    preview = client.get(f"/trips/join/{invite_tok}")
    assert preview.status_code == 200
    assert "Join Trip as Editor" in preview.text

    join_res = client.post(f"/trips/join/{invite_tok}", follow_redirects=False)
    assert join_res.status_code == 303
    assert join_res.headers["location"] == f"/trips/{trip_id}"

    # Now authorized to view trip, and re-joining doesn't duplicate membership
    assert client.get(f"/trips/{trip_id}").status_code == 200
    assert client.post(f"/trips/join/{invite_tok}", follow_redirects=False).status_code == 303
    assert (
        db_session.query(TripMember)
        .filter(TripMember.trip_id == trip_id, TripMember.user_id == friend.id)
        .count()
        == 1
    )


def test_build_invite_url_uses_public_base_or_lan_ip(monkeypatch) -> None:
    from types import SimpleNamespace
    from app.config import get_settings
    import app.routes.trips as trips_route

    fake_req = SimpleNamespace(
        url=SimpleNamespace(scheme="http", hostname="127.0.0.1", port=8000),
        url_for=lambda _name, token: f"http://127.0.0.1:8000/trips/join/{token}",
    )

    # 1. Uses LAN IP instead of 127.0.0.1 when PUBLIC_BASE_URL is unset
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    get_settings.cache_clear()
    monkeypatch.setattr(trips_route, "_detect_lan_ip", lambda: "192.168.1.42")
    url, is_lan = trips_route.build_invite_url(fake_req, "tok123")
    assert url == "http://192.168.1.42:8000/trips/join/tok123"
    assert is_lan is True

    # 2. Uses PUBLIC_BASE_URL when configured
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://roam.example.com/")
    get_settings.cache_clear()
    try:
        url_pub, is_lan_pub = trips_route.build_invite_url(fake_req, "tok123")
        assert url_pub == "https://roam.example.com/trips/join/tok123"
        assert is_lan_pub is False
    finally:
        get_settings.cache_clear()


def test_create_trip_validates_dates_title_and_budget(client, auth_headers_or_cookies) -> None:
    client.cookies.update(auth_headers_or_cookies["cookies"])

    r_dates = client.post(
        "/trips",
        data={
            "title": "Jaipur",
            "base_currency": "INR",
            "start_date": "2026-12-25",
            "end_date": "2026-12-08",
            "budget_amount": "10000",
        },
    )
    assert r_dates.status_code == 400
    assert "end date" in r_dates.text.lower()

    r_title = client.post(
        "/trips",
        data={
            "title": "   ",
            "base_currency": "INR",
            "start_date": "2026-12-25",
            "end_date": "2026-12-28",
            "budget_amount": "10000",
        },
    )
    assert r_title.status_code == 400

    r_budget = client.post(
        "/trips",
        data={
            "title": "Jaipur",
            "base_currency": "INR",
            "start_date": "2026-12-25",
            "end_date": "2026-12-28",
            "budget_amount": "-50",
        },
    )
    assert r_budget.status_code == 400
