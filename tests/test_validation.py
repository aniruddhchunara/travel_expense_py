from decimal import Decimal

from app.models import User


def test_trip_and_member_validation(client, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Invalid trip currency
    r_cur = client.post(
        "/trips",
        data={
            "title": "Valid Trip",
            "base_currency": "12A",
            "start_date": "2026-12-20",
            "end_date": "2026-12-25",
            "budget_amount": "5000",
        },
    )
    assert r_cur.status_code == 400

    # Overlong trip title
    r_long = client.post(
        "/trips",
        data={
            "title": "X" * 121,
            "base_currency": "INR",
            "start_date": "2026-12-20",
            "end_date": "2026-12-25",
            "budget_amount": "5000",
        },
    )
    assert r_long.status_code == 400

    # Invalid member email
    r_mem = client.post(
        f"/trips/{trip_id}/members",
        data={"full_name": "Bad Email", "email": "not-an-email"},
    )
    assert r_mem.status_code == 400


def test_expense_validation_on_create(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    outsider = User(email="out-val@example.com", full_name="Outsider Val", home_currency="INR")
    db_session.add(outsider)
    db_session.commit()
    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Empty title
    r_empty = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "   ",
            "category": "food",
            "amount_orig": "100.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "equal",
            "idempotency_key": "val-empty-1",
        },
    )
    assert r_empty.status_code == 400

    # Non-positive amount
    r_zero = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Tea",
            "category": "food",
            "amount_orig": "0.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "equal",
            "idempotency_key": "val-zero-1",
        },
    )
    assert r_zero.status_code == 400

    # Non-member payer rejected
    r_payer = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(outsider.id),
            "title": "Cab",
            "category": "transport",
            "amount_orig": "100.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "equal",
            "idempotency_key": "val-payer-1",
        },
    )
    assert r_payer.status_code == 400

    # Invalid foreign currency code
    r_curr = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Coffee",
            "category": "food",
            "amount_orig": "10.00",
            "currency_orig": "U1$",
            "fx_rate_to_base": "85.0",
            "split_mode": "equal",
            "idempotency_key": "val-curr-1",
        },
    )
    assert r_curr.status_code == 400

    # Non-positive FX rate for foreign currency
    r_fx = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Coffee",
            "category": "food",
            "amount_orig": "10.00",
            "currency_orig": "USD",
            "fx_rate_to_base": "0.0",
            "split_mode": "equal",
            "idempotency_key": "val-fx-1",
        },
    )
    assert r_fx.status_code == 400


def test_register_validation_email_and_currency(client) -> None:
    r_email = client.post(
        "/auth/register",
        data={
            "email": "not-an-email",
            "full_name": "Test User",
            "password": "password123",
            "home_currency": "INR",
        },
    )
    assert r_email.status_code == 400
    assert "valid email" in r_email.text.lower()

    r_cur = client.post(
        "/auth/register",
        data={
            "email": "valid-u@example.com",
            "full_name": "Test User",
            "password": "password123",
            "home_currency": "12",
        },
    )
    assert r_cur.status_code == 400
    assert "currency" in r_cur.text.lower()

    r_short_name = client.post(
        "/auth/register",
        data={
            "email": "valid-u2@example.com",
            "full_name": "A",
            "password": "password123",
            "home_currency": "INR",
        },
    )
    assert r_short_name.status_code == 400
    assert "at least 2" in r_short_name.text.lower()

    r_mismatch = client.post(
        "/auth/register",
        data={
            "email": "valid-u3@example.com",
            "full_name": "Valid User",
            "password": "password123",
            "confirm_password": "different123",
            "home_currency": "INR",
        },
    )
    assert r_mismatch.status_code == 400
    assert "do not match" in r_mismatch.text.lower()

    r_ok = client.post(
        "/auth/register",
        data={
            "email": "valid-u3@example.com",
            "full_name": "Valid User",
            "password": "password123",
            "confirm_password": "password123",
            "home_currency": "INR",
        },
        follow_redirects=False,
    )
    assert r_ok.status_code == 303


def test_login_validation_email_and_password(client) -> None:
    r_bad_email = client.post(
        "/auth/login",
        data={"email": "not-an-email", "password": "password123"},
    )
    assert r_bad_email.status_code == 400
    assert "valid email" in r_bad_email.text.lower()

    r_blank_pw = client.post(
        "/auth/login",
        data={"email": "user@example.com", "password": "   "},
    )
    assert r_blank_pw.status_code == 400
    assert "required" in r_blank_pw.text.lower()

    page = client.get("/auth/login")
    assert page.status_code == 200
    assert 'name="confirm_password"' in page.text


def test_logged_in_user_skips_login_page(client, auth_headers_or_cookies) -> None:
    client.cookies.update(auth_headers_or_cookies["cookies"])

    r_login = client.get("/auth/login", follow_redirects=False)
    assert r_login.status_code == 303
    assert r_login.headers["location"] == "/trips"

    r_intro = client.get("/")
    assert r_intro.status_code == 200
    assert 'href="/auth/login"' not in r_intro.text
    assert 'href="/trips"' in r_intro.text
