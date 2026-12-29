from sqlalchemy.orm import Session

from backend.models import SiteSetting

BANNER_KEY = "announcement_banner"


def get_site_banner(db: Session) -> str | None:
    row = db.get(SiteSetting, BANNER_KEY)
    if row is None or not row.value:
        return None
    cleaned = row.value.strip()
    return cleaned or None


def set_site_banner(db: Session, message: str | None) -> str | None:
    cleaned = (message or "").strip()[:280] or None
    row = db.get(SiteSetting, BANNER_KEY)
    if row is None:
        if cleaned is not None:
            db.add(SiteSetting(key=BANNER_KEY, value=cleaned))
    else:
        row.value = cleaned
    db.commit()
    return cleaned
