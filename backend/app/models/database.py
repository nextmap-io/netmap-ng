import asyncio
from typing import Any

from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

# How long a SQLite write waits for another connection's lock (ms) before
# failing with "database is locked".
SQLITE_BUSY_TIMEOUT_MS = 10000


def _set_sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        # busy_timeout first: switching to WAL needs a lock, and several
        # workers start (and connect) at the same time.
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        # WAL: readers (every traffic poll) no longer block the writer, and
        # the reverse. Persistent in the file; in-memory DBs keep "memory".
        cursor.execute("PRAGMA journal_mode=WAL")
    finally:
        cursor.close()


def make_engine(url: str) -> AsyncEngine:
    new_engine = create_async_engine(url, echo=False)
    if new_engine.dialect.name == "sqlite":
        event.listen(new_engine.sync_engine, "connect", _set_sqlite_pragmas)
    return new_engine


engine = make_engine(get_settings().app_db_url)
# expire_on_commit=False: rows loaded by a handler stay readable after the
# session is committed or closed (see release_db).
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def release_db(session: AsyncSession) -> None:
    """End the session's transaction and give its connection back to the pool.

    Call it in read handlers before awaiting slow external I/O (Observium,
    rrdtool) so a slow Observium cannot hold every pooled SQLite connection.
    close() (not rollback(), which would expire them) detaches the loaded
    rows, which stay readable; lazy relationships must already be loaded.
    """
    await session.close()


class Base(DeclarativeBase):
    pass


async def init_db(attempts: int = 5) -> None:
    """Create missing tables.

    With several uvicorn workers, each one runs this at startup: two workers can
    both see a table as missing and the slower CREATE fails with "already
    exists", aborting startup. Retrying is safe because create_all skips tables
    that now exist.
    """
    for attempt in range(1, attempts + 1):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            return
        except OperationalError as exc:
            if "already exists" not in str(exc) or attempt == attempts:
                raise
            await asyncio.sleep(0.05 * attempt)


async def run_data_migrations() -> None:
    """Idempotent data fixes that must run after the schema exists."""
    from .migrations import migrate_default_scales

    async with async_session() as session:
        await migrate_default_scales(session)


async def get_db():
    async with async_session() as session:
        yield session
