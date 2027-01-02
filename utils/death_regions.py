"""Whether a death cost the player anything — the server's fallback classifier.

The plugin already answers this and sends the answer as ``is_safe_death``
(shipped in 6.0). This module exists for the deaths that arrive *without* it:
a pre-6.0 client, a manual submission, or a death the client could not locate.
Without it those deaths would sail past a group's "ignore safe deaths" setting
purely because of which client version happened to send them.

The region sets are a transcription of the plugin's ``DeathRegions.java``,
which is itself a port of Dink's ``WorldUtils#getDangerLevel``. Keep the three
in step.

**This is strictly weaker than the plugin's answer, and is only ever a
fallback.** Two inputs exist only on the client:

* *account type* — what a death costs a hardcore account is its status or a
  group life (:func:`costs_hardcore`). The server does not know an account's
  type at submission time, so an HCIM's Gauntlet death from an old client
  classifies as safe here and would be muted by a group that mutes safe deaths.
* *Pest Control* — the islands are ordinary regions; only the live status
  overlay distinguishes a game in progress. Only the lander region is covered
  here.

Both errors point the same way (calling a dangerous death safe), which is why
``is_safe_death`` from the payload always wins when it is present.
"""
from __future__ import annotations

#: Items cannot be carried in or out, so a death costs the run, not the bank.
#: Raid deaths inside a still-running raid are recoverable by the team.
_GAUNTLET = frozenset({7512, 7768, 12127})
_CHAMBERS_OF_XERIC = frozenset({
    12889, 13136, 13137, 13138, 13139, 13140, 13141, 13145,
    13393, 13394, 13395, 13396, 13397, 13401,
})
_THEATRE_OF_BLOOD = frozenset({
    12611, 12612, 12613, 12867, 12869, 13122, 13123, 13125, 13379,
})
_TOMBS_OF_AMASCUT = frozenset({
    14160, 14162, 14164, 14674, 14676, 15184, 15186, 15188, 15696, 15698, 15700,
})

_BARBARIAN_ASSAULT = frozenset({7508, 7509, 10322})
_CASTLE_WARS = frozenset({9520, 9620})
#: Emir's Arena: PvP Arena fights cost nothing (plugin 6.1.6).
_EMIRS_ARENA = frozenset({13362, 13363})
_CLAN_WARS = frozenset({
    12621, 12622, 12623, 13130, 13131, 13133, 13134, 13135, 13386, 13387,
    13390, 13641, 13642, 13643, 13644, 13645, 13646, 13647, 13899, 13900,
    14155, 14156,
})
_LAST_MAN_STANDING = frozenset({
    13658, 13659, 13660, 13914, 13915, 13916, 13918, 13919, 13920,
    14174, 14175, 14176, 14430, 14431, 14432,
})
_PLAYER_OWNED_HOUSE = frozenset({
    7257, 7534, 7535, 7790, 7791, 8046, 8047, 8302, 8303,
})
_SOUL_WARS = frozenset({8493, 8748, 8749, 9005})
#: The PK tutor (Pete Kayer's training arena, October 2026). The tutor hands out
#: the gear, so a death costs only the loadout. Measured from the first week of
#: production deaths: every tutor kill landed in one of these two regions. Also
#: filtered by its own group switch (ACTIVITY_REGIONS below).
_PK_TUTOR = frozenset({10588, 11100})

_CLAN_HALL = 6997
_CREATURE_GRAVEYARD = 13462
_NIGHTMARE_ZONE = 9033
_PEST_CONTROL_LANDER = 10536
_TZHAAR_FIGHT_PIT = 9552

#: Deliberately absent, matching the plugin: the Inferno (9043) and the TzHaar
#: Fight Caves (9551). Both are mechanically safe, but losing a run there is
#: the whole point of announcing it — this is Dink's default
#: ``deathSafeExceptions`` baked in. A group that disagrees blacklists the
#: region instead.
SAFE_REGIONS: frozenset[int] = frozenset().union(
    _GAUNTLET,
    _CHAMBERS_OF_XERIC,
    _THEATRE_OF_BLOOD,
    _TOMBS_OF_AMASCUT,
    _BARBARIAN_ASSAULT,
    _CASTLE_WARS,
    _CLAN_WARS,
    _EMIRS_ARENA,
    _LAST_MAN_STANDING,
    _PLAYER_OWNED_HOUSE,
    _SOUL_WARS,
    _PK_TUTOR,
    {
        _CLAN_HALL,
        _CREATURE_GRAVEYARD,
        _NIGHTMARE_ZONE,
        _PEST_CONTROL_LANDER,
        _TZHAAR_FIGHT_PIT,
    },
)


#: Account-type varbit values (VarbitID.IRONMAN) of the hardcore modes.
HARDCORE_IRONMAN = 3
HARDCORE_GROUP_IRONMAN = 5

_INFERNO = 9043
_FIGHT_CAVES = 9551

#: Where a death costs a (solo) hardcore ironman nothing, and the shorter list
#: for a hardcore group, which loses a life in the Chambers, the Inferno and
#: most PvM minigames too. Both from the OSRS Wiki's "Hardcore Ironman Mode" and
#: "Group Ironman Mode#Hardcore Group Ironman" (read 2027-01-02, suggestion
#: #313). A place on neither list costs them the status or the life.
_HCIM_SAFE: frozenset[int] = (
    SAFE_REGIONS - _GAUNTLET - _THEATRE_OF_BLOOD - _TOMBS_OF_AMASCUT
) | {_INFERNO, _FIGHT_CAVES}
_HCGIM_SAFE: frozenset[int] = frozenset().union(
    _CASTLE_WARS, _CLAN_WARS, _EMIRS_ARENA, _LAST_MAN_STANDING, _SOUL_WARS,
    _PK_TUTOR, {_TZHAAR_FIGHT_PIT})


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def costs_hardcore(region_id, account_type, pest_control=False) -> bool:
    """Whether this death takes a hardcore ironman's status, or a life from a
    hardcore group. ``False`` for every other account type. A hardcore death in
    an unknown place counts as costing it."""
    kind = _int(account_type)
    region = _int(region_id)
    if kind == HARDCORE_IRONMAN:
        return not pest_control and region not in _HCIM_SAFE
    if kind == HARDCORE_GROUP_IRONMAN:
        return region not in _HCGIM_SAFE
    return False


def keeps_items(region_id, pest_control=False) -> bool:
    """Whether a death here leaves the player's items alone, whoever they are.
    A hardcore account's raid death costs the status, not the gear."""
    return bool(pest_control) or is_safe_region(region_id)


def classify_safe(region_id, account_type=None, pest_control=False) -> bool:
    """Whether the death cost the player nothing, for clients from 6.2 that
    send the facts instead of the verdict: the account type (VarbitID.IRONMAN)
    and whether a Pest Control game is on screen."""
    return (keeps_items(region_id, pest_control)
            and not costs_hardcore(region_id, account_type, pest_control))


def is_safe_region(region_id) -> bool:
    """Whether a non-hardcore death in this region costs no items.

    An unparseable or unknown region is **not** safe: the filter this feeds
    mutes safe deaths, so guessing "safe" would silently swallow a real one.
    """
    try:
        return int(region_id) in SAFE_REGIONS
    except (TypeError, ValueError):
        return False


#: Activities a group switches on or off by themselves, whatever the safe-death
#: setting says. Keyed on the region alone, never on the client's verdict: a
#: hardcore account's LMS death arrives flagged dangerous from clients before
#: 6.1.5, and a group that turned LMS off still means it.
ACTIVITY_REGIONS: dict[str, frozenset[int]] = {
    "lms": _LAST_MAN_STANDING,
    "pk_tutor": _PK_TUTOR,
}


def activity_for_region(region_id) -> str | None:
    """The switchable activity this region belongs to (``"lms"``), or ``None``."""
    try:
        region = int(region_id)
    except (TypeError, ValueError):
        return None
    for activity, regions in ACTIVITY_REGIONS.items():
        if region in regions:
            return activity
    return None


#: PvP minigames, where a player kill pays out nothing that leaves the arena:
#: LMS hands out its own kit, Emir's Arena and Clan Wars risk nothing, Castle
#: Wars and Soul Wars are team games, and the PK tutor lends the gear. A kill
#: here is stored but counts toward no PvP standing, board or notification
#: (data/submissions/pvp.py). Keyed name -> regions so the stored reason says
#: which one it was.
PVP_MINIGAME_REGIONS: dict[str, frozenset[int]] = {
    "lms": _LAST_MAN_STANDING,
    "pvp_arena": _EMIRS_ARENA,
    "clan_wars": _CLAN_WARS,
    "castle_wars": _CASTLE_WARS,
    "soul_wars": _SOUL_WARS,
    "pk_tutor": _PK_TUTOR,
}


#: Instanced areas live at map x >= 6400, i.e. region x (``region_id >> 8``)
#: >= 100; the real world ends well short of that. No PvP that risks real gear
#: happens in an instance: LMS, Soul Wars, Clan Wars and the PvP Arena all
#: run there. The plugin's PvP kill handler reports the *instance* region
#: rather than the template map region (its death handler converts, so deaths
#: arrive as "LMS - Wild Varrock" etc.), which is how ~1,900 LMS kills worth
#: ~82B on worlds 559/580 reached the boards before 2026-11-03.
INSTANCE_REGION_X = 100
PVP_INSTANCED = "instanced"


def is_instanced_region(region_id) -> bool:
    try:
        return (int(region_id) >> 8) >= INSTANCE_REGION_X
    except (TypeError, ValueError):
        return False


def pvp_minigame_for_region(region_id) -> str | None:
    """The PvP minigame this region belongs to (``"lms"``), ``"instanced"``
    for any instanced region, or ``None``."""
    try:
        region = int(region_id)
    except (TypeError, ValueError):
        return None
    for name, regions in PVP_MINIGAME_REGIONS.items():
        if region in regions:
            return name
    if is_instanced_region(region):
        return PVP_INSTANCED
    return None


#: What sort of safe death this is; each has a group switch of its own
#: (db/death_filter.SAFE_KIND_CONFIG_KEYS, suggestion #313).
KIND_RAID = "raid"
KIND_RAID_ENTRY = "raid_entry"
KIND_GAUNTLET = "gauntlet"
KIND_MINIGAME = "minigame"
KIND_OTHER = "other"

_RAIDS = _CHAMBERS_OF_XERIC | _THEATRE_OF_BLOOD | _TOMBS_OF_AMASCUT
#: Safe without being an activity: your own house and the clan hall.
_SAFE_PLACES = _PLAYER_OWNED_HOUSE | {_CLAN_HALL}

#: The Theatre's entry ("story") mode has NPCs of its own, so the killer, or
#: any NPC in the room, tells the mode (RuneLite ``NpcID.*_STORY``).
_TOB_ENTRY_NPCS: frozenset[int] = frozenset().union(
    range(10766, 10770), range(10774, 10791), {10812}, range(10814, 10822),
    range(10830, 10847), range(10864, 10867))

#: A Tombs raid below this level is entry mode.
TOA_NORMAL_RAID_LEVEL = 150


def is_entry_mode(region_id, npc_ids=(), toa_raid_level=None) -> bool:
    """Whether a raid death was in entry mode. ``False`` when nothing says so:
    the Tombs need ``toa_raid_level``, which plugins up to 6.1.53 don't send.
    The Chambers have no entry mode."""
    region = _int(region_id)
    if region in _THEATRE_OF_BLOOD:
        return any(_int(n) in _TOB_ENTRY_NPCS for n in npc_ids)
    if region in _TOMBS_OF_AMASCUT:
        level = _int(toa_raid_level)
        return level is not None and 0 <= level < TOA_NORMAL_RAID_LEVEL
    return False


def safe_kind(region_id, pest_control=False, npc_ids=(), toa_raid_level=None) -> str | None:
    """The sort of safe death this place makes it, or ``None`` where items are
    at risk. Ignores the account type: see :func:`costs_hardcore`."""
    region = _int(region_id)
    if region in _RAIDS:
        return KIND_RAID_ENTRY if is_entry_mode(region, npc_ids, toa_raid_level) else KIND_RAID
    if region in _GAUNTLET:
        return KIND_GAUNTLET
    if region in _SAFE_PLACES:
        return KIND_OTHER
    if pest_control or is_safe_region(region):
        return KIND_MINIGAME
    return None
