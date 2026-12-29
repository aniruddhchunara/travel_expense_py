import hashlib
import hmac
import secrets
from itsdangerous import BadSignature, URLSafeTimedSerializer

from backend.config import get_settings

settings = get_settings()
_serializer = URLSafeTimedSerializer(settings.secret_key, salt="roamledger-session")
_invite_serializer = URLSafeTimedSerializer(settings.secret_key, salt="roamledger-trip-invite")
_reset_serializer = URLSafeTimedSerializer(settings.secret_key, salt="roamledger-password-reset")
SESSION_COOKIE = "roamledger_session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 14  # 14 days
ADMIN_SESSION_MAX_AGE_SECONDS = 60 * 60 * 12  # 12 hours for super_admin
INVITE_MAX_AGE_SECONDS = 60 * 60 * 24 * 7  # 7 days
RESET_MAX_AGE_SECONDS = 60 * 30  # 30 minutes


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, digest = stored_hash.split("$", 1)
    except ValueError:
        return False
    check = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return hmac.compare_digest(check, digest)


def create_session_token(user_id: int, *, is_admin: bool = False) -> str:
    payload: dict[str, object] = {"uid": user_id}
    if is_admin:
        payload["adm"] = True
    return _serializer.dumps(payload)


def read_session_user_id(token: str | None) -> int | None:
    if not token:
        return None
    try:
        # Peek payload within outer max age, then enforce shorter 12h TTL for admin sessions
        data = _serializer.loads(token, max_age=SESSION_MAX_AGE_SECONDS)
        if data.get("adm"):
            data = _serializer.loads(token, max_age=ADMIN_SESSION_MAX_AGE_SECONDS)
        return int(data["uid"])
    except (BadSignature, KeyError, ValueError):
        return None


def create_trip_invite_token(trip_id: int, role: str = "editor") -> str:
    safe_role = role if role in ("editor", "viewer") else "editor"
    return _invite_serializer.dumps({"tid": int(trip_id), "role": safe_role})


def read_trip_invite_token(token: str | None) -> tuple[int, str] | None:
    if not token:
        return None
    try:
        data = _invite_serializer.loads(token, max_age=INVITE_MAX_AGE_SECONDS)
        trip_id = int(data["tid"])
        role = str(data.get("role", "editor")).lower()
        if role not in ("editor", "viewer"):
            return None
        return trip_id, role
    except (BadSignature, KeyError, ValueError):
        return None


def password_fingerprint(password_hash: str | None) -> str:
    """Short digest of the current password hash so reset tokens auto-expire on change."""
    raw = (password_hash or "unset").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def create_password_reset_token(user_id: int, password_hash: str | None) -> str:
    return _reset_serializer.dumps({"uid": int(user_id), "fp": password_fingerprint(password_hash)})


def read_password_reset_token(token: str | None) -> tuple[int, str] | None:
    if not token:
        return None
    try:
        data = _reset_serializer.loads(token, max_age=RESET_MAX_AGE_SECONDS)
        return int(data["uid"]), str(data["fp"])
    except (BadSignature, KeyError, ValueError):
        return None