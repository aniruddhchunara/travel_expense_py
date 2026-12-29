from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.core.security import SESSION_COOKIE, create_session_token, hash_password
from backend.database import Base, get_db
from backend.main import app
from backend.models import MemberRole, Trip, TripMember, User
from backend.services.ledger import create_expense_idempotent


def test_session_login_and_non_member_denied() -> None:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        with Session() as db:
            owner = User(
                email="owner@example.com",
                full_name="Owner",
                home_currency="INR",
                password_hash=hash_password("secret123"),
            )
            outsider = User(
                email="outsider@example.com",
                full_name="Outsider",
                home_currency="INR",
                password_hash=hash_password("secret123"),
            )
            trip = Trip(
                title="Saputara Weekend",
                base_currency="INR",
                start_date=date(2026, 12, 25),
                end_date=date(2026, 12, 27),
                budget_amount=Decimal("12000.00"),
            )
            db.add_all([owner, outsider, trip])
            db.flush()
            db.add(TripMember(trip_id=trip.id, user_id=owner.id, role=MemberRole.OWNER))
            db.commit()

            create_expense_idempotent(
                db,
                trip_id=trip.id,
                payer_id=owner.id,
                title="Toll & fuel",
                category="transport",
                amount_orig=Decimal("1500.00"),
                currency_orig="INR",
                fx_rate_to_base=Decimal("1.0"),
                idempotency_key="fuel-1",
            )

            client = TestClient(app)

            # Valid login sets HttpOnly session cookie
            login_res = client.post(
                "/auth/login",
                data={"email": "owner@example.com", "password": "secret123"},
                follow_redirects=False,
            )
            assert login_res.status_code == 303
            assert SESSION_COOKIE in login_res.cookies

            # Outsider cookie cannot export private trip CSV
            outsider_token = create_session_token(outsider.id)
            client.cookies.set(SESSION_COOKIE, outsider_token)
            denied_res = client.get(f"/trips/{trip.id}/export.csv")
            assert denied_res.status_code in (401, 403)
    finally:
        app.dependency_overrides.clear()


def test_write_routes_require_auth_and_editor_role(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, expense_id = trip_and_expense
    owner = db_session.query(User).first()
    viewer = User(email="viewer@example.com", full_name="Read Only Viewer", home_currency="INR")
    outsider = User(email="stranger@example.com", full_name="Stranger", home_currency="INR")
    db_session.add_all([viewer, outsider])
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=viewer.id, role=MemberRole.VIEWER))
    db_session.commit()

    expense_payload = {
        "payer_id": str(owner.id),
        "title": "Coffee",
        "category": "food",
        "amount_orig": "250.00",
        "currency_orig": "INR",
        "fx_rate_to_base": "1.0",
        "idempotency_key": "guard-coffee-1",
    }

    # 1. Unauthenticated requests rejected
    client.cookies.clear()
    assert client.post(f"/trips/{trip_id}/expenses", data=expense_payload).status_code in (401, 303)
    assert client.put(f"/trips/{trip_id}/expenses/{expense_id}", data=expense_payload).status_code in (401, 303)
    assert client.delete(f"/trips/{trip_id}/expenses/{expense_id}").status_code in (401, 303)
    assert client.post(f"/trips/{trip_id}/members", data={"full_name": "X"}).status_code in (401, 303)
    assert client.post(
        f"/trips/{trip_id}/settlements",
        data={"from_user_id": str(owner.id), "to_user_id": str(viewer.id), "amount_base": "50.00"},
    ).status_code in (401, 303)
    assert client.get(f"/trips/{trip_id}/balances").status_code in (401, 303)
    assert client.post(
        "/trips",
        data={
            "title": "Anon Trip",
            "base_currency": "INR",
            "start_date": "2026-12-20",
            "end_date": "2026-12-22",
            "budget_amount": "1000.00",
        },
        follow_redirects=False,
    ).status_code in (401, 303)

    # 2. Viewer CAN read balances, CANNOT mutate expenses/members/settlements/receipts
    client.cookies.set(SESSION_COOKIE, create_session_token(viewer.id))
    assert client.get(f"/trips/{trip_id}/balances").status_code == 200
    assert client.post(f"/trips/{trip_id}/expenses", data=expense_payload).status_code == 403
    assert client.get(f"/trips/{trip_id}/expenses/{expense_id}/edit").status_code == 403
    assert client.put(f"/trips/{trip_id}/expenses/{expense_id}", data=expense_payload).status_code == 403
    assert client.delete(f"/trips/{trip_id}/expenses/{expense_id}").status_code == 403
    assert client.post(f"/trips/{trip_id}/members", data={"full_name": "New Friend"}).status_code == 403
    assert (
        client.post(
            f"/trips/{trip_id}/settlements",
            data={"from_user_id": str(viewer.id), "to_user_id": str(owner.id), "amount_base": "50.00"},
        ).status_code
        == 403
    )

    # 3. Outsider blocked from balances & writes
    client.cookies.set(SESSION_COOKIE, create_session_token(outsider.id))
    assert client.get(f"/trips/{trip_id}/balances").status_code == 403
    assert client.post(f"/trips/{trip_id}/expenses", data=expense_payload).status_code == 403

    # 4. Editor cannot promote someone to OWNER
    editor = User(email="ed-guard@example.com", full_name="Guard Editor", home_currency="INR")
    db_session.add(editor)
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=editor.id, role=MemberRole.EDITOR))
    db_session.commit()
    client.cookies.set(SESSION_COOKIE, create_session_token(editor.id))
    assert (
        client.post(
            f"/trips/{trip_id}/members",
            data={"full_name": "Sneaky Owner", "role": "owner"},
        ).status_code
        == 403
    )