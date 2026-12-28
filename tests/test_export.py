def test_trip_export_csv_matches_expense(client, auth_headers_or_cookies, trip_and_expense):
    trip_id, _ = trip_and_expense
    client.cookies.update(auth_headers_or_cookies["cookies"])
    resp = client.get(f"/trips/{trip_id}/export.csv")
    assert resp.status_code == 200
    assert "text/csv" in resp.headers.get("content-type", "")
    text = resp.content.decode("utf-8-sig")
    assert "Trip Dates" in text
    assert "20 Dec 2026 to 25 Dec 2026" in text
    assert "Date,Time,Title,Category,Paid By,Split Mode" in text
    assert "Dinner" in text
    assert "600.00" in text
    assert "Total," in text