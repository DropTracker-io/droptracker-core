"""Record a new collection log slot as a drop for items that never arrive as one.

Some items reach the collection log without any loot event the plugin could
submit, so the drop leaderboards, loot totals and event item tasks never see
them. The amulet of eternal glory is the case this began with: a 1/25,000 roll
when charging glories at the Fountain of Rune, announced only by a game
message. Bug #299 added the skilling finds below, which a clan had to track by
hand through a whole bingo.

When clog_processor records a NEW slot for one of these items, we submit a
matching drop through drop_processor, priced server-side (the payload carries
value 0, so get_true_item_value uses the GE price). The drop guid is derived
from the clog guid, so a replayed clog cannot record a second drop.

Only a new slot triggers this, so a player's second copy (the game shows no
new-slot message for it) is still not recorded. That needs the plugin.

What belongs here: a random find from one activity that fires no loot event.
What does not:
- anything a shop also sells (fox whistle, pearl rods, void, graceful): the
  slot fills on purchase too, and a purchase is not a drop;
- guaranteed or milestone rewards (capes, Barracuda Trial rewards, schematics);
- anything the plugin already submits, even sometimes (Barronite guard from
  golems, Pharaoh's sceptre from Pyramid Plunder, trawling trophy fish): the
  player would get two drops.

The exception is a find the plugin sends itself in newer versions (after 6.1.59:
the big fish and the golden tench, every copy of them). It then names our
source on the collection log slot, because it looks the item up in the drop it
just sent, and that slot is not mirrored. Older versions, and players with
loot tracking off, send "unknown" there and still are.
"""

import uuid

# drop source -> collection log item ids, as clog_processor resolves them.
# Each source needs an npc_list row (scripts/seed_activity_sources.py).
_SOURCE_ITEMS = {
    "Fountain of Rune": (
        19707,  # Amulet of eternal glory
    ),
    # Barronite deposits at the crusher (hammer, head, relics) and the
    # Camdozaal fishing spots (handle). The hammer is found broken (25633) and
    # the log slot is the repaired one.
    "Camdozaal": (
        25644,  # Imcando hammer
        25635,  # Barronite head
        25637,  # Barronite handle
        25686,  # Ancient globe
        25688,  # Ancient ledger
        25690,  # Ancient astroscope
        25692,  # Ancient treatise
        25694,  # Ancient carcanet
    ),
    "Aerial Fishing": (
        22840,  # Golden tench
    ),
    "Fishing": (
        7989,  # Big bass
        7991,  # Big swordfish
        7993,  # Big shark
    ),
    # Cutting raw swordtip or jumbo squid.
    "Squid cutting": (
        31572,  # Squid beak
    ),
    # Coffin loot. RuneLite stopped firing the coffin loot event in 2025-05,
    # so none of it arrives as a drop. The shop items are deliberately absent.
    "Hallowed Sepulchre": (
        24735,  # Ring of endurance (uncharged)
        24740,  # Strange old lockpick (full)
        24763,  # Mysterious page (one slot per floor, one id)
    ),
}

# item_id -> drop source.
CLOG_DROP_SOURCES = {
    item_id: source for source, item_ids in _SOURCE_ITEMS.items() for item_id in item_ids
}


def is_mirrored_pair(item_id, source) -> bool:
    """Is this (item, source) one this module records? drop_processor skips
    the >1M wiki check for it: no monster drop table can confirm an activity,
    so a tradeable find (ring of endurance) would always be rejected."""
    try:
        expected = CLOG_DROP_SOURCES.get(int(item_id))
    except (TypeError, ValueError):
        return False
    return expected is not None and str(source or "").strip().lower() == expected.lower()


# Clog-only payload keys that drop_processor would misread or that point at
# the clog's own attachment.
_CLOG_ONLY_KEYS = ("item", "kc", "attachment_url", "attachment_type", "downloaded", "image_url")


def mirror_drop_guid(clog_guid: str) -> str:
    """Stable drop guid for a clog guid."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"droptracker:clog-drop:{clog_guid}"))


def build_mirror_drop(clog_data: dict, item_id: int, item_name: str, image_url: str | None):
    """drop_processor payload for a new clog slot, or None when this item
    isn't mirrored (or the clog has no guid to derive a replay-safe one)."""
    source = CLOG_DROP_SOURCES.get(item_id)
    clog_guid = clog_data.get("guid")
    if source is None or not clog_guid:
        return None
    if (clog_data.get("intake_source") != "manual"
            and is_mirrored_pair(item_id, clog_data.get("source"))):
        return None  # the plugin sent this drop itself
    # Start from the clog payload so auth, account type, plugin version,
    # intake source and the accept-time stamp carry over unchanged.
    drop_data = {k: v for k, v in clog_data.items() if k not in _CLOG_ONLY_KEYS}
    drop_data.update({
        "type": "drop",
        "source": source,
        "item_id": item_id,
        "item_name": item_name,
        "quantity": 1,
        "value": 0,
        "guid": mirror_drop_guid(clog_guid),
    })
    if image_url:
        # The clog screenshot is already stored; reuse it rather than
        # downloading the attachment a second time.
        drop_data["downloaded"] = True
        drop_data["image_url"] = image_url
    return drop_data


async def mirror_clog_as_drop(clog_data, item_id, item_name, image_url,
                              external_session=None, world_type="main"):
    """Submit the mirrored drop. Never raises: the clog is already recorded."""
    try:
        drop_data = build_mirror_drop(clog_data, item_id, item_name, image_url)
        if drop_data is None:
            return None
        from .drop import drop_processor

        print(f"[ClogDropMirror] recording {item_name} for "
              f"{drop_data.get('player_name', drop_data.get('player'))} as a drop "
              f"from {drop_data['source']}")
        return await drop_processor(drop_data, external_session=external_session,
                                    world_type=world_type)
    except Exception as e:
        print(f"[ClogDropMirror] failed for {item_name} (item_id={item_id}): {e}")
        # drop_processor leaves a caller-owned session as it failed; clear it
        # so the clog's own notifications can still commit.
        try:
            if external_session is not None:
                external_session.rollback()
            else:
                from .common import session as global_session
                global_session.rollback()
        except Exception:
            pass
        return None
