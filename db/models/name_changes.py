"""Record a name change whenever a player row is renamed (web170a).

Names are changed in half a dozen places (identity resolution on intake, the
WOM member sync, the manual repair scripts), so the history is taken at the
one point they all pass through: the flush that writes the row. Registered
on import of ``db.models``, which every process does.

A spelling-only change is not a name change. The game treats ``-``, ``_`` and
a space as one character and ignores case, and the stored spelling is
"restored" between those forms routinely.
"""
from datetime import datetime

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session as _Session


def is_rename(old, new) -> bool:
    """Whether two stored names are different names to the game."""
    if not old or not new:
        return False
    try:
        from utils.format import normalize_player_display_equivalence as fold

        return fold(str(old)).lower() != fold(str(new)).lower()
    except Exception:
        return str(old).strip().lower() != str(new).strip().lower()


def _record_renames(session, _flush_context, _instances) -> None:
    try:
        from .player import Player
        from .stat_derived import PlayerNameChange

        renamed_users = set()
        for row in list(session.dirty):
            if not isinstance(row, Player) or row.player_id is None:
                continue
            history = inspect(row).attrs.player_name.history
            if not history.has_changes() or not history.deleted or not history.added:
                continue
            old, new = history.deleted[0], history.added[0]
            if is_rename(old, new):
                session.add(PlayerNameChange(player_id=row.player_id, old_name=str(old)[:20],
                                             new_name=str(new)[:20], created_at=datetime.utcnow()))
                if row.user_id is not None:
                    renamed_users.add(row.user_id)
        if renamed_users:
            # Discord nicknames that show this account (suggestion #305). Same
            # transaction, so the job exists exactly when the rename does.
            from services.auto_nickname import request_refresh

            with session.no_autoflush:
                for user_id in renamed_users:
                    request_refresh(session, user_id, commit=False)
    except Exception:
        # History is a nicety; it must never be why a rename fails to save.
        pass


event.listen(_Session, "before_flush", _record_renames)
