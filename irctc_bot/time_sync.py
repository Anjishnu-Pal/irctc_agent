"""IST clock synchronization using HTTP Date headers."""

from __future__ import annotations

import email.utils
import time
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


class ISTClock:
    """Tracks local clock offset against IRCTC server HTTP Date header."""

    def __init__(self) -> None:
        self.offset_sec: float = 0.0
        self.synced_source: str = "local_system"

    def sync_from_http_date(self, date_header: str, source: str = "irctc_http_date") -> bool:
        """Compute offset = server_epoch - local_epoch from an RFC 7231 Date header."""
        if not date_header:
            return False
        try:
            server_dt = email.utils.parsedate_to_datetime(date_header)
            if server_dt.tzinfo is None:
                server_dt = server_dt.replace(tzinfo=timezone.utc)
            self.offset_sec = server_dt.timestamp() - time.time()
            self.synced_source = source
            return True
        except Exception:
            return False

    def sync_via_head(self, url: str = "https://www.irctc.co.in", timeout_sec: float = 1.5) -> bool:
        """Best-effort HTTP HEAD sync to capture server Date header."""
        try:
            req = Request(url, method="HEAD")
            with urlopen(req, timeout=timeout_sec) as resp:  # noqa: S310
                date_header = resp.headers.get("Date", "")
                return self.sync_from_http_date(date_header, source="irctc_head")
        except Exception:
            return False

    def now_ist(self) -> datetime:
        """Return current synchronized IST datetime."""
        return datetime.fromtimestamp(time.time() + self.offset_sec, tz=IST)

    def format_timestamp(self) -> str:
        """Return HH:MM:SS.mmm in synchronized IST."""
        dt = self.now_ist()
        return dt.strftime("%H:%M:%S.") + f"{dt.microsecond // 1000:03d}"

    def seconds_until_window(self, target_window_open_ist: str, post_open_delay_sec: float = 0.5) -> float:
        """Return seconds to wait until target HH:MM:SS IST + post_open_delay_sec."""
        if target_window_open_ist.upper() == "IMMEDIATE":
            return 0.0
        now = self.now_ist()
        hh, mm, ss = (int(part) for part in target_window_open_ist.split(":"))
        target = now.replace(hour=hh, minute=mm, second=ss, microsecond=0) + timedelta(
            seconds=post_open_delay_sec
        )
        delta = (target - now).total_seconds()
        return max(0.0, delta)
