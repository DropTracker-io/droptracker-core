"""Players opting out of a group's membership (ticket #571).

Membership is otherwise decided for the player: the clan's Wise Old Man roster
sync (db/ops._sync_group_from_wom) adds anyone on it, and re-claiming an RSN in
a clan's Discord attaches that clan (db/player_claims). A player who has left
a clan whose WOM group still lists them could not get out, and a staff member
removing the row by hand only lasted until the next sync.

An opt-out (db/models/group_opt_out.PlayerGroupOptOut) is the player's say:

* :func:`leave_group` records it and removes the membership now, including
  the user's own row when no other account of theirs is still in the group
  (Player.remove_group).
* :meth:`Player.add_group` refuses while it exists, so no sync or claim
  puts the player back. That is the only gate; every membership write goes
  through it.
* :func:`rejoin_group` clears it. It does not re-add the player: whatever
  would normally make them a member (the next roster sync, a claim in the
  clan's server) does that.

The site-wide DropTracker group (id 2) holds every player and is not a clan,
so it cannot be left.

Only the Discord user that owns the player may do either; clan admins cannot
clear a member's opt-out.
"""
from __future__ import annotations

from typing import Iterable, Optional

GLOBAL_GROUP_ID = 2


class OptOutError(Exception):
    """A request this module refuses. ``code`` maps to an HTTP status in the route."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def is_opted_out(sess, player_id: int, group_id: int) -> bool:
    """True when ``player_id`` has opted out of ``group_id``."""
    if group_id == GLOBAL_GROUP_ID:
        return False
    from db.models.group_opt_out import PlayerGroupOptOut

    row = (
        sess.query(PlayerGroupOptOut.id)
        .filter(PlayerGroupOptOut.player_id == player_id,
                PlayerGroupOptOut.group_id == group_id)
        .first()
    )
    return row is not None


def _owned_player(sess, user_id: int, player_id: int):
    from db.models.player import Player

    player = sess.query(Player).filter(Player.player_id == player_id).first()
    # user_id 0 is a real user (the owner): compare, never test truthiness.
    if player is None or player.user_id is None or int(player.user_id) != int(user_id):
        raise OptOutError("not_found", "That account isn't linked to you.")
    return player


def _group(sess, group_id: int):
    from db.models.group import Group

    if group_id == GLOBAL_GROUP_ID:
        raise OptOutError("not_allowed", "Every account is part of the global DropTracker group.")
    group = sess.query(Group).filter(Group.group_id == group_id).first()
    if group is None:
        raise OptOutError("not_found", "That group doesn't exist.")
    return group


def leave_group(sess, *, user_id: int, player_id: int, group_id: int) -> dict:
    """Opt ``player_id`` out of ``group_id`` and drop the membership now.

    Idempotent. Commits. Returns ``{"opted_out": True, "was_member": bool}``.
    """
    from db.models.group_opt_out import PlayerGroupOptOut

    player = _owned_player(sess, user_id, player_id)
    group = _group(sess, group_id)

    if not is_opted_out(sess, player_id, group_id):
        sess.add(PlayerGroupOptOut(player_id=player_id, group_id=group_id, user_id=user_id))
        sess.flush()

    # remove_group also takes the user's own row when no other account of
    # theirs is left in the group, and commits.
    was_member = bool(player.remove_group(group))
    if not was_member:
        sess.commit()
    return {"opted_out": True, "was_member": was_member}


def rejoin_group(sess, *, user_id: int, player_id: int, group_id: int) -> dict:
    """Clear ``player_id``'s opt-out of ``group_id``. Commits.

    Does not add the player back; the roster sync or a claim does that.
    Returns ``{"cleared": bool}``.
    """
    from db.models.group_opt_out import PlayerGroupOptOut

    _owned_player(sess, user_id, player_id)
    if group_id == GLOBAL_GROUP_ID:
        return {"cleared": False}
    deleted = (
        sess.query(PlayerGroupOptOut)
        .filter(PlayerGroupOptOut.player_id == player_id,
                PlayerGroupOptOut.group_id == group_id)
        .delete(synchronize_session=False)
    )
    sess.commit()
    return {"cleared": bool(deleted)}


def memberships_for_user(sess, user_id: int) -> list[dict]:
    """Each of the user's accounts, the clans it is in and the ones it left.

    ``[{"id", "name", "groups": [{"id", "name"}], "opted_out": [{"id", "name", "since"}]}]``
    The global group is left out of both lists.
    """
    from db.models.associations import user_group_association as uga
    from db.models.group import Group
    from db.models.group_opt_out import PlayerGroupOptOut
    from db.models.player import Player

    players = (
        sess.query(Player.player_id, Player.player_name)
        .filter(Player.user_id == user_id)
        .order_by(Player.player_name.asc())
        .all()
    )
    pids = [int(p[0]) for p in players]
    member_rows: Iterable = []
    opt_rows: Iterable = []
    if pids:
        member_rows = (
            sess.query(uga.c.player_id, Group.group_id, Group.group_name)
            .join(Group, Group.group_id == uga.c.group_id)
            .filter(uga.c.player_id.in_(pids), Group.group_id != GLOBAL_GROUP_ID)
            .order_by(Group.group_name.asc())
            .all()
        )
        opt_rows = (
            sess.query(PlayerGroupOptOut.player_id, Group.group_id, Group.group_name,
                       PlayerGroupOptOut.created_at)
            .join(Group, Group.group_id == PlayerGroupOptOut.group_id)
            .filter(PlayerGroupOptOut.player_id.in_(pids))
            .order_by(Group.group_name.asc())
            .all()
        )

    by_player: dict[int, dict] = {
        int(pid): {"id": int(pid), "name": name, "groups": [], "opted_out": []}
        for pid, name in players
    }
    for pid, gid, gname in member_rows:
        by_player[int(pid)]["groups"].append({"id": int(gid), "name": gname})
    for pid, gid, gname, since in opt_rows:
        by_player[int(pid)]["opted_out"].append({
            "id": int(gid),
            "name": gname,
            "since": since.isoformat() if since is not None else None,
        })
    return [by_player[pid] for pid in pids]


def opted_out_player_ids(sess, group_id: int, player_ids: Optional[Iterable[int]] = None) -> set[int]:
    """Players who opted out of ``group_id`` (optionally limited to ``player_ids``)."""
    from db.models.group_opt_out import PlayerGroupOptOut

    q = sess.query(PlayerGroupOptOut.player_id).filter(PlayerGroupOptOut.group_id == group_id)
    if player_ids is not None:
        ids = [int(p) for p in player_ids]
        if not ids:
            return set()
        q = q.filter(PlayerGroupOptOut.player_id.in_(ids))
    return {int(r[0]) for r in q.all()}
