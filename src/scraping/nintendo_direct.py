import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import TypedDict

import aiohttp

from src.database import EventDB
from src.events import Event, EventType
from src.scraping.scraper_exceptions import ScrapeException

_LOGGER = logging.getLogger(f"dabot.{__name__}")


class _DirectData(TypedDict):
    start_date: str
    start_time: str
    duration: int
    topic: str
    mastodon_announcement: str | None
    link: str | None
    tagged_as: list[str]


async def get_upcoming_nintendo_directs() -> list[Event]:
    try:
        scraped_upcoming = await _fetch_sunappu_directs()
    except (
        ScrapeException,
        aiohttp.ClientError,
        TimeoutError,
        json.JSONDecodeError,
    ) as e:
        _LOGGER.error(
            "Failed to fetch Directs from Sunappu, falling back on stored",
            exc_info=e,
        )
        now = datetime.now(tz=UTC)
        stored = EventDB.get_events(EventType.DIRECT)
        if stored is None:
            raise

        return [e for e in stored if e.start_dt > now]

    EventDB.set_events_with_purge(EventType.DIRECT, scraped_upcoming)

    return scraped_upcoming


async def _fetch_sunappu_directs() -> list[Event]:
    now = datetime.now(tz=UTC)
    async with aiohttp.ClientSession() as session:
        async with session.get(
            "https://nintendodirect.sunappu.net/en/api/v0/directs/latest",
        ) as res:
            body = await res.read()
            if res.status != 200:
                raise ScrapeException("Sunappu", res.status, body)

    direct_data: list[_DirectData] = json.loads(body)
    upcoming_events: list[Event] = []

    for data in direct_data:
        # Only care about Directs and Indie Worlds
        if "direct" not in data["tagged_as"] and "nindie" not in data["tagged_as"]:
            continue

        dt = datetime.fromisoformat(f"{data['start_date']}T{data['start_time']}Z")
        if now > dt:
            # events are ordered newest -> oldest, so if this is in the past, stop
            break

        upcoming_events.append(
            Event(
                type=EventType.DIRECT,
                start_dt=dt,
                topic=data.get("topic"),
                duration=data.get("duration"),
            ),
        )

    return upcoming_events


if __name__ == "__main__":
    asyncio.run(_fetch_sunappu_directs())
