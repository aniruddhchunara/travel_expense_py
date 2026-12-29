import httpx

from backend.services.fx import clear_fx_cache


def test_fx_identity_and_validation(client, auth_headers_or_cookies) -> None:
    clear_fx_cache()
    # Unauthenticated blocked
    client.cookies.clear()
    assert client.get("/api/fx?from_currency=USD&to_currency=INR").status_code in (401, 303)

    client.cookies.update(auth_headers_or_cookies["cookies"])
    r_same = client.get("/api/fx?from_currency=INR&to_currency=INR")
    assert r_same.status_code == 200
    assert r_same.json()["rate"] == "1.00000000"
    assert r_same.json()["source"] == "identity"

    r_bad = client.get("/api/fx?from_currency=US1&to_currency=INR")
    assert r_bad.status_code == 400


def test_fx_live_lookup_caches_and_falls_back(client, auth_headers_or_cookies, monkeypatch) -> None:
    clear_fx_cache()
    client.cookies.update(auth_headers_or_cookies["cookies"])

    calls = {"count": 0}

    class _FakeResp:
        def __init__(self, payload: dict):
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self._payload

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            calls["count"] += 1
            return _FakeResp({"date": "2026-12-25", "rates": {params["to"]: 84.123456}})

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    r1 = client.get("/api/fx?from_currency=USD&to_currency=INR")
    assert r1.status_code == 200
    assert r1.json()["source"] == "live"
    assert r1.json()["rate"] == "84.12345600"
    assert calls["count"] == 1

    # Second call uses cache (no extra HTTP call)
    r2 = client.get("/api/fx?from_currency=USD&to_currency=INR")
    assert r2.status_code == 200
    assert r2.json()["source"] == "cache"
    assert r2.json()["rate"] == "84.12345600"
    assert calls["count"] == 1

    # Provider fallback: when Frankfurter fails (e.g. 404 for AED), open.er-api succeeds
    clear_fx_cache()

    class _FallbackClient(_FakeClient):
        def get(self, url, params=None):
            if "frankfurter" in url:
                raise httpx.HTTPStatusError("404", request=httpx.Request("GET", url), response=httpx.Response(404))
            return _FakeResp({"time_last_update_utc": "Mon, 28 Dec 2026 00:02:32 +0000", "rates": {"INR": 25.31}})

    monkeypatch.setattr(httpx, "Client", _FallbackClient)
    r_aed = client.get("/api/fx?from_currency=AED&to_currency=INR")
    assert r_aed.status_code == 200
    assert r_aed.json()["source"] == "live"
    assert r_aed.json()["rate"] == "25.31000000"
    assert r_aed.json()["date"] == "28 Dec 2026"

    # Both providers down falls back gracefully to manual entry
    clear_fx_cache()

    class _BrokenClient(_FakeClient):
        def get(self, url, params=None):
            raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "Client", _BrokenClient)
    r_fb = client.get("/api/fx?from_currency=EUR&to_currency=INR")
    assert r_fb.status_code == 200
    assert r_fb.json()["source"] == "manual"
    assert r_fb.json()["rate"] is None
    assert "manually" in r_fb.json()["error"].lower()
