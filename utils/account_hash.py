"""Account hashes that do not identify a real OSRS account.

The official client reports ``-1`` while logged out, and never ``0`` for a
logged-in Jagex account. Private-server (RSPS) clients that bundle our plugin
report ``0`` for every character on them. Before this check, every one of
those characters resolved to the single player row holding hash ``0``
("Coins", 5752128): 805k drops worth 7.19B GP, impossible PBs and slayer XP
from at least seven different characters.

Submissions carrying one of these hashes are refused outright, and no
player row is ever created or matched by one.
"""
from __future__ import annotations

#: ``0``: private-server clients. ``-1``: the official client, logged out.
UNUSABLE_ACCOUNT_HASHES = frozenset({"0", "-1"})

UNUSABLE_HASH_MESSAGE = (
    "Submissions are only accepted from the official Old School RuneScape game."
)


def is_unusable_account_hash(value) -> bool:
    """True when ``value`` is a hash that cannot identify a real account.

    Missing or empty hashes are not judged here; callers keep their own
    handling of those.
    """
    if value is None:
        return False
    return str(value).strip() in UNUSABLE_ACCOUNT_HASHES
