from __future__ import annotations

import pytest
from events_helpers import FakeClock

from cli_svckit._mcp.events import EventsRuntime


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def runtime(clock: FakeClock) -> EventsRuntime:
    return EventsRuntime(ring_size=8, heartbeat_interval=10.0, clock=clock, epoch="t1")
