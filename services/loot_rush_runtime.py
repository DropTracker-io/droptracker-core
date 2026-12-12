"""Reconcile a single pilot event under its parent lock. Caller owns commits.

Queue messages can arrive before clan split writes. Use them only for affirmative
solo evidence. Re-read committed values and group decisions on every sweep,
including shares received from a looter who never entered the event.
"""

import hashlib
import json
from collections import defaultdict
from dataclasses import asdict

from sqlalchemy import select

from db.models import (
    AuditLog,
    Drop,
    DropGroupModeration,
    DropSplit,
    Event,
    EventLootRush,
    EventTeam,
    EventTeamMember,
    EventWindow,
    Player,
    User,
)
from db.models import EventLootRushCredit as Credit
from db.models import EventLootRushDrop as Decision
from services.loot_rush import Drop as Entry
from services.loot_rush import Entrant, Rules, credits_for_drop, score
from services.split_credits import group_has_split_tracking
from utils.event_window import effective_window_start


def _lock(s, eid):
    status = s.scalar(
        select(Event.status)
        .where(Event.id == eid, Event.kind == "loot_rush", Event.mode == "standard")
        .with_for_update()
    )
    if status != "active":
        return None
    row = s.get(EventLootRush, eid, populate_existing=True, with_for_update=True)
    return row if row and row.finalized_at is None else None


def record_solo(s, eid, player, did):
    if type(did) is not int or did <= 0:
        return
    row = _lock(s, eid)
    if not row or row.config["credit"] != "recorded_shares":
        return
    when = s.scalar(
        select(Drop.date_added).where(
            Drop.drop_id == did, Drop.player_id == player, Drop.source.is_(None)
        )
    )
    if when is None:
        return
    item = s.get(Decision, (eid, did), with_for_update=True, populate_existing=True)
    if item is None:
        item = Decision(event_id=eid, drop_id=did, received_at=when, revision=0, outcome="pending")
        s.add(item)
    if item.outcome != "split":
        item.evidence_player_id = player
    s.flush()


def _rules(event, row):
    if not row or row.config.get("version") != 1 or event.mode != "standard":
        raise ValueError("Configure a single-clan Loot Rush first.")
    start = effective_window_start(event.starts_at, event.activated_at)
    if not start or not event.ends_at:
        raise ValueError("Set both event dates.")
    cfg = row.config
    sources = cfg["sources"]
    return Rules(
        event.group_id,
        int(start.timestamp()),
        int(event.ends_at.timestamp()),
        cfg["ranking"],
        cfg["credit"],
        cfg["competitors"],
        None if sources == {"mode": "all"} else frozenset(sources.get("npc_ids", [])),
    )


def validate_activation(s, event):
    rules = _rules(event, s.get(EventLootRush, event.id))
    if rules.credit == "recorded_shares" and not group_has_split_tracking(s, event.group_id):
        raise ValueError("Enable clan split tracking before starting.")


def _roster(s, row, rules, now):
    # The pilot locks a competitor's first observed assignment. A late entrant
    # can join, but a later team edit cannot move historical GP to another team.
    saved = dict(row.roster or {})
    members = (
        select(
            EventTeamMember.player_id,
            EventTeamMember.joined_at,
            EventTeam.id,
            EventTeam.name,
            Player.player_name,
        )
        .select_from(EventTeamMember)
        .join(EventTeam, EventTeamMember.team_id == EventTeam.id)
        .join(Player, Player.player_id == EventTeamMember.player_id)
        .where(EventTeam.event_id == row.event_id, EventTeamMember.event_id == row.event_id)
    )
    present = set()
    for pid, joined, tid, team, name in s.execute(members):
        present.add(str(pid))
        saved.setdefault(str(pid), [int(joined.timestamp()), tid, team, name, None])
    # No departure timestamp is stored by EventTeamMember. Stop at the first
    # sweep that observes a departure and never move a player between teams.
    for pid in saved.keys() - present:
        if saved[pid][4] is None:
            saved[pid] = [*saved[pid][:4], int(now.timestamp())]
    row.roster = saved
    roster = {int(pid): Entrant(v[0], v[1], v[4]) for pid, v in saved.items()}
    names = {
        v[1] if rules.competitors == "team" else int(pid): v[2]
        if rules.competitors == "team"
        else v[3]
        for pid, v in saved.items()
    }
    return roster, names


def _batches(values):
    values = list(values)
    for i in range(0, len(values), 500):
        yield values[i : i + 500]


def _candidates(s, event, roster, rules, until):
    start = effective_window_start(event.starts_at, event.activated_at)
    window = (Drop.date_added >= start, Drop.date_added < until)
    found = set()
    for ids in _batches(roster):
        found.update(s.scalars(select(Drop.drop_id).where(*window, Drop.player_id.in_(ids))))
        if rules.credit == "recorded_shares":
            found.update(
                s.scalars(
                    select(Drop.drop_id)
                    .join(DropSplit, DropSplit.drop_id == Drop.drop_id)
                    .where(
                        *window, DropSplit.group_id == event.group_id, DropSplit.player_id.in_(ids)
                    )
                )
            )
    for ids in _batches(sorted(found)):
        shares = defaultdict(list)
        if rules.credit == "recorded_shares":
            for did, pid, gp in s.execute(
                select(DropSplit.drop_id, DropSplit.player_id, DropSplit.split_value).where(
                    DropSplit.group_id == event.group_id, DropSplit.drop_id.in_(ids)
                )
            ):
                shares[did].append((pid, gp))
        mods = dict(
            s.execute(
                select(DropGroupModeration.drop_id, DropGroupModeration.status).where(
                    DropGroupModeration.group_id == event.group_id,
                    DropGroupModeration.drop_id.in_(ids),
                )
            ).all()
        )
        for d in s.execute(
            select(
                Drop.drop_id,
                Drop.date_added,
                Drop.npc_id,
                Drop.player_id,
                Drop.value,
                Drop.quantity,
                Drop.hidden,
                Drop.source,
            ).where(Drop.drop_id.in_(ids), *window)
        ):
            yield d, sorted(shares[d.drop_id]), mods.get(d.drop_id)


def _resolve(event, rules, d, shares, mod, item, tracking):
    if (
        d.hidden
        or mod in ("excluded", "rejected")
        or (d.source and event.submission_policy == "api_only")
    ):
        return "excluded", "ineligible", None
    if item.review == "exclude":
        return "excluded", "staff", None
    if mod not in (None, "approved"):
        return "pending", "moderation", None
    if (
        event.requires_confirmation or (d.source and event.submission_policy != "all")
    ) and item.review not in ("approve", "solo"):
        return "pending", "confirmation", None
    if (
        d.value is None
        or d.value < 0
        or not d.quantity
        or d.quantity < 0
        or d.value * d.quantity > 2**63 - 1
    ):
        return "pending", "invalid value", None
    parts = ()
    if rules.credit == "recorded_shares":
        if not tracking and not item.review:
            return "pending", "split tracking disabled", None
        if shares:
            if len({gp for _, gp in shares}) != 1:
                return "pending", "unequal recorded shares", None
            parts = tuple(shares) + ((d.player_id, shares[0][1]),)
        elif item.evidence_player_id != d.player_id and item.review != "solo":
            return "pending", "missing split evidence", None
    entry = Entry(
        event.group_id,
        d.drop_id,
        int(d.date_added.timestamp()),
        d.npc_id,
        d.player_id,
        d.value * d.quantity,
        parts,
    )
    try:
        credits_for_drop(entry, rules.credit)
    except ValueError:
        return "pending", "invalid shares", None
    return ("split" if parts else "solo"), None, entry


def _write(s, item, old, outcome, reason, desired, fingerprint):
    prior = {pid: (c.team_id, c.gp) for pid, c in old.items()}
    if (item.outcome, item.reason, prior, item.fingerprint) == (
        outcome,
        reason,
        desired,
        fingerprint,
    ):
        return
    item.outcome, item.reason, item.fingerprint = outcome, reason, fingerprint
    item.revision += 1
    for pid, c in old.items():
        if pid not in desired:
            s.delete(c)
    for pid, (team, gp) in desired.items():
        c = old.get(pid)
        if c is None:
            c = Credit(event_id=item.event_id, drop_id=item.drop_id, player_id=pid)
            s.add(c)
        c.team_id, c.gp = team, gp


def refresh(s, event, now, *, final=False):
    row = _lock(s, event.id)
    if not row:
        raise ValueError("Loot Rush is not active.")
    rules = _rules(event, row)
    roster, names = _roster(s, row, rules, now)
    tracking = rules.credit == "full_value" or group_has_split_tracking(s, event.group_id)
    windows = (
        s.execute(
            select(EventWindow.starts_at, EventWindow.ends_at).where(
                EventWindow.event_id == event.id
            )
        ).all()
        if event.schedule_config
        else None
    )
    old = {
        i.drop_id: i
        for i in s.scalars(
            select(Decision)
            .where(Decision.event_id == event.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    }
    credits = defaultdict(dict)
    for c in s.scalars(
        select(Credit)
        .where(Credit.event_id == event.id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ):
        credits[c.drop_id][c.player_id] = c
    entries = []
    pending = 0
    until = min(event.ends_at, now)
    for d, shares, mod in _candidates(s, event, roster, rules, until):
        if rules.npc_ids is not None and d.npc_id not in rules.npc_ids:
            continue
        if windows is not None and not any(a <= d.date_added < b for a, b in windows):
            continue
        ts = int(d.date_added.timestamp())
        if not any(
            p in roster and roster[p].eligible(ts) for p in [d.player_id] + [p for p, _ in shares]
        ):
            continue
        did = d.drop_id
        item = old.pop(did, None)
        if not item:
            item = Decision(event_id=event.id, drop_id=did, received_at=d.date_added, revision=0)
            s.add(item)
        if shares:
            item.evidence_player_id = None
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    list(d),
                    shares,
                    mod,
                    tracking,
                    event.requires_confirmation,
                    event.submission_policy,
                    item.evidence_player_id,
                ],
                default=str,
            ).encode()
        ).hexdigest()
        if item.fingerprint != fingerprint:
            item.review = None
        item.received_at = d.date_added
        outcome, reason, entry = _resolve(event, rules, d, shares, mod, item, tracking)
        pending += int(outcome == "pending")
        desired = {}
        if entry:
            entries.append(entry)
            desired = {
                p: (roster[p].team_id if rules.competitors == "team" else None, gp)
                for p, gp in credits_for_drop(entry, rules.credit).items()
                if p in roster and roster[p].eligible(ts)
            }
        _write(s, item, credits[did], outcome, reason, desired, fingerprint)
    for did, item in old.items():
        item.review = None
        _write(s, item, credits[did], "excluded", "removed or outside eligibility", {}, None)
    # The ledger has a composite FK without an ORM relationship.
    s.flush([i for i in s.new if isinstance(i, Decision)])
    s.flush()
    if final and pending:
        raise ValueError(f"Resolve {pending} pending drop(s) before ending.")
    result = score(rules, roster, entries)
    previous = row.live_standings or {}
    payload = {
        "event_id": event.id,
        "rules": row.config,
        "starts_at": rules.start,
        "ends_at": int(until.timestamp()) if final else rules.end,
        "status": "final" if final else "provisional",
        "pending_count": pending,
        "standings": [
            {**asdict(r), "gp": str(r.gp), "name": names[r.competitor_id]} for r in result.standings
        ],
    }
    payload["revision"] = previous.get("revision", 0)
    if payload != previous:
        payload["revision"] += 1
        row.live_standings = payload
    if final:
        row.final_standings = payload
        row.finalized_at = now
    s.flush()
    return payload


def standings(s, event):
    if event.kind != "loot_rush" or event.status not in ("active", "past"):
        return None
    row = s.get(EventLootRush, event.id)
    if row:
        return row.final_standings if event.status == "past" else row.live_standings


def placements(s, event, limit):
    data = standings(s, event)
    if not data:
        return []
    team = data["rules"]["competitors"] == "team"
    return [
        {
            "team_id": r["competitor_id"] if team else None,
            "name": r["name"],
            "rank": r["rank"],
            "score": int(r["gp"]),
            "score_text": f"{int(r['gp']):,} GP",
        }
        for r in data["standings"]
        if r["rank"]
    ][:limit]


def review_queue(s, event, actor):
    if not s.scalar(select(User.is_superadmin).where(User.user_id == actor)):
        raise PermissionError
    if event.kind != "loot_rush" or event.status != "active":
        raise ValueError("Loot Rush is not active.")
    rows = s.execute(
        select(Decision.drop_id, Decision.revision, Decision.reason)
        .where(
            Decision.event_id == event.id,
            Decision.outcome == "pending",
            Decision.fingerprint.is_not(None),
        )
        .order_by(Decision.drop_id)
        .limit(100)
    )
    return [dict(row._mapping) for row in rows]


def review(s, event, actor, body, now):
    if not s.scalar(select(User.is_superadmin).where(User.user_id == actor)):
        raise PermissionError
    if (
        not isinstance(body, dict)
        or set(body) != {"drop_id", "revision", "decision"}
        or any(type(body[k]) is not int for k in ("drop_id", "revision"))
        or body["decision"] not in ("solo", "exclude", "approve", "reset")
    ):
        raise ValueError("Expected drop_id, revision and decision.")
    refresh(s, event, now)
    item = s.get(Decision, (event.id, body["drop_id"]))
    if not item or item.revision != body["revision"] or not item.fingerprint:
        raise ValueError("Drop unavailable or changed. Reload before reviewing.")
    before = item.review
    item.review = None if body["decision"] == "reset" else body["decision"]
    item.revision += 1
    s.add(
        AuditLog(
            actor_user_id=actor,
            group_id=event.group_id,
            event_id=event.id,
            action="loot_rush.review",
            target=f"drop.{item.drop_id}",
            before=json.dumps({"review": before, "revision": body["revision"]}),
            after=json.dumps(body),
        )
    )
    s.flush()
    return refresh(s, event, now)
