from decimal import Decimal

from backend.models import Expense, MemberRole, Trip, TripMember, User


def test_reports_render_donut_and_daily_spend_charts(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Add a second expense in another category
    r_add = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Airport Cab",
            "category": "transport",
            "amount_orig": "400.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "idempotency_key": "chart-cab-1",
        },
    )
    assert r_add.status_code == 200

    # Dedicated /reports page renders charts
    res = client.get(f"/trips/{trip_id}/reports")
    assert res.status_code == 200
    assert 'id="category-donut"' in res.text
    assert 'class="donut-seg"' in res.text
    assert 'id="daily-spend-chart"' in res.text
    assert 'class="daily-bar"' in res.text
    assert 'id="cumulative-chart"' in res.text
    assert 'id="payer-comparison-chart"' in res.text
    assert "Your Trip Spending Story" in res.text
    assert "Biggest Expense" in res.text
    assert "Dinner" in res.text
    assert "Transport" in res.text
    assert "60.0%" in res.text
    assert "40.0%" in res.text

    # /balances is now dedicated to settlements (no reports panel embedded)
    bal = client.get(f"/trips/{trip_id}/balances")
    assert bal.status_code == 200
    assert 'id="category-donut"' not in bal.text
    assert f'href="/trips/{trip_id}/reports"' in bal.text

    # Legacy ?tab=reports redirects cleanly to /reports
    legacy = client.get(f"/trips/{trip_id}/balances?tab=reports", follow_redirects=False)
    assert legacy.status_code == 303
    assert legacy.headers["location"] == f"/trips/{trip_id}/reports"


def test_reports_empty_state_without_expenses(client, db_session, auth_headers_or_cookies) -> None:
    from datetime import date

    owner = db_session.query(User).first()
    empty_trip = Trip(
        title="Empty Trip",
        base_currency="INR",
        start_date=date(2026, 12, 20),
        end_date=date(2026, 12, 22),
        budget_amount=Decimal("5000.00"),
    )
    db_session.add(empty_trip)
    db_session.flush()
    db_session.add(TripMember(trip_id=empty_trip.id, user_id=owner.id, role=MemberRole.OWNER))
    db_session.commit()

    client.cookies.update(auth_headers_or_cookies["cookies"])
    res = client.get(f"/trips/{empty_trip.id}/reports")
    assert res.status_code == 200
    assert "Add expenses to see your category donut chart." in res.text
    assert "Add expenses to see your daily spending trend." in res.text


def test_trip_summary_printable_page_and_auth_guard(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from backend.core.security import SESSION_COOKIE, create_session_token

    trip_id, _ = trip_and_expense
    outsider = User(email="sum-out@example.com", full_name="Outsider", home_currency="INR")
    db_session.add(outsider)
    db_session.commit()

    # Unauthenticated & outsider blocked
    client.cookies.clear()
    assert client.get(f"/trips/{trip_id}/summary").status_code in (401, 303)
    client.cookies.set(SESSION_COOKIE, create_session_token(outsider.id))
    assert client.get(f"/trips/{trip_id}/summary").status_code == 403

    # Authorized member receives print-ready summary
    client.cookies.update(auth_headers_or_cookies["cookies"])
    res = client.get(f"/trips/{trip_id}/summary")
    assert res.status_code == 200
    assert "Print / Save PDF" in res.text
    assert "Member Balances" in res.text
    assert "Itemized Expense Ledger" in res.text
    assert "Dinner" in res.text
    assert "₹600" in res.text
