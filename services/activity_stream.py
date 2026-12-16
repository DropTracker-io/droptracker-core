"""One activity stream: every realtime event, durable and replayable.

Today each consumer of "something happened" has its own plumbing: SSE reads
Redis pub/sub (fire-and-forget, gone if nobody listened), notification_queue
and discord_outbox are separate tables, boards poll, the ticker keeps its own
capped list. This stream is the shared spine they can move onto one at a time:
a Redis Stream (``activity``) that keeps the last ``MAXLEN`` events, so a
consumer that was down catches up instead of missing them, and several
consumers read the same events independently through consumer groups.

**Producer.** ``services/realtime.publish_event`` and ``publish_feed_event``
call ``publish()`` with the envelope they already built, so the stream carries
exactly what SSE carries, under the same types and scopes. Gated by the
``activity_stream_publish`` flag (server-only; it is on or off for the whole
fleet, so use ``enabled``, not targets). Fail-open: a stream error never
reaches the caller.

**Consumers.** ``Consumer(group, name).run(handler)``: at-least-once delivery
(ack after the handler returns; a crashed consumer's pending events are
reclaimed after ``CLAIM_IDLE_MS``), so handlers must be idempotent, keyed on
the entry id. A new group starts at the end of the stream (``$``) unless told
to replay from ``0``.

    venv/bin/python -m services.activity_stream status     # length, groups, lag
    venv/bin/python -m services.activity_stream tail [-n 20]
"""
from __future__ import annotations

import json
import time
from typing import Callable, Optional

STREAM = "activity"
MAXLEN = 100_000            # approximate trim; a few hours at peak
CLAIM_IDLE_MS = 60_000
FLAG = "activity_stream_publish"

_flag_cache = (0.0, False)
FLAG_TTL = 15.0


def _conn(r=None):
    if r is not None:
        return r if hasattr(r, "pipeline") else getattr(r, "client", r)
    try:
        from utils.redis import redis_client

        return redis_client.client
    except Exception:
        return None


def _enabled(now: Optional[float] = None) -> bool:
    """The flag, rechecked at most every FLAG_TTL seconds per process (the
    publish path is hot and must not wait on the database)."""
    global _flag_cache
    now = time.monotonic() if now is None else now
    at, value = _flag_cache
    if now - at < FLAG_TTL:
        return value
    try:
        from services import feature_flags

        value = feature_flags.is_enabled(FLAG)
    except Exception:
        value = False
    _flag_cache = (now, value)
    return value


def entry(envelope: dict) -> dict:
    """Stream fields for an envelope ({v, type, scope, ts, data})."""
    return {
        "type": str(envelope.get("type", "")),
        "scope": str(envelope.get("scope", "")),
        "ts": str(int(envelope.get("ts") or time.time())),
        "env": json.dumps(envelope, separators=(",", ":"), default=str),
    }


def publish(envelope: dict, *, r=None, force: bool = False) -> Optional[str]:
    """Append one envelope. Returns the entry id, or None (off / failed)."""
    if not force and not _enabled():
        return None
    conn = _conn(r)
    if conn is None:
        return None
    try:
        eid = conn.xadd(STREAM, entry(envelope), maxlen=MAXLEN, approximate=True)
        return eid.decode() if isinstance(eid, bytes) else eid
    except Exception:
        return None


def decode(fields: dict) -> dict:
    """The envelope back from stream fields."""
    raw = fields.get(b"env", fields.get("env"))
    if isinstance(raw, bytes):
        raw = raw.decode()
    return json.loads(raw)


def _s(x):
    return x.decode() if isinstance(x, bytes) else x


class Consumer:
    """One member of a consumer group. Handlers must be idempotent."""

    def __init__(self, group: str, name: str, *, r=None, start: str = "$",
                 types: Optional[set] = None):
        self.group, self.name, self.types = group, name, types
        self.conn = _conn(r)
        self._ensure(start)

    def _ensure(self, start: str) -> None:
        try:
            self.conn.xgroup_create(STREAM, self.group, id=start, mkstream=True)
        except Exception as exc:  # BUSYGROUP: it already exists
            if "BUSYGROUP" not in str(exc):
                raise

    def _handle(self, handler: Callable[[str, dict], None], items) -> int:
        done = 0
        for eid, fields in items:
            eid = _s(eid)
            if not fields:          # trimmed away while pending
                self.conn.xack(STREAM, self.group, eid)
                continue
            env = decode(fields)
            if self.types is None or env.get("type") in self.types:
                handler(eid, env)   # raises -> not acked -> redelivered
            self.conn.xack(STREAM, self.group, eid)
            done += 1
        return done

    def reclaim(self, handler) -> int:
        """Take over events another member read but never acked."""
        try:
            res = self.conn.xautoclaim(STREAM, self.group, self.name,
                                       min_idle_time=CLAIM_IDLE_MS, start_id="0-0", count=100)
        except Exception:
            return 0
        items = res[1] if isinstance(res, (list, tuple)) and len(res) > 1 else []
        return self._handle(handler, items)

    def poll(self, handler, *, count: int = 100, block_ms: int = 5000) -> int:
        res = self.conn.xreadgroup(self.group, self.name, {STREAM: ">"},
                                   count=count, block=block_ms)
        done = 0
        for _stream, items in res or []:
            done += self._handle(handler, items)
        return done

    def run(self, handler, *, stop: Callable[[], bool] = lambda: False) -> None:
        last_claim = 0.0
        while not stop():
            if time.monotonic() - last_claim > CLAIM_IDLE_MS / 1000:
                self.reclaim(handler)
                last_claim = time.monotonic()
            self.poll(handler)


def status(r=None) -> dict:
    conn = _conn(r)
    out = {"length": 0, "groups": []}
    try:
        out["length"] = int(conn.xlen(STREAM))
        for g in conn.xinfo_groups(STREAM):
            g = {_s(k): _s(v) for k, v in g.items()}
            out["groups"].append({"name": g.get("name"), "consumers": g.get("consumers"),
                                  "pending": g.get("pending"), "lag": g.get("lag")})
    except Exception:
        pass
    return out


def _main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m services.activity_stream")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    t = sub.add_parser("tail")
    t.add_argument("-n", type=int, default=20)
    args = ap.parse_args(argv)
    conn = _conn()
    if args.cmd == "status":
        print(json.dumps(status(conn), indent=2, default=str))
        print(f"publishing: {'on' if _enabled() else 'off'} (flag {FLAG})")
        return 0
    for eid, fields in reversed(conn.xrevrange(STREAM, count=args.n)):
        env = decode(fields)
        print(_s(eid), env.get("type"), env.get("scope"), json.dumps(env.get("data"))[:160])
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
