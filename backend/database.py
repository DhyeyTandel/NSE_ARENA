# database.py
import logging
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from config import DATABASE_URL

logger = logging.getLogger(__name__)

engine = create_async_engine(DATABASE_URL, echo=False)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def db_utcnow() -> datetime:
    """Naive UTC 'now' for anything stored in or compared against a
    DateTime column. Every DateTime column in this schema is naive —
    SQLite/aiosqlite silently drops tzinfo on read-back even with
    DateTime(timezone=True) (verified: a value written aware comes back
    with tzinfo=None), so storing an aware value here would just make
    writes and reads inconsistent with each other. This is the
    non-deprecated replacement for datetime.utcnow(): the identical
    naive-UTC value, just not the removed API."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    async with async_session() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _ensure_username_lower_index()
    await _ensure_unique_index(
        "uq_daily_value_portfolio_date", "daily_portfolio_values (portfolio_id, date)",
        "daily value index; a portfolio probably has two values for one date",
    )
    await _ensure_unique_index(
        "uq_trader_score_user_season", "trader_scores (user_id, season_id)",
        "trader score index; a user probably has two scores for one season",
    )


async def _ensure_unique_index(name: str, target: str, problem: str):
    """create_all never adds an index to an existing table, so make sure a
    unique index exists on databases created before it. Idempotent. If
    existing rows already collide the build fails: warn and carry on rather
    than refuse to start. Arguments are trusted constants, never user input."""
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {target}"))
    except Exception as e:
        logger.warning(
            "Could not create %s. Resolve manually. (%s)", problem, type(e).__name__,
        )


async def _ensure_username_lower_index():
    """Case-insensitive username uniqueness, for existing databases."""
    await _ensure_unique_index(
        "ix_users_username_lower", "users (lower(username))",
        "case-insensitive username index; existing usernames probably collide ignoring case",
    )
