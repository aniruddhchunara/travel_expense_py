from fastapi.testclient import TestClient

from backend.core.security import SESSION_COOKIE, create_session_token
from backend.main import app
from backend.models import User


def test_branded_404_page_html(client: TestClient) -> None:
    res = client.get("/this-route-does-not-exist", headers={"Accept": "text/html"})
    assert res.status_code == 404
    assert "text/html" in res.headers["content-type"]
    assert "Page not found" in res.text
    assert "Back to My Trips" in res.text
    assert "Back to Home" in res.text


def test_branded_401_page_has_signin_next_link(client: TestClient, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    client.cookies.clear()
    res = client.get(f"/trips/{trip_id}/balances?tab=reports", headers={"Accept": "text/html"})
    assert res.status_code == 401
    assert "text/html" in res.headers["content-type"]
    assert "Sign in required" in res.text
    assert f"/auth/login?next=/trips/{trip_id}/balances" in res.text


def test_branded_403_page_for_outsider(client: TestClient, db_session, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    outsider = User(email="err-outsider@example.com", full_name="Err Outsider", home_currency="INR")
    db_session.add(outsider)
    db_session.commit()

    client.cookies.set(SESSION_COOKIE, create_session_token(outsider.id))
    res = client.get(f"/trips/{trip_id}", headers={"Accept": "text/html"})
    assert res.status_code == 403
    assert "text/html" in res.headers["content-type"]
    assert "Access denied" in res.text
    assert "Back to My Trips" in res.text


def test_api_and_htmx_errors_still_return_json(client: TestClient, trip_and_expense) -> None:
    trip_id, expense_id = trip_and_expense

    htmx_res = client.get(
        f"/trips/{trip_id}/expenses/{expense_id}/edit",
        headers={"HX-Request": "true"},
    )
    assert htmx_res.status_code == 401
    assert htmx_res.headers["content-type"].startswith("application/json")
    assert "detail" in htmx_res.json()

    api_res = client.get("/api/does-not-exist")
    assert api_res.status_code == 404
    assert api_res.headers["content-type"].startswith("application/json")
    assert "detail" in api_res.json()


def test_branded_500_page_hides_internal_details() -> None:
    route_path = "/__test_trigger_500__"

    @app.get(route_path, include_in_schema=False)
    def _boom():
        raise RuntimeError("SUPER_SECRET_DB_PASSWORD_LEAK")

    try:
        safe_client = TestClient(app, raise_server_exceptions=False)
        res = safe_client.get(route_path, headers={"Accept": "text/html"})
        assert res.status_code == 500
        assert "text/html" in res.headers["content-type"]
        assert "Something went wrong" in res.text
        assert "SUPER_SECRET_DB_PASSWORD_LEAK" not in res.text

        json_res = safe_client.get(route_path, headers={"Accept": "application/json"})
        assert json_res.status_code == 500
        assert json_res.headers["content-type"].startswith("application/json")
        assert json_res.json() == {"detail": "Internal server error"}
    finally:
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != route_path]
