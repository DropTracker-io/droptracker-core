"""Clan points for voice time (dev-tracker #47 t506/t507; decisions D1, D3, D4).

GuildTracker records voice time in *pieces*: one piece of one stint in one
channel, at most 15 minutes, each with a stable id. The event reader
(services/guildtracker_events.py) hands every ``voice.session`` piece here.

**Per clan (D3).** Every clan on the piece's server that awards voice time
handles it independently, with its own rules and its own ledger: one piece
can pay into two clans.

**What counts** (the clan's rules, config keys in web_api/config_registry.py,
category ``voice_points``):

* AFK channel pieces count 0 (always; not a setting);
* channels in ``voice_excluded_channels`` count 0;
* time alone counts only with ``voice_count_alone`` (default off);
* deafened time counts unless ``voice_count_deafened`` is off;
* with both left out: ``seconds - alone - deafened + alone_and_deafened``
  (the overlap would otherwise be taken away twice).

**Award unit (D4).** Whole points per hour, seconds carried forward (three
20 minute pieces make an hour), remainder kept. An optional daily cap per
member (UTC day): once reached, further time that day is discarded, not
carried into tomorrow.

**Where it lands (D1).** Discord member -> DropTracker user -> their main
account in that clan (db/main_accounts.py). No user, no main, or the main is
no longer a member: the time is dropped (not banked) and counted in a metric.

**Ledger.** ``player_points`` with ``entry_type`` 30, reason "Voice time", one
row per player per clan per UTC day updated in place, dated inside that day so
seasons and monthly boards bucket it. A main that changes mid-day starts a new
row. A points reset deletes rows: a deleted row is never brought back (the
next award starts a fresh row holding only new points). No Discord message and
no ``notify_points_awarded``: voice awards are silent.

Pieces already counted for a clan are remembered (``voice_point_pieces``), so
a replayed event never pays twice.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Optional

#: player_points.entry_type for voice time. Declared beside the others:
#: NULL submission, 10/11 event placement/participation
#: (services/event_point_awards.py), 20/21 pet duplicates
#: (data/submissions/pet_points.py), 99 manual (commands/group_admin.py).
VOICE_ENTRY_TYPE = 30
VOICE_REASON = "Voice time"

CONFIG_KEYS = ("voice_points_enabled", "voice_points_per_hour", "voice_points_daily_cap",
               "voice_count_alone", "voice_count_deafened", "voice_excluded_channels")

#: Pieces remembered for idempotency this long (GuildTracker keeps 30 days).
PIECE_RETENTION_DAYS = 35


# --------------------------------------------------------------------------- #
# Pure: rules, counting, carry
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class VoiceRules:
    enabled: bool = False
    per_hour: int = 1
    daily_cap: int = 0
    count_alone: bool = False
    count_deafened: bool = True
    excluded: frozenset = frozenset()

    @property
    def active(self) -> bool:
        return self.enabled and self.per_hour > 0


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _int(v, default: int, lo: int, hi: int) -> int:
    """Legacy config rows use '0'/junk as "unset" (memory config-zero-sentinels):
    anything unparsable or out of range is the default. 0 is a real value for
    the cap (no limit) and for per-hour (nothing)."""
    try:
        n = int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default
    return n if lo <= n <= hi else default


def rules_from_config(cfg: dict) -> VoiceRules:
    """``cfg``: config_key -> stored text (absent = default)."""
    excluded = frozenset(p.strip() for p in str(cfg.get("voice_excluded_channels") or "").split(",")
                         if p.strip())
    return VoiceRules(
        enabled=_truthy(cfg["voice_points_enabled"]) if cfg.get("voice_points_enabled") is not None else False,
        per_hour=_int(cfg.get("voice_points_per_hour"), 1, 0, 1000)
        if cfg.get("voice_points_per_hour") not in (None, "") else 1,
        daily_cap=_int(cfg.get("voice_points_daily_cap"), 0, 0, 100000),
        count_alone=_truthy(cfg["voice_count_alone"]) if cfg.get("voice_count_alone") is not None else False,
        count_deafened=_truthy(cfg["voice_count_deafened"]) if cfg.get("voice_count_deafened") is not None else True,
        excluded=excluded,
    )


def counted_seconds(piece: dict, rules: VoiceRules) -> int:
    """How much of one piece counts under these rules."""
    if piece.get("afk"):
        return 0
    if str(piece.get("channel_id") or "") in rules.excluded:
        return 0
    total = max(0, int(piece.get("seconds") or 0))
    alone = max(0, int(piece.get("seconds_alone") or 0))
    deaf = max(0, int(piece.get("seconds_deafened") or 0))
    both = max(0, int(piece.get("seconds_alone_deafened") or 0))
    counted = total
    if not rules.count_alone:
        counted -= alone
    if not rules.count_deafened:
        counted -= deaf
    if not rules.count_alone and not rules.count_deafened:
        counted += both
    return max(0, min(total, counted))


@dataclass
class Carry:
    carry_seconds: int = 0
    day: Optional[date] = None
    points_today: int = 0
    seconds_today: int = 0


def apply_seconds(state: Carry, counted: int, day: date, rules: VoiceRules) -> tuple:
    """Add ``counted`` seconds on UTC ``day``. Returns ``(points, new_state)``.

    A piece from an earlier day than the open one (a late event) is booked to
    the open day, so it can never get round a cap that day already reached.
    """
    s = replace(state)
    if s.day is None or day > s.day:
        s.day, s.points_today, s.seconds_today = day, 0, 0
    if not rules.active or counted <= 0:
        return 0, s
    s.seconds_today += counted
    cap = rules.daily_cap
    if cap and s.points_today >= cap:
        s.carry_seconds = 0
        return 0, s
    total = s.carry_seconds + counted
    points = (total * rules.per_hour) // 3600
    leftover = (total * rules.per_hour - points * 3600) // rules.per_hour
    if cap and s.points_today + points >= cap:
        points = cap - s.points_today
        leftover = 0
    s.points_today += points
    s.carry_seconds = int(leftover)
    return int(points), s


def piece_day(piece: dict) -> date:
    end = _parse_dt(piece.get("ended_at")) or datetime.utcnow()
    return end.date()


def _parse_dt(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        s = str(value).replace("Z", "")
        return datetime.fromisoformat(s.split("+")[0])
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# DB
# --------------------------------------------------------------------------- #
@dataclass
class BatchContext:
    """Per-batch caches so a batch of pieces costs a handful of queries."""
    rules: dict = field(default_factory=dict)       # group_id -> VoiceRules
    active: dict = field(default_factory=dict)      # group_id -> points system on
    users: dict = field(default_factory=dict)       # discord id -> user_id | None
    stats: dict = field(default_factory=lambda: {
        "pieces": 0, "awarded_points": 0, "counted_seconds": 0, "dropped_seconds": 0,
        "dropped_no_user": 0, "dropped_no_main": 0, "dropped_not_member": 0, "duplicates": 0,
    })


def load_rules(session, group_id: int) -> VoiceRules:
    from sqlalchemy import bindparam, text

    stmt = text(
        "SELECT config_key, config_value, long_value FROM group_configurations "
        "WHERE group_id = :gid AND config_key IN :keys ORDER BY id ASC"
    ).bindparams(bindparam("keys", expanding=True))
    cfg: dict = {}
    for key, value, long_value in session.execute(stmt, {"gid": int(group_id), "keys": list(CONFIG_KEYS)}):
        if key in cfg:
            continue  # lowest id wins, like the settings route reads it
        v = value
        if key == "voice_excluded_channels" and long_value and len(str(value or "")) < 10:
            v = long_value
        cfg[key] = v
    return rules_from_config(cfg)


def _user_id_for(session, ctx: BatchContext, discord_id: str) -> Optional[int]:
    from sqlalchemy import text

    if discord_id not in ctx.users:
        row = session.execute(text("SELECT user_id FROM users WHERE discord_id = :d LIMIT 1"),
                              {"d": str(discord_id)}).first()
        ctx.users[discord_id] = int(row[0]) if row is not None else None
    return ctx.users[discord_id]


def _points_active(group_id: int, session, ctx: BatchContext) -> bool:
    if group_id not in ctx.active:
        from db.point_standings import group_points_active

        ctx.active[group_id] = bool(group_points_active(group_id, session=session))
    return ctx.active[group_id]


def _drop(ctx: BatchContext, reason: str, seconds: int) -> None:
    ctx.stats[reason] += 1
    ctx.stats["dropped_seconds"] += seconds


def award_piece(session, group_id: int, piece: dict, rules: VoiceRules, ctx: BatchContext,
                now: Optional[datetime] = None) -> int:
    """One clan, one piece. Returns points awarded. Caller commits."""
    from db.main_accounts import main_player_for
    from db.models.group_points import PlayerPoints
    from db.models.guildtracker import VoicePointCarry, VoicePointPiece
    from db.point_standings import member_player_ids

    try:
        piece_id = int(str(piece.get("id")))
    except (TypeError, ValueError):
        return 0
    if session.get(VoicePointPiece, (int(group_id), piece_id)) is not None:
        ctx.stats["duplicates"] += 1
        return 0
    session.add(VoicePointPiece(group_id=int(group_id), piece_id=piece_id, created_at=now or datetime.utcnow()))

    counted = counted_seconds(piece, rules)
    if counted <= 0:
        return 0
    discord_id = str(piece.get("user_id") or "")
    user_id = _user_id_for(session, ctx, discord_id) if discord_id else None
    if user_id is None:
        _drop(ctx, "dropped_no_user", counted)
        return 0
    main = main_player_for(session, user_id, group_id)
    if main is None:
        _drop(ctx, "dropped_no_main", counted)
        return 0
    if main not in member_player_ids(session, group_id, [main]):
        _drop(ctx, "dropped_not_member", counted)
        return 0

    row = session.get(VoicePointCarry, (int(group_id), discord_id))
    if row is None:
        row = VoicePointCarry(group_id=int(group_id), discord_user_id=discord_id, carry_seconds=0,
                              points_today=0, seconds_today=0, month_seconds=0, month_points=0)
        session.add(row)
    day = piece_day(piece)
    state = Carry(int(row.carry_seconds or 0), row.day, int(row.points_today or 0), int(row.seconds_today or 0))
    new_day = state.day is None or day > state.day
    points, state = apply_seconds(state, counted, day, rules)
    row.carry_seconds, row.day = state.carry_seconds, state.day
    row.points_today, row.seconds_today = state.points_today, state.seconds_today
    if new_day:
        row.ledger_row_id = None
    month = state.day.strftime("%Y%m")
    if row.month != month:
        row.month, row.month_seconds, row.month_points = month, 0, 0
    row.month_seconds = int(row.month_seconds or 0) + counted
    row.month_points = int(row.month_points or 0) + points
    ctx.stats["counted_seconds"] += counted

    if points <= 0:
        return 0
    ledger = None
    if row.ledger_row_id is not None and row.ledger_player_id == main:
        ledger = session.get(PlayerPoints, int(row.ledger_row_id))
        if ledger is not None and (ledger.group_id != int(group_id) or ledger.entry_type != VOICE_ENTRY_TYPE):
            ledger = None
    if ledger is None:
        # New day, new main, or the row was wiped by a points reset: start a
        # fresh row with only these points (never resurrect what was reset).
        end = _parse_dt(piece.get("ended_at"))
        stamp = end if end is not None and end.date() == state.day else datetime.combine(state.day, datetime.min.time())
        ledger = PlayerPoints(player_id=main, group_id=int(group_id), amount=points, reason=VOICE_REASON,
                              entry_type=VOICE_ENTRY_TYPE, entry_id=None, date_added=stamp)
        session.add(ledger)
        session.flush()
        row.ledger_row_id, row.ledger_player_id = int(ledger.id), main
    else:
        ledger.amount = int(ledger.amount or 0) + points
    ctx.stats["awarded_points"] += points
    return points


def handle_piece(session, guild_id: str, piece: dict, ctx: BatchContext,
                 links: Optional[list] = None, now: Optional[datetime] = None) -> int:
    """A ``voice.session`` piece from ``guild_id``: pay every clan there that
    awards voice time. ``links`` = that server's active links (connected, flag
    on); the event reader passes them. Returns total points awarded."""
    from services.guildtracker_link import SCOPE_VOICE, has_scope

    ctx.stats["pieces"] += 1
    total = 0
    for link in links or []:
        gid = int(link.group_id)
        if not has_scope(link.scopes, SCOPE_VOICE):
            continue
        if gid not in ctx.rules:
            ctx.rules[gid] = load_rules(session, gid)
        rules = ctx.rules[gid]
        if not rules.active or not _points_active(gid, session, ctx):
            continue
        total += award_piece(session, gid, piece, rules, ctx, now)
    return total


def prune_pieces(session, now: Optional[datetime] = None) -> int:
    from datetime import timedelta

    from db.models.guildtracker import VoicePointPiece

    cutoff = (now or datetime.utcnow()) - timedelta(days=PIECE_RETENTION_DAYS)
    return session.query(VoicePointPiece).filter(VoicePointPiece.created_at < cutoff) \
        .delete(synchronize_session=False)


def month_summary(session, group_id: int, discord_id: str, now: Optional[datetime] = None) -> Optional[dict]:
    """{"seconds", "points"} counted this month for the member card, or None."""
    from db.models.guildtracker import VoicePointCarry

    row = session.get(VoicePointCarry, (int(group_id), str(discord_id)))
    month = (now or datetime.utcnow()).strftime("%Y%m")
    if row is None or row.month != month:
        return {"seconds": 0, "points": 0}
    return {"seconds": int(row.month_seconds or 0), "points": int(row.month_points or 0)}


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h, m = seconds // 3600, (seconds % 3600) // 60
    return f"{h}h {m}m" if h else f"{m}m"
