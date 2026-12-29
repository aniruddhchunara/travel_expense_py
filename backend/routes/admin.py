from collections import Counter
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import math
from pathlib import Path
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, func, or_, select, text
from sqlalchemy.orm import Session

from backend.config import _WEAK_SECRET_KEYS, get_settings
from backend.core.banner import get_site_banner, set_site_banner
from backend.core.rate_limit import client_ip
from backend.core.security import create_password_reset_token
from backend.core.telemetry import get_telemetry_snapshot
from backend.core.totp import generate_totp_secret, totp_provisioning_uri, verify_totp_code
from backend.database import get_db
from backend.deps import require_super_admin
from backend.models import AdminAuditLog, Expense, Trip, TripMember, User
from backend.services.email import send_password_reset_email

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_super_admin)],
)
templates = Jinja2Templates(directory="frontend/templates")

_PAGE_SIZE = 20
_RANGE_DAYS: dict[str, int] = {"7d": 7, "30d": 30, "90d": 90}


def _format_bytes(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _period_delta_label(cur_count: int, prev_count: int, range_key: str) -> str | None:
    if range_key == "all":
        return None
    diff = cur_count - prev_count
    if prev_count == 0:
        return f"+{cur_count} in last {range_key}" if cur_count > 0 else f"0 in last {range_key}"
    pct = int(round((diff / prev_count) * 100.0))
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct}% vs prior {range_key}"


def _collect_system_health(db: Session) -> dict:
    settings = get_settings()

    t0 = time.perf_counter()
    db.execute(text("SELECT 1"))
    db_ping_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    db_url = settings.normalized_database_url
    is_sqlite = db_url.startswith("sqlite")
    db_engine = "SQLite" if is_sqlite else "PostgreSQL"
    db_size_display = "N/A"
    if is_sqlite:
        if ":memory:" in db_url:
            db_size_display = "In-memory"
        else:
            raw_path = db_url.replace("sqlite:////", "/").replace("sqlite:///", "")
            p = Path(raw_path)
            if p.is_file():
                db_size_display = _format_bytes(p.stat().st_size)

    upload_root = Path(settings.upload_dir)
    upload_files = 0
    upload_bytes = 0
    if upload_root.is_dir():
        for f in upload_root.rglob("*"):
            if f.is_file():
                upload_files += 1
                upload_bytes += f.stat().st_size

    sk = (settings.secret_key or "").strip()
    secret_ok = sk.lower() not in _WEAK_SECRET_KEYS and len(sk) >= 32

    app_env = (settings.app_env or "dev").strip().lower()
    is_prod = app_env in ("prod", "production")

    return {
        "db_engine": db_engine,
        "db_ping_ms": db_ping_ms,
        "db_size": db_size_display,
        "upload_files": upload_files,
        "upload_size": _format_bytes(upload_bytes),
        "app_env": app_env,
        "env_kind": "ok" if is_prod else "warn",
        "secret_label": "Strong (32+ chars)" if secret_ok else "Default / weak",
        "secret_kind": "ok" if secret_ok else "warn",
        "public_url_label": "Configured" if (settings.public_base_url or "").strip() else "Auto LAN IP",
        "public_url_kind": "ok" if (settings.public_base_url or "").strip() else "off",
        "ocr_label": "Configured" if settings.ocr_enabled else "Off",
        "ocr_kind": "ok" if settings.ocr_enabled else "off",
        "smtp_label": "Configured" if settings.smtp_enabled else "Dev Mode",
        "smtp_kind": "ok" if settings.smtp_enabled else "warn",
    }


def _record_audit(
    db: Session,
    *,
    admin_user: User,
    request: Request,
    action: str,
    target_type: str | None = None,
    target_id: int | None = None,
) -> None:
    db.add(
        AdminAuditLog(
            admin_user_id=admin_user.id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            ip_address=client_ip(request)[:64],
        )
    )
    db.commit()


@router.get("", response_class=HTMLResponse)
def admin_dashboard(
    request: Request,
    q: str = Query(default="", max_length=120),
    range: str = Query(default="all", alias="range"),
    user_page: int = Query(default=1, ge=1),
    audit_page: int = Query(default=1, ge=1),
    audit_action: str = Query(default="", max_length=80),
    audit_q: str = Query(default="", max_length=120),
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
) -> HTMLResponse:
    search = q.strip()
    search_like = f"%{search}%"
    audit_action_clean = audit_action.strip()
    audit_q_clean = audit_q.strip()

    range_key = range.strip().lower()
    if range_key not in ("7d", "30d", "90d", "all"):
        range_key = "all"

    now_utc = datetime.now(timezone.utc)
    days = _RANGE_DAYS.get(range_key)
    cutoff_dt = (now_utc - timedelta(days=days)) if days else None
    prev_cutoff_dt = (now_utc - timedelta(days=days * 2)) if days else None

    # Core aggregate KPIs
    total_users = int(db.execute(select(func.count(User.id))).scalar_one() or 0)
    active_users = int(
        db.execute(select(func.count(User.id)).where(User.is_active.is_(True))).scalar_one() or 0
    )
    total_trips = int(db.execute(select(func.count(Trip.id))).scalar_one() or 0)

    all_user_dates = [_to_utc(d) for d in db.execute(select(User.created_at)).scalars().all()]
    all_exp_rows = db.execute(
        select(
            Expense.payer_id,
            Expense.trip_id,
            Expense.occurred_at,
            Expense.created_at,
            Expense.category,
            Expense.amount_base,
            Trip.base_currency,
        ).join(Trip, Trip.id == Expense.trip_id)
    ).all()

    if cutoff_dt is not None and prev_cutoff_dt is not None:
        scoped_user_dates = [d for d in all_user_dates if d is not None and d >= cutoff_dt]
        prev_user_count = sum(1 for d in all_user_dates if d is not None and prev_cutoff_dt <= d < cutoff_dt)
        scoped_exp_rows = [
            row for row in all_exp_rows
            if (_to_utc(row.occurred_at or row.created_at) or cutoff_dt) >= cutoff_dt
        ]
        prev_exp_count = sum(
            1 for row in all_exp_rows
            if (dt := _to_utc(row.occurred_at or row.created_at)) is not None and prev_cutoff_dt <= dt < cutoff_dt
        )
    else:
        scoped_user_dates = [d for d in all_user_dates if d is not None]
        prev_user_count = 0
        scoped_exp_rows = list(all_exp_rows)
        prev_exp_count = 0

    period_user_count = len(scoped_user_dates)
    total_expenses = len(scoped_exp_rows)
    user_delta = _period_delta_label(period_user_count, prev_user_count, range_key)
    expense_delta = _period_delta_label(total_expenses, prev_exp_count, range_key)

    # #5 Anonymized Retention & Engagement Metrics (DAU / WAU / MAU + activation)
    d1, d7, d30 = now_utc - timedelta(days=1), now_utc - timedelta(days=7), now_utc - timedelta(days=30)
    dau_users, wau_users, mau_users = set(), set(), set()
    active_trip_ids = set()
    for row in all_exp_rows:
        active_trip_ids.add(row.trip_id)
        dt = _to_utc(row.created_at or row.occurred_at)
        if dt is None:
            continue
        if dt >= d30:
            mau_users.add(row.payer_id)
        if dt >= d7:
            wau_users.add(row.payer_id)
        if dt >= d1:
            dau_users.add(row.payer_id)

    users_in_trips = int(
        db.execute(select(func.count(func.distinct(TripMember.user_id)))).scalar_one() or 0
    )
    activation_pct = int(round((users_in_trips / total_users) * 100.0)) if total_users > 0 else 0
    avg_exp_per_trip = round(len(all_exp_rows) / len(active_trip_ids), 1) if active_trip_ids else 0.0
    engagement = {
        "dau": len(dau_users),
        "wau": len(wau_users),
        "mau": len(mau_users),
        "activation_pct": activation_pct,
        "users_in_trips": users_in_trips,
        "avg_exp_per_trip": avg_exp_per_trip,
    }

    # Currency-safe volume totals
    vol_totals: dict[str, Decimal] = {}
    for row in scoped_exp_rows:
        cur = (row.base_currency or "INR").upper()
        vol_totals[cur] = vol_totals.get(cur, Decimal("0.00")) + Decimal(str(row.amount_base or 0))
    volume_by_currency = [
        {"currency": cur, "amount": f"{amt:,.2f}"}
        for cur, amt in sorted(vol_totals.items())
    ]

    # Filtered & paginated users — NEVER select or expose password_hash or tokens
    user_filter = (
        or_(User.full_name.ilike(search_like), User.email.ilike(search_like))
        if search
        else None
    )
    user_count_stmt = select(func.count(User.id))
    user_rows_stmt = select(
        User.id,
        User.email,
        User.full_name,
        User.role,
        User.is_active,
        User.totp_secret.is_not(None).label("has_2fa"),
    )
    if user_filter is not None:
        user_count_stmt = user_count_stmt.where(user_filter)
        user_rows_stmt = user_rows_stmt.where(user_filter)

    filtered_user_count = int(db.execute(user_count_stmt).scalar_one() or 0)
    user_pages = max(1, (filtered_user_count + _PAGE_SIZE - 1) // _PAGE_SIZE)
    user_page = min(user_page, user_pages)
    user_rows_raw = db.execute(
        user_rows_stmt.order_by(desc(User.id))
        .limit(_PAGE_SIZE)
        .offset((user_page - 1) * _PAGE_SIZE)
    ).all()
    page_user_ids = [u.id for u in user_rows_raw]
    trip_counts_by_user = (
        dict(
            db.execute(
                select(TripMember.user_id, func.count(TripMember.trip_id))
                .where(TripMember.user_id.in_(page_user_ids))
                .group_by(TripMember.user_id)
            ).all()
        )
        if page_user_ids
        else {}
    )
    users = [
        {
            "id": u.id,
            "email": u.email,
            "full_name": u.full_name,
            "role": u.role,
            "is_active": bool(u.is_active),
            "has_2fa": bool(u.has_2fa),
            "trip_count": int(trip_counts_by_user.get(u.id, 0)),
        }
        for u in user_rows_raw
    ]

    # Record view BEFORE reading audit rows so the admin sees this access immediately
    _record_audit(
        db,
        admin_user=current_admin,
        request=request,
        action="view_dashboard",
        target_type="dashboard",
        target_id=None,
    )

    # #4 Filtered & paginated Audit Log
    distinct_actions = sorted(
        a for a in db.execute(select(func.distinct(AdminAuditLog.action))).scalars().all() if a
    )
    audit_count_stmt = (
        select(func.count(AdminAuditLog.id))
        .join(User, User.id == AdminAuditLog.admin_user_id)
    )
    audit_rows_stmt = (
        select(
            AdminAuditLog.id,
            AdminAuditLog.action,
            AdminAuditLog.target_type,
            AdminAuditLog.target_id,
            AdminAuditLog.ip_address,
            AdminAuditLog.created_at,
            User.email.label("admin_email"),
        )
        .join(User, User.id == AdminAuditLog.admin_user_id)
    )
    if audit_action_clean:
        audit_count_stmt = audit_count_stmt.where(AdminAuditLog.action == audit_action_clean)
        audit_rows_stmt = audit_rows_stmt.where(AdminAuditLog.action == audit_action_clean)
    if audit_q_clean:
        aq_like = f"%{audit_q_clean}%"
        flt = or_(User.email.ilike(aq_like), AdminAuditLog.ip_address.ilike(aq_like))
        audit_count_stmt = audit_count_stmt.where(flt)
        audit_rows_stmt = audit_rows_stmt.where(flt)

    total_audit = int(db.execute(audit_count_stmt).scalar_one() or 0)
    audit_pages = max(1, (total_audit + _PAGE_SIZE - 1) // _PAGE_SIZE)
    audit_page = min(audit_page, audit_pages)
    audit_raw = db.execute(
        audit_rows_stmt.order_by(desc(AdminAuditLog.id))
        .limit(_PAGE_SIZE)
        .offset((audit_page - 1) * _PAGE_SIZE)
    ).all()
    audit_logs = [
        {
            "id": a.id,
            "admin_email": a.admin_email,
            "action": a.action,
            "target_type": a.target_type or "—",
            "target_id": a.target_id if a.target_id is not None else "—",
            "ip_address": a.ip_address or "—",
            "created_label": a.created_at.strftime("%d %b %Y %H:%M:%S") if a.created_at else "—",
        }
        for a in audit_raw
    ]

    # Analytics Charts
    disabled_users = max(total_users - active_users, 0)
    super_admin_count = int(
        db.execute(select(func.count(User.id)).where(User.role == "super_admin")).scalar_one() or 0
    )
    regular_user_count = max(total_users - super_admin_count, 0)
    active_pct = int(round((active_users / total_users) * 100.0)) if total_users > 0 else 0
    admin_pct = int(round((super_admin_count / total_users) * 100.0)) if total_users > 0 else 0

    signup_counts: Counter = Counter()
    for dt in scoped_user_dates:
        if dt is not None:
            signup_counts[dt.date()] += 1
    signup_chart = None
    if signup_counts:
        s_days = sorted(signup_counts.keys())
        vb_w, vb_h = 460.0, 155.0
        pad_l, pad_r, pad_t, pad_b = 34.0, 16.0, 16.0, 26.0
        plot_w = vb_w - pad_l - pad_r
        plot_h = vb_h - pad_t - pad_b
        base_y = pad_t + plot_h
        running = 0
        raw_pts = []
        for idx, d in enumerate(s_days):
            running += signup_counts[d]
            x = pad_l + (plot_w * (idx / (len(s_days) - 1)) if len(s_days) > 1 else plot_w)
            raw_pts.append((d, running, signup_counts[d], x))
        max_u = max(running, 1) * 1.15
        pts = [
            {
                "x": round(x, 1),
                "y": round(base_y - (run_total / max_u) * plot_h, 1),
                "label": f"{d.day} {d.strftime('%b')}",
                "total": run_total,
                "day_count": day_ct,
            }
            for d, run_total, day_ct, x in raw_pts
        ]
        coords = [(round(pad_l, 1), round(base_y, 1)), (pts[0]["x"], pts[0]["y"])] if len(pts) == 1 else [(p["x"], p["y"]) for p in pts]
        line_path = " ".join(f"{'M' if i == 0 else 'L'} {c[0]} {c[1]}" for i, c in enumerate(coords))
        area_path = f"{line_path} L {coords[-1][0]} {round(base_y, 1)} L {coords[0][0]} {round(base_y, 1)} Z"
        signup_chart = {
            "points": pts,
            "line_path": line_path,
            "area_path": area_path,
            "pad_l": round(pad_l, 1),
            "right_x": round(vb_w - pad_r, 1),
            "top_y": round(pad_t, 1),
            "base_y": round(base_y, 1),
            "max_label": str(running),
        }

    exp_day_counts: Counter = Counter()
    cat_counts: Counter = Counter()
    for row in scoped_exp_rows:
        dt = _to_utc(row.occurred_at or row.created_at)
        if dt is not None:
            exp_day_counts[dt.date()] += 1
        cat_counts[(row.category or "other").strip().lower()] += 1

    activity_days = sorted(exp_day_counts.keys())[-12:]
    max_day_ct = max((exp_day_counts[d] for d in activity_days), default=0)
    expense_activity_bars = [
        {
            "label": f"{d.day} {d.strftime('%b')}",
            "count": exp_day_counts[d],
            "height_pct": max(int(round(exp_day_counts[d] / max_day_ct * 100.0)), 8) if max_day_ct > 0 else 0,
        }
        for d in activity_days
    ]

    cat_palette = {
        "food": "#2dd4bf",
        "transport": "#38bdf8",
        "stay": "#a78bfa",
        "activity": "#fbbf24",
        "general": "#34d399",
        "other": "#fb7185",
    }
    fallback_colors = ["#94a3b8", "#f472b6", "#818cf8"]
    donut_r = 62.0
    donut_circ = 2.0 * math.pi * donut_r
    running_off = 0.0
    category_mix = []
    for idx, (cat, ct) in enumerate(cat_counts.most_common()):
        pct_f = (ct / total_expenses * 100.0) if total_expenses > 0 else 0.0
        dash = (pct_f / 100.0) * donut_circ
        category_mix.append({
            "name": cat.capitalize(),
            "count": ct,
            "pct_label": f"{pct_f:.1f}%",
            "color": cat_palette.get(cat, fallback_colors[idx % len(fallback_colors)]),
            "dash_len": round(dash, 2),
            "dash_offset": round(-running_off, 2),
        })
        running_off += dash

    return templates.TemplateResponse(
        request=request,
        name="admin/dashboard.html",
        context={
            "title": "Super Admin Control Plane",
            "current_admin": {
                "id": current_admin.id,
                "email": current_admin.email,
                "full_name": current_admin.full_name,
                "has_2fa": bool(current_admin.totp_secret),
            },
            "search": search,
            "range_key": range_key,
            "kpis": {
                "total_users": total_users,
                "active_users": active_users,
                "period_user_count": period_user_count,
                "user_delta": user_delta,
                "expense_delta": expense_delta,
                "disabled_users": disabled_users,
                "super_admin_count": super_admin_count,
                "regular_user_count": regular_user_count,
                "active_pct": active_pct,
                "admin_pct": admin_pct,
                "total_trips": total_trips,
                "total_expenses": total_expenses,
                "volume_by_currency": volume_by_currency,
            },
            "engagement": engagement,
            "site_banner": get_site_banner(db) or "",
            "telemetry": get_telemetry_snapshot(),
            "signup_chart": signup_chart,
            "expense_activity_bars": expense_activity_bars,
            "category_mix": category_mix,
            "donut_circ": round(donut_circ, 2),
            "users": users,
            "user_page": user_page,
            "user_pages": user_pages,
            "filtered_user_count": filtered_user_count,
            "audit_logs": audit_logs,
            "audit_page": audit_page,
            "audit_pages": audit_pages,
            "total_audit": total_audit,
            "audit_action": audit_action_clean,
            "audit_q": audit_q_clean,
            "distinct_actions": distinct_actions,
            "system_health": _collect_system_health(db),
        },
    )


@router.get("/audit.csv")
def admin_export_audit_csv(
    request: Request,
    audit_action: str = Query(default="", max_length=80),
    audit_q: str = Query(default="", max_length=120),
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
) -> StreamingResponse:
    """Export ONLY the immutable admin audit log (never user trip/expense data)."""
    _record_audit(
        db,
        admin_user=current_admin,
        request=request,
        action="export_audit_csv",
        target_type="audit_log",
        target_id=None,
    )

    stmt = (
        select(
            AdminAuditLog.id,
            User.email.label("admin_email"),
            AdminAuditLog.action,
            AdminAuditLog.target_type,
            AdminAuditLog.target_id,
            AdminAuditLog.ip_address,
            AdminAuditLog.created_at,
        )
        .join(User, User.id == AdminAuditLog.admin_user_id)
        .order_by(desc(AdminAuditLog.id))
    )
    if audit_action.strip():
        stmt = stmt.where(AdminAuditLog.action == audit_action.strip())
    if audit_q.strip():
        aq_like = f"%{audit_q.strip()}%"
        stmt = stmt.where(or_(User.email.ilike(aq_like), AdminAuditLog.ip_address.ilike(aq_like)))

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Admin Email", "Action", "Target Type", "Target ID", "IP Address", "Timestamp"])
    for a in db.execute(stmt).all():
        writer.writerow([
            a.id,
            a.admin_email,
            a.action,
            a.target_type or "",
            a.target_id if a.target_id is not None else "",
            a.ip_address or "",
            a.created_at.isoformat() if a.created_at else "",
        ])

    return StreamingResponse(
        iter([("\ufeff" + buf.getvalue()).encode("utf-8")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="travelexpense-audit-log.csv"'},
    )


@router.post("/banner")
def admin_update_banner(
    request: Request,
    message: str = Form(""),
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
) -> RedirectResponse:
    cleaned = set_site_banner(db, message)
    _record_audit(
        db,
        admin_user=current_admin,
        request=request,
        action="update_banner" if cleaned else "clear_banner",
        target_type="site_setting",
        target_id=None,
    )
    notice = "Site banner updated." if cleaned else "Site banner cleared."
    return RedirectResponse(url=f"/admin?notice={quote(notice, safe='')}", status_code=303)


@router.post("/2fa/setup")
def admin_2fa_setup(
    request: Request,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
) -> JSONResponse:
    secret = generate_totp_secret()
    uri = totp_provisioning_uri(secret, current_admin.email)
    return JSONResponse(content={"secret": secret, "uri": uri})


@router.post("/2fa/enable", response_model=None)
def admin_2fa_enable(
    request: Request,
    secret: str = Form(...),
    code: str = Form(...),
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
) -> RedirectResponse | JSONResponse:
    clean_secret = secret.strip().replace(" ", "").upper()
    if len(clean_secret) < 16 or not verify_totp_code(clean_secret, code):
        msg = "Invalid 6-digit authenticator code. Please try again."
        if "application/json" in request.headers.get("accept", "").lower():
            return JSONResponse(status_code=400, content={"detail": msg})
        return RedirectResponse(url=f"/admin?notice={quote(msg, safe='')}", status_code=303)

    current_admin.totp_secret = clean_secret
    db.commit()
    _record_audit(
        db,
        admin_user=current_admin,
        request=request,
        action="enable_2fa",
        target_type="user",
        target_id=current_admin.id,
    )
    msg = "Two-factor authentication (2FA) enabled for your admin account."
    if "application/json" in request.headers.get("accept", "").lower():
        return JSONResponse(content={"has_2fa": True})
    return RedirectResponse(url=f"/admin?notice={quote(msg, safe='')}", status_code=303)


@router.post("/2fa/disable", response_model=None)
def admin_2fa_disable(
    request: Request,
    code: str = Form(...),
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
) -> RedirectResponse | JSONResponse:
    if not current_admin.totp_secret:
        return RedirectResponse(url="/admin", status_code=303)
    if not verify_totp_code(current_admin.totp_secret, code):
        msg = "Invalid 6-digit code; 2FA was not disabled."
        if "application/json" in request.headers.get("accept", "").lower():
            return JSONResponse(status_code=400, content={"detail": msg})
        return RedirectResponse(url=f"/admin?notice={quote(msg, safe='')}", status_code=303)

    current_admin.totp_secret = None
    db.commit()
    _record_audit(
        db,
        admin_user=current_admin,
        request=request,
        action="disable_2fa",
        target_type="user",
        target_id=current_admin.id,
    )
    msg = "Two-factor authentication (2FA) disabled."
    if "application/json" in request.headers.get("accept", "").lower():
        return JSONResponse(content={"has_2fa": False})
    return RedirectResponse(url=f"/admin?notice={quote(msg, safe='')}", status_code=303)


@router.post("/users/{user_id}/toggle-active", response_model=None)
def admin_toggle_user_active(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
) -> RedirectResponse | JSONResponse:
    if user_id == current_admin.id:
        raise HTTPException(status_code=400, detail="You cannot disable your own super admin account.")

    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")

    target.is_active = not bool(target.is_active)
    action = "enable_user" if target.is_active else "disable_user"
    db.commit()

    _record_audit(
        db,
        admin_user=current_admin,
        request=request,
        action=action,
        target_type="user",
        target_id=target.id,
    )

    if "application/json" in request.headers.get("accept", "").lower():
        return JSONResponse(content={"user_id": target.id, "is_active": target.is_active})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/users/{user_id}/send-reset", response_model=None)
def admin_trigger_password_reset(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
) -> RedirectResponse | JSONResponse:
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")

    settings = get_settings()
    token = create_password_reset_token(target.id, target.password_hash)
    base = (settings.public_base_url or "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    reset_url = f"{base}/auth/reset/{token}"
    emailed = send_password_reset_email(target.email, reset_url)

    _record_audit(
        db,
        admin_user=current_admin,
        request=request,
        action="trigger_password_reset",
        target_type="user",
        target_id=target.id,
    )

    is_prod = (settings.app_env or "dev").strip().lower() in ("prod", "production")
    expose_dev_url = (not emailed) and (not is_prod)

    if "application/json" in request.headers.get("accept", "").lower():
        payload: dict[str, object] = {
            "user_id": target.id,
            "email": target.email,
            "emailed": emailed,
        }
        if expose_dev_url:
            payload["reset_url"] = reset_url
        return JSONResponse(content=payload)

    if emailed:
        msg = f"Password reset email sent to {target.email}."
        return RedirectResponse(url=f"/admin?notice={quote(msg, safe='')}", status_code=303)
    if expose_dev_url:
        msg = f"Reset link generated for {target.email} (valid 30 min)."
        return RedirectResponse(
            url=f"/admin?notice={quote(msg, safe='')}&reset_link={quote(reset_url, safe='')}",
            status_code=303,
        )
    msg = f"SMTP is not configured; reset email could not be sent to {target.email}."
    return RedirectResponse(url=f"/admin?notice={quote(msg, safe='')}", status_code=303)
