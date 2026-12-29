import re
import socket
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.core.banner import get_site_banner
from app.core.security import create_trip_invite_token, read_trip_invite_token
from app.database import get_db
from app.models import Expense, ExpenseSplit, MemberRole, Receipt, SplitType, Trip, TripMember, User
from app.routes.auth import get_current_user, require_user
from app.services.email import send_trip_invite_email
from app.services.settler import calculate_net_balances, simplify_debts
from app.services.splitter import split_equal

router = APIRouter(prefix="/trips", tags=["trips"])
templates = Jinja2Templates(directory="app/templates")

_CURRENCY_SYMBOLS = {
    "INR": "₹",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
}


def _format_money(amount: Decimal, currency: str) -> str:
    code = currency.upper()
    symbol = _CURRENCY_SYMBOLS.get(code)
    value = f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"
    return f"{symbol}{value}" if symbol else f"{code} {value}"


def compute_budget_status(total_spent: Decimal, budget: Decimal, currency: str) -> dict:
    budget_left = budget - total_spent
    has_budget = budget > Decimal("0.00")
    over_budget = has_budget and budget_left < Decimal("0.00")
    budget_pct = int(round((total_spent / budget) * 100)) if has_budget else 0
    budget_bar_pct = min(max(budget_pct, 0), 100)

    if over_budget:
        alert_level = "over"
        alert_message = f"Over budget by {_format_money(-budget_left, currency)} ({budget_pct}% used)"
    elif has_budget and budget_pct >= 85:
        alert_level = "warn"
        alert_message = f"Approaching budget limit — {_format_money(budget_left, currency)} left ({budget_pct}% used)"
    else:
        alert_level = "ok"
        alert_message = None

    return {
        "has_budget": has_budget,
        "budget_left": budget_left,
        "budget_display": _format_money(budget, currency),
        "budget_left_display": _format_money(budget_left, currency),
        "over_budget": over_budget,
        "budget_pct": budget_pct,
        "budget_bar_pct": budget_bar_pct,
        "budget_alert_level": alert_level,
        "budget_alert_message": alert_message,
    }


def _detect_lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            return ip if ip and not ip.startswith("127.") else None
    except OSError:
        return None


def build_invite_url(request: Request, token: str) -> tuple[str, bool]:
    """
    Returns (invite_url, is_lan_only).
    Uses PUBLIC_BASE_URL when configured, otherwise swaps localhost/127.0.0.1
    for this machine's LAN IP so other devices on the same Wi-Fi can open it.
    """
    settings = get_settings()
    if settings.public_base_url:
        base = settings.public_base_url.strip().rstrip("/")
        return f"{base}/trips/join/{token}", False

    raw_url = str(request.url_for("join_trip_page", token=token))
    host = (request.url.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        lan_ip = _detect_lan_ip()
        if lan_ip:
            port = request.url.port
            netloc = f"{lan_ip}:{port}" if port else lan_ip
            return f"{request.url.scheme}://{netloc}/trips/join/{token}", True
    return raw_url, host.startswith(("10.", "192.168.", "172."))


def _format_date_range(start: date, end: date) -> str:
    if start.year == end.year:
        return f"{start.strftime('%b')} {start.day} – {end.strftime('%b')} {end.day}, {end.year}"
    return f"{start.strftime('%b')} {start.day}, {start.year} – {end.strftime('%b')} {end.day}, {end.year}"


@router.get("", response_class=HTMLResponse, response_model=None)
def list_trips(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> HTMLResponse | RedirectResponse:
    if current_user is None:
        return RedirectResponse(url="/auth/login", status_code=303)

    trip_ids = list(
        db.execute(
            select(TripMember.trip_id).where(TripMember.user_id == current_user.id)
        ).scalars()
    )
    trips = (
        list(
            db.execute(
                select(Trip)
                .where(Trip.id.in_(trip_ids))
                .options(selectinload(Trip.members).selectinload(TripMember.user))
                .order_by(Trip.created_at.desc(), Trip.id.desc())
            ).scalars()
        )
        if trip_ids
        else []
    )
    trip_ids = [t.id for t in trips]

    spent_rows: dict[int, Decimal] = {}
    member_counts: dict[int, int] = {}
    if trip_ids:
        spent_rows = {
            tid: Decimal(str(total))
            for tid, total in db.execute(
                select(Expense.trip_id, func.coalesce(func.sum(Expense.amount_base), 0))
                .where(Expense.trip_id.in_(trip_ids))
                .group_by(Expense.trip_id)
            ).all()
        }
        member_counts = {
            tid: int(cnt)
            for tid, cnt in db.execute(
                select(TripMember.trip_id, func.count(TripMember.user_id))
                .where(TripMember.trip_id.in_(trip_ids))
                .group_by(TripMember.trip_id)
            ).all()
        }

    users = list(db.execute(select(User).order_by(User.id)).scalars())
    today = date.today()

    trip_cards = []
    cards = []
    for trip in trips:
        spent = spent_rows.get(trip.id, Decimal("0.00"))
        budget = trip.budget_amount or Decimal("0.00")
        pct = int(round((spent / budget) * 100)) if budget > Decimal("0.00") else 0
        bar_pct = min(max(pct, 0), 100)
        member_count = member_counts.get(trip.id, len(trip.members) or 1)

        if today < trip.start_date:
            status = "Upcoming"
            status_kind = "upcoming"
        elif today > trip.end_date:
            status = "Completed"
            status_kind = "completed"
        else:
            status = "Active"
            status_kind = "active"

        user_role = None
        membership = next((m for m in trip.members if m.user_id == current_user.id), None)
        if membership is not None:
            user_role = membership.role.value.capitalize()

        member_initials = [
            (m.user.full_name.strip()[:2] if m.user and m.user.full_name else "?")
            for m in trip.members[:3]
        ]
        members_preview = [
            {
                "user_id": m.user_id,
                "name": m.user.full_name if m.user else f"User {m.user_id}",
                "initials": (
                    (m.user.full_name.strip().split()[0][0] + m.user.full_name.strip().split()[1][0]).upper()
                    if m.user and m.user.full_name and len(m.user.full_name.strip().split()) >= 2
                    else (m.user.full_name.strip()[:2].upper() if m.user and m.user.full_name else "?")
                ),
                "has_avatar": bool(m.user and m.user.avatar_key),
            }
            for m in trip.members[:3]
        ]

        trip_cards.append(
            {
                "trip": trip,
                "date_range": _format_date_range(trip.start_date, trip.end_date),
                "member_count": member_count,
                "member_initials": member_initials,
                "user_role": user_role,
                "spent_display": _format_money(spent, trip.base_currency),
                "budget_display": _format_money(budget, trip.base_currency),
                "pct": pct,
                "bar_pct": bar_pct,
                "over_budget": budget > Decimal("0.00") and spent > budget,
                "status": status,
                "status_kind": status_kind,
            }
        )
        cards.append(
            {
                "trip": trip,
                "spent": float(spent),
                "budget": float(budget),
                "pct": bar_pct,
                "members": member_count,
                "members_preview": members_preview,
            }
        )

    # Portfolio storytelling summary & visual Spend vs Budget bars
    portfolio_bars = []
    max_bar_val = max((max(c["spent"], c["budget"]) for c in cards), default=0.0)
    currency_totals: dict[str, dict[str, Decimal]] = {}
    top_trip_card = None
    for tc, c in zip(trip_cards, cards):
        cur = (c["trip"].base_currency or "INR").upper()
        bucket = currency_totals.setdefault(cur, {"spent": Decimal("0.00"), "budget": Decimal("0.00")})
        bucket["spent"] += Decimal(str(round(c["spent"], 2)))
        bucket["budget"] += Decimal(str(round(c["budget"], 2)))
        if top_trip_card is None or c["spent"] > top_trip_card["spent"]:
            top_trip_card = {"title": c["trip"].title, "spent": c["spent"], "spent_display": tc["spent_display"]}

        s_pct = int(round((c["spent"] / max_bar_val) * 100.0)) if max_bar_val > 0 else 0
        b_pct = int(round((c["budget"] / max_bar_val) * 100.0)) if max_bar_val > 0 else 0
        portfolio_bars.append(
            {
                "trip_id": c["trip"].id,
                "title": c["trip"].title,
                "currency": cur,
                "spent_display": tc["spent_display"],
                "budget_display": tc["budget_display"],
                "used_pct": tc["pct"],
                "spent_bar_pct": max(s_pct, 2) if c["spent"] > 0 else 0,
                "budget_bar_pct": max(b_pct, 2) if c["budget"] > 0 else 0,
                "status_kind": "over" if tc["over_budget"] else ("warn" if tc["pct"] >= 85 else "ok"),
            }
        )
    portfolio_bars.sort(key=lambda b: b["spent_bar_pct"], reverse=True)

    portfolio_currencies = [
        {
            "currency": cur,
            "spent_display": _format_money(vals["spent"], cur),
            "budget_display": _format_money(vals["budget"], cur),
        }
        for cur, vals in sorted(currency_totals.items())
    ]

    return templates.TemplateResponse(
        request=request,
        name="trips_index.html",
        context={
            "title": "Trips",
            "trips": trips,
            "trip_cards": trip_cards,
            "cards": cards,
            "total_budget": sum(c["budget"] for c in cards),
            "total_spent": sum(c["spent"] for c in cards),
            "portfolio_bars": portfolio_bars,
            "portfolio_currencies": portfolio_currencies,
            "top_trip": top_trip_card if top_trip_card and top_trip_card["spent"] > 0 else None,
            "users": users,
            "current_user": current_user,
            "site_banner": get_site_banner(db),
        },
    )


@router.post("")
def create_trip(
    title: str = Form(...),
    base_currency: str = Form("INR"),
    start_date: date = Form(...),
    end_date: date = Form(...),
    budget_amount: Decimal = Form(Decimal("0.00")),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    clean_title = title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Trip title cannot be empty.")
    if len(clean_title) > 120:
        raise HTTPException(status_code=400, detail="Trip title must be 120 characters or fewer.")
    clean_currency = (base_currency or "").strip().upper()
    if len(clean_currency) != 3 or not clean_currency.isalpha():
        raise HTTPException(status_code=400, detail="Base currency must be a 3-letter ISO code.")
    if end_date < start_date:
        raise HTTPException(status_code=400, detail="End date cannot be before start date.")
    if budget_amount < Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Budget cannot be negative.")

    trip = Trip(
        title=clean_title,
        base_currency=clean_currency,
        start_date=start_date,
        end_date=end_date,
        budget_amount=budget_amount.quantize(Decimal("0.01")),
    )
    db.add(trip)
    db.flush()

    db.add(TripMember(trip_id=trip.id, user_id=current_user.id, role=MemberRole.OWNER))
    db.commit()
    return RedirectResponse(url=f"/trips/{trip.id}", status_code=303)


@router.post("/{trip_id}/members", response_model=None)
def add_member(
    trip_id: int,
    request: Request,
    full_name: str = Form(...),
    email: str | None = Form(None),
    role: MemberRole = Form(MemberRole.EDITOR),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id, require_editor=True)
    actor = next((m for m in trip.members if m.user_id == current_user.id), None)
    if role == MemberRole.OWNER and (actor is None or actor.role != MemberRole.OWNER):
        raise HTTPException(status_code=403, detail="Only the trip owner can assign owner role")

    clean_name = full_name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Member name is required")
    if len(clean_name) > 120:
        raise HTTPException(status_code=400, detail="Member name must be 120 characters or fewer.")

    clean_email = (email or "").strip().lower()
    if clean_email and ("@" not in clean_email or "." not in clean_email.split("@")[-1]):
        return _member_error_or_redirect(request, trip_id, "Please enter a valid member email address.")
    if not clean_email:
        slug = re.sub(r"[^a-z0-9]+", "-", clean_name.lower()).strip("-") or "member"
        clean_email = f"{slug}@trip-{trip_id}.local"

    user = db.execute(select(User).where(User.email == clean_email)).scalar_one_or_none()
    if user is None:
        user = User(email=clean_email, full_name=clean_name, home_currency=trip.base_currency.upper())
        db.add(user)
        db.flush()

    existing_member = db.execute(
        select(TripMember).where(TripMember.trip_id == trip_id, TripMember.user_id == user.id)
    ).scalar_one_or_none()
    if existing_member is None:
        db.add(TripMember(trip_id=trip_id, user_id=user.id, role=role))
        db.commit()

    return RedirectResponse(url=f"/trips/{trip_id}", status_code=303)


@router.get("/join/{token}", response_class=HTMLResponse, name="join_trip_page")
def join_trip_page(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
) -> HTMLResponse:
    parsed = read_trip_invite_token(token)
    if parsed is None:
        return templates.TemplateResponse(
            request=request,
            name="trip_invite.html",
            context={"title": "Invalid Invite", "error": "This invite link is invalid or has expired."},
            status_code=400,
        )

    trip_id, role_str = parsed
    trip = db.execute(
        select(Trip).options(selectinload(Trip.members)).where(Trip.id == trip_id)
    ).scalar_one_or_none()
    if trip is None:
        return templates.TemplateResponse(
            request=request,
            name="trip_invite.html",
            context={"title": "Trip Not Found", "error": "This trip no longer exists."},
            status_code=404,
        )

    already_member = (
        current_user is not None
        and any(m.user_id == current_user.id for m in trip.members)
    )
    return templates.TemplateResponse(
        request=request,
        name="trip_invite.html",
        context={
            "title": f"Join {trip.title}",
            "trip": trip,
            "date_range": _format_date_range(trip.start_date, trip.end_date),
            "role_label": role_str.capitalize(),
            "member_count": len(trip.members),
            "token": token,
            "current_user": current_user,
            "already_member": already_member,
            "error": None,
        },
    )


@router.post("/join/{token}")
def join_trip_accept(
    token: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    parsed = read_trip_invite_token(token)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Invite link is invalid or has expired.")

    trip_id, role_str = parsed
    trip = db.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(status_code=404, detail="Trip not found")

    existing = db.execute(
        select(TripMember).where(
            TripMember.trip_id == trip_id,
            TripMember.user_id == current_user.id,
        )
    ).scalar_one_or_none()
    if existing is None:
        role_enum = MemberRole.VIEWER if role_str == "viewer" else MemberRole.EDITOR
        db.add(TripMember(trip_id=trip_id, user_id=current_user.id, role=role_enum))
        db.commit()

    return RedirectResponse(url=f"/trips/{trip_id}", status_code=303)


@router.get("/{trip_id}", response_class=HTMLResponse)
def trip_detail(
    trip_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id)

    member_ids = [m.user_id for m in trip.members]
    user_names = {
        m.user_id: (m.user.full_name if m.user else f"User {m.user_id}")
        for m in trip.members
    }
    user_avatars = {
        m.user_id: bool(m.user and m.user.avatar_key)
        for m in trip.members
    }
    user_names.setdefault(current_user.id, current_user.full_name)
    user_avatars.setdefault(current_user.id, bool(current_user.avatar_key))
    member_names = dict(user_names)
    expense_tuples = [
        (e.payer_id, e.amount_base, {s.user_id: s.share_amount_base for s in e.splits})
        for e in trip.expenses
    ]
    settlement_tuples = [(s.from_user_id, s.to_user_id, s.amount_base) for s in trip.settlements]
    balances = calculate_net_balances(member_ids, expense_tuples, settlement_tuples)
    transfers = simplify_debts(balances)

    total_spent = sum((e.amount_base for e in trip.expenses), Decimal("0.00"))
    budget = trip.budget_amount or Decimal("0.00")
    budget_status = compute_budget_status(total_spent, budget, trip.base_currency)
    trip_days = max((trip.end_date - trip.start_date).days + 1, 1)
    daily_avg = (total_spent / Decimal(trip_days)).quantize(Decimal("0.01"))

    expense_ids = [e.id for e in trip.expenses]
    receipts_by_expense: dict[int, Receipt] = {}
    if expense_ids:
        for r in db.execute(select(Receipt).where(Receipt.expense_id.in_(expense_ids))).scalars():
            receipts_by_expense[r.expense_id] = r

    grouped: dict[date, list[Expense]] = {}
    for exp in sorted(trip.expenses, key=lambda item: (item.occurred_at or item.created_at, item.id), reverse=True):
        exp_dt = exp.occurred_at or exp.created_at
        exp_day = exp_dt.date() if exp_dt else trip.start_date
        grouped.setdefault(exp_day, []).append(exp)

    expense_days = []
    for day_date in sorted(grouped.keys(), reverse=True):
        day_num = (day_date - trip.start_date).days + 1
        label = f"Day {day_num} Expenses" if day_num >= 1 else "Pre-trip Expenses"
        expense_days.append(
            {
                "label": label,
                "date_label": f"{day_date.strftime('%b')} {day_date.day}",
                "expenses": grouped[day_date],
            }
        )

    currency_options = ["INR", "USD", "EUR", "GBP", "AED", "SGD", "THB", "JPY"]
    if trip.base_currency.upper() not in currency_options:
        currency_options.insert(0, trip.base_currency.upper())

    membership = next((m for m in trip.members if m.user_id == current_user.id), None)
    is_owner = membership is not None and membership.role == MemberRole.OWNER
    can_invite = membership is not None and membership.role in (MemberRole.OWNER, MemberRole.EDITOR)
    invite_url = None
    invite_is_lan = False
    if can_invite:
        invite_url, invite_is_lan = build_invite_url(
            request, create_trip_invite_token(trip.id, "editor")
        )

    return templates.TemplateResponse(
        request=request,
        name="trip_detail.html",
        context={
            "title": trip.title,
            "trip": trip,
            "current_user": current_user,
            "is_owner": is_owner,
            "invite_url": invite_url,
            "invite_is_lan": invite_is_lan,
            "trip_updated": request.query_params.get("updated") == "1",
            "has_expenses": len(trip.expenses) > 0,
            "date_range": _format_date_range(trip.start_date, trip.end_date),
            "total_spent": total_spent,
            "spent_display": _format_money(total_spent, trip.base_currency),
            "daily_avg": daily_avg,
            "daily_avg_display": _format_money(daily_avg, trip.base_currency),
            **budget_status,
            "currency_symbol": _CURRENCY_SYMBOLS.get(trip.base_currency.upper(), f"{trip.base_currency.upper()} "),
            "currency_options": currency_options,
            "user_names": user_names,
            "user_avatars": user_avatars,
            "member_names": member_names,
            "receipts_by_expense": receipts_by_expense,
            "expense_days": expense_days,
            "balances": balances,
            "transfers": transfers,
            "default_expense_date": date.today().isoformat(),
            "idempotency_key": str(uuid4()),
            "site_banner": get_site_banner(db),
        },
    )

def get_authorized_trip(db: Session, trip_id: int, user_id: int, *, require_editor: bool = False) -> Trip:
    trip = db.execute(
        select(Trip)
        .execution_options(populate_existing=True)
        .options(
            selectinload(Trip.members).selectinload(TripMember.user),
            selectinload(Trip.expenses).selectinload(Expense.splits),
            selectinload(Trip.settlements),
        )
        .where(Trip.id == trip_id)
    ).scalar_one_or_none()
    if trip is None:
        raise HTTPException(status_code=404, detail="Trip not found")

    member = next((m for m in trip.members if m.user_id == user_id), None)
    if member is None:
        raise HTTPException(status_code=403, detail="You are not a member of this trip")

    if require_editor and member.role == MemberRole.VIEWER:
        raise HTTPException(status_code=403, detail="Viewers cannot modify this trip")

    return trip


def require_trip_owner(db: Session, trip_id: int, user_id: int) -> Trip:
    trip = get_authorized_trip(db, trip_id, user_id)
    member = next((m for m in trip.members if m.user_id == user_id), None)
    if member is None or member.role != MemberRole.OWNER:
        raise HTTPException(status_code=403, detail="Only the trip owner can perform this action")
    return trip


@router.post("/{trip_id}/edit")
def edit_trip(
    trip_id: int,
    title: str = Form(...),
    start_date: date = Form(...),
    end_date: date = Form(...),
    budget_amount: Decimal = Form(Decimal("0.00")),
    base_currency: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    trip = require_trip_owner(db, trip_id, current_user.id)

    clean_title = title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Trip title cannot be empty.")
    if len(clean_title) > 120:
        raise HTTPException(status_code=400, detail="Trip title must be 120 characters or fewer.")
    if end_date < start_date:
        raise HTTPException(status_code=400, detail="End date cannot be before start date.")
    if budget_amount < Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Budget cannot be negative.")

    if base_currency:
        new_currency = base_currency.strip().upper()
        if len(new_currency) != 3 or not new_currency.isalpha():
            raise HTTPException(status_code=400, detail="Currency must be a 3-letter ISO code.")
        if new_currency != trip.base_currency.upper():
            if trip.expenses:
                raise HTTPException(
                    status_code=400,
                    detail="Base currency cannot be changed after expenses are logged.",
                )
            trip.base_currency = new_currency

    trip.title = clean_title
    trip.start_date = start_date
    trip.end_date = end_date
    trip.budget_amount = budget_amount.quantize(Decimal("0.01"))
    db.commit()

    return RedirectResponse(url=f"/trips/{trip.id}?updated=1", status_code=303)


@router.post("/{trip_id}/delete")
def delete_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    trip = require_trip_owner(db, trip_id, current_user.id)

    expense_ids = [e.id for e in trip.expenses]
    if expense_ids:
        receipts = list(
            db.execute(select(Receipt).where(Receipt.expense_id.in_(expense_ids))).scalars()
        )
        upload_root = Path(get_settings().upload_dir).resolve()
        for rec in receipts:
            target = (upload_root / rec.storage_key).resolve()
            if target.is_relative_to(upload_root) and target.is_file():
                target.unlink(missing_ok=True)
            db.delete(rec)

    db.delete(trip)
    db.commit()
    return RedirectResponse(url="/trips", status_code=303)


def _member_error_or_redirect(request: Request, trip_id: int, message: str, status_code: int = 400):
    accept = request.headers.get("accept", "").lower()
    if "text/html" in accept:
        return RedirectResponse(
            url=f"/trips/{trip_id}?member_error={quote(message, safe='')}#members",
            status_code=303,
        )
    raise HTTPException(status_code=status_code, detail=message)


@router.post("/{trip_id}/members/{member_user_id}/role", response_model=None)
def update_member_role(
    trip_id: int,
    member_user_id: int,
    request: Request,
    role: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    trip = require_trip_owner(db, trip_id, current_user.id)
    member = next((m for m in trip.members if m.user_id == member_user_id), None)
    if member is None:
        return _member_error_or_redirect(request, trip_id, "Member not found in this trip.", status_code=404)
    if member.role == MemberRole.OWNER:
        return _member_error_or_redirect(request, trip_id, "The trip owner's role cannot be changed.")

    clean_role = role.strip().lower()
    if clean_role not in ("editor", "viewer"):
        return _member_error_or_redirect(request, trip_id, "Role must be editor or viewer.")

    member.role = MemberRole.EDITOR if clean_role == "editor" else MemberRole.VIEWER
    db.commit()
    name = member.user.full_name if member.user else "Member"
    notice = f"{name} is now {clean_role.capitalize()}."
    return RedirectResponse(
        url=f"/trips/{trip_id}?member_notice={quote(notice, safe='')}#members",
        status_code=303,
    )


@router.post("/{trip_id}/members/{member_user_id}/remove", response_model=None)
def remove_member(
    trip_id: int,
    member_user_id: int,
    request: Request,
    force_resplit: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    trip = require_trip_owner(db, trip_id, current_user.id)
    member = next((m for m in trip.members if m.user_id == member_user_id), None)
    if member is None:
        return _member_error_or_redirect(request, trip_id, "Member not found in this trip.", status_code=404)
    if member.role == MemberRole.OWNER:
        return _member_error_or_redirect(request, trip_id, "The trip owner cannot be removed.")

    name = member.user.full_name if member.user else "This member"
    payer_exps = [e for e in trip.expenses if e.payer_id == member_user_id]
    split_exps = [
        e for e in trip.expenses
        if any(s.user_id == member_user_id for s in e.splits)
    ]
    set_refs = sum(
        1
        for s in trip.settlements
        if s.from_user_id == member_user_id or s.to_user_id == member_user_id
    )
    do_resplit = force_resplit.strip().lower() in ("1", "true", "yes", "on")

    if not do_resplit and (payer_exps or split_exps or set_refs):
        exp_ref_ids = {e.id for e in payer_exps} | {e.id for e in split_exps}
        parts = []
        if exp_ref_ids:
            parts.append(f"{len(exp_ref_ids)} expense{'s' if len(exp_ref_ids) != 1 else ''}")
        if set_refs:
            parts.append(f"{set_refs} settlement{'s' if set_refs != 1 else ''}")
        can_resplit = (
            not payer_exps
            and not set_refs
            and split_exps
            and all(all(s.split_type == SplitType.EQUAL for s in e.splits) for e in split_exps)
            and all(len([s for s in e.splits if s.user_id != member_user_id]) > 0 for e in split_exps)
        )
        msg = (
            f"Cannot remove {name}: they are part of {' and '.join(parts)}. "
            "Edit or delete those items first (or switch them to Viewer)."
        )
        accept = request.headers.get("accept", "").lower()
        if "text/html" in accept:
            extra = f"&resplit_uid={member_user_id}&resplit_name={quote(name, safe='')}" if can_resplit else ""
            return RedirectResponse(
                url=f"/trips/{trip_id}?member_error={quote(msg, safe='')}{extra}#members",
                status_code=303,
            )
        raise HTTPException(status_code=400, detail=msg)

    if do_resplit:
        if payer_exps or set_refs:
            return _member_error_or_redirect(
                request,
                trip_id,
                f"Cannot auto re-split {name}: they paid for an expense or appear in a settlement.",
            )
        for e in split_exps:
            if any(s.split_type != SplitType.EQUAL for s in e.splits):
                return _member_error_or_redirect(
                    request,
                    trip_id,
                    f"Cannot auto re-split '{e.title}': only equal-split expenses can be re-split automatically.",
                )
            remaining_ids = [s.user_id for s in e.splits if s.user_id != member_user_id]
            if not remaining_ids:
                return _member_error_or_redirect(
                    request,
                    trip_id,
                    f"Cannot auto re-split '{e.title}': no other members remain in its split.",
                )
            new_shares = split_equal(e.amount_base, remaining_ids)
            e.splits.clear()
            db.flush()
            for uid, share_amt in new_shares.items():
                e.splits.append(
                    ExpenseSplit(
                        user_id=uid,
                        split_type=SplitType.EQUAL,
                        share_amount_base=share_amt,
                    )
                )

    db.delete(member)
    db.commit()
    notice = (
        f"Removed {name} and re-split {len(split_exps)} equal expense{'s' if len(split_exps) != 1 else ''}."
        if do_resplit and split_exps
        else f"Removed {name} from this trip."
    )
    return RedirectResponse(
        url=f"/trips/{trip_id}?member_notice={quote(notice, safe='')}#members",
        status_code=303,
    )


@router.post("/{trip_id}/invite/email", response_model=None)
def email_trip_invite(
    trip_id: int,
    request: Request,
    invite_email: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id, require_editor=True)
    clean_email = (invite_email or "").strip().lower()
    if not clean_email or "@" not in clean_email or "." not in clean_email.split("@")[-1]:
        return _member_error_or_redirect(request, trip_id, "Please enter a valid email address.")

    if not get_settings().smtp_enabled:
        return _member_error_or_redirect(
            request,
            trip_id,
            "Email sending is not configured yet (set SMTP_HOST in .env). Copy the invite link above instead.",
            status_code=503,
        )

    invite_url, _ = build_invite_url(request, create_trip_invite_token(trip.id, "editor"))
    sent = send_trip_invite_email(clean_email, current_user.full_name, trip.title, invite_url)
    if not sent:
        return _member_error_or_redirect(
            request,
            trip_id,
            f"Could not send invite email to {clean_email}. Check SMTP settings and try again.",
            status_code=502,
        )

    notice = f"Invite link emailed to {clean_email}."
    return RedirectResponse(
        url=f"/trips/{trip_id}?member_notice={quote(notice, safe='')}#members",
        status_code=303,
    )