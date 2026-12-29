from unittest.mock import MagicMock, patch

from backend.config import get_settings
from backend.core.security import create_password_reset_token
from backend.models import User
from backend.services.email import (
    send_password_changed_email,
    send_password_reset_email,
    send_trip_invite_email,
)


def _set_smtp(monkeypatch, port: str = "587", use_tls: str = "true") -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", port)
    monkeypatch.setenv("SMTP_USER", "sender@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-secret-pw")
    monkeypatch.setenv("SMTP_FROM", "no-reply@example.com")
    monkeypatch.setenv("SMTP_USE_TLS", use_tls)
    get_settings.cache_clear()


def test_smtp_unconfigured_returns_false(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "")
    get_settings.cache_clear()
    with patch("backend.services.email.smtplib.SMTP") as mock_smtp:
        assert send_password_reset_email("a@example.com", "https://example.com/reset/abc") is False
        assert send_password_changed_email("a@example.com", "Alice") is False
        assert send_trip_invite_email("a@example.com", "Bob", "Goa", "https://example.com/join") is False
        mock_smtp.assert_not_called()


def test_smtp_starttls_sends_multipart_html_and_text(monkeypatch) -> None:
    _set_smtp(monkeypatch, port="587", use_tls="true")
    mock_conn = MagicMock()
    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_conn
    with patch("backend.services.email.smtplib.SMTP", return_value=mock_cm) as mock_smtp:
        ok = send_trip_invite_email(
            "friend@example.com",
            "<b>Bob</b>",
            "Goa & <Co>",
            "https://example.com/trips/join/tok123",
        )
    assert ok is True
    mock_smtp.assert_called_once_with("smtp.example.com", 587, timeout=10)
    mock_conn.starttls.assert_called_once()
    mock_conn.login.assert_called_once_with("sender@example.com", "app-secret-pw")
    msg = mock_conn.send_message.call_args.args[0]
    assert msg["To"] == "friend@example.com"
    assert msg["From"] == "no-reply@example.com"
    assert "Goa & <Co>" in msg["Subject"]
    html_part = msg.get_body(preferencelist=("html",)).get_content()
    assert "&lt;b&gt;Bob&lt;/b&gt;" in html_part
    assert "Goa &amp; &lt;Co&gt;" in html_part
    assert "https://example.com/trips/join/tok123" in html_part


def test_smtp_ssl_port_465_uses_smtp_ssl(monkeypatch) -> None:
    _set_smtp(monkeypatch, port="465", use_tls="false")
    mock_conn = MagicMock()
    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_conn
    with patch("backend.services.email.smtplib.SMTP_SSL", return_value=mock_cm) as mock_ssl:
        ok = send_password_reset_email("u@example.com", "https://example.com/auth/reset/xyz")
    assert ok is True
    mock_ssl.assert_called_once_with("smtp.example.com", 465, timeout=10)
    mock_conn.starttls.assert_not_called()
    mock_conn.login.assert_called_once_with("sender@example.com", "app-secret-pw")
    mock_conn.send_message.assert_called_once()


def test_password_reset_triggers_changed_email(client, db_session, auth_headers_or_cookies) -> None:
    user = db_session.query(User).first()
    token = create_password_reset_token(user.id, user.password_hash)
    with patch("backend.routes.auth.send_password_changed_email") as mock_notify:
        resp = client.post(
            f"/auth/reset/{token}",
            data={"new_password": "newpassword123", "confirm_password": "newpassword123"},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    mock_notify.assert_called_once_with(user.email, user.full_name)


def test_email_trip_invite_route_guards_and_send(
    client, db_session, auth_headers_or_cookies, trip_and_expense, monkeypatch
) -> None:
    trip_id, _ = trip_and_expense
    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Invalid email rejected
    r_bad = client.post(f"/trips/{trip_id}/invite/email", data={"invite_email": "not-an-email"})
    assert r_bad.status_code == 400

    # Unconfigured SMTP returns 503 for non-HTML clients
    monkeypatch.setenv("SMTP_HOST", "")
    get_settings.cache_clear()
    r_unconf = client.post(f"/trips/{trip_id}/invite/email", data={"invite_email": "pal@example.com"})
    assert r_unconf.status_code == 503

    # Configured SMTP sends invite and redirects with notice
    _set_smtp(monkeypatch)
    with patch("backend.routes.trips.send_trip_invite_email", return_value=True) as mock_send:
        r_ok = client.post(
            f"/trips/{trip_id}/invite/email",
            data={"invite_email": "pal@example.com"},
            follow_redirects=False,
        )
    assert r_ok.status_code == 303
    assert "member_notice=" in r_ok.headers["location"]
    mock_send.assert_called_once()
    assert mock_send.call_args.args[0] == "pal@example.com"
