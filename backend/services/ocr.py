import base64
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any

import httpx

from backend.config import get_settings

ALLOWED_CATEGORIES = {"food", "transport", "stay", "activity", "other"}

_CURRENCY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("INR", re.compile(r"(₹|\bINR\b|\bRs\.?\s*\d)", re.IGNORECASE)),
    ("USD", re.compile(r"(\$\s*\d|\bUSD\b)", re.IGNORECASE)),
    ("EUR", re.compile(r"(€|\bEUR\b)", re.IGNORECASE)),
    ("GBP", re.compile(r"(£|\bGBP\b)", re.IGNORECASE)),
    ("AED", re.compile(r"\bAED\b", re.IGNORECASE)),
    ("SGD", re.compile(r"\bSGD\b", re.IGNORECASE)),
    ("THB", re.compile(r"(฿|\bTHB\b)", re.IGNORECASE)),
    ("JPY", re.compile(r"(¥|\bJPY\b)", re.IGNORECASE)),
]

_CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("food", ("restaurant", "cafe", "coffee", "dinner", "lunch", "breakfast", "pizza", "burger", "bakery", "bar", "swiggy", "zomato", "bistro", "kitchen", "meal", "food", "tea", "chai")),
    ("transport", ("uber", "ola", "lyft", "taxi", "cab", "metro", "bus", "train", "rail", "flight", "airline", "indigo", "air india", "fuel", "petrol", "diesel", "toll", "parking", "ferry", "rapido")),
    ("stay", ("hotel", "resort", "hostel", "airbnb", "oyo", "lodge", "inn", "villa", "homestay", "check-in", "night stay", "room charge")),
    ("activity", ("ticket", "museum", "park", "tour", "safari", "cruise", "trek", "spa", "entry fee", "concert", "cinema", "movie", "adventure", "booking")),
]

_TOTAL_LINE_RE = re.compile(
    r"(grand\s+total|total\s+amount|amount\s+due|net\s+payable|balance\s+due|\btotal\b)",
    re.IGNORECASE,
)
_SUBTOTAL_RE = re.compile(r"\bsub\s*[-]?\s*total\b", re.IGNORECASE)
_AMOUNT_RE = re.compile(r"(?:₹|\$|€|£|¥|INR|USD|EUR|GBP|Rs\.?)?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})|\d+(?:\.\d{1,2})?)", re.IGNORECASE)

_HEADER_SKIP_RE = re.compile(
    r"^(tax\s+invoice|invoice|receipt|cash\s+memo|bill|order\s+summary|duplicate|copy|welcome|thank\s+you|gstin|phone|tel|fax|date|time|www\.)",
    re.IGNORECASE,
)


def _infer_category(text: str) -> str:
    low = text.lower()
    for cat, words in _CATEGORY_KEYWORDS:
        if any(w in low for w in words):
            return cat
    return "other"


def _infer_currency(text: str) -> str | None:
    for code, pat in _CURRENCY_PATTERNS:
        if pat.search(text):
            return code
    return None


def _parse_amount_str(raw: str) -> Decimal | None:
    try:
        val = Decimal(raw.replace(",", "").strip())
    except InvalidOperation:
        return None
    if val <= Decimal("0.00") or val > Decimal("10000000.00"):
        return None
    return val.quantize(Decimal("0.01"))


def _infer_date(text: str) -> str | None:
    # 1. ISO YYYY-MM-DD
    for m in re.finditer(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            pass

    # 2. DD/MM/YYYY or DD-MM-YYYY
    for m in re.finditer(r"\b(\d{1,2})[-/](\d{1,2})[-/](20\d{2})\b", text):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            pass

    # 3. DD Mon YYYY (e.g. 21 Dec 2026)
    for m in re.finditer(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(20\d{2})\b", text):
        snippet = f"{m.group(1)} {m.group(2)[:3]} {m.group(3)}"
        try:
            return datetime.strptime(snippet, "%d %b %Y").date().isoformat()
        except ValueError:
            pass

    return None


def parse_receipt_text(text: str) -> dict[str, Any]:
    """Best-effort pure-Python parser for raw receipt OCR text."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]

    title = None
    for ln in lines[:8]:
        if _HEADER_SKIP_RE.match(ln):
            continue
        if len(ln) < 3 or not re.search(r"[A-Za-z]", ln):
            continue
        # Skip lines that are mostly digits / phone / dates
        alpha_count = sum(1 for ch in ln if ch.isalpha())
        if alpha_count < 3:
            continue
        title = ln[:80]
        break

    total_candidates: list[Decimal] = []
    fallback_candidates: list[Decimal] = []
    for ln in lines:
        matches = [_parse_amount_str(m.group(1)) for m in _AMOUNT_RE.finditer(ln)]
        nums = [n for n in matches if n is not None]
        if not nums:
            continue
        if _TOTAL_LINE_RE.search(ln) and not _SUBTOTAL_RE.search(ln):
            total_candidates.extend(nums)
        # Prefer decimal numbers as fallback amounts (avoids picking phone/zip integers)
        if re.search(r"\d+\.\d{2}\b", ln):
            fallback_candidates.extend(nums)

    amount_val: Decimal | None = None
    if total_candidates:
        amount_val = max(total_candidates)
    elif fallback_candidates:
        amount_val = max(fallback_candidates)

    return {
        "title": title,
        "amount": f"{amount_val:.2f}" if amount_val is not None else None,
        "currency": _infer_currency(text),
        "date": _infer_date(text),
        "category": _infer_category(text),
    }


def _normalize_scan_result(raw: dict[str, Any]) -> dict[str, Any]:
    title = str(raw.get("title") or "").strip()[:120] or None

    amount_str = None
    raw_amt = raw.get("amount")
    if raw_amt not in (None, ""):
        cleaned = re.sub(r"[^0-9.]", "", str(raw_amt))
        parsed = _parse_amount_str(cleaned) if cleaned else None
        if parsed is not None:
            amount_str = f"{parsed:.2f}"

    currency = str(raw.get("currency") or "").strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        currency = None

    date_str = None
    raw_date = str(raw.get("date") or "").strip()
    if raw_date:
        date_str = _infer_date(raw_date)

    category = str(raw.get("category") or "").strip().lower()
    if category not in ALLOWED_CATEGORIES:
        category = _infer_category(title or "")

    return {
        "title": title,
        "amount": amount_str,
        "currency": currency,
        "date": date_str,
        "category": category,
    }


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("No JSON object returned by OCR model")
    return json.loads(cleaned[start : end + 1])


class ReceiptOCRUnavailable(RuntimeError):
    """Raised when no OCR backend is configured."""


def scan_receipt_bytes(payload: bytes, content_type: str) -> dict[str, Any]:
    """Extract receipt fields using the Gemini Vision REST API."""
    settings = get_settings()
    api_key = (settings.gemini_api_key or "").strip()
    if not api_key:
        raise ReceiptOCRUnavailable(
            "Receipt OCR is not configured yet. Add GEMINI_API_KEY to .env to enable automatic receipt scanning."
        )

    model = (settings.gemini_model or "gemini-2.5-flash").strip()
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    prompt = (
        "Extract expense details from this receipt image or PDF. "
        "Return ONLY a valid JSON object with keys: "
        '"title" (short merchant or item description, max 60 chars), '
        '"amount" (grand total numeric value as a string like "1250.50", no currency symbol), '
        '"currency" (3-letter ISO code like "INR", "USD", "EUR", or null), '
        '"date" (receipt date as "YYYY-MM-DD" or null), '
        '"category" (one of: "food", "transport", "stay", "activity", "other").'
    )
    body = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": content_type,
                            "data": base64.b64encode(payload).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(endpoint, params={"key": api_key}, json=body)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Could not reach receipt OCR service: {exc}") from exc

    try:
        parts = data["candidates"][0]["content"]["parts"]
        text_out = next(
            (p["text"] for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought")),
            parts[0]["text"],
        )
        parsed = _extract_json_object(text_out)
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("OCR service returned an unreadable response.") from exc

    result = _normalize_scan_result(parsed)
    result["source"] = "gemini"
    return result
