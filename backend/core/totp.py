import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote


def generate_totp_secret() -> str:
    """Generate a base32-encoded 160-bit secret compatible with Google Authenticator."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _normalize_b32(secret: str) -> bytes:
    cleaned = secret.strip().replace(" ", "").upper()
    pad = "=" * ((8 - len(cleaned) % 8) % 8)
    return base64.b32decode(cleaned + pad, casefold=True)


def totp_code_at(secret: str, timestamp: float | None = None, *, interval: int = 30, digits: int = 6) -> str:
    key = _normalize_b32(secret)
    counter = int((time.time() if timestamp is None else timestamp) // interval)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return f"{code_int:0{digits}d}"


def verify_totp_code(secret: str | None, code: str | None, *, window: int = 1, interval: int = 30) -> bool:
    if not secret or not code:
        return False
    cleaned = code.strip().replace(" ", "")
    if not cleaned.isdigit() or len(cleaned) != 6:
        return False
    now = time.time()
    try:
        for step in range(-window, window + 1):
            expected = totp_code_at(secret, now + step * interval, interval=interval)
            if hmac.compare_digest(expected, cleaned):
                return True
    except Exception:
        return False
    return False


def totp_provisioning_uri(secret: str, email: str, issuer: str = "TravelExpense") -> str:
    label = quote(f"{issuer}:{email}", safe="")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}&algorithm=SHA1&digits=6&period=30"
