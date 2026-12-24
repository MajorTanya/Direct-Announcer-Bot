import asyncio
import json
from datetime import UTC, datetime
from typing import TypedDict

import aiohttp

from src.database import EventDB
from src.events import Event, EventType
from src.scraping.scraper_exceptions import ScrapeException


class _DirectData(TypedDict):
    start_date: str
    start_time: str
    duration: int
    topic: str
    mastodon_announcement: str | None
    link: str | None
    tagged_as: list[str]


async def get_upcoming_nintendo_directs() -> list[Event]:
    call_time = datetime.now(tz=UTC)

    stored_events = EventDB.get_events(EventType.DIRECT)
    if stored_events is not None:
        upcoming: list[Event] = []
        for event in stored_events:
            if call_time < event.start_dt:
                upcoming.append(event)
            else:
                EventDB.delete_event(event)

        return upcoming

    scraped_upcoming = await _fetch_sunappu_directs()

    if len(scraped_upcoming) == 0:
        EventDB.delete_all_events(EventType.DIRECT)

    for event in scraped_upcoming:
        EventDB.store_event(event)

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
                topic=data["topic"] if "topic" in data else None,
                duration=data["duration"] if "duration" in data else None,
            ),
        )

    return upcoming_events


if __name__ == "__main__":
    asyncio.run(_fetch_sunappu_directs())
