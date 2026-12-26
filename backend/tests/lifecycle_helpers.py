"""Shared setup for the settlement / season / scoring tests: a throwaway
SQLite database and real trades at fixed clock times."""
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import pytz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database import Base
from db.models import Portfolio, Position, Season, User
from services.trading import execute_validated_trade

IST = pytz.timezone("Asia/Kolkata")


def ist(month, day, hour=10, minute=0):
    """A 2026 IST wall-clock time as an aware datetime."""
    return IST.localize(datetime(2026, month, day, hour, minute))


def utc_naive(month, day, hour=10, minute=0):
    """The same instant the way the database stores it."""
    return ist(month, day, hour, minute).astimezone(timezone.utc).replace(tzinfo=None)


async def make_db(start=None, end=None, users=("alice",)):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    start = start or utc_naive(3, 2, 9, 0)
    async with sm() as db:
        season = Season(name="Season 1", start_date=start,
                        end_date=end or utc_naive(12, 1, 18, 30),
                        starting_capital=100000.0, is_active=True)
        db.add(season)
        await db.flush()
        for name in users:
            user = User(username=name, email=f"{name}@x.io", hashed_password="x",
                        is_ai=name == "ai")
            db.add(user)
            await db.flush()
            db.add(Portfolio(user_id=user.id, season_id=season.id,
                             cash_balance=Decimal("100000"), created_at=start))
        await db.commit()
    return engine, sm


@contextmanager
def clock(at):
    """Freeze the trade path's clocks (market-hours check and settlement)."""
    with patch("engine.validator.datetime") as validator_dt, \
            patch("services.trading.datetime") as trading_dt:
        for mock in (validator_dt, trading_dt):
            mock.now.return_value = at
            mock.side_effect = lambda *a, **kw: datetime(*a, **kw)
        yield


async def portfolio_of(db, username="alice", season_id=None):
    query = select(Portfolio).join(User).where(User.username == username)
    if season_id is not None:
        query = query.where(Portfolio.season_id == season_id)
    return (await db.execute(query.order_by(Portfolio.id))).scalars().first()


async def trade(sm, side, qty, at, price=1000.0, ticker="RELIANCE", username="alice"):
    async with sm() as db:
        pf = await portfolio_of(db, username)
        with clock(at):
            result = await execute_validated_trade(
                db, user_id=pf.user_id, portfolio=pf, ticker=ticker, side=side,
                order_type="market", quantity=qty, current_price=price,
                previous_close=price, stop_loss_price=price * 0.9,
            )
        await db.commit()
        return result


async def lots(sm, username="alice"):
    async with sm() as db:
        pf = await portfolio_of(db, username)
        rows = (await db.execute(
            select(Position).where(Position.portfolio_id == pf.id).order_by(Position.id)
        )).scalars().all()
        return [(p.ticker, p.state, p.quantity, float(p.avg_price), p.settlement_date) for p in rows]
