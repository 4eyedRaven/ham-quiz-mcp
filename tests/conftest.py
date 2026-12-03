from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from hamquiz import study

TZ = ZoneInfo("America/New_York")


class Clock:
    """A settable 'now' for moving through study days."""

    def __init__(self, dt: datetime):
        self.dt = dt

    def __call__(self) -> datetime:
        return self.dt


@pytest.fixture
def db(tmp_path):
    conn = study.connect(tmp_path / "hamquiz.db")
    yield conn
    conn.close()


@pytest.fixture
def clock():
    # 2026-12-03 10:00 in New York
    return Clock(datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc))
