"""Data API usage metering: per-endpoint cost/latency, sections, exact codes,
failed-request logs and the app-wide hook that records them."""
from __future__ import annotations

import importlib
import json

import pytest


class _FakeRedis:
    """Just the commands usage.py uses; a pipeline runs each call at once
    and returns the collected results on execute()."""

    def __init__(self):
        self.hashes, self.sets, self.lists = {}, {}, {}

    # hashes
    def hincrby(self, name, field, amount=1):
        h = self.hashes.setdefault(name, {})
        h[field] = int(h.get(field, 0)) + int(amount)
        return h[field]

    def hget(self, name, field):
        return self.hashes.get(name, {}).get(field)

    def hset(self, name, field, value):
        self.hashes.setdefault(name, {})[field] = value

    def hgetall(self, name):
        return dict(self.hashes.get(name, {}))

    # sets
    def sadd(self, name, member):
        self.sets.setdefault(name, set()).add(str(member))

    def smembers(self, name):
        return set(self.sets.get(name, set()))

    # lists
    def lpush(self, name, value):
        self.lists.setdefault(name, []).insert(0, value)

    def ltrim(self, name, start, end):
        self.lists[name] = self.lists.get(name, [])[start:end + 1]

    def lrange(self, name, start, end):
        return self.lists.get(name, [])[start:end + 1]

    def expire(self, *_a):
        return True

    def set(self, *_a, **_k):
        return True

    def pipeline(self):
        return _Pipe(self)


class _Pipe:
    def __init__(self, conn):
        self.conn, self.results = conn, []

    def __getattr__(self, name):
        def call(*a, **k):
            self.results.append(getattr(self.conn, name)(*a, **k))
            return self
        return call

    def execute(self):
        out, self.results = self.results, []
        return out


@pytest.fixture
def usage(monkeypatch):
    import data_api.usage as module

    fake = _FakeRedis()
    monkeypatch.setattr(module, "_redis", lambda: fake)
    monkeypatch.setattr(module, "_request_sections", lambda: ("quests", "ca_tasks"))
    module._fake = fake
    return module


class TestRecordAndRead:
    def test_per_endpoint_cost_latency_sections_and_codes(self, usage):
        usage.record(7, "groups.players", 200, 1200, 50, players=40)
        usage.record(7, "groups.players", 200, 800, 30, players=40)
        usage.record(7, "players.get", 404, 10, 0)
        usage.record(9, "players.get", 429, 5, 0, limited=True)

        window = usage.read_window(2)
        assert window["totals"]["requests"] == 4
        assert window["endpoint_stats"]["groups.players"] == {
            "requests": 2, "duration_ms": 2000, "cost": 80, "avg_ms": 1000.0}
        assert window["codes"] == {"200": 2, "404": 1, "429": 1}
        assert window["sections"] == {"quests": 4, "ca_tasks": 4}
        assert window["totals"]["slow"] == 1
        assert sum(p["requests"] for p in window["series"]) == 4
        assert sum(p["requests"] for p in window["minutes"]) == 4

        seven = next(k for k in window["keys"] if k["key_id"] == 7)
        assert seven["cost_share"] == 1.0
        assert seven["top_endpoints"][0]["endpoint"] == "groups.players"
        assert seven["errors"] == 1 and seven["codes"]["404"] == 1
        nine = next(k for k in window["keys"] if k["key_id"] == 9)
        assert nine["limited"] == 1

    def test_read_key(self, usage):
        usage.record(7, "groups.players", 200, 100, 50, players=40)
        detail = usage.read_key(7, hours=3)
        assert detail["totals"]["cost"] == 50
        assert detail["endpoints"]["groups.players"]["avg_ms"] == 100.0
        assert len(detail["series"]) == 3
        assert detail["failures"] == []


class TestFailures:
    def test_capped_newest_first_per_key_and_global(self, usage, monkeypatch):
        monkeypatch.setattr(usage, "FAIL_KEY_LEN", 3)
        for i in range(5):
            usage.record_failure({"key_id": 7, "authenticated": True, "status": 400, "n": i})
        usage.record_failure({"key_id": None, "authenticated": False, "status": 401})
        assert [f["n"] for f in usage.read_failures(7)] == [4, 3, 2]
        assert usage.read_failures(None)[0]["status"] == 401
        assert usage.read_window(1)["unauthenticated"] == {"nokey": 1}

    def test_a_rejected_token_counts_under_the_key_it_claimed(self, usage):
        usage.record_failure({"key_id": 26, "authenticated": False, "status": 401})
        assert usage.read_window(1)["unauthenticated"] == {"key:26": 1}
        assert usage.read_failures(26)[0]["key_id"] == 26


class TestTheAppHook:
    """A request refused before any route meters it still leaves a trace."""

    @pytest.fixture
    def app(self, usage, monkeypatch):
        import data_api
        import data_api.auth as auth
        from quart import g

        async def _authenticate():
            g.api_key = {"key_id": 5, "scope": "global", "limits": {}}
            return None

        monkeypatch.setattr(auth, "authenticate_request", _authenticate)
        return data_api.create_app().test_client()

    @pytest.mark.asyncio
    async def test_unknown_path_is_metered_and_logged(self, app, usage):
        response = await app.get("/v2/nope?x=1", headers={"User-Agent": "sheet-bot/1"})
        assert response.status_code == 404
        failure = usage.read_failures(5)[0]
        assert (failure["status"], failure["path"], failure["query"]) == (404, "/v2/nope", "x=1")
        assert failure["error"] == "not_found" and failure["user_agent"] == "sheet-bot/1"
        assert failure["authenticated"] is True
        assert usage.read_key(5, 1)["totals"]["requests"] == 1

    @pytest.mark.asyncio
    async def test_a_missing_token_is_logged_without_a_key(self, usage, monkeypatch):
        import data_api
        import data_api.auth as auth
        from quart import g, jsonify

        async def _reject():
            g.dataapi_auth_reason = "no_token"
            return jsonify({"error": "unauthorized"}), 401

        monkeypatch.setattr(auth, "authenticate_request", _reject)
        app = data_api.create_app().test_client()
        response = await app.get("/v2/players/1")
        assert response.status_code == 401
        failure = usage.read_failures(None)[0]
        assert failure["key_id"] is None and failure["auth_reason"] == "no_token"
        assert "authorization" not in json.dumps(failure).lower()


class TestOwnerRollup:
    """The admin dashboard sums a group's (or user's) keys together."""

    def test_keys_of_one_owner_are_summed(self):
        route = importlib.import_module("web_api.routes.api_keys")
        entries = [
            {"key_id": 17, "owner_type": "group", "owner_id": 379, "owner_name": "Merit",
             "requests": 10, "cost": 100, "duration_ms": 1000, "errors": 1, "limited": 0,
             "slow": 0, "cost_share": 0.5, "time_share": 0.25,
             "top_endpoints": [{"endpoint": "groups.players", "requests": 10}]},
            {"key_id": 30, "owner_type": "group", "owner_id": 379, "owner_name": "Merit",
             "requests": 5, "cost": 50, "duration_ms": 500, "errors": 2, "limited": 1,
             "slow": 0, "cost_share": 0.25, "time_share": 0.25,
             "top_endpoints": [{"endpoint": "groups.players", "requests": 5}]},
            {"key_id": 2, "owner_type": "user", "owner_id": 9, "owner_name": "someone",
             "requests": 1, "cost": 50, "duration_ms": 10, "errors": 0, "limited": 0,
             "slow": 0, "cost_share": 0.25, "time_share": 0.5, "top_endpoints": []},
        ]
        owners = route._rollup_owners(entries)
        merit = owners[0]
        assert (merit["owner_id"], merit["key_ids"]) == (379, [17, 30])
        assert (merit["requests"], merit["cost"], merit["errors"]) == (15, 150, 3)
        assert merit["cost_share"] == 0.75
        assert merit["endpoints"] == {"groups.players": 15}
        assert merit["avg_ms"] == 100.0


class TestLongPolls:
    def test_held_time_is_kept_out_of_latency_and_time_share(self, usage):
        usage.record(10, "relay_messages", 200, 25000, 0)
        usage.record(10, "groups.players", 200, 100, 5)
        usage.record(11, "groups.players", 200, 100, 5)
        window = usage.read_window(1)
        ten = next(k for k in window["keys"] if k["key_id"] == 10)
        assert (ten["duration_ms"], ten["held_ms"]) == (100, 25000)
        assert ten["avg_ms"] == 100.0 and ten["slow"] == 0 and ten["max_ms"] == 100
        assert ten["time_share"] == 0.5
        assert window["endpoint_stats"]["relay_messages"]["avg_ms"] == 25000.0
