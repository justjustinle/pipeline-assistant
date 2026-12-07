"""Engines and sessions for the three databases (see app/config.py)."""
from collections.abc import Iterator
from dataclasses import dataclass, field

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, settings
from app.models import Base
from app.sources.models import JobsBase, SimBase
from app.views import create_views


def normalize_url(url: str) -> str:
    """Hosted Postgres (Neon, Azure) hands out postgres:// or postgresql:// URLs.
    SQLAlchemy reads those as psycopg2; we ship psycopg 3, so name it explicitly."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def make_engine(url: str, read_only: bool = False) -> Engine:
    url = normalize_url(url)
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})
    connect_args = {}
    if read_only:
        # Postgres refuses any write on these connections, whatever the credentials.
        # In production we'd also log in as a role that only has SELECT.
        connect_args["options"] = "-c default_transaction_read_only=on"
    return create_engine(url, pool_pre_ping=True, pool_size=3, max_overflow=2, connect_args=connect_args)


@dataclass
class Databases:
    dashboard: Engine
    sim: Engine
    jobs_app: Engine          # the jobs app's own writer (used only by the simulator)
    jobs_app_reader: Engine   # what our sync uses: read-only
    _ready: bool = field(default=False, repr=False)

    @classmethod
    def from_settings(cls, s: Settings) -> "Databases":
        return cls(
            dashboard=make_engine(s.database_url),
            sim=make_engine(s.sim_database_url),
            jobs_app=make_engine(s.jobs_database_url),
            jobs_app_reader=make_engine(s.jobs_reader_database_url or s.jobs_database_url, read_only=True),
        )

    def init(self) -> None:
        """Create tables and views. Fine for a demo; a real project runs Alembic in CI."""
        if self._ready:
            return
        Base.metadata.create_all(self.dashboard)
        create_views(self.dashboard)
        SimBase.metadata.create_all(self.sim)
        JobsBase.metadata.create_all(self.jobs_app)
        self._ready = True

    def dashboard_session(self) -> Session:
        return sessionmaker(self.dashboard, expire_on_commit=False)()

    def sim_session(self) -> Session:
        return sessionmaker(self.sim, expire_on_commit=False)()

    def jobs_app_session(self) -> Session:
        return sessionmaker(self.jobs_app, expire_on_commit=False)()


_dbs: Databases | None = None


def get_databases() -> Databases:
    global _dbs
    if _dbs is None:
        _dbs = Databases.from_settings(settings)
    _dbs.init()
    return _dbs


def get_session() -> Iterator[Session]:
    with get_databases().dashboard_session() as session:
        yield session
