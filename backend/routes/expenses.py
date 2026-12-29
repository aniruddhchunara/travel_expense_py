import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from backend.config import get_settings
from backend.database import get_db
from backend.models import Expense, MemberRole, Receipt, SplitType, Trip, TripMember, User
from backend.routes.auth import require_user
from backend.routes.trips import compute_budget_status, get_authorized_trip
from backend.services.ledger import create_expense_idempotent, update_expense
from backend.services.settler import calculate_net_balances, simplify_debts
from backend.services.storage import save_receipt_file

router = APIRouter(prefix="/trips/{trip_id}/expenses", tags=["expenses"])
templates = Jinja2Templates(directory="frontend/templates")

_CURRENCY_OPTIONS = ["INR", "USD", "EUR", "GBP", "AED", "SGD", "THB", "JPY"]
_CATEGORY_OPTIONS = ["food", "transport", "stay", "activity", "other"]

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


def _parse_split_inputs(
    form_data,
    split_mode: str,
) -> tuple[SplitType, dict[int, Decimal] | None, dict[int, Decimal] | None]:
    mode = (split_mode or "equal").strip().lower()
    if mode not in ("exact", "percent"):
        return SplitType.EQUAL, None, None

    prefix = "split_exact_" if mode == "exact" else "split_pct_"
    parsed: dict[int, Decimal] = {}
    for k, v in form_data.items():
        if not k.startswith(prefix):
            continue
        raw_val = str(v).strip()
        if not raw_val:
            continue
        try:
            uid = int(k[len(prefix):])
            parsed[uid] = Decimal(raw_val)
        except (ValueError, InvalidOperation) as exc:
            raise HTTPException(status_code=400, detail="Invalid split value entered.") from exc

    if mode == "exact":
        return SplitType.EXACT, parsed, None
    return SplitType.PERCENT, None, parsed


def _receipt_map(db: Session, expense_id: int) -> dict[int, Receipt]:
    rec = db.execute(select(Receipt).where(Receipt.expense_id == expense_id)).scalar_one_or_none()
    return {expense_id: rec} if rec is not None else {}


def _currency_options_for(trip: Trip, current_currency: str | None = None) -> list[str]:
    options = list(_CURRENCY_OPTIONS)
    for code in (trip.base_currency.upper(), (current_currency or "").upper()):
        if code and code not in options:
            options.insert(0, code)
    return options


def _parse_expense_date(raw: str | None) -> datetime | None:
    clean = (raw or "").strip()
    if not clean:
        return None
    try:
        d = date.fromisoformat(clean)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid expense date. Use YYYY-MM-DD.") from exc
    return datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=timezone.utc)


def _trip_summary_context(db: Session, trip_id: int) -> dict:
    trip = db.execute(
        select(Trip)
        .execution_options(populate_existing=True)
        .options(
            selectinload(Trip.members).selectinload(TripMember.user),
            selectinload(Trip.expenses).selectinload(Expense.splits),
            selectinload(Trip.settlements),
        )
        .where(Trip.id == trip_id)
    ).scalar_one()

    member_ids = [m.user_id for m in trip.members]
    user_names = {
        m.user_id: (m.user.full_name if m.user else f"User {m.user_id}")
        for m in trip.members
    }
    user_avatars = {
        m.user_id: bool(m.user and m.user.avatar_key)
        for m in trip.members
    }
    expense_tuples = [
        (
            e.payer_id,
            e.amount_base,
            {s.user_id: s.share_amount_base for s in e.splits} if e.splits else {e.payer_id: e.amount_base},
        )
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
    currency_symbol = _CURRENCY_SYMBOLS.get(
        trip.base_currency.upper(), f"{trip.base_currency.upper()} "
    )

    return {
        "trip": trip,
        "user_names": user_names,
        "user_avatars": user_avatars,
        "currency_symbol": currency_symbol,
        "spent_display": _format_money(total_spent, trip.base_currency),
        "daily_avg_display": _format_money(daily_avg, trip.base_currency),
        **budget_status,
        "transfers": transfers,
    }


@router.post("", response_class=HTMLResponse)
async def add_expense(
    trip_id: int,
    request: Request,
    payer_id: str = Form(...),
    other_payer_name: str | None = Form(None),
    other_payer_email: str | None = Form(None),
    title: str = Form(...),
    category: str = Form("general"),
    note: str | None = Form(None),
    amount_orig: Decimal = Form(...),
    currency_orig: str = Form("INR"),
    fx_rate_to_base: Decimal = Form(Decimal("1.0")),
    split_mode: str = Form("equal"),
    expense_date: str | None = Form(None),
    idempotency_key: str | None = Form(None),
    receipt: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id, require_editor=True)

    if payer_id == "other":
        clean_name = (other_payer_name or "").strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="Please enter the payer's name.")
        clean_email = (other_payer_email or "").strip().lower()
        if not clean_email:
            slug = re.sub(r"[^a-z0-9]+", "-", clean_name.lower()).strip("-") or "payer"
            clean_email = f"{slug}@trip-{trip_id}.local"
        payer_user = db.execute(select(User).where(User.email == clean_email)).scalar_one_or_none()
        if payer_user is None:
            payer_user = User(
                email=clean_email,
                full_name=clean_name,
                home_currency=trip.base_currency.upper(),
            )
            db.add(payer_user)
            db.flush()
        existing_member = db.execute(
            select(TripMember).where(
                TripMember.trip_id == trip_id,
                TripMember.user_id == payer_user.id,
            )
        ).scalar_one_or_none()
        if existing_member is None:
            db.add(TripMember(trip_id=trip_id, user_id=payer_user.id, role=MemberRole.EDITOR))
            db.commit()
        resolved_payer_id = payer_user.id
        db.expire(trip, ["members"])
    else:
        try:
            resolved_payer_id = int(payer_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid payer selected.") from exc

    form_data = await request.form()
    split_type, exact_shares, percent_shares = _parse_split_inputs(form_data, split_mode)

    parsed_occurred_at = _parse_expense_date(expense_date)
    key = (idempotency_key or "").strip() or str(uuid4())
    try:
        expense, created = create_expense_idempotent(
            db,
            trip_id=trip_id,
            payer_id=resolved_payer_id,
            title=title,
            category=category,
            amount_orig=amount_orig,
            currency_orig=currency_orig,
            fx_rate_to_base=fx_rate_to_base,
            idempotency_key=key,
            split_type=split_type,
            exact_shares=exact_shares,
            percent_shares=percent_shares,
            occurred_at=parsed_occurred_at,
            note=note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    receipts_by_expense: dict[int, Receipt] = {}
    if receipt is not None and receipt.filename:
        storage_name = save_receipt_file(receipt)
        rec = Receipt(
            expense_id=expense.id,
            storage_key=storage_name,
            original_filename=receipt.filename,
            content_type=receipt.content_type or "application/octet-stream",
        )
        db.add(rec)
        db.commit()
        db.refresh(rec)
        receipts_by_expense[expense.id] = rec
    else:
        existing_rec = db.execute(
            select(Receipt).where(Receipt.expense_id == expense.id)
        ).scalar_one_or_none()
        if existing_rec is not None:
            receipts_by_expense[expense.id] = existing_rec

    summary = _trip_summary_context(db, trip_id)
    summary.update(
        {
            "expense": expense,
            "receipts_by_expense": receipts_by_expense,
            "duplicate_ignored": not created,
            "split_mode": split_mode,
        }
    )

    return templates.TemplateResponse(
        request=request,
        name="partials/expense_oob_response.html",
        context=summary,
    )


@router.get("/{expense_id}/row", response_class=HTMLResponse)
def get_expense_row(
    trip_id: int,
    expense_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    get_authorized_trip(db, trip_id, current_user.id)
    expense = db.execute(
        select(Expense)
        .options(selectinload(Expense.splits))
        .where(Expense.id == expense_id, Expense.trip_id == trip_id)
    ).scalar_one_or_none()
    if expense is None:
        raise HTTPException(status_code=404, detail="Expense not found")

    summary = _trip_summary_context(db, trip_id)
    summary.update(
        {
            "expense": expense,
            "receipts_by_expense": _receipt_map(db, expense.id),
            "duplicate_ignored": False,
        }
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/expense_row.html",
        context=summary,
    )


@router.get("/{expense_id}/edit", response_class=HTMLResponse)
def get_expense_edit_form(
    trip_id: int,
    expense_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id, require_editor=True)

    expense = db.execute(
        select(Expense)
        .options(selectinload(Expense.splits))
        .where(Expense.id == expense_id, Expense.trip_id == trip_id)
    ).scalar_one_or_none()
    if expense is None:
        raise HTTPException(status_code=404, detail="Expense not found")

    current_split_mode = (
        expense.splits[0].split_type.value if expense.splits else SplitType.EQUAL.value
    )
    exact_map = {s.user_id: s.share_amount_base for s in expense.splits}
    pct_map: dict[int, str] = {}
    if expense.amount_base and expense.amount_base > Decimal("0.00"):
        for s in expense.splits:
            pct = (s.share_amount_base * Decimal("100") / expense.amount_base).quantize(Decimal("0.01"))
            pct_map[s.user_id] = str(pct)

    currency_symbol = _CURRENCY_SYMBOLS.get(
        trip.base_currency.upper(), f"{trip.base_currency.upper()} "
    )

    raw_dt = expense.occurred_at or expense.created_at
    current_expense_date = raw_dt.date().isoformat() if raw_dt else date.today().isoformat()

    return templates.TemplateResponse(
        request=request,
        name="partials/expense_edit_form.html",
        context={
            "trip": trip,
            "expense": expense,
            "currency_symbol": currency_symbol,
            "currency_options": _currency_options_for(trip, expense.currency_orig),
            "category_options": _CATEGORY_OPTIONS,
            "current_split_mode": current_split_mode,
            "current_expense_date": current_expense_date,
            "exact_map": exact_map,
            "pct_map": pct_map,
        },
    )


@router.put("/{expense_id}", response_class=HTMLResponse)
async def edit_expense(
    trip_id: int,
    expense_id: int,
    request: Request,
    payer_id: int = Form(...),
    title: str = Form(...),
    category: str = Form("general"),
    note: str | None = Form(None),
    amount_orig: Decimal = Form(...),
    currency_orig: str = Form("INR"),
    fx_rate_to_base: Decimal = Form(Decimal("1.0")),
    split_mode: str = Form("equal"),
    expense_date: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    get_authorized_trip(db, trip_id, current_user.id, require_editor=True)
    parsed_occurred_at = _parse_expense_date(expense_date)
    form_data = await request.form()
    split_type, exact_shares, percent_shares = _parse_split_inputs(form_data, split_mode)

    try:
        expense = update_expense(
            db,
            trip_id=trip_id,
            expense_id=expense_id,
            payer_id=payer_id,
            title=title,
            category=category,
            amount_orig=amount_orig,
            currency_orig=currency_orig,
            fx_rate_to_base=fx_rate_to_base,
            split_type=split_type,
            exact_shares=exact_shares,
            percent_shares=percent_shares,
            occurred_at=parsed_occurred_at,
            note=note,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    db.expire_all()
    refreshed = db.execute(
        select(Expense)
        .execution_options(populate_existing=True)
        .options(selectinload(Expense.splits))
        .where(Expense.id == expense.id)
    ).scalar_one()

    summary = _trip_summary_context(db, trip_id)
    summary.update(
        {
            "expense": refreshed,
            "receipts_by_expense": _receipt_map(db, refreshed.id),
            "duplicate_ignored": False,
            "split_mode": split_mode,
        }
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/expense_oob_response.html",
        context=summary,
    )


@router.delete("/{expense_id}", response_class=HTMLResponse)
def delete_expense(
    trip_id: int,
    expense_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    get_authorized_trip(db, trip_id, current_user.id, require_editor=True)
    expense = db.execute(
        select(Expense).where(Expense.id == expense_id, Expense.trip_id == trip_id)
    ).scalar_one_or_none()
    if expense is None:
        raise HTTPException(status_code=404, detail="Expense not found")

    receipts = list(db.execute(select(Receipt).where(Receipt.expense_id == expense.id)).scalars())
    upload_root = Path(get_settings().upload_dir).resolve()
    for rec in receipts:
        target = (upload_root / rec.storage_key).resolve()
        if target.is_relative_to(upload_root) and target.is_file():
            target.unlink(missing_ok=True)
        db.delete(rec)

    db.delete(expense)
    db.commit()
    db.expire_all()

    summary = _trip_summary_context(db, trip_id)
    summary["expense"] = None
    return templates.TemplateResponse(
        request=request,
        name="partials/expense_oob_response.html",
        context=summary,
    )
