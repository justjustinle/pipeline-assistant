from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import Base


def normalize_url(url: str) -> str:
    """Hosted Postgres (Neon, Azure) hands out postgres:// or postgresql:// URLs.
    SQLAlchemy reads those as psycopg2; we ship psycopg 3, so name it explicitly."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def make_engine(url: str) -> Engine:
    url = normalize_url(url)
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    return create_engine(url, pool_pre_ping=True, connect_args=connect_args)


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def init_db(bind: Engine = engine) -> None:
    # Fine for a demo. In a real project: Alembic migrations run in CI.
    Base.metadata.create_all(bind)


_tables_ready = False


def get_session() -> Iterator[Session]:
    # Serverless hosts may skip the startup hook, so make sure tables exist on first use.
    global _tables_ready
    if not _tables_ready:
        init_db()
        _tables_ready = True
    with SessionLocal() as session:
        yield session
