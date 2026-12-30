"""Per-type validation for event task writes (create / bulk create / patch).

Mirrors the constraints ``services/event_engine.py`` actually evaluates so a
task that saves is a task that can complete: unknown item/NPC names or missing
numeric goals are rejected with a 422 instead of silently creating a task the
engine will never match (the failure mode of the first-pass generic form).

Shared by ``routes/events.py`` (single create), ``routes/event_admin.py``
(bingo-designer bulk create + per-task PATCH). Pure DB lookups only — no
service imports (pytest conftest stubs ``services``).
"""
from __future__ import annotations

import json
import os

from db import ItemList, NpcList
from utils import duplicate_pets, partial_points, per_drop, task_repeat, vestige_rings
from utils.task_progress import DISTINCT_ITEM_KINDS
from web_api.common import abort_problem
from web_api.routes.npc_source_aliases import expand_source_names

# Hosts a loot_sweep group image may come from — our own upload CDN + site.
# Arbitrary external URLs are rejected (admins can only point at images we host).
_ALLOWED_IMAGE_HOSTS = (
    os.getenv("B2_CDN_BASE_URL", "https://videos.droptracker.io").rstrip("/"),
    "https://www.droptracker.io",
    "https://droptracker.io",
)


def _validated_image_url(raw) -> str | None:
    """A safe image URL for a loot_sweep group (uploaded CDN URL or a relative
    path on our domain), or None. 422 on an external/garbage URL."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        abort_problem(422, "Invalid config", "Group image_url must be a string URL.")
    url = raw.strip()
    if not url:
        return None
    if len(url) > 255:
        abort_problem(422, "Invalid config", "Group image_url is too long.")
    if url.startswith("/") or any(url.startswith(h + "/") for h in _ALLOWED_IMAGE_HOSTS):
        return url
    abort_problem(422, "Invalid image",
                  "Group images must be uploaded through DropTracker (external URLs aren't allowed).")

# Canonical OSRS skill names as RuneLite reports them in experience payloads.
OSRS_SKILLS = (
    "Attack", "Strength", "Defence", "Ranged", "Prayer", "Magic",
    "Runecraft", "Hitpoints", "Crafting", "Mining", "Smithing", "Fishing",
    "Cooking", "Firemaking", "Woodcutting", "Agility", "Herblore",
    "Thieving", "Fletching", "Slayer", "Farming", "Construction", "Hunter",
    "Sailing",
)
_SKILL_BY_NORM = {s.lower(): s for s in OSRS_SKILLS}

# Item-collection config kinds the engine understands (any_of/all_of via the
# generic items map, any_of_distinct counting each listed item once toward an
# "any N different" goal, point_collection weighting, assembly best-effort,
# groups combining all-of/any-of sub-requirements, any_path completing on
# whichever alternative requirement set finishes first).
ITEM_CONFIG_KINDS = ("any_of", "any_of_distinct", "all_of", "point_collection",
                     "assembly", "groups", "any_path")

MAX_CONFIG_ITEMS = 250
MAX_CONFIG_GROUPS = 10
# Abuse backstop only — real path counts are bounded by MAX_CONFIG_ITEMS
# across the whole task ("one set of each Barrows brother's gear" = 6 paths).
MAX_CONFIG_PATHS = 20
# Ceiling for any task goal without a tighter bound of its own. web_event_tasks
# .target_value is BIGINT (web69a), so the real limit is the JS-safe integer —
# the web UI carries goals as JS numbers and would lose precision past this.
# Comfortably clears the largest legitimate goals (multi-billion GP loot_value
# targets); goals with a real-world cap of their own pass an explicit `hi`.
MAX_TARGET_VALUE = 2**53 - 1
# point_collection per-item weight ceiling (same bound as loot_sweep items).
MAX_ITEM_POINTS = 1_000_000
# Task payout ceiling. Unlike target_value, web_event_tasks.points stays INT —
# no event scores in the billions — so this must stay under signed-INT max or
# the INSERT 500s on MySQL 1264 instead of returning a 422.
MAX_TASK_POINTS = 1_000_000_000
# Serialized config ceiling — safely under the web_event_tasks.config TEXT
# column's 65535-byte limit so an oversized item list / source-NPC map is
# rejected with a 422 rather than truncating or 500-ing on save.
MAX_CONFIG_BYTES = 60000
# kc_target may list several NPCs ("kill 50 of any Dagannoth King") via
# config.npcs — a kill of ANY listed NPC advances the one shared counter.
MAX_KC_NPCS = 10
# slayer_target: how many completed tasks one goal may ask for. Nobody
# completes more in an event; the bound keeps a typo from creating a goal no
# board can show as anything but 0%.
MAX_SLAYER_TASK_COUNT = 5000

# SOTW/BOTW competition config bounds — mirror services/competition.py (this
# module keeps its no-service-imports rule, so the numbers live twice; the
# unit tests assert they agree).
COMP_MAX_NPCS = 10
COMP_MAX_BONUS_RULES = 12
COMP_MIN_BONUS_POINTS = 1
COMP_MAX_BONUS_POINTS = 10_000_000
COMP_DROP_SCORING_MODES = ("every", "distinct")
COMP_MAX_AWARDS_PER_PLAYER = 100
COMP_MIN_GAINED_PER_POINT = 1
COMP_MAX_GAINED_PER_POINT = 1_000_000_000
COMP_MIN_TIME_THRESHOLD_MS = 600
COMP_MAX_TIME_THRESHOLD_MS = 6 * 60 * 60 * 1000
COMP_RANKING_MODES = ("gained", "points")
COMP_FORMATS = ("individual", "teams")
COMP_TEAM_SCORING_MODES = ("total", "average")
COMP_BONUS_RULE_TYPES = ("pet", "time_under", "task", "milestone", "party",
                         "learner")
# Group content (services/competition.py ``party``): the gate, who counts as
# a mate, and the kill rules that pay per mate / for a learner in the kill.
COMP_PARTY_REQUIRE_MODES = ("off", "any", "all")
COMP_PARTY_MATE_SCOPES = ("clan", "team")
COMP_MAX_PARTY_MATES = 99
COMP_KILL_RULE_SCALINGS = ("add", "multiply")
COMP_MAX_BONUS_PCT = 10_000
COMP_MAX_LEARNER_KC = 100_000
# "Every other player is a clanmate" needs the full party list, and only the
# raids give one (the plugin reads the raid's own roster; elsewhere it is a
# scan of whoever happens to stand nearby). Mirrors services/split_observer.
COMP_FULL_ROSTER_SOURCES = ("theatre of blood", "tombs of amascut",
                            "chambers of xeric")
# Task types a ``task`` bonus rule may embed. kc_target/xp_target are absent on
# purpose: the race already scores those kills and that XP, and their matcher
# modes feed the shared KC-watermark / XP-baseline folds, so embedding one
# would corrupt ``gained`` itself. "Every N kills" is a ``milestone`` rule.
COMP_BONUS_TASK_TYPES = ("item_collection", "loot_value", "pb_target",
                         "pet_collection", "skill_target", "ca_target")
# …and what a SKILL race may embed. There is no item-to-skill dataset anywhere
# in the codebase, so a drop-based bonus on a Skill of the Week could only ever
# mean "from anywhere" — which is not a skill race. A pet and a level are the
# two things genuinely scopable to one skill; everything else is a milestone.
COMP_SOTW_BONUS_TASK_TYPES = ("pet_collection", "skill_target")
# Mirrors utils.task_progress.PROGRESS_KINDS.
COMP_PROGRESS_KINDS = ("count", "distinct", "groups", "any_path", "points")
COMP_REPEATABLE_PROGRESS_KINDS = ("count", "points")
# Embedded types whose match condition is a persistent STATE, not an event:
# skill_target matches on every experience envelope once the level is reached,
# so a cap above 1 would pay again on the next XP drop. Mirrors
# services.competition.SINGLE_AWARD_TASK_TYPES.
COMP_SINGLE_AWARD_TASK_TYPES = ("skill_target",)
COMP_MAX_RULE_NEED = 1_000_000_000
COMP_MIN_MILESTONE_STEP = 1
COMP_MAX_MILESTONE_STEP = 1_000_000_000

# Combat achievements: the resolved allow-list a ca_target stores. Ten raced
# bosses at ~29 tasks each is the realistic ceiling; the cap is generous
# because MAX_CONFIG_BYTES is the real limit and gives a better error.
MAX_CA_TASK_NAMES = 400
# item_collection tasks may optionally restrict which NPC(s) an item must drop
# from: config.source_npcs (single-item) / config.item_npcs (per-item map). The
# picker seeds the restriction with EVERY known wiki drop source of the item
# (the configurator then prunes), so this cap must clear the item-page source
# limit (db/item_sources.py SOURCES_LIMIT) or seeding a high-source item
# would 422 on save.
MAX_SOURCE_NPCS = 1000

# Loot Sweep (loot_sweep kind) config bounds — v2 (nested groups). Kept in sync
# with services/loot_sweep.py, which can't be imported here (this module's
# pytest conftest stubs the whole ``services`` package, so a real import fails).
LOOT_SWEEP_DECAY_MODES = ("linear", "geometric")
LOOT_SWEEP_DEFAULT_DECAY_PERCENT = 20
LOOT_SWEEP_DEFAULT_AWARDS_PER_TIER = 1
LOOT_SWEEP_DEFAULT_TIERS = 5
# A set/section completion scores like a decaying item (full, then 80%, 60% …),
# so by default it pays over the decay-tier count of completions rather than
# once. Must match services.loot_sweep.DEFAULT_{GROUP,SET}_BONUS_MAX.
LOOT_SWEEP_DEFAULT_BONUS_MAX = LOOT_SWEEP_DEFAULT_TIERS
LOOT_SWEEP_MAX_GROUPS = 40
LOOT_SWEEP_MAX_ITEMS = 400          # across the whole task
LOOT_SWEEP_MAX_AWARDS_PER_TIER = 20
LOOT_SWEEP_MAX_TOTAL_AWARDS = 200
LOOT_SWEEP_MAX_MATCH_NAMES = 10   # extra "also counts as" names per entry
LOOT_SWEEP_MAX_REQUIRED = 100     # receipts a group can demand of one entry
LOOT_SWEEP_MAX_NPCS = 30
LOOT_SWEEP_MAX_ITEM_POINTS = 1_000_000
LOOT_SWEEP_MAX_BONUS_POINTS = 10_000_000
LOOT_SWEEP_MAX_BONUS_MAX = 100
# XP / KC entries: every ``per`` XP or kills is one receipt. Must match
# services.loot_sweep.METRIC_SOURCES / MAX_METRIC_PER.
LOOT_SWEEP_METRIC_SOURCES = ("xp", "kc")
LOOT_SWEEP_MAX_METRIC_PER = 1_000_000_000

# any_path progress is tracked as a percentage of the closest-to-done path
# (paths differ in size, so a raw item count would be meaningless).
ANY_PATH_THRESHOLD = 100

# Metric alternatives an any_path path may be instead of an item checklist
# ("boss pet OR 5,000 GWD kills"). Kept in sync with
# services.event_engine.PATH_METRICS, which can't be imported here (the unit
# conftest stubs the whole ``services`` package).
PATH_METRICS = ("kc", "loot_value")

# pb_target completion requirements (config {"mode", "need"}): beat the time
# N times / N unique players each beat it / every rostered team member beats
# it. Mirrors services.event_engine.PB_COMPLETION_MODES (same import caveat).
PB_COMPLETION_MODES = ("times", "unique_players", "whole_team")
MAX_PB_NEED = 500

# Non-semantic config keys preserved verbatim across validation (the bingo
# designer's auto-created marker — see event_admin._BINGO_AUTO_KEY).
# ``conquest_auto`` (web120a) marks tasks the Conquest designer created for a
# tile, so a later map save can garbage-collect the ones it dropped.
_PASSTHROUGH_KEYS = ("bingo_auto", "conquest_auto")

# Per-task progress-notification override (``config.progress_notify``) —
# replaces the event/team ``task_progress`` verbosity for this one task, on
# BOTH the Discord messages and the in-game plugin notifications. Absent =
# inherit. Mirrors services.event_notifications.TASK_PROGRESS_MODES (same
# conftest import caveat as the other mirrored tuples above).
PROGRESS_NOTIFY_MODES = ("off", "milestones", "all")


def _canonical_item(s, name: str) -> str | None:
    # An event-only name for an item whose in-game name is shared with a
    # different item (utils/event_item_names.py) is not in the catalog.
    from utils.event_item_names import canonical_event_name

    listed = canonical_event_name(name)
    if listed:
        return listed
    row = (
        s.query(ItemList.item_name)
        .filter(ItemList.item_name == (name or "").strip())
        .first()
    )
    return row[0] if row else None


def _canonical_item_with_id(s, name: str) -> tuple[str | None, int | None]:
    """Canonical item name + game id (for config icon refs), or (None, None)."""
    from utils.event_item_names import canonical_event_name, ids_for_event_name

    listed = canonical_event_name(name)
    if listed:
        return listed, ids_for_event_name(listed)[0]
    row = (
        s.query(ItemList.item_name, ItemList.item_id)
        .filter(ItemList.item_name == (name or "").strip())
        .first()
    )
    return (row[0], row[1]) if row else (None, None)


def _clamp_int(value, *, default: int, lo: int, hi: int) -> int:
    """Coerce to int and clamp to [lo, hi]; ``default`` when absent/garbage."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)
        except (TypeError, ValueError):
            return default
    return min(max(value, lo), hi)


def _canonical_npc(s, name: str) -> str | None:
    row = (
        s.query(NpcList.npc_name)
        .filter(NpcList.npc_name == (name or "").strip())
        .first()
    )
    return row[0] if row else None


def _reject_shallow_doom_kc(names, prefix: str = "") -> None:
    """422 for a kill count asked of a Doom delve level shallower than 8.

    Doom's kill count is deep delves completed (level 8 and each deeper level
    cleared), and levels 8 and 8+ fold onto the boss in ``expand_source_names``.
    Levels 1 to 7 never add to it, so a kill count on one could never move."""
    from web_api.routes.npc_source_aliases import DOOM_FIRST_KC_LEVEL, doom_level

    if any((doom_level(n) or DOOM_FIRST_KC_LEVEL) < DOOM_FIRST_KC_LEVEL for n in names or ()):
        abort_problem(
            422, "Not a kill count",
            prefix + "Doom of Mokhaiotl's kill count only goes up for delve level 8 and "
            "deeper, one per level cleared, so levels 1 to 7 can't be counted as kills. "
            "Pick Doom of Mokhaiotl to count those, or use a personal best task for a "
            "single level.")


def _validated_source_npcs(s, raw) -> list[str]:
    """Canonicalize a source-NPC restriction list (``config.source_npcs`` or one
    value of ``config.item_npcs``); 422 on unknown names. ``None`` -> ``[]``.

    Mirrors the ``loot_value`` / ``kc_target`` NPC validators — the field name
    ``source_npcs`` matches what ``services.event_engine`` already reads for
    loot_value."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        abort_problem(422, "Invalid config",
                      "A source-NPC restriction must be an array of NPC names.")
    if not raw:
        return []  # empty selection = unrestricted (the restriction is opt-in)
    if len(raw) > MAX_SOURCE_NPCS:
        abort_problem(422, "Invalid config", f"At most {MAX_SOURCE_NPCS} source NPCs.")
    out, unknown = [], []
    for n in raw:
        # A display alias ("Wintertodt") expands to the real recorded source
        # names, so stored configs only ever hold names drops actually carry.
        for real in expand_source_names(str(n)):
            canonical = _canonical_npc(s, real)
            if not canonical:
                unknown.append(str(real).strip() or "(empty)")
            elif canonical not in out:
                out.append(canonical)
    if unknown:
        abort_problem(
            422, "Unknown NPC(s)",
            "Not found in the NPC database (exact in-game names required): "
            + ", ".join(sorted(set(unknown))[:10]),
        )
    return out


def _validated_slayer_target(s, target: str, tv, config: dict | None) -> tuple:
    """Validate a ``slayer_target`` task: ``(target, target_value, config)``.

    A slayer envelope carries the assignment name and the RAW id of the master
    that gave it. The config decides which masters count, and it is written
    here in exactly one of two shapes so the matcher never has to guess:

    - ``masters``: a non-empty allow-list ("10 tasks from Duradel"), or
    - ``exclude_masters``: a deny-list, defaulting to the streak-reset masters
      (Turael/Aya, Spria) — "Turael skipping" is the way to shed tasks in
      seconds, and counting those would make any task-count goal trivially
      farmable. An explicit empty list means every master counts.

    Names and ids are both accepted on input; ids are what is stored, so a
    registry correction (utils/slayer_masters.py) never invalidates a saved
    task. ``target`` / ``config.tasks`` optionally pin the assignment names
    ("5 Abyssal demon tasks"); ``boss_only`` keeps boss tasks only.
    """
    from utils.slayer_masters import (DEFAULT_EXCLUDED_MASTER_IDS,
                                      normalize_master_ids, normalize_task_names)

    config = config or {}
    tv = _require_target_value(tv if tv is not None else 1, what="Number of tasks",
                               hi=MAX_SLAYER_TASK_COUNT)

    raw_masters = config.get("masters")
    raw_excluded = config.get("exclude_masters")
    for key, raw in (("masters", raw_masters), ("exclude_masters", raw_excluded)):
        if raw is not None and not isinstance(raw, list):
            abort_problem(422, "Invalid config",
                          f"'{key}' must be an array of slayer master names or ids.")
    if raw_masters and raw_excluded:
        abort_problem(422, "Invalid config",
                      "Provide either 'masters' (only these count) or "
                      "'exclude_masters' (all but these), not both.")

    out: dict = {}
    resolved_masters = None
    try:
        if raw_masters:
            resolved_masters = ("masters", normalize_master_ids(raw_masters))
        elif raw_excluded is None:
            resolved_masters = ("exclude_masters", sorted(DEFAULT_EXCLUDED_MASTER_IDS))
        else:
            resolved_masters = ("exclude_masters", normalize_master_ids(raw_excluded))
    except ValueError as exc:
        abort_problem(422, "Unknown slayer master", str(exc))
    out[resolved_masters[0]] = resolved_masters[1]

    raw_tasks = config.get("tasks")
    if raw_tasks is not None and not isinstance(raw_tasks, list):
        abort_problem(422, "Invalid config", "'tasks' must be an array of slayer assignment names.")
    names = ([target] if target else []) + [str(n) for n in (raw_tasks or [])]
    if names:
        resolved_tasks = None
        try:
            resolved_tasks = normalize_task_names(names)
        except ValueError as exc:
            abort_problem(422, "Unknown slayer task", str(exc))
        out["tasks"] = resolved_tasks
    if config.get("boss_only"):
        out["boss_only"] = True
    return "", tv, out


def _validated_ca_target(s, target: str, tv, config: dict | None) -> tuple:
    """Validate a ``ca_target`` task: ``(target, target_value, config)``.

    A combat achievement envelope carries only ``task_name`` and ``tier`` — no
    NPC — so "a Hard CA at Zulrah" can only be enforced by resolving the task
    NAMES at authoring time and storing them. The registry
    (``combat_achievement_tasks``, extracted from the game cache) carries
    ``monster`` and ``tier`` per task, which is what makes that resolution
    possible; ``utils.ca_tasks`` does the lookup.

    An unreadable registry 422s rather than storing an empty allow-list: the
    matcher treats "no list" as "credit nothing", and a task that silently
    counts nothing all event is worse than a save that fails loudly.
    """
    from utils.ca_tasks import (CA_TIERS, catalog_index, task_key,
                                tasks_for_monsters)

    config = config or {}
    index = catalog_index(s)
    if not index:
        abort_problem(
            503, "Achievement registry unavailable",
            "The combat achievement registry hasn't been built yet, so tasks "
            "can't be validated. Run scripts/build_manifest.py and try again.")

    if target:
        canonical = index.get(task_key(target))
        if not canonical:
            abort_problem(
                422, "Unknown combat achievement",
                f"'{target}' is not a known combat achievement task name.")
        return canonical, _require_target_value(
            tv if tv is not None else 1, what="Quantity"), None

    tiers_raw = config.get("tiers")
    tiers: list[str] = []
    if tiers_raw is not None:
        if not isinstance(tiers_raw, list) or not tiers_raw:
            abort_problem(422, "Invalid config",
                          "'tiers' must be a non-empty array of tier names.")
        by_norm = {t.lower(): t for t in CA_TIERS}
        for t in tiers_raw:
            canonical = by_norm.get(str(t).strip().lower())
            if not canonical:
                abort_problem(422, "Invalid config",
                              f"'{t}' is not a combat achievement tier. "
                              f"Valid: {list(CA_TIERS)}.")
            if canonical not in tiers:
                tiers.append(canonical)

    names: list[str] = []
    monsters: list[str] = []
    raw_monsters = config.get("monsters")
    if raw_monsters:
        if not isinstance(raw_monsters, list):
            abort_problem(422, "Invalid config",
                          "'monsters' must be an array of names.")
        monsters = [str(m).strip() for m in raw_monsters if str(m).strip()]
        names = tasks_for_monsters(s, monsters, tiers)
        if not names:
            abort_problem(
                422, "No matching achievements",
                "No combat achievements match those bosses"
                + (f" at {', '.join(tiers)} tier" if tiers else "")
                + ". Check the boss name against the achievement list.")
    raw_names = config.get("task_names")
    if raw_names:
        if not isinstance(raw_names, list):
            abort_problem(422, "Invalid config",
                          "'task_names' must be an array of task names.")
        unknown: list[str] = []
        explicit: list[str] = []
        for n in raw_names:
            canonical = index.get(task_key(n))
            if not canonical:
                unknown.append(str(n).strip() or "(empty)")
            elif canonical not in explicit:
                explicit.append(canonical)
        if unknown:
            abort_problem(
                422, "Unknown combat achievement(s)",
                "Not in the achievement registry: "
                + ", ".join(sorted(set(unknown))[:10]))
        # An explicit list NARROWS a monster selection rather than adding to
        # it, so the boss scoping a caller injected can't be widened by also
        # naming tasks — the same rule the item source restriction follows.
        names = [n for n in names if n in explicit] if names else explicit
        if not names:
            abort_problem(422, "Invalid config",
                          "None of those achievements belong to the selected bosses.")
    if not names:
        abort_problem(
            422, "Missing achievements",
            "Pick the bosses (or the exact achievements) this task counts.")
    if len(names) > MAX_CA_TASK_NAMES:
        abort_problem(422, "Too many achievements",
                      f"At most {MAX_CA_TASK_NAMES} combat achievements per task.")
    out: dict = {"task_names": sorted(names)}
    if monsters:
        out["monsters"] = monsters
    if tiers:
        out["tiers"] = tiers
    return "", _require_target_value(tv if tv is not None else 1,
                                     what="Achievements to complete",
                                     hi=len(names)), out


def _config_item_name_set(config: dict) -> set[str]:
    """Lower-cased set of every item name a normalized item_collection config
    references (flat ``items``, ``groups[].items``, ``paths[].groups[].items``,
    or a points path's flat ``paths[].items``).
    Used to keep an ``item_npcs`` map from naming items outside the task."""
    return set(_config_item_names(config))


def _config_item_names(config: dict) -> dict[str, str]:
    """``{lower-cased name: name as stored}`` for every item a normalized
    item_collection config references (see :func:`_config_item_name_set`)."""
    names: dict[str, str] = {}

    def _name_of(it):
        if isinstance(it, str):
            return it
        if isinstance(it, dict):
            return it.get("item_name") or it.get("name")
        return None

    def _add(items):
        for it in (items or []):
            n = _name_of(it)
            if n:
                names.setdefault(str(n).lower(), str(n))

    _add(config.get("items"))
    groups = list(config.get("groups") or [])
    for path in (config.get("paths") or []):
        if isinstance(path, dict):
            groups.extend(path.get("groups") or [])
            _add(path.get("items"))  # points path: flat weighted item list
    for group in groups:
        if isinstance(group, dict):
            _add(group.get("items"))
    return names


def _validated_item_npcs(s, raw, allowed_items: set[str]) -> dict:
    """Validate a ``config.item_npcs`` map (``{item_name: [npc, ...]}``) used by
    multi-item item_collection tasks to restrict individual items to specific
    drop sources. Each key must canonicalize to a known item, each value is a
    validated source-NPC list. Entries whose item isn't in the task's list are
    dropped (keeps the form forgiving); unknown item names / NPC names 422.
    Returns a canonical ``{item_name: [npc, ...]}`` with only non-empty entries."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        abort_problem(422, "Invalid config",
                      "'item_npcs' must be an object mapping item name to a list of NPC names.")
    if len(raw) > MAX_CONFIG_ITEMS:
        abort_problem(422, "Invalid config", f"At most {MAX_CONFIG_ITEMS} source-restricted items.")
    out: dict = {}
    unknown_items: list[str] = []
    for iname, npcs in raw.items():
        canonical = _canonical_item(s, str(iname))
        if not canonical:
            unknown_items.append(str(iname).strip() or "(empty)")
            continue
        if canonical.lower() not in allowed_items:
            continue
        validated = _validated_source_npcs(s, npcs)
        if validated:
            out[canonical] = validated
    if unknown_items:
        abort_problem(
            422, "Unknown item(s)",
            "A source restriction names an item not in the item database: "
            + ", ".join(sorted(set(unknown_items))[:10]),
        )
    return out


def _pet_name_request_set(raw) -> set[str]:
    """Lower-cased names the client flagged as pets (``config.pet_items``);
    422 on a malformed value. Names not actually present in the item list are
    simply ignored downstream (forgiving, like ``item_npcs``)."""
    if raw is None:
        return set()
    if not isinstance(raw, list) or not all(isinstance(n, str) for n in raw):
        abort_problem(422, "Invalid config", "'pet_items' must be an array of pet names.")
    if len(raw) > MAX_CONFIG_ITEMS:
        abort_problem(422, "Invalid config", f"At most {MAX_CONFIG_ITEMS} pet items.")
    return {n.strip().lower() for n in raw if n.strip()}


def _require_target_value(tv, *, what: str, lo: int = 1, hi: int | None = None) -> int:
    """Coerce-check a task goal, 422 on anything out of range.

    Goals with no bound of their own still get ``MAX_TARGET_VALUE``: the column
    is BIGINT (web69a) but the web UI round-trips these as JS numbers, so
    anything past 2**53-1 would silently lose precision. Before web69a there was
    no ceiling at all and an over-INT goal (e.g. a 5B GP ``loot_value``) reached
    MySQL as an unhandled 1264 — a 500 instead of this message.
    """
    ceiling = MAX_TARGET_VALUE if hi is None else hi
    if not isinstance(tv, int) or isinstance(tv, bool) or tv < lo or tv > ceiling:
        abort_problem(
            422,
            "Invalid target value",
            f"{what} must be an integer between {lo:,} and {ceiling:,}.",
        )
    return tv


def _min_value_keys(config: dict | None, *, what: str) -> dict:
    """The validated ``min_value`` (+ optional ``min_value_strict``) of a
    cumulative-GP scope, as the keys ``services/event_engine`` reads — empty
    when unset (0/absent), which is the no-threshold behaviour every existing
    task keeps.

    A cumulative-GP tile counts every drop, so without a floor a "10B GP" task
    queues bones and ashes for review one by one (t58). Under the threshold a
    drop still counts toward the total; it just auto-applies instead of
    queueing (``min_value_strict`` opts into not counting it at all).
    """
    cfg = config or {}
    raw = cfg.get("min_value")
    if raw is None or raw == "" or raw == 0:
        return {}
    keys = {"min_value": _require_target_value(raw, what=what)}
    if cfg.get("min_value_strict"):
        keys["min_value_strict"] = True
    return keys


def _parse_config(raw) -> dict | None:
    """Accept a dict or JSON string; None when absent; 422 on garbage."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            abort_problem(422, "Invalid config", "Task config must be valid JSON.")
        if not isinstance(parsed, dict):
            abort_problem(422, "Invalid config", "Task config must be a JSON object.")
        return parsed
    abort_problem(422, "Invalid config", "Task config must be a JSON object or string.")


def _validated_item_entries(s, items, *, with_points: bool,
                            pet_names: set[str] | None = None,
                            found_pets: dict | None = None) -> list[dict]:
    """Canonicalize one item list. Names the client flagged as pets
    (``pet_names``, lower-cased) validate against the pet taxonomy instead of
    the item DB; each resolved pet lands in ``found_pets`` (lower -> canonical)
    so the caller can rebuild a canonical ``config.pet_items``."""
    if not isinstance(items, list) or not items:
        abort_problem(422, "Invalid config", "Item list config requires a non-empty 'items' array.")
    if len(items) > MAX_CONFIG_ITEMS:
        abort_problem(422, "Invalid config", f"At most {MAX_CONFIG_ITEMS} items per task.")
    from utils.osrs_pets import canonical_pet_name

    out, unknown, unknown_pets = [], [], []
    for it in items:
        if isinstance(it, str):
            name, entry = it, {}
        elif isinstance(it, dict):
            name = it.get("item_name") or it.get("name") or ""
            entry = it
        else:
            abort_problem(422, "Invalid config", "Each config item must be a name or object.")
        if pet_names and str(name).strip().lower() in pet_names:
            canonical = canonical_pet_name(name)
            if not canonical:
                unknown_pets.append(str(name).strip() or "(empty)")
                continue
            if found_pets is not None:
                found_pets[canonical.lower()] = canonical
        else:
            canonical = _canonical_item(s, name)
        if not canonical:
            unknown.append(str(name).strip() or "(empty)")
            continue
        row = {"item_name": canonical}
        if with_points:
            # Whole-number weights only (mirrors _validated_ls_item): the UI
            # used to allow decimals, so round anything historical/stale up
            # into an int ≥ 1.
            try:
                pts = int(round(float(entry.get("points") or 1)))
            except (TypeError, ValueError):
                pts = 1
            row["points"] = min(max(pts, 1), MAX_ITEM_POINTS)
        out.append(row)
    if unknown_pets:
        abort_problem(
            422, "Unknown pet(s)",
            "Not a known OSRS pet: " + ", ".join(sorted(set(unknown_pets))[:10]),
        )
    if unknown:
        abort_problem(
            422,
            "Unknown item(s)",
            "Not found in the item database (exact in-game names required): "
            + ", ".join(sorted(set(unknown))[:10]),
        )
    return out


def _validated_groups(s, groups, *, pet_names: set[str] | None = None,
                      found_pets: dict | None = None) -> tuple[list[dict], int]:
    """Validate a ``kind: "groups"`` config: every group is its own all-of,
    any-of or any-of-distinct item requirement, and the task completes when all groups are
    satisfied (e.g. a godsword: ALL three shards + ANY one hilt).

    Returns ``(normalized groups, total target_value)`` where each group is
    ``{"mode", "items", "need"}`` — need is len(items) for all_of, the
    requested count (default 1) for any_of / any_of_distinct (the latter
    capped at len(items), since each item counts once).
    """
    if not isinstance(groups, list) or not groups:
        abort_problem(422, "Invalid config", "Grouped config requires a non-empty 'groups' array.")
    if len(groups) > MAX_CONFIG_GROUPS:
        abort_problem(422, "Invalid config", f"At most {MAX_CONFIG_GROUPS} requirement groups per task.")
    out: list[dict] = []
    seen: dict[str, int] = {}
    total_items = 0
    total_need = 0
    for gi, group in enumerate(groups, start=1):
        if not isinstance(group, dict):
            abort_problem(422, "Invalid config", "Each requirement group must be an object.")
        mode = group.get("mode")
        if mode not in ("all_of", "any_of", "any_of_distinct"):
            abort_problem(422, "Invalid config",
                          f"Group {gi}: mode must be 'all_of', 'any_of' or 'any_of_distinct'.")
        entries = _validated_item_entries(s, group.get("items"), with_points=False,
                                          pet_names=pet_names, found_pets=found_pets)
        names = [e["item_name"] for e in entries]
        for name in names:
            key = name.lower()
            if key in seen:
                abort_problem(
                    422, "Invalid config",
                    f"'{name}' appears in more than one requirement group — an item "
                    "can only count toward one group.",
                )
            seen[key] = gi
        total_items += len(names)
        if total_items > MAX_CONFIG_ITEMS:
            abort_problem(422, "Invalid config", f"At most {MAX_CONFIG_ITEMS} items per task.")
        if mode == "any_of":
            # Quantities fold, so 'need' may legitimately exceed the list
            # length (e.g. any 500 javelins across the javelin types).
            need = _require_target_value(group.get("need", 1), what=f"Group {gi} 'need'")
            out.append({"mode": "any_of", "items": names, "need": need})
            total_need += need
        elif mode == "any_of_distinct":
            # Each listed item counts once, so the goal can't exceed the list
            # ("any 10 different Barrows items", suggestion #216).
            need = _require_target_value(group.get("need", 1), what=f"Group {gi} 'need'")
            if need > len(names):
                abort_problem(
                    422, "Invalid config",
                    f"Group {gi}: needs {need} different items but only lists "
                    f"{len(names)}. Each item counts once.",
                )
            out.append({"mode": "any_of_distinct", "items": names, "need": need})
            total_need += need
        else:
            out.append({"mode": "all_of", "items": names, "need": len(names)})
            total_need += len(names)
    return out, total_need


def _validated_metric_path(s, path: dict, pi: int) -> dict:
    """Validate one METRIC path of an any_path config: a KC or loot-value
    alternative to an item checklist ("boss pet OR 5,000 GWD kills").

    ``kc`` needs at least one NPC (a kill of any listed NPC counts, kc_target
    semantics) and a kill-count ``need``; ``loot_value`` folds drop GP toward
    a GP ``need``, optionally restricted to source NPCs and to a per-drop
    ``min_value`` review floor.
    """
    metric = path.get("metric")
    npcs_raw = path.get("npcs")
    if isinstance(npcs_raw, str):
        npcs_raw = [npcs_raw]
    if npcs_raw is not None and not isinstance(npcs_raw, list):
        abort_problem(422, "Invalid config", f"Path {pi}: 'npcs' must be a list of NPC names.")
    if metric == "kc":
        if not npcs_raw:
            abort_problem(422, "Invalid config",
                          f"Path {pi}: a kill-count path needs at least one NPC.")
        if len(npcs_raw) > MAX_KC_NPCS:
            abort_problem(422, "Invalid config",
                          f"Path {pi}: at most {MAX_KC_NPCS} NPCs per kill-count path.")
        need = _require_target_value(path.get("need"), what=f"Path {pi} kill count")
        _reject_shallow_doom_kc(npcs_raw, prefix=f"Path {pi}: ")
    elif metric == "loot_value":
        if npcs_raw is not None and len(npcs_raw) > MAX_SOURCE_NPCS:
            abort_problem(422, "Invalid config",
                          f"Path {pi}: at most {MAX_SOURCE_NPCS} source NPCs.")
        need = _require_target_value(path.get("need"), what=f"Path {pi} GP goal")
    else:
        abort_problem(422, "Invalid config",
                      f"Path {pi}: metric must be one of {list(PATH_METRICS)}.")
    canonical_npcs, unknown = [], []
    for name in (npcs_raw or []):
        # Source aliases ("Wintertodt") expand to the recorded drop-source
        # names, mirroring the kc_target / loot_value validators.
        for real in expand_source_names(str(name)):
            canonical = _canonical_npc(s, real)
            if not canonical:
                unknown.append(str(real).strip() or "(empty)")
            elif canonical not in canonical_npcs:
                canonical_npcs.append(canonical)
    if unknown:
        abort_problem(
            422, "Unknown NPC(s)",
            "Not found in the NPC database (exact in-game names required): "
            + ", ".join(sorted(set(unknown))[:10]),
        )
    norm: dict = {"metric": metric, "need": need}
    if canonical_npcs:
        norm["npcs"] = canonical_npcs
    if metric == "loot_value":
        norm.update(_min_value_keys(path, what=f"Path {pi} minimum drop value"))
    label = path.get("label")
    if isinstance(label, str) and label.strip():
        norm["label"] = label.strip()[:80]
    return norm


def _validated_points_path(s, path: dict, pi: int, *,
                           pet_names: set[str] | None = None,
                           found_pets: dict | None = None) -> dict:
    """Validate one POINTS path of an any_path config: the ``point_collection``
    mode as an either-or branch — a flat weighted item list raced toward a
    points ``need`` ("Full set OR 500 pts of listed items"). Each item carries
    a whole-number weight (``MAX_ITEM_POINTS`` ceiling); the path completes
    when the team's weighted total reaches the goal.
    """
    entries = _validated_item_entries(s, path.get("items"), with_points=True,
                                      pet_names=pet_names, found_pets=found_pets)
    need = _require_target_value(path.get("need"), what=f"Path {pi} points goal")
    norm: dict = {"kind": "points", "items": entries, "need": need}
    label = path.get("label")
    if isinstance(label, str) and label.strip():
        norm["label"] = label.strip()[:80]
    return norm


def _validated_paths(s, paths, *, pet_names: set[str] | None = None,
                     found_pets: dict | None = None) -> tuple[list[dict], int]:
    """Validate a ``kind: "any_path"`` config: each path is its own
    groups-style requirement set — or a METRIC goal (``metric: "kc"`` /
    ``"loot_value"``) or a POINTS goal (``kind: "points"``, a weighted item
    race) — and the task completes when ANY path is satisfied.
    "Dryness protection" tasks (suggestion #52): the full Justiciar set OR
    any 5 Justiciar items; or "Godwars boss pet OR 5,000 Godwars kills"; or
    "Full set OR 500 pts of listed items".

    Items may repeat across paths (the same drop advances every path that
    lists it) but not within one path (enforced per-path by
    :func:`_validated_groups`). Returns ``(normalized paths, target_value)``
    with the threshold pinned to :data:`ANY_PATH_THRESHOLD` because progress
    is a percentage of the closest path, not an item count.
    """
    if not isinstance(paths, list) or len(paths) < 2:
        abort_problem(422, "Invalid config",
                      "Either-or config requires at least two paths.")
    if len(paths) > MAX_CONFIG_PATHS:
        abort_problem(422, "Invalid config",
                      f"At most {MAX_CONFIG_PATHS} paths per task.")
    out: list[dict] = []
    total_items = 0
    for pi, path in enumerate(paths, start=1):
        if not isinstance(path, dict):
            abort_problem(422, "Invalid config", f"Path {pi} must be an object.")
        if path.get("metric") is not None:
            out.append(_validated_metric_path(s, path, pi))
            continue
        if path.get("kind") == "points":
            pp = _validated_points_path(s, path, pi,
                                        pet_names=pet_names, found_pets=found_pets)
            total_items += len(pp["items"])
            if total_items > MAX_CONFIG_ITEMS:
                abort_problem(422, "Invalid config",
                              f"At most {MAX_CONFIG_ITEMS} items per task.")
            out.append(pp)
            continue
        groups, _need = _validated_groups(s, path.get("groups"),
                                          pet_names=pet_names, found_pets=found_pets)
        total_items += sum(len(g["items"]) for g in groups)
        if total_items > MAX_CONFIG_ITEMS:
            abort_problem(422, "Invalid config",
                          f"At most {MAX_CONFIG_ITEMS} items per task.")
        norm: dict = {"groups": groups}
        label = path.get("label")
        if isinstance(label, str) and label.strip():
            norm["label"] = label.strip()[:80]
        out.append(norm)
    return out, ANY_PATH_THRESHOLD


def _claim_ls_name(seen: dict, key: str, display: str, group_index: int,
                   group_label: str, pet: bool, fixed: bool = False) -> None:
    """Record that ``key`` credits an entry in group ``group_index``. The
    cross-group rules are checked once every group is read
    (:func:`_check_ls_shared_names`), so a typo'd NPC is reported as unknown
    rather than as a sharing conflict."""
    by_group = seen.setdefault(key, {})
    if fixed and group_index in by_group:
        abort_problem(422, "Invalid config",
                      f"'{display}' is used twice in '{group_label}'. Give each XP or "
                      f"kill-count entry its own name, different from every item.")
    if not fixed and group_index in by_group and by_group[group_index].get("fixed"):
        abort_problem(422, "Invalid config",
                      f"'{display}' in '{group_label}' is already the name of an XP or "
                      f"kill-count entry. Rename that entry.")
    slot = by_group.setdefault(
        group_index, {"label": group_label, "name": display, "pet": False, "fixed": False})
    slot["pet"] = slot["pet"] or pet
    slot["fixed"] = slot["fixed"] or fixed


def _check_ls_shared_names(seen: dict, group_npcs: dict) -> None:
    """A name may credit entries in several groups of one set only when the
    drop's NPC can say which group it belongs to: every group involved names
    its NPCs (none takes drops from anywhere) and no two of them share one.
    Pets match by name with no NPC, so a pet stays in one group. Same-group
    reuse is always fine (additive scoring)."""
    for _key, by_group in seen.items():
        if len(by_group) < 2:
            continue
        slots = sorted(by_group.items())
        name = slots[0][1]["name"]
        labels = [f"'{v['label']}'" for _gi, v in slots]
        where = " and ".join(labels) if len(labels) == 2 else ", ".join(labels)
        if any(v.get("fixed") for _gi, v in slots):
            abort_problem(422, "Invalid config",
                          f"'{name}' is used in {where}. An XP or kill-count entry's name "
                          f"must be unique across the whole task.")
        if any(v["pet"] for _gi, v in slots):
            abort_problem(422, "Invalid config",
                          f"'{name}' is a pet, so it can only be listed in one group "
                          f"(it's in {where}). Pets are matched by name, not by boss.")
        for gi, v in slots:
            if not group_npcs.get(gi):
                abort_problem(422, "Invalid config",
                              f"'{name}' is listed in {where}. An item can repeat across "
                              f"groups only when each group names its boss, and "
                              f"'{v['label']}' has no NPCs.")
        owner: dict = {}
        for gi, v in slots:
            for npc in group_npcs[gi]:
                other = owner.get(npc.lower())
                if other is not None:
                    abort_problem(422, "Invalid config",
                                  f"'{name}' is listed in '{other}' and '{v['label']}', "
                                  f"which both include {npc}. Repeat an item only across "
                                  f"groups with different bosses, so each drop counts "
                                  f"for one group.")
                owner[npc.lower()] = v["label"]


def _validated_ls_metric(s, name, entry: dict, *, unknown: list, seen: dict,
                         group_index: int, group_label: str) -> dict:
    """Validate one loot_sweep XP / KC entry: every ``per`` XP gained in
    ``skill`` (source "xp") or every ``per`` kills of ``npcs`` (source "kc";
    empty = the group's NPCs, checked by the caller) is one receipt, decaying
    and capped like an item. ``item_name`` is a display label, unique across
    the task (the ledger row's matched_target routes by it)."""
    source = entry["source"]
    label = " ".join(str(name or "").split())[:80]
    if not label:
        label = "XP" if source == "xp" else "Kills"
    per = entry.get("per")
    if (not isinstance(per, (int, float)) or isinstance(per, bool) or per < 1
            or per != int(per) or per > LOOT_SWEEP_MAX_METRIC_PER):
        what = "XP" if source == "xp" else "kills"
        abort_problem(422, "Invalid config",
                      f"'{label}': how much {what} makes one receipt must be a whole "
                      f"number from 1 to {LOOT_SWEEP_MAX_METRIC_PER:,}.")
    try:
        pts = int(round(float(entry.get("points", 1) or 1)))
    except (TypeError, ValueError):
        abort_problem(422, "Invalid config", f"'{label}' points must be a number.")
    item: dict = {"item_name": label, "source": source, "per": int(per),
                  "points": min(max(pts, 1), LOOT_SWEEP_MAX_ITEM_POINTS)}
    if source == "xp":
        skill = _SKILL_BY_NORM.get(str(entry.get("skill") or "").strip().lower())
        if not skill:
            abort_problem(422, "Unknown skill",
                          f"'{label}': '{entry.get('skill') or '(empty)'}' is not an OSRS skill.")
        item["skill"] = skill
    else:
        npcs_raw = entry.get("npcs") or []
        if isinstance(npcs_raw, str):
            npcs_raw = [npcs_raw]
        if not isinstance(npcs_raw, list) or len(npcs_raw) > LOOT_SWEEP_MAX_NPCS:
            abort_problem(422, "Invalid config",
                          f"'{label}': 'npcs' must be a list of at most {LOOT_SWEEP_MAX_NPCS} NPCs.")
        _reject_shallow_doom_kc([str(n) for n in npcs_raw], prefix=f"'{label}': ")
        npcs: list[str] = []
        for n in npcs_raw:
            for real in expand_source_names(str(n)):
                canon = _canonical_npc(s, real)
                if not canon:
                    unknown.append(f"{str(real).strip() or '(empty)'} (NPC on {label})")
                elif canon not in npcs:
                    npcs.append(canon)
        if npcs:
            item["npcs"] = npcs
    if entry.get("max_awards") is not None:
        item["max_awards"] = _clamp_int(entry.get("max_awards"),
                                        default=LOOT_SWEEP_DEFAULT_TIERS, lo=1,
                                        hi=LOOT_SWEEP_MAX_TOTAL_AWARDS)
    apt = _clamp_int(entry.get("awards_per_tier"), default=LOOT_SWEEP_DEFAULT_AWARDS_PER_TIER,
                     lo=1, hi=LOOT_SWEEP_MAX_AWARDS_PER_TIER)
    if apt != LOOT_SWEEP_DEFAULT_AWARDS_PER_TIER:
        item["awards_per_tier"] = apt
    if entry.get("counts_for_group") is False:
        item["counts_for_group"] = False
    required = _clamp_int(entry.get("required"), default=1, lo=1, hi=LOOT_SWEEP_MAX_REQUIRED)
    if required != 1:
        item["required"] = required
    # A label credits by name, so it may appear only once in the whole task
    # (claimed as "fixed": the cross-group check refuses a repeat).
    _claim_ls_name(seen, label.lower(), label, group_index, group_label, False, fixed=True)
    return item


def _validated_ls_item(s, raw, *, default_apt: int, unknown: list, seen: dict,
                       group_index: int, group_label: str) -> dict | None:
    """Validate one loot_sweep item; None if its name is unknown (collected in
    ``unknown``). ``seen`` records which groups each name credits; a name may
    repeat across groups only on the terms :func:`_check_ls_shared_names`
    enforces (so the drop's NPC maps a receipt to exactly one group)."""
    if isinstance(raw, str):
        name, entry = raw, {}
    elif isinstance(raw, dict):
        name, entry = (raw.get("item_name") or raw.get("name") or ""), raw
    else:
        abort_problem(422, "Invalid config", "Each Loot Sweep item must be a name or object.")
    if entry.get("source") in LOOT_SWEEP_METRIC_SOURCES:
        return _validated_ls_metric(s, name, entry, unknown=unknown, seen=seen,
                                    group_index=group_index, group_label=group_label)
    source = entry.get("source") if entry.get("source") in ("drop", "pet") else "drop"
    # A "virtual" entry's name is a custom label ("Any ancestral piece"), not a
    # droppable item — its real items live entirely in match_names. Requested
    # explicitly, or inferred when a non-pet name doesn't resolve but aliases
    # are supplied.
    want_virtual = bool(entry.get("virtual"))
    virtual = False
    item_id = None
    if source == "pet":
        # A pet scores from a `pet` submission by name — validate against the
        # pet taxonomy, not the item DB; the item id (for the icon) is best
        # effort from the item DB.
        from utils.osrs_pets import canonical_pet_name
        canonical = canonical_pet_name(name)
        if not canonical:
            unknown.append(f"{str(name).strip() or '(empty)'} (pet)")
            return None
        _, item_id = _canonical_item_with_id(s, canonical)
    else:
        canonical, item_id = _canonical_item_with_id(s, name)
        if not canonical:
            # Allow it as a custom label ONLY if it will be backed by match_names
            # (checked after alias resolution below); otherwise it's a typo.
            label = str(name).strip()
            if (want_virtual or entry.get("match_names")) and label:
                canonical, item_id, virtual = label[:80], None, True
            else:
                unknown.append(label or "(empty)")
                return None
    key = canonical.lower()
    # A name may credit SEVERAL entries in the SAME group (additive: e.g. an
    # ancestral piece scores its own row AND feeds an "any 3 ancestral" pool).
    # Across DIFFERENT groups it may repeat only when their NPCs are disjoint
    # (Dragon 2h under Chaos Elemental AND Venenatis): the receipt's NPC then
    # routes it to one group. Checked after every group is read.
    _claim_ls_name(seen, key, canonical, group_index, group_label, source == "pet")
    try:
        pts = int(round(float(entry.get("points", 1) or 1)))
    except (TypeError, ValueError):
        abort_problem(422, "Invalid config", f"'{canonical}' points must be a number.")
    apt = _clamp_int(entry.get("awards_per_tier"), default=default_apt, lo=1,
                     hi=LOOT_SWEEP_MAX_AWARDS_PER_TIER)
    item: dict = {"item_name": canonical,
                  "points": min(max(pts, 1), LOOT_SWEEP_MAX_ITEM_POINTS)}
    if source == "pet":
        item["source"] = "pet"
    if item_id:
        item["item_id"] = int(item_id)
    if apt != LOOT_SWEEP_DEFAULT_AWARDS_PER_TIER:
        item["awards_per_tier"] = apt
    if entry.get("max_awards") is not None:
        item["max_awards"] = _clamp_int(
            entry.get("max_awards"), default=LOOT_SWEEP_DEFAULT_TIERS * apt,
            lo=1, hi=LOOT_SWEEP_MAX_TOTAL_AWARDS)
    # Membership defaults True; persist only the opt-out (pets / mega-rares that
    # score but must not gate their group's bonus).
    if entry.get("counts_for_group") is False or entry.get("counts_for_set") is False:
        item["counts_for_group"] = False
    # "Count each drop once" (utils.per_drop): a stack is one receipt. Only
    # the opt-in is stored; a pet is always one anyway.
    if entry.get("per_drop") is not None and not isinstance(entry.get("per_drop"), bool):
        abort_problem(422, "Invalid config", f"'{canonical}': per_drop must be true or false.")
    if entry.get("per_drop") is True and source != "pet":
        item["per_drop"] = True
    # "Also counts as": alternate drop names crediting this same entry (the
    # vestige + gold-ring rule, or an "any ancestral piece" pool). Each alias
    # snaps to its canonical DB name and reserves it task-wide, so one receipt
    # can never credit two entries.
    raw_aliases = entry.get("match_names") or []
    if isinstance(raw_aliases, str):
        raw_aliases = [raw_aliases]
    if not isinstance(raw_aliases, list):
        abort_problem(422, "Invalid config", f"'{canonical}': match_names must be a list.")
    if len(raw_aliases) > LOOT_SWEEP_MAX_MATCH_NAMES:
        abort_problem(422, "Invalid config",
                      f"'{canonical}': at most {LOOT_SWEEP_MAX_MATCH_NAMES} extra match names.")
    aliases: list[str] = []
    for a in raw_aliases:
        acanon, _aid = _canonical_item_with_id(s, a)
        if not acanon:
            unknown.append(f"{str(a).strip() or '(empty)'} (also-counts on {canonical})")
            continue
        akey = acanon.lower()
        if akey == key or any(x.lower() == akey for x in aliases):
            continue
        # Same-group reuse is allowed (additive scoring); cross-group only
        # between NPC-disjoint groups (checked once every group is read).
        _claim_ls_name(seen, akey, acanon, group_index, group_label, False)
        aliases.append(acanon)
    if aliases:
        item["match_names"] = aliases
    # A virtual (custom-label) entry is nothing without its real items.
    if virtual and not aliases:
        abort_problem(422, "Invalid config",
                      f"'{canonical}' isn't an item — add the real items it stands for "
                      f"under 'also counts as'.")
    if virtual:
        item["virtual"] = True
    # Receipts (any mix of this entry's names) the group demands before the
    # entry counts as collected — "any 3 ancestral pieces". Default 1.
    required = _clamp_int(entry.get("required"), default=1, lo=1, hi=LOOT_SWEEP_MAX_REQUIRED)
    if required != 1:
        item["required"] = required
    return item


def _validated_loot_sweep(s, config: dict | None) -> dict:
    """Validate + normalize a ``loot_sweep`` v2 config (nested groups).

    One task = one "set" of one or more **groups** (sub-sets). Each group ties
    items to source NPC(s) and has its own completion bonus; the task has a
    whole-set bonus for completing every group. Items are snapped to canonical
    DB names + ids and NPCs to canonical NpcList names.

    Result shape (what the engine + services/loot_sweep.py read)::

        {"kind":"loot_sweep", "decay_percent", "decay_mode",
         "set_bonus_points", "set_bonus_max",
         "groups": [{"label"?, "npcs":[str], "bonus_points", "bonus_max",
                     "items":[{"item_name","item_id"?,"points",
                               "awards_per_tier"?,"max_awards"?,
                               "counts_for_group"?}]}]}
    """
    if not isinstance(config, dict):
        abort_problem(422, "Invalid config",
                      "A Loot Sweep task needs a config object with a 'groups' array.")
    # v1 back-compat: a flat "items" list becomes one group carrying the set bonus.
    groups_raw = config.get("groups")
    if not groups_raw and isinstance(config.get("items"), list):
        groups_raw = [{"npcs": config.get("npcs") or [],
                       "bonus_points": config.get("set_bonus_points") or 0,
                       "items": config.get("items")}]
    if not isinstance(groups_raw, list) or not groups_raw:
        abort_problem(422, "Invalid config",
                      "A Loot Sweep task requires a non-empty 'groups' array.")
    if len(groups_raw) > LOOT_SWEEP_MAX_GROUPS:
        abort_problem(422, "Invalid config", f"At most {LOOT_SWEEP_MAX_GROUPS} groups per task.")

    decay_mode = config.get("decay_mode") or "linear"
    if decay_mode not in LOOT_SWEEP_DECAY_MODES:
        abort_problem(422, "Invalid config",
                      f"decay_mode must be one of {list(LOOT_SWEEP_DECAY_MODES)}.")
    decay_percent = _clamp_int(config.get("decay_percent"),
                               default=LOOT_SWEEP_DEFAULT_DECAY_PERCENT, lo=0, hi=100)
    set_bonus_points = _clamp_int(config.get("set_bonus_points"), default=0, lo=0,
                                  hi=LOOT_SWEEP_MAX_BONUS_POINTS)
    set_bonus_max = _clamp_int(config.get("set_bonus_max"),
                               default=LOOT_SWEEP_DEFAULT_BONUS_MAX, lo=1,
                               hi=LOOT_SWEEP_MAX_BONUS_MAX)

    out_groups, unknown_items, unknown_npcs, seen_items = [], [], [], {}
    group_npcs: dict[int, list[str]] = {}
    total_items = 0
    for gi, graw in enumerate(groups_raw, start=1):
        if not isinstance(graw, dict):
            abort_problem(422, "Invalid config", f"Group {gi} must be an object.")
        label = str(graw.get("label") or "").strip()[:80]
        gl = label or f"group {gi}"
        npcs_raw = graw.get("npcs") or graw.get("npc") or []
        if isinstance(npcs_raw, str):
            npcs_raw = [npcs_raw]
        if not isinstance(npcs_raw, list):
            abort_problem(422, "Invalid config", f"Group {gl}: 'npcs' must be a list.")
        if len(npcs_raw) > LOOT_SWEEP_MAX_NPCS:
            abort_problem(422, "Invalid config", f"Group {gl}: at most {LOOT_SWEEP_MAX_NPCS} NPCs.")
        npcs = []
        for n in npcs_raw:
            canon = _canonical_npc(s, str(n))
            if not canon:
                unknown_npcs.append(str(n).strip() or "(empty)")
            elif canon not in npcs:
                npcs.append(canon)

        group_npcs[gi] = npcs
        items_raw = graw.get("items")
        if not isinstance(items_raw, list) or not items_raw:
            abort_problem(422, "Invalid config", f"Group {gl} requires a non-empty 'items' array.")
        default_apt = _clamp_int(graw.get("default_awards_per_tier"),
                                 default=LOOT_SWEEP_DEFAULT_AWARDS_PER_TIER, lo=1,
                                 hi=LOOT_SWEEP_MAX_AWARDS_PER_TIER)
        items = []
        for it in items_raw:
            v = _validated_ls_item(s, it, default_apt=default_apt, unknown=unknown_items,
                                   seen=seen_items, group_index=gi, group_label=gl)
            if v is not None:
                items.append(v)
        for v in items:
            if v.get("source") == "kc" and not v.get("npcs"):
                if not npcs and not unknown_npcs:
                    abort_problem(422, "Invalid config",
                                  f"'{v['item_name']}' in {gl} counts kills, so it needs "
                                  f"NPCs: add them to the entry or to the group.")
                _reject_shallow_doom_kc(npcs, prefix=f"'{v['item_name']}': ")
        total_items += len(items_raw)
        if total_items > LOOT_SWEEP_MAX_ITEMS:
            abort_problem(422, "Invalid config", f"At most {LOOT_SWEEP_MAX_ITEMS} items per task.")
        group: dict = {
            "npcs": npcs,
            "bonus_points": _clamp_int(graw.get("bonus_points"), default=0, lo=0,
                                       hi=LOOT_SWEEP_MAX_BONUS_POINTS),
            "bonus_max": _clamp_int(graw.get("bonus_max"),
                                    default=LOOT_SWEEP_DEFAULT_BONUS_MAX, lo=1,
                                    hi=LOOT_SWEEP_MAX_BONUS_MAX),
            "items": items,
        }
        if label:
            group["label"] = label
        img = _validated_image_url(graw.get("image_url"))
        if img:
            group["image_url"] = img
        out_groups.append(group)

    if unknown_items:
        abort_problem(422, "Unknown item(s)",
                      "Not found in the item database (exact in-game names required): "
                      + ", ".join(sorted(set(unknown_items))[:10]))
    if unknown_npcs:
        abort_problem(422, "Unknown NPC(s)",
                      "Not found in the NPC database (exact in-game names required): "
                      + ", ".join(sorted(set(unknown_npcs))[:10]))
    _check_ls_shared_names(seen_items, group_npcs)

    return {
        "kind": "loot_sweep",
        "decay_percent": decay_percent,
        "decay_mode": decay_mode,
        "set_bonus_points": set_bonus_points,
        "set_bonus_max": set_bonus_max,
        "groups": out_groups,
    }


def _npc_norm_set(names) -> set[str]:
    return {" ".join(str(n).strip().lower().split()) for n in (names or [])
            if str(n).strip()}


def _competition_pets_for_npcs(s, canonical_npcs: list[str]) -> list[str]:
    """Pets the raced NPC(s) actually drop, from the wiki drop tables.

    Resolved live rather than from a hand-maintained boss-to-pet map: the map
    would be one more thing to update every game update, and the drop tables
    already know. Restricted to the ``boss``/``raids`` pet categories so a
    skilling pet can never be attributed to a boss by a stray table row.
    """
    from db.item_sources import items_dropped_by_npcs
    from utils.osrs_pets import PET_DISPLAY_BY_NORM, pets_in_category

    candidates = sorted({
        PET_DISPLAY_BY_NORM[n]
        for cat in ("boss", "raids")
        for n in pets_in_category(cat)
        if n in PET_DISPLAY_BY_NORM
    })
    if not candidates:
        return []
    found = items_dropped_by_npcs(s, canonical_npcs, candidates)
    return sorted(found.keys())


def _derived_progress_shape(ttype: str, config: dict | None, tv) -> tuple:
    """``(progress_kind, need)`` for one embedded task config.

    Derived ONCE here and stored on the rule so ``services/competition.py``
    needs no task-type vocabulary at all — and so a config whose shape drifts
    can never silently change how history was already counted.
    """
    kind = (config or {}).get("kind")
    value = max(int(tv or 1), 1)
    if ttype == "item_collection":
        if kind == "any_path":
            # any_path progress is a percentage of the closest-to-done path.
            return "any_path", ANY_PATH_THRESHOLD
        if kind == "groups":
            return "groups", value
        if kind in DISTINCT_ITEM_KINDS:
            return "distinct", value
        if kind == "point_collection":
            # The rows arrive pre-weighted (the matcher returns the item's
            # point value as the quantity); ``progress_from_rows`` knows that
            # and sums them flat. The kind is kept as "points" so every display
            # surface still says "500 points of listed loot" rather than
            # "500 listed drops".
            return "points", value
        return "count", value          # any_of, or a single item
    if ttype == "pb_target":
        # target_value is the TIME, not a count — one qualifying kill is one
        # unit, and "N fast kills" rides config.need.
        need = (config or {}).get("need") if (config or {}).get("mode") == "times" else None
        return "count", max(int(need or 1), 1)
    if ttype == "skill_target":
        return "count", 1              # reaching the level is a single event
    return "count", value              # loot_value, pet_collection, ca_target, slayer_target


#: Envelope kinds that can credit each embedded task type — a cheap pre-filter
#: on the hot path, stored on the rule so the matcher skips the other 90%.
_BONUS_TASK_KINDS = {
    "item_collection": ("drop", "clog", "pet"),
    "loot_value": ("drop",),
    "pb_target": ("pb",),
    "pet_collection": ("pet",),
    "skill_target": ("experience",),
    "ca_target": ("ca",),
}


def _validated_bonus_task(s, raw_task, *, metric_kind: str,
                          canonical_npcs: list[str], scope_labels: list[str],
                          skill: str | None) -> dict:
    """Validate one embedded task-builder config and SCOPE it to the race.

    The criteria are validated by :func:`validate_task_payload` itself — the
    same function the real task builder uses — so a bonus rule can express
    anything a task can, and can never drift from it. What this adds is the
    scoping: the raced NPCs are written INTO the normalized config's source
    restriction, so the runtime gate that already enforces it for real tasks
    (``event_engine._item_source_npcs``) enforces it here too. Scoping is a
    property of the stored config, not a promise made in the UI.
    """
    raw_task = raw_task if isinstance(raw_task, dict) else {}
    ttype = raw_task.get("type")
    allowed = (COMP_SOTW_BONUS_TASK_TYPES if metric_kind == "skill"
               else COMP_BONUS_TASK_TYPES)
    if ttype not in allowed:
        if ttype in ("kc_target", "xp_target"):
            abort_problem(
                422, "Invalid bonus rule",
                "The race already scores those — use a milestone bonus "
                "(\"every N kills\" / \"every N XP\") instead.")
        if metric_kind == "skill" and ttype in COMP_BONUS_TASK_TYPES:
            abort_problem(
                422, "Invalid bonus rule",
                "A Skill of the Week can't scope a drop to a skill — nothing "
                "in the game says which skill an item came from. Use a pet "
                "bonus, a level goal, or an XP milestone.")
        abort_problem(422, "Invalid bonus rule",
                      f"A bonus task must be one of {list(allowed)}.")

    # ``config`` arrives as a JSON STRING from the wizard (EventTaskInput's
    # shape) or as a dict from a hand-built payload; the branches below read
    # keys off it, so normalize once here rather than in each of them.
    body = {"type": ttype, "target": raw_task.get("target") or "",
            "target_value": raw_task.get("target_value"),
            "config": _parse_config(raw_task.get("config")) or {}}

    npc_norms = _npc_norm_set(canonical_npcs)
    if ttype == "ca_target":
        # Scope BEFORE validation: the resolver turns bosses into task names,
        # so injecting afterwards would be too late to constrain anything.
        cfg = dict(body.get("config") or {})
        cfg["monsters"] = list(dict.fromkeys(scope_labels))
        body["config"] = cfg
        body["target"] = ""            # a single named CA can't be race-scoped
    elif ttype == "pet_collection":
        cfg_in = body.get("config") or {}
        pets = list(cfg_in.get("pets") or [])
        categories = list(cfg_in.get("categories") or [])
        if body.get("target"):
            pets = pets or [body["target"]]
            body["target"] = ""
        if metric_kind == "skill" and not pets and not categories:
            # A skill race has no drop table to fall back on, so an unfilled
            # pet goal would store as bare "any pet" — every non-misc pet in
            # the game, from anywhere. Default to the raced skill's own
            # skilling pet, exactly like the primary `pet` rule does.
            from utils.osrs_pets import SKILLING_PET_SKILL, canonical_pet_name

            pets = sorted({
                canonical_pet_name(pet) or pet
                for pet, sk in SKILLING_PET_SKILL.items()
                if str(sk).strip().lower() == (skill or "")
            })
            if not pets:
                abort_problem(
                    422, "No pet for this skill",
                    f"{(skill or '').title()} has no skilling pet, so there is "
                    "nothing for a pet bonus to pay. Pick the pets explicitly, "
                    "or use an XP milestone instead.")
        if metric_kind == "boss":
            droppable = _competition_pets_for_npcs(s, canonical_npcs)
            if not droppable:
                abort_problem(
                    422, "No pet to award",
                    "The drop tables don't list a pet for "
                    f"{', '.join(canonical_npcs[:3])}. Pick a different bonus.")
            norm_ok = _npc_norm_set(droppable)
            if pets:
                stray = [p for p in pets
                         if " ".join(str(p).strip().lower().split()) not in norm_ok]
                if stray:
                    abort_problem(
                        422, "Pet isn't from this boss",
                        f"{', '.join(sorted(set(stray))[:5])} "
                        "doesn't drop from the boss this event races.")
            else:
                pets = droppable
        # A boss race always ends with a non-empty ``pets`` (the droppable
        # default 422s when empty), so the category fallback only ever reaches
        # a skill race — where dropping it silently WIDENED the admin's
        # selection from "skilling pets" to every non-misc pet in the game.
        if pets:
            body["config"] = {"pets": pets}
        elif categories:
            body["config"] = {"categories": categories}
        else:
            body["config"] = None
        # The rebuild above would drop the duplicate-pets switch; carry it.
        if duplicate_pets.CONFIG_KEY in cfg_in:
            body["config"] = {**(body["config"] or {}),
                              duplicate_pets.CONFIG_KEY: cfg_in[duplicate_pets.CONFIG_KEY]}
    elif ttype == "skill_target":
        if not skill:
            abort_problem(422, "Invalid bonus rule",
                          "A level goal needs the race's skill.")
        body["target"] = skill
    elif ttype == "pb_target":
        target = str(body.get("target") or "").strip()
        canonical = _canonical_npc(s, target) if target else None
        if canonical is None and len(canonical_npcs) == 1:
            canonical = canonical_npcs[0]      # single-boss race: implied
        if canonical is None or \
                " ".join(canonical.strip().lower().split()) not in npc_norms:
            abort_problem(422, "Invalid bonus rule",
                          "A kill-time bonus must name one of the race's bosses.")
        body["target"] = canonical

    validated = validate_task_payload(s, body)
    config = json.loads(validated["config"]) if validated["config"] else {}

    if ttype == "item_collection":
        # An either-or METRIC branch ("… OR 5,000 KC") is dead inside a bonus
        # rule: metric paths are matched only in match_task_all's post-loop
        # block, and the competition branch returns before it — the task_rules
        # loop calls plain match_task. Storing one would leave a branch that
        # silently never credits, and the rule's need is the 100-point percent
        # scale, so the tile would look reachable. Refuse it at write time.
        for path in (config.get("paths") or []):
            if isinstance(path, dict) and path.get("metric") in PATH_METRICS:
                abort_problem(
                    422, "Unsupported bonus rule",
                    "An either-or bonus can't have a kill-count or GP branch — "
                    "the race already scores kills. Use item branches, or add a "
                    "separate milestone bonus.")

    # ---- inject the source restriction (item-bearing types) ----------------
    if ttype == "item_collection":
        pet_items = {str(n).lower() for n in (config.get("pet_items") or ())}
        if config.get("kind"):
            names = _config_item_name_set(config) - pet_items
            if names:
                # Overwrite wholesale rather than merging: _item_source_npcs
                # fails OPEN for an item with no entry, so a partial map is a
                # partial scope. Every non-pet item gets the race's bosses.
                by_canonical: dict = {}
                for item in names:
                    canonical = _canonical_item(s, item)
                    if canonical:
                        by_canonical[canonical] = list(canonical_npcs)
                config["item_npcs"] = by_canonical
        else:
            config["source_npcs"] = list(canonical_npcs)
        # Let a collection-log unlock at the raced boss count. Without this the
        # source restriction makes a clog NEVER satisfy a scoped item, and a
        # clog slot filled at Vorkath genuinely is a Vorkath achievement.
        config["clog_sources"] = True
    elif ttype == "loot_value":
        config["source_npcs"] = list(canonical_npcs)

    serialized = json.dumps(config) if config else None
    if serialized is not None and len(serialized) > MAX_CONFIG_BYTES:
        abort_problem(
            422, "Bonus rule too large",
            "That bonus rule's item list is too large to store — reduce the "
            "number of items.")
    progress_kind, need = _derived_progress_shape(ttype, config,
                                                  validated["target_value"])
    return {
        "task": {"type": ttype, "target": validated["target"],
                 "target_value": validated["target_value"],
                 "config": config or None},
        "progress_kind": progress_kind,
        "need": min(max(int(need), 1), COMP_MAX_RULE_NEED),
        "kinds": list(_BONUS_TASK_KINDS.get(ttype, ())),
        "scope": list(canonical_npcs) if metric_kind == "boss" else [],
        # A skill race can't scope anything item-shaped, and the only embedded
        # types it allows are inherently skill-specific — so nothing here is
        # ever "counts anywhere". Kept explicit so the flag has one owner.
        "unscoped": False,
    }


def _validated_drop_scoring(raw, derived: dict) -> dict:
    """The ``drops`` block of a bonus that prices each listed item on its
    own: ``{"mode": "every"|"distinct", "set_bonus": int?}``. Needs a list
    with points per item (``point_collection``)."""
    if not isinstance(raw, dict) or raw.get("mode") not in COMP_DROP_SCORING_MODES:
        abort_problem(422, "Invalid drop bonus",
                      f"drops.mode must be one of {list(COMP_DROP_SCORING_MODES)}.")
    if ((derived["task"].get("config") or {}).get("kind") != "point_collection"):
        abort_problem(422, "Invalid drop bonus",
                      "This way of scoring needs a list of items with points "
                      "for each one.")
    out = {"mode": raw["mode"]}
    set_bonus = raw.get("set_bonus")
    if set_bonus:
        if raw["mode"] != "distinct":
            abort_problem(422, "Invalid drop bonus",
                          "Only a list where each item counts once can pay a "
                          "set bonus.")
        out["set_bonus"] = _strict_int(
            set_bonus, lo=1, hi=COMP_MAX_BONUS_POINTS, title="Invalid drop bonus",
            detail=f"The set bonus must be between 1 and "
                   f"{COMP_MAX_BONUS_POINTS:,} points.")
    return out


def _strict_int(value, *, lo: int, hi: int, title: str, detail: str) -> int:
    """A whole number in [lo, hi] or a 422 (no silent clamping: these are
    numbers an organiser typed and must see refused, not changed)."""
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or int(value) != value or not (lo <= int(value) <= hi)):
        abort_problem(422, title, detail)
    return int(value)


def _validated_party(raw, *, metric_kind: str, race_format: str,
                     canonical_npcs: list[str]):
    """The race's group-content block (``party``), or None for none.

    ``require``: ``off`` (no gate; the block only says who counts for
    clanmate bonuses), ``any`` (at least ``min_mates`` mates in the kill) or
    ``all`` (every other player in it is a mate, raids only)."""
    if raw is None or raw is False:
        return None
    if not isinstance(raw, dict):
        abort_problem(422, "Invalid config", "'party' must be an object.")
    if metric_kind != "boss":
        abort_problem(422, "Invalid group content",
                      "Clan-only tracking applies to a boss race.")
    require = raw.get("require") or "any"
    if require not in COMP_PARTY_REQUIRE_MODES:
        abort_problem(422, "Invalid group content",
                      f"require must be one of {list(COMP_PARTY_REQUIRE_MODES)}.")
    mates = raw.get("mates") or "clan"
    if mates not in COMP_PARTY_MATE_SCOPES:
        abort_problem(422, "Invalid group content",
                      f"mates must be one of {list(COMP_PARTY_MATE_SCOPES)}.")
    if mates == "team" and race_format != "teams":
        abort_problem(422, "Invalid group content",
                      "Only a team race has teammates to count. Use clanmates.")
    min_mates = raw.get("min_mates", 1)
    min_mates = _strict_int(
        min_mates, lo=1, hi=COMP_MAX_PARTY_MATES, title="Invalid group content",
        detail=f"Clanmates needed must be between 1 and {COMP_MAX_PARTY_MATES}.")
    if require == "all":
        not_raids = [n for n in canonical_npcs
                     if not any(src in n.lower() for src in COMP_FULL_ROSTER_SOURCES)]
        if not_raids:
            abort_problem(
                422, "Raids only",
                "\"Every player must be a clanmate\" needs the raid's own party "
                "list, which only raids have. Not a raid: "
                + ", ".join(not_raids[:3]) + ". Use \"at least\" instead.")
    return {"require": require, "mates": mates, "min_mates": min_mates}


def _validated_kill_rule(rtype: str, rr: dict) -> dict:
    """The fields a ``party`` / ``learner`` rule adds to the common ones."""
    scaling = rr.get("scaling") or "add"
    if scaling not in COMP_KILL_RULE_SCALINGS:
        abort_problem(422, "Invalid bonus rule",
                      f"scaling must be one of {list(COMP_KILL_RULE_SCALINGS)}.")
    out: dict = {"scaling": scaling}
    if scaling == "multiply":
        out["bonus_pct"] = _strict_int(
            rr.get("bonus_pct"), lo=1, hi=COMP_MAX_BONUS_PCT,
            title="Invalid bonus rule",
            detail=f"The extra share of a kill must be between 1% and "
                   f"{COMP_MAX_BONUS_PCT:,}%.")
    if rtype == "learner":
        out["max_kc"] = _strict_int(
            rr.get("max_kc", 100), lo=1, hi=COMP_MAX_LEARNER_KC,
            title="Invalid bonus rule",
            detail=f"The learner kill count must be between 1 and "
                   f"{COMP_MAX_LEARNER_KC:,}.")
    return out


def validated_competition_config(s, event_kind: str, raw) -> dict:
    """Validate + normalize a sotw/botw event's ``competition`` block into the
    canonical hidden-task config (``services/competition.py`` schema).

    Called by the EVENT routes (POST /events / PATCH competition settings) —
    never by the task routes: the race task is managed, and
    :func:`validate_task_payload` rejects direct writes to it. Raises 422
    problems; returns the config dict ``ensure_competition_scaffold`` stores.
    """
    raw = raw if isinstance(raw, dict) else {}
    metric_kind = "skill" if event_kind == "sotw" else "boss"
    out: dict = {"kind": "competition", "metric_kind": metric_kind}
    metric = raw.get("metric") if isinstance(raw.get("metric"), dict) else {}

    canonical_npcs: list[str] = []
    # The names an admin actually typed, kept alongside the canonical NPC rows
    # they expanded to. The combat achievement registry names activities the
    # way the wiki does ("Chambers of Xeric", "Tombs of Amascut: Expert Mode"),
    # which is frequently the ALIAS rather than the NPC row loot is recorded
    # under, so CA scoping has to be offered both spellings.
    scope_labels: list[str] = []
    if metric_kind == "skill":
        key = str(metric.get("key") or raw.get("skill") or "").strip().lower()
        if not key:
            abort_problem(422, "Missing skill",
                          "Pick the skill this Skill of the Week races.")
        if key == "overall":
            abort_problem(422, "Unsupported metric",
                          "Overall isn't supported yet — pick one skill.")
        from utils.wiseoldman import wom_skill_metric

        if not wom_skill_metric(key):
            abort_problem(422, "Unknown skill",
                          f"'{key}' is not a trackable skill.")
        out["skill"] = key
    else:
        names = raw.get("npcs")
        if not names:
            fallback = metric.get("display") or metric.get("key")
            names = [fallback] if fallback else []
        if not isinstance(names, list) or not names:
            abort_problem(422, "Missing boss",
                          "Pick the boss this Boss of the Week races.")
        if len(names) > COMP_MAX_NPCS:
            abort_problem(422, "Too many NPCs",
                          f"At most {COMP_MAX_NPCS} NPCs per boss race.")
        unknown: list[str] = []
        for name in names:
            label = str(name).strip()
            if label and label not in scope_labels:
                scope_labels.append(label)
            # Same liberal treatment as kc_target: a source alias
            # ("Wintertodt") expands to the NPC rows drops actually record.
            for real in expand_source_names(str(name)):
                canonical = _canonical_npc(s, real)
                if not canonical:
                    unknown.append(str(name))
                elif canonical not in canonical_npcs:
                    canonical_npcs.append(canonical)
        if unknown:
            abort_problem(
                422, "Unknown NPC",
                f"Not in the NPC database: {', '.join(sorted(set(unknown)))} — "
                "the exact in-game name is required.")
        if len(canonical_npcs) > COMP_MAX_NPCS:
            abort_problem(422, "Too many NPCs",
                          f"At most {COMP_MAX_NPCS} NPCs per boss race "
                          "(a merged source expanded past the cap).")
        out["npcs"] = canonical_npcs
        for canonical in canonical_npcs:
            if canonical not in scope_labels:
                scope_labels.append(canonical)

    # Individual race (one roster) or a race between the event's teams. Both
    # keys are written explicitly so a stored config never depends on the
    # scorer's defaults.
    race_format = raw.get("format") or "individual"
    if race_format not in COMP_FORMATS:
        abort_problem(422, "Invalid format",
                      f"format must be one of {list(COMP_FORMATS)}.")
    out["format"] = race_format
    team_scoring = raw.get("team_scoring") or "total"
    if team_scoring not in COMP_TEAM_SCORING_MODES:
        abort_problem(422, "Invalid team scoring",
                      f"team_scoring must be one of {list(COMP_TEAM_SCORING_MODES)}.")
    out["team_scoring"] = team_scoring if race_format == "teams" else "total"

    party = _validated_party(raw.get("party"), metric_kind=metric_kind,
                             race_format=race_format,
                             canonical_npcs=canonical_npcs)
    if party is not None:
        out["party"] = party

    ranking = raw.get("ranking") if isinstance(raw.get("ranking"), dict) else {}
    mode = ranking.get("mode") or "gained"
    if mode not in COMP_RANKING_MODES:
        abort_problem(422, "Invalid ranking mode",
                      f"Ranking mode must be one of {list(COMP_RANKING_MODES)}.")
    out["ranking"] = {"mode": mode}
    if mode == "points":
        default_rate = 1 if metric_kind == "boss" else 10_000
        out["ranking"]["gained_per_point"] = _clamp_int(
            ranking.get("gained_per_point"), default=default_rate,
            lo=COMP_MIN_GAINED_PER_POINT, hi=COMP_MAX_GAINED_PER_POINT)

    rules_raw = raw.get("bonus_rules") or []
    if not isinstance(rules_raw, list):
        abort_problem(422, "Invalid config", "'bonus_rules' must be an array.")
    if len(rules_raw) > COMP_MAX_BONUS_RULES:
        abort_problem(422, "Too many bonus rules",
                      f"At most {COMP_MAX_BONUS_RULES} bonus rules per event.")
    rules: list[dict] = []
    npc_norms = {" ".join(n.strip().lower().split()) for n in canonical_npcs}
    # Pet rules may coexist ("Pet snakeling +100, any other Zulrah pet +20"),
    # but their lists must be DISJOINT or one pet would pay twice.
    claimed_pets: dict[str, int] = {}
    for i, rr in enumerate(rules_raw, start=1):
        rr = rr if isinstance(rr, dict) else {}
        rtype = rr.get("type")
        rule: dict = {
            "id": i,  # reassigned sequentially — stable once the config locks
            "type": rtype,
            "points": _clamp_int(rr.get("points"), default=COMP_MIN_BONUS_POINTS,
                                 lo=COMP_MIN_BONUS_POINTS, hi=COMP_MAX_BONUS_POINTS),
            "max_awards": _clamp_int(rr.get("max_awards"), default=1,
                                     lo=1, hi=COMP_MAX_AWARDS_PER_PLAYER),
        }
        # "No limit" per player. Stored only when on, beside the finite
        # max_awards (kept so turning the toggle off restores it). Only a
        # real boolean: a stray "false" string must not lift the cap.
        if rr.get("unlimited") is True:
            rule["unlimited"] = True
        if rr.get("label"):
            rule["label"] = str(rr["label"]).strip()[:120]
        if rtype == "pet":
            from utils.osrs_pets import canonical_pet_name

            pets: list[str] = []
            for p in rr.get("pets") or []:
                canonical = canonical_pet_name(str(p))
                if not canonical:
                    abort_problem(422, "Unknown pet",
                                  f"'{p}' is not a known pet name.")
                if canonical not in pets:
                    pets.append(canonical)
            if not pets and metric_kind == "skill":
                # Default: the raced skill's skilling pet, when it has one
                # (keys are normalized — canonicalize back to display names).
                from utils.osrs_pets import SKILLING_PET_SKILL

                skill_norm = out["skill"]
                pets = sorted({
                    canonical_pet_name(pet) or pet
                    for pet, skill in SKILLING_PET_SKILL.items()
                    if str(skill).strip().lower() == skill_norm
                })
                if not pets:
                    abort_problem(
                        422, "No pet for this skill",
                        f"{skill_norm.title()} has no skilling pet, so there "
                        "is nothing for a pet bonus to pay. Use an XP "
                        "milestone or a level goal instead.")
            if not pets and metric_kind == "boss":
                # Default: whatever the raced boss actually drops. Resolved
                # from the wiki drop tables, not a hand-maintained map — this
                # is the whole reason the button used to 422 on every boss
                # race, since only skill races had a default.
                pets = _competition_pets_for_npcs(s, canonical_npcs)
                if not pets:
                    abort_problem(
                        422, "No pet to award",
                        "The drop tables don't list a pet for "
                        f"{', '.join(canonical_npcs[:3])}. Pick a different "
                        "bonus, or name the pet explicitly.")
            if not pets:
                abort_problem(422, "Missing pets",
                              "A pet bonus needs at least one pet name.")
            for pet in pets:
                key = " ".join(pet.strip().lower().split())
                if key in claimed_pets:
                    abort_problem(
                        422, "Overlapping pet bonuses",
                        f"{pet} is already covered by bonus rule "
                        f"{claimed_pets[key]} — a pet can only pay once.")
                claimed_pets[key] = i
            rule["pets"] = pets
            # Duplicates of an owned pet pay too unless switched off; only a
            # real boolean false is stored.
            if not duplicate_pets.rule_counts(rr):
                rule[duplicate_pets.CONFIG_KEY] = False
        elif rtype == "task":
            derived = _validated_bonus_task(
                s, rr.get("task"), metric_kind=metric_kind,
                canonical_npcs=canonical_npcs, scope_labels=scope_labels,
                skill=out.get("skill"))
            rule.update(derived)
            if rr.get("drops") is not None:
                # Points come from the items, so the rule's own number and the
                # list's points goal have nothing left to say.
                rule["drops"] = _validated_drop_scoring(rr["drops"], derived)
                rule["points"] = COMP_MIN_BONUS_POINTS
                rule["need"] = 1
                rule["task"]["target_value"] = 1
            if (derived["progress_kind"] not in COMP_REPEATABLE_PROGRESS_KINDS
                    or derived["task"]["type"] in COMP_SINGLE_AWARD_TASK_TYPES):
                # A set / percent fold saturates, so a second award could never
                # be earned; a state-condition type would pay on every later
                # envelope. Pinning here keeps "Award 1 of 3" honest.
                rule["max_awards"] = 1
                rule.pop("unlimited", None)
        elif rtype == "milestone":
            step = rr.get("step")
            if not isinstance(step, (int, float)) or isinstance(step, bool) or not (
                    COMP_MIN_MILESTONE_STEP <= int(step) <= COMP_MAX_MILESTONE_STEP):
                abort_problem(
                    422, "Invalid milestone",
                    "A milestone needs a step of at least "
                    f"{COMP_MIN_MILESTONE_STEP} "
                    f"{'XP' if metric_kind == 'skill' else 'kills'}.")
            rule["step"] = int(step)
        elif rtype == "time_under":
            if metric_kind != "boss":
                abort_problem(422, "Invalid bonus rule",
                              "Kill-time bonuses only apply to a boss race.")
            threshold = rr.get("threshold_ms")
            if not isinstance(threshold, (int, float)) or not (
                    COMP_MIN_TIME_THRESHOLD_MS <= int(threshold)
                    <= COMP_MAX_TIME_THRESHOLD_MS):
                abort_problem(422, "Invalid bonus time",
                              "The bonus kill time must be between one game "
                              "tick and six hours.")
            rule["threshold_ms"] = int(threshold)
            npc_name = str(rr.get("npc") or "").strip()
            canonical = _canonical_npc(s, npc_name) if npc_name else None
            if canonical is None and len(canonical_npcs) == 1:
                canonical = canonical_npcs[0]  # single-boss race: implied
            if canonical is None or \
                    " ".join(canonical.strip().lower().split()) not in npc_norms:
                abort_problem(422, "Invalid bonus rule",
                              "A kill-time bonus must name one of the "
                              "race's bosses.")
            rule["npc"] = canonical
        elif rtype in ("party", "learner"):
            if metric_kind != "boss":
                abort_problem(422, "Invalid bonus rule",
                              "Clanmate and learner bonuses only apply to a "
                              "boss race.")
            rule.update(_validated_kill_rule(rtype, rr))
        else:
            abort_problem(
                422, "Invalid bonus rule",
                "Bonus rule type must be one of "
                + ", ".join(f"'{t}'" for t in COMP_BONUS_RULE_TYPES) + ".")
        rules.append(rule)
    if rules:
        out["bonus_rules"] = rules
    # web_event_tasks.config is a TEXT column (~64KB). Item-bearing bonus rules
    # make that reachable for the first time on this path — validate_task_payload
    # has always guarded its own writes, but the competition config never went
    # through it, so the guard has to be repeated here.
    if len(json.dumps(out)) > MAX_CONFIG_BYTES:
        abort_problem(
            422, "Configuration too large",
            "This event's bonus rules are too large to store — reduce the "
            "number of items or bonus rules.")
    return out


def validate_task_payload(s, body: dict) -> dict:
    """Validate + normalize a full task create payload.

    Returns normalized kwargs for ``EventTask`` (target/target_value/config as
    the engine expects them); raises 422 problems otherwise.
    """
    ttype = body.get("type")
    if ttype == "competition":
        # The race task is managed by the event itself (created/updated via
        # the competition settings, services/competition_setup.py) — direct
        # task-route writes would desync it from the event's WOM linkage.
        abort_problem(422, "Managed task",
                      "The competition race task is managed by the event — "
                      "edit it from the event's Competition settings.")
    target = (body.get("target") or "").strip()
    tv = body.get("target_value")
    config = _parse_config(body.get("config"))
    passthrough = {k: config.pop(k) for k in _PASSTHROUGH_KEYS if config and k in config}
    progress_notify = config.pop("progress_notify", None) if config else None
    if progress_notify not in (None, ""):
        if progress_notify not in PROGRESS_NOTIFY_MODES:
            abort_problem(
                422, "Invalid config",
                f"progress_notify must be one of {list(PROGRESS_NOTIFY_MODES)}.",
            )
        # Preserved across the per-type config rebuilds below, like bingo_auto.
        passthrough["progress_notify"] = progress_notify
    # Whether a duplicate pet counts (utils.duplicate_pets). Read before the
    # per-type branches, which rebuild config from scratch, and folded back
    # in after them where the task can be credited by a pet.
    duplicate_pets_flag = (config or {}).get(duplicate_pets.CONFIG_KEY)
    if duplicate_pets_flag is not None and not isinstance(duplicate_pets_flag, bool):
        abort_problem(422, "Invalid config",
                      f"'{duplicate_pets.CONFIG_KEY}' must be true or false.")
    # Repeatable task (utils.task_repeat): popped before the per-type branches
    # rebuild config, folded back in at the end once the final shape is known.
    repeat_flag = config.pop(task_repeat.CONFIG_KEY, None) if config else None
    repeat_max = config.pop(task_repeat.MAX_KEY, None) if config else None
    once_each = config.pop(task_repeat.ONCE_EACH_KEY, None) if config else None
    if once_each is not None and not isinstance(once_each, bool):
        abort_problem(422, "Invalid config",
                      f"'{task_repeat.ONCE_EACH_KEY}' must be true or false.")
    if repeat_flag is not None and not isinstance(repeat_flag, bool):
        abort_problem(422, "Invalid config",
                      f"'{task_repeat.CONFIG_KEY}' must be true or false.")
    if repeat_max is not None and (
            not isinstance(repeat_max, int) or isinstance(repeat_max, bool)
            or not (task_repeat.MIN_MAX_COMPLETIONS <= repeat_max
                    <= task_repeat.MAX_MAX_COMPLETIONS)):
        abort_problem(
            422, "Invalid repeat limit",
            "The most times a task can be completed must be a whole number "
            f"from {task_repeat.MIN_MAX_COMPLETIONS} to "
            f"{task_repeat.MAX_MAX_COMPLETIONS:,}, or empty for no limit.")
    if config == {}:
        config = None

    if ttype == "item_collection":
        kind = (config or {}).get("kind")
        # Optional source-NPC restriction and pet flags ride in the SAME config
        # object; captured up front because each branch rebuilds it from scratch.
        raw_source_npcs = (config or {}).get("source_npcs")
        raw_item_npcs = (config or {}).get("item_npcs")
        # Names in the list that are PETS (credited from pet submissions, not
        # drops/clogs). Validated against the pet taxonomy during entry
        # canonicalization; found_pets collects the canonical spellings.
        pet_names = _pet_name_request_set((config or {}).get("pet_items"))
        found_pets: dict = {}
        # Whether a DT2 Gold ring counts as the vestige it rolls toward
        # (utils.vestige_rings). Default on; only ``false`` is stored.
        vestige_rings_flag = (config or {}).get(vestige_rings.CONFIG_KEY)
        # Items counted once per drop, whatever the stack (utils.per_drop).
        per_drop_raw = (config or {}).get(per_drop.CONFIG_KEY)
        if per_drop_raw is not None and (
                not isinstance(per_drop_raw, list)
                or not all(isinstance(n, str) for n in per_drop_raw)
                or len(per_drop_raw) > MAX_CONFIG_ITEMS):
            abort_problem(422, "Invalid config",
                          f"'{per_drop.CONFIG_KEY}' must be a list of item names "
                          f"(at most {MAX_CONFIG_ITEMS}).")
        if vestige_rings_flag is not None and not isinstance(vestige_rings_flag, bool):
            abort_problem(422, "Invalid config",
                          f"'{vestige_rings.CONFIG_KEY}' must be true or false.")
        # Per-item partial points on a distinct-item list (utils.partial_points).
        partial_item_points = (config or {}).get(partial_points.CONFIG_KEY)
        if not partial_points.valid(partial_item_points):
            abort_problem(
                422, "Invalid partial points",
                "Points per item must be a whole number from "
                f"{partial_points.MIN_ITEM_POINTS} to {partial_points.MAX_ITEM_POINTS:,}, "
                "or empty to pay a share of the task's points.")
        if kind is not None and kind not in ITEM_CONFIG_KINDS:
            abort_problem(
                422, "Invalid config",
                f"Item collection config kind must be one of {list(ITEM_CONFIG_KINDS)}.",
            )
        if config is not None and kind == "any_path":
            paths, tv = _validated_paths(s, config.get("paths"),
                                         pet_names=pet_names, found_pets=found_pets)
            config = {"kind": "any_path", "paths": paths}
            target = ""
        elif config is not None and kind == "groups":
            groups, tv = _validated_groups(s, config.get("groups"),
                                           pet_names=pet_names, found_pets=found_pets)
            config = {"kind": "groups", "groups": groups}
            target = ""
        elif config is not None and kind is not None:
            config = {
                "kind": kind,
                "items": _validated_item_entries(
                    s, config.get("items"), with_points=(kind == "point_collection"),
                    pet_names=pet_names, found_pets=found_pets,
                ),
            }
            target = ""
            if kind == "any_of":
                # "Any N from the list" — quantities fold, so a stack of a
                # listed item counts its size. Default: any single one.
                tv = _require_target_value(tv if tv is not None else 1, what="Quantity")
            elif kind == "any_of_distinct":
                # "Any N DIFFERENT items from the list" — each item counts
                # once, so the goal can't exceed how many different items the
                # list holds (the list itself isn't deduplicated; a name given
                # twice is still one item). Default: any single one.
                different = len({" ".join(e["item_name"].lower().split())
                                 for e in config["items"]})
                tv = _require_target_value(tv if tv is not None else 1,
                                           what="Number of different items",
                                           hi=different)
            elif kind in ("all_of", "assembly"):
                tv = len(config["items"])
            else:  # point_collection — points threshold to reach
                tv = _require_target_value(tv, what="Points goal")
        else:
            # Single item — plain ``target``, no ``kind``. A kind-less config
            # carrying only source_npcs (the single-item source restriction)
            # also lands here — but a config that has multi-item structure yet
            # forgot its ``kind`` is a malformed list task, not a silent narrow.
            if config is not None and (
                config.get("items") or config.get("groups") or config.get("paths")
            ):
                abort_problem(
                    422, "Invalid config",
                    f"Item collection config kind must be one of {list(ITEM_CONFIG_KINDS)}.",
                )
            canonical = _canonical_item(s, target)
            if not canonical:
                abort_problem(
                    422, "Unknown item",
                    f"'{target or '(empty)'}' is not in the item database — the exact "
                    "in-game item name is required.",
                )
            target = canonical
            tv = _require_target_value(tv if tv is not None else 1, what="Quantity")
            sources = _validated_source_npcs(s, raw_source_npcs)
            config = {"source_npcs": sources} if sources else None
        # Per-item source restriction (multi-item kinds): validate the item_npcs
        # map against the normalized item list and attach it. Single-item tasks
        # (no kind) use source_npcs above instead. Pets are excluded — they have
        # no drop source, and their canonical names land in config.pet_items.
        if config is not None and config.get("kind"):
            if found_pets:
                config["pet_items"] = sorted(found_pets.values())
            allowed_items = _config_item_name_set(config) - set(found_pets.keys())
            item_npcs = _validated_item_npcs(s, raw_item_npcs, allowed_items)
            if item_npcs:
                config["item_npcs"] = item_npcs
        # Kept only where it means something: the task lists a vestige, and
        # not Gold ring itself (a listed ring only ever counts as a ring).
        # Otherwise the switch is dropped rather than stored stale.
        # Kept only for names the task actually lists (not pets: a pet is
        # always one), in their canonical spelling; dropped when empty.
        if per_drop_raw:
            spelled = {**_config_item_names(config or {}),
                       **({target.lower(): target} if target else {})}
            wanted = {str(n).strip().lower() for n in per_drop_raw if str(n).strip()}
            kept = sorted(spelled[k] for k in wanted
                          if k in spelled and k not in found_pets)
            if kept:
                config = {**(config or {}), per_drop.CONFIG_KEY: kept}
        listed = _config_item_name_set(config or {}) | {target.lower()}
        if (vestige_rings_flag is False
                and vestige_rings.RING_NAME not in listed
                and any(vestige_rings.is_vestige(name) for name in listed)):
            config = {**(config or {}), vestige_rings.CONFIG_KEY: False}
        # Kept only on the kinds that read it; dropped elsewhere, not stored stale.
        if (partial_item_points is not None and config is not None
                and partial_points.applies(config.get("kind"))):
            config = {**config, partial_points.CONFIG_KEY: partial_item_points}

    elif ttype in ("kc_target", "pb_target"):
        # kc_target: optionally several NPCs (config.npcs) — a kill of ANY of
        # them counts toward the one kill-count goal. pb_target stays single.
        npcs_raw = (config or {}).get("npcs") if ttype == "kc_target" else None
        if npcs_raw is not None:
            if not isinstance(npcs_raw, list) or not npcs_raw:
                abort_problem(422, "Invalid config",
                              "'npcs' must be a non-empty array of NPC names.")
            if len(npcs_raw) > MAX_KC_NPCS:
                abort_problem(422, "Invalid config",
                              f"At most {MAX_KC_NPCS} NPCs per kill-count task.")
        names = [str(n) for n in npcs_raw] if npcs_raw is not None else [target]
        if ttype == "kc_target":
            _reject_shallow_doom_kc(names)
        canonical_npcs, unknown = [], []
        for name in names:
            # kc_target lists support "a kill of ANY counts", so a source alias
            # ("Wintertodt") expands to its member NPCs. pb_target stays exact.
            for real in expand_source_names(name) if ttype == "kc_target" else [name]:
                canonical = _canonical_npc(s, real)
                if not canonical:
                    unknown.append(str(real).strip() or "(empty)")
                elif canonical not in canonical_npcs:
                    canonical_npcs.append(canonical)
        if unknown:
            abort_problem(
                422, "Unknown NPC(s)",
                "Not found in the NPC database (exact in-game names required): "
                + ", ".join(sorted(set(unknown))[:10]),
            )
        target = canonical_npcs[0]
        what = "Kill count" if ttype == "kc_target" else "Target time (seconds)"
        tv = _require_target_value(tv, what=what)
        if ttype == "pb_target":
            # Completion requirement: beat it N times / N unique players /
            # the whole team. Absent (or times ×1) keeps the legacy
            # config-free complete-on-first-match task.
            mode = (config or {}).get("mode")
            if mode is not None and mode not in PB_COMPLETION_MODES:
                abort_problem(
                    422, "Invalid config",
                    f"PB completion mode must be one of {list(PB_COMPLETION_MODES)}.")
            if mode == "whole_team":
                config = {"mode": "whole_team"}
            elif mode in ("times", "unique_players"):
                need = _require_target_value(
                    (config or {}).get("need", 1),
                    what="Times to beat it" if mode == "times" else "Unique players",
                    hi=MAX_PB_NEED)
                config = ({"mode": mode, "need": need}
                          if mode == "unique_players" or need > 1 else None)
            else:
                config = None
        else:
            # A single-NPC list collapses to plain target semantics
            # (config-free), so the engine's legacy per-task KC state keys
            # stay stable.
            config = {"npcs": canonical_npcs} if len(canonical_npcs) > 1 else None

    elif ttype in ("xp_target", "skill_target"):
        skill = _SKILL_BY_NORM.get(target.lower())
        if not skill:
            abort_problem(422, "Unknown skill", f"'{target or '(empty)'}' is not an OSRS skill.")
        target = skill
        if ttype == "xp_target":
            tv = _require_target_value(tv, what="XP goal")
        else:
            tv = _require_target_value(tv, what="Target level", lo=2, hi=99)
        config = None

    elif ttype == "loot_value":
        tv = _require_target_value(tv, what="GP goal")
        sources = []
        for name in ((config or {}).get("source_npcs") or ([target] if target else [])):
            for real in expand_source_names(str(name)):
                canonical = _canonical_npc(s, real)
                if not canonical:
                    abort_problem(
                        422, "Unknown NPC",
                        f"'{str(real).strip() or '(empty)'}' is not in the NPC database — the "
                        "exact in-game NPC name is required.",
                    )
                if canonical not in sources:
                    sources.append(canonical)
        target = ""
        # Rebuilt from scratch (unknown keys are dropped), so the review floor
        # has to be carried across explicitly or it would never reach the engine.
        rebuilt = {"source_npcs": sources} if sources else {}
        rebuilt.update(_min_value_keys(config, what="Minimum drop value"))
        config = rebuilt or None

    elif ttype == "pet_collection":
        from utils.osrs_pets import canonical_pet_name, pet_categories
        if target:
            # Specific pet: must be a catalogued pet (misc included). The
            # matcher compares by name, so we snap it to the canonical spelling.
            canonical = canonical_pet_name(target)
            if not canonical:
                abort_problem(
                    422, "Unknown pet",
                    f"'{target or '(empty)'}' is not a known OSRS pet.",
                )
            target = canonical
            tv = _require_target_value(tv if tv is not None else 1, what="Quantity")
            config = None
        else:
            # Explicit pet list (a category preset the builder customized —
            # add/remove individual pets). Names snap to canonical spellings;
            # misc pets are allowed (listing one is deliberate, like a
            # specific-pet target).
            pets = (config or {}).get("pets")
            categories = (config or {}).get("categories")
            if pets is not None and categories is not None:
                abort_problem(422, "Invalid config",
                              "Provide either 'pets' or 'categories', not both.")
            if pets is not None:
                if not isinstance(pets, list) or not pets:
                    abort_problem(422, "Invalid config",
                                  "'pets' must be a non-empty array of pet names.")
                canonical_pets, seen = [], set()
                for name in pets:
                    canonical = canonical_pet_name(str(name))
                    if not canonical:
                        abort_problem(
                            422, "Unknown pet",
                            f"'{str(name).strip() or '(empty)'}' is not a known OSRS pet.",
                        )
                    if canonical not in seen:
                        seen.add(canonical)
                        canonical_pets.append(canonical)
                config = {"pets": sorted(canonical_pets)}
            # Category / any-pet: validate the requested category keys, if any.
            elif categories is not None:
                if not isinstance(categories, list) or not categories:
                    abort_problem(422, "Invalid config",
                                  "'categories' must be a non-empty array of pet categories.")
                known = set(pet_categories())
                bad = sorted({c for c in categories if c not in known})
                if bad:
                    abort_problem(
                        422, "Invalid config",
                        f"Unknown pet categor{'y' if len(bad) == 1 else 'ies'}: "
                        f"{', '.join(bad)}. Valid: {sorted(known)}.",
                    )
                config = {"categories": sorted(set(categories))}
            else:
                config = None  # bare "any pet" (misc excluded)
            target = ""
            tv = _require_target_value(tv if tv is not None else 1, what="Number of pets")

    elif ttype == "ca_target":
        target, tv, config = _validated_ca_target(s, target, tv, config)

    elif ttype == "slayer_target":
        target, tv, config = _validated_slayer_target(s, target, tv, config)

    elif ttype in ("ehp_target", "ehb_target"):
        tv = _require_target_value(tv, what="Target " + ttype[:3].upper())
        config = None

    elif ttype == "loot_sweep":
        # One task = one boss/"set". Scoring params + item list live in config;
        # target/target_value are unused (the task never "completes").
        config = _validated_loot_sweep(s, config)
        target = ""
        tv = None

    else:  # custom — free-form manual task
        if tv is not None and (not isinstance(tv, int) or isinstance(tv, bool) or tv < 0):
            abort_problem(422, "Invalid target value", "target_value must be a non-negative integer.")
        target = target[:120]

    # Stored only where a pet can credit the task, and only when it differs
    # from the default (duplicates count), so in practice only ``false``.
    # A task that loses its last pet drops the key rather than keeping it stale.
    if (isinstance(duplicate_pets_flag, bool)
            and duplicate_pets_flag != duplicate_pets.default_for(ttype)
            and duplicate_pets.has_pet_goal(ttype, config)):
        config = {**(config or {}), duplicate_pets.CONFIG_KEY: duplicate_pets_flag}
    if repeat_flag is True:
        if not task_repeat.eligible(ttype, config):
            abort_problem(
                422, "Can't repeat this task",
                "Only tasks that count up can repeat: an item or any-of list, "
                "points from a list, kills, XP gained, loot value, pets, combat "
                "achievements, slayer tasks, kills under a time, or a manual "
                "task. Sets, groups, either-or tasks, levels and "
                "unique-player goals finish once.")
        config = {**(config or {}), task_repeat.CONFIG_KEY: True}
        if repeat_max is not None:
            config[task_repeat.MAX_KEY] = repeat_max
    # "Each one counts once per team": a rule about repeating, so refused
    # rather than dropped anywhere it would do nothing.
    if once_each is True:
        if repeat_flag is not True or not task_repeat.once_each_eligible(
                ttype, target, config):
            abort_problem(
                422, "Can't count each one once",
                f"'{task_repeat.ONCE_EACH_KEY}' only works on a repeatable task "
                "that accepts several pets or items: any pet, a pet category, a "
                "list of pets, or any item from a list.")
        options = config.get("pets") or config.get("items") or ()
        if options and tv and tv > len(options):
            abort_problem(
                422, "Can't be finished",
                f"Each one counts once per team, but the goal is {tv} and only "
                f"{len(options)} are listed.")
        config[task_repeat.ONCE_EACH_KEY] = True
    config = {**(config or {}), **passthrough} or None
    serialized = json.dumps(config) if config else None
    # web_event_tasks.config is a MySQL TEXT column (~64KB). A pathological
    # config (e.g. a 100-item task each restricted to ~100 source NPCs, or a
    # huge loot_sweep) can overflow it and 500 on save — reject early with a
    # clear message instead.
    if serialized is not None and len(serialized) > MAX_CONFIG_BYTES:
        abort_problem(
            422, "Configuration too large",
            "This task's configuration is too large to store — reduce the number of "
            "items or restricted source NPCs.",
        )
    return {
        "target": target[:120] or None,
        "target_value": tv,
        "config": serialized,
    }
