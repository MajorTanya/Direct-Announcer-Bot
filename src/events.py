import enum
from datetime import datetime
from typing import assert_never


class EventType(enum.Enum):
    # fmt: off
    DIRECT  = 0  # noqa: E221
    POKEMON = 1
    # fmt: on

    @classmethod
    def from_str(cls, s: str) -> EventType:
        if s == EventType.DIRECT.to_str():
            return EventType.DIRECT
        elif s == EventType.POKEMON.to_str():
            return EventType.POKEMON
        else:
            raise ValueError(f"Unknown Event type {s!r}")

    def to_str(self) -> str:
        if self is EventType.DIRECT:
            return "direct"
        elif self is EventType.POKEMON:
            return "pokemon"
        else:
            assert_never(self)

    def to_job_id(self, dt: datetime) -> str:
        if self is EventType.DIRECT:
            return f"{self.to_str()}_notify_{dt.date().isoformat()}"
        elif self is EventType.POKEMON:
            return f"{self.to_str()}_notify_{dt.date().isoformat()}"
        else:
            assert_never(self)

    def to_display_str(self) -> str:
        if self is EventType.DIRECT:
            return "Nintendo Direct"
        elif self is EventType.POKEMON:
            return "Pokémon Presents"
        else:
            assert_never(self)
