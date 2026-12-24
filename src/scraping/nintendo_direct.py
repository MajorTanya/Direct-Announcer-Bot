import asyncio
import json
from datetime import UTC, datetime
from typing import TypedDict

import aiohttp

from src.database import EventDB
from src.events import EventType
from src.scraping.scraper_exceptions import ScrapeException


class _DirectData(TypedDict):
    start_date: str
    start_time: str
    duration: int
    topic: str
    mastodon_announcement: str | None
    link: str | None
    tagged_as: list[str]


async def get_upcoming_nintendo_directs() -> list[datetime]:
    call_time = datetime.now(tz=UTC)

    stored_events = EventDB.get_events(EventType.DIRECT)
    if stored_events is not None:
        upcoming: list[datetime] = []
        for event_dt in stored_events:
            if call_time < event_dt:
                upcoming.append(event_dt)
            else:
                EventDB.delete_event(EventType.DIRECT, event_dt)

        return upcoming

    scraped_upcoming = await _fetch_sunappu_directs()

    if len(scraped_upcoming) == 0:
        EventDB.delete_all_events(EventType.DIRECT)

    for dt in scraped_upcoming:
        EventDB.store_event(EventType.DIRECT, dt)

    return scraped_upcoming


async def _fetch_sunappu_directs() -> list[datetime]:
    now = datetime.now(tz=UTC)
    async with aiohttp.ClientSession() as session:
        async with session.get(
            "https://nintendodirect.sunappu.net/en/api/v0/directs/latest",
        ) as res:
            body = await res.read()
            if res.status != 200:
                raise ScrapeException("Sunappu", res.status, body)

    direct_data: list[_DirectData] = json.loads(body)
    upcoming_dts: list[datetime] = []

    for data in direct_data:
        # Only care about Directs and Indie Worlds
        if "direct" not in data["tagged_as"] and "nindie" not in data["tagged_as"]:
            continue

        dt = datetime.fromisoformat(f"{data['start_date']}T{data['start_time']}Z")
        if now > dt:
            # events are ordered newest -> oldest, so if this is in the past, stop
            break

        upcoming_dts.append(dt)

    return upcoming_dts


if __name__ == "__main__":
    asyncio.run(_fetch_sunappu_directs())
