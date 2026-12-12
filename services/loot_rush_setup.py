"""Draft configuration for Loot Rush events.

The caller authenticates and authorizes the actor (event admin of the draft's
group) and owns the transaction. As in other event services, run this
synchronous SQLAlchemy work on the DB worker.
"""

from __future__ import annotations

from sqlalchemy import select

from db.models import Event, EventLootRush, NpcList
from services.loot_rush import Rules
from services.split_credits import group_has_split_tracking


def _sources(session, sources):
    """Resolve all current IDs for each selected canonical name, then freeze them."""
    if sources == {"mode": "all"}:
        return None
    if (
        not isinstance(sources, dict)
        or set(sources) != {"mode", "npc_ids"}
        or sources["mode"] != "selected"
    ):
        raise ValueError("expected all sources or selected NPC IDs")
    ids = sources["npc_ids"]
    if (
        not isinstance(ids, list)
        or not ids
        or any(type(i) is not int or not 0 < i <= 2**31 - 1 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("select distinct positive NPC IDs")

    names = set()
    # Bound IN lists even for multi-boss events.
    for start in range(0, len(ids), 500):
        batch = ids[start : start + 500]
        found = session.scalars(select(NpcList.npc_name).where(NpcList.npc_id.in_(batch))).all()
        if len(found) != len(batch) or not all(name.strip() for name in found):
            raise ValueError("unknown NPC")
        names.update(found)
    variants = set()
    names = sorted(names)
    for start in range(0, len(names), 500):
        variants.update(
            session.scalars(
                select(NpcList.npc_id).where(NpcList.npc_name.in_(names[start : start + 500]))
            )
        )
    if not variants.issuperset(ids):
        raise ValueError("NPC list changed during setup")
    return frozenset(variants)


def save_draft(session, *, actor_id: int, group_id: int, event_id: int, config: dict) -> Rules:
    """Validate and upsert one versioned configuration, without committing."""
    # User IDs run through 0 and below (user 0 is a real account), so the
    # actor only has to be an integer. Authorization is the caller's.
    if type(actor_id) is not int:
        raise ValueError("invalid actor")
    if any(type(i) is not int or i <= 0 for i in (group_id, event_id)):
        raise ValueError("invalid group or event")

    # Lock the parent even on first insert. Read live state instead of a cached ORM object.
    event = session.execute(
        select(
            Event.kind,
            Event.mode,
            Event.status,
            Event.activated_at,
            Event.ended_at,
            Event.starts_at,
            Event.ends_at,
        )
        .where(Event.id == event_id, Event.group_id == group_id)
        .with_for_update()
    ).one_or_none()
    if event is None:
        raise PermissionError("event unavailable for this group")
    if (
        event.kind != "loot_rush"
        or event.mode != "standard"
        or event.status != "draft"
        or event.activated_at is not None
        or event.ended_at is not None
    ):
        raise ValueError("expected an unstarted single-clan Loot Rush draft")

    required = {"version", "ranking", "credit", "sources"}
    if (
        not isinstance(config, dict)
        or not required <= config.keys()
        or config.keys() - required - {"competitors"}
        or type(config["version"]) is not int
        or config["version"] != 1
    ):
        raise ValueError("invalid version 1 Loot Rush configuration")
    # Invert web_api.routes.events._dt, which uses datetime.fromtimestamp.
    start = int(event.starts_at.timestamp()) if event.starts_at else 0
    end = int(event.ends_at.timestamp()) if event.ends_at else start + 1
    rules = Rules(
        group_id=group_id,
        # Dates may still be unset on a draft; activation requires them.
        start=start,
        end=end,
        ranking=config["ranking"],
        credit=config["credit"],
        competitors=config.get("competitors", "individual"),
        npc_ids=_sources(session, config["sources"]),
    )
    if rules.credit == "recorded_shares" and not group_has_split_tracking(session, group_id):
        raise ValueError("recorded shares require clan split tracking")

    row = session.get(EventLootRush, event_id, populate_existing=True, with_for_update=True)
    if row is None:
        row = EventLootRush(event_id=event_id)
        session.add(row)
    elif row.finalized_at is not None or row.final_standings is not None:
        raise ValueError("final standings already exist")
    row.config = {
        "version": 1,
        "ranking": rules.ranking,
        "credit": rules.credit,
        "competitors": rules.competitors,
        "sources": {"mode": "all"}
        if rules.npc_ids is None
        else {"mode": "selected", "npc_ids": sorted(rules.npc_ids)},
    }
    row.updated_by = actor_id
    session.flush()
    return rules
