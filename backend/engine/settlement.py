# engine/settlement.py
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from enum import Enum
import pytz

from . import market_calendar

IST = pytz.timezone("Asia/Kolkata")
SETTLEMENT_TIME = time(18, 0)  # IST


def to_ist(dt: datetime) -> datetime:
    """IST view of an aware datetime, or of a naive UTC one (how the
    database stores DateTime columns)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


class PositionState(Enum):
    PENDING = "pending"      # T+0: just bought, not yet settled
    CONFIRMED = "confirmed"  # T+1: settled, can be sold


@dataclass
class Position:
    ticker: str = ""
    quantity: int = 0
    avg_price: float = 0.0
    state: PositionState = PositionState.PENDING
    trade_date: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    settlement_date: str = ""  # YYYY-MM-DD when it becomes confirmed


class SettlementEngine:
    """
    T+1 settlement: bought shares are 'pending' for one trading day
    before appearing as confirmed holdings.
    Settlement runs at 6 PM IST.
    """

    def calculate_settlement_date(self, trade_date: datetime) -> str:
        """Calculate T+1 settlement date (next trading day at 6 PM IST).
        Skips both weekends and NSE holidays via market_calendar — a trade
        settling on a holiday would otherwise be marked sellable a day
        early (e.g. a Monday trade settling "Tuesday" when that Tuesday is
        an NSE holiday)."""
        ist_date = trade_date.astimezone(IST) if trade_date.tzinfo else IST.localize(trade_date)
        next_day = ist_date + timedelta(days=1)

        while not market_calendar.is_trading_day(next_day.date()):
            next_day += timedelta(days=1)

        return next_day.strftime("%Y-%m-%d")

    @staticmethod
    def is_due(settlement_date: str, now: datetime) -> bool:
        """The one settlement rule: an earlier settlement date is always due,
        today's is due from 6 PM IST. `now` is aware, or naive UTC."""
        local = to_ist(now)
        today = local.date().isoformat()
        return settlement_date < today or (
            settlement_date == today and local.time() >= SETTLEMENT_TIME
        )

    def create_pending_position(self, ticker: str, quantity: int,
                                 price: float, trade_date: datetime) -> Position:
        """Create a new pending position from a buy trade"""
        settlement_date = self.calculate_settlement_date(trade_date)
        return Position(
            ticker=ticker,
            quantity=quantity,
            avg_price=price,
            state=PositionState.PENDING,
            trade_date=trade_date,
            settlement_date=settlement_date,
        )

    def settle_positions(self, positions: list[Position]) -> list[Position]:
        """
        Convert due pending positions to confirmed (see is_due).
        """
        now = datetime.now(IST)

        settled = []
        for pos in positions:
            if pos.state == PositionState.PENDING:
                if self.is_due(pos.settlement_date, now):
                    pos.state = PositionState.CONFIRMED
                    settled.append(pos)
        return settled

    def get_available_quantity(self, positions: list[Position], ticker: str) -> int:
        """Only confirmed positions can be sold"""
        return sum(
            p.quantity for p in positions
            if p.ticker == ticker and p.state == PositionState.CONFIRMED
        )

    def get_total_quantity(self, positions: list[Position], ticker: str) -> int:
        """Total quantity including pending"""
        return sum(
            p.quantity for p in positions
            if p.ticker == ticker
        )
