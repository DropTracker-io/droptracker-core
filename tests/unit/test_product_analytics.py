"""Product analytics (services/product_analytics.py).

What must hold: only declared names are kept, nothing identifying beyond ids
is stored, the queue is bounded, a failed insert puts the batch back, the
daily "active" event fires once per group per day, and cohort retention counts
weeks correctly and leaves unfinished weeks blank.
"""
import importlib.util
import json
import os
import sys
from datetime import date, timedelta

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def pa():
    mod = _load("_pa_under_test", "services/product_analytics.py")
    mod._seen_today.clear()
    return mod


class FakeRedis:
    def __init__(self):
        self.lists, self.hashes, self.kv = {}, {}, {}
        self.fail_push = False

    def pipeline(self, transaction=True):
        return FakePipe(self)

    def rpush(self, k, v):
        if self.fail_push:
            raise ConnectionError
        self.lists.setdefault(k, []).append(v)
        return len(self.lists[k])

    def rpop(self, k):
        return self.lists[k].pop()

    def lpush(self, k, *vs):
        for v in vs:
            self.lists.setdefault(k, []).insert(0, v)

    def lrange(self, k, a, b):
        lst = self.lists.get(k, [])
        return lst[a:None if b == -1 else b + 1]

    def ltrim(self, k, a, b):
        self.lists[k] = self.lists.get(k, [])[a:None if b == -1 else b + 1]

    def llen(self, k):
        return len(self.lists.get(k, []))

    def hincrby(self, k, f, n):
        h = self.hashes.setdefault(k, {})
        h[f] = h.get(f, 0) + n

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True


class FakePipe:
    def __init__(self, r):
        self.r, self.ops = r, []

    def __getattr__(self, name):
        def call(*a, **kw):
            self.ops.append((name, a, kw))
            return self
        return call

    def execute(self):
        return [getattr(self.r, n)(*a, **kw) for n, a, kw in self.ops]


def test_unknown_and_bad_input_are_dropped(pa):
    r = FakeRedis()
    assert pa.track("pageview", r=r) is False
    assert pa.track("page_view", r=r, source="email") is False
    assert r.hashes[pa.DROPPED_KEY] == {"unknown": 1, "invalid": 1}
    assert r.llen(pa.QUEUE_KEY) == 0


def test_record_shape_keeps_user_zero_and_cleans_props(pa):
    rec = pa.build("page_view", user_id=0, anon_id="Z" * 32, source="web", ts=100,
                   props={"route": "/groups/[slug]" + "x" * 500, "n": 3,
                          "nested": {"a": 1}, 7: "bad"})
    assert rec["u"] == 0 and rec["a"] is None and rec["t"] == 100
    props = json.loads(rec["p"])
    assert set(props) == {"route", "n"} and len(props["route"]) == pa.ROUTE_MAX
    assert pa.build("page_view", anon_id="0123456789abcdef" * 2)["a"] == "0123456789abcdef" * 2


def test_queue_is_capped(pa, monkeypatch):
    monkeypatch.setattr(pa, "QUEUE_CAP", 2)
    r = FakeRedis()
    assert [pa.track("page_view", r=r) for _ in range(3)] == [True, True, False]
    assert r.llen(pa.QUEUE_KEY) == 2 and r.hashes[pa.DROPPED_KEY] == {"queue_full": 1}


def test_track_never_raises(pa):
    r = FakeRedis()
    r.fail_push = True
    assert pa.track("page_view", r=r) is False


def test_track_daily_once_per_group_per_day(pa):
    r = FakeRedis()
    assert pa.track_daily("group_activity", group_id=5, kind="drop", r=r) is True
    assert pa.track_daily("group_activity", group_id=5, kind="drop", r=r) is False
    pa._seen_today.clear()           # another process: Redis decides
    assert pa.track_daily("group_activity", group_id=5, kind="drop", r=r) is False
    assert pa.track_daily("group_activity", group_id=6, kind="drop", r=r) is True
    assert r.llen(pa.QUEUE_KEY) == 2


class FakeSession:
    def __init__(self, fail=False):
        self.fail, self.inserted, self.commits, self.rollbacks = fail, [], 0, 0

    def execute(self, stmt, rows):
        if self.fail:
            raise RuntimeError("db down")
        self.inserted.extend(rows)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


@pytest.fixture
def stub_model(monkeypatch):
    import types

    from sqlalchemy import Column, Integer, MetaData, Table

    t = Table("analytics_events", MetaData(), Column("id", Integer, primary_key=True))
    mod = types.ModuleType("db.models.product_analytics")
    mod.AnalyticsEvent = t
    monkeypatch.setitem(sys.modules, "db.models.product_analytics", mod)


def test_flush_moves_batches_and_requeues_on_failure(pa, stub_model, monkeypatch):
    monkeypatch.setattr(pa, "BATCH", 2)
    r = FakeRedis()
    for i in range(5):
        pa.track("feature_use", r=r, user_id=i, props={"feature": "x"})
    r.rpush(pa.QUEUE_KEY, "not json")
    s = FakeSession()
    assert pa.flush(s, r=r) == 5
    assert r.llen(pa.QUEUE_KEY) == 0 and [row["user_id"] for row in s.inserted] == [0, 1, 2, 3, 4]

    for i in range(3):
        pa.track("feature_use", r=r, user_id=i)
    before = list(r.lists[pa.QUEUE_KEY])
    with pytest.raises(RuntimeError):
        pa.flush(FakeSession(fail=True), r=r)
    assert r.lists[pa.QUEUE_KEY] == before      # same order, nothing lost


def test_cohort_retention(pa):
    today = date.today()
    made = today - timedelta(days=20)             # weeks 0,1 complete; 2 not
    rows = [
        (1, made, made),                          # active week 0 only
        (2, made, made + timedelta(days=8)),      # week 1
        (2, made, made + timedelta(days=1)),      # and week 0
        (3, made, None),                          # never active
    ]
    out = pa.cohort_retention(rows, weeks=4)
    assert out == [{"cohort": made.strftime("%Y-%m"), "groups": 3,
                    "retained": [round(2 / 3, 3), round(1 / 3, 3), None, None]}]


def test_declared_events_are_well_formed(pa):
    for name, e in pa.EVENTS.items():
        assert name == e.name and len(name) <= 40 and e.description
