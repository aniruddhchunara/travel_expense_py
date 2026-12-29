import hmac
import re

from fastapi import APIRouter, Cookie, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.core.rate_limit import check_rate_limit
from app.core.security import (
    ADMIN_SESSION_MAX_AGE_SECONDS,
    SESSION_COOKIE,
    SESSION_MAX_AGE_SECONDS,
    create_password_reset_token,
    create_session_token,
    hash_password,
    password_fingerprint,
    read_password_reset_token,
    read_session_user_id,
    verify_password,
)
from app.core.totp import verify_totp_code
from app.database import get_db
from app.models import User
from app.services.email import send_password_changed_email, send_password_reset_email

router = APIRouter(prefix="/auth", tags=["auth"])
templates = Jinja2Templates(directory="app/templates")

THEME_COOKIE = "rl_theme"
THEME_MAX_AGE_SECONDS = 365 * 24 * 60 * 60
ALLOWED_THEMES = {"dark", "light"}


_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")


def normalize_theme(raw: str | None) -> str:
    candidate = (raw or "").strip().lower()
    return candidate if candidate in ALLOWED_THEMES else "dark"


def _is_production() -> bool:
    return get_settings().app_env.strip().lower() in ("prod", "production")


def set_theme_cookie(response: Response, theme: str) -> None:
    response.set_cookie(
        key=THEME_COOKIE,
        value=normalize_theme(theme),
        max_age=THEME_MAX_AGE_SECONDS,
        httponly=False,
        samesite="lax",
        secure=_is_production(),
    )


def get_current_user(
    roamledger_session: str | None = Cookie(default=None),
    db: Session = Depends(get_db),
) -> User | None:
    user_id = read_session_user_id(roamledger_session)
    if user_id is None:
        return None
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        return None
    return user


def require_user(user: User | None = Depends(get_current_user)) -> User:
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in required")
    return user


def _safe_next_url(raw: str | None) -> str:
    candidate = (raw or "").strip()
    if candidate.startswith("/") and not candidate.startswith("//") and not candidate.startswith("/\\"):
        return candidate
    return "/trips"


def _render_login_error(
    request: Request,
    message: str,
    *,
    mode: str,
    status_code: int,
    next_url: str = "",
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "title": "Sign In",
            "error": message,
            "mode": mode,
            "next_url": next_url,
        },
        status_code=status_code,
    )


def _issue_session_redirect(
    user_id: int,
    url: str = "/trips",
    theme: str = "dark",
    *,
    is_admin: bool = False,
) -> RedirectResponse:
    response = RedirectResponse(url=url, status_code=303)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=create_session_token(user_id, is_admin=is_admin),
        max_age=ADMIN_SESSION_MAX_AGE_SECONDS if is_admin else SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_is_production(),
    )
    set_theme_cookie(response, theme)
    return response


@router.get("/login", response_model=None)
def login_page(
    request: Request,
    next: str | None = None,
    reset: str | None = None,
    mode: str | None = None,
    current_user: User | None = Depends(get_current_user),
) -> Response:
    safe_next = _safe_next_url(next) if next else ""
    if current_user is not None and reset != "1" and (mode or "").lower() != "register":
        default_dest = "/admin" if (current_user.role or "").strip() == "super_admin" else "/trips"
        return RedirectResponse(url=safe_next or default_dest, status_code=303)
    notice = "Password updated! Please sign in with your new password." if reset == "1" else None
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "title": "Sign In",
            "mode": "register" if (mode or "").lower() == "register" else "login",
            "next_url": safe_next,
            "notice": notice,
        },
    )


@router.post("/register", response_model=None)
def register(
    request: Request,
    email: str = Form(...),
    full_name: str = Form(...),
    password: str = Form(...),
    confirm_password: str | None = Form(default=None),
    home_currency: str = Form("INR"),
    next: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    safe_next = _safe_next_url(next) if next else ""
    allowed, retry_after = check_rate_limit("register", request, max_requests=5, window_seconds=60)
    if not allowed:
        resp = _render_login_error(
            request,
            f"Too many sign-up attempts. Please try again in {retry_after} seconds.",
            mode="register",
            status_code=429,
            next_url=safe_next,
        )
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    normalized = email.strip().lower()
    clean_name = full_name.strip()
    currency = home_currency.strip().upper()

    if not normalized or len(normalized) > 254 or not _EMAIL_RE.match(normalized):
        return _render_login_error(request, "Please enter a valid email address.", mode="register", status_code=400, next_url=safe_next)
    if not clean_name:
        return _render_login_error(request, "Full name is required.", mode="register", status_code=400, next_url=safe_next)
    if len(clean_name) < 2:
        return _render_login_error(request, "Full name must be at least 2 characters.", mode="register", status_code=400, next_url=safe_next)
    if len(clean_name) > 120:
        return _render_login_error(request, "Full name must be 120 characters or fewer.", mode="register", status_code=400, next_url=safe_next)
    if len(currency) != 3 or not currency.isalpha():
        return _render_login_error(request, "Home currency must be a 3-letter ISO code.", mode="register", status_code=400, next_url=safe_next)
    if len(password) < 8:
        return _render_login_error(request, "Password must be at least 8 characters.", mode="register", status_code=400, next_url=safe_next)
    if len(password) > 128:
        return _render_login_error(request, "Password must be 128 characters or fewer.", mode="register", status_code=400, next_url=safe_next)
    if confirm_password is not None and password != confirm_password:
        return _render_login_error(request, "Passwords do not match.", mode="register", status_code=400, next_url=safe_next)

    existing = db.execute(select(User).where(User.email == normalized)).scalar_one_or_none()
    if existing is not None:
        if existing.password_hash:
            return _render_login_error(
                request,
                "Email already registered. Please sign in instead.",
                mode="register",
                status_code=400,
                next_url=safe_next,
            )
        # Guest member created via "+ Add Member" / "+ Other": set password & claim account
        existing.full_name = clean_name
        existing.home_currency = currency
        existing.password_hash = hash_password(password)
        db.commit()
        db.refresh(existing)
        return _issue_session_redirect(existing.id, url=safe_next or "/trips", theme=existing.theme)

    user = User(
        email=normalized,
        full_name=clean_name,
        home_currency=currency,
        password_hash=hash_password(password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    default_dest = "/admin" if (user.role or "").strip() == "super_admin" else "/trips"
    return _issue_session_redirect(user.id, url=safe_next or default_dest, theme=user.theme)


@router.post("/login", response_model=None)
def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
    totp_code: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    safe_next = _safe_next_url(next) if next else ""
    allowed, retry_after = check_rate_limit("login", request, max_requests=10, window_seconds=60)
    if not allowed:
        resp = _render_login_error(
            request,
            f"Too many sign-in attempts. Please try again in {retry_after} seconds.",
            mode="login",
            status_code=429,
            next_url=safe_next,
        )
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    normalized = email.strip().lower()
    if not normalized or len(normalized) > 254 or not _EMAIL_RE.match(normalized):
        return _render_login_error(
            request,
            "Please enter a valid email address.",
            mode="login",
            status_code=400,
            next_url=safe_next,
        )
    if not password or not password.strip():
        return _render_login_error(
            request,
            "Password is required.",
            mode="login",
            status_code=400,
            next_url=safe_next,
        )
    user = db.execute(select(User).where(User.email == normalized)).scalar_one_or_none()
    if user is None or not user.password_hash or not verify_password(password, user.password_hash):
        return _render_login_error(
            request,
            "Invalid email or password.",
            mode="login",
            status_code=401,
            next_url=safe_next,
        )
    if not user.is_active:
        return _render_login_error(
            request,
            "Your account has been disabled.",
            mode="login",
            status_code=403,
            next_url=safe_next,
        )
    if user.totp_secret:
        if not totp_code.strip():
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={
                    "title": "Two-Factor Verification",
                    "error": "Enter the 6-digit code from your authenticator app.",
                    "mode": "login",
                    "next_url": safe_next,
                    "require_totp": True,
                },
                status_code=401,
            )
        if not verify_totp_code(user.totp_secret, totp_code):
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={
                    "title": "Two-Factor Verification",
                    "error": "Invalid 6-digit authenticator code.",
                    "mode": "login",
                    "next_url": safe_next,
                    "require_totp": True,
                },
                status_code=401,
            )

    is_admin = (user.role or "").strip() == "super_admin"
    default_dest = "/admin" if is_admin else "/trips"
    return _issue_session_redirect(
        user.id,
        url=safe_next or default_dest,
        theme=user.theme,
        is_admin=is_admin,
    )


@router.post("/logout")
def logout() -> RedirectResponse:
    response = RedirectResponse(url="/auth/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


def _build_reset_url(request: Request, token: str) -> str:
    settings = get_settings()
    base = (settings.public_base_url or "").strip().rstrip("/")
    if not base:
        base = str(request.base_url).rstrip("/")
    return f"{base}/auth/reset/{token}"


def _lookup_valid_reset_user(db: Session, token: str) -> User | None:
    parsed = read_password_reset_token(token)
    if parsed is None:
        return None
    user_id, fp = parsed
    user = db.get(User, user_id)
    if user is None:
        return None
    if not hmac.compare_digest(password_fingerprint(user.password_hash), fp):
        return None
    return user


@router.get("/forgot", response_class=HTMLResponse)
def forgot_password_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={
            "title": "Forgot Password",
        },
    )


@router.post("/forgot", response_class=HTMLResponse)
def forgot_password_submit(
    request: Request,
    email: str = Form(...),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    allowed, retry_after = check_rate_limit("forgot", request, max_requests=5, window_seconds=60)
    if not allowed:
        resp = templates.TemplateResponse(
            request=request,
            name="forgot_password.html",
            context={
                "title": "Forgot Password",
                "error": f"Too many reset requests. Please try again in {retry_after} seconds.",
            },
            status_code=429,
        )
        resp.headers["Retry-After"] = str(retry_after)
        return resp

    normalized = email.strip().lower()
    if not normalized or len(normalized) > 254 or not _EMAIL_RE.match(normalized):
        return templates.TemplateResponse(
            request=request,
            name="forgot_password.html",
            context={
                "title": "Forgot Password",
                "error": "Please enter a valid email address.",
            },
            status_code=400,
        )
    user = db.execute(select(User).where(User.email == normalized)).scalar_one_or_none()
    dev_reset_url = None
    if user is not None:
        token = create_password_reset_token(user.id, user.password_hash)
        reset_url = _build_reset_url(request, token)
        sent = send_password_reset_email(user.email, reset_url)
        settings = get_settings()
        if not sent and settings.app_env.strip().lower() not in ("prod", "production"):
            dev_reset_url = reset_url

    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={
            "title": "Forgot Password",
            "submitted": True,
            "dev_reset_url": dev_reset_url,
        },
    )


@router.get("/reset/{token}", response_class=HTMLResponse)
def reset_password_page(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    user = _lookup_valid_reset_user(db, token)
    if user is None:
        return templates.TemplateResponse(
            request=request,
            name="reset_password.html",
            context={
                "title": "Reset Link Expired",
                "invalid": True,
            },
            status_code=400,
        )
    return templates.TemplateResponse(
        request=request,
        name="reset_password.html",
        context={
            "title": "Set New Password",
            "token": token,
            "email": user.email,
            "invalid": False,
        },
    )


@router.post("/reset/{token}", response_model=None)
def reset_password_submit(
    token: str,
    request: Request,
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: Session = Depends(get_db),
) -> Response:
    user = _lookup_valid_reset_user(db, token)
    if user is None:
        return templates.TemplateResponse(
            request=request,
            name="reset_password.html",
            context={
                "title": "Reset Link Expired",
                "invalid": True,
            },
            status_code=400,
        )

    if len(new_password) < 8:
        return templates.TemplateResponse(
            request=request,
            name="reset_password.html",
            context={
                "title": "Set New Password",
                "token": token,
                "email": user.email,
                "invalid": False,
                "error": "New password must be at least 8 characters.",
            },
            status_code=400,
        )
    if new_password != confirm_password:
        return templates.TemplateResponse(
            request=request,
            name="reset_password.html",
            context={
                "title": "Set New Password",
                "token": token,
                "email": user.email,
                "invalid": False,
                "error": "Passwords do not match.",
            },
            status_code=400,
        )

    user.password_hash = hash_password(new_password)
    db.commit()
    send_password_changed_email(user.email, user.full_name)
    return RedirectResponse(url="/auth/login?reset=1", status_code=303)
