from io import BytesIO
from pathlib import Path

from backend.config import get_settings
from backend.core.security import SESSION_COOKIE, create_session_token, hash_password
from backend.models import MemberRole, Receipt, Settlement, TripMember, User


def test_undo_settlement_restores_balance(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    friend = User(email="settle-f@example.com", full_name="Settle Friend", home_currency="INR")
    viewer = User(email="settle-v@example.com", full_name="Settle Viewer", home_currency="INR")
    db_session.add_all([friend, viewer])
    db_session.flush()
    db_session.add_all([
        TripMember(trip_id=trip_id, user_id=friend.id, role=MemberRole.EDITOR),
        TripMember(trip_id=trip_id, user_id=viewer.id, role=MemberRole.VIEWER),
    ])
    s = Settlement(trip_id=trip_id, from_user_id=friend.id, to_user_id=owner.id, amount_base=100)
    db_session.add(s)
    db_session.commit()
    db_session.refresh(s)

    # Viewer cannot undo settlement
    client.cookies.set(SESSION_COOKIE, create_session_token(viewer.id))
    assert client.delete(f"/trips/{trip_id}/settlements/{s.id}").status_code == 403

    # Editor/owner can undo
    client.cookies.update(auth_headers_or_cookies["cookies"])
    assert "Undo" in client.get(f"/trips/{trip_id}/balances").text
    r_del = client.post(f"/trips/{trip_id}/settlements/{s.id}/delete", follow_redirects=False)
    assert r_del.status_code == 303
    assert db_session.get(Settlement, s.id) is None
    assert client.delete(f"/trips/{trip_id}/settlements/{s.id}").status_code == 404


def test_delete_receipt_removes_db_and_disk_file(client, db_session, auth_headers_or_cookies, trip_and_expense, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    get_settings.cache_clear()
    try:
        trip_id, expense_id = trip_and_expense
        client.cookies.update(auth_headers_or_cookies["cookies"])

        r_up = client.post(
            f"/trips/{trip_id}/expenses/{expense_id}/receipt",
            files={"file": ("bill.jpg", BytesIO(b"\xff\xd8\xff\xe0jpgdata"), "image/jpeg")},
        )
        assert r_up.status_code == 200
        rec_id = r_up.json()["id"]
        rec = db_session.get(Receipt, rec_id)
        disk_file = Path(get_settings().upload_dir) / rec.storage_key
        assert disk_file.is_file()

        assert "Delete" in client.get(f"/trips/{trip_id}/receipts").text
        r_del = client.post(f"/trips/{trip_id}/receipts/{rec_id}/delete", follow_redirects=False)
        assert r_del.status_code == 303
        assert db_session.get(Receipt, rec_id) is None
        assert not disk_file.exists()
    finally:
        get_settings.cache_clear()


def test_manage_member_role_and_remove_owner_only(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    trip_id, _ = trip_and_expense
    owner = db_session.query(User).first()
    guest = User(email="guest-m@example.com", full_name="Guest Member", home_currency="INR")
    editor = User(email="ed-m@example.com", full_name="Editor Member", home_currency="INR")
    db_session.add_all([guest, editor])
    db_session.flush()
    db_session.add_all([
        TripMember(trip_id=trip_id, user_id=guest.id, role=MemberRole.EDITOR),
        TripMember(trip_id=trip_id, user_id=editor.id, role=MemberRole.EDITOR),
    ])
    db_session.commit()

    # Non-owner editor blocked
    client.cookies.set(SESSION_COOKIE, create_session_token(editor.id))
    assert client.post(f"/trips/{trip_id}/members/{guest.id}/role", data={"role": "viewer"}).status_code == 403
    assert client.post(f"/trips/{trip_id}/members/{guest.id}/remove").status_code == 403

    # Owner cannot demote or remove self
    client.cookies.update(auth_headers_or_cookies["cookies"])
    assert client.post(f"/trips/{trip_id}/members/{owner.id}/role", data={"role": "viewer"}).status_code == 400
    assert client.post(f"/trips/{trip_id}/members/{owner.id}/remove").status_code == 400

    # Owner changes guest role editor -> viewer
    r_role = client.post(
        f"/trips/{trip_id}/members/{guest.id}/role",
        data={"role": "viewer"},
        follow_redirects=False,
    )
    assert r_role.status_code == 303
    db_session.expire_all()
    tm = db_session.query(TripMember).filter_by(trip_id=trip_id, user_id=guest.id).one()
    assert tm.role == MemberRole.VIEWER

    # Owner removes guest (no expense/settlement activity)
    r_rm = client.post(f"/trips/{trip_id}/members/{guest.id}/remove", follow_redirects=False)
    assert r_rm.status_code == 303
    assert db_session.query(TripMember).filter_by(trip_id=trip_id, user_id=guest.id).one_or_none() is None

    # Browser POST trying to remove owner/active member redirects with inline banner (no raw JSON screen)
    from backend.models import ExpenseSplit, SplitType
    active_m = User(email="active-m@example.com", full_name="Active Member", home_currency="INR")
    db_session.add(active_m)
    db_session.flush()
    db_session.add(TripMember(trip_id=trip_id, user_id=active_m.id, role=MemberRole.EDITOR))
    exp = db_session.query(ExpenseSplit).first()
    db_session.add(ExpenseSplit(expense_id=exp.expense_id, user_id=active_m.id, split_type=SplitType.EQUAL, share_amount_base=0))
    db_session.commit()

    r_browser = client.post(
        f"/trips/{trip_id}/members/{active_m.id}/remove",
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert r_browser.status_code == 303
    assert "member_error=" in r_browser.headers["location"]
    assert "#members" in r_browser.headers["location"]
    page = client.get(r_browser.headers["location"])
    assert "Cannot remove Active Member" in page.text
    assert "1 expense" in page.text


def test_delete_account_guards_and_succeeds_for_empty_user(client, db_session, auth_headers_or_cookies, trip_and_expense) -> None:
    # Owner has an expense in trip_and_expense -> blocked from self-delete
    client.cookies.update(auth_headers_or_cookies["cookies"])
    r_wrong = client.post("/account/delete", data={"confirm_password": "wrong"})
    assert r_wrong.status_code == 400
    assert "current password" in r_wrong.text.lower()

    r_blocked = client.post("/account/delete", data={"confirm_password": "secret123"})
    assert r_blocked.status_code == 400
    assert "existing trip expenses" in r_blocked.text.lower()

    # Fresh user with no expenses can delete self cleanly
    solo = User(
        email="solo-del@example.com",
        full_name="Solo User",
        home_currency="INR",
        password_hash=hash_password("solopass123"),
    )
    db_session.add(solo)
    db_session.commit()
    db_session.refresh(solo)
    solo_id = solo.id

    client.cookies.set(SESSION_COOKIE, create_session_token(solo_id))
    r_ok = client.post("/account/delete", data={"confirm_password": "solopass123"}, follow_redirects=False)
    assert r_ok.status_code == 303
    assert r_ok.headers["location"] == "/auth/login"
    assert db_session.get(User, solo_id) is None
