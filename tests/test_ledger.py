from datetime import date
from decimal import Decimal
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import Base
from backend.models import MemberRole, Trip, TripMember, User
from backend.services.ledger import create_expense_idempotent


def test_duplicate_idempotency_key_does_not_double_count() -> None:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    with Session() as db:
        u1 = User(email="u1@example.com", full_name="One", home_currency="INR")
        u2 = User(email="u2@example.com", full_name="Two", home_currency="INR")
        trip = Trip(
            title="Goa",
            base_currency="INR",
            start_date=date(2026, 12, 26),
            end_date=date(2026, 12, 30),
            budget_amount=Decimal("20000.00"),
        )
        db.add_all([u1, u2, trip])
        db.flush()
        db.add_all([
            TripMember(trip_id=trip.id, user_id=u1.id, role=MemberRole.OWNER),
            TripMember(trip_id=trip.id, user_id=u2.id, role=MemberRole.EDITOR),
        ])
        db.commit()

        exp1, created1 = create_expense_idempotent(
            db,
            trip_id=trip.id,
            payer_id=u1.id,
            title="Scooter rental",
            category="transport",
            amount_orig=Decimal("1000.00"),
            currency_orig="INR",
            fx_rate_to_base=Decimal("1.0"),
            idempotency_key="retry-key-1",
        )
        exp2, created2 = create_expense_idempotent(
            db,
            trip_id=trip.id,
            payer_id=u1.id,
            title="Scooter rental",
            category="transport",
            amount_orig=Decimal("1000.00"),
            currency_orig="INR",
            fx_rate_to_base=Decimal("1.0"),
            idempotency_key="retry-key-1",
        )

        assert created1 is True
        assert created2 is False
        assert exp1.id == exp2.id
        assert len(exp1.splits) == 2


def test_exact_and_percent_splits_end_to_end(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from backend.models import Expense, SplitType, TripMember

    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    friend = User(email="friend@example.com", full_name="Meera", home_currency="INR")
    db_session.add(friend)
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=friend.id, role=MemberRole.EDITOR))
    db_session.commit()

    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Exact split mismatch -> 400
    r_bad_exact = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Bad exact",
            "category": "food",
            "amount_orig": "500.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "exact",
            f"split_exact_{owner.id}": "200.00",
            f"split_exact_{friend.id}": "200.00",
            "idempotency_key": "ex-bad-1",
        },
    )
    assert r_bad_exact.status_code == 400

    # Valid exact split
    r_exact = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Steak & Salad",
            "category": "food",
            "amount_orig": "500.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "exact",
            f"split_exact_{owner.id}": "350.00",
            f"split_exact_{friend.id}": "150.00",
            "idempotency_key": "ex-ok-1",
        },
    )
    assert r_exact.status_code == 200
    assert "Split Exact (2 members)" in r_exact.text
    exp_ex = db_session.query(Expense).filter(Expense.idempotency_key == "ex-ok-1").one()
    assert {s.user_id: s.share_amount_base for s in exp_ex.splits} == {
        owner.id: Decimal("350.00"),
        friend.id: Decimal("150.00"),
    }
    assert all(s.split_type == SplitType.EXACT for s in exp_ex.splits)

    # Valid percent split (60 / 40)
    r_pct = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Hotel Stay",
            "category": "stay",
            "amount_orig": "1000.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "percent",
            f"split_pct_{owner.id}": "60",
            f"split_pct_{friend.id}": "40",
            "idempotency_key": "pct-ok-1",
        },
    )
    assert r_pct.status_code == 200
    assert "Split Percent (2 members)" in r_pct.text
    exp_pct = db_session.query(Expense).filter(Expense.idempotency_key == "pct-ok-1").one()
    assert {s.user_id: s.share_amount_base for s in exp_pct.splits} == {
        owner.id: Decimal("600.00"),
        friend.id: Decimal("400.00"),
    }
    assert all(s.split_type == SplitType.PERCENT for s in exp_pct.splits)


def test_delete_expense_and_oob_kpi_refresh(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from backend.models import Expense, ExpenseSplit

    trip_id, expense_id = trip_and_expense
    owner = db_session.query(User).first()
    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Add an expense -> response includes OOB KPI strip & settlements card
    r_add = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Boat Ticket",
            "category": "activity",
            "amount_orig": "400.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "idempotency_key": "oob-1",
        },
    )
    assert r_add.status_code == 200
    assert 'id="kpi-strip"' in r_add.text and 'hx-swap-oob="outerHTML"' in r_add.text
    assert 'id="settlements"' in r_add.text
    assert "₹1,000" in r_add.text

    new_exp = db_session.query(Expense).filter(Expense.idempotency_key == "oob-1").one()
    new_exp_id = new_exp.id

    # Delete newly added expense -> cascades splits & returns refreshed KPIs
    r_del = client.delete(f"/trips/{trip_id}/expenses/{new_exp_id}")
    assert r_del.status_code == 200
    assert 'id="kpi-strip"' in r_del.text and "₹600" in r_del.text
    assert db_session.get(Expense, new_exp_id) is None
    assert db_session.query(ExpenseSplit).filter(ExpenseSplit.expense_id == new_exp_id).count() == 0

    # Deleting again -> 404
    assert client.delete(f"/trips/{trip_id}/expenses/{new_exp_id}").status_code == 404


def test_edit_expense_updates_splits_and_oob_kpis(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from backend.models import Expense, MemberRole, SplitType, TripMember, User

    trip_id, expense_id = trip_and_expense
    owner = db_session.query(User).first()
    friend = User(email="friend-edit@example.com", full_name="Edit Friend", home_currency="INR")
    db_session.add(friend)
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=friend.id, role=MemberRole.EDITOR))
    db_session.commit()

    client.cookies.update(auth_headers_or_cookies["cookies"])

    # GET inline edit form
    r_form = client.get(f"/trips/{trip_id}/expenses/{expense_id}/edit")
    assert r_form.status_code == 200
    assert 'hx-put="/trips/' in r_form.text
    assert 'value="Dinner"' in r_form.text

    # Cancel back to row
    r_row = client.get(f"/trips/{trip_id}/expenses/{expense_id}/row")
    assert r_row.status_code == 200
    assert "Dinner" in r_row.text

    # Reject mismatched exact split (leaves original intact)
    r_bad = client.put(
        f"/trips/{trip_id}/expenses/{expense_id}",
        data={
            "payer_id": str(owner.id),
            "title": "Beach Dinner",
            "category": "food",
            "amount_orig": "1000.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "exact",
            f"split_exact_{owner.id}": "400.00",
            f"split_exact_{friend.id}": "400.00",
        },
    )
    assert r_bad.status_code == 400
    assert db_session.get(Expense, expense_id).title == "Dinner"

    # Valid edit: amount 600 -> 1000, title updated, exact split 700 / 300
    r_ok = client.put(
        f"/trips/{trip_id}/expenses/{expense_id}",
        data={
            "payer_id": str(owner.id),
            "title": "Beach Dinner",
            "category": "food",
            "amount_orig": "1000.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "exact",
            f"split_exact_{owner.id}": "700.00",
            f"split_exact_{friend.id}": "300.00",
        },
    )
    assert r_ok.status_code == 200
    assert "Beach Dinner" in r_ok.text
    assert "Split Exact (2 members)" in r_ok.text
    assert 'id="kpi-strip"' in r_ok.text and "₹1,000" in r_ok.text
    assert 'id="settlements"' in r_ok.text

    db_session.expire_all()
    updated = db_session.get(Expense, expense_id)
    assert updated.title == "Beach Dinner"
    assert updated.amount_base == Decimal("1000.00")
    assert {s.user_id: s.share_amount_base for s in updated.splits} == {
        owner.id: Decimal("700.00"),
        friend.id: Decimal("300.00"),
    }
    assert all(s.split_type == SplitType.EXACT for s in updated.splits)

    # Non-existent expense -> 404
    r_missing = client.put(
        f"/trips/{trip_id}/expenses/99999",
        data={
            "payer_id": str(owner.id),
            "title": "Ghost",
            "category": "other",
            "amount_orig": "100.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "split_mode": "equal",
        },
    )
    assert r_missing.status_code == 404


def test_budget_alerts_at_85_and_100_percent_with_oob_updates(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from backend.models import Expense, Trip

    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    trip = db_session.get(Trip, trip_id)
    trip.budget_amount = Decimal("1000.00")
    db_session.commit()

    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Baseline: 600 / 1000 (60%) -> progress bar shown, no alert
    r_ok = client.get(f"/trips/{trip_id}")
    assert r_ok.status_code == 200
    assert "60%" in r_ok.text
    assert "budget-alert" not in r_ok.text.split("</style>")[1]

    # Add 300 -> 900 / 1000 (90%) -> amber warning alert via HTMX OOB
    r_warn = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Cab",
            "category": "transport",
            "amount_orig": "300.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "idempotency_key": "budget-warn-1",
        },
    )
    assert r_warn.status_code == 200
    assert "Approaching budget limit" in r_warn.text
    assert "90%" in r_warn.text

    # Add 250 -> 1150 / 1000 (115%) -> red over-budget alert via HTMX OOB
    r_over = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Tour",
            "category": "activity",
            "amount_orig": "250.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "idempotency_key": "budget-over-1",
        },
    )
    assert r_over.status_code == 200
    assert "Over budget by ₹150" in r_over.text
    assert "115%" in r_over.text

    # Delete the 250 expense -> alert drops back down to warning (90%)
    tour_id = db_session.query(Expense).filter(Expense.idempotency_key == "budget-over-1").one().id
    r_back = client.delete(f"/trips/{trip_id}/expenses/{tour_id}")
    assert r_back.status_code == 200
    assert "Approaching budget limit" in r_back.text
    assert "Over budget by" not in r_back.text


def test_expense_date_picker_create_edit_and_csv_export(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    from backend.models import Expense

    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    client.cookies.update(auth_headers_or_cookies["cookies"])

    # Invalid date rejected
    r_bad = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Bad Date",
            "category": "food",
            "amount_orig": "100.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "expense_date": "not-a-date",
            "idempotency_key": "date-bad-1",
        },
    )
    assert r_bad.status_code == 400

    # Create with explicit backdated date
    r_add = client.post(
        f"/trips/{trip_id}/expenses",
        data={
            "payer_id": str(owner.id),
            "title": "Train Tickets",
            "category": "transport",
            "amount_orig": "750.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "expense_date": "2026-12-21",
            "idempotency_key": "date-ok-1",
        },
    )
    assert r_add.status_code == 200
    assert "Dec 21" in r_add.text
    exp = db_session.query(Expense).filter(Expense.idempotency_key == "date-ok-1").one()
    assert exp.occurred_at.date() == date(2026, 12, 21)

    # CSV export reflects chosen date
    csv_res = client.get(f"/trips/{trip_id}/export.csv")
    assert "21 Dec 2026" in csv_res.content.decode("utf-8-sig")

    # Edit form prefills chosen date
    form_res = client.get(f"/trips/{trip_id}/expenses/{exp.id}/edit")
    assert 'value="2026-12-21"' in form_res.text

    # Edit date -> persists
    r_edit = client.put(
        f"/trips/{trip_id}/expenses/{exp.id}",
        data={
            "payer_id": str(owner.id),
            "title": "Train Tickets",
            "category": "transport",
            "amount_orig": "750.00",
            "currency_orig": "INR",
            "fx_rate_to_base": "1.0",
            "expense_date": "2026-12-23",
            "split_mode": "equal",
        },
    )
    assert r_edit.status_code == 200
    assert "Dec 23" in r_edit.text
    db_session.expire_all()
    assert db_session.get(Expense, exp.id).occurred_at.date() == date(2026, 12, 23)


def test_expense_filter_bar_and_row_metadata(client, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    client.cookies.update(auth_headers_or_cookies["cookies"])
    res = client.get(f"/trips/{trip_id}?q=dinner&category=food")
    assert res.status_code == 200
    assert 'id="expense-filters"' in res.text
    assert 'id="filter-q"' in res.text
    assert 'value="dinner"' in res.text
    assert 'id="filter-category"' in res.text
    assert 'id="filter-payer"' in res.text
    assert 'id="filter-from"' in res.text
    assert 'id="filter-to"' in res.text
    assert 'data-exp-title="dinner"' in res.text
    assert 'data-exp-category="food"' in res.text
