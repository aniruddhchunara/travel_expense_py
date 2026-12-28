from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

settings = get_settings()
db_url = settings.normalized_database_url

is_sqlite = db_url.startswith("sqlite")
if is_sqlite:
    connect_args: dict = {"check_same_thread": False}
    engine_kwargs: dict = {}
else:
    connect_args = {}
    if "supabase" in db_url.lower() and "sslmode=" not in db_url.lower():
        connect_args["sslmode"] = "require"
    engine_kwargs = {"pool_pre_ping": True, "pool_recycle": 300}

engine = create_engine(db_url, connect_args=connect_args, future=True, **engine_kwargs)

# Enforce foreign keys on SQLite connections
if db_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()