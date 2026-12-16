"""Activity stream (services/activity_stream.py) and its realtime hook.

What must hold: nothing is published while the flag is off; the stream
carries the same envelope SSE gets; a consumer acks only after its handler
returns, so a failing handler sees the event again; a type filter still acks
what it skips; and a stream error never reaches realtime's callers.
"""
import importlib.util
import json
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def stream(monkeypatch):
    mod = _load("_as_under_test", "services/activity_stream.py")
    monkeypatch.setattr(mod, "_enabled", lambda now=None: True)
    return mod


class FakeStreams:
    """Just enough of XADD / XREADGROUP / XACK for one stream."""

    def __init__(self):
        self.entries, self.n, self.groups, self.published = [], 0, {}, []
        self.fail = False

    def pipeline(self):
        raise NotImplementedError

    def publish(self, ch, payload):
        self.published.append((ch, payload))

    def xadd(self, key, fields, maxlen=None, approximate=True):
        if self.fail:
            raise ConnectionError("redis down")
        self.n += 1
        eid = f"{self.n}-0"
        self.entries.append((eid, {k.encode(): v.encode() for k, v in fields.items()}))
        return eid.encode()

    def xgroup_create(self, key, group, id="$", mkstream=False):
        if group in self.groups:
            raise Exception("BUSYGROUP Consumer Group name already exists")
        self.groups[group] = {"last": self.n if id == "$" else 0, "pending": {}}

    def xreadgroup(self, group, consumer, streams, count=100, block=None):
        g = self.groups[group]
        new = [(e, f) for e, f in self.entries if int(e.split("-")[0]) > g["last"]][:count]
        for e, f in new:
            g["pending"][e] = f
            g["last"] = int(e.split("-")[0])
        return [(b"activity", [(e.encode(), f) for e, f in new])] if new else []

    def xack(self, key, group, eid):
        self.groups[group]["pending"].pop(eid, None)

    def xautoclaim(self, key, group, consumer, min_idle_time, start_id, count):
        p = self.groups[group]["pending"]
        return [b"0-0", [(e.encode(), f) for e, f in list(p.items())[:count]], []]


def test_publish_round_trip(stream):
    r = FakeStreams()
    env = {"v": 1, "type": "leaderboard_delta", "scope": "group:4", "ts": 5, "data": {"id": 0}}
    eid = stream.publish(env, r=r)
    assert eid == "1-0"
    fields = r.entries[0][1]
    assert fields[b"type"] == b"leaderboard_delta" and fields[b"scope"] == b"group:4"
    assert stream.decode(fields) == env


def test_flag_off_publishes_nothing(stream, monkeypatch):
    monkeypatch.setattr(stream, "_enabled", lambda now=None: False)
    r = FakeStreams()
    assert stream.publish({"type": "x"}, r=r) is None and r.entries == []
    assert stream.publish({"type": "x"}, r=r, force=True) == "1-0"


def test_flag_is_cached(stream, monkeypatch):
    mod = _load("_as_flag", "services/activity_stream.py")
    calls = []
    fake_ff = type(sys)("services.feature_flags")
    fake_ff.is_enabled = lambda key: calls.append(key) or True
    monkeypatch.setitem(sys.modules, "services.feature_flags", fake_ff)
    import services
    monkeypatch.setattr(services, "feature_flags", fake_ff, raising=False)
    assert mod._enabled(now=1000.0) is True
    assert mod._enabled(now=1010.0) is True
    assert calls == ["activity_stream_publish"]
    mod._enabled(now=1000.0 + mod.FLAG_TTL + 1)
    assert len(calls) == 2


def test_consumer_acks_after_handler_and_redelivers_failures(stream):
    r = FakeStreams()
    c = stream.Consumer("boards", "w1", r=r)          # starts at the end
    stream.publish({"type": "a", "scope": "global", "ts": 1, "data": {}}, r=r)
    stream.publish({"type": "b", "scope": "global", "ts": 2, "data": {}}, r=r)

    seen = []

    def flaky(eid, env):
        seen.append(env["type"])
        if env["type"] == "b" and seen.count("b") == 1:
            raise RuntimeError("handler failed")

    with pytest.raises(RuntimeError):
        c.poll(flaky)
    assert list(r.groups["boards"]["pending"]) == ["2-0"]      # a acked, b not
    assert c.reclaim(flaky) == 1
    assert seen == ["a", "b", "b"] and r.groups["boards"]["pending"] == {}


def test_type_filter_still_acks(stream):
    r = FakeStreams()
    c = stream.Consumer("feed", "w1", r=r, types={"drop"})
    stream.publish({"type": "chat_unread", "scope": "user:1", "ts": 1, "data": {}}, r=r)
    got = []
    assert c.poll(lambda eid, env: got.append(env)) == 1
    assert got == [] and r.groups["feed"]["pending"] == {}


def test_second_member_joins_existing_group(stream):
    r = FakeStreams()
    stream.Consumer("g", "w1", r=r)
    stream.Consumer("g", "w2", r=r)                  # BUSYGROUP is fine


def test_realtime_mirrors_and_survives_stream_errors(stream, monkeypatch):
    rt = _load("_rt_under_test", "services/realtime.py")
    import services
    monkeypatch.setitem(sys.modules, "services.activity_stream", stream)
    monkeypatch.setattr(services, "activity_stream", stream, raising=False)
    r = FakeStreams()
    monkeypatch.setattr(rt, "_rc", lambda: r)

    rt.publish_event("event_update", "event:9", {"kind": "progress"})
    assert len(r.published) == 1 and len(r.entries) == 1
    assert stream.decode(r.entries[0][1]) == json.loads(r.published[0][1])

    r.fail = True
    rt.publish_event("event_update", "event:9", {"kind": "progress"})   # must not raise
    assert len(r.published) == 2
