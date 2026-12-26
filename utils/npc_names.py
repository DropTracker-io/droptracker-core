"""NPC name normalization — the single spelling-insensitive identity rule.

Different submission sources spell the same boss differently ("Tombs of
Amascut: Expert Mode" vs "Tombs of Amascut Expert Mode"; "Chambers of Xeric
(Challenge mode)" vs "... Challenge Mode"), which historically split one boss
across several ``npc_list`` rows (suggestion #50). Everything that matches or
groups NPCs by name should compare **slugs**, not raw strings.

The slug rule here MUST stay equivalent to ``web_api.common.slugify`` and the
front-end ``apps/web/lib/slug.ts`` — the nice-URL system resolves the same
slugs. This module is intentionally dependency-free (stdlib ``re`` only) so it
is importable from the bot stack, the intake processors, and web_api alike.
"""
from __future__ import annotations

import re

_NONALNUM = re.compile(r"[^a-z0-9]+")

#: Raid difficulty variants that share the base raid's wiki drop table.
#: Used to expand a boss "family" (base + modes) for drop-table fallback.
MODE_SUFFIXES = ("challenge-mode", "hard-mode", "expert-mode", "entry-mode")


def npc_slug(name: str | None) -> str:
    """lowercase → non-alphanumeric runs to '-' → trim leading/trailing '-'.

    ``"Chambers of Xeric (Challenge mode)"`` and
    ``"Chambers of Xeric Challenge Mode"`` both yield
    ``"chambers-of-xeric-challenge-mode"``.
    """
    if not name:
        return ""
    return _NONALNUM.sub("-", str(name).lower()).strip("-")


def strip_the(slug: str) -> str:
    """Drop a leading "the-": sources disagree on the article ("The Whisperer"
    vs "Whisperer", "The Hueycoatl" vs "Hueycoatl")."""
    return slug[4:] if slug.startswith("the-") and len(slug) > 4 else slug


#: Alternate boss names → canonical match key (both sides in the-stripped slug
#: space). The plugin PB path names the boss NPC while the drop path names the
#: activity, splitting one boss across unrelated names.
NPC_ALIASES = {
    "crystalline-hunllef": "gauntlet",           # The Gauntlet
    "corrupted-hunllef": "corrupted-gauntlet",   # The Corrupted Gauntlet
    # The Royal Titans is a duo encounter; the individual titans are tracked
    # under the single encounter "Royal Titans".
    "branda-the-fire-queen": "royal-titans",
    "eldric-the-ice-king": "royal-titans",
    # Activity-tracking sources (plugin >= 5.5.0 synthetic drops) — protect
    # against shorthand spellings from future intake paths.
    "mta": "mage-training-arena",
    "agility-pyramid-laps": "agility-pyramid",
    "trawling": "deep-sea-trawling",
    # Stray catalogue row 13952 "NPC Reward pool (Tempoross)" (ticket #456).
    # It collapses into the real reward pool in NPC pickers so it can't be
    # chosen as a manual-submission source.
    "npc-reward-pool-tempoross": "reward-pool-tempoross",
    # The Colosseum's PB ("Colosseum duration") was stored under the final
    # boss while its loot lands on the activity, splitting one board in two
    # (bug #140). The activity is the canonical row.
    "sol-heredit": "fortis-colosseum",
}

#: Multi-boss encounters where the plugin/source may name the individual boss
#: NPC that was killed, but we track everything under one encounter row. Unlike
#: the slug ``NPC_ALIASES`` above (which only helps when there is NO exact
#: npc_list row), these members DO have their own npc_list rows, so the rewrite
#: must happen up front — before the exact-name lookup — to land drops on the
#: encounter's npc_id and display name. Keyed/valued by display name.
ENCOUNTER_NAME_ALIASES = {
    "Branda the Fire Queen": "Royal Titans",
    "Eldric the Ice King": "Royal Titans",
    # The plugin's chat-PB path names the boss ("Corrupted challenge duration"
    # -> "Corrupted Hunllef") while its loot path names the activity, and
    # npc_list carries rows for BOTH — so the exact-name lookup used to store
    # Gauntlet PBs on the Hunllef npc_ids, splitting every Gauntlet PB board in
    # two. Mirrors the plugin's own NpcUtilities.canonicalizeSpecialSource.
    "Corrupted Hunllef": "The Corrupted Gauntlet",
    "Crystalline Hunllef": "The Gauntlet",
    # Grotesque Guardians: loot drops from Dusk (the second guardian to die),
    # so RuneLite's NpcLootReceived names "Dusk" while its LootReceived path
    # names the encounter. Both have npc_list rows (7851 / 13960), so without
    # this every GG kill split across two ids — and, because the plugin's own
    # canonicalization only reached one of those paths before v5.4.0, the same
    # kill was submitted twice under two different names.
    "Dusk": "Grotesque Guardians",
    # A manual submission that picked the stray row stored its drop on 13952,
    # and event tasks scoped to the reward pool never matched it.
    "NPC Reward pool (Tempoross)": "Reward pool (Tempoross)",
    # See NPC_ALIASES: Colosseum PBs and loot share the activity's row.
    "Sol Heredit": "Fortis Colosseum",
}

#: npc_list carried the Doom delve levels misspelt "Mokhaitol" until bug #140.
#: Names saved before the rename (group Hall of Fame lists, event tasks) still
#: reach the corrected rows.
LEGACY_NAME_FIXES = {
    f"Doom of Mokhaitol (Level: {level})": f"Doom of Mokhaiotl (Level: {level})"
    for level in range(1, 9)
}
# Hall of Fame lists also carry the boss itself with the same misspelling.
LEGACY_NAME_FIXES["Doom of Mokhaitol"] = "Doom of Mokhaiotl"
# The game calls the Venator superior "Blood-starved venator"; npc_list row
# 15770 carried "Superior venator" until ticket #615, and event tasks and
# library entries saved before the rename still say so.
LEGACY_NAME_FIXES["Superior venator"] = "Blood-starved venator"
ENCOUNTER_NAME_ALIASES.update(LEGACY_NAME_FIXES)

#: ``ENCOUNTER_NAME_ALIASES`` keyed by slug, so a source that disagrees on
#: capitalisation or punctuation ("corrupted hunllef") still folds.
_ENCOUNTER_ALIASES_BY_SLUG = {
    npc_slug(member): encounter for member, encounter in ENCOUNTER_NAME_ALIASES.items()
}


def canonical_encounter_name(npc_name: str | None) -> str | None:
    """Rewrite an individual encounter-member boss name to its encounter name.

    Returns ``npc_name`` unchanged when it isn't a known encounter member.
    """
    if not npc_name:
        return npc_name
    return _ENCOUNTER_ALIASES_BY_SLUG.get(npc_slug(npc_name), npc_name)


#: Canonical encounter names whose loot can reach intake more than once for a
#: SINGLE kill, because RuneLite delivers it through more than one loot event
#: (a granular NpcLootReceived/ServerNpcLoot *and* a generic LootReceived).
#: Mirrors the plugin's ``NpcUtilities.isMultiPathLootSource`` — the union of
#: its SPECIAL_NPC_NAMES and REMAP_TARGET_NAMES, expressed in canonical form
#: (sub-NPC names fold to these via ``ENCOUNTER_NAME_ALIASES`` first).
#:
#: Membership is what makes same-content duplicate suppression SAFE: ordinary
#: NPCs can legitimately be multi-killed in one tick with identical loot (AoE
#: slayer tasks routinely produce two identical rows in the same second), so
#: content-hash dedup must never apply to them. These encounters cannot be
#: re-killed inside the dedup window, so identical content inside it is always
#: one kill arriving twice.
MULTI_PATH_LOOT_SOURCES = frozenset({
    "Grotesque Guardians",
    "Royal Titans",
    "The Gauntlet",
    "The Corrupted Gauntlet",
    "Araxxor",
    "The Whisperer",
    "Maggot King",
})

_MULTI_PATH_SLUGS = frozenset(npc_slug(name) for name in MULTI_PATH_LOOT_SOURCES)


def is_multi_path_loot_source(npc_name: str | None) -> bool:
    """Whether one kill of this encounter can deliver loot through more than
    one plugin loot event, making identical back-to-back submissions duplicates
    rather than a genuine double kill. Accepts raw or canonical names."""
    if not npc_name:
        return False
    return npc_slug(canonical_encounter_name(npc_name)) in _MULTI_PATH_SLUGS


def npc_match_key(name_or_slug: str | None) -> str:
    """Spelling-, article- and alias-insensitive identity key for an NPC.

    ``"The Gauntlet"``, ``"Crystalline Hunllef"`` and ``"gauntlet"`` all map to
    ``"gauntlet"``. This is the ONLY value two NPC names should ever be
    compared by.
    """
    slug = npc_slug(name_or_slug)
    key = strip_the(slug)
    return NPC_ALIASES.get(key, key)


def npc_match_variants(name_or_slug: str | None) -> list[str]:
    """Every raw slug that shares this NPC's match key, for SQL ``IN`` matching
    (``slug_expr IN :variants``) — aliases can't be computed in SQL, so we
    expand them Python-side instead."""
    key = npc_match_key(name_or_slug)
    if not key:
        return []
    variants = [key, f"the-{key}"]
    for alias, canonical in NPC_ALIASES.items():
        if canonical == key:
            variants.extend((alias, f"the-{alias}"))
    return variants


def npc_primary_variants(name_or_slug: str | None) -> list[str]:
    """The slugs a CANONICAL ``npc_list`` row for this boss would carry — the
    match key and its "the-" article form, with alias spellings excluded.

    Used to break ties in variant lookups: ``npc_match_variants`` deliberately
    includes alias spellings ("crystalline-hunllef"), and several of those have
    their own ``npc_list`` rows with LOWER ids than the encounter row, so an
    ``ORDER BY npc_id`` tie-break lands on the alias ("Gauntlet" resolved to
    Crystalline Hunllef id 9021 instead of The Gauntlet id 13703).
    """
    key = npc_match_key(name_or_slug)
    if not key:
        return []
    return [key, f"the-{key}"]


def npc_base_slug(slug: str) -> str | None:
    """Base-raid slug for a mode-variant slug, else None.

    ``"tombs-of-amascut-expert-mode"`` → ``"tombs-of-amascut"``;
    ``"vorkath"`` → None (not a mode variant).
    """
    for suffix in MODE_SUFFIXES:
        marker = f"-{suffix}"
        if slug.endswith(marker) and len(slug) > len(marker):
            return slug[: -len(marker)]
    return None


def npc_family_tiers(name_or_slug: str | None) -> list[list[str]]:
    """Boss-family slug candidates as priority tiers, each a variant list for
    SQL ``IN`` matching. Used by the drop-table fallback: the wiki table often
    lives on one arbitrary family member (CoX table on the base raid, ToB's on
    Hard Mode).

    Tier 1: this boss itself (spelling / article / alias variants);
    Tier 2: the base raid (when this is a mode variant);
    Tier 3: mode siblings.
    """
    key = npc_match_key(name_or_slug)
    if not key:
        return []
    tiers = [npc_match_variants(key)]
    base = npc_base_slug(key) or key
    if base != key:
        tiers.append(npc_match_variants(base))
    sibling_variants: list[str] = []
    for suffix in MODE_SUFFIXES:
        sib = f"{base}-{suffix}"
        if sib != key:
            sibling_variants.extend(npc_match_variants(sib))
    if sibling_variants:
        tiers.append(sibling_variants)
    return tiers


_TEAM_TRAILERS = re.compile(r"\s*(players?|scaled|s)\s*$", re.IGNORECASE)


def sanitize_team_size(raw) -> str:
    """Normalize a PB team-size label to the canonical encodings.

    The adventure-log path captured raw fragments like ``"(2"``, ``"(2 players)"``,
    ``"5 s"`` / ``"5 scaled"`` — creating parallel PB boards for the same team
    size. Canonical forms: ``"Solo"``, ``"2"``…, ``"11-15"``, ``"6+"``, ``"24+"``.
    """
    s = str(raw if raw is not None else "").strip().strip("`").strip()
    s = s.lstrip("(").rstrip(")").strip()
    s = _TEAM_TRAILERS.sub("", s).strip()
    if s.lower() in ("", "solo", "0", "1"):
        return "Solo"
    return s


#: Party sizes the game itself enforces (or, for one-board encounters, the
#: one board the game keeps), keyed by base match key. A team
#: size above the cap is not a big raid — it is proof the client's roster is
#: contaminated, because these raids publish a fixed number of member slots
#: (ToB five health orbs, ToA eight) and cannot hold more players than that.
#: Chambers of Xeric is deliberately absent: its party has no small fixed
#: ceiling, so "24" there is a real bracket.
RAID_TEAM_SIZE_CAPS = {
    "theatre-of-blood": 5,
    "tombs-of-amascut": 8,
    # The Fractured Archive (2026-10-20): wiki infobox "players = 1-8".
    "fractured-archive": 8,
    # Solo-only encounters: a team time here is the same roster contamination
    # (suggestion #140, 2025-09/10 Hydra, Phosani's and Corrupted Gauntlet rows).
    "alchemical-hydra": 1,
    "phosani-s-nightmare": 1,
    "gauntlet": 1,
    "corrupted-gauntlet": 1,
    # Royal Titans can be duoed, but the game keeps ONE personal best for both
    # and its time messages carry no team size, so a duo board can never be
    # told apart from the solo one. One board, labelled Solo.
    "royal-titans": 1,
}

#: Bosses whose every time lands on ONE board whatever size was sent, keyed by
#: match key -> the canonical team size that board is labelled with.
#:
#: Yama (suggestion #140, 2026-11-13): fought solo or as a duo, one in-game
#: personal best for both, and no solo is ever faster than a duo. Separate
#: Solo and Duo boards only split the same race in two, so it is one board,
#: labelled Duo. Unlike :data:`RAID_TEAM_SIZE_CAPS` this folds *upwards* too:
#: a "Solo" Yama time becomes a "2".
TEAM_SIZE_FOLDS = {
    "yama": "2",
}

#: Leading integer of a canonical team-size token — "6" and the low end of the
#: "6+" / "11-15" brackets. A bracket is over the cap when its *lowest* member
#: already is.
_TEAM_SIZE_LEAD = re.compile(r"^(\d+)")


def team_size_cap(npc_name: str | None) -> int | None:
    """Largest team ``npc_name`` can actually be fought in, or None if unbounded.

    Mode variants inherit the base raid's cap: "Theatre of Blood: Hard Mode"
    and "Theatre of Blood: Entry Mode" are both five-player raids.
    """
    key = npc_match_key(npc_name)
    if not key:
        return None
    cap = RAID_TEAM_SIZE_CAPS.get(key)
    if cap is not None:
        return cap
    base = npc_base_slug(key)
    return RAID_TEAM_SIZE_CAPS.get(base) if base else None


def team_size_fold(npc_name: str | None) -> str | None:
    """The single team size every PB at ``npc_name`` is filed under, or None."""
    key = npc_match_key(npc_name)
    if not key:
        return None
    fold = TEAM_SIZE_FOLDS.get(key)
    if fold is not None:
        return fold
    base = npc_base_slug(key)
    return TEAM_SIZE_FOLDS.get(base) if base else None


def clamp_team_size(npc_name: str | None, raw) -> str:
    """``sanitize_team_size`` plus the boss's real party ceiling.

    Plugin 6.0 (commit 9c259fc, 2026-08-04) started bracketing raid PBs by the
    accumulated ``NearbyPlayerTracker`` roster, which is not bounded to one
    raid: names from consecutive runs pile up, so Theatre of Blood times were
    submitted as 6-, 7-, 8- and 9-player raids and the Hall of Fame grew boards
    for team sizes the game cannot produce (suggestion #140).

    Clamping to the ceiling rather than dropping the entry keeps a real kill
    time on a real board. The contaminated count is a union that is always at
    least the true size, so the cap is the closest defensible value; when the
    true team was smaller the time simply ranks low on the capped board rather
    than inventing a phantom one.
    """
    size = sanitize_team_size(raw)
    fold = team_size_fold(npc_name)
    if fold is not None:
        return fold
    cap = team_size_cap(npc_name)
    if cap is None or size == "Solo":
        return size
    if cap == 1:
        return "Solo"
    lead = _TEAM_SIZE_LEAD.match(size)
    if lead and int(lead.group(1)) > cap:
        return str(cap)
    return size


#: Team-size brackets the game reports in place of an exact head count, keyed by
#: base match key, as ``(low, high_or_None, label)`` spans in ascending order.
#:
#: These activities do not store a personal best per exact team size — the game
#: buckets them, and the completion message carries only the bucket's own label
#: ("Team size: 16-23 players"). A bare integer inside a bucket's span is
#: therefore never a real head count; it is a mangled label, and it folds back.
#: Sizes below the first span (Chambers of Xeric 2-10) are genuine exact boards
#: and are left alone.
TEAM_SIZE_BRACKETS = {
    "chambers-of-xeric": ((11, 15, "11-15"), (16, 23, "16-23"), (24, None, "24+")),
    "nightmare": ((6, None, "6+"),),
}


def team_size_brackets(npc_name: str | None) -> tuple:
    """Bracket spans for ``npc_name``, or ``()`` when it has none.

    Mode variants inherit the base activity's brackets, so Challenge Mode
    Chambers buckets exactly like the base raid.
    """
    key = npc_match_key(npc_name)
    if not key:
        return ()
    brackets = TEAM_SIZE_BRACKETS.get(key)
    if brackets is not None:
        return brackets
    base = npc_base_slug(key)
    return TEAM_SIZE_BRACKETS.get(base, ()) if base else ()


def bracket_team_size(npc_name: str | None, size: str) -> str:
    """Fold a bare head count into the bracket label the game would report.

    The plugin's chat parser matched only the leading digits of a bracket, so
    "Team size: 16-23 players" was submitted as "16" while the same raid's
    adventure-log and clan-broadcast lines kept "16-23" — one raid, two boards
    (suggestion #153). Folding on the server heals every client at once, which
    matters because players run the plugin-hub pinned build and pick up a
    plugin fix only after the pin moves.

    Already-canonical labels ("16-23", "24+", "Solo") are not digits and pass
    through untouched.
    """
    brackets = team_size_brackets(npc_name)
    if not brackets or not size.isdigit():
        return size
    count = int(size)
    for low, high, label in brackets:
        if count >= low and (high is None or count <= high):
            return label
    return size


def canonical_team_size(npc_name: str | None, raw) -> str:
    """The one team-size label a PB row for ``npc_name`` should ever carry.

    Sanitizes the raw fragment, clamps it to the boss's real party ceiling and
    folds it into the game's own bracket. Every path that writes
    ``personal_best.team_size`` must go through this, because that column is
    part of the row's identity: two spellings of one team size are two boards.
    """
    return bracket_team_size(npc_name, clamp_team_size(npc_name, raw))


def npc_slug_sql_expr(column: str) -> str:
    """SQL computing ``npc_slug(column)`` (MariaDB/MySQL 8 REGEXP_REPLACE).

    ``column`` is interpolated verbatim — trusted column references only.
    Mirrors ``web_api.common.slug_sql_expr``; duplicated here so the intake
    path never imports the web_api package.
    """
    return f"TRIM(BOTH '-' FROM REGEXP_REPLACE(LOWER({column}), '[^a-z0-9]+', '-'))"


def npc_primary_rank_sql_expr(column: str, param: str = "primary_variants") -> str:
    """ORDER BY term sorting canonical spellings of a match key ahead of alias
    spellings (0 before 1). Bind ``param`` to ``npc_primary_variants(name)``
    with an expanding ``bindparam``, alongside the ``npc_match_variants`` list
    the ``IN`` filter uses.

    Must come BEFORE any "prefer the id with tracked data" term: a boss's
    alias row can pick up stray tracked rows (three misattributed Gauntlet
    drops were enough to make "Gauntlet" resolve to Crystalline Hunllef), and
    that must never outvote the encounter's own row.
    """
    return f"(CASE WHEN {npc_slug_sql_expr(column)} IN :{param} THEN 0 ELSE 1 END)"
