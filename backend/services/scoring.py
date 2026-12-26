# services/scoring.py
"""Daily closing values of each portfolio, and the trader scores built on them."""
import asyncio
import logging
import math
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import DailyPortfolioValue, Portfolio, Position, Season, TradeRecord, TraderScore
from engine import market_calendar
from engine.money import to_decimal
from engine.settlement import to_ist
from market_data.fetcher import MarketDataFetcher
from scoring.trader_score import TraderScoreCalculator

logger = logging.getLogger(__name__)

SNAPSHOT_TIME = time(15, 45)  # IST, a little after the close
MIN_DAILY_VALUES = 5

PriceLookup = Callable[[str], Awaitable[float | None]]


def _usable_price(value) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def make_price_lookup(broadcaster) -> PriceLookup:
    """Redis cache first, then yfinance. None if neither has a usable price."""
    async def lookup(ticker: str) -> float | None:
        try:
            cached = await broadcaster.get_cached_price(ticker)
            price = _usable_price((cached or {}).get("price"))
            if price is not None:
                return price
        except Exception as e:  # Redis down: fall through to yfinance
            logger.debug("Price cache read skipped for %s: %s", ticker, e)
        try:
            quote = await asyncio.to_thread(MarketDataFetcher.get_price, ticker)
            return _usable_price(quote.get("price"))
        except Exception as e:
            logger.debug("No quote for %s: %s", ticker, e)
            return None

    return lookup


def snapshot_date(now: datetime) -> date | None:
    """The trading day whose closing values can be recorded at `now` (aware,
    or naive UTC). None between the open and shortly after the close."""
    local = to_ist(now)
    day = local.date()
    if market_calendar.is_trading_day(day):
        if local.time() >= SNAPSHOT_TIME:
            return day
        if local.time() >= market_calendar.MARKET_OPEN:
            return None
    # Quotes still show the previous close and nothing has traded since.
    day -= timedelta(days=1)
    while not market_calendar.is_trading_day(day):
        day -= timedelta(days=1)
    return day


async def record_daily_values(
    db: AsyncSession, season: Season, price_lookup: PriceLookup, *, now: datetime | None = None,
) -> set[int]:
    """Write today's (see snapshot_date) value for every portfolio of
    `season` that lacks one. Commits. Returns the portfolio ids written."""
    day = snapshot_date(now or datetime.now(timezone.utc))
    if day is None or day > to_ist(season.end_date).date():
        return set()
    season_id, season_start, key = season.id, season.start_date, day.isoformat()

    recorded = select(DailyPortfolioValue.portfolio_id).where(DailyPortfolioValue.date == key)
    portfolios = (await db.execute(
        select(Portfolio.id, Portfolio.created_at).where(
            Portfolio.season_id == season_id, Portfolio.id.not_in(recorded),
        )
    )).all()
    pending_ids = [
        p.id for p in portfolios
        if day >= to_ist(max(season_start, p.created_at or season_start)).date()
    ]
    if not pending_ids:
        return set()
    tickers = (await db.execute(
        select(Position.ticker)
        .where(Position.portfolio_id.in_(pending_ids), Position.quantity > 0)
        .distinct()
    )).scalars().all()
    await db.commit()  # no transaction is held open across the network calls

    quotes = await asyncio.gather(*(price_lookup(t) for t in tickers), return_exceptions=True)
    prices = {
        t: price for t, quote in zip(tickers, quotes)
        if not isinstance(quote, BaseException) and (price := _usable_price(quote)) is not None
    }

    written = set()
    for pid in pending_ids:
        cash = (await db.execute(
            select(Portfolio.cash_balance).where(Portfolio.id == pid)
        )).scalar_one()
        lots = (await db.execute(
            select(Position.ticker, Position.quantity)
            .where(Position.portfolio_id == pid, Position.quantity > 0)
        )).all()
        missing = sorted({lot.ticker for lot in lots} - prices.keys())
        if missing:
            # Never substitute average cost: it would record a false flat day
            # for good. A later pass retries.
            logger.warning("No price for %s; daily value of portfolio %s not recorded", missing, pid)
            continue
        total = cash + sum(
            (to_decimal(prices[lot.ticker]) * lot.quantity for lot in lots), Decimal("0")
        )
        db.add(DailyPortfolioValue(
            portfolio_id=pid, date=key,
            total_value=total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        ))
        try:
            await db.commit()
            written.add(pid)
        except IntegrityError:
            await db.rollback()  # another worker recorded it first
    return written


async def update_scores(db: AsyncSession, season_id: int, changed: set[int]) -> int:
    """Upsert one TraderScore per qualifying portfolio of the season: those in
    `changed` (new daily values) and those with no score yet. Commits."""
    portfolios = (await db.execute(
        select(Portfolio.id, Portfolio.user_id).where(Portfolio.season_id == season_id)
    )).all()
    scored_users = set((await db.execute(
        select(TraderScore.user_id).where(TraderScore.season_id == season_id)
    )).scalars().all())

    count = 0
    for pid, user_id in portfolios:
        if pid not in changed and user_id in scored_users:
            continue
        values = [float(v) for v in (await db.execute(
            select(DailyPortfolioValue.total_value)
            .where(DailyPortfolioValue.portfolio_id == pid)
            .order_by(DailyPortfolioValue.date)
        )).scalars().all()]
        if len(values) < MIN_DAILY_VALUES:
            continue
        trades = (await db.execute(
            select(TradeRecord).where(TradeRecord.portfolio_id == pid)
        )).scalars().all()
        if not trades:
            continue  # doing nothing earns no score; readers show the default

        # Stop loss and bet size describe opening a position, so buys only.
        buys = [
            {
                "stop_loss_set": bool(t.stop_loss_set),
                "guardrail_triggered": bool(t.guardrail_triggered),
                "position_size_pct": t.position_size_pct or 0.0,
            }
            for t in trades if t.side == "buy"
        ]
        try:
            result = TraderScoreCalculator().calculate(str(user_id), buys, values)
            fields = {
                name: float(getattr(result, name))
                for name in ("returns_score", "risk_score", "consistency_score", "discipline_score")
            }
            if not all(math.isfinite(v) for v in fields.values()):
                raise ValueError("score is not a finite number")
            fields["final_score"] = int(result.final_score)
            fields["grade"] = str(result.grade)
        except Exception as e:
            logger.warning("Could not score user %s: %s", user_id, e)
            continue

        score = (await db.execute(
            select(TraderScore).where(
                TraderScore.user_id == user_id, TraderScore.season_id == season_id,
            )
        )).scalars().first()
        if score is None:
            score = TraderScore(user_id=user_id, season_id=season_id)
            db.add(score)
        for name, value in fields.items():
            setattr(score, name, value)
        score.calculated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            await db.commit()
            count += 1
        except IntegrityError:
            await db.rollback()  # another worker inserted it first
    return count
