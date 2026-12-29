from io import BytesIO

from backend.config import get_settings
from backend.core.security import verify_password
from backend.models import User


def test_account_redirects_when_logged_out(client) -> None:
    resp = client.get("/account", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/login"


def test_account_update_profile_and_avatar(client, db_session, auth_headers_or_cookies, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    get_settings.cache_clear()
    try:
        user = db_session.query(User).first()
        cookies = auth_headers_or_cookies["cookies"]
        client.cookies.update(cookies)

        # Update name & currency
        r_upd = client.post(
            "/account",
            data={"full_name": "Anirudh Yadav", "home_currency": "USD"},
            follow_redirects=False,
        )
        assert r_upd.status_code == 303
        db_session.refresh(user)
        assert user.full_name == "Anirudh Yadav"
        assert user.home_currency == "USD"

        # Reject invalid avatar type
        r_bad = client.post(
            "/account/avatar",
            files={"avatar": ("note.txt", BytesIO(b"hello"), "text/plain")},
        )
        assert r_bad.status_code == 400
        assert "JPG, PNG, or WebP" in r_bad.text

        # Reject oversized avatar
        r_big = client.post(
            "/account/avatar",
            files={"avatar": ("big.png", BytesIO(b"x" * (5 * 1024 * 1024 + 1)), "image/png")},
        )
        assert r_big.status_code == 400
        assert "5 MB" in r_big.text

        # Upload valid PNG avatar
        png_bytes = b"\x89PNG\r\n\x1a\navatar"
        r_av = client.post(
            "/account/avatar",
            files={"avatar": ("me.png", BytesIO(png_bytes), "image/png")},
            follow_redirects=False,
        )
        assert r_av.status_code == 303
        db_session.refresh(user)
        assert user.avatar_key is not None

        # Serves exact bytes & shows in /trips top bar
        r_get = client.get(f"/account/avatar/{user.id}")
        assert r_get.status_code == 200
        assert r_get.content == png_bytes
        assert f"/account/avatar/{user.id}" in client.get("/trips").text

        # Remove avatar
        r_rm = client.post("/account/avatar/remove", follow_redirects=False)
        assert r_rm.status_code == 303
        db_session.refresh(user)
        assert user.avatar_key is None
        assert client.get(f"/account/avatar/{user.id}").status_code == 404

        # Change password checks
        r_pw_bad = client.post(
            "/account/password",
            data={"current_password": "wrong", "new_password": "newpassword1", "confirm_password": "newpassword1"},
        )
        assert r_pw_bad.status_code == 400
        assert "incorrect" in r_pw_bad.text

        r_pw_ok = client.post(
            "/account/password",
            data={"current_password": "secret123", "new_password": "newpassword1", "confirm_password": "newpassword1"},
            follow_redirects=False,
        )
        assert r_pw_ok.status_code == 303
        db_session.refresh(user)
        assert verify_password("newpassword1", user.password_hash)
    finally:
        get_settings.cache_clear()


def test_member_avatars_render_across_trip_views(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from backend.models import MemberRole, TripMember

    trip_id, expense_id = trip_and_expense
    owner = db_session.query(User).first()
    owner.avatar_key = "owner_pic.png"
    friend = User(email="noav@example.com", full_name="No Avatar", home_currency="INR")
    db_session.add(friend)
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=friend.id, role=MemberRole.EDITOR))
    db_session.commit()

    client.cookies.update(auth_headers_or_cookies["cookies"])
    avatar_url = f"/account/avatar/{owner.id}"

    # /trips card avatar stack
    r_trips = client.get("/trips")
    assert r_trips.status_code == 200
    assert "avatar-stack" in r_trips.text
    assert avatar_url in r_trips.text
    assert f"/account/avatar/{friend.id}" not in r_trips.text

    # /trips/{id} members chip & expense row payer avatar
    r_detail = client.get(f"/trips/{trip_id}")
    assert r_detail.status_code == 200
    assert r_detail.text.count(avatar_url) >= 2
    assert f"/account/avatar/{friend.id}" not in r_detail.text

    # /trips/{id}/balances balance cards
    r_bal = client.get(f"/trips/{trip_id}/balances")
    assert r_bal.status_code == 200
    assert avatar_url in r_bal.text
    assert f"/account/avatar/{friend.id}" not in r_bal.text

    # HTMX row partial preserves real avatar
    r_row = client.get(f"/trips/{trip_id}/expenses/{expense_id}/row")
    assert r_row.status_code == 200
    assert avatar_url in r_row.text


def test_upi_id_validation_and_inr_settlement_links(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from backend.models import MemberRole, Trip, TripMember

    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    friend = User(email="debtor@example.com", full_name="Debtor", home_currency="INR")
    db_session.add(friend)
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=friend.id, role=MemberRole.EDITOR))
    db_session.commit()

    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Invalid UPI ID rejected
    r_bad = client.post(
        "/account",
        data={"full_name": owner.full_name, "home_currency": "INR", "upi_id": "not-a-upi"},
    )
    assert r_bad.status_code == 400
    assert "valid UPI ID" in r_bad.text

    # Valid UPI ID saved
    r_ok = client.post(
        "/account",
        data={"full_name": owner.full_name, "home_currency": "INR", "upi_id": "Anirudh@okaxis"},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    db_session.refresh(owner)
    assert owner.upi_id == "anirudh@okaxis"

    # Add an expense split equally between owner & friend so friend owes owner
    r_exp = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Ferry",
            "category": "transport",
            "amount_orig": "500.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "idempotency_key": "upi-ferry-1",
        },
    )
    assert r_exp.status_code == 200

    r_bal = client.get(f"/trips/{trip_id}/balances")
    assert r_bal.status_code == 200
    assert "upi://pay?" in r_bal.text
    assert "pa=anirudh%40okaxis" in r_bal.text
    assert "cu=INR" in r_bal.text
    assert "am=250.00" in r_bal.text
    assert "Pay UPI" in r_bal.text

    # Non-INR trip suppresses UPI button
    trip = db_session.get(Trip, trip_id)
    trip.base_currency = "USD"
    db_session.commit()
    r_usd = client.get(f"/trips/{trip_id}/balances")
    assert r_usd.status_code == 200
    assert "upi://pay?" not in r_usd.text


def test_user_theme_preference_dark_and_light(client, db_session, auth_headers_or_cookies) -> None:
    user = db_session.query(User).first()
    assert user.theme == "dark"
    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Switch to light via JSON endpoint
    r_light = client.post(
        "/account/theme",
        data={"theme": "light"},
        headers={"Accept": "application/json"},
    )
    assert r_light.status_code == 200
    assert r_light.json() == {"theme": "light"}
    assert r_light.cookies.get("rl_theme") == "light"
    db_session.refresh(user)
    assert user.theme == "light"

    # Rendered pages carry data-theme="light" and monochrome theme stylesheet
    r_acc = client.get("/account")
    assert r_acc.status_code == 200
    assert 'data-theme="light"' in r_acc.text
    assert "/static/theme.css" in r_acc.text
    assert "App Theme" in r_acc.text

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert 'data-theme="light"' in r_home.text
    assert "/static/theme.css" in r_home.text

    # Invalid theme rejected
    r_bad = client.post(
        "/account/theme",
        data={"theme": "rainbow"},
        headers={"Accept": "application/json"},
    )
    assert r_bad.status_code == 400

    # Switch back to dark via form redirect
    r_dark = client.post(
        "/account/theme",
        data={"theme": "dark"},
        follow_redirects=False,
    )
    assert r_dark.status_code == 303
    assert r_dark.cookies.get("rl_theme") == "dark"
    db_session.refresh(user)
    assert user.theme == "dark"


def test_intro_portrait_wonder_framing(client, monkeypatch) -> None:
    import backend.main as main_mod

    portrait_christ = next(w for w in main_mod.SEVEN_WONDERS if "christ_redeemer.jpg" in w["image_url"])
    portrait_petra = next(w for w in main_mod.SEVEN_WONDERS if "petra.jpg" in w["image_url"])
    assert portrait_christ["is_portrait"] is True
    assert portrait_petra["is_portrait"] is True

    monkeypatch.setattr(main_mod.random, "choice", lambda seq: portrait_christ if seq is main_mod.SEVEN_WONDERS else seq[0])
    resp = client.get("/")
    assert resp.status_code == 200
    assert "bg-wonder-blur is-portrait" in resp.text
    assert "object-position: center 20%" in resp.text
    assert "/static/theme.css" in resp.text
