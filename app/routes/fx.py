from fastapi import APIRouter, Depends, HTTPException, Query

from app.models import User
from app.routes.auth import require_user
from app.services.fx import fetch_fx_rate

router = APIRouter(prefix="/api/fx", tags=["fx"])


@router.get("")
def get_fx_rate(
    from_currency: str = Query(..., min_length=3, max_length=3),
    to_currency: str = Query(..., min_length=3, max_length=3),
    _current_user: User = Depends(require_user),
) -> dict[str, str | None]:
    try:
        return fetch_fx_rate(from_currency, to_currency)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
