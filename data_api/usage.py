"""Per-key usage metering.

A separate namespace (``dataapi:usage:*``) from the intake API's ``metrics:*``
on purpose: that tracker records ``(type, success, app)`` with no per-caller,
per-endpoint or latency dimension, has no TTL on its all-time keys, and its
``/metrics`` endpoint currently has no consumer in the repo. Rather than widen
something unused, this records exactly the dimensions the question "who is
making us slow, and where?" needs:

    requests, errors, total cost, total + max latency, per endpoint, per key.

Minute buckets answer "what is happening right now" and expire after two
hours; hour buckets answer "who has been expensive today" and expire after
eight days. Anything longer belongs in a rollup table, not Redis.

Recording is best-effort and must never fail a request that already succeeded:
every write is wrapped, and a metering outage costs visibility, not service.
"""
from __future__ import annotations

import time
from typing import Optional

NAMESPACE = "dataapi:usage"
_MINUTE_TTL = 7200        # 2h
_HOUR_TTL = 691200        # 8d
#: Requests slower than this are worth naming individually.
SLOW_REQUEST_MS = 1000
#: Long-poll endpoints: their wall time is mostly waiting for something to
#: arrive, not work. Their duration is kept apart as ``held_ms`` so it does
#: not swamp latency averages and "share of server time" (relay_messages
#: holds a request up to 25 s by design).
LONG_POLL_ENDPOINTS = frozenset({"relay_messages"})


def _redis():
    try:
        from utils.redis import RedisClient

        return RedisClient().client
    except Exception:
        return None


def _request_sections() -> tuple:
    """The ``?include=`` sections of the request being served, if any.

    Read from the request context (``serving.serve`` stores them) rather than
    threaded through every ``record`` call: which sections a key asks for is
    what says *why* a request was expensive, and every metered path should get
    it without each caller remembering to pass it.
    """
    try:
        from quart import g

        return tuple(getattr(g, "dataapi_sections", None) or ())
    except Exception:
        return ()


def mark_served() -> None:
    """Say this request is metered by its route, so the app-wide hook does not
    meter it again. Called at the entry of every path that calls :func:`record`
    (``serving.serve``/``serve_fixed``, relay, submissions)."""
    try:
        from quart import g

        g.dataapi_metered = True
    except Exception:
        pass


def record(key_id: int, endpoint: str, status: int, duration_ms: float,
           cost: int, players: int = 1, limited: bool = False) -> None:
    """Fold one finished request into the minute and hour buckets.

    Per bucket: requests, cost, latency, and per endpoint the count, cost and
    latency; per status class and exact code; per ``?include=`` section. The
    per-endpoint cost and latency are what turn "this key is expensive" into
    "this key is expensive *because of* this call" on the dashboard.
    """
    conn = _redis()
    if conn is None:
        return

    now = int(time.time())
    minute, hour = now // 60, now // 3600
    bucket_min = f"{NAMESPACE}:m:{minute}"
    bucket_hour = f"{NAMESPACE}:h:{hour}"
    key_hour = f"{NAMESPACE}:key:{key_id}:h:{hour}"
    duration = int(duration_ms)
    sections = _request_sections()
    held = endpoint in LONG_POLL_ENDPOINTS
    time_field = "held_ms" if held else "duration_ms"

    try:
        pipe = conn.pipeline()
        for bucket, ttl in ((bucket_min, _MINUTE_TTL), (bucket_hour, _HOUR_TTL)):
            pipe.hincrby(bucket, "requests", 1)
            pipe.hincrby(bucket, "cost", cost)
            pipe.hincrby(bucket, time_field, duration)
            pipe.hincrby(bucket, f"endpoint:{endpoint}", 1)
            pipe.hincrby(bucket, f"status:{status // 100}xx", 1)
            if limited:
                pipe.hincrby(bucket, "limited", 1)
            pipe.expire(bucket, ttl)
        pipe.hincrby(bucket_hour, f"endpoint_ms:{endpoint}", duration)
        pipe.hincrby(bucket_hour, f"endpoint_cost:{endpoint}", cost)
        pipe.hincrby(bucket_hour, f"code:{status}", 1)
        for section in sections:
            pipe.hincrby(bucket_hour, f"section:{section}", 1)
        if duration >= SLOW_REQUEST_MS and not held:
            pipe.hincrby(bucket_hour, "slow", 1)

        # Per-key detail: what this consumer costs and where it spends it.
        pipe.hincrby(key_hour, "requests", 1)
        pipe.hincrby(key_hour, "cost", cost)
        pipe.hincrby(key_hour, "players", players)
        pipe.hincrby(key_hour, time_field, duration)
        pipe.hincrby(key_hour, f"endpoint:{endpoint}", 1)
        pipe.hincrby(key_hour, f"endpoint_ms:{endpoint}", duration)
        pipe.hincrby(key_hour, f"endpoint_cost:{endpoint}", cost)
        pipe.hincrby(key_hour, f"status:{status // 100}xx", 1)
        pipe.hincrby(key_hour, f"code:{status}", 1)
        for section in sections:
            pipe.hincrby(key_hour, f"section:{section}", 1)
        if limited:
            pipe.hincrby(key_hour, "limited", 1)
        if duration >= SLOW_REQUEST_MS and not held:
            pipe.hincrby(key_hour, "slow", 1)
        pipe.expire(key_hour, _HOUR_TTL)

        # Max latency needs a read-compare-write; a lost race here costs one
        # sample of a maximum, which is not worth a lock.
        pipe.hget(key_hour, "max_ms")
        results = pipe.execute()
        previous = results[-1]
        if not held and (previous is None or duration > int(previous)):
            conn.hset(key_hour, "max_ms", duration)

        # The active-keys index, so the dashboard can enumerate without SCAN.
        conn.sadd(f"{NAMESPACE}:keys:h:{hour}", key_id)
        conn.expire(f"{NAMESPACE}:keys:h:{hour}", _HOUR_TTL)
    except Exception:
        return


# ── failed requests ─────────────────────────────────────────────────────────
#
# Counters say *that* a key is failing; these lists say *what* it sent. One
# capped list per key and one across all keys, newest first. Entries hold the
# request line, the status and our error code, never a credential: the token
# lives in a header and is never read here, and only the key id it claims is
# kept. No IP address is stored.

FAIL_KEY_LEN = 200
FAIL_ALL_LEN = 1000
_FAIL_TTL = _HOUR_TTL


def fail_list_key(key_id) -> str:
    return f"{NAMESPACE}:fail:key:{key_id}"


FAIL_ALL = f"{NAMESPACE}:fail:all"


def record_failure(entry: dict) -> None:
    """Push one failed request onto its key's list and the global list.

    ``entry["key_id"]`` is the authenticated key, or for a 401 the id the
    presented token claimed (so a revoked key that keeps calling shows up
    under its own id), or None when there was no parseable token at all.
    Unauthenticated failures are also counted per hour, by claimed key id.
    """
    conn = _redis()
    if conn is None:
        return
    import json

    try:
        blob = json.dumps(entry, separators=(",", ":"), default=str)
        pipe = conn.pipeline()
        pipe.lpush(FAIL_ALL, blob)
        pipe.ltrim(FAIL_ALL, 0, FAIL_ALL_LEN - 1)
        pipe.expire(FAIL_ALL, _FAIL_TTL)
        key_id = entry.get("key_id")
        if key_id is not None:
            pipe.lpush(fail_list_key(key_id), blob)
            pipe.ltrim(fail_list_key(key_id), 0, FAIL_KEY_LEN - 1)
            pipe.expire(fail_list_key(key_id), _FAIL_TTL)
        if not entry.get("authenticated"):
            hour = int(time.time()) // 3600
            unauth = f"{NAMESPACE}:unauth:h:{hour}"
            pipe.hincrby(unauth, f"key:{key_id}" if key_id is not None else "nokey", 1)
            pipe.expire(unauth, _HOUR_TTL)
        pipe.execute()
    except Exception:
        return


def read_failures(key_id=None, limit: int = 100) -> list:
    """Newest-first failed requests for one key, or across all keys."""
    conn = _redis()
    if conn is None:
        return []
    import json

    name = FAIL_ALL if key_id is None else fail_list_key(key_id)
    try:
        raw = conn.lrange(name, 0, max(0, min(limit, FAIL_ALL_LEN)) - 1)
    except Exception:
        return []
    out = []
    for item in raw or ():
        try:
            out.append(json.loads(item))
        except (TypeError, ValueError):
            continue
    return out


def touch_last_used(key_id: int) -> bool:
    """True at most once a minute per key — the caller then writes the column.

    ``api_keys.last_used_at`` is a liveness hint, not an audit trail, and is
    not worth an UPDATE on every request.
    """
    conn = _redis()
    if conn is None:
        return False
    try:
        return bool(conn.set(f"{NAMESPACE}:touch:{key_id}", "1", ex=60, nx=True))
    except Exception:
        return False


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _blank_fold() -> dict:
    return {"requests": 0, "cost": 0, "duration_ms": 0, "held_ms": 0, "limited": 0,
            "slow": 0, "players": 0, "max_ms": 0, "errors": 0, "endpoints": {}, "statuses": {},
            "codes": {}, "sections": {}}


def _fold(bucket: dict, acc: dict) -> None:
    """Add one hour-bucket hash into ``acc`` (a :func:`_blank_fold`)."""
    for field, value in (bucket or {}).items():
        field = _text(field)
        try:
            value = int(value)
        except (TypeError, ValueError):
            continue
        if field == "max_ms":
            acc["max_ms"] = max(acc["max_ms"], value)
        elif field in ("requests", "cost", "duration_ms", "held_ms", "limited", "slow",
                       "players"):
            acc[field] += value
        elif field.startswith(("endpoint:", "endpoint_ms:", "endpoint_cost:")):
            kind, _, name = field.partition(":")
            stat = acc["endpoints"].setdefault(
                name, {"requests": 0, "duration_ms": 0, "cost": 0})
            stat[{"endpoint": "requests", "endpoint_ms": "duration_ms",
                  "endpoint_cost": "cost"}[kind]] += value
        elif field.startswith("status:"):
            acc["statuses"][field[7:]] = acc["statuses"].get(field[7:], 0) + value
            if field in ("status:4xx", "status:5xx"):
                acc["errors"] += value
        elif field.startswith("code:"):
            acc["codes"][field[5:]] = acc["codes"].get(field[5:], 0) + value
        elif field.startswith("section:"):
            acc["sections"][field[8:]] = acc["sections"].get(field[8:], 0) + value


def _finish(acc: dict) -> dict:
    """Averages and sorted endpoint/section tables for a folded window."""
    if acc["requests"]:
        held = sum(stat["requests"] for name, stat in acc["endpoints"].items()
                   if name in LONG_POLL_ENDPOINTS)
        timed = acc["requests"] - held
        acc["avg_ms"] = round(acc["duration_ms"] / timed, 1) if timed > 0 else 0
        acc["error_rate"] = round(acc["errors"] / acc["requests"], 4)
    for stat in acc["endpoints"].values():
        if stat["requests"]:
            stat["avg_ms"] = round(stat["duration_ms"] / stat["requests"], 1)
    acc["endpoints"] = dict(sorted(acc["endpoints"].items(),
                                   key=lambda kv: (-kv[1]["cost"], -kv[1]["requests"])))
    acc["sections"] = dict(sorted(acc["sections"].items(), key=lambda kv: -kv[1]))
    return acc


def _series_point(hour: int, bucket: dict) -> dict:
    acc = _blank_fold()
    _fold(bucket, acc)
    return {"hour": hour * 3600, "requests": acc["requests"], "cost": acc["cost"],
            "duration_ms": acc["duration_ms"], "errors": acc["errors"],
            "limited": acc["limited"]}


def read_window(hours: int = 24) -> dict:
    """Aggregate the last ``hours`` hour-buckets — what the dashboard reads.

    The original fields (``totals``, ``endpoints`` as counts, ``statuses``,
    ``keys``) are unchanged. Added: an hourly ``series`` and the last hour by
    minute (``minutes``), per-endpoint cost and latency (``endpoint_stats``),
    exact status ``codes``, ``sections`` asked for, unauthenticated failures by
    the key id they claimed (``unauthenticated``), and per key its share of
    all cost, exact codes and top endpoints.
    """
    conn = _redis()
    if conn is None:
        return {"available": False, "hours": hours, "totals": {}, "keys": []}

    now = int(time.time())
    current_hour = now // 3600
    hour_range = [current_hour - offset for offset in range(hours)]
    current_minute = now // 60
    minute_range = [current_minute - offset for offset in range(60)]

    whole = _blank_fold()
    key_ids = set()
    unauth: dict = {}

    try:
        pipe = conn.pipeline()
        for hour in hour_range:
            pipe.hgetall(f"{NAMESPACE}:h:{hour}")
        for hour in hour_range:
            pipe.smembers(f"{NAMESPACE}:keys:h:{hour}")
        for hour in hour_range:
            pipe.hgetall(f"{NAMESPACE}:unauth:h:{hour}")
        for minute in minute_range:
            pipe.hgetall(f"{NAMESPACE}:m:{minute}")
        results = pipe.execute()
        n = len(hour_range)
        hour_buckets = results[:n]
        series = []
        for hour, bucket in zip(hour_range, hour_buckets):
            _fold(bucket, whole)
            series.append(_series_point(hour, bucket))
        series.reverse()
        for members in results[n:2 * n]:
            for member in members or ():
                key_ids.add(int(member))
        for bucket in results[2 * n:3 * n]:
            for field, value in (bucket or {}).items():
                field = _text(field)
                unauth[field] = unauth.get(field, 0) + int(value)
        minutes = [_series_point(0, bucket) | {"minute": minute * 60}
                   for minute, bucket in zip(minute_range, results[3 * n:])]
        minutes.reverse()
        for point in minutes:
            point.pop("hour", None)

        per_key = []
        if key_ids:
            pipe = conn.pipeline()
            ordered = sorted(key_ids)
            for key_id in ordered:
                for hour in hour_range:
                    pipe.hgetall(f"{NAMESPACE}:key:{key_id}:h:{hour}")
            raw = pipe.execute()
            for index, key_id in enumerate(ordered):
                acc = _blank_fold()
                for bucket in raw[index * n:(index + 1) * n]:
                    _fold(bucket, acc)
                if not acc["requests"]:
                    continue
                _finish(acc)
                summary = {k: acc[k] for k in ("requests", "cost", "players", "duration_ms",
                                               "held_ms", "slow", "limited", "max_ms",
                                               "errors")}
                summary.update(key_id=key_id, avg_ms=acc.get("avg_ms", 0),
                               error_rate=acc.get("error_rate", 0),
                               codes=acc["codes"],
                               top_endpoints=[{"endpoint": name, **stat} for name, stat
                                              in list(acc["endpoints"].items())[:3]],
                               sections=acc["sections"])
                per_key.append(summary)
            total_cost = sum(k["cost"] for k in per_key) or 1
            total_ms = sum(k["duration_ms"] for k in per_key) or 1
            for summary in per_key:
                summary["cost_share"] = round(summary["cost"] / total_cost, 4)
                summary["time_share"] = round(summary["duration_ms"] / total_ms, 4)
            per_key.sort(key=lambda k: k["cost"], reverse=True)
    except Exception:
        return {"available": False, "hours": hours, "totals": {}, "keys": []}

    _finish(whole)
    totals = {k: whole[k] for k in ("requests", "cost", "duration_ms", "held_ms", "limited",
                                    "slow", "errors")}
    if whole["requests"]:
        totals["avg_ms"] = whole["avg_ms"]
        totals["error_rate"] = whole["error_rate"]
    return {
        "available": True,
        "hours": hours,
        "totals": totals,
        "endpoints": {name: stat["requests"] for name, stat in
                      sorted(whole["endpoints"].items(), key=lambda kv: -kv[1]["requests"])},
        "endpoint_stats": whole["endpoints"],
        "statuses": whole["statuses"],
        "codes": whole["codes"],
        "sections": whole["sections"],
        "series": series,
        "minutes": minutes,
        "unauthenticated": dict(sorted(unauth.items(), key=lambda kv: -kv[1])),
        "keys": per_key,
    }


def read_key(key_id: int, hours: int = 24, failures: int = 100) -> dict:
    """Everything metered for one key: totals, hourly series, endpoints with
    cost and latency, sections, exact codes, and its recent failed requests."""
    conn = _redis()
    if conn is None:
        return {"available": False, "hours": hours}
    now = int(time.time())
    hour_range = [now // 3600 - offset for offset in range(hours)]
    acc = _blank_fold()
    try:
        pipe = conn.pipeline()
        for hour in hour_range:
            pipe.hgetall(f"{NAMESPACE}:key:{key_id}:h:{hour}")
        buckets = pipe.execute()
    except Exception:
        return {"available": False, "hours": hours}
    series = []
    for hour, bucket in zip(hour_range, buckets):
        _fold(bucket, acc)
        series.append(_series_point(hour, bucket))
    series.reverse()
    _finish(acc)
    totals = {k: acc[k] for k in ("requests", "cost", "players", "duration_ms", "held_ms",
                                  "limited", "slow", "max_ms", "errors")}
    totals["avg_ms"] = acc.get("avg_ms", 0)
    totals["error_rate"] = acc.get("error_rate", 0)
    return {
        "available": True,
        "hours": hours,
        "key_id": key_id,
        "totals": totals,
        "series": series,
        "endpoints": acc["endpoints"],
        "sections": acc["sections"],
        "statuses": acc["statuses"],
        "codes": acc["codes"],
        "failures": read_failures(key_id, failures),
    }
