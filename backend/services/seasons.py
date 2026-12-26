# services/seasons.py
"""Season length, end-of-season check and rollover to the next season."""
import logging
import re
from datetime import datetime, time, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import db_utcnow
from db.models import Portfolio, Season, User
from engine.money import to_decimal
from engine.settlement import IST, to_ist

logger = logging.getLogger(__name__)

SEASON_DAYS = 30
# After the market close and after that day's closing snapshot.
SEASON_END_TIME = time(18, 30)  # IST
SEASON_ENDED_DETAIL = "Season has ended. The next season starts shortly."


def _naive_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def season_end_date(start: datetime) -> datetime:
    """18:30 IST, SEASON_DAYS after the IST date of `start`, as naive UTC."""
    day = to_ist(start).date() + timedelta(days=SEASON_DAYS)
    return _naive_utc(IST.localize(datetime.combine(day, SEASON_END_TIME)))


def has_ended(season: Season, now: datetime) -> bool:
    return _naive_utc(season.end_date) <= _naive_utc(now)


async def _next_name(db: AsyncSession, old_name: str) -> str:
    match = re.search(r"(\d+)\s*$", old_name)
    if match:
        return f"{old_name[:match.start(1)]}{int(match.group(1)) + 1}"
    count = (await db.execute(select(func.count(Season.id)))).scalar_one()
    return f"Season {count + 1}"


async def roll_over_season_if_due(
    db: AsyncSession, *, now: datetime | None = None,
) -> Season | None:
    """End the active season if its end_date has passed and start the next
    one with a fresh portfolio for every user. Commits. Returns the new
    season, or None if nothing was due or another worker got there first."""
    now = _naive_utc(now) if now else db_utcnow()
    season = (await db.execute(
        select(Season)
        .where(Season.is_active == True)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if not season or not has_ended(season, now):
        await db.rollback()
        return None

    old_name, capital = season.name, season.starting_capital
    try:
        # Guarded: with_for_update() does nothing on SQLite.
        closed = await db.execute(
            update(Season)
            .where(Season.id == season.id, Season.is_active == True)
            .values(is_active=False)
        )
        if closed.rowcount == 0:
            await db.rollback()
            return None

        new_season = Season(
            name=await _next_name(db, old_name),
            start_date=now,
            end_date=season_end_date(now),
            starting_capital=capital,
            is_active=True,
        )
        db.add(new_season)
        await db.flush()
        for user_id in (await db.execute(select(User.id))).scalars().all():
            db.add(Portfolio(
                user_id=user_id,
                season_id=new_season.id,
                cash_balance=to_decimal(capital),
                created_at=now,
            ))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        logger.info("Season rollover already done by another worker")
        return None

    logger.info("%s ended; started %s", old_name, new_season.name)
    return new_season
