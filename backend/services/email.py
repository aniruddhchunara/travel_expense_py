from email.message import EmailMessage
import html
import logging
import smtplib

from backend.config import get_settings

logger = logging.getLogger(__name__)


def _wrap_html(heading: str, body_html: str, footer_text: str) -> str:
    safe_heading = html.escape(heading)
    safe_footer = html.escape(footer_text)
    return (
        "<!doctype html><html><body style='margin:0;padding:24px;background:#f4f4f5;"
        "font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#09090b;'>"
        "<div style='max-width:520px;margin:0 auto;background:#ffffff;border:1px solid #e4e4e7;"
        "border-radius:14px;padding:28px 26px;'>"
        "<div style='font-size:13px;font-weight:800;letter-spacing:0.06em;text-transform:uppercase;"
        "color:#52525b;margin-bottom:10px;'>TravelExpense</div>"
        f"<h1 style='margin:0 0 12px;font-size:20px;line-height:1.3;color:#09090b;'>{safe_heading}</h1>"
        f"<div style='font-size:14px;line-height:1.6;color:#27272a;'>{body_html}</div>"
        f"<p style='margin:22px 0 0;padding-top:14px;border-top:1px solid #e4e4e7;"
        f"font-size:12px;color:#71717a;'>{safe_footer}</p>"
        "</div></body></html>"
    )


def _send_email(to_email: str, subject: str, text_body: str, html_body: str | None = None) -> bool:
    """Send an email using Python's built-in smtplib.

    Supports both STARTTLS (e.g. port 587) and implicit SSL (port 465).
    Returns True if delivered to the SMTP server, False if unconfigured or failed.
    """
    settings = get_settings()
    host = (settings.smtp_host or "").strip()
    if not host:
        logger.info("SMTP not configured; skipping email '%s' to %s", subject, to_email)
        return False

    sender = (settings.smtp_from or settings.smtp_user or "no-reply@travelexpense.local").strip()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    port = int(settings.smtp_port or 587)
    use_ssl = port == 465
    try:
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=10) as smtp:
                if settings.smtp_user and settings.smtp_password:
                    smtp.login(settings.smtp_user, settings.smtp_password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=10) as smtp:
                if settings.smtp_use_tls:
                    smtp.starttls()
                if settings.smtp_user and settings.smtp_password:
                    smtp.login(settings.smtp_user, settings.smtp_password)
                smtp.send_message(msg)
        return True
    except Exception:
        logger.exception("Failed to send email '%s' to %s", subject, to_email)
        return False


def send_password_reset_email(to_email: str, reset_url: str) -> bool:
    """Send a password reset link via SMTP when configured."""
    settings = get_settings()
    if not (settings.smtp_host or "").strip():
        logger.info("SMTP not configured; password reset link for %s: %s", to_email, reset_url)
        return False

    safe_url = html.escape(reset_url, quote=True)
    text_body = (
        "You requested a password reset for your TravelExpense account.\n\n"
        f"Reset link (valid for 30 minutes):\n{reset_url}\n\n"
        "If you did not request this, you can safely ignore this email."
    )
    html_body = _wrap_html(
        "Reset your password",
        (
            "<p style='margin:0 0 14px;'>You requested a password reset for your TravelExpense account.</p>"
            f"<p style='margin:0 0 16px;'><a href='{safe_url}' style='display:inline-block;"
            "padding:10px 18px;border-radius:10px;background:#09090b;color:#ffffff;"
            "text-decoration:none;font-weight:700;'>Set New Password</a></p>"
            f"<p style='margin:0;font-size:12px;color:#52525b;word-break:break-all;'>"
            f"Or copy this link (valid for 30 minutes):<br>{safe_url}</p>"
        ),
        "If you did not request this, you can safely ignore this email.",
    )
    return _send_email(to_email, "Reset your TravelExpense password", text_body, html_body)


def send_password_changed_email(to_email: str, full_name: str | None = None) -> bool:
    """Notify a user that their TravelExpense password was just changed."""
    name = (full_name or "there").strip()
    safe_name = html.escape(name)
    text_body = (
        f"Hi {name},\n\n"
        "Your TravelExpense password was just changed.\n\n"
        "If you did not make this change, please reset your password immediately."
    )
    html_body = _wrap_html(
        "Your password was changed",
        (
            f"<p style='margin:0 0 10px;'>Hi {safe_name},</p>"
            "<p style='margin:0;'>This is a confirmation that your TravelExpense password was just updated.</p>"
        ),
        "If you did not make this change, please reset your password immediately.",
    )
    return _send_email(to_email, "Your TravelExpense password was changed", text_body, html_body)


def send_trip_invite_email(
    to_email: str,
    inviter_name: str,
    trip_title: str,
    invite_url: str,
) -> bool:
    """Send a signed trip invite link via SMTP."""
    safe_inviter = html.escape((inviter_name or "A friend").strip())
    safe_title = html.escape((trip_title or "a trip").strip())
    safe_url = html.escape(invite_url, quote=True)
    text_body = (
        f"{inviter_name} invited you to join '{trip_title}' on TravelExpense.\n\n"
        f"Accept invite (valid for 7 days):\n{invite_url}\n\n"
        "Track shared expenses, split fairly, and settle in fewer transfers."
    )
    html_body = _wrap_html(
        f"Join {trip_title}",
        (
            f"<p style='margin:0 0 14px;'><strong>{safe_inviter}</strong> invited you to join "
            f"<strong>{safe_title}</strong> on TravelExpense to track shared expenses and split bills.</p>"
            f"<p style='margin:0 0 16px;'><a href='{safe_url}' style='display:inline-block;"
            "padding:10px 18px;border-radius:10px;background:#09090b;color:#ffffff;"
            "text-decoration:none;font-weight:700;'>Open Trip Invite</a></p>"
            f"<p style='margin:0;font-size:12px;color:#52525b;word-break:break-all;'>"
            f"Or copy this link (valid for 7 days):<br>{safe_url}</p>"
        ),
        "Sent via TravelExpense. If you weren't expecting this invite, you can ignore this email.",
    )
    return _send_email(
        to_email,
        f"Join '{trip_title}' on TravelExpense",
        text_body,
        html_body,
    )
