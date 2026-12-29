"""Wrapped: what a player, or a clan, did in events this year.

Two readers of the same tables:

* :func:`player_events`: the events one player actually took part in (a
  credited task or tracked effort; sitting on a roster is not enough), each
  with their team's finish, their Efficient Hours towards Event (EHE), the
  drops of theirs that moved the event forward, and their own place in
  individual races. Fewer than :data:`MIN_PLAYER_EVENTS` means no events slide
  at all: one event is not a story.
* :func:`group_events`: every event a clan ran or entered, told in more
  detail: who took part, the drops that counted and who got them, the hours
  put in, the finish, and the people who carried it.

EHE is only shown where the event shows it publicly
(``web_events.effort_visibility``): a Wrapped is made to be shared, and a
manager who kept effort private did so on purpose. Everything here reads
bounded rows (one player, or one clan's events), never a whole table.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Iterable, Optional

from sqlalchemy import bindparam, text

CREDITED = ("auto", "confirmed", "manual")
COMPETITION_KINDS = ("sotw", "botw")
MIN_PLAYER_EVENTS = 2
PLAYER_EVENTS_SHOWN = 3
GROUP_EVENTS_KEPT = 6
TOP_DROPS = 3

KIND_LABELS = {
    "standard": "Event",
    "bingo": "Bingo",
    "board_game": "Board game",
    "loot_sweep": "Loot sweep",
    "sotw": "Skill of the Week",
    "botw": "Boss of the Week",
    "conquest": "Conquest",
    "loot_rush": "Loot Rush",
    "luck_ladder": "Luck Ladder",
}


def kind_label(kind: Optional[str]) -> str:
    return KIND_LABELS.get(kind or "", "Event")


def _rows(session, sql: str, params: dict, expanding: Iterable[str] = ()) -> list:
    stmt = text(sql)
    if expanding:
        stmt = stmt.bindparams(*(bindparam(k, expanding=True) for k in expanding))
    try:
        return session.execute(stmt, params).fetchall()
    except Exception:
        session.rollback()
        return []


def _ehe(session, event_id: int, player_ids) -> dict[int, float]:
    """{player_id: EHE hours}, priced the way the event pages price it."""
    pids = [int(p) for p in player_ids if p is not None]
    if not pids:
        return {}
    try:
        from services.event_point_awards import _ehe_hours

        hours, _known = _ehe_hours(session, event_id, pids)
        return {int(k): float(v) for k, v in hours.items() if v}
    except Exception:
        session.rollback()
        return {}


def places(scores: dict) -> dict:
    """Competition ranking (1, 2, 2, 4) over {key: score}, best first."""
    ordered = sorted(scores.items(), key=lambda kv: -kv[1])
    out, last, place = {}, None, 0
    for i, (key, score) in enumerate(ordered, 1):
        if score != last:
            place, last = i, score
        out[key] = place
    return out


def _drop_details(session, drop_ids: Iterable[int]) -> dict[int, dict]:
    ids = sorted({int(d) for d in drop_ids if d})
    if not ids:
        return {}
    out = {}
    for did, item_id, name, value, qty, pid in _rows(
            session,
            "SELECT d.drop_id, d.item_id, i.item_name, d.value, d.quantity, d.player_id "
            "FROM drops d LEFT JOIN items i ON i.item_id = d.item_id "
            "WHERE d.drop_id IN :ids", {"ids": ids}, ("ids",)):
        out[int(did)] = {"item_id": int(item_id) if item_id else None, "name": name,
                         "value": int(value or 0) * max(1, int(qty or 1)),
                         "player_id": int(pid) if pid is not None else None}
    return out


def summarize_drops(rows: list[dict], names: Optional[dict] = None, top: int = TOP_DROPS) -> dict:
    """{count, value, top: [{item_id, name, value, player}]} from drop rows."""
    if not rows:
        return {"count": 0, "value": 0, "top": []}
    # One line per item (the best copy names who got it), so three Magic
    # fangs read as "Magic fang x3", not three lines.
    by_item: dict = {}
    for r in sorted(rows, key=lambda r: -r["value"]):
        key = r["item_id"] or r["name"]
        if key in by_item:
            by_item[key]["count"] += 1
            continue
        by_item[key] = {"item_id": r["item_id"], "name": r["name"], "value": r["value"],
                        "count": 1, "player_id": r["player_id"]}
    best = list(by_item.values())[:top]
    for b in best:
        pid = b.pop("player_id")
        if names is not None:
            b["player"] = names.get(pid)
    return {"count": len(rows), "value": sum(r["value"] for r in rows), "top": best}


# Clans try the tools out before a real event; those runs are not their year.
_TEST_NAME = re.compile(r"\btest(s|ing|er)?\b", re.IGNORECASE)


def is_test_event(name: Optional[str]) -> bool:
    return bool(name and _TEST_NAME.search(name))


def _event_rows(session, where: str, params: dict) -> list:
    """Active and finished public events starting in the window. Private
    events stay out: a Wrapped is made to be shared."""
    rows = _rows(session,
        "SELECT e.id, e.name, e.kind, e.status, e.effort_visibility, e.starts_at, e.ends_at, "
        "  e.group_id, g.group_name "
        "FROM web_events e LEFT JOIN `groups` g ON g.group_id = e.group_id "
        f"WHERE e.status IN ('active', 'past') AND e.visibility <> 'private' AND {where} "
        "  AND COALESCE(e.starts_at, e.created_at) >= :s "
        "  AND COALESCE(e.starts_at, e.created_at) < :e", params)
    return [r for r in rows if not is_test_event(r[1])]


def _teams(session, event_ids) -> dict[int, list]:
    """{event_id: [(team_id, name, score, group_id), ...]}"""
    out: dict = defaultdict(list)
    if not event_ids:
        return out
    for eid, tid, name, score, gid in _rows(
            session,
            "SELECT event_id, id, name, score, group_id FROM web_event_teams "
            "WHERE event_id IN :ev", {"ev": list(event_ids)}, ("ev",)):
        out[int(eid)].append((int(tid), name, float(score or 0), gid))
    return out


def _date(d) -> Optional[str]:
    return d.date().isoformat() if d is not None and hasattr(d, "date") else None


# --------------------------------------------------------------------------- #
# One player
# --------------------------------------------------------------------------- #

def player_events(session, player_id: int, start: str, end: str) -> Optional[dict]:
    """The events this player took part in, or None below the minimum."""
    p = {"p": player_id, "s": start, "e": end}
    roster = {int(eid): int(tid) for eid, tid in _rows(session,
        "SELECT m.event_id, m.team_id FROM web_event_team_members m "
        "JOIN web_events e ON e.id = m.event_id "
        "WHERE m.player_id = :p AND e.status IN ('active', 'past') "
        "  AND COALESCE(e.starts_at, e.created_at) >= :s "
        "  AND COALESCE(e.starts_at, e.created_at) < :e", p)}
    if not roster:
        return None
    events = {int(r[0]): r for r in _rows(session,
        "SELECT e.id, e.name, e.kind, e.status, e.effort_visibility, e.starts_at, "
        "  e.ends_at, e.group_id, g.group_name "
        "FROM web_events e LEFT JOIN `groups` g ON g.group_id = e.group_id "
        "WHERE e.id IN :ev", {"ev": list(roster)}, ("ev",))}
    comps = defaultdict(list)
    for eid, stype, sid, qty in _rows(session,
            "SELECT event_id, source_type, source_id, quantity FROM web_event_completions "
            "WHERE player_id = :p AND event_id IN :ev AND status IN :st",
            {"p": player_id, "ev": list(roster), "st": list(CREDITED)}, ("ev", "st")):
        comps[int(eid)].append((stype, sid, int(qty or 1)))
    drops = _drop_details(session, (sid for rows in comps.values()
                                    for stype, sid, _q in rows if stype == "drop"))
    teams = _teams(session, roster)

    out = []
    for eid, tid in roster.items():
        ev = events.get(eid)
        if ev is None:
            continue
        _id, name, kind, status, effort_vis, starts, ends, _gid, host = ev
        ehe = _ehe(session, eid, [player_id]).get(player_id, 0.0)
        mine = comps.get(eid, [])
        if not mine and ehe <= 0:
            continue  # on the roster, never played
        entry = {
            "id": eid, "name": name, "kind": kind, "kind_label": kind_label(kind),
            "host": host, "start": _date(starts), "end": _date(ends),
            "finished": status == "past",
            "tasks": len(mine),
            "drops": summarize_drops([drops[int(sid)] for stype, sid, _q in mine
                                      if stype == "drop" and sid and int(sid) in drops]),
        }
        if effort_vis == "public" and ehe > 0:
            entry["ehe_hours"] = round(ehe, 1)
        ts = teams.get(eid, [])
        if len(ts) > 1:
            place = places({t[0]: t[2] for t in ts}).get(tid)
            team = next((t for t in ts if t[0] == tid), None)
            entry["team"] = {"name": team[1] if team else None, "place": place, "of": len(ts)}
        if kind in COMPETITION_KINDS:
            gains = {int(pid): float(q) for pid, q in _rows(session,
                "SELECT player_id, SUM(quantity) FROM web_event_completions "
                "WHERE event_id = :e AND status IN :st AND player_id IS NOT NULL "
                "GROUP BY player_id", {"e": eid, "st": list(CREDITED)}, ("st",)) if q}
            if player_id in gains:
                entry["individual"] = {"place": places(gains)[player_id], "of": len(gains)}
        entry["weight"] = round(entry["tasks"] * 2 + entry["drops"]["count"] + ehe, 2)
        out.append(entry)

    if len(out) < MIN_PLAYER_EVENTS:
        return None
    out.sort(key=lambda e: -e["weight"])
    shown = out[:PLAYER_EVENTS_SHOWN]
    for e in shown:
        e.pop("weight", None)
    return {
        "count": len(out),
        "tasks": sum(e["tasks"] for e in out),
        "ehe_hours": round(sum(e.get("ehe_hours", 0) for e in out), 1),
        "list": shown,
    }


# --------------------------------------------------------------------------- #
# One clan
# --------------------------------------------------------------------------- #

def group_events(session, group_id: int, start: str, end: str,
                 names_for=None) -> list[dict]:
    """Every event the clan ran or entered this year, most-played first."""
    p = {"g": group_id, "s": start, "e": end}
    evs = _event_rows(session,
        "(e.group_id = :g "
        " OR EXISTS (SELECT 1 FROM web_event_groups eg WHERE eg.event_id = e.id "
        "            AND eg.group_id = :g AND eg.status = 'accepted') "
        " OR EXISTS (SELECT 1 FROM web_event_teams t WHERE t.event_id = e.id "
        "            AND t.group_id = :g))", p)
    if not evs:
        return []
    ids = [int(r[0]) for r in evs]
    teams = _teams(session, ids)
    members = defaultdict(dict)   # event -> {player: team}
    for eid, tid, pid in _rows(session,
            "SELECT event_id, team_id, player_id FROM web_event_team_members "
            "WHERE event_id IN :ev AND player_id IS NOT NULL", {"ev": ids}, ("ev",)):
        members[int(eid)][int(pid)] = int(tid)
    comps = defaultdict(list)     # event -> [(player, team, type, source)]
    for eid, pid, tid, stype, sid, qty in _rows(session,
            "SELECT event_id, player_id, team_id, source_type, source_id, quantity "
            "FROM web_event_completions WHERE event_id IN :ev AND status IN :st",
            {"ev": ids, "st": list(CREDITED)}, ("ev", "st")):
        comps[int(eid)].append((int(pid) if pid is not None else None,
                                int(tid) if tid is not None else None, stype, sid, int(qty or 1)))

    out = []
    for ev in evs:
        eid, name, kind, status, effort_vis, starts, ends, host_gid, host = ev
        eid = int(eid)
        ts = teams.get(eid, [])
        clan_teams = {t[0] for t in ts if t[3] is not None and int(t[3]) == group_id}
        multi = len({t[3] for t in ts if t[3] is not None}) > 1
        ours = clan_teams if (multi and clan_teams) else {t[0] for t in ts}
        roster = {pid for pid, tid in members[eid].items() if tid in ours}
        rows = [c for c in comps[eid] if c[1] in ours or (c[0] in roster)]
        ehe = _ehe(session, eid, roster)
        took_part = {c[0] for c in rows if c[0] is not None} | {p for p, h in ehe.items() if h > 0}
        if not took_part:
            continue
        if names_for is None:
            from services.recap import _player_names
            names = _player_names(session, sorted(took_part))
        else:
            names = names_for(took_part)
        drop_rows = _drop_details(session, (c[3] for c in rows if c[2] == "drop"))
        credited_drops = [drop_rows[int(c[3])] for c in rows
                          if c[2] == "drop" and c[3] and int(c[3]) in drop_rows]
        tasks_by = Counter(c[0] for c in rows if c[0] is not None)
        entry = {
            "id": eid, "name": name, "kind": kind, "kind_label": kind_label(kind),
            "host": host, "hosted": host_gid is not None and int(host_gid) == group_id,
            "start": _date(starts), "end": _date(ends), "finished": status == "past",
            "multi_clan": multi, "teams": len(ts), "participants": len(took_part),
            "tasks": len(rows),
            "drops": summarize_drops(credited_drops, names),
        }
        if tasks_by:
            pid, n = tasks_by.most_common(1)[0]
            entry["mvp"] = {"name": names.get(pid), "tasks": n}
        if effort_vis == "public" and ehe:
            top_pid = max(ehe, key=ehe.get)
            entry["ehe"] = {"total": round(sum(ehe.values()), 1),
                            "top": {"name": names.get(top_pid), "hours": round(ehe[top_pid], 1)}}
        if len(ts) > 1:
            placed = places({t[0]: t[2] for t in ts})
            if multi and clan_teams:
                best = min(clan_teams, key=lambda t: placed.get(t, 99))
                team = next(t for t in ts if t[0] == best)
                entry["finish"] = {"place": placed.get(best), "of": len(ts), "team": team[1]}
            else:
                winner = min(ts, key=lambda t: placed.get(t[0], 99))
                entry["winner"] = {"team": winner[1]}
        if kind in COMPETITION_KINDS:
            gains = defaultdict(float)
            for pid, _tid, _st, _sid, qty in rows:
                if pid is not None:
                    gains[pid] += qty
            podium = sorted(gains.items(), key=lambda kv: -kv[1])[:3]
            entry["podium"] = [names.get(pid) for pid, _g in podium]
        entry["weight"] = len(took_part) * 3 + len(rows) + sum(ehe.values()) / 10
        out.append(entry)

    out.sort(key=lambda e: -e["weight"])
    for e in out:
        e.pop("weight", None)
    return out[:GROUP_EVENTS_KEPT]
