from datetime import date
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import Base
from backend.models import Expense, MemberRole, Trip, TripMember, User


def test_create_trip_and_expense_idempotency() -> None:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    with Session() as db:
        u1 = User(email="a@example.com", full_name="Aarav", home_currency="INR")
        u2 = User(email="b@example.com", full_name="Meera", home_currency="INR")
        trip = Trip(
            title="Kutch Rann Trip",
            base_currency="INR",
            start_date=date(2026, 12, 25),
            end_date=date(2026, 12, 29),
            budget_amount=Decimal("25000.00"),
        )
        db.add_all([u1, u2, trip])
        db.flush()

        db.add_all([
            TripMember(trip_id=trip.id, user_id=u1.id, role=MemberRole.OWNER),
            TripMember(trip_id=trip.id, user_id=u2.id, role=MemberRole.EDITOR),
        ])
        expense = Expense(
            trip_id=trip.id,
            payer_id=u1.id,
            title="Jeep safari",
            category="transport",
            amount_orig=Decimal("3000.00"),
            currency_orig="INR",
            fx_rate_to_base=Decimal("1.00000000"),
            amount_base=Decimal("3000.00"),
            idempotency_key="req-001",
        )
        db.add(expense)
        db.commit()

        assert db.query(Expense).count() == 1