import os
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, UploadFile
import httpx

from app.config import get_settings

ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}
MAX_BYTES = 4 * 1024 * 1024 if os.getenv("VERCEL") else 5 * 1024 * 1024


def _local_upload_root() -> Path:
    configured = (get_settings().upload_dir or "./uploads").strip()
    if os.getenv("VERCEL") and configured in ("./uploads", "uploads", "/app/uploads"):
        return Path("/tmp/uploads")
    return Path(configured)


def _supabase_headers(content_type: str | None = None) -> dict[str, str]:
    key = (get_settings().supabase_service_key or "").strip()
    headers = {
        "Authorization": f"Bearer {key}",
        "apikey": key,
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _supabase_object_url(key: str) -> str:
    settings = get_settings()
    base = (settings.supabase_url or "").strip().rstrip("/")
    bucket = (settings.supabase_storage_bucket or "travelexpense-uploads").strip().strip("/")
    clean_key = key.lstrip("/")
    return f"{base}/storage/v1/object/{bucket}/{clean_key}"


def save_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Persist bytes to Supabase Storage when configured, else local upload_dir."""
    settings = get_settings()
    if settings.supabase_storage_enabled:
        url = _supabase_object_url(key)
        headers = _supabase_headers(content_type)
        headers["x-upsert"] = "true"
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(url, headers=headers, content=data)
                resp.raise_for_status()
            return key
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Storage upload failed: {exc}") from exc

    upload_root = _local_upload_root()
    target = (upload_root / key).resolve()
    if not target.is_relative_to(upload_root.resolve()):
        raise HTTPException(status_code=400, detail="Invalid storage path.")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return key


def read_bytes(key: str) -> bytes | None:
    """Read stored bytes from Supabase Storage or local upload_dir."""
    if not key:
        return None
    settings = get_settings()
    if settings.supabase_storage_enabled:
        url = _supabase_object_url(key)
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(url, headers=_supabase_headers())
                if resp.status_code == 404:
                    return None
                resp.raise_for_status()
                return resp.content
        except httpx.HTTPError:
            return None

    upload_root = _local_upload_root().resolve()
    target = (upload_root / key).resolve()
    if not target.is_relative_to(upload_root) or not target.is_file():
        return None
    return target.read_bytes()


def delete_key(key: str | None) -> None:
    """Delete a stored object from Supabase Storage or local upload_dir."""
    if not key:
        return
    settings = get_settings()
    if settings.supabase_storage_enabled:
        url = _supabase_object_url(key)
        try:
            with httpx.Client(timeout=10.0) as client:
                client.delete(url, headers=_supabase_headers())
        except httpx.HTTPError:
            pass
        return

    upload_root = _local_upload_root().resolve()
    target = (upload_root / key).resolve()
    if target.is_relative_to(upload_root) and target.is_file():
        target.unlink(missing_ok=True)


def save_receipt_file(file: UploadFile) -> str:
    if file.content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=400, detail="Only JPG, PNG, WebP, or PDF receipts are allowed.")

    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        limit_mb = MAX_BYTES // (1024 * 1024)
        raise HTTPException(status_code=400, detail=f"Receipt file exceeds {limit_mb} MB limit.")

    storage_name = f"{uuid4().hex}{EXT_MAP[file.content_type]}"
    return save_bytes(storage_name, data, file.content_type or "application/octet-stream")
