from decimal import Decimal
from pathlib import Path
import re
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.core.security import SESSION_COOKIE, hash_password, verify_password
from backend.database import get_db
from backend.models import Expense, ExpenseSplit, Settlement, TripMember, User
from backend.routes.auth import get_current_user, normalize_theme, set_theme_cookie

router = APIRouter(prefix="/account", tags=["account"])
templates = Jinja2Templates(directory="frontend/templates")

ALLOWED_AVATAR_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
MAX_AVATAR_BYTES = 5 * 1024 * 1024  # 5 MB
CURRENCY_OPTIONS = ["INR", "USD", "EUR", "GBP", "AED", "SGD", "THB", "JPY"]
_UPI_RE = re.compile(r"^[a-zA-Z0-9.\-_]{2,64}@[a-zA-Z]{2,32}$")


def _avatar_dir() -> Path:
    path = Path(get_settings().upload_dir) / "avatars"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _delete_avatar_file(key: str | None) -> None:
    if not key:
        return
    root = _avatar_dir().resolve()
    target = (root / key).resolve()
    if target.is_relative_to(root) and target.is_file():
        target.unlink(missing_ok=True)


def _render_account(
    request: Request,
    db: Session,
    user: User,
    *,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    trip_count = int(
        db.execute(
            select(func.count(TripMember.trip_id)).where(TripMember.user_id == user.id)
        ).scalar_one()
        or 0
    )
    expense_count = int(
        db.execute(
            select(func.count(Expense.id)).where(Expense.payer_id == user.id)
        ).scalar_one()
        or 0
    )
    total_paid = Decimal(
        str(
            db.execute(
                select(func.coalesce(func.sum(Expense.amount_base), 0)).where(
                    Expense.payer_id == user.id
                )
            ).scalar_one()
            or 0
        )
    )
    options = list(CURRENCY_OPTIONS)
    cur = (user.home_currency or "INR").upper()
    if cur not in options:
        options.insert(0, cur)

    member_since = (
        f"{user.created_at.strftime('%b')} {user.created_at.year}"
        if user.created_at
        else ""
    )

    return templates.TemplateResponse(
        request=request,
        name="account.html",
        context={
            "title": "Account",
            "current_user": user,
            "trip_count": trip_count,
            "expense_count": expense_count,
            "total_paid": f"{total_paid:,.2f}",
            "member_since": member_since,
            "currency_options": options,
            "notice": notice,
            "error": error,
        },
        status_code=status_code,
    )


@router.get("", response_class=HTMLResponse, response_model=None)
def account_page(
    request: Request,
    saved: str | None = None,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> HTMLResponse | RedirectResponse:
    if current_user is None:
        return RedirectResponse(url="/auth/login", status_code=303)

    notice_map = {
        "profile": "Profile details updated.",
        "avatar": "Profile picture updated.",
        "avatar-removed": "Profile picture removed.",
        "password": "Password updated successfully.",
        "theme": "App theme updated.",
    }
    return _render_account(
        request,
        db,
        current_user,
        notice=notice_map.get(saved or ""),
    )


@router.post("", response_model=None)
def update_profile(
    request: Request,
    full_name: str = Form(...),
    home_currency: str = Form("INR"),
    upi_id: str = Form(""),
    theme: str | None = Form(default=None),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> HTMLResponse | RedirectResponse:
    if current_user is None:
        return RedirectResponse(url="/auth/login", status_code=303)

    clean_name = full_name.strip()
    clean_cur = home_currency.strip().upper()
    clean_upi = upi_id.strip().lower()
    if not clean_name:
        return _render_account(request, db, current_user, error="Full name cannot be empty.", status_code=400)
    if len(clean_cur) != 3 or not clean_cur.isalpha():
        return _render_account(request, db, current_user, error="Home currency must be a 3-letter ISO code.", status_code=400)
    if clean_upi and not _UPI_RE.match(clean_upi):
        return _render_account(
            request,
            db,
            current_user,
            error="Enter a valid UPI ID (for example: name@okaxis).",
            status_code=400,
        )

    current_user.full_name = clean_name
    current_user.home_currency = clean_cur
    current_user.upi_id = clean_upi or None
    if theme is not None:
        current_user.theme = normalize_theme(theme)
    db.commit()
    response = RedirectResponse(url="/account?saved=profile", status_code=303)
    set_theme_cookie(response, current_user.theme)
    return response


@router.post("/theme", response_model=None)
def update_theme(
    request: Request,
    theme: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> JSONResponse | RedirectResponse:
    if current_user is None:
        if "application/json" in request.headers.get("accept", "").lower():
            return JSONResponse(status_code=401, content={"detail": "Sign in required"})
        return RedirectResponse(url="/auth/login", status_code=303)

    raw = theme.strip().lower()
    if raw not in ("dark", "light"):
        if "application/json" in request.headers.get("accept", "").lower():
            return JSONResponse(status_code=400, content={"detail": "Theme must be dark or light"})
        return RedirectResponse(url="/account", status_code=303)

    current_user.theme = raw
    db.commit()
    if "application/json" in request.headers.get("accept", "").lower():
        resp: JSONResponse | RedirectResponse = JSONResponse(content={"theme": raw})
    else:
        resp = RedirectResponse(url="/account?saved=theme", status_code=303)
    set_theme_cookie(resp, raw)
    return resp


@router.post("/avatar", response_model=None)
async def upload_avatar(
    request: Request,
    avatar: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> HTMLResponse | RedirectResponse:
    if current_user is None:
        return RedirectResponse(url="/auth/login", status_code=303)

    ext = ALLOWED_AVATAR_TYPES.get(avatar.content_type or "")
    if not ext:
        return _render_account(
            request,
            db,
            current_user,
            error="Only JPG, PNG, or WebP images are allowed for profile pictures.",
            status_code=400,
        )

    payload = await avatar.read(MAX_AVATAR_BYTES + 1)
    if not payload or len(payload) > MAX_AVATAR_BYTES:
        return _render_account(
            request,
            db,
            current_user,
            error="Profile picture must be between 1 byte and 5 MB.",
            status_code=400,
        )

    avatar_root = _avatar_dir()
    new_key = f"user_{current_user.id}_{uuid.uuid4().hex}{ext}"
    (avatar_root / new_key).write_bytes(payload)

    old_key = current_user.avatar_key
    current_user.avatar_key = new_key
    db.commit()
    _delete_avatar_file(old_key)

    return RedirectResponse(url="/account?saved=avatar", status_code=303)


@router.post("/avatar/remove", response_model=None)
def remove_avatar(
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> RedirectResponse:
    if current_user is None:
        return RedirectResponse(url="/auth/login", status_code=303)

    old_key = current_user.avatar_key
    current_user.avatar_key = None
    db.commit()
    _delete_avatar_file(old_key)

    return RedirectResponse(url="/account?saved=avatar-removed", status_code=303)


@router.get("/avatar/{user_id}")
def get_avatar(user_id: int, db: Session = Depends(get_db)) -> FileResponse:
    user = db.get(User, user_id)
    if user is None or not user.avatar_key:
        raise HTTPException(status_code=404, detail="Avatar not found")

    root = _avatar_dir().resolve()
    target = (root / user.avatar_key).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(status_code=404, detail="Avatar file missing")

    media_map = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
    return FileResponse(
        path=target,
        media_type=media_map.get(target.suffix.lower(), "application/octet-stream"),
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.post("/password", response_model=None)
def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> HTMLResponse | RedirectResponse:
    if current_user is None:
        return RedirectResponse(url="/auth/login", status_code=303)

    if current_user.password_hash and not verify_password(current_password, current_user.password_hash):
        return _render_account(request, db, current_user, error="Current password is incorrect.", status_code=400)
    if len(new_password) < 8:
        return _render_account(request, db, current_user, error="New password must be at least 8 characters.", status_code=400)
    if new_password != confirm_password:
        return _render_account(request, db, current_user, error="New passwords do not match.", status_code=400)

    current_user.password_hash = hash_password(new_password)
    db.commit()
    return RedirectResponse(url="/account?saved=password", status_code=303)


@router.post("/delete", response_model=None)
def delete_account(
    request: Request,
    confirm_password: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> HTMLResponse | RedirectResponse:
    if current_user is None:
        return RedirectResponse(url="/auth/login", status_code=303)

    if current_user.password_hash and not verify_password(confirm_password, current_user.password_hash):
        return _render_account(
            request,
            db,
            current_user,
            error="Enter your current password to delete your account.",
            status_code=400,
        )

    has_ledger_refs = (
        db.execute(select(func.count(Expense.id)).where(Expense.payer_id == current_user.id)).scalar_one() > 0
        or db.execute(select(func.count(ExpenseSplit.id)).where(ExpenseSplit.user_id == current_user.id)).scalar_one() > 0
        or db.execute(
            select(func.count(Settlement.id)).where(
                (Settlement.from_user_id == current_user.id) | (Settlement.to_user_id == current_user.id)
            )
        ).scalar_one()
        > 0
    )
    if has_ledger_refs:
        return _render_account(
            request,
            db,
            current_user,
            error="Cannot delete your account while you have existing trip expenses or settlements. Delete those trips first.",
            status_code=400,
        )

    old_avatar = current_user.avatar_key
    db.execute(select(TripMember).where(TripMember.user_id == current_user.id))
    for membership in list(current_user.memberships):
        db.delete(membership)
    db.delete(current_user)
    db.commit()
    _delete_avatar_file(old_avatar)

    resp = RedirectResponse(url="/auth/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp
