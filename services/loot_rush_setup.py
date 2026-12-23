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


def save_draft(session, *, actor_id: int, group_id: int, event_id: int, config: dict, replace_tracking=False) -> Rules:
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
    elif not replace_tracking and "_tracking" in row.config:
        raise ValueError("Manage this rotation in the Loot Rush tab.")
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


def tracking_config(config):
    """Only the latest editable plan goes to the admin editor."""
    if not config:
        return None
    state = config.get("_tracking", {})
    return {
        "revision": state.get("revision", 0),
        "reveal": state.get("reveal", "slot"),
        "slots": state.get("slots", []),
    }


def _canonical(session, sources):
    ids = _sources(session, sources)
    return (
        {"mode": "all"} if ids is None else {"mode": "selected", "npc_ids": sorted(ids)}
    )


def save_tracking(session, event, actor, body, now):
    """Caller holds the event lock. A live edit can only replace loot sources."""
    import json

    from db.models import AuditLog

    if event.kind != "loot_rush" or event.mode != "standard" or not event.group_id:
        raise ValueError("Expected a single-clan Loot Rush.")
    if not isinstance(body, dict) or set(body) != {
        "revision",
        "scope",
        "rules",
        "slots",
        "reveal",
    }:
        raise ValueError("Invalid tracking request.")
    row = session.get(
        EventLootRush, event.id, with_for_update=True, populate_existing=True
    )
    old = row.config if row else {}
    previous = old.get("_tracking", {})
    revision = previous.get("revision", 0)
    if type(body["revision"]) is not int or body["revision"] != revision:
        raise ValueError("Tracking changed. Reload the event before saving.")
    scope = body["scope"]
    rules = body["rules"]
    if not isinstance(rules, dict) or "sources" not in rules:
        raise ValueError("Missing rules.")
    if event.status == "draft" and scope == "draft":
        save_draft(
            session,
            actor_id=actor,
            group_id=event.group_id,
            event_id=event.id,
            config=rules,
            replace_tracking=True,
        )
        row = session.get(EventLootRush, event.id)
    elif (
        event.status == "active"
        and event.allow_live_edits
        and scope in ("future", "all")
        and event.ends_at
        and now < event.ends_at
        and not event.ended_at
        and row
        and not row.finalized_at
        and row.final_standings is None
    ):
        fixed = {k: v for k, v in old.items() if k not in ("_tracking", "sources")}
        if {k: v for k, v in rules.items() if k != "sources"} != fixed:
            raise ValueError("Only loot sources can change during an event.")
    else:
        raise ValueError("Event is locked or its status changed. Reload before saving.")

    raw = body["slots"]
    if not isinstance(raw, list) or body["reveal"] not in ("slot", "event"):
        raise ValueError("Invalid rotation.")
    slots = []
    for slot in raw:
        if (
            not isinstance(slot, dict)
            or set(slot) != {"start", "end", "sources"}
            or type(slot["start"]) is not int
            or type(slot["end"]) is not int
            or not event.starts_at
            or not event.ends_at
            or not int(event.starts_at.timestamp())
            <= slot["start"]
            < slot["end"]
            <= int(event.ends_at.timestamp())
            or (slots and slot["start"] < slots[-1]["end"])
        ):
            raise ValueError(
                "Use ordered, non-overlapping slots inside the event dates."
            )
        sources = _canonical(session, slot["sources"])
        if sources["mode"] != "selected":
            raise ValueError("Select bosses for each slot.")
        slots.append({**slot, "sources": sources})

    history = []
    timestamp = int(now.timestamp())
    if scope == "future":
        history = list(previous.get("history", []))
        if history and history[-1]["until"] >= timestamp:
            raise ValueError("Please retry after the previous edit takes effect.")
        history.append(
            {
                "until": timestamp,
                "slots": previous.get("slots", []),
                "sources": previous.get("sources", old["sources"]),
            }
        )
    current = (
        {
            "mode": "selected",
            "npc_ids": sorted(
                {i for slot in slots for i in slot["sources"]["npc_ids"]}
            ),
        }
        if slots
        else _canonical(session, rules["sources"])
    )
    state = {
        "revision": revision + 1,
        "slots": slots,
        "sources": current,
        "history": history,
        "reveal": body["reveal"],
        "original": previous.get("original", old.get("sources", current)),
    }
    # Intake and reconciliation need the union, including late historical drops.
    pools = [current] + [item["sources"] for item in history]
    union = (
        {"mode": "all"}
        if any(p["mode"] == "all" for p in pools)
        else {
            "mode": "selected",
            "npc_ids": sorted({i for p in pools for i in p["npc_ids"]}),
        }
    )
    row.config = {**row.config, "sources": union, "_tracking": state}
    row.updated_by = actor
    row.reconciled_at = None
    session.add(
        AuditLog(
            actor_user_id=actor,
            group_id=event.group_id,
            event_id=event.id,
            action="loot_rush.tracking",
            target=f"event.{event.id}",
            before=json.dumps(
                {
                    "revision": revision,
                    "sources": previous.get("sources", old.get("sources")),
                    "slots": previous.get("slots", []),
                }
            ),
            after=json.dumps(
                {
                    "scope": scope,
                    "at": timestamp,
                    "sources": current,
                    **tracking_config(row.config),
                }
            ),
        )
    )
    session.flush()
    return row.config
