import pytest

from data_dashboards.framework.ratelimit import MultiBucket, TokenBucket, per_minute


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_never_exceeds_rate():
    clock = FakeClock()
    bucket = TokenBucket(2.0, burst=1, clock=clock, sleep=clock.sleep)
    for _ in range(11):
        bucket.acquire()
    # first request is free, the next 10 at 2/s need 5 seconds
    assert clock.now == pytest.approx(5.0)


def test_burst_then_throttle():
    clock = FakeClock()
    bucket = TokenBucket(1.0, burst=3, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        bucket.acquire()
    assert clock.now == 0
    bucket.acquire()
    assert clock.now == pytest.approx(1.0)


def test_multibucket_takes_from_all():
    clock = FakeClock()
    fast = TokenBucket(2.0, burst=1, clock=clock, sleep=clock.sleep)
    slow = TokenBucket(1.0, burst=1, clock=clock, sleep=clock.sleep)
    both = MultiBucket(fast, slow)
    for _ in range(3):
        both.acquire()
    # the slower 1/s bucket governs: first free, two more need 2 seconds
    assert clock.now == pytest.approx(2.0)


def test_multibucket_shares_budget_with_direct_use():
    clock = FakeClock()
    general = TokenBucket(1.0, burst=1, clock=clock, sleep=clock.sleep)
    reports = MultiBucket(general, TokenBucket(10.0, burst=10, clock=clock, sleep=clock.sleep))
    general.acquire()
    reports.acquire()
    assert clock.now == pytest.approx(1.0)


def test_per_minute_conversion():
    assert per_minute(300).rate == pytest.approx(5.0)


@pytest.mark.parametrize("rate,burst", [(0, 1), (-1, 1), (1, 0)])
def test_rejects_invalid_config(rate, burst):
    with pytest.raises(ValueError):
        TokenBucket(rate, burst=burst)
