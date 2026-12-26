# services/maintenance.py
"""The periodic pass that keeps the game moving: settlement, then daily
values and scores, then season rollover.

It has its own scheduler because ai/scheduler.py does not start without
GROQ_API_KEY.
"""
import asyncio
import logging
from datetime import datetime, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

import database
from db.models import Season
from services.scoring import PriceLookup, make_price_lookup, record_daily_values, update_scores
from services.seasons import roll_over_season_if_due
from services.settlement import settle_due_positions

logger = logging.getLogger(__name__)

INTERVAL_MINUTES = 5
_running = asyncio.Lock()


async def _settle(now: datetime) -> None:
    async with database.async_session() as db:
        settled = await settle_due_positions(db, now=now)
        await db.commit()
    if settled:
        logger.info("Settled %d lot(s)", settled)


async def _snapshot_and_score(price_lookup: PriceLookup, now: datetime) -> None:
    async with database.async_session() as db:
        season = (await db.execute(
            select(Season).where(Season.is_active == True)
        )).scalar_one_or_none()
        if not season:
            return
        season_id = season.id
        written = await record_daily_values(db, season, price_lookup, now=now)
        await update_scores(db, season_id, written)


async def _roll_over(now: datetime) -> None:
    async with database.async_session() as db:
        await roll_over_season_if_due(db, now=now)


async def run_maintenance(price_lookup: PriceLookup, *, now: datetime | None = None) -> None:
    """One pass. Safe to repeat; a pass that overlaps another is skipped.

    Each step has its own session and error handling. In particular a failed
    snapshot does not block the rollover: a stuck season is worse than a
    missing last value.
    """
    if _running.locked():
        return
    async with _running:
        now = now or datetime.now(timezone.utc)
        for name, step in (
            ("settlement", lambda: _settle(now)),
            ("daily values and scores", lambda: _snapshot_and_score(price_lookup, now)),
            ("season rollover", lambda: _roll_over(now)),
        ):
            try:
                await step()
            except Exception:
                logger.error("Maintenance step failed: %s", name, exc_info=True)


class MaintenanceScheduler:
    def __init__(self):
        self.scheduler: AsyncIOScheduler | None = None

    def start(self, broadcaster) -> None:
        """Run a pass now (in the background) and then every few minutes."""
        self.scheduler = AsyncIOScheduler()
        self.scheduler.add_job(
            run_maintenance,
            trigger=IntervalTrigger(minutes=INTERVAL_MINUTES),
            args=[make_price_lookup(broadcaster)],
            id="maintenance",
            name="Settlement, scores and season rollover",
            next_run_time=datetime.now(timezone.utc),
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )
        self.scheduler.start()

    def stop(self) -> None:
        if self.scheduler and self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        self.scheduler = None


maintenance_scheduler = MaintenanceScheduler()
