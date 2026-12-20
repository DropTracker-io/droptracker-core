"""Assembly of the plugin manifest served by ``GET /manifest``.

Kept separate from the route so the assembly and versioning rules can be tested
without standing up Quart, and so other callers (the regeneration script, the
admin surface) share exactly one definition of what a manifest is.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict

# Deliberately stdlib-only: the ORM model is never imported here, so callers can
# pass anything with ``.key`` and ``.payload`` (rows, fakes, replayed JSON) and
# unit tests can exercise this module under the conftest's stubbed ``db``.

# Cache coordinates, defined here so the route (which reads it) and the
# regeneration script (which must invalidate it) cannot drift apart. A stale
# cache would mean an edit takes five minutes to reach anyone, which defeats the
# reason the manifest is server-side at all.
CACHE_KEY = "plugin:manifest"
CACHE_TTL_SECONDS = 300

# Sections that go over the wire to plugin clients.
#
# An allowlist, not "every row in the table", because the table holds two very
# different kinds of thing with two very different size budgets. The reference
# data the *server* reads — the combat achievement task registry and the
# collection log structure — is 156KB between them, and it is read straight from
# the database by the web API (see web_api/routes/player_state.py and
# api/routes/state_sync.py), never over HTTP. Serving it to clients as well made
# the manifest 160KB, of which the plugin used 239 bytes.
#
# Default-deny is deliberate, and it is not a hedge against size alone. A
# section the plugin has no field for cannot be used by it however we send it:
# consuming a new section needs new client code and therefore a Plugin Hub
# release either way. So shipping one unasked buys nothing and costs every
# client the bytes — and once cost them far more than bytes, when
# ``combat_achievement_tasks`` changed from an array to an object and every
# client lost the *entire* manifest, Gson having abandoned the document at the
# first field whose type did not match. The varps, the quest ids and the sync
# kill switch all went with it, and the only symptom was one debug line.
#
# Adding a key here is the deliberate act of putting it on the wire. Everything
# else stays server-side, editable at runtime, and free.
CLIENT_SECTIONS = (
    "combat_achievement_varps",
    "quest_ids",
    # Plugin 6.1.31+ reads these varps on state sync (suggestion #252).
    "music_varps",
    "sync",
    "team_indicators",
    "pets",
)

# Seed contents for a database that has never had the manifest built. These are
# defaults, not the source of truth: once a row exists the database wins, so a
# fix can be applied by updating a row rather than shipping code.
#
# Every entry here should be something the plugin would otherwise hardcode.
DEFAULT_SECTIONS: Dict[str, Dict[str, Any]] = {
    "combat_achievement_varps": {
        "payload": [
            3116, 3117, 3118, 3119, 3120, 3121, 3122, 3123, 3124, 3125,
            3126, 3127, 3128, 3387, 3718, 3773, 3774, 4204, 4496, 4721, 5673,
        ],
        "description": (
            "Varps holding combat achievement completion bits (32 tasks each). "
            "Non-contiguous: Jagex appends a new varp at an arbitrary id when "
            "the previous one fills up."
        ),
    },
    "combat_achievement_tasks": {
        # Server-only: not in CLIENT_SECTIONS, so it never reaches a plugin.
        # Populated by scripts/build_manifest.py from scripts/ca_tasks.json.
        # Empty here rather than inlined because it is 646 entries of generated
        # data, not a hand-maintained default.
        "payload": {},
        "description": (
            "Combat achievement tasks from the game cache: name, tier, monster, "
            "type, and the varp/bit that records completion. The varp/bit pair is "
            "what lets stored varps be decoded into named tasks."
        ),
    },
    "music_varps": {
        # musicmulti_1.. in order, from scripts/cache/extract-music-tracks.mjs.
        # Regenerate with music_tracks below after an update adds a varp.
        "payload": [20, 21, 22, 23, 24, 25, 298, 311, 346, 414, 464, 598, 662, 721, 906, 1009, 1338, 1681, 2065, 2237, 2950, 3418, 3575, 4066, 4411, 4944, 5238, 6014],
        "description": (
            "Varps holding music track unlock bits (32 tracks each). The client "
            "sends them raw; the server decodes them with music_tracks."
        ),
    },
    "music_tracks": {
        # Server-only (not in CLIENT_SECTIONS). Populated by
        # scripts/build_manifest.py from scripts/music_tracks.json.
        "payload": {},
        "description": (
            "Music tracks from the game cache: id, name, and the varp/bit that "
            "records the unlock, plus automatic/hidden/holiday flags."
        ),
    },
    "quest_ids": {
        "payload": [],
        "description": (
            "Quest ids to poll for state. Leave empty: the served list is then "
            "derived from data/quests.json (refreshed daily). A non-empty "
            "stored list overrides it. An empty served list means the plugin "
            "falls back to RuneLite's Quest enum, which lags new releases."
        ),
    },
    "sync": {
        "payload": {
            # Server-tunable so sync load can be dialled back without a Plugin
            # Hub release.
            # 10 since 2026-11-19 (was 60). Until plugin 6.1.30 every
            # loading screen also triggered a sync, about every 3.5 minutes per
            # player, so in practice this only ever applied to players
            # standing still; from 6.1.30 it is the real cadence. A sync costs
            # about 40 ms and 6 KB (Redis state_sync:cost:*).
            "interval_minutes": 10,
            "rapid_seconds": 3,
            # Kill switch. False makes conforming clients stop syncing state
            # entirely, which is the only lever we have that does not require a
            # plugin release, so it must be honoured before anything else.
            "enabled": True,
        },
        "description": "State-sync cadence and kill switch.",
    },
    "pets": {
        # Every pet the plugin recognises in chat, and the boss whose kill
        # count goes with it (None: a skilling, clue or minigame pet, whose
        # source utils/osrs_pets attributes). Plugin 6.1.15 reads this instead
        # of a built-in table, so a new pet needs a row here, not a release.
        "payload": {
            'Abyssal orphan': 'Abyssal Sire',
            'Abyssal protector': None,
            'Aggy': 'Mad Angel',
            'Baby chinchompa': None,
            'Baby mole': 'Giant Mole',
            'Baron': 'Duke Sucellus',
            'Beef': 'Brutus',
            'Beaver': None,
            'Bloodhound': None,
            'Bran': 'Royal Titans',
            'Butch': 'Vardorvis',
            'Callisto cub': 'Callisto',
            'Chompy chick': 'Chompy bird',
            'Dom': 'Doom of Mokhaiotl',
            'Giant squirrel': None,
            'Gull': 'Shellbane Gryphon',
            'Hellpuppy': 'Cerberus',
            'Herbi': 'Herbiboar',
            'Heron': None,
            'Huberte': 'The Hueycoatl',
            'Ikkle hydra': 'Alchemical Hydra',
            'Jal-nib-rek': 'TzKal-Zuk',
            'Kalphite princess': 'Kalphite Queen',
            "Lil' creator": 'Spoils of war',
            "Lil' zik": 'Theatre of Blood',
            "Lil'viathan": 'The Leviathan',
            'Little nightmare': 'Nightmare',
            'Maggot marquess': 'Maggot King',
            'Moxi': 'Amoxliatl',
            'Mr mcgroot': None,
            'Muphin': 'Phantom Muspah',
            'Nexling': 'Nex',
            'Nid': 'Araxxor',
            'Noon': 'Grotesque Guardians',
            'Olmlet': None,
            'Orion': 'Fractured Archive',
            'Pet chaos elemental': 'Chaos Elemental',
            'Pet dagannoth prime': 'Dagannoth Prime',
            'Pet dagannoth rex': 'Dagannoth Rex',
            'Pet dagannoth supreme': 'Dagannoth Supreme',
            'Pet dark core': 'Corporeal Beast',
            'Pet general graardor': 'General Graardor',
            "Pet k'ril tsutsaroth": "K'ril Tsutsaroth",
            'Pet kraken': 'Kraken',
            "Pet kree'arra": None,
            'Pet penance queen': None,
            'Pet smoke devil': 'Thermonuclear smoke devil',
            'Pet snakeling': 'Zulrah',
            'Pet zilyana': 'Commander Zilyana',
            'Phoenix': 'Wintertodt',
            'Prince black dragon': 'King Black Dragon',
            'Quetzin': None,
            'Rift guardian': None,
            'Rock golem': None,
            'Rocky': None,
            "Scorpia's offspring": 'Scorpia',
            'Scurry': 'Scurrius',
            'Skotos': 'Skotizo',
            'Smol heredit': 'Sol Heredit',
            'Smolcano': 'Zalcano',
            'Soup': None,
            'Sraracha': 'Sarachnis',
            'Tangleroot': None,
            'Tiny tempor': 'Tempoross',
            # ToA's kill count is split by mode, like Olmlet's CoX.
            "Tumeken's guardian": None,
            'Tzrek-jad': 'TzTok-Jad',
            'Venenatis spiderling': 'Venenatis',
            "Vet'ion jr.": "Vet'ion",
            'Vorki': 'Vorkath',
            'Wisp': 'The Whisperer',
            'Yami': 'Yama',
            'Youngllef': 'Gauntlet',
        },
        "description": "Pet names the plugin recognises, each with its kill-count source.",
    },
    "team_indicators": {
        "payload": {
            # Kill switch for the in-game event team badges (web103a). A
            # decoration that misbehaves — wrong badge, chat spam, a sprite
            # slot fight with another plugin — can be stopped for every client
            # in minutes here, instead of waiting out a Plugin Hub review.
            "enabled": True,
            # How long a client may hold a roster before refetching even if
            # roster_version never changed. Backstop against a client that
            # missed a version bump; the version gate is the real mechanism.
            "max_roster_age_minutes": 60,
        },
        "description": "Clan-chat event team indicators: kill switch and roster staleness bound.",
    },
}


def manifest_version(sections: Dict[str, Any]) -> str:
    """Content hash of the section payloads.

    Derived rather than stored so no writer can forget to bump it: any change to
    any payload changes the version, and an unchanged manifest always reports
    the same version even if rows were rewritten with identical content.
    """
    canonical = json.dumps(sections, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]


def _decode(row) -> Any:
    """Section payload, or None when the stored JSON is unreadable.

    A corrupt row must not take the whole manifest down: every other section is
    still useful, and a plugin that receives a manifest missing one section
    falls back to its built-in behaviour for that section alone.
    """
    try:
        return json.loads(row.payload)
    except (TypeError, ValueError):
        return None


def derived_quest_ids() -> list:
    """Every quest id in ``data/quests.json`` the game still uses, sorted.

    The list the plugin polls for quest state. ``data/quests.json`` follows
    RuneLite's master branch daily (``droptracker-quest-reference.timer``),
    which is ahead of the released client's ``Quest`` enum the plugin otherwise
    falls back to, so a new quest is polled days sooner and with no manifest
    build (ticket #574). Retired ids are left out: polling them would write
    rows the quest list then has to ignore. ``[]`` if the file is unreadable,
    which the plugin treats as "use the enum".
    """
    try:
        from utils.quests import quest_names, retired_quest_ids

        retired = retired_quest_ids()
        return sorted(i for i in quest_names() if i not in retired)
    except Exception:
        return []


#: Sections computed from a reference file instead of stored. A stored row
#: with a non-empty payload still wins (a deliberate override); an empty or
#: missing one is filled from here, so the section follows the file without a
#: manifest build. The version hash is over the result, so clients refetch
#: when the file changes.
DERIVED_SECTIONS = {
    "quest_ids": derived_quest_ids,
}


def assemble_sections(rows) -> Dict[str, Any]:
    """Section name -> payload, defaults filling anything absent or unreadable,
    and derived sections filling anything left empty."""
    sections: Dict[str, Any] = {
        key: spec["payload"] for key, spec in DEFAULT_SECTIONS.items()
    }
    for row in rows:
        decoded = _decode(row)
        if decoded is None:
            continue
        sections[row.key] = decoded
    for key, derive in DERIVED_SECTIONS.items():
        if not sections.get(key):
            sections[key] = derive()
    return sections


def client_sections(rows) -> Dict[str, Any]:
    """The assembled sections, narrowed to what clients are served.

    Split from ``manifest_payload`` so the filtering rule can be asserted on
    directly, and so a caller that wants the whole picture (an admin surface,
    say) can still have it from ``assemble_sections``.
    """
    sections = assemble_sections(rows)
    return {key: sections[key] for key in CLIENT_SECTIONS if key in sections}


def manifest_payload(rows) -> Dict[str, Any]:
    """The manifest document served to plugin clients.

    The version hashes only the sections actually served. That is what makes it
    a usable cache validator: re-running the collection log sync changes a
    server-only section, and hashing that too would churn every client's ETag
    over data no client can see.
    """
    sections = client_sections(rows)
    return {"version": manifest_version(sections), **sections}
