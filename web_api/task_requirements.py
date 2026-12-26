"""Team-independent "what actually counts for this task" resolution.

``web_api/event_breakdown.py`` answers *how far one team has got*; this module
answers the question that comes first and had no surface at all: **which
items, pets or NPCs satisfy this task?** A task like "obtain any 3 pets" over
a 39-name allow-list rendered as a single line of prose — the list existed
only in the raw config JSON, so a participant could not tell a qualifying pet
from a non-qualifying one, and an organiser could not proof-read what they had
built.

Split the same way as :mod:`web_api.task_tiles`:

- :func:`requirement_spec` — task dict → unresolved groups (names only, pure)
- :func:`build_requirements` — spec + name→id maps → the serialized payload

Group shape deliberately mirrors ``TaskBreakdownGroup`` (mode / need / unit /
items) minus the per-team progress fields, so one frontend component renders
both the static requirement list and the live checklist.

The engine helpers (``_config_item_entries``, ``_parse_requirement_groups``)
are imported lazily inside functions — the unit-test conftest stubs
``services`` in ``sys.modules``, so a module-level import breaks collection.
"""

from __future__ import annotations

from utils import duplicate_pets, task_repeat, vestige_rings
from utils.task_progress import DISTINCT_ITEM_KINDS
from web_api.task_tiles import (
    _fmt_num,
    _fmt_time,
    _norm,
    _parse_config,
    pet_collection_names,
)

# Metric task types: no item checklist, just a single target line.
_METRIC_SUMMARY = {
    "kc_target": "KC",
    "xp_target": "XP",
    "ehp_target": "EHP",
    "ehb_target": "EHB",
}


def _entry_fields(entry) -> tuple[int, object]:
    """(required quantity, points) from one config item entry."""
    required, points = 1, None
    if isinstance(entry, dict):
        if entry.get("quantity"):
            try:
                required = max(int(entry["quantity"]), 1)
            except (TypeError, ValueError):
                required = 1
        if entry.get("points") is not None:
            points = entry.get("points")
    return required, points


def _item(name: str, entry=None, required_default: int = 1) -> dict:
    required, points = _entry_fields(entry)
    if required == 1 and required_default > 1:
        required = required_default
    out = {"name": name, "required": required}
    if points is not None:
        out["points"] = points
    return out


def _group(mode: str, items: list, need: int, *, label=None, unit=None) -> dict:
    # An any_of_distinct group goes on the wire as any_of + distinct (clients
    # parse ``mode`` as a strict enum), the same shape as the flat kind.
    if mode == "any_of_distinct":
        out = {"mode": "any_of", "need": need, "items": items, "distinct": True}
    else:
        out = {"mode": mode, "need": need, "items": items}
    if label:
        out["label"] = label
    if unit:
        out["unit"] = unit
    return out


def _display_names(config: dict, norms) -> dict:
    """normalized name → the original-cased spelling as authored in the config.

    ``_config_item_entries`` keys by the normalized name, which is what the
    matcher compares — but showing a player "twisted bow" instead of "Twisted
    bow" reads like a bug, so recover the authored spelling."""
    out: dict = {}

    def _scan(seq) -> None:
        for it in seq or []:
            raw = it if isinstance(it, str) else (
                (it or {}).get("item_name") or (it or {}).get("name")
                if isinstance(it, dict) else None)
            if raw:
                out.setdefault(_norm(raw), str(raw).strip())

    _scan(config.get("items"))
    _scan(config.get("any_of"))
    for group in config.get("groups") or []:
        if isinstance(group, dict):
            _scan(group.get("items"))
    for path in config.get("paths") or []:
        if isinstance(path, dict):
            _scan(path.get("items"))
            for group in path.get("groups") or []:
                if isinstance(group, dict):
                    _scan(group.get("items"))
    return {n: out.get(n, n) for n in norms}


def _group_label(mode: str, need: int) -> str:
    """Heading for one requirement group of a ``groups``/``any_path`` config."""
    if mode == "all_of":
        return "All of"
    if mode == "any_of_distinct":
        return f"Any {need} different" if need > 1 else "Any of"
    return f"Any {need} of" if need > 1 else "Any of"


def _item_collection_groups(task: dict, config: dict, need: int) -> tuple[list, list]:
    """(groups, paths) for an item_collection task — the same three shapes the
    breakdown reconstructs: multi-group ``groups``, either/or ``paths``, and
    the flat any_of/any_of_distinct/all_of/assembly/point_collection list."""
    from services.event_engine import _config_item_entries, _parse_requirement_groups

    kind = config.get("kind")
    entries = _config_item_entries(config)

    def _named(norms, entries_map, required_default=1):
        names = _display_names(config, list(norms))
        return [_item(names[n], entries_map.get(n), required_default) for n in norms]

    if kind == "groups":
        return [
            _group(mode, _named(sorted(names), entries), grp_need,
                   label=_group_label(mode, grp_need))
            for mode, names, grp_need in _parse_requirement_groups(config)
        ], []

    if kind == "any_path":
        from services.event_engine import _is_points_path, _path_need, _path_point_weights

        paths = []
        for path in config.get("paths") or []:
            if not isinstance(path, dict):
                continue
            path_need = _path_need(path)
            if path.get("metric"):
                unit = "KC" if path["metric"] == "kc" else "GP"
                paths.append({
                    "label": path.get("label") or f"{_fmt_num(path_need)} {unit}",
                    "metric": path["metric"], "unit": unit, "need": path_need,
                    "npcs": [str(n).strip() for n in (path.get("npcs") or [])
                             if str(n).strip()],
                    "groups": [],
                })
            elif _is_points_path(path):
                weights = _path_point_weights(path)
                names = _display_names(config, list(weights))
                paths.append({
                    "label": path.get("label") or f"{_fmt_num(path_need)} pts",
                    "need": path_need, "npcs": [],
                    "groups": [_group("points",
                                      [_item(names[n], {"points": w})
                                       for n, w in weights.items()],
                                      path_need, label="Points", unit="pts")],
                })
            else:
                groups = [
                    _group(mode, _named(sorted(names), entries), grp_need,
                           label=_group_label(mode, grp_need))
                    for mode, names, grp_need in _parse_requirement_groups(path)
                ]
                paths.append({
                    "label": path.get("label") or f"Path {len(paths) + 1}",
                    "need": sum(g["need"] for g in groups), "npcs": [],
                    "groups": groups,
                })
        return [], paths

    if entries:
        distinct = kind == "any_of_distinct"
        if kind in DISTINCT_ITEM_KINDS and not distinct:
            mode, label, unit = "all_of", "All of", None
        elif kind == "point_collection":
            mode, label, unit = "points", "Points", "pts"
        elif distinct:
            # "Any N of" whose items each count once — flagged so a client can
            # say so; the label already does for clients that don't.
            mode, unit = "any_of", None
            label = f"Any {need} different" if need > 1 else "Any of"
        else:
            mode = "any_of"
            label = f"Any {need} of" if need > 1 else "Any of"
            unit = None
        # A single-item any_of ("6000× Vial of blood") is a counted goal, so
        # the group need belongs on the item row. Never for a distinct list:
        # one copy of an item is all it can ever contribute.
        single = need if mode == "any_of" and not distinct and len(entries) == 1 else 1
        names = _display_names(config, list(entries))
        items = [_item(names[n], entries[n], single) for n in entries]
        group_need = len(items) if mode == "all_of" else need
        group = _group(mode, items, group_need, label=label, unit=unit)
        if distinct:
            group["distinct"] = True
        return [group], []

    # Config-less single target: "Collect 3× Twisted bow".
    target = (task.get("target") or "").strip()
    if target:
        return [_group("count", [_item(target, None, need)], need)], []
    return [], []


def requirement_spec(task: dict) -> dict:
    """Pure: a task dict → its unresolved requirement spec.

    Returns ``{"type", "kind", "summary", "groups": [...], "paths": [...],
    "npcs": [name], "notes": [str]}``. Icon ids are the caller's job
    (:func:`build_requirements`); ``spec_requirement_names`` reports what needs
    resolving."""
    ttype = task.get("type")
    config = _parse_config(task.get("config"))
    target = (task.get("target") or "").strip()
    tv = task.get("target_value")
    try:
        need = max(int(tv), 1) if tv is not None else 1
    except (TypeError, ValueError):
        need = 1

    out: dict = {
        "type": ttype,
        "kind": config.get("kind"),
        "summary": "",
        "groups": [],
        "paths": [],
        "npcs": [],
        "notes": [],
    }

    if ttype == "pet_collection":
        names = pet_collection_names(task, config)
        if target:
            out["summary"] = (f"Obtain {need}× {names[0] if names else target}"
                              if need > 1 else f"Obtain {names[0] if names else target}")
            out["groups"] = [_group("count", [_item(names[0] if names else target,
                                                    None, need)], need)]
        else:
            label = f"Any {need} of" if need > 1 else "Any of"
            out["summary"] = (
                f"Obtain any {need} of these {len(names)} pets" if need > 1
                else f"Obtain any one of these {len(names)} pets")
            out["groups"] = [_group("any_of", [_item(n) for n in names], need,
                                    label=label)]
        # The matcher's duplicate gate is invisible in the config and is the
        # single most common "why didn't this count?" question on pet tasks,
        # so say which way this task goes (config.duplicate_pets).
        out["notes"].append(
            "Duplicate pets count too: a pet drop counts even if the account "
            "already owns that pet."
            if duplicate_pets.duplicates_count(ttype, config) else
            "Only pets you obtain during the event count. A duplicate of a "
            "pet the account already owns does not.")
        if task_repeat.once_each(ttype, target, config):
            out["notes"].append(
                "Each different pet counts once per team. Another copy of a pet "
                "your team already got in this event adds nothing.")
        if not target and not config.get("pets") and not config.get("categories"):
            out["notes"].append(
                "Holiday and joke pets (the “misc” category) are excluded "
                "unless the task lists them explicitly.")
        return out

    if ttype == "item_collection":
        groups, paths = _item_collection_groups(task, config, need)
        out["groups"], out["paths"] = groups, paths
        total = sum(len(g["items"]) for g in groups) or sum(
            len(g["items"]) for p in paths for g in p["groups"])
        kind = config.get("kind")
        if paths:
            out["summary"] = "Complete any ONE of these paths"
        elif kind == "any_of_distinct":
            out["summary"] = (f"Collect any {need} different items from these {total}"
                              if need > 1 else f"Collect any one of these {total} items")
            # The one question this mode exists to answer ("why didn't my
            # second Mooleta count?"), stated where the player looks first.
            out["notes"].append(
                "Each item counts once. Another copy of an item your team "
                "already has doesn't add progress.")
        elif kind in DISTINCT_ITEM_KINDS:
            out["summary"] = f"Collect all {total} items"
        elif kind == "point_collection":
            out["summary"] = f"Score {_fmt_num(need)} points from these {total} items"
        elif kind == "groups":
            out["summary"] = "Satisfy every requirement group"
        elif total > 1:
            out["summary"] = f"Collect any {need} from these {total} items"
        elif target:
            out["summary"] = f"Collect {need}× {target}" if need > 1 else f"Collect {target}"
        if kind in ("groups", "any_path") and any(
                g.get("distinct") for g in groups + [g for p in paths for g in p["groups"]]):
            out["notes"].append(
                "In an \"Any N different\" requirement each item counts once. "
                "Another copy of an item your team already has doesn't add "
                "progress there.")
        if task_repeat.once_each(ttype, target, config):
            out["notes"].append(
                "Each different item counts once per team. Another copy of an "
                "item your team already has adds nothing.")
        sources = [str(n).strip() for n in (config.get("source_npcs") or [])
                   if str(n).strip()]
        out["npcs"] = sources
        if sources:
            out["notes"].append(
                "Only drops from " + ", ".join(sources) + " count.")
        per_item = {k: v for k, v in (config.get("item_npcs") or {}).items() if v}
        if per_item:
            out["notes"].append(
                f"{len(per_item)} of these items only count from a specific source.")
        if config.get("pet_items"):
            out["notes"].append(
                "Pets in this list are credited from the pet drop itself, not "
                "from a collection-log entry.")
            # On by default; the note matters most when it's off.
            out["notes"].append(
                "A duplicate of a pet the account already owns counts too."
                if duplicate_pets.duplicates_count(ttype, config) else
                "Duplicate pets don't count here. Only a pet the account "
                "didn't already own does.")
        # The DT2 pity rings (utils.vestige_rings) credit a listed vestige
        # without the ring appearing anywhere in the list, so say which way
        # this task goes: the ring is the classic "why did that count?". A
        # list that names Gold ring itself needs no note: a ring is a ring.
        listed = [_norm(i["name"]) for g in groups for i in g["items"]] + [
            _norm(i["name"]) for p in paths for g in p["groups"] for i in g["items"]]
        if (vestige_rings.RING_NAME not in listed
                and any(vestige_rings.is_vestige(name) for name in listed)):
            out["notes"].append(
                "A Gold ring from a vestige's boss counts as that vestige. A "
                "player's rings and the vestige they lead to count once."
                if vestige_rings.rings_count(config) else
                "Gold rings don't count toward vestiges on this task. Only the "
                "vestige itself does.")
        return out

    if ttype == "loot_value":
        sources = [str(n).strip() for n in (config.get("source_npcs") or [])
                   if str(n).strip()] or ([target] if target else [])
        out["npcs"] = sources
        out["summary"] = f"Accumulate {_fmt_num(tv)} GP" + (
            " from " + ", ".join(sources) if sources else " of loot")
        return out

    if ttype == "kc_target":
        npcs = [str(n).strip() for n in (config.get("npcs") or []) if str(n).strip()]
        out["npcs"] = npcs or ([target] if target else [])
        who = " / ".join(out["npcs"]) or target
        out["summary"] = f"{_fmt_num(tv)} kills at {who}" if tv else who
        if len(out["npcs"]) > 1:
            out["notes"].append("Kills at any of these count toward the same total.")
        return out

    if ttype == "pb_target":
        out["npcs"] = [target] if target else []
        base = f"Beat {_fmt_time(tv)} at {target}" if tv else target
        mode = config.get("mode")
        if mode == "whole_team":
            base += " — every team member"
        elif mode == "unique_players":
            base += f" — {_fmt_num(config.get('need') or 1)} different players"
        elif mode == "times" and (config.get("need") or 1) != 1:
            base += f" — {_fmt_num(config.get('need'))} separate times"
        out["summary"] = base
        return out

    if ttype in ("xp_target", "skill_target"):
        out["summary"] = (f"Reach level {tv} {target}" if ttype == "skill_target"
                          else f"Gain {_fmt_num(tv)} {target} XP")
        return out

    if ttype == "ca_target":
        _combat_achievement_spec(target, config, need, out)
        return out

    if ttype == "slayer_target":
        # The masters and assignments a task accepts are its label's job; this
        # only keeps an automatic task from reading as an organiser's.
        out["summary"] = (f"Complete {_fmt_num(need)} slayer tasks" if need > 1
                          else "Complete a slayer task")
        return out

    if ttype in _METRIC_SUMMARY:
        out["summary"] = f"Reach {_fmt_num(tv)} {_METRIC_SUMMARY[ttype]}"
        return out

    if ttype == "loot_sweep":
        return _loot_sweep_spec(task, config, out)

    out["summary"] = task.get("label") or ""
    out["notes"].append("Completed by an organiser, not automatically.")
    return out


#: How many achievements a list task names before it says "and N more".
_CA_NAMES_SHOWN = 25


def _combat_achievement_spec(target: str, config: dict, need: int, out: dict) -> None:
    """Which combat achievements a ``ca_target`` task counts, and how often."""
    if target:
        out["summary"] = f"Complete the “{target}” combat achievement" + (
            f" {_fmt_num(need)} times" if need > 1 else "")
        out["notes"].append(
            "Already completed it before the event? Turn on repeat completion for "
            "combat achievements in the game settings and it counts again.")
        return
    names = [str(n).strip() for n in (config.get("task_names") or []) if str(n).strip()]
    monsters = [str(m).strip() for m in (config.get("monsters") or []) if str(m).strip()]
    tiers = [str(t).strip() for t in (config.get("tiers") or []) if str(t).strip()]
    out["npcs"] = monsters
    what = (" / ".join(tiers) + " " if tiers else "") + "combat achievement"
    where = " at " + ", ".join(monsters) if monsters else (
        f" from these {len(names)}" if names else "")
    out["summary"] = (f"Complete {_fmt_num(need)} {what}s{where}" if need > 1
                      else f"Complete any {what}{where}")
    if names:
        shown = names[:_CA_NAMES_SHOWN]
        more = len(names) - len(shown)
        out["notes"].append("Counts: " + ", ".join(shown)
                            + (f" and {more} more." if more > 0 else "."))
    if need > 1:
        out["notes"].append(
            "Each player can count an achievement once. Teammates who complete "
            "the same one each add to the total.")


# Mirrors services.loot_sweep's defaults (that module can't be imported here:
# the unit-test conftest stubs ``services``).
_SWEEP_DECAY_PERCENT = 20
_SWEEP_TIERS = 5


def _as_int(value, default: int, lo: int | None = None) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(n, lo) if lo is not None else n


def _pts(value) -> str:
    return _fmt_num(value) if value is not None else "0"


def _times(n: int) -> str:
    return "once" if n == 1 else ("twice" if n == 2 else f"up to {n} times")


def _loot_sweep_spec(task: dict, config: dict, out: dict) -> dict:
    """A Loot Sweep set: every listed drop scores, less on each repeat, and
    collecting a group's required items pays its bonus. One requirement group
    per sweep group (its scoring extras in a group of their own), so the
    organiser can proof-read points and bonuses without opening the editor."""
    decay = _as_int(config.get("decay_percent"), _SWEEP_DECAY_PERCENT, 0)
    geometric = config.get("decay_mode") == "geometric"
    set_bonus = _as_int(config.get("set_bonus_points"), 0, 0)
    set_bonus_max = _as_int(config.get("set_bonus_max"), _SWEEP_TIERS, 1)
    groups_raw = config.get("groups")
    if not groups_raw and config.get("items"):
        # v1 back-compat: one flat group carrying the set bonus.
        groups_raw = [{"label": config.get("label") or "", "npcs": config.get("npcs") or [],
                       "bonus_points": set_bonus, "bonus_max": set_bonus_max,
                       "items": config.get("items")}]
        set_bonus = 0
    groups = [g for g in (groups_raw or []) if isinstance(g, dict) and g.get("items")]

    npcs: list = []
    total_items = 0
    caps: set = set()
    batched = pets = per_drop = False
    multi = len(groups) > 1
    for g in groups:
        g_npcs = [str(n).strip() for n in (g.get("npcs") or []) if str(n).strip()]
        for n in g_npcs:
            if n not in npcs:
                npcs.append(n)
        gating, extras = [], []
        for it in g.get("items") or []:
            if isinstance(it, str):
                it = {"item_name": it}
            if not isinstance(it, dict):
                continue
            name = str(it.get("item_name") or it.get("name") or "").strip()
            if not name:
                continue
            apt = _as_int(it.get("awards_per_tier"), 1, 1)
            batched = batched or apt > 1
            caps.add(_as_int(it.get("max_awards"), _SWEEP_TIERS * apt, 1)
                     if it.get("max_awards") is not None else _SWEEP_TIERS * apt)
            pets = pets or it.get("source") == "pet"
            per_drop = per_drop or it.get("per_drop") is True
            if it.get("source") in ("xp", "kc"):
                # XP / kill-count entry: every `per` is one receipt.
                per = _as_int(it.get("per"), 1, 1)
                unit = (f"{it.get('skill') or ''} XP".strip() if it.get("source") == "xp"
                        else ("kill" if per == 1 else "kills"))
                name = f"{name} (every {_fmt_num(per)} {unit})"
            entry = {"name": name, "required": _as_int(it.get("required"), 1, 1),
                     "points": it.get("points") if it.get("points") is not None else 1}
            (extras if it.get("counts_for_group") is False else gating).append(entry)
        total_items += len(gating) + len(extras)
        # A one-group set is named by the task; a meta-set's groups by their
        # own label (Ahrim, Dharok, ...), else their bosses.
        name = str(g.get("label") or "").strip() or ("" if multi else (task.get("label") or ""))
        head = name or ", ".join(g_npcs[:3]) or "This set"
        bonus = _as_int(g.get("bonus_points"), 0, 0)
        bonus_max = _as_int(g.get("bonus_max"), _SWEEP_TIERS, 1)
        if gating:
            label = head
            if bonus:
                what = "it" if len(gating) == 1 else f"all {len(gating)}"
                label += f": collect {what} for +{_pts(bonus)}, {_times(bonus_max)}"
            out["groups"].append(_group("all_of", gating, len(gating), label=label))
        if extras:
            out["groups"].append(_group(
                "any_of", extras, 0,
                label=f"{head}: extras (score, not needed for the bonus)"))

    out["npcs"] = npcs
    out["summary"] = (
        f"Score points for each of these {total_items} drops"
        + (f" across {len(groups)} groups" if multi else "")
        + (" from " + ", ".join(npcs[:4]) + (" and more" if len(npcs) > 4 else "")
           if npcs else ""))

    if decay:
        if geometric:
            out["notes"].append(
                f"Each item scores its full points the first time, then {decay}% "
                f"less than the time before on each repeat.")
        else:
            steps = [max(100 - i * decay, 0) for i in range(_SWEEP_TIERS)]
            out["notes"].append(
                "Each item scores its full points the first time, then less on "
                "repeats: " + ", ".join(f"{p}%" for p in steps) + ".")
    else:
        out["notes"].append("Every repeat of an item scores its full points.")
    if len(caps) == 1:
        out["notes"].append(f"An item stops scoring after {next(iter(caps))} receipts.")
    elif caps:
        out["notes"].append(
            f"An item stops scoring after its cap, between {min(caps)} and "
            f"{max(caps)} receipts depending on the item.")
    if batched:
        out["notes"].append(
            "Some items score full points for several receipts before the "
            "first step down.")
    if npcs:
        out["notes"].append(
            "Only drops from each group's own boss count"
            + (": " + ", ".join(npcs) + "." if len(npcs) <= 6 else "."))
    if any(_as_int(g.get("bonus_points"), 0, 0) for g in groups):
        out["notes"].append(
            "A group's bonus pays each time all its required items have been "
            "collected once more, and steps down on repeats like an item.")
    if set_bonus and multi:
        out["notes"].append(
            f"Clearing every group pays a further +{_pts(set_bonus)}, "
            f"{_times(set_bonus_max)}.")
    if pets:
        out["notes"].append("Pets are credited from the pet drop itself.")
    if per_drop:
        out["notes"].append(
            "Some items count once per drop, however big the stack.")
    return out


def spec_requirement_names(spec: dict) -> tuple[set, set]:
    """(item names, npc names) a requirement spec needs resolved — normalized."""
    items: set = set()
    npcs = {_norm(n) for n in spec.get("npcs") or [] if _norm(n)}
    for group in spec.get("groups") or []:
        items |= {_norm(i["name"]) for i in group["items"] if _norm(i["name"])}
    for path in spec.get("paths") or []:
        npcs |= {_norm(n) for n in path.get("npcs") or [] if _norm(n)}
        for group in path.get("groups") or []:
            items |= {_norm(i["name"]) for i in group["items"] if _norm(i["name"])}
    return items, npcs


def build_requirements(spec: dict, item_ids: dict, npc_ids: dict) -> dict:
    """Serialize a spec into the public ``requirements`` payload, attaching an
    ``icon`` ref to every named item/NPC (``id: None`` when unresolved, so the
    frontend degrades to text rather than a broken image)."""
    def _icon_item(name: str) -> dict:
        return {"type": "item", "id": item_ids.get(_norm(name)), "name": name}

    def _icon_npc(name: str) -> dict:
        """An NPC row is ``{name, icon}`` — the same shape the breakdown's
        metric paths use, so one frontend chip renders both. (Returning a bare
        icon ref here left every NPC chip icon-less: the consumer reads
        ``.icon``, which simply wasn't there.)"""
        return {"name": name,
                "icon": {"type": "npc", "id": npc_ids.get(_norm(name)),
                         "name": name}}

    def _fill(group: dict) -> dict:
        return {**group,
                "items": [{**i, "icon": _icon_item(i["name"])} for i in group["items"]]}

    return {
        "type": spec["type"],
        "kind": spec.get("kind"),
        "summary": spec.get("summary") or "",
        "groups": [_fill(g) for g in spec.get("groups") or []],
        "paths": [{**p,
                   "groups": [_fill(g) for g in p.get("groups") or []],
                   "npcs": [_icon_npc(n) for n in p.get("npcs") or []]}
                  for p in spec.get("paths") or []],
        "npcs": [_icon_npc(n) for n in spec.get("npcs") or []],
        "notes": list(spec.get("notes") or []),
    }
