"""How many people were on the kill a drop came from, for ``{team_size}``.

Which sources have a team at all is the split allowlist (utils/split_policy:
raid chests, duo bosses, team bosses). Everywhere else "nearby players" are
strangers in the same slayer cave, so there is no size to show.

* **Raids:** the party size the game reported. No evidence, no size.
* **Duo bosses** (Yama, Royal Titans): instanced, so anyone there is the
  partner.
* **Team bosses** (Nex, God Wars, wilderness): only a count of players within
  20 tiles at the kill, which can include bystanders or miss someone who left,
  so it is written "~5".

Not ``npc_names.canonical_team_size``: that names a personal best *board*, and
files every Royal Titans time under Solo and every Yama time under 2.
"""

from __future__ import annotations

from typing import Optional, Sequence

from utils.npc_names import team_size_cap
from utils.split_policy import CATEGORY_DUO_BOSS, CATEGORY_RAID

SOLO = "Solo"


def drop_team_size(category: Optional[str], npc_name: Optional[str], *,
                   players: Optional[Sequence[str]] = None,
                   split_size: Optional[int] = None,
                   raid_party_size: Optional[int] = None,
                   roster_source: Optional[str] = None,
                   reports_nearby: bool = False) -> Optional[str]:
    """"Solo", "3", "~5", or None when there is nothing trustworthy to say.

    ``players`` excludes the receiver. ``reports_nearby``: the drop came from a
    client that lists nearby players, so an empty list means nobody was there.
    """
    if not category:
        return None
    named = len(players or [])
    source = str(roster_source or "").strip().lower()

    if category == CATEGORY_RAID:
        if source == "solo" or raid_party_size == 1:
            return SOLO
        size = max(raid_party_size or 0, split_size or 0, named + 1 if named else 0)
        if size < 2:
            return None
        cap = team_size_cap(npc_name)
        if cap and cap > 1:
            size = min(size, cap)
        # The plugin never saw the raid's own roster and scanned the room.
        return f"~{size}" if source == "proximity-fallback" else str(size)

    if split_size:
        return str(split_size)  # the submitter said so
    if not named:
        return SOLO if reports_nearby else None
    if category == CATEGORY_DUO_BOSS:
        return "2"
    return f"~{named + 1}" if reports_nearby else str(named + 1)
