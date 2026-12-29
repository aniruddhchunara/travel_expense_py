from fastapi import Depends, HTTPException

from backend.models import User
from backend.routes.auth import require_user


def require_super_admin(current_user: User = Depends(require_user)) -> User:
    """Server-side RBAC guard for the private /admin control plane.

    Never trusts client-supplied roles, query parameters, or headers.
    """
    if not current_user.is_active or (current_user.role or "").strip() != "super_admin":
        raise HTTPException(status_code=403, detail="Super admin access required")
    return current_user
