# services/settlement.py
"""Turns due T+1 lots into sellable (confirmed) holdings.

A portfolio holds, per ticker, at most one confirmed row plus one pending
row per settlement date. Settling merges a due pending lot into the
confirmed row, or flips it to confirmed if there is none.

Lock order is the portfolio row first, then its positions, the same as the
trade path, so the two cannot deadlock.
"""
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Portfolio, Position
from engine.settlement import SettlementEngine, to_ist


def _is_due(settlement_date: str | None, created_at: datetime | None, now: datetime) -> bool:
    if settlement_date:
        return SettlementEngine.is_due(settlement_date, now)
    # A pending row without a settlement date: due once its buy day is over.
    return created_at is not None and to_ist(created_at).date() < to_ist(now).date()


async def settle_due_positions(
    db: AsyncSession, *, portfolio_id: int | None = None, now: datetime | None = None,
) -> int:
    """Settle every due pending lot (in one portfolio, or in all of them).

    `now` is aware, or naive UTC. Returns the number of lots settled. Does
    not commit; the caller does.
    """
    now = now or datetime.now(timezone.utc)

    query = select(Position.portfolio_id, Position.settlement_date, Position.created_at).where(
        Position.state == "pending"
    )
    if portfolio_id is not None:
        query = query.where(Position.portfolio_id == portfolio_id)
    due_portfolios = sorted({
        row.portfolio_id for row in (await db.execute(query)).all()
        if _is_due(row.settlement_date, row.created_at, now)
    })

    settled = 0
    for pid in due_portfolios:
        # A no-op UPDATE locks the portfolio row on Postgres and also takes
        # SQLite's write lock, where with_for_update() does nothing.
        await db.execute(
            update(Portfolio)
            .where(Portfolio.id == pid)
            .values(cash_balance=Portfolio.cash_balance)
            .execution_options(synchronize_session=False)
        )
        lots = (await db.execute(
            select(Position)
            .where(Position.portfolio_id == pid)
            .order_by(Position.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalars().all()
        confirmed = {p.ticker: p for p in lots if p.state == "confirmed"}

        for lot in lots:
            if lot.state != "pending" or not _is_due(lot.settlement_date, lot.created_at, now):
                continue
            target = confirmed.get(lot.ticker)
            if target is None:
                lot.state = "confirmed"
                confirmed[lot.ticker] = lot
            else:
                total_qty = target.quantity + lot.quantity
                if total_qty > 0:
                    target.avg_price = (
                        (target.avg_price * target.quantity + lot.avg_price * lot.quantity)
                        / total_qty
                    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                target.quantity = total_qty
                await db.delete(lot)
            settled += 1
        await db.flush()

    return settled
