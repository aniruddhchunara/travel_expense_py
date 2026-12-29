from pathlib import Path
import uuid
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.core.banner import get_site_banner
from backend.database import get_db
from backend.models import Expense, Receipt, User
from backend.routes.auth import require_user
from backend.routes.trips import _format_date_range, _format_money, get_authorized_trip
from backend.services.ocr import ReceiptOCRUnavailable, parse_receipt_text, scan_receipt_bytes

router = APIRouter(tags=["receipts"])
templates = Jinja2Templates(directory="frontend/templates")

ALLOWED_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}
MAX_BYTES = 5 * 1024 * 1024  # 5 MB


@router.post("/trips/{trip_id}/receipts/scan")
async def scan_receipt_for_autofill(
    trip_id: int,
    file: UploadFile | None = File(default=None),
    raw_text: str | None = Form(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> JSONResponse:
    get_authorized_trip(db, trip_id, current_user.id, require_editor=True)

    cleaned_text = (raw_text or "").strip()
    if cleaned_text:
        parsed = parse_receipt_text(cleaned_text)
        parsed["source"] = "text"
        return JSONResponse(content=parsed)

    if file is None:
        raise HTTPException(status_code=400, detail="Attach a receipt image or PDF to scan.")

    content_type = (file.content_type or "").lower()
    if content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported receipt file type")

    payload = await file.read(MAX_BYTES + 1)
    if not payload or len(payload) > MAX_BYTES:
        raise HTTPException(status_code=400, detail="Receipt must be between 1 byte and 5 MB")

    try:
        result = scan_receipt_bytes(payload, content_type)
    except ReceiptOCRUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return JSONResponse(content=result)


@router.post("/trips/{trip_id}/expenses/{expense_id}/receipt")
async def upload_receipt(
    trip_id: int,
    expense_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> dict[str, int | str]:
    trip = get_authorized_trip(db, trip_id, current_user.id, require_editor=True)

    expense = db.execute(
        select(Expense).where(Expense.id == expense_id, Expense.trip_id == trip.id)
    ).scalar_one_or_none()
    if expense is None:
        raise HTTPException(status_code=404, detail="Expense not found")

    ext = ALLOWED_TYPES.get(file.content_type or "")
    if not ext:
        raise HTTPException(status_code=400, detail="Unsupported receipt file type")

    payload = await file.read(MAX_BYTES + 1)
    if not payload or len(payload) > MAX_BYTES:
        raise HTTPException(status_code=400, detail="Receipt must be between 1 byte and 5 MB")

    upload_root = Path(get_settings().upload_dir)
    upload_root.mkdir(parents=True, exist_ok=True)
    storage_key = f"trip{trip.id}_exp{expense.id}_{uuid.uuid4().hex}{ext}"
    (upload_root / storage_key).write_bytes(payload)

    receipt = Receipt(
        expense_id=expense.id,
        storage_key=storage_key,
        original_filename=file.filename or storage_key,
        content_type=file.content_type or "application/octet-stream",
    )
    db.add(receipt)
    db.commit()
    db.refresh(receipt)

    return {
        "id": receipt.id,
        "expense_id": expense.id,
        "url": f"/trips/{trip.id}/receipts/{receipt.id}",
        "file_name": receipt.original_filename,
    }


@router.get("/trips/{trip_id}/receipts", response_class=HTMLResponse)
def trip_receipt_gallery(
    trip_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id)
    user_names = {
        m.user_id: (m.user.full_name if m.user else f"User {m.user_id}")
        for m in trip.members
    }

    rows = db.execute(
        select(Receipt, Expense)
        .join(Expense, Expense.id == Receipt.expense_id)
        .where(Expense.trip_id == trip.id)
        .order_by(Receipt.uploaded_at.desc(), Receipt.id.desc())
    ).all()

    items = []
    for rec, exp in rows:
        is_image = (rec.content_type or "").lower().startswith("image/")
        uploaded_label = (
            f"{rec.uploaded_at.strftime('%b')} {rec.uploaded_at.day}, {rec.uploaded_at.year}"
            if rec.uploaded_at
            else ""
        )
        items.append(
            {
                "id": rec.id,
                "expense_title": exp.title,
                "category": (exp.category or "other").capitalize(),
                "payer_name": user_names.get(exp.payer_id, f"User {exp.payer_id}"),
                "amount_display": _format_money(exp.amount_base, trip.base_currency),
                "filename": rec.original_filename,
                "content_type": rec.content_type,
                "is_image": is_image,
                "url": f"/trips/{trip.id}/receipts/{rec.id}",
                "uploaded_label": uploaded_label,
            }
        )

    image_count = sum(1 for i in items if i["is_image"])
    pdf_count = len(items) - image_count

    return templates.TemplateResponse(
        request=request,
        name="receipt_gallery.html",
        context={
            "title": f"{trip.title} · Receipts",
            "trip": trip,
            "current_user": current_user,
            "date_range": _format_date_range(trip.start_date, trip.end_date),
            "items": items,
            "image_count": image_count,
            "pdf_count": pdf_count,
            "site_banner": get_site_banner(db),
        },
    )


@router.get("/trips/{trip_id}/receipts/{receipt_id}")
def get_receipt(
    trip_id: int,
    receipt_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> FileResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id)
    receipt = db.execute(
        select(Receipt)
        .join(Expense, Expense.id == Receipt.expense_id)
        .where(Receipt.id == receipt_id, Expense.trip_id == trip.id)
    ).scalar_one_or_none()
    if receipt is None:
        raise HTTPException(status_code=404, detail="Receipt not found")

    upload_root = Path(get_settings().upload_dir).resolve()
    disk_path = (upload_root / receipt.storage_key).resolve()
    if not disk_path.is_relative_to(upload_root) or not disk_path.is_file():
        raise HTTPException(status_code=404, detail="Receipt file missing")

    return FileResponse(
        path=disk_path,
        media_type=receipt.content_type,
        filename=receipt.original_filename,
    )


def _delete_receipt_record(db: Session, receipt: Receipt) -> None:
    upload_root = Path(get_settings().upload_dir).resolve()
    disk_path = (upload_root / receipt.storage_key).resolve()
    if disk_path.is_relative_to(upload_root) and disk_path.is_file():
        disk_path.unlink(missing_ok=True)
    db.delete(receipt)
    db.commit()


@router.delete("/trips/{trip_id}/receipts/{receipt_id}")
def delete_receipt_api(
    trip_id: int,
    receipt_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> dict[str, int]:
    trip = get_authorized_trip(db, trip_id, current_user.id, require_editor=True)
    receipt = db.execute(
        select(Receipt)
        .join(Expense, Expense.id == Receipt.expense_id)
        .where(Receipt.id == receipt_id, Expense.trip_id == trip.id)
    ).scalar_one_or_none()
    if receipt is None:
        raise HTTPException(status_code=404, detail="Receipt not found")
    _delete_receipt_record(db, receipt)
    return {"deleted": receipt_id}


@router.post("/trips/{trip_id}/receipts/{receipt_id}/delete")
def delete_receipt_form(
    trip_id: int,
    receipt_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    delete_receipt_api(trip_id, receipt_id, db, current_user)
    return RedirectResponse(url=f"/trips/{trip_id}/receipts", status_code=303)
