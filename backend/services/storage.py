from pathlib import Path
from uuid import uuid4
from fastapi import HTTPException, UploadFile

from backend.config import get_settings

ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}
MAX_BYTES = 5 * 1024 * 1024  # 5 MB


def save_receipt_file(file: UploadFile) -> str:
    if file.content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=400, detail="Only JPG, PNG, WebP, or PDF receipts are allowed.")

    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(status_code=400, detail="Receipt file exceeds 5 MB limit.")

    upload_root = Path(get_settings().upload_dir)
    upload_root.mkdir(parents=True, exist_ok=True)

    storage_name = f"{uuid4().hex}{EXT_MAP[file.content_type]}"
    (upload_root / storage_name).write_bytes(data)
    return storage_name