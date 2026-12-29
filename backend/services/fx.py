from decimal import Decimal, InvalidOperation
import time

import httpx

from backend.config import get_settings
from backend.services.money import quantize_fx

_CACHE_TTL_SECONDS = 900.0  # 15 minutes
_FX_CACHE: dict[tuple[str, str], tuple[float, Decimal, str | None]] = {}


def clear_fx_cache() -> None:
    _FX_CACHE.clear()


def _normalize_code(code: str) -> str:
    clean = (code or "").strip().upper()
    if len(clean) != 3 or not clean.isalpha():
        raise ValueError("Currency code must be a 3-letter ISO code.")
    return clean


def _fetch_frankfurter(client: httpx.Client, src: str, dst: str) -> tuple[Decimal, str | None]:
    resp = client.get(
        "https://api.frankfurter.dev/v1/latest",
        params={"from": src, "to": dst},
    )
    resp.raise_for_status()
    payload = resp.json()
    raw_rate = payload.get("rates", {}).get(dst)
    if raw_rate is None:
        raise ValueError("Rate missing from Frankfurter response.")
    return quantize_fx(Decimal(str(raw_rate))), payload.get("date")


def _fetch_open_er_api(client: httpx.Client, src: str, dst: str) -> tuple[Decimal, str | None]:
    resp = client.get(f"https://open.er-api.com/v6/latest/{src}")
    resp.raise_for_status()
    payload = resp.json()
    raw_rate = payload.get("rates", {}).get(dst)
    if raw_rate is None:
        raise ValueError("Rate missing from open.er-api response.")
    rate_date = payload.get("time_last_update_utc")
    # Shorten RFC date string like "Mon, 28 Dec 2026 00:02:32 +0000" to clean date if present
    if isinstance(rate_date, str) and len(rate_date) >= 16:
        parts = rate_date.split()
        if len(parts) >= 4:
            rate_date = " ".join(parts[1:4])
    return quantize_fx(Decimal(str(raw_rate))), rate_date


def fetch_fx_rate(from_currency: str, to_currency: str) -> dict[str, str | None]:
    """
    Looks up live FX conversion rate (1 from_currency -> X to_currency).
    Tries Frankfurter (with redirect support) first, falls back to open.er-api.com
    for currencies like AED, caches for 15 min, and gracefully falls back to manual mode.
    """
    src = _normalize_code(from_currency)
    dst = _normalize_code(to_currency)

    if src == dst:
        return {
            "from": src,
            "to": dst,
            "rate": "1.00000000",
            "source": "identity",
            "date": None,
            "error": None,
        }

    now = time.monotonic()
    cached = _FX_CACHE.get((src, dst))
    if cached is not None and (now - cached[0]) < _CACHE_TTL_SECONDS:
        _, rate_val, rate_date = cached
        return {
            "from": src,
            "to": dst,
            "rate": f"{rate_val:.8f}",
            "source": "cache",
            "date": rate_date,
            "error": None,
        }

    timeout = get_settings().fx_api_timeout_seconds
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            for provider in (_fetch_frankfurter, _fetch_open_er_api):
                try:
                    rate_q, rate_date = provider(client, src, dst)
                    if rate_q <= Decimal("0"):
                        continue
                    _FX_CACHE[(src, dst)] = (now, rate_q, rate_date)
                    return {
                        "from": src,
                        "to": dst,
                        "rate": f"{rate_q:.8f}",
                        "source": "live",
                        "date": rate_date,
                        "error": None,
                    }
                except (httpx.HTTPError, ValueError, InvalidOperation, KeyError):
                    continue
    except (httpx.HTTPError, ValueError, InvalidOperation, KeyError):
        pass

    return {
        "from": src,
        "to": dst,
        "rate": None,
        "source": "manual",
        "date": None,
        "error": f"Live {src}→{dst} rate unavailable. Enter the rate manually.",
    }
