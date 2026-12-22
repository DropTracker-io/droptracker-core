"""What we can answer about an OSRS account, for clan application questions
(dev-tracker #47 t517).

Clan leaders put questions in their GuildTracker applications such as "Total
level" or "Zulrah kill count". Each carries a *stat key*; when somebody
applies and says which account is theirs, GuildTracker asks us for those keys
(``api/routes/guildtracker_lookup.py``) and fills in what we know.

Keys::

    total_level  combat_level  account_type  ehp  ehb  log_slots
    total_xp  quest_points
    skill:<skill>        kc:<hiscores metric>        item:<log item id>

**Unknown is not zero.** ``values_for`` leaves out anything it can't stand
behind, and the applicant answers it themselves. "Not in the log" is only
said when we hold their whole collection log. A boss missing from a hiscores
reading is reported as exactly that, because the hiscores leave out low
counts.

Everything here is pure or takes a session; the one network path is the
hiscores, through the shared gate (``services/hiscores_poller``).
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Dict, Iterable, List, Optional

log = logging.getLogger("application_stats")

KEY_RE = re.compile(r"^[a-z_]+(?::[a-z0-9_]+)?$")
MAX_KEYS = 40
#: The applicant is waiting in Discord: answer with what we have after this.
HISCORES_WAIT_SECONDS = 8.0
#: "Check again" reads the hiscores at most this often per account.
REFRESH_EVERY_SECONDS = 60

_BASICS = (
    ("total_level", "Total level", "What is your total level?"),
    ("combat_level", "Combat level", "What is your combat level?"),
    ("account_type", "Account type", "What type of account is it?"),
    ("ehb", "EHB", "What is your EHB?"),
    ("ehp", "EHP", "What is your EHP?"),
    ("log_slots", "Collection log slots", "How many collection log slots do you have?"),
    ("total_xp", "Total XP", "How much total XP do you have?"),
    ("quest_points", "Quest points", "How many quest points do you have?"),
)
_CLUES = ("all", "beginner", "easy", "medium", "hard", "elite", "master")
_NAMES = {
    "tzkal_zuk": "TzKal-Zuk", "tztok_jad": "TzTok-Jad", "kreearra": "Kree'arra",
    "kril_tsutsaroth": "K'ril Tsutsaroth", "calvarion": "Calvar'ion", "vetion": "Vet'ion",
    "phosanis_nightmare": "Phosani's Nightmare",
    "chambers_of_xeric_challenge_mode": "Chambers of Xeric: Challenge Mode",
    "theatre_of_blood_hard_mode": "Theatre of Blood: Hard Mode",
    "tombs_of_amascut_expert": "Tombs of Amascut: Expert Mode",
}
_SHORT = {
    "chambers_of_xeric": "cox raids", "chambers_of_xeric_challenge_mode": "cox cm raids",
    "theatre_of_blood": "tob raids", "theatre_of_blood_hard_mode": "tob hm hmt raids",
    "tombs_of_amascut": "toa raids", "tombs_of_amascut_expert": "toa expert raids",
    "tzkal_zuk": "inferno", "tztok_jad": "fight caves", "sol_heredit": "colosseum",
    "general_graardor": "gwd bandos", "commander_zilyana": "gwd saradomin", "kreearra": "gwd armadyl",
    "kril_tsutsaroth": "gwd zamorak", "lunar_chests": "moons of peril", "corporeal_beast": "corp",
    "king_black_dragon": "kbd", "the_corrupted_gauntlet": "cg", "the_gauntlet": "cg",
}
_ACCOUNT_TYPES = {
    "normal": "Regular", "ironman": "Ironman", "ultimate_ironman": "Ultimate Ironman",
    "hardcore_ironman": "Hardcore Ironman", "group_ironman": "Group Ironman",
    "hardcore_group_ironman": "Hardcore Group Ironman", "unranked_group_ironman": "Unranked Group Ironman",
}
_COMBAT = ("attack", "strength", "defence", "ranged", "magic", "hitpoints", "prayer")
NOT_RANKED = "Too few to be on the hiscores"


# --------------------------------------------------------------------------- #
# The questions leaders can pick from
# --------------------------------------------------------------------------- #
def _title(slug: str) -> str:
    if slug in _NAMES:
        return _NAMES[slug]
    small = {"of", "the", "and"}
    return " ".join(w if i and w in small else w.capitalize() for i, w in enumerate(slug.split("_")))


def _skills() -> List[str]:
    from utils.efficiency import OVERALL, tables

    return [s for s in tables()["skills"] if s != OVERALL]


def _bosses() -> List[str]:
    from utils.efficiency import tables

    return list(tables()["bosses"])


def catalogue() -> List[dict]:
    """Every stat except single log items, as ``{key, label, question, group}``."""
    out = [{"key": k, "label": label, "question": q, "group": "Account"} for k, label, q in _BASICS]
    out += [{"key": f"kc:{b}", "label": f"{_title(b)} kills", "question": f"What is your {_title(b)} kill count?",
             "group": "Boss kills"} for b in sorted(_bosses(), key=_title)]
    for tier in _CLUES:
        name = "clue scrolls" if tier == "all" else f"{tier} clue scrolls"
        out.append({"key": f"kc:clue_scrolls_{tier}", "label": f"{name[0].upper()}{name[1:]} completed",
                    "question": f"How many {name} have you completed?", "group": "Clue scrolls"})
    for s in _skills():
        name = "Runecraft" if s == "runecrafting" else _title(s)
        out.append({"key": f"skill:{s}", "label": f"{name} level", "question": f"What is your {name} level?", "group": "Skills"})
    return out


def _log_items(session) -> Dict[int, str]:
    """Every item the collection log defines: id -> the game's name for it."""
    from db.models import PluginManifestSection
    import json

    row = session.query(PluginManifestSection).filter(PluginManifestSection.key == "collection_log").first()
    try:
        tabs = json.loads(row.payload) if row is not None else []
    except (TypeError, ValueError):
        tabs = []
    out: Dict[int, str] = {}
    for tab in tabs if isinstance(tabs, list) else []:
        for page in tab.get("pages") or []:
            names = page.get("names") or []
            for i, item_id in enumerate(page.get("items") or []):
                out.setdefault(int(item_id), names[i] if i < len(names) and names[i] else f"Item {item_id}")
    return out


def search(session, query: str = "", limit: int = 200) -> List[dict]:
    """Stats matching ``query``; with none, everything but the log items
    (there are ~1,750, so those only come up by name)."""
    words = [w for w in re.split(r"[^a-z0-9]+", (query or "").lower().replace("'", "")) if w]
    if not words:
        return catalogue()[:limit]

    def fits(stat: dict) -> bool:
        hay = f"{stat['label']} {stat['question']} {stat['group']} {_SHORT.get(stat['key'].partition(':')[2], '')} kc"
        hay = hay.lower().replace("'", "")
        return all(w in hay for w in words)

    out = [s for s in catalogue() if fits(s)]
    joined = " ".join(words)
    items = []
    for item_id, name in _log_items(session).items():
        plain = name.lower().replace("'", "")
        if all(w in plain for w in words):
            items.append((not plain.startswith(joined), len(name), name, item_id))
    out += [{"key": f"item:{i}", "label": name, "question": f"Do you have {name} in your collection log?"[:250],
             "group": "Collection log"} for _, _, name, i in sorted(items)]
    return out[:limit]


# --------------------------------------------------------------------------- #
# Answers
# --------------------------------------------------------------------------- #
def clean_keys(keys) -> List[str]:
    if not isinstance(keys, (list, tuple)):
        return []
    good = [k for k in keys if isinstance(k, str) and len(k) <= 80 and KEY_RE.match(k)]
    return list(dict.fromkeys(good))[:MAX_KEYS]


def _num(n) -> str:
    return f"{int(n):,}"


def _answer(value, text: Optional[str] = None) -> dict:
    return {"value": value, "text": text if text is not None else _num(value)}


def from_reading(keys: Iterable[str], reading: Optional[dict], *, account_type: Optional[str] = None,
                 total_level: Optional[int] = None) -> Dict[str, dict]:
    """The answers a set of stats gives. ``reading`` is
    ``utils.stat_snapshots.reading_at``'s shape; ``ranks`` being filled means
    the hiscores were part of it."""
    from utils import efficiency

    reading = reading or {}
    xp = {k: int(v) for k, v in efficiency.from_our_skills(reading.get("skills") or {}).items() if v and v > 0}
    counts = reading.get("activities") or {}
    ranked = bool(reading.get("ranks"))
    account_type = account_type or reading.get("account_type")
    levels = {s: efficiency._level(x) for s, x in xp.items()}
    every_skill = all(s in xp for s in _skills())
    out: Dict[str, dict] = {}
    for key in keys:
        kind, _, arg = key.partition(":")
        if key == "total_level":
            if every_skill:
                out[key] = _answer(sum(levels.values()))
            elif total_level:
                out[key] = _answer(total_level)
        elif key == "total_xp" and every_skill:
            out[key] = _answer(sum(xp.values()))
        elif key == "combat_level" and all(s in levels for s in _COMBAT):
            out[key] = _answer(efficiency.combat_level(levels))
        elif key == "account_type" and account_type in _ACCOUNT_TYPES:
            out[key] = _answer(account_type, _ACCOUNT_TYPES[account_type])
        elif key in ("ehp", "ehb") and ranked:
            # Plugin-only stats miss bosses it never saw, which reads as a low EHB.
            try:
                n = efficiency.player_efficiency(xp, counts, account_type=account_type)[key]
                out[key] = _answer(round(float(n), 1), f"{float(n):,.1f}")
            except Exception:
                log.exception("could not work out %s", key)
        elif key == "log_slots" and counts.get("collections_logged"):
            out[key] = _answer(int(counts["collections_logged"]))
        elif kind == "skill" and arg in xp:
            out[key] = _answer(levels[arg], f"{levels[arg]} ({_num(xp[arg])} XP)")
        elif kind == "kc":
            if counts.get(arg):
                out[key] = _answer(int(counts[arg]))
            elif ranked and (arg in _bosses() or arg.startswith("clue_scrolls_")):
                out[key] = _answer(0, NOT_RANKED)
    return out


def _item_answers(session, player_id: int, item_ids: List[int], slots: Optional[int]) -> Dict[str, dict]:
    from db.models import CollectionLogEntry, PlayerCollectionLogItem, PlayerPet

    have = {int(i): int(q or 0) for i, q in session.query(PlayerCollectionLogItem.item_id, PlayerCollectionLogItem.quantity)
            .filter(PlayerCollectionLogItem.player_id == player_id)}
    owned = {i for i, q in have.items() if q > 0}
    for model in (CollectionLogEntry, PlayerPet):
        owned.update(int(r[0]) for r in session.query(model.item_id)
                     .filter(model.player_id == player_id, model.item_id.in_(item_ids)) if r[0] is not None)
    defined = _log_items(session)
    whole_log = bool(slots) and len([i for i in owned if i in defined]) >= slots
    out = {}
    for i in item_ids:
        if i in owned:
            n = have.get(i, 0)
            out[f"item:{i}"] = _answer(max(1, n), f"Yes ({_num(n)})" if n > 1 else "Yes")
        elif whole_log and i in defined:
            out[f"item:{i}"] = _answer(0, "No")
    return out


def values_for(session, player, keys: Iterable[str]) -> Dict[str, dict]:
    """key -> ``{"value", "text"}`` for what we know about a tracked account."""
    from db.models import PlayerState
    from utils.account_types import account_type_from_varbit
    from utils.stat_snapshots import reading_at

    keys = clean_keys(list(keys))
    pid = int(player.player_id)
    state = session.query(PlayerState).filter(PlayerState.player_id == pid).first()
    kind = account_type_from_varbit(state.account_type) if state is not None else None
    out = from_reading(keys, reading_at(session, pid, datetime.utcnow()), account_type=kind,
                       total_level=int(player.total_level or 0) or None)
    slots = int(state.clog_slots) if state is not None and state.clog_slots else None
    if state is not None:
        if "combat_level" in keys and state.combat_level:
            out["combat_level"] = _answer(int(state.combat_level))
        if "quest_points" in keys and state.quest_points is not None:
            out["quest_points"] = _answer(int(state.quest_points))
        if "log_slots" in keys and slots and slots >= (out.get("log_slots") or {}).get("value", 0):
            total = int(state.clog_slots_total or 0)
            out["log_slots"] = _answer(slots, f"{_num(slots)} of {_num(total)}" if total else None)
    items = [int(k[5:]) for k in keys if k.startswith("item:") and k[5:].isdigit()]
    if items:
        out.update(_item_answers(session, pid, items, slots))
    return out


# --------------------------------------------------------------------------- #
# Accounts
# --------------------------------------------------------------------------- #
def accounts_of(session, discord_id) -> List[dict]:
    """The accounts this Discord user claimed, most recently played first.
    Hidden ones too: the list goes to the member themselves."""
    from sqlalchemy import text

    rows = session.execute(text(
        "SELECT p.player_id, p.player_name FROM users u JOIN players p ON p.user_id = u.user_id "
        "LEFT JOIN player_last_seen l ON l.player_id = p.player_id "
        "WHERE u.discord_id = :d AND COALESCE(p.world, 'main') = 'main' "
        "ORDER BY (l.last_seen_at IS NULL), l.last_seen_at DESC, p.player_id LIMIT 25"), {"d": str(discord_id)}).fetchall()
    return [{"id": str(pid), "name": name} for pid, name in rows]


def find_account(session, discord_id, *, account_id=None, name: Optional[str] = None):
    """``(player or None, link)`` where link is ``applicant`` (they claimed
    it), ``someone_else`` or ``none``. A hidden account that isn't theirs is
    reported as unknown."""
    from db.models import Player, User
    from utils.rsn import find_player_by_rsn

    if account_id is not None:
        player = session.get(Player, int(account_id))
    else:
        player = find_player_by_rsn(session, Player, name or "")
    if player is None:
        return None, "none"
    owner = session.get(User, player.user_id) if player.user_id is not None else None
    if owner is not None and str(owner.discord_id or "").strip() == str(discord_id):
        return player, "applicant"
    if account_id is not None or player.hidden or (owner is not None and owner.hidden):
        return None, "none"
    return player, "none" if owner is None else "someone_else"


# --------------------------------------------------------------------------- #
# Fresh numbers from the hiscores
# --------------------------------------------------------------------------- #
def needs_hiscores(keys: Iterable[str]) -> bool:
    return any(not k.startswith("item:") and k != "quest_points" for k in keys)


async def refresh(player_id: int, name: str, account_type: Optional[str], *, now: bool, redis_conn) -> None:
    """Bring a tracked account's stats up to date: at most every six hours on
    a first look, every minute when the member asks. Never raises."""
    from services import hiscores_poller as poller

    try:
        if now:
            if not redis_conn.set(f"application_stats:refresh:{int(player_id)}", "1", nx=True, ex=REFRESH_EVERY_SECONDS):
                return
            await asyncio.wait_for(poller.refresh_now(player_id, name, account_type, redis_conn), HISCORES_WAIT_SECONDS)
        else:
            await asyncio.wait_for(poller.lookup(player_id, name, account_type, redis_conn), HISCORES_WAIT_SECONDS)
    except Exception as exc:
        log.info("refreshing %s for an application failed: %s", player_id, type(exc).__name__)


async def untracked(name: str, keys: List[str], redis_conn) -> Optional[Dict[str, dict]]:
    """Answers straight from the hiscores for a name we don't track. None when
    the hiscores don't list it or didn't answer."""
    import aiohttp

    from utils import osrs_hiscores as hiscores

    async def _read():
        async with aiohttp.ClientSession() as http:
            got = await hiscores.fetch(http, redis_conn, name, wait_seconds=5.0)
            if got.status != hiscores.OK:
                return None
            kind = None
            if {"ehp", "ehb", "account_type"} & set(keys):
                kind = await hiscores.detect_account_type(lambda board: hiscores.fetch(http, redis_conn, name, board), got.hiscores)
            return got.hiscores, kind

    try:
        found = await asyncio.wait_for(_read(), HISCORES_WAIT_SECONDS)
    except Exception as exc:
        log.info("hiscores lookup for an application failed: %s", type(exc).__name__)
        return None
    if found is None:
        return None
    h, kind = found
    # "Regular" from the boards may be a group ironman, so don't claim a type.
    out = from_reading([k for k in keys if k != "account_type" or kind not in (None, "normal")],
                       {"skills": h.skills, "activities": h.activities, "ranks": h.ranks}, account_type=kind, total_level=h.total_level)
    if kind is None:
        out.pop("ehp", None)
        out.pop("ehb", None)
    if "total_xp" in keys and h.total_xp:
        out["total_xp"] = _answer(h.total_xp)
    return out


def how_to(tracked: bool) -> List[str]:
    """What the member can do so we know more, as short steps."""
    return [
        "Update and turn on **DropTracker** in RuneLite." if tracked else "Install **DropTracker** from the Plugin Hub in RuneLite.",
        "Turn on **Use API** in its settings, under Advanced. This is optional, but we recommend it: without it we can't see your collection log or quests.",
        "Log in on this account and open your collection log once.",
    ]
