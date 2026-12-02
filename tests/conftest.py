from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from clearcare.http import PoliteClient

FIXTURES = Path(__file__).parent / "fixtures"
UA = "ClearCareIndex/0.0-test (test suite)"


class FakeClock:
    """Monotonic clock whose sleep() advances time instantly and records the duration."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += max(0.0, seconds)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_client(fake_clock: FakeClock) -> Callable[..., PoliteClient]:
    """Build a PoliteClient over a MockTransport handler, with a fake clock."""

    clients: list[PoliteClient] = []

    def _make(handler: Callable[[httpx.Request], httpx.Response], **kw) -> PoliteClient:
        import random

        kw.setdefault("min_interval_s", 1.0)
        kw.setdefault("backoff_base_s", 1.0)
        kw.setdefault("max_retries", 3)
        c = PoliteClient(
            UA,
            transport=httpx.MockTransport(handler),
            clock=fake_clock,
            sleep=fake_clock.sleep,
            rng=random.Random(0),
            **kw,
        )
        clients.append(c)
        return c

    yield _make  # type: ignore[misc]
    for c in clients:
        c.close()


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES
