"""Pure Loot Rush standings for one clan event. No persistence or callbacks.

The caller supplies a stable event roster and group-specific drop decisions.
It owns authorization, world/recurrence checks and moderation. Mark rejected,
hidden or deleted records excluded, retaining their original drop ID. Rebuild
from the latest snapshot after edits. All timestamps are UTC epoch seconds.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Rules:
    group_id: int
    start: int
    end: int
    ranking: Literal["total_gp", "largest_drop"]
    credit: Literal["full_value", "recorded_shares"]
    competitors: Literal["individual", "team"]
    # None explicitly means all tracked sources. Selected IDs include variants.
    npc_ids: frozenset[int] | None

    def __post_init__(self):
        if self.start >= self.end:
            raise ValueError("empty event window")
        if self.ranking not in ("total_gp", "largest_drop"):
            raise ValueError("unknown ranking")
        if self.credit not in ("full_value", "recorded_shares"):
            raise ValueError("unknown credit policy")
        if self.competitors not in ("individual", "team"):
            raise ValueError("unknown competitor type")
        if self.npc_ids is not None and not self.npc_ids:
            raise ValueError("select at least one source")


@dataclass(frozen=True)
class Entrant:
    joined_at: int
    team_id: int | None = None
    left_at: int | None = None

    def eligible(self, when: int) -> bool:
        return self.joined_at <= when and (self.left_at is None or when < self.left_at)


@dataclass(frozen=True)
class Drop:
    group_id: int
    drop_id: int
    received_at: int
    npc_id: int | None
    recipient_id: int
    total_gp: int  # Already includes stack quantity.
    # None means unresolved. An empty tuple means explicitly confirmed solo.
    # Resolved pairs include the recipient's own share, unlike raw DropSplit rows.
    shares: tuple[tuple[int, int], ...] | None = None
    revision: int = 0
    excluded: bool = False


@dataclass(frozen=True)
class Standing:
    competitor_id: int
    gp: int
    rank: int | None  # No placement for zero GP.


@dataclass(frozen=True)
class Result:
    standings: tuple[Standing, ...]
    pending_ids: tuple[int, ...]


def _latest(group_id: int, drops: Iterable[Drop]) -> Iterable[Drop]:
    latest = {}
    conflicts = set()
    for drop in drops:
        if drop.group_id != group_id:
            continue
        previous = latest.get(drop.drop_id)
        if previous is None or drop.revision > previous.revision:
            latest[drop.drop_id] = drop
            conflicts.discard(drop.drop_id)
        elif drop.revision == previous.revision and drop != previous:
            conflicts.add(drop.drop_id)
    if conflicts:
        raise ValueError(f"conflicting drop revisions for {sorted(conflicts)}")
    return latest.values()


def credits_for_drop(drop: Drop, policy: str) -> dict[int, int] | None:
    if type(drop.total_gp) is not int or drop.total_gp < 0:
        raise ValueError("expected nonnegative integer GP")
    if policy == "full_value" or drop.shares == ():
        return {drop.recipient_id: drop.total_gp}
    if drop.shares is None:
        return None

    credits = {}
    for player, gp in drop.shares:
        if type(gp) is not int or gp < 0 or player in credits:
            raise ValueError("invalid or duplicate player share")
        credits[player] = gp
    if drop.recipient_id not in credits or sum(credits.values()) > drop.total_gp:
        raise ValueError("missing recipient or overallocated shares")
    # Untracked shares and integer rounding can leave a remainder.
    return credits


def score(rules: Rules, roster: Mapping[int, Entrant], drops: Iterable[Drop]) -> Result:
    """Fold resolved shares per drop and competitor before summing or taking max."""
    competitors = {}
    for player, entrant in roster.items():
        key = entrant.team_id if rules.competitors == "team" else player
        if key is None:
            raise ValueError("team event requires a team for each entrant")
        competitors[player] = key
    totals = dict.fromkeys(competitors.values(), 0)
    pending = []
    for drop in _latest(rules.group_id, drops):
        if drop.excluded or not rules.start <= drop.received_at < rules.end:
            continue
        if rules.npc_ids is not None and drop.npc_id not in rules.npc_ids:
            continue
        credits = credits_for_drop(drop, rules.credit)
        if credits is None:
            pending.append(drop.drop_id)
            continue

        per_drop = Counter()
        for player, gp in credits.items():
            if player in roster and roster[player].eligible(drop.received_at):
                per_drop[competitors[player]] += gp
        for key, gp in per_drop.items():
            if rules.ranking == "largest_drop":
                totals[key] = max(totals[key], gp)
            else:
                totals[key] += gp

    rows = []
    for index, (key, gp) in enumerate(sorted(totals.items(), key=lambda x: (-x[1], x[0])), 1):
        rank = rows[-1].rank if rows and rows[-1].gp == gp else index
        rows.append(Standing(key, gp, rank if gp else None))
    return Result(tuple(rows), tuple(sorted(pending)))


def source_at(config, timestamp):
    """Score by drop time, including delayed submissions and later replays."""
    state = config.get("_tracking")
    if not state:
        return config["sources"]
    for past in state["history"]:
        if timestamp < past["until"]:
            state = past
            break
    if not state["slots"]:
        return state["sources"]
    for slot in state["slots"]:
        if slot["start"] <= timestamp < slot["end"]:
            return slot["sources"]
    return None


def public_tracking(config, timestamp, starts_at):
    """Never serialize history or unrevealed IDs into a public snapshot."""
    state = config.get("_tracking")
    if not state:
        return {"rules": config}
    started = timestamp >= starts_at
    current = source_at(config, timestamp) if started else None
    rules = {k: v for k, v in config.items() if k != "_tracking"}
    # A gap has no active NPCs. Keep the version-one rules shape for old clients.
    rules["sources"] = current or {"mode": "all"}
    slots = [
        slot for slot in state["slots"]
        if started and (state["reveal"] == "event" or slot["start"] <= timestamp)
    ]
    return {"rules": rules, "rotation": slots, "paused": current is None}
