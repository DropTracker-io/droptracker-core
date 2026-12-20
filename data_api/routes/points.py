"""``/v2/groups/{id}/points`` — a clan's points board, and changes to it.

    GET  /v2/groups/{id}/points               the ranked board (suggestion #283)
    POST /v2/groups/{id}/points/adjustments   add or remove points (ticket #591)

**Reading.** The board is exactly the one the site's points leaderboard shows,
because both read ``db/point_standings.py``: current members only, manual
adjustments included, RSNs summed per Discord user when the clan combines
accounts, hidden players left out with their rank kept (a gap, as on the
site). ``?period=`` defaults to ``all`` here (the site defaults to the month):
a clan syncing ranks wants the all-time total. A group key always reads its
own board; a global key reads a members-only board only if the clan made it
public.

**Writing.** A group key with ``can_adjust_points`` (switched on by staff or the group's own
admins on the group's API page) may add
or remove its own clan's points, one player per call. The data API's DB user is
SELECT-only, so this module authorizes and resolves the player, then forwards
to the website API's internal route (``web_api/routes/points.py``,
``/internal/points/adjust``), which writes the same ledger row and audit row
the site's "Adjust points" form does, tagged ``[API]``. An optional
``external_id`` makes a retry safe: the same id from the same key within 7
days returns the first result instead of adjusting twice.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import timezone

from quart import Blueprint, g, jsonify, request

from data_api import scope, usage
from data_api.core import SessionLocal, is_statement_timeout
from data_api.limits import Concurrency, check_and_charge
from data_api.serving import int_param, serve_fixed

points_bp = Blueprint("points", __name__)

#: Three index-backed reads for one group (totals, roster, names); flat price.
STANDINGS_COST = 10
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
CACHE_SECONDS = 60

ADJUST_COST = 20
#: Per-key ceiling on adjustments a minute, on top of the tier's budget.
ADJUSTMENTS_PER_MIN = int(os.getenv("DATA_API_POINT_ADJUSTMENTS_PER_MIN", "60"))
#: Same bound as the site's adjust form.
MAX_ADJUST = 1_000_000
IDEMPOTENCY_SECONDS = 7 * 24 * 3600
MAX_EXTERNAL_ID = 64

WEB_API_URL = os.getenv("WEB_API_INTERNAL_URL", "http://127.0.0.1:31325")
INTERNAL_KEY_HEADER = "X-DT-Manual-Key"
FORWARD_TIMEOUT_SECONDS = 15.0


def _json(payload, status: int, headers: dict | None = None):
    response = jsonify(payload)
    response.status_code = status
    for name, value in (headers or {}).items():
        response.headers[name] = value
    return response


def _iso(dt):
    """``player_points.date_added`` is naive server time (UTC on this box)."""
    if dt is None or not hasattr(dt, "isoformat"):
        return None
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


# ── reading ──────────────────────────────────────────────────────────────────

class PeriodRefused(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def resolve_window(session, group_id: int, period: str):
    """``(token, start, end)`` for ``?period=``; raises :class:`PeriodRefused`.

    Same vocabulary as the site (``all``, ``day``, ``week``, ``month``,
    ``YYYYMMDD``, ``YYYYwWW``, ``YYYYMM``, ``season:<id>``), except that an
    unknown word is a 400 here rather than a silent fall-back to the month.
    """
    from sqlalchemy import text

    from db.point_standings import resolve_period

    period = (period or "all").strip().lower()
    if period.startswith("season:"):
        try:
            season_id = int(period.split(":", 1)[1])
        except ValueError:
            raise PeriodRefused(400, "Season periods use the form season:<id>.")
        row = session.execute(text(
            "SELECT start_at, end_at FROM group_point_seasons "
            "WHERE id = :sid AND group_id = :gid"
        ), {"sid": season_id, "gid": int(group_id)}).first()
        if row is None:
            raise PeriodRefused(404, f"No season {season_id} on this group.")
        return f"season:{season_id}", row[0], row[1]

    known = period in ("all", "day", "week", "month") or (
        period.isdigit() and len(period) in (6, 8)) or (
        len(period) == 7 and period[4] == "w" and period[:4].isdigit()
        and period[5:].isdigit())
    if not known:
        raise PeriodRefused(400, "period must be all, day, week, month, YYYYMM, "
                                 "YYYYMMDD, YYYYwWW or season:<id>.")
    try:
        return resolve_period(period)
    except ValueError as exc:
        raise PeriodRefused(400, str(exc))


def standing_payload(standing) -> dict:
    """One board row. ``player_id``/``rsn`` are the account the row is shown
    under; ``accounts`` lists every nameable account behind ``points`` (more
    than one only when the clan combines accounts). A hidden account counts
    towards ``points`` but is never listed."""
    primary = standing.primary
    return {
        "rank": standing.rank,
        "points": standing.points,
        "player_id": primary.player_id,
        "rsn": primary.name,
        "accounts": [
            {"player_id": a.player_id, "rsn": a.name, "points": a.points}
            for a in standing.visible_accounts
        ],
    }


def _board_public(session, group_id: int) -> bool:
    from sqlalchemy import text

    row = session.execute(text(
        "SELECT config_value FROM group_configurations "
        "WHERE group_id = :gid AND config_key = 'points_leaderboard_public'"
    ), {"gid": int(group_id)}).first()
    if row is None or row[0] in (None, ""):
        return True  # the site's default
    return str(row[0]).strip() == "1"


@points_bp.route("/groups/<int:group_id>/points", methods=["GET"])
async def group_points(group_id: int):
    """The clan's points board, ranked, one page at a time.

    ``?period=`` (default ``all``), ``?page=`` / ``?limit=`` (≤500), and
    ``?player=`` (an id or RSN) to return only the row holding that player.
    """
    key = g.api_key
    if not scope.key_may_read_group(key, group_id):
        return _json({"error": "forbidden",
                      "detail": "This key is not scoped to that group."}, 403)

    limit, error = int_param("limit", DEFAULT_LIMIT, 1, MAX_LIMIT)
    if error is not None:
        return error
    page, error = int_param("page", 1, 1, 1_000_000)
    if error is not None:
        return error
    period = request.args.get("period") or "all"
    player_ref = (request.args.get("player") or "").strip()[:64] or None
    own_group = key.get("scope") == "group" and key.get("group_id") == group_id

    def precheck():
        """``(status, detail)`` to refuse with, or ``(None, window)``. Run
        before ``serve_fixed`` so a refusal is neither charged nor metered as
        a success."""
        session = SessionLocal()
        try:
            if not scope.group_exists(session, group_id):
                return 404, "No group with that id."
            if not own_group and not _board_public(session, group_id):
                return 403, "This clan's points board is members-only."
            try:
                return None, resolve_window(session, group_id, period)
            except PeriodRefused as exc:
                return exc.status, exc.detail
        finally:
            session.close()

    status, outcome = await asyncio.to_thread(precheck)
    if status is not None:
        error = {400: "malformed_parameter", 403: "forbidden", 404: "not_found"}[status]
        return _json({"error": error, "detail": outcome}, status)
    token, start, end = outcome

    def build(session):
        from db.point_standings import (combine_enabled, find_standing,
                                        load_standings, paginate,
                                        points_enabled, visible_standings)

        combine = combine_enabled(session, group_id)
        board = visible_standings(
            load_standings(session, group_id, start=start, end=end, combine=combine))
        body = {
            "group_id": group_id,
            "period": token,
            "period_start": _iso(start),
            "period_end": _iso(end),
            # Rows are Discord users (their RSNs summed) rather than RSNs.
            "combined": bool(combine),
            # Whether the clan has its points system switched on at all. An
            # off system can still hold rows from when it was on.
            "points_enabled": bool(points_enabled(session, group_id)),
        }
        if player_ref is not None:
            player_id = scope.resolve_player_ref(session, player_ref)
            hit = (find_standing(board, player_id=player_id)
                   if player_id is not None else None)
            body["entry"] = standing_payload(hit) if hit is not None else None
            return body
        rows, page_no, pages = paginate(board, page, limit)
        body.update({
            "total": len(board),
            "page": page_no,
            "pages": pages,
            "limit": limit,
            "entries": [standing_payload(s) for s in rows],
        })
        return body

    return await serve_fixed("groups.points", STANDINGS_COST, build,
                             cache_seconds=CACHE_SECONDS)


# ── writing ──────────────────────────────────────────────────────────────────

class AdjustmentError(Exception):
    def __init__(self, status: int, error: str, detail: str):
        super().__init__(detail)
        self.status, self.error, self.detail = status, error, detail


def parse_adjustment(body) -> dict:
    """Validate the request body; raises :class:`AdjustmentError` (422)."""
    def bad(detail):
        return AdjustmentError(422, "invalid_adjustment", detail)

    if not isinstance(body, dict):
        raise AdjustmentError(400, "malformed_body", "Send a JSON object.")
    # Explicit None checks: player id 0 is a real id.
    ref = body.get("player")
    if ref is None or ref == "":
        ref = body.get("player_id")
    if ref is None or ref == "" or isinstance(ref, (bool, dict, list)):
        raise bad("'player' is required (an RSN or a DropTracker player id).")
    amount = body.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise bad("'amount' must be a whole number (negative to remove points).")
    if amount == 0:
        raise bad("'amount' must not be zero.")
    if abs(amount) > MAX_ADJUST:
        raise bad(f"'amount' must be between -{MAX_ADJUST:,} and {MAX_ADJUST:,}.")
    reason = body.get("reason")
    reason = reason.strip() if isinstance(reason, str) else ""
    if not 3 <= len(reason) <= 120:
        raise bad("'reason' is required, 3 to 120 characters. It is shown in the "
                  "clan's points history.")
    external_id = body.get("external_id")
    if external_id is not None:
        if not isinstance(external_id, (str, int)) or isinstance(external_id, bool):
            raise bad("'external_id' must be a string.")
        external_id = str(external_id).strip()
        if not 1 <= len(external_id) <= MAX_EXTERNAL_ID:
            raise bad(f"'external_id' must be 1 to {MAX_EXTERNAL_ID} characters.")
    return {"player": str(ref), "amount": int(amount), "reason": reason,
            "external_id": external_id or None}


def _redis():
    from utils.redis import RedisClient

    return RedisClient().client


def _rate_ok(key_id: int) -> bool:
    """The per-key adjustments-per-minute ceiling (fails open on Redis)."""
    try:
        conn = _redis()
        bucket = f"dataapi:ptsadj:rate:{int(key_id)}:{int(time.time()) // 60}"
        pipe = conn.pipeline()
        pipe.incr(bucket, 1)
        pipe.expire(bucket, 120)
        return int(pipe.execute()[0]) <= ADJUSTMENTS_PER_MIN
    except Exception:
        return True


def _idem_key(key_id: int, external_id: str) -> str:
    return f"dataapi:ptsadj:idem:{int(key_id)}:{external_id}"


def claim_external_id(key_id: int, external_id: str):
    """``("new", None)`` when this call owns the id, ``("done", result)`` when
    an earlier call finished with it, ``("pending", None)`` while one is still
    in flight. Without Redis there is no idempotency: ``("new", None)``."""
    try:
        conn = _redis()
        name = _idem_key(key_id, external_id)
        if conn.set(name, "pending", nx=True, ex=IDEMPOTENCY_SECONDS):
            return "new", None
        stored = conn.get(name)
        if isinstance(stored, bytes):
            stored = stored.decode("utf-8", "replace")
        if stored and stored != "pending":
            return "done", json.loads(stored)
        return "pending", None
    except Exception:
        return "new", None


def finish_external_id(key_id: int, external_id: str, result: dict | None) -> None:
    """Store the result for replays, or release the id when the write failed
    so the caller's retry is not refused."""
    try:
        conn = _redis()
        name = _idem_key(key_id, external_id)
        if result is None:
            conn.delete(name)
        else:
            conn.set(name, json.dumps(result), ex=IDEMPOTENCY_SECONDS)
    except Exception:
        pass


async def _forward(payload: dict):
    import httpx

    secret = (os.getenv("MANUAL_SUBMIT_KEY") or "").strip()
    async with httpx.AsyncClient(timeout=FORWARD_TIMEOUT_SECONDS) as client:
        resp = await client.post(f"{WEB_API_URL}/api/v1/internal/points/adjust",
                                 json=payload, headers={INTERNAL_KEY_HEADER: secret})
    try:
        data = resp.json()
    except Exception:
        data = {}
    return resp.status_code, data


_NOT_ALLOWED = {
    "error": "forbidden",
    "detail": "This key cannot adjust points. That needs a group key with points "
              "access, for its own group. A group admin can switch it on for the "
              "key on the group's API access page on droptracker.io.",
}


@points_bp.route("/groups/<int:group_id>/points/adjustments", methods=["POST"])
async def adjust_points(group_id: int):
    key = g.api_key
    started = time.perf_counter()
    endpoint = "groups.points_adjust"

    def done(status: int, body: dict, headers: dict | None = None, cost: int = 0):
        # Metered here, so the app-wide failure hook must not meter it again.
        g.dataapi_metered = True
        usage.record(key["key_id"], endpoint, status,
                     (time.perf_counter() - started) * 1000, cost,
                     limited=status == 429)
        return _json(body, status, {"Cache-Control": "no-store", **(headers or {})})

    if (key.get("scope") != "group" or not key.get("can_adjust_points")
            or key.get("group_id") != group_id):
        return done(403, _NOT_ALLOWED)

    try:
        fields = parse_adjustment(await request.get_json(force=True, silent=True))
    except AdjustmentError as err:
        return done(err.status, {"error": err.error, "detail": err.detail})

    decision = await asyncio.to_thread(
        check_and_charge, key["key_id"], key["limits"], ADJUST_COST)
    if not decision.allowed:
        headers = dict(decision.headers)
        if decision.retry_after:
            headers["Retry-After"] = str(decision.retry_after)
        return done(429, {"error": "rate_limited", "limit": decision.reason,
                          "detail": f"Exceeded the {decision.reason} budget for this key."},
                    headers)
    if not await asyncio.to_thread(_rate_ok, key["key_id"]):
        return done(429, {"error": "rate_limited", "limit": "point_adjustments_per_min",
                          "detail": f"At most {ADJUSTMENTS_PER_MIN} adjustments a minute per key."},
                    {"Retry-After": str(60 - int(time.time()) % 60)})

    external_id = fields["external_id"]
    if external_id is not None:
        state, previous = await asyncio.to_thread(
            claim_external_id, key["key_id"], external_id)
        if state == "done":
            return done(200, {**previous, "duplicate": True}, cost=ADJUST_COST)
        if state == "pending":
            return done(409, {"error": "in_progress",
                              "detail": "An adjustment with this external_id is still "
                                        "being processed. Retry shortly."},
                        {"Retry-After": "2"})

    result = None
    try:
        with Concurrency(key["key_id"], key["limits"]["max_concurrency"]) as slot:
            if not slot.acquired:
                return done(429, {"error": "too_many_concurrent_requests",
                                  "detail": "This key already has its maximum number of "
                                            "requests in flight."}, {"Retry-After": "1"})

            def _lookup():
                from data_api.routes.submissions import _resolve_member

                session = SessionLocal()
                try:
                    return _resolve_member(session, group_id, fields["player"])
                finally:
                    session.close()

            try:
                member = await asyncio.to_thread(_lookup)
            except Exception as exc:
                if is_statement_timeout(exc):
                    return done(503, {"error": "query_too_heavy", "detail": "Try again shortly."})
                raise
            if member is None:
                return done(404, {"error": "not_found",
                                  "detail": "No player by that name or id is a member of "
                                            "this group."})
            player_id, player_name = member

            try:
                status_code, data = await _forward({
                    "group_id": group_id,
                    "player_id": player_id,
                    "amount": fields["amount"],
                    "reason": fields["reason"],
                    "api_key_id": int(key["key_id"]),
                })
            except Exception:
                status_code, data = 503, {}
            if status_code != 200 or not isinstance(data, dict) or "entry_id" not in data:
                if 400 <= status_code < 500 and status_code != 401:
                    detail = (data.get("detail") or data.get("title")
                              if isinstance(data, dict) else None)
                    return done(422, {"error": "rejected",
                                      "detail": detail or "The adjustment was refused."})
                return done(503, {"error": "unavailable",
                                  "detail": "Points could not be written right now. "
                                            "Nothing was changed; try again shortly."},
                            {"Retry-After": "5"})

            def _board_total():
                from db.point_standings import display_total

                session = SessionLocal()
                try:
                    return display_total(session, group_id, player_id)
                finally:
                    session.close()

            try:
                board_total = await asyncio.to_thread(_board_total)
            except Exception:
                board_total = None
            result = {
                "entry_id": int(data["entry_id"]),
                "group_id": group_id,
                "player_id": player_id,
                "rsn": player_name,
                "amount": fields["amount"],
                "reason": fields["reason"],
                "external_id": external_id,
                # This RSN's all-time total in the clan after the change.
                "new_total": int(data.get("new_total") or 0),
                # The all-time total the clan's board shows for this player:
                # the same as new_total unless the clan combines accounts.
                "board_total": board_total,
                "duplicate": False,
            }
            return done(201, result, dict(decision.headers), cost=ADJUST_COST)
    finally:
        if external_id is not None:
            await asyncio.to_thread(finish_external_id, key["key_id"], external_id, result)
