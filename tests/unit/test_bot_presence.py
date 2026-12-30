"""services/bot_presence.py: the homepage bot card's online dot, server count
and uptime, against an in-memory fake Redis."""

import importlib

import pytest

bp = importlib.import_module("services.bot_presence")

DAY = 86400
# 2026-12-30 00:00 UTC
T0 = 1798588800


class FakeRedis:
    def __init__(self):
        self.kv = {}
        self.ttl = {}

    def pipeline(self, transaction=True):
        return self

    def execute(self):
        return []

    def get(self, key):
        v = self.kv.get(key)
        return v if v is None or isinstance(v, bytes) else str(v).encode()

    def mget(self, keys):
        return [self.get(k) for k in keys]

    def set(self, key, value):
        self.kv[key] = value

    def setnx(self, key, value):
        self.kv.setdefault(key, value)

    def expire(self, key, ttl):
        self.ttl[key] = ttl

    def setbit(self, key, offset, value):
        buf = bytearray(self.kv.get(key, b""))
        buf.extend(b"\0" * (offset // 8 + 1 - len(buf)))
        buf[offset // 8] |= value << (7 - offset % 8)
        self.kv[key] = bytes(buf)


class DeadRedis:
    def __getattr__(self, name):
        raise ConnectionError("redis down")


def run(r, start, minutes, down=()):
    for m in range(minutes):
        if m not in down:
            bp.beat(r=r, now=start + m * 60 + 5)


def test_unknown_until_the_bot_has_reported():
    assert bp.snapshot(r=FakeRedis(), now=T0) is None


def test_redis_down_never_raises():
    r = DeadRedis()
    bp.beat(r=r)
    bp.record_guild_count(5, r=r)
    assert bp.uptime(r=r) == (None, 0)
    assert bp.snapshot(r=r) is None


def test_online_follows_the_last_beat():
    r = FakeRedis()
    bp.beat(r=r, now=T0)
    assert bp.snapshot(r=r, now=T0 + bp.ONLINE_SECONDS)["online"] is True
    assert bp.snapshot(r=r, now=T0 + bp.ONLINE_SECONDS + 1)["online"] is False


def test_guild_count_is_unknown_not_zero_and_survives_an_outage():
    r = FakeRedis()
    bp.beat(r=r, now=T0)
    assert bp.snapshot(r=r, now=T0)["guilds"] is None
    bp.record_guild_count(474, r=r)
    later = bp.snapshot(r=r, now=T0 + DAY)
    assert (later["guilds"], later["online"]) == (474, False)


def test_no_percentage_in_the_first_hour():
    r = FakeRedis()
    run(r, T0, 60)
    assert bp.uptime(r=r, now=T0 + 59 * 60) == (None, 59)
    assert bp.uptime(r=r, now=T0 + 60 * 60) == (100.0, 60)


def test_minute_in_progress_is_not_counted_as_down():
    r = FakeRedis()
    run(r, T0, 120)
    assert bp.uptime(r=r, now=T0 + 120 * 60 + 1) == (100.0, 120)


def test_counts_missed_minutes_across_midnight():
    r = FakeRedis()
    run(r, T0 - 3600, 200, down={50, 60, 61, 70})
    assert bp.uptime(r=r, now=T0 - 3600 + 200 * 60) == (98.0, 200)


def test_a_total_outage_still_counts():
    r = FakeRedis()
    run(r, T0, 60)
    assert bp.uptime(r=r, now=T0 + 240 * 60) == (25.0, 240)


def test_rounds_down_so_one_missed_minute_never_reads_100():
    r = FakeRedis()
    run(r, T0, 30 * 1440, down={77})
    assert bp.uptime(r=r, now=T0 + 30 * DAY) == (99.99, 30 * 1440)


def test_window_is_capped_at_thirty_days():
    r = FakeRedis()
    # Two bad days, then thirty clean ones: the bad days have aged out.
    bp.beat(r=r, now=T0)
    run(r, T0 + 2 * DAY, 30 * 1440)
    assert bp.uptime(r=r, now=T0 + 32 * DAY) == (100.0, 30 * 1440)
    assert set(r.ttl.values()) == {bp.DAY_TTL}


@pytest.mark.parametrize("offset", [0, 7, 8, 1439])
def test_day_key_and_bit_agree_with_setbit(offset):
    r = FakeRedis()
    minute = T0 // 60 + offset
    bp.beat(r=r, now=minute * 60)
    assert bp.day_key(minute) == "status:bot:core:up:20261230"
    assert bp._bit(r.kv[bp.day_key(minute)], offset) == 1
    assert sum(bp._bit(r.kv[bp.day_key(minute)], i) for i in range(1440)) == 1
