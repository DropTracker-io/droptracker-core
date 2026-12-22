"""Test notifications sent from the website's design editor (suggestion #292).

A group admin designing a notification can post a sample of it to their
Discord without waiting for the real thing (a pet, a collection log slot).
The sample is a NotificationQueue row like any other, so it goes through the
real sender: the group's saved design, its Components V2 layout, its footer,
plain-text style and combined posts. What makes it a test:

- ``test`` / ``test_source = "editor"`` in the row's data. The sender puts
  :func:`test_label` on the first message and records nothing as announced
  (``_record_drop_notification``); no submission row exists to point at.
- For a type the group posts combined, ``test_batch`` carries sample siblings,
  combined by ``NotificationService._test_batch_combined``.

The website API only queues the row (it never talks to Discord); the core
bot's queue loop sends it within a few seconds.
"""
from __future__ import annotations

import json
import uuid

# Design-editor tab -> the notification type that renders it. pvp_kill,
# pvp_death and lb (the lootboard) are not offered: their samples would need a
# real kill or board behind them.
TESTABLE_TYPES = {
    "drop": "drop",
    "clog": "clog",
    "pb": "pb",
    "ca": "ca",
    "pet": "pet",
    "pet_dupe": "pet",
    "level_up": "level_up",
    "quest": "quest",
    "death": "death",
    "diary": "diary",
    "slayer": "slayer",
}

COOLDOWN_SECONDS = 30

_PB_BOSS = "Vorkath"


def test_label(data: dict) -> str:
    who = str(data.get("test_requested_by") or "").strip()
    by = f" by {who}" if who else ""
    return f"🧪 **Test notification** sent from the website{by}. Nothing was recorded."


def _drop(name, item_id, value, quantity=1, npc="Chambers of Xeric", kc=1337):
    return {"item_name": name, "item_id": item_id, "npc_name": npc, "value": value // max(quantity, 1),
            "quantity": quantity, "total_value": value, "kill_count": kc, "team_size": "3"}


def _clog(name, item_id, npc="Zulrah", kc=412, slots=812, total=1_568):
    return {"item_name": name, "item_id": item_id, "npc_name": npc, "kc_received": kc,
            "log_slots": slots, "log_total": total, "collection_name": None,
            "completed_collection": None}


def _ca(task, tier, points, total):
    return {"task_name": task, "tier": tier, "points_awarded": points, "points_total": total,
            "completed_tier": None}


def sample_data(embed_type: str, npc_ids: dict | None = None) -> dict:
    """The row data (without player or test fields) for one editor tab."""
    npc_ids = npc_ids or {}
    if embed_type == "drop":
        return _drop("Twisted bow", 20997, 1_200_000_000)
    if embed_type == "clog":
        return _clog("Tanzanite fang", 12922)
    if embed_type == "pb":
        return {"npc_id": npc_ids.get(_PB_BOSS), "boss_name": _PB_BOSS, "time_ms": 63_000,
                "precise_timing": True, "old_time_ms": 65_400, "team_size": "Solo",
                "kill_time_ms": 63_000, "kill_count": 1_204, "speed_tier": None}
    if embed_type == "ca":
        return _ca("Perfect Zulrah", "Elite", 4, 1_204)
    if embed_type in ("pet", "pet_dupe"):
        dupe = embed_type == "pet_dupe"
        return {"pet_name": "Pet snakeling", "item_id": 12921, "source": "Zulrah", "npc_name": "Zulrah",
                "killcount": 1_337, "milestone": None, "duplicate": dupe, "previously_owned": dupe,
                "is_new_pet": not dupe, "is_duplicate": dupe,
                "game_message": ("You have a funny feeling like you would have been followed..."
                                 if dupe else "You have a funny feeling like you're being followed.")}
    if embed_type == "level_up":
        return {"skill_name": "Slayer", "new_level": 99, "levels_gained": 1, "total_level": 2_177,
                "total_xp": 13_034_431, "xp_total": 13_034_431, "combat_level": 126,
                "skills_names": ["Slayer"], "skills_text": "Slayer 99"}
    if embed_type == "quest":
        return {"quest_name": "Dragon Slayer II", "quest_points": 5, "total_quest_points": 300,
                "quests_completed": 160, "total_quests": 172, "completion_percentage": 93,
                "qp_percentage": 96}
    if embed_type == "death":
        return {"source": "Vorkath", "location": "Ungael", "region_name": "Ungael", "region_id": 9023,
                "value_lost": 2_400_000, "value_kept": 31_000_000, "killer_combat_level": 732}
    if embed_type == "diary":
        return {"diary_name": "Western Provinces", "diary_tier": "Elite"}
    if embed_type == "slayer":
        return {"task_name": "Abyssal demons", "master_name": "Duradel", "amount_initial": 180,
                "amount_killed": 180, "streak": 250, "points_awarded": 225, "points_total": 4_215,
                "xp_gained": 27_000}
    raise ValueError(f"no test sample for {embed_type!r}")


def sample_batch(notification_type: str) -> tuple[list[dict], int | None]:
    """Extra rows for a combined test post, and the drops' whole-kill value."""
    if notification_type == "drop":
        rows = [_drop("Dexterous prayer scroll", 21034, 22_400_000),
                _drop("Dragon claws", 13652, 18_000_000),
                _drop("Soul rune", 566, 1_200_000, quantity=4_000)]
        return rows, 1_200_000_000 + sum(r["total_value"] for r in rows) + 350_000
    if notification_type == "clog":
        return [_clog("Magic fang", 12932, slots=813), _clog("Serpentine visage", 12927, slots=814)], None
    if notification_type == "ca":
        return [_ca("Zulrah Speed-Runner", "Elite", 4, 1_208),
                _ca("Snake. Snake!? Snaaaaaake!", "Master", 5, 1_213)], None
    return [], None


def build_rows(embed_type: str, *, group_id: int, player_id: int, player_name: str,
               requested_by: str, combine: bool, npc_ids: dict | None = None) -> tuple[str, dict]:
    """``(notification_type, data)`` for the queue row of one test."""
    notification_type = TESTABLE_TYPES[embed_type]
    common = {"test": True, "test_source": "editor", "test_requested_by": requested_by,
              "group_id": group_id,
              "player_name": player_name, "player_id": player_id, "image_url": "",
              "notify_reason": "test"}

    def row(sample):
        return {**sample, **common, "guid": f"test-{uuid.uuid4().hex}"}

    data = row(sample_data(embed_type, npc_ids))
    if combine:
        batch, loot_value = sample_batch(notification_type)
        if batch:
            data["test_batch"] = [row(b) for b in batch]
            if loot_value is not None:
                data["test_loot_value"] = loot_value
    return notification_type, data


def pick_player(s, user_id: int, group_id: int):
    """``(player_id, player_name)`` the test is about: the admin's own account
    in this clan, else any account they claimed, else None."""
    from sqlalchemy import select

    from db.models import Player
    from db.models.associations import user_group_association as uga

    in_group = (
        s.query(Player.player_id, Player.player_name)
        .join(uga, uga.c.player_id == Player.player_id)
        .filter(Player.user_id == user_id, uga.c.group_id == group_id)
        .order_by(Player.player_id.asc())
        .first()
    )
    if in_group:
        return int(in_group[0]), in_group[1]
    any_claimed = s.execute(
        select(Player.player_id, Player.player_name)
        .where(Player.user_id == user_id)
        .order_by(Player.player_id.asc())
        .limit(1)
    ).first()
    if any_claimed:
        return int(any_claimed[0]), any_claimed[1]
    return None


def queue_test(s, *, group_id: int, embed_type: str, user_id: int, requested_by: str) -> dict:
    """Queue one test row. Returns ``{"ok": True, "combined": bool}`` or
    ``{"ok": False, "reason": code}`` (``no_channel`` / ``no_player``)."""
    from db.models import NotificationQueue, NpcList
    from db.notification_channels import group_has_notification_channel
    from services.combined_notifications import COMBINABLE_TYPES, combine_enabled

    notification_type = TESTABLE_TYPES[embed_type]
    if not group_has_notification_channel(s, group_id, notification_type):
        return {"ok": False, "reason": "no_channel"}
    player = pick_player(s, user_id, group_id)
    if player is None:
        return {"ok": False, "reason": "no_player"}
    npc_ids = {}
    if embed_type == "pb":
        npc = s.query(NpcList.npc_id).filter(NpcList.npc_name == _PB_BOSS).first()
        if npc is None:
            return {"ok": False, "reason": "no_sample"}
        npc_ids[_PB_BOSS] = int(npc[0])
    combine = (notification_type in COMBINABLE_TYPES
               and combine_enabled(s, group_id, notification_type))
    notification_type, data = build_rows(
        embed_type, group_id=group_id, player_id=player[0], player_name=player[1], requested_by=requested_by,
        combine=combine, npc_ids=npc_ids)
    s.add(NotificationQueue(notification_type=notification_type, player_id=player[0],
                            data=json.dumps(data), group_id=group_id, status="pending"))
    s.commit()
    return {"ok": True, "combined": bool(data.get("test_batch")), "player_name": player[1]}
