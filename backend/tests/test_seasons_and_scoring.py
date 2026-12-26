"""Season rollover, daily values, trader scores and the maintenance pass."""
import time
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

import database
import services.maintenance as maintenance
from database import get_db
from db.models import (DailyPortfolioValue, Portfolio, Position, Season,
                       TradeRecord, TraderScore, User)
from engine.models import Order, OrderSide, OrderType
from main import app
from services.scoring import (make_price_lookup, record_daily_values, snapshot_date,
                              update_scores)
from services.seasons import roll_over_season_if_due, season_end_date
from services.trading import TradeRejected
from tests.lifecycle_helpers import ist, lots, make_db, portfolio_of, trade, utc_naive

END = utc_naive(3, 31, 18, 30)


@pytest_asyncio.fixture
async def sm():
    engine, maker = await make_db(end=END, users=("alice", "bob", "ai"))
    yield maker
    await engine.dispose()


def prices(value=1000.0):
    async def lookup(ticker):
        return value
    return lookup


async def all_rows(sm, model):
    async with sm() as db:
        return (await db.execute(select(model).order_by(model.id))).scalars().all()


async def record(sm, at, lookup=None):
    async with sm() as db:
        season = (await db.execute(select(Season).where(Season.is_active == True))).scalar_one()
        season_id = season.id
        written = await record_daily_values(db, season, lookup or prices(), now=at)
        await update_scores(db, season_id, written)
    return written


async def roll(sm, at):
    async with sm() as db:
        return await roll_over_season_if_due(db, now=at)


# ---- seasons --------------------------------------------------------------

def test_season_end_is_1830_ist_thirty_days_later():
    assert season_end_date(utc_naive(3, 1, 23, 50)) == utc_naive(3, 31, 18, 30)


@pytest.mark.asyncio
async def test_rollover_not_due_changes_nothing(sm):
    assert await roll(sm, ist(3, 31, 18, 29)) is None
    assert [(s.name, s.is_active) for s in await all_rows(sm, Season)] == [("Season 1", True)]
    assert len(await all_rows(sm, Portfolio)) == 3


@pytest.mark.asyncio
async def test_rollover_starts_fresh_and_keeps_history(sm):
    await trade(sm, "buy", 10, ist(3, 16))
    old_cash = [p.cash_balance for p in await all_rows(sm, Portfolio)]

    new = await roll(sm, ist(4, 20, 12))  # long after: the server was off
    assert await roll(sm, ist(4, 20, 12)) is None

    assert (new.name, new.start_date) == ("Season 2", utc_naive(4, 20, 12))
    assert new.end_date == utc_naive(5, 20, 18, 30)
    assert [s.is_active for s in await all_rows(sm, Season)] == [False, True]
    portfolios = await all_rows(sm, Portfolio)
    assert [p.cash_balance for p in portfolios[:3]] == old_cash
    assert [(p.season_id, p.cash_balance) for p in portfolios[3:]] == [(new.id, Decimal("100000"))] * 3
    assert len({p.user_id for p in portfolios[3:]}) == 3
    assert len(await all_rows(sm, Position)) == 1 and len(await all_rows(sm, TradeRecord)) == 1


@pytest.mark.asyncio
async def test_ai_trade_refused_after_season_end(sm, monkeypatch):
    import ai.execution as execution_module
    monkeypatch.setattr(execution_module, "async_session", sm)
    ai_id = next(u.id for u in await all_rows(sm, User) if u.is_ai)
    order = Order(user_id="ai_agent", ticker="RELIANCE", side=OrderSide.BUY,
                  order_type=OrderType.MARKET, quantity=1)
    with patch.object(execution_module, "db_utcnow", return_value=utc_naive(4, 1)), \
            pytest.raises(TradeRejected, match="Season has ended"):
        await execution_module.AIOrderExecutionService(ai_id).submit(
            order, {"RELIANCE": {"price": 1000.0, "previous_close": 1000.0}})
    assert await all_rows(sm, TradeRecord) == []


@pytest.mark.asyncio
async def test_trade_route_refused_after_season_end(sm):
    async def override():
        async with sm() as session:
            yield session

    app.dependency_overrides[get_db] = override
    app.state.broadcaster = AsyncMock()
    app.state.broadcaster.get_cached_price = AsyncMock(return_value={
        "price": 1000.0, "previous_close": 1000.0, "fetched_at": time.time()})
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/auth/register", json={
                "username": "carol", "email": "carol@x.io", "password": "password123"})
            headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
            with patch("api.routes.trades.db_utcnow", return_value=utc_naive(4, 1)):
                resp = await client.post("/trades", headers=headers, json={
                    "ticker": "RELIANCE", "side": "buy", "quantity": 1})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert resp.status_code == 400 and "Season has ended" in resp.json()["detail"]


# ---- daily values ---------------------------------------------------------

@pytest.mark.parametrize("now,expected", [
    (ist(3, 16, 16, 0), date(2026, 3, 16)),    # after close
    (ist(3, 16, 15, 45), date(2026, 3, 16)),
    (ist(3, 16, 15, 44), None),
    (ist(3, 16, 9, 15), None),                 # mid session
    (ist(3, 16, 9, 14), date(2026, 3, 13)),    # before open: Friday
    (ist(3, 14, 12, 0), date(2026, 3, 13)),    # Saturday
    (ist(3, 3, 17, 0), date(2026, 3, 2)),      # Holi
    (utc_naive(3, 16, 16, 0), date(2026, 3, 16)),
])
def test_snapshot_date(now, expected):
    assert snapshot_date(now) == expected


@pytest.mark.asyncio
async def test_value_includes_every_lot_and_is_recorded_once_a_day(sm):
    await trade(sm, "buy", 10, ist(3, 16))
    await trade(sm, "buy", 5, ist(3, 17))
    assert len(await record(sm, ist(3, 17, 16), prices(1100.0))) == 3
    assert await record(sm, ist(3, 17, 17), prices(1200.0)) == set()

    values = await all_rows(sm, DailyPortfolioValue)
    assert len(values) == 3
    async with sm() as db:
        pf = await portfolio_of(db)
    mine = next(v for v in values if v.portfolio_id == pf.id)
    assert mine.total_value == pf.cash_balance + Decimal("16500")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, float("nan"), 0.0])
async def test_missing_price_skips_the_portfolio_until_a_later_pass(sm, bad):
    await trade(sm, "buy", 10, ist(3, 16))
    assert len(await record(sm, ist(3, 16, 16), prices(bad))) == 2  # the cash-only ones
    assert len(await record(sm, ist(3, 16, 17))) == 1
    assert len(await all_rows(sm, DailyPortfolioValue)) == 3


@pytest.mark.asyncio
async def test_no_values_outside_the_season_or_before_joining(sm):
    assert await record(sm, ist(3, 1, 12)) == set()   # before the season
    assert await record(sm, ist(4, 1, 16)) == set()   # after it
    async with sm() as db:
        (await portfolio_of(db)).created_at = utc_naive(3, 14, 12)
        await db.commit()
    assert len(await record(sm, ist(3, 14, 13))) == 2  # Friday 13th predates alice


@pytest.mark.asyncio
async def test_price_lookup_falls_back_when_redis_is_down():
    broadcaster = AsyncMock()
    broadcaster.get_cached_price.side_effect = ConnectionError("down")
    with patch("market_data.fetcher.MarketDataFetcher.get_price", return_value={"price": 5.0}):
        assert await make_price_lookup(broadcaster)("TCS") == 5.0
    with patch("market_data.fetcher.MarketDataFetcher.get_price", side_effect=RuntimeError):
        assert await make_price_lookup(broadcaster)("TCS") is None


# ---- scores ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_score_written_after_five_values_then_updated_and_only_for_traders(sm):
    await trade(sm, "buy", 10, ist(3, 9))
    for day in (9, 10, 11, 12):
        await record(sm, ist(3, day, 16), prices(1000.0 + day))
    assert await all_rows(sm, TraderScore) == []

    await record(sm, ist(3, 13, 16), prices(1020.0))
    [first] = await all_rows(sm, TraderScore)
    assert 300 <= first.final_score <= 900 and first.discipline_score == 100.0

    await record(sm, ist(3, 16, 16), prices(500.0))
    [second] = await all_rows(sm, TraderScore)  # bob never traded: no score
    assert second.id == first.id and second.final_score < first.final_score


@pytest.mark.asyncio
async def test_score_endpoint_returns_the_active_season(sm, monkeypatch):
    monkeypatch.setattr(database, "async_session", sm)
    new = await roll(sm, ist(4, 1))
    async with sm() as db:
        user_id = (await portfolio_of(db)).user_id
        for season_id, value in ((new.id - 1, 800), (new.id, 640)):
            db.add(TraderScore(user_id=user_id, season_id=season_id, final_score=value))
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"/score/{user_id}")).json()["final_score"] == 640
        async with sm() as db:
            await db.execute(text("DELETE FROM trader_scores WHERE season_id = :s"), {"s": new.id})
            await db.commit()
        assert (await client.get(f"/score/{user_id}")).json()["final_score"] == 300


@pytest.mark.asyncio
async def test_unique_indexes_are_added_to_existing_tables(caplog):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(50))"))
        await conn.execute(text("CREATE TABLE daily_portfolio_values (portfolio_id INT, date TEXT)"))
        await conn.execute(text("CREATE TABLE trader_scores (user_id INT, season_id INT)"))
        await conn.execute(text("INSERT INTO trader_scores VALUES (1, 1), (1, 1)"))
    with patch.object(database, "engine", engine), \
            patch.object(database.Base.metadata, "create_all"), caplog.at_level("WARNING"):
        await database.init_db()
    assert "trader score index" in caplog.text
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO daily_portfolio_values VALUES (1, 'd')"))
        with pytest.raises(IntegrityError):
            await conn.execute(text("INSERT INTO daily_portfolio_values VALUES (1, 'd')"))
    await engine.dispose()


# ---- maintenance pass -----------------------------------------------------

@pytest.mark.asyncio
async def test_pass_settles_snapshots_then_rolls_over(sm, monkeypatch):
    monkeypatch.setattr(database, "async_session", sm)
    await trade(sm, "buy", 10, ist(3, 27))
    await maintenance.run_maintenance(prices(), now=ist(3, 31, 18, 35))
    await maintenance.run_maintenance(prices(), now=ist(3, 31, 18, 40))

    # 31 March 2026 is a holiday, so the final values are the 30th's.
    values = await all_rows(sm, DailyPortfolioValue)
    assert (await lots(sm))[0][1] == "confirmed"
    assert [s.name for s in await all_rows(sm, Season)] == ["Season 1", "Season 2"]
    old = [v for v in values if v.portfolio_id <= 3]
    assert [v.date for v in old] == ["2026-03-30"] * 3


@pytest.mark.asyncio
async def test_a_failing_step_does_not_block_the_others(sm, monkeypatch):
    monkeypatch.setattr(database, "async_session", sm)
    await trade(sm, "buy", 10, ist(3, 30))
    monkeypatch.setattr(maintenance, "record_daily_values", AsyncMock(side_effect=RuntimeError))

    await maintenance.run_maintenance(prices(), now=ist(4, 1, 19))

    assert (await lots(sm))[0][1] == "confirmed"
    assert len(await all_rows(sm, Season)) == 2


@pytest.mark.asyncio
async def test_scheduler_runs_a_first_pass_without_blocking_start(monkeypatch):
    import asyncio
    ran = asyncio.Event()

    async def fake(lookup):
        ran.set()

    monkeypatch.setattr(maintenance, "run_maintenance", fake)
    scheduler = maintenance.MaintenanceScheduler()
    scheduler.start(AsyncMock())
    try:
        assert not ran.is_set()
        await asyncio.wait_for(ran.wait(), 2)
    finally:
        scheduler.stop()
