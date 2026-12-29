from pathlib import Path

from backend.config import get_settings
from backend.core.security import hash_password
from backend.models import User


def test_requirements_includes_postgres_driver() -> None:
    reqs = Path("requirements.txt").read_text(encoding="utf-8")
    assert "psycopg2-binary" in reqs


def test_session_cookie_secure_flag_in_prod(client, db_session, monkeypatch) -> None:
    user = User(
        email="sec@example.com",
        full_name="Secure User",
        home_currency="INR",
        password_hash=hash_password("secret123"),
    )
    db_session.add(user)
    db_session.commit()

    # Dev mode omits Secure flag so local http://127.0.0.1 works
    monkeypatch.setenv("APP_ENV", "dev")
    get_settings.cache_clear()
    r_dev = client.post(
        "/auth/login",
        data={"email": "sec@example.com", "password": "secret123"},
        follow_redirects=False,
    )
    assert r_dev.status_code == 303
    dev_cookies = " ".join(r_dev.headers.get_list("set-cookie")).lower()
    assert "httponly" in dev_cookies
    assert "; secure" not in dev_cookies

    # Prod mode enforces Secure flag on session & theme cookies
    monkeypatch.setenv("APP_ENV", "prod")
    get_settings.cache_clear()
    r_prod = client.post(
        "/auth/login",
        data={"email": "sec@example.com", "password": "secret123"},
        follow_redirects=False,
    )
    assert r_prod.status_code == 303
    prod_cookies = r_prod.headers.get_list("set-cookie")
    assert any("roamledger_session=" in c and "; Secure" in c and "HttpOnly" in c for c in prod_cookies)
    assert any("rl_theme=" in c and "; Secure" in c for c in prod_cookies)


def test_auth_login_and_forgot_rate_limiting(client) -> None:
    # Login allows 10 attempts per 60s per IP, blocks 11th
    for _ in range(10):
        r = client.post(
            "/auth/login",
            data={"email": "nobody@example.com", "password": "wrong"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert r.status_code == 401
    r_blocked = client.post(
        "/auth/login",
        data={"email": "nobody@example.com", "password": "wrong"},
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert r_blocked.status_code == 429
    assert "Retry-After" in r_blocked.headers

    # Different client IP is not blocked
    r_other = client.post(
        "/auth/login",
        data={"email": "nobody@example.com", "password": "wrong"},
        headers={"X-Forwarded-For": "203.0.113.99"},
    )
    assert r_other.status_code == 401

    # Forgot password allows 5 attempts per 60s per IP, blocks 6th
    for _ in range(5):
        r_f = client.post(
            "/auth/forgot",
            data={"email": "nobody@example.com"},
            headers={"X-Forwarded-For": "198.51.100.7"},
        )
        assert r_f.status_code == 200
    r_f_blocked = client.post(
        "/auth/forgot",
        data={"email": "nobody@example.com"},
        headers={"X-Forwarded-For": "198.51.100.7"},
    )
    assert r_f_blocked.status_code == 429
    assert "Retry-After" in r_f_blocked.headers
