"""Move queued product-analytics events into analytics_events, then prune.

Run by droptracker-analytics-flush.timer every 5 minutes. A run with an empty
queue is one Redis LRANGE. Exit 1 when the database refused a batch (the batch
is back on the queue; health_watch flags the failed timer run).

    venv/bin/python -m scripts.flush_analytics            # flush + prune
    venv/bin/python -m scripts.flush_analytics --status   # queue depth, drops
"""
from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--status", action="store_true", help="print queue state and exit")
    args = ap.parse_args(argv)

    from services import product_analytics as pa
    from utils.redis import redis_client

    conn = redis_client.client
    if args.status:
        dropped = {k.decode() if isinstance(k, bytes) else k: int(v)
                   for k, v in (conn.hgetall(pa.DROPPED_KEY) or {}).items()}
        print(f"queued: {conn.llen(pa.QUEUE_KEY)}  dropped: {dropped or 'none'}")
        return 0

    from db.models.base import Session

    s = Session()
    try:
        try:
            n = pa.flush(s, r=conn)
        except Exception as exc:  # noqa: BLE001
            print(f"flush failed, batch requeued: {exc}", file=sys.stderr)
            return 1
        pruned = pa.prune(s)
        if n or pruned:
            print(f"flushed {n}, pruned {pruned}")
        return 0
    finally:
        s.close()


if __name__ == "__main__":
    sys.exit(main())
