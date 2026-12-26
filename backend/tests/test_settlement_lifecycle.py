"""T+1 settlement through the real trade path: buy, wait, sell."""
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from db.models import AIDecision, Position, TradeRecord
from engine.settlement import SettlementEngine
from services.settlement import settle_due_positions
from services.trading import TradeRejected
from tests.lifecycle_helpers import ist, lots, make_db, portfolio_of, trade, utc_naive

# 2026-03-16 is a Monday, 03-17 and 03-18 ordinary trading days.


@pytest_asyncio.fixture
async def sm():
    engine, maker = await make_db()
    yield maker
    await engine.dispose()


async def settle(sm, at):
    async with sm() as db:
        count = await settle_due_positions(db, now=at)
        await db.commit()
    return count


async def cash(sm):
    async with sm() as db:
        return (await portfolio_of(db)).cash_balance


@pytest.mark.parametrize("settlement_date,now,due", [
    ("2026-03-17", ist(3, 17, 17, 59), False),
    ("2026-03-17", ist(3, 17, 18, 0), True),
    ("2026-03-17", ist(3, 18, 10, 0), True),   # overdue, before 6 PM
    ("2026-03-17", ist(3, 16, 23, 0), False),
    ("2026-03-17", utc_naive(3, 17, 18, 0), True),  # naive means UTC
])
def test_due_rule(settlement_date, now, due):
    assert SettlementEngine.is_due(settlement_date, now) is due


@pytest.mark.asyncio
async def test_buy_cannot_be_sold_same_day_then_sells_after_settlement(sm):
    buy = await trade(sm, "buy", 10, ist(3, 16))
    with pytest.raises(TradeRejected, match="Insufficient shares"):
        await trade(sm, "sell", 10, ist(3, 16, 14))
    assert await settle(sm, ist(3, 17, 17, 0)) == 0
    assert await settle(sm, ist(3, 17, 18, 5)) == 1

    sell = await trade(sm, "sell", 10, ist(3, 18), price=1100.0)

    assert await lots(sm) == []
    expected = (Decimal("100000") - buy.total_cost
                + Decimal("1100") * 10 - sell.fees.total)
    assert await cash(sm) == expected.quantize(Decimal("0.01"))


@pytest.mark.asyncio
async def test_sell_settles_lazily_without_the_maintenance_pass(sm):
    await trade(sm, "buy", 10, ist(3, 16))
    await trade(sm, "sell", 4, ist(3, 18))  # nothing ran in between
    assert await lots(sm) == [("RELIANCE", "confirmed", 6, 1000.0, "2026-03-17")]


@pytest.mark.asyncio
async def test_overdue_lot_settles_in_the_morning(sm):
    await trade(sm, "buy", 10, ist(3, 16))
    assert await settle(sm, ist(3, 18, 10, 0)) == 1
    assert (await lots(sm))[0][1] == "confirmed"


@pytest.mark.asyncio
async def test_buying_into_a_holding_does_not_make_new_shares_sellable(sm):
    await trade(sm, "buy", 10, ist(3, 16))
    await settle(sm, ist(3, 17, 19))
    await trade(sm, "buy", 5, ist(3, 18))

    assert [(state, qty) for _, state, qty, _, _ in await lots(sm)] == [
        ("confirmed", 10), ("pending", 5)]
    with pytest.raises(TradeRejected, match="Available: 10"):
        await trade(sm, "sell", 11, ist(3, 18, 11))


@pytest.mark.asyncio
async def test_same_day_buys_merge_and_other_days_stay_separate_until_settled(sm):
    await trade(sm, "buy", 10, ist(3, 16, 10), price=1000.0)
    await trade(sm, "buy", 10, ist(3, 16, 11), price=1040.0)
    await trade(sm, "buy", 20, ist(3, 17, 10), price=1100.0)

    assert await lots(sm) == [
        ("RELIANCE", "pending", 20, 1020.0, "2026-03-17"),
        ("RELIANCE", "pending", 20, 1100.0, "2026-03-18"),
    ]
    assert await settle(sm, ist(3, 18, 19)) == 2
    assert await lots(sm) == [("RELIANCE", "confirmed", 40, 1060.0, "2026-03-17")]


@pytest.mark.asyncio
async def test_pending_row_without_a_date_waits_until_the_next_day(sm):
    async with sm() as db:
        pf = await portfolio_of(db)
        db.add(Position(portfolio_id=pf.id, ticker="TCS", quantity=1, avg_price=1,
                        state="pending", created_at=utc_naive(3, 16, 10)))
        await db.commit()
    assert await settle(sm, ist(3, 16, 23)) == 0
    assert await settle(sm, ist(3, 17, 1)) == 1


@pytest.mark.asyncio
async def test_position_size_is_a_share_of_portfolio_not_of_cash(sm):
    await trade(sm, "buy", 50, ist(3, 16, 10))  # about half the money
    await trade(sm, "buy", 40, ist(3, 16, 11))
    async with sm() as db:
        sizes = [t.position_size_pct for t in (await db.execute(
            select(TradeRecord).order_by(TradeRecord.id))).scalars()]
    assert sizes[0] == pytest.approx(0.5, abs=0.001)
    assert sizes[1] == pytest.approx(0.4, abs=0.001)  # not 40000 / remaining cash


# ---- the AI stop loss, through the scheduler ------------------------------

async def run_ai_cycle(monkeypatch, sm, price):
    from tests.test_ai_rule_enforcement import HOLD, _price, _run
    await _run(monkeypatch, sm, _price(price), HOLD)


@pytest.fixture
def ai_db():
    async def build():
        return await make_db(end=utc_naive(3, 2).replace(year=2099), users=("ai",))
    return build


@pytest.mark.asyncio
async def test_ai_stop_loss_sells_a_holding_once_settled(ai_db, monkeypatch):
    engine, sm = await ai_db()
    await trade(sm, "buy", 10, ist(3, 16), username="ai")  # due long before today

    await run_ai_cycle(monkeypatch, sm, 900.0)  # -10%

    assert await lots(sm, "ai") == []
    async with sm() as db:
        sides = [t.side for t in (await db.execute(
            select(TradeRecord).order_by(TradeRecord.id))).scalars()]
        assert sides == ["buy", "sell"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_ai_stop_loss_ignores_an_unsettled_lot(ai_db, monkeypatch):
    engine, sm = await ai_db()
    await trade(sm, "buy", 10, ist(3, 16), username="ai")
    async with sm() as db:
        lot = (await db.execute(select(Position))).scalar_one()
        lot.settlement_date = "2099-01-02"
        await db.commit()

    await run_ai_cycle(monkeypatch, sm, 900.0)

    assert (await lots(sm, "ai"))[0][1:3] == ("pending", 10)
    async with sm() as db:
        actions = [d.action for d in (await db.execute(select(AIDecision))).scalars()]
        assert actions == ["hold"]
    await engine.dispose()


def test_prompt_says_what_is_not_yet_sellable():
    from ai.agent import AIAgent
    text = AIAgent({"positions": [
        {"ticker": "A", "quantity": 1, "avg_price": 1.0, "state": "confirmed"},
        {"ticker": "B", "quantity": 1, "avg_price": 1.0, "state": "pending",
         "settlement_date": "2026-03-17"},
    ]}, order_engine=None)._format_positions()
    first, second = text.splitlines()
    assert "T+1" not in first and "sellable after 2026-03-17" in second
