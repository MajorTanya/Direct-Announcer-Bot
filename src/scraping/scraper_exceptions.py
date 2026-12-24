from typing import Literal


class ScrapeException(Exception):

    def __init__(
        self,
        source: Literal["Sunappu"],
        status: int,
        raw_payload: bytes,
    ) -> None:
        self.msg = (
            f"Could not scrape {source}: Failed with status {status}. Raw payload: "
            f"{raw_payload!r}"
        )
        super().__init__()
