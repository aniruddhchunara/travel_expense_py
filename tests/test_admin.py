from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.core.security import SESSION_COOKIE, create_session_token, hash_password
from backend.database import Base, get_db
from backend.main import app
from backend.models import AdminAuditLog, Expense, MemberRole, Trip, TripMember, User


def _make_admin_test_env():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def _override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = _override_get_db
    return Session, engine


def test_admin_minimal_rbac_audit_and_currency_volume() -> None:
    Session, engine = _make_admin_test_env()
    try:
        with Session() as db:
            admin = User(
                email="root@roamledger.local",
                full_name="Platform Admin",
                home_currency="INR",
                password_hash=hash_password("adminsecret123"),
                role="super_admin",
                is_active=True,
            )
            normal = User(
                email="normal@roamledger.local",
                full_name="Normal Traveler",
                home_currency="INR",
                password_hash=hash_password("usersecret123"),
                role="user",
                is_active=True,
            )
            db.add_all([admin, normal])
            db.flush()

            trip_inr = Trip(
                title="Ladakh Admin Test",
                base_currency="INR",
                start_date=date(2026, 12, 20),
                end_date=date(2026, 12, 25),
                budget_amount=Decimal("25000.00"),
            )
            trip_usd = Trip(
                title="NYC Admin Test",
                base_currency="USD",
                start_date=date(2026, 12, 20),
                end_date=date(2026, 12, 24),
                budget_amount=Decimal("2000.00"),
            )
            db.add_all([trip_inr, trip_usd])
            db.flush()
            db.add_all([
                TripMember(trip_id=trip_inr.id, user_id=normal.id, role=MemberRole.OWNER),
                TripMember(trip_id=trip_usd.id, user_id=normal.id, role=MemberRole.OWNER),
                Expense(
                    trip_id=trip_inr.id,
                    payer_id=normal.id,
                    title="Fuel",
                    category="transport",
                    amount_orig=Decimal("1800.00"),
                    currency_orig="INR",
                    fx_rate_to_base=Decimal("1.00000000"),
                    amount_base=Decimal("1800.00"),
                    idempotency_key="admin-test-fuel-1",
                ),
                Expense(
                    trip_id=trip_usd.id,
                    payer_id=normal.id,
                    title="Metro",
                    category="transport",
                    amount_orig=Decimal("120.00"),
                    currency_orig="USD",
                    fx_rate_to_base=Decimal("1.00000000"),
                    amount_base=Decimal("120.00"),
                    idempotency_key="admin-test-metro-1",
                ),
            ])
            db.commit()

            admin_id, normal_id = admin.id, normal.id
            normal_hash = normal.password_hash

        client = TestClient(app)

        # 1. Unauthenticated -> 401 for API/non-HTML, smooth 303 redirect to login for browser GET /admin
        assert client.get("/admin").status_code == 401
        r_browser_unauth = client.get("/admin", headers={"Accept": "text/html"}, follow_redirects=False)
        assert r_browser_unauth.status_code == 303
        assert r_browser_unauth.headers["location"] == "/auth/login?next=/admin"

        # 2. Public /register ignores spoofed role=super_admin
        r_reg = client.post(
            "/auth/register",
            data={
                "email": "spoof@roamledger.local",
                "full_name": "Spoofer",
                "password": "password123",
                "home_currency": "INR",
                "role": "super_admin",
            },
            follow_redirects=False,
        )
        assert r_reg.status_code == 303
        with Session() as db:
            spoofer = db.execute(select(User).where(User.email == "spoof@roamledger.local")).scalar_one()
            assert spoofer.role == "user"

        # 3. Normal user -> 403 even with spoofed query param or header
        client.cookies.set(SESSION_COOKIE, create_session_token(normal_id))
        assert client.get("/admin?role=super_admin", headers={"X-Role": "super_admin"}).status_code == 403
        assert client.post(f"/admin/users/{normal_id}/toggle-active").status_code == 403

        # 4. Super Admin -> 200 dashboard, grouped currency volume, private trip titles hidden, no password_hash leak
        client.cookies.set(SESSION_COOKIE, create_session_token(admin_id))
        r_dash = client.get("/admin")
        assert r_dash.status_code == 200
        assert "Control Plane" in r_dash.text
        assert "Ladakh Admin Test" not in r_dash.text
        assert "NYC Admin Test" not in r_dash.text
        assert "INR 1,800.00" in r_dash.text
        assert "USD 120.00" in r_dash.text
        assert "1,920.00" not in r_dash.text
        assert 'id="admin-expense-activity-chart"' in r_dash.text
        assert 'id="admin-category-donut"' in r_dash.text
        assert 'id="admin-system-health"' in r_dash.text
        assert "Gemini Receipt OCR" in r_dash.text
        assert "SMTP Email" in r_dash.text
        assert "Account Health" in r_dash.text
        assert normal_hash not in r_dash.text
        assert "password_hash" not in r_dash.text

        # Removed extra endpoints return 404
        assert client.get("/admin/export.csv").status_code == 404
        assert client.get("/admin/receipts/1").status_code == 404

        # Search filters users cleanly (and empty IN() guard holds)
        r_search = client.get("/admin?q=normal@roamledger.local")
        assert r_search.status_code == 200
        assert "Normal Traveler" in r_search.text
        assert "Spoofer" not in r_search.text

        r_empty_search = client.get("/admin?q=no-such-match-xyz")
        assert r_empty_search.status_code == 200
        assert "No users found." in r_empty_search.text

        # Date range filter (7d / 30d / 90d / all) renders deltas cleanly
        r_30d = client.get("/admin?range=30d")
        assert r_30d.status_code == 200
        assert "Expenses (30D)" in r_30d.text
        assert "in last 30d" in r_30d.text

        with Session() as db:
            logs = list(db.execute(select(AdminAuditLog)).scalars())
            assert any(l.admin_user_id == admin_id and l.action == "view_dashboard" for l in logs)

        # 5. Cannot disable own super_admin account
        assert client.post(f"/admin/users/{admin_id}/toggle-active").status_code == 400

        # Admin-triggered password reset generates link (dev) + creates audit row
        r_reset = client.post(
            f"/admin/users/{normal_id}/send-reset",
            headers={"Accept": "application/json"},
        )
        assert r_reset.status_code == 200
        reset_json = r_reset.json()
        assert reset_json["user_id"] == normal_id
        assert "/auth/reset/" in reset_json["reset_url"]
        with Session() as db:
            assert db.execute(
                select(AdminAuditLog).where(
                    AdminAuditLog.action == "trigger_password_reset",
                    AdminAuditLog.target_id == normal_id,
                )
            ).scalar_one_or_none() is not None

        # 6. Disable normal user -> audit row + blocks session & login
        r_dis = client.post(
            f"/admin/users/{normal_id}/toggle-active",
            headers={"Accept": "application/json"},
        )
        assert r_dis.status_code == 200
        assert r_dis.json() == {"user_id": normal_id, "is_active": False}
        with Session() as db:
            assert db.execute(
                select(AdminAuditLog).where(
                    AdminAuditLog.action == "disable_user",
                    AdminAuditLog.target_id == normal_id,
                )
            ).scalar_one_or_none() is not None

        client.cookies.set(SESSION_COOKIE, create_session_token(normal_id))
        assert client.get("/trips", follow_redirects=False).status_code == 303
        client.cookies.clear()
        r_login = client.post(
            "/auth/login",
            data={"email": "normal@roamledger.local", "password": "usersecret123"},
        )
        assert r_login.status_code == 403
        assert "disabled" in r_login.text.lower()

        # Super admin signing in at plain /auth/login redirects straight to /admin
        r_admin_login = client.post(
            "/auth/login",
            data={"email": "root@roamledger.local", "password": "adminsecret123"},
            follow_redirects=False,
        )
        assert r_admin_login.status_code == 303
        assert r_admin_login.headers["location"] == "/admin"

        # #4 Audit log filter & audit-only CSV export
        r_audit_flt = client.get("/admin?audit_action=disable_user")
        assert r_audit_flt.status_code == 200
        assert "disable_user" in r_audit_flt.text
        r_audit_csv = client.get("/admin/audit.csv?audit_action=disable_user")
        assert r_audit_csv.status_code == 200
        audit_csv_text = r_audit_csv.content.decode("utf-8-sig")
        assert "Admin Email,Action,Target Type" in audit_csv_text
        assert "disable_user" in audit_csv_text
        assert "Ladakh Admin Test" not in audit_csv_text

        # #5 Engagement & retention section present
        assert "DAU (24h)" in r_audit_flt.text
        assert "WAU / MAU" in r_audit_flt.text
        assert "Trip Activation" in r_audit_flt.text

        # #6 Site-wide announcement banner appears on /trips & clears cleanly
        r_ban = client.post("/admin/banner", data={"message": "Maintenance at 11 PM"}, follow_redirects=False)
        assert r_ban.status_code == 303
        assert "Maintenance at 11 PM" in client.get("/trips").text
        client.post("/admin/banner", data={"message": ""}, follow_redirects=False)
        assert "Maintenance at 11 PM" not in client.get("/trips").text

        # #7 Telemetry counter tracks 429 rate limits on /admin
        from backend.core.telemetry import record_rate_limit
        record_rate_limit("login", "198.51.100.42")
        r_tel = client.get("/admin")
        assert "Rate Limits (429)" in r_tel.text
        assert "198.51.100.42" in r_tel.text

        # #8 Admin TOTP 2FA setup, enable, login enforcement, and disable
        from backend.core.totp import totp_code_at
        r_setup = client.post("/admin/2fa/setup")
        assert r_setup.status_code == 200
        secret = r_setup.json()["secret"]
        assert client.post(
            "/admin/2fa/enable",
            data={"secret": secret, "code": "000000"},
            headers={"Accept": "application/json"},
        ).status_code == 400
        valid_code = totp_code_at(secret)
        assert client.post(
            "/admin/2fa/enable",
            data={"secret": secret, "code": valid_code},
            headers={"Accept": "application/json"},
        ).status_code == 200

        # Login without TOTP code blocked (401), with valid code succeeds (303 -> /admin)
        client.cookies.clear()
        r_no_totp = client.post(
            "/auth/login",
            data={"email": "root@roamledger.local", "password": "adminsecret123"},
        )
        assert r_no_totp.status_code == 401
        assert "6-digit" in r_no_totp.text
        r_ok_totp = client.post(
            "/auth/login",
            data={"email": "root@roamledger.local", "password": "adminsecret123", "totp_code": totp_code_at(secret)},
            follow_redirects=False,
        )
        assert r_ok_totp.status_code == 303
        assert r_ok_totp.headers["location"] == "/admin"
        assert any("max-age=43200" in c.lower() for c in r_ok_totp.headers.get_list("set-cookie"))

        # Disable 2FA cleanly
        client.cookies.set(SESSION_COOKIE, create_session_token(admin_id, is_admin=True))
        assert client.post(
            "/admin/2fa/disable",
            data={"code": totp_code_at(secret)},
            headers={"Accept": "application/json"},
        ).json() == {"has_2fa": False}
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
