"""Scoring many readings (EHP/EHB, levels) cheaply, shared across processes.

Scoring one reading runs the EHP algorithm (about 5 ms), so a 500-member clan
cold is seconds. A score depends only on the stats, the account type and the
rate tables, so it is kept three ways: in this process
(`services.wom_format`'s cache), in Redis for every other worker and service
and the next restart, and worked out only when neither has it. Redis being
away costs time, never an answer.

Used by the Data API's WOM-shaped routes and by the clan stats page.
"""
from __future__ import annotations

import json

#: Scores shared between this service's workers and across restarts.
SCORE_TTL_SECONDS = 7 * 86400


def score_many(readings: list) -> list:
    """`wom_format.scored` for many readings, as cheaply as possible.

    Scoring one reading runs the EHP algorithm (about 5 ms); a 300-member
    clan cold was 2 to 5 seconds per request. A score depends only on the
    stats, the account type and the rate tables, so it is kept three ways:
    in this process, in Redis for the other worker and the next restart, and
    worked out only when neither has it. Redis being away costs time, never
    an answer.
    """
    import hashlib
    import os

    from services import wom_format as fmt
    from utils import efficiency

    keys = [fmt.score_key(reading, efficiency) for reading in readings]
    results = [fmt.cached_score(key[0]) for key in keys]
    missing = [i for i, result in enumerate(results) if result is None]
    if not missing:
        return results

    conn, names = None, {}
    try:
        from utils.redis import RedisClient

        conn = RedisClient().client
        version = int(os.path.getmtime(efficiency.RATES_PATH))
        for i in missing:
            digest = hashlib.sha1(repr((version,) + keys[i][0][1:]).encode()).hexdigest()
            names[i] = f"wom:score:{digest}"
        for i, raw in zip(missing, conn.mget([names[i] for i in missing])):
            if raw:
                results[i] = fmt.remember_score(keys[i][0], json.loads(raw))
    except Exception:
        conn = None

    fresh = {}
    for i in missing:
        if results[i] is None:
            key, bosses, skills, kills = keys[i]
            results[i] = fmt.remember_score(key, fmt._score(readings[i], efficiency, bosses, skills, kills))
            fresh[i] = results[i]
    if conn is not None and fresh:
        try:
            pipe = conn.pipeline()
            for i, result in fresh.items():
                pipe.set(names[i], json.dumps(result), ex=SCORE_TTL_SECONDS)
            pipe.execute()
        except Exception:
            pass
    return results
