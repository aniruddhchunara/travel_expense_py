from datetime import datetime
from decimal import Decimal
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Expense, ExpenseSplit, SplitType, Trip, TripMember
from app.services.money import convert_to_base, quantize_fx, quantize_money
from app.services.splitter import split_equal, split_exact, split_percent


def create_expense_idempotent(
    db: Session,
    *,
    trip_id: int,
    payer_id: int,
    title: str,
    category: str,
    amount_orig: Decimal,
    currency_orig: str,
    fx_rate_to_base: Decimal,
    idempotency_key: str,
    split_user_ids: list[int] | None = None,
    split_type: SplitType = SplitType.EQUAL,
    exact_shares: dict[int, Decimal] | None = None,
    percent_shares: dict[int, Decimal] | None = None,
    occurred_at: datetime | None = None,
    note: str | None = None,
) -> tuple[Expense, bool]:
    """
    Creates an expense + splits (equal, exact, or percent) atomically.
    Returns (expense, created) where created=False if idempotency_key already exists.
    """
    existing = db.execute(
        select(Expense).where(
            Expense.trip_id == trip_id,
            Expense.idempotency_key == idempotency_key,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False

    trip = db.get(Trip, trip_id)
    if trip is None:
        raise ValueError("Trip not found.")

    member_ids = split_user_ids
    if not member_ids:
        member_ids = list(
            db.execute(
                select(TripMember.user_id).where(TripMember.trip_id == trip_id)
            ).scalars()
        )
    if not member_ids:
        member_ids = [payer_id]

    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Title cannot be empty.")
    if len(clean_title) > 120:
        raise ValueError("Title must be 120 characters or fewer.")

    orig_q = quantize_money(amount_orig)
    if orig_q <= Decimal("0.00"):
        raise ValueError("Amount must be greater than zero.")

    curr = (currency_orig or "").strip().upper()
    if len(curr) != 3 or not curr.isalpha():
        raise ValueError("Currency must be a 3-letter ISO code.")

    if payer_id not in member_ids:
        raise ValueError("Selected payer is not a member of this trip.")

    fx_q = quantize_fx(fx_rate_to_base)
    if curr == trip.base_currency.upper():
        fx_final = Decimal("1.00000000")
        base_q = orig_q
    else:
        if fx_q <= Decimal("0"):
            raise ValueError("Exchange rate must be greater than zero.")
        fx_final = fx_q
        base_q = convert_to_base(orig_q, fx_q)

    expense = Expense(
        trip_id=trip_id,
        payer_id=payer_id,
        title=clean_title,
        category=category.strip().lower() or "general",
        note=(note or "").strip()[:240] or None,
        amount_orig=orig_q,
        currency_orig=curr,
        fx_rate_to_base=fx_final,
        amount_base=base_q,
        idempotency_key=idempotency_key,
    )
    if occurred_at is not None:
        expense.occurred_at = occurred_at

    if split_type == SplitType.EXACT:
        if not exact_shares:
            raise ValueError("Enter exact amounts for each member.")
        shares = split_exact(base_q, exact_shares)
    elif split_type == SplitType.PERCENT:
        if not percent_shares:
            raise ValueError("Enter percentages for each member.")
        shares = split_percent(base_q, percent_shares)
    else:
        shares = split_equal(base_q, member_ids)

    for uid, share_amt in shares.items():
        expense.splits.append(
            ExpenseSplit(
                user_id=uid,
                split_type=split_type,
                share_amount_base=share_amt,
            )
        )

    db.add(expense)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        dup = db.execute(
            select(Expense).where(
                Expense.trip_id == trip_id,
                Expense.idempotency_key == idempotency_key,
            )
        ).scalar_one()
        return dup, False

    db.refresh(expense)
    return expense, True


def update_expense(
    db: Session,
    *,
    trip_id: int,
    expense_id: int,
    payer_id: int,
    title: str,
    category: str,
    amount_orig: Decimal,
    currency_orig: str,
    fx_rate_to_base: Decimal,
    split_type: SplitType = SplitType.EQUAL,
    exact_shares: dict[int, Decimal] | None = None,
    percent_shares: dict[int, Decimal] | None = None,
    occurred_at: datetime | None = None,
    note: str | None = None,
) -> Expense:
    """
    Updates an existing expense and replaces its split rows atomically.
    Raises LookupError if expense doesn't exist in trip, or ValueError on invalid input.
    """
    expense = db.execute(
        select(Expense).where(
            Expense.id == expense_id,
            Expense.trip_id == trip_id,
        )
    ).scalar_one_or_none()
    if expense is None:
        raise LookupError("Expense not found.")

    trip = db.get(Trip, trip_id)
    if trip is None:
        raise LookupError("Trip not found.")

    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Title cannot be empty.")
    if len(clean_title) > 120:
        raise ValueError("Title must be 120 characters or fewer.")

    orig_q = quantize_money(amount_orig)
    if orig_q <= Decimal("0.00"):
        raise ValueError("Amount must be greater than zero.")

    member_ids = list(
        db.execute(
            select(TripMember.user_id).where(TripMember.trip_id == trip_id)
        ).scalars()
    )
    if not member_ids:
        member_ids = [payer_id]
    if payer_id not in member_ids:
        raise ValueError("Selected payer is not a member of this trip.")

    curr = (currency_orig or "").strip().upper()
    if len(curr) != 3 or not curr.isalpha():
        raise ValueError("Currency must be a 3-letter ISO code.")
    fx_q = quantize_fx(fx_rate_to_base)
    if curr == trip.base_currency.upper():
        fx_final = Decimal("1.00000000")
        base_q = orig_q
    else:
        if fx_q <= Decimal("0"):
            raise ValueError("Exchange rate must be greater than zero.")
        fx_final = fx_q
        base_q = convert_to_base(orig_q, fx_q)

    if split_type == SplitType.EXACT:
        if not exact_shares:
            raise ValueError("Enter exact amounts for each member.")
        shares = split_exact(base_q, exact_shares)
    elif split_type == SplitType.PERCENT:
        if not percent_shares:
            raise ValueError("Enter percentages for each member.")
        shares = split_percent(base_q, percent_shares)
    else:
        shares = split_equal(base_q, member_ids)

    expense.payer_id = payer_id
    expense.title = clean_title
    expense.category = category.strip().lower() or "general"
    expense.note = (note or "").strip()[:240] or None
    expense.amount_orig = orig_q
    expense.currency_orig = curr
    expense.fx_rate_to_base = fx_final
    expense.amount_base = base_q
    if occurred_at is not None:
        expense.occurred_at = occurred_at

    expense.splits.clear()
    db.flush()
    for uid, share_amt in shares.items():
        expense.splits.append(
            ExpenseSplit(
                user_id=uid,
                split_type=split_type,
                share_amount_base=share_amt,
            )
        )

    db.commit()
    db.refresh(expense)
    return expense