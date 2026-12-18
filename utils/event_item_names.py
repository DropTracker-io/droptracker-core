"""Event-side names for items whose in-game name is shared by a different item.

Event tasks match drops by item NAME, and a few unrelated items carry exactly
the same in-game name. The Moon key's two halves are called "Tooth half of
key" and "Loop half of key", the same as the crystal key's halves, so a task
could not ask for one without counting the other (a clan leader's report,
2026-12-18). The wiki tells them apart with a "(moon key)" suffix, and so do
events: the engine renames these ids as an envelope comes in, and the task
builder offers the names as their own items.

Only items that are genuinely different things belong here. Variants of one
item that share a name (clue scroll steps, graceful recolours, noted copies)
are meant to match together and must not be listed.
"""
from __future__ import annotations

from typing import Iterable, List, Optional, Tuple

#: item id -> the name events use for it.
EVENT_ITEM_NAMES = {
    30105: "Tooth half of key (moon key)",
    30107: "Loop half of key (moon key)",
}

_IDS_BY_NAME = {}
for _iid, _name in EVENT_ITEM_NAMES.items():
    _IDS_BY_NAME.setdefault(" ".join(_name.lower().split()), []).append(_iid)


def _key(name) -> str:
    return " ".join(str(name or "").lower().split())


def event_item_name(item_id, item_name: Optional[str]) -> Optional[str]:
    """The name events use for a dropped item: its own name, unless the id
    is one of the shared-name items above."""
    try:
        return EVENT_ITEM_NAMES.get(int(item_id), item_name)
    except (TypeError, ValueError):
        return item_name


def canonical_event_name(name: Optional[str]) -> Optional[str]:
    """The listed event name ``name`` spells (any case/spacing), else None."""
    ids = _IDS_BY_NAME.get(_key(name))
    return EVENT_ITEM_NAMES[ids[0]] if ids else None


def ids_for_event_name(name: Optional[str]) -> List[int]:
    """Item ids behind a listed event name; empty for any other name."""
    return list(_IDS_BY_NAME.get(_key(name), ()))


def rename_envelope_item(envelope: dict) -> None:
    """Give a drop envelope's item its event name, in place. Idempotent."""
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(data, dict) or data.get("item_id") is None:
        return
    renamed = event_item_name(data.get("item_id"), data.get("item_name"))
    if renamed != data.get("item_name"):
        data["item_name"] = renamed


def split_search_candidates(candidates: Iterable[Tuple[str, int, list]],
                            query: str,
                            catalog_names: Optional[dict] = None) -> list:
    """Item-search candidates ``[(name, min_id, ids)]`` with the listed ids
    moved out of their shared name into entries of their own.

    A shared name keeps only its other ids, and disappears if none are left.
    A listed item is offered when its event name or its catalog name matches
    ``query``, so both "moon key" and "tooth half" find it. ``catalog_names``
    (``{item_id: catalog name}``) lets an id whose catalog row the search did
    not return still be offered by its event name.
    """
    q = _key(query)
    out, offered = [], set()
    for name, min_id, ids in candidates:
        listed = [i for i in ids if i in EVENT_ITEM_NAMES]
        rest = [i for i in ids if i not in EVENT_ITEM_NAMES]
        if rest:
            out.append((name, min(rest), rest))
        for iid in listed:
            out.append((EVENT_ITEM_NAMES[iid], iid, [iid]))
            offered.add(iid)
    for iid, event_name in EVENT_ITEM_NAMES.items():
        if iid in offered or not q:
            continue
        if q in _key(event_name) or q in _key((catalog_names or {}).get(iid)):
            out.append((event_name, iid, [iid]))
    return out


def icon_ids(names: Iterable) -> dict:
    """``{normalized name: item id}`` for the listed event names in ``names``,
    so icon lookups that resolve by catalog name also cover these."""
    out = {}
    for name in names or ():
        ids = _IDS_BY_NAME.get(_key(name))
        if ids:
            out[_key(name)] = ids[0]
    return out
