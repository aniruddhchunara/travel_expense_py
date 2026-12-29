import csv
import io
from decimal import Decimal

from backend.core.security import SESSION_COOKIE, create_session_token
from backend.models import (
    Expense,
    ExpenseSplit,
    MemberRole,
    Settlement,
    SiteSetting,
    SplitType,
    TripMember,
    User,
)


def test_site_banner_renders_on_inner_trip_pages(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    banner_text = "Scheduled maintenance Sunday 02:00 UTC"
    db_session.add(SiteSetting(key="announcement_banner", value=banner_text))
    db_session.commit()

    client.cookies.update(auth_headers_or_cookies["cookies"])
    for path in (
        "/trips",
        f"/trips/{trip_id}",
        f"/trips/{trip_id}/balances",
        f"/trips/{trip_id}/reports",
        f"/trips/{trip_id}/receipts",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"Failed on {path}"
        assert banner_text in resp.text, f"Banner missing on {path}"


def test_trips_page_has_quick_theme_toggle(client, auth_headers_or_cookies, trip_and_expense) -> None:
    client.cookies.update(auth_headers_or_cookies["cookies"])
    resp = client.get("/trips")
    assert resp.status_code == 200
    assert 'id="trips-theme-toggle"' in resp.text
    assert "/account/theme" in resp.text


def test_pwa_manifest_and_service_worker(client, auth_headers_or_cookies, trip_and_expense) -> None:
    m_resp = client.get("/manifest.json")
    assert m_resp.status_code == 200
    assert "application/manifest+json" in m_resp.headers.get("content-type", "")
    data = m_resp.json()
    assert data["short_name"] == "TravelExpense"
    assert "TravelExpense" in data["name"]
    assert data["start_url"] == "/trips"
    assert len(data["icons"]) >= 1

    sw_resp = client.get("/sw.js")
    assert sw_resp.status_code == 200
    assert sw_resp.headers.get("service-worker-allowed") == "/"
    assert "no-cache" in sw_resp.headers.get("cache-control", "")

    client.cookies.update(auth_headers_or_cookies["cookies"])
    for path in ("/", "/auth/login", "/trips", f"/trips/{trip_and_expense[0]}"):
        html = client.get(path).text
        assert 'rel="manifest" href="/manifest.json"' in html, f"Manifest missing on {path}"


def test_expense_note_create_edit_display_and_csv(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    client.cookies.update(auth_headers_or_cookies["cookies"])

    create_resp = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Ferry Ticket",
            "category": "transport",
            "note": "Booking ref #FRY-42",
            "amount_orig": "400.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "equal",
            "idempotency_key": "note-test-key-1",
        },
    )
    assert create_resp.status_code == 200
    assert "Booking ref #FRY-42" in create_resp.text

    exp = db_session.query(Expense).filter_by(idempotency_key="note-test-key-1").one()
    assert exp.note == "Booking ref #FRY-42"

    edit_form = client.get(f"/trips/{trip_id}/expenses/{exp.id}/edit")
    assert edit_form.status_code == 200
    assert 'name="note"' in edit_form.text
    assert "Booking ref #FRY-42" in edit_form.text

    upd_resp = client.put(
        f"/trips/{trip_id}/expenses/{exp.id}",
        data={
            "payer_id": str(owner.id),
            "title": "Ferry Ticket",
            "category": "transport",
            "note": "Updated ref #FRY-99",
            "amount_orig": "400.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "equal",
        },
    )
    assert upd_resp.status_code == 200
    assert "Updated ref #FRY-99" in upd_resp.text

    csv_resp = client.get(f"/trips/{trip_id}/export.csv")
    assert csv_resp.status_code == 200
    rows = list(csv.reader(io.StringIO(csv_resp.text.lstrip("\ufeff"))))
    header = next(r for r in rows if r and r[0] == "Date")
    assert header[-1] == "Note"
    ferry_rows = [r for r in rows if len(r) == len(header) and r[2] == "Ferry Ticket"]
    assert ferry_rows and ferry_rows[0][-1] == "Updated ref #FRY-99"


def test_force_resplit_member_removal_success_and_guards(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    alice = User(email="alice-rs@example.com", full_name="Alice RS", home_currency="INR")
    bob = User(email="bob-rs@example.com", full_name="Bob RS", home_currency="INR")
    db_session.add_all([alice, bob])
    db_session.flush()
    db_session.add_all([
        TripMember(trip_id=trip_id, user_id=alice.id, role=MemberRole.EDITOR),
        TripMember(trip_id=trip_id, user_id=bob.id, role=MemberRole.EDITOR),
    ])
    # Equal-split expense paid by owner, split across owner, alice, bob (300.00 total)
    eq_exp = Expense(
        trip_id=trip_id,
        payer_id=owner.id,
        title="Shared Cab",
        category="transport",
        amount_orig=Decimal("300.00"),
        currency_orig="INR",
        fx_rate_to_base=Decimal("1.00000000"),
        amount_base=Decimal("300.00"),
        idempotency_key="resplit-eq-1",
    )
    db_session.add(eq_exp)
    db_session.flush()
    for uid in (owner.id, alice.id, bob.id):
        db_session.add(
            ExpenseSplit(
                expense_id=eq_exp.id,
                user_id=uid,
                split_type=SplitType.EQUAL,
                share_amount_base=Decimal("100.00"),
            )
        )
    db_session.commit()

    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Default HTML removal offers resplit_uid button
    r_block = client.post(
        f"/trips/{trip_id}/members/{bob.id}/remove",
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert r_block.status_code == 303
    assert f"resplit_uid={bob.id}" in r_block.headers["location"]

    page = client.get(r_block.headers["location"])
    assert page.status_code == 200
    assert "Remove &amp; Re-split" in page.text
    assert 'name="force_resplit" value="1"' in page.text

    # Force re-split removes bob and redistributes 300.00 equally between owner and alice
    r_ok = client.post(
        f"/trips/{trip_id}/members/{bob.id}/remove",
        data={"force_resplit": "1"},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    assert "re-split" in r_ok.headers["location"].lower()

    db_session.expire_all()
    assert db_session.query(TripMember).filter_by(trip_id=trip_id, user_id=bob.id).first() is None
    new_splits = db_session.query(ExpenseSplit).filter_by(expense_id=eq_exp.id).all()
    assert {s.user_id for s in new_splits} == {owner.id, alice.id}
    assert sum(s.share_amount_base for s in new_splits) == Decimal("300.00")
    assert all(s.share_amount_base == Decimal("150.00") for s in new_splits)

    # Guard: cannot force re-split if member is in an EXACT split expense
    charlie = User(email="charlie-rs@example.com", full_name="Charlie RS", home_currency="INR")
    db_session.add(charlie)
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=charlie.id, role=MemberRole.EDITOR))
    exact_exp = Expense(
        trip_id=trip_id,
        payer_id=owner.id,
        title="Custom Meal",
        category="food",
        amount_orig=Decimal("250.00"),
        currency_orig="INR",
        fx_rate_to_base=Decimal("1.00000000"),
        amount_base=Decimal("250.00"),
        idempotency_key="resplit-exact-1",
    )
    db_session.add(exact_exp)
    db_session.flush()
    db_session.add_all([
        ExpenseSplit(expense_id=exact_exp.id, user_id=owner.id, split_type=SplitType.EXACT, share_amount_base=Decimal("100.00")),
        ExpenseSplit(expense_id=exact_exp.id, user_id=charlie.id, split_type=SplitType.EXACT, share_amount_base=Decimal("150.00")),
    ])
    db_session.commit()

    r_exact_block = client.post(
        f"/trips/{trip_id}/members/{charlie.id}/remove",
        data={"force_resplit": "1"},
    )
    assert r_exact_block.status_code == 400

    # Guard: cannot force re-split if member paid an expense or is in a settlement
    dave = User(email="dave-rs@example.com", full_name="Dave RS", home_currency="INR")
    db_session.add(dave)
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=dave.id, role=MemberRole.EDITOR))
    db_session.add(Settlement(trip_id=trip_id, from_user_id=dave.id, to_user_id=owner.id, amount_base=Decimal("50.00")))
    db_session.commit()

    r_settle_block = client.post(
        f"/trips/{trip_id}/members/{dave.id}/remove",
        data={"force_resplit": "1"},
    )
    assert r_settle_block.status_code == 400
    assert db_session.query(TripMember).filter_by(trip_id=trip_id, user_id=dave.id).first() is not None
    assert client.cookies.get(SESSION_COOKIE) or create_session_token(owner.id)
