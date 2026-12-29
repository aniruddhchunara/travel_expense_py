import re

from backend.config import get_settings
from backend.core.security import (
    SESSION_COOKIE,
    create_password_reset_token,
    hash_password,
    read_password_reset_token,
    verify_password,
)
from backend.models import User


def test_password_reset_flow_and_single_use(client, db_session) -> None:
    user = User(
        email="resetme@example.com",
        full_name="Reset User",
        home_currency="INR",
        password_hash=hash_password("oldpassword123"),
    )
    db_session.add(user)
    db_session.commit()

    # Unknown email still shows generic message (anti-enumeration)
    r_unknown = client.post("/auth/forgot", data={"email": "nobody@example.com"})
    assert r_unknown.status_code == 200
    assert "If an account exists" in r_unknown.text
    assert "/auth/reset/" not in r_unknown.text

    # Existing email returns dev reset link in dev mode
    r_known = client.post("/auth/forgot", data={"email": "resetme@example.com"})
    assert r_known.status_code == 200
    assert "If an account exists" in r_known.text
    m = re.search(r"/auth/reset/([A-Za-z0-9._\-]+)", r_known.text)
    assert m is not None
    token = m.group(1)

    # Reset page renders
    r_page = client.get(f"/auth/reset/{token}")
    assert r_page.status_code == 200
    assert "Set a new password" in r_page.text

    # Validation checks
    r_short = client.post(
        f"/auth/reset/{token}",
        data={"new_password": "short", "confirm_password": "short"},
    )
    assert r_short.status_code == 400
    assert "at least 8" in r_short.text

    r_mismatch = client.post(
        f"/auth/reset/{token}",
        data={"new_password": "newpassword123", "confirm_password": "different123"},
    )
    assert r_mismatch.status_code == 400
    assert "do not match" in r_mismatch.text

    # Valid reset updates password & redirects to login
    r_ok = client.post(
        f"/auth/reset/{token}",
        data={"new_password": "newpassword123", "confirm_password": "newpassword123"},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    assert r_ok.headers["location"] == "/auth/login?reset=1"

    db_session.refresh(user)
    assert verify_password("newpassword123", user.password_hash)
    assert not verify_password("oldpassword123", user.password_hash)

    # Reusing the same reset token is rejected (self-invalidated by pw_fp!)
    r_reuse = client.get(f"/auth/reset/{token}")
    assert r_reuse.status_code == 400
    assert "expired" in r_reuse.text.lower()

    # Login works with new password
    r_login = client.post(
        "/auth/login",
        data={"email": "resetme@example.com", "password": "newpassword123"},
        follow_redirects=False,
    )
    assert r_login.status_code == 303
    assert SESSION_COOKIE in r_login.cookies


def test_forgot_hides_dev_link_in_production(client, db_session, monkeypatch) -> None:
    user = User(
        email="prodreset@example.com",
        full_name="Prod Reset",
        home_currency="INR",
        password_hash=hash_password("secret12345"),
    )
    db_session.add(user)
    db_session.commit()

    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("SMTP_HOST", "")
    get_settings.cache_clear()
    try:
        r = client.post("/auth/forgot", data={"email": "prodreset@example.com"})
        assert r.status_code == 200
        assert "If an account exists" in r.text
        assert "/auth/reset/" not in r.text
    finally:
        get_settings.cache_clear()


def test_reset_token_tamper_rejected() -> None:
    tok = create_password_reset_token(42, "salt$hash")
    assert read_password_reset_token(tok)[0] == 42
    assert read_password_reset_token(tok + "tamper") is None
