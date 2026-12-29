"""One leaderboard per clan event. Reads use published snapshots, never rescan
on a page view. The lifecycle worker and organizer writes serialize per event.

Finding an event's drops means walking every drop its players had since the
start (8 s for 286 players over a month), too slow for a 60 s tick. So each
process does that once per event, then only looks at drop rows added since;
the drops it knows are re-read by primary key, so hiding, moderation and edits
apply on the next tick. RESCAN_EVERY and the final tick walk everything again.
"""
import json
from datetime import datetime, timedelta

from sqlalchemy import and_, func, select

from db.models import (AuditLog, Drop, DropGroupModeration, EventTeam, EventTeamMember,
                       EventWindow, ItemList, NpcList, Player)
from db.models.events import EventLuckLadder as Ladder
from services.luck_ladder import score, validate
from utils.event_window import effective_window_start


RESCAN_EVERY = timedelta(hours=6)
# Rows can commit out of drop_id order, so each look back overlaps the last.
ID_OVERLAP = 20_000
# MariaDB stops using the player index for an IN list of 1000 or more.
PLAYER_BATCH = 200
ID_BATCH = 900
_scans = {}


def _batches(values, size):
    values = sorted(values)
    return (values[i:i + size] for i in range(0, len(values), size))


def _candidate_ids(s, event, players, forms, start, now, full):
    """drop_ids that may count for this event; the caller applies every rule."""
    key = (frozenset(forms), start, event.ends_at)
    scan = _scans.get(event.id)
    if full or scan is None or scan["key"] != key or now - scan["at"] >= RESCAN_EVERY:
        scan = dict(key=key, at=now, players=set(), ids=set(), top=0)
    ids, top = set(scan["ids"]), s.scalar(select(func.max(Drop.drop_id))) or 0
    if scan["players"]:
        ids.update(d for d, pid in s.execute(
            select(Drop.drop_id, Drop.player_id)
            .where(Drop.drop_id > scan["top"] - ID_OVERLAP, Drop.npc_id.in_(list(forms)))
        ) if pid in players)
    for chunk in _batches(players - scan["players"], PLAYER_BATCH):
        ids.update(s.scalars(select(Drop.drop_id).where(
            Drop.player_id.in_(chunk), Drop.date_added >= start,
            Drop.date_added < event.ends_at, Drop.npc_id.in_(list(forms)))))
    _scans[event.id] = dict(scan, players=set(players), ids=ids, top=top)
    return ids


def validate_activation(s, event):
    row = s.get(Ladder, event.id)
    if event.mode != "standard" or not event.group_id or not event.starts_at or not event.ends_at:
        raise ValueError("Luck Ladder needs one clan, a start and an end.")
    if not row:
        raise ValueError("Save Luck Ladder boss targets before starting.")


def _members(s, event, saved, now):
    # Keep the first team and past contributions. A departure closes eligibility,
    # and rejoining starts a new interval without resetting earlier KC.
    roster = json.loads(json.dumps(saved or {}))
    current = set()
    for pid, joined, team, name, player in s.execute(
        select(EventTeamMember.player_id, EventTeamMember.joined_at, EventTeam.id,
               EventTeam.name, Player.player_name)
        .select_from(EventTeamMember)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .join(Player, Player.player_id == EventTeamMember.player_id)
        .where(EventTeamMember.event_id == event.id, EventTeam.event_id == event.id)
        .order_by(EventTeamMember.player_id)
    ):
        key = str(pid)
        current.add(key)
        m = roster.setdefault(key, dict(team=team, team_name=name, intervals=[]))
        m["name"] = player
        if team == m["team"]:
            m["team_name"] = name
        if not m["intervals"] or m["intervals"][-1][1] is not None:
            m["intervals"].append([(joined or now).isoformat(), None])
    for key in roster.keys() - current:
        if roster[key]["intervals"][-1][1] is None:
            roster[key]["intervals"][-1][1] = now.isoformat()
    return roster


def _evidence(s, event, row, now, full=False):
    if not row.roster:
        return []
    start = effective_window_start(event.starts_at, event.activated_at)
    windows = None
    if event.schedule_config:
        windows = s.execute(select(EventWindow.starts_at, EventWindow.ends_at)
                            .where(EventWindow.event_id == event.id)).all()
    policy = event.submission_policy or "all"
    # The NPC picker returns one representative ID per name. Include every
    # form of the selected boss, all sharing one target.
    by_name = {b["name"]: b["id"] for b in row.config["bosses"]}
    forms = {npc: by_name[name] for npc, name in s.execute(
        select(NpcList.npc_id, NpcList.npc_name).where(NpcList.npc_name.in_(list(by_name)))
    ) if name in by_name}
    players = {int(k) for k in row.roster}
    query = (
        select(Drop.drop_id, Drop.player_id, Drop.npc_id, Drop.kill_count, Drop.item_id,
               ItemList.item_name, Drop.quantity, Drop.value, Drop.date_added, Drop.source)
        .outerjoin(ItemList, Drop.item_id == ItemList.item_id)
        .outerjoin(DropGroupModeration, and_(DropGroupModeration.drop_id == Drop.drop_id,
                                             DropGroupModeration.group_id == event.group_id))
        .where(Drop.date_added >= start, Drop.date_added < min(now, event.ends_at),
               Drop.npc_id.in_(list(forms)),
               Drop.hidden.is_not(True), Drop.quantity > 0, Drop.value >= 0, Drop.item_id > 0,
               (DropGroupModeration.status.is_(None) | (DropGroupModeration.status == "approved")))
    )
    drops = []
    for chunk in _batches(_candidate_ids(s, event, players, forms, start, now, full), ID_BATCH):
        drops.extend(d for d in s.execute(query.where(Drop.drop_id.in_(chunk)))
                     if d.player_id in players)
    drops.sort(key=lambda d: (d.date_added, d.drop_id))
    result = []
    for d in drops:
        if policy == "api_only" and d.source:
            continue
        stamp = d.date_added.isoformat()
        if not any(a <= stamp and (not b or stamp < b)
                   for a, b in row.roster[str(d.player_id)]["intervals"]):
            continue
        window = 0
        if windows is not None:
            window = next((a.isoformat() for a, b in windows if a <= d.date_added < b), None)
            if window is None:
                continue
        result.append(dict(
            pid=d.player_id, boss=forms[d.npc_id], id=d.drop_id, item=d.item_id, window=window,
            name=d.item_name or f"Item #{d.item_id}", qty=d.quantity, value=d.value,
            kc=d.kill_count if d.kill_count and d.kill_count > 0 else None,
            confirm=bool(event.requires_confirmation or (d.source and policy != "all")),
        ))
    return result


def _publish(s, event, row, now, final=False):
    if row.finalized_at is None:
        row.roster = _members(s, event, row.roster, now)
        evidence = _evidence(s, event, row, now, full=final)
        solo = event.formation_mode == "solo"
    else:
        evidence, solo = row.frozen, row.board["solo"]
    board, queue = score(row.config, row.roster, evidence, row.decisions or {}, solo)
    row.board, row.queue = board, queue
    if final:
        row.finalized_at = now
        _scans.pop(event.id, None)
    if row.finalized_at:
        row.frozen = evidence if queue else None
    s.flush()


def tick(s, event, now, final=False):
    row = s.get(Ladder, event.id, with_for_update=True, populate_existing=True)
    if row is None:
        raise ValueError("Missing Luck Ladder configuration.")
    if not row.finalized_at and event.status == "active":
        _publish(s, event, row, now, final)


def admin_view(row):
    if not row:
        return dict(config=None, revision=0, queue=[])
    return dict(config=row.config, revision=row.revision, queue=row.queue or [])


def update(s, event, actor, body, now=None):
    now = now or datetime.now()
    if not isinstance(body, dict) or type(body.get("revision")) is not int:
        raise ValueError("Missing settings revision.")
    row = s.get(Ladder, event.id, with_for_update=True, populate_existing=True)
    if body["revision"] != (row.revision if row else 0):
        raise ValueError("Settings changed. Reload before saving.")
    before = None
    if set(body) == {"revision", "config"}:
        if event.status not in ("active", "draft") or (row and row.finalized_at):
            raise ValueError("Ended events cannot be edited.")
        config = body["config"]
        ids = validate(config)
        names = dict(s.execute(select(NpcList.npc_id, NpcList.npc_name)
                               .where(NpcList.npc_id.in_(ids))).all())
        if set(names) != ids:
            raise ValueError("Select known bosses.")
        if len(set(names.values())) != len(ids):
            raise ValueError("Set one target per boss, including all variants with that name.")
        if not row:
            row = Ladder(event_id=event.id, revision=0)
            s.add(row)
        before = row.config
        row.config = dict(config, bosses=[dict(b, name=names[b["id"]]) for b in config["bosses"]])
        action = "config"
    elif row and set(body) == {"revision", "token", "decision"}:
        issue = next((q for q in row.queue or [] if q["token"] == body["token"]), None)
        if not issue:
            raise ValueError("Review has changed. Reload first.")
        decision = body["decision"]
        valid = {"gap": ("verify",), "confirm": ("approve", "exclude"), "missing": ("exclude",)}
        assign = issue["reason"] == "missing" and type(decision) is int and 0 < decision <= 2147483647
        if not assign and decision not in valid[issue["reason"]]:
            raise ValueError("Check the evidence before resolving this entry.")
        before = issue
        row.decisions = {**(row.decisions or {}), issue["token"]: decision}
        action = "review"
    else:
        raise ValueError("Invalid Luck Ladder change.")
    row.revision += 1
    s.add(AuditLog(actor_user_id=actor, group_id=event.group_id, event_id=event.id,
                   action="luck_ladder." + action, before=json.dumps(before), after=json.dumps(body)))
    if event.status != "draft":
        _publish(s, event, row, now)
    s.flush()
    return admin_view(row)


def placements(s, event, limit):
    row = s.get(Ladder, event.id)
    if not row or not row.board:
        return []
    return [dict(team_id=None if row.board["solo"] else r["id"], name=r["name"],
                 rank=r["rank"], score=int(r["score"]), score_text=f"{int(r['score']):,} GP")
            for r in row.board["standings"] if r["rank"]][:limit]


def board_view(s, event, limit, loc):
    """Use the existing bounded GP renderer for configured Discord boards."""
    from services.loot_rush_discord import safe_name
    from utils.i18n import tr

    row = s.get(Ladder, event.id)
    if not row or not row.board or (event.status == "past" and not row.finalized_at):
        return "Luck Ladder", [{"loot_rush_line": tr("Standings unavailable.", loc)}], 0
    ranking = {"highest": "Highest single", "lowest": "Lowest single",
               "richest": "Richest", "driest": "Driest"}[row.config["ranking"]]
    title = f"Luck Ladder · {ranking}"
    if row.queue:
        title += " · " + tr("{count} pending review", loc, count=len(row.queue))
    entries = row.board["standings"]
    lines = []
    for entrant in entries[:limit]:
        rank = entrant["rank"]
        label = f"#{rank}" if rank else f"{entrant['done']}/{entrant['target']}"
        name = safe_name(entrant["name"])
        score_gp = f"{int(entrant['score']):,} GP" if entrant["done"] else "—"
        lines.append({"loot_rush_line": f"`{label}` **{name}** — `{score_gp}`"})
    return title, lines or [{"loot_rush_line": tr("No qualifying drops.", loc)}], sum(
        r["qualified"] for r in entries
    )
