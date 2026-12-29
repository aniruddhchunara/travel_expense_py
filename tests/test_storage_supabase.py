from unittest.mock import MagicMock, patch

import api.index as vercel_entry
from app.config import get_settings
from app.services.storage import delete_key, read_bytes, save_bytes


def test_vercel_entrypoint_exports_fastapi_app() -> None:
    assert vercel_entry.app.title == get_settings().app_name


def test_local_storage_roundtrip(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "")
    get_settings.cache_clear()

    key = save_bytes("avatars/u1.png", b"png-bytes", "image/png")
    assert key == "avatars/u1.png"
    assert read_bytes(key) == b"png-bytes"
    delete_key(key)
    assert read_bytes(key) is None


def test_supabase_storage_roundtrip_mocked(monkeypatch) -> None:
    monkeypatch.setenv("SUPABASE_URL", "https://proj.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "svc-secret-key")
    monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "travelexpense-uploads")
    get_settings.cache_clear()

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = b"receipt-bytes"
    mock_resp.raise_for_status.return_value = None

    mock_client = MagicMock()
    mock_client.post.return_value = mock_resp
    mock_client.get.return_value = mock_resp
    mock_client.delete.return_value = mock_resp

    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_client

    with patch("app.services.storage.httpx.Client", return_value=mock_cm):
        assert save_bytes("rec1.jpg", b"receipt-bytes", "image/jpeg") == "rec1.jpg"
        assert read_bytes("rec1.jpg") == b"receipt-bytes"
        delete_key("rec1.jpg")

    post_call = mock_client.post.call_args
    assert "https://proj.supabase.co/storage/v1/object/travelexpense-uploads/rec1.jpg" == post_call.args[0]
    assert post_call.kwargs["headers"]["Authorization"] == "Bearer svc-secret-key"
    assert post_call.kwargs["content"] == b"receipt-bytes"
