"""Discord posts for board-game moments that are not a plain dice roll: every
shop item a team uses, a choose-task pick, and the mercy time-out that skips a
stuck task. Each becomes ONE ``event_board_action`` message.

Before 2026-09-28 only the four attacks (freeze, knockback, steal, reroll a
rival's task) were announced, so a team could reroll or skip its own task,
teleport, or even win on an item without Discord saying a word, and players
were left unsure which task a team was actually on. Now every moment that
changes a team's task, position or coming turns is posted, and anything that
lands a team on a new task names it.

The lines are composed here, at enqueue, so the legacy embed and the V2 layout
render the same text. :func:`compose_item_use` / :func:`compose_task_choice` /
:func:`compose_mercy` are pure (unit-tested); the ``announce_*`` wrappers look
up names and enqueue, and never raise into the caller.
"""

from __future__ import annotations

import logging
from typing import Optional

from utils.i18n import group_locale, msg, tr, tr_plural

log = logging.getLogger(__name__)

# The item a rival's ward can name in its ``blocks`` list, as players say it.
_ATTACK_NAMES = {
    "freeze_opponent": msg("freeze"),
    "knockback": msg("knockback"),
    "steal_item": msg("steal"),
    "reroll_opponent_task": msg("task reroll"),
}


def _b(text) -> str:
    return f"**{text}**"


def _tiles(n: int, loc: str) -> str:
    return tr_plural(n, "{count} tile", "{count} tiles", loc)


def _turns(n: int, loc: str) -> str:
    return tr_plural(n, "{count} turn", "{count} turns", loc)


def _move_lines(summary: dict, *, whose: Optional[str] = None,
                rolled: bool = False, loc: str = "en") -> list:
    """What a move did, as lines: the dice (when ``rolled``), the tiles, any
    roadblock / ladder / checkpoint / overshoot / toll it met, then the win or
    the new task. ``whose`` names the team in the new-task line when it is not
    the acting team (a knockback victim)."""
    from services.boardgame_engine import turn_notification_data
    from services.event_notifications import BOARD_TURN_LINE_KEYS

    summary = summary or {}
    turn = turn_notification_data(team_id=0, roll=summary)
    lines = []
    dice = summary.get("dice") or []
    if rolled and dice:
        lines.append("\U0001F3B2 " + tr("Rolled `{dice}`", loc, dice=turn['dice_str']))
    if summary.get("from") is not None and summary.get("to") is not None:
        lines.append(tr("Tile `{tile_from}` → `{tile_to}`", loc,
                        tile_from=summary['from'], tile_to=summary['to']))
    lines.extend(str(turn[k]) for k in BOARD_TURN_LINE_KEYS if turn.get(k))
    if summary.get("won"):
        lines.append("\U0001F3C6 " + tr("Reached the finish. The board is theirs!", loc))
    elif summary.get("task_label"):
        label = (tr("New task", loc) if not whose
                 else tr("New task for {team}", loc, team=whose))
        lines.append(f"{_b(label)} {summary['task_label']}")
    return lines


def _data(*, title: str, line: str, detail: list, actor: str, result: dict,
          victim: Optional[str] = None, next_task: Optional[str] = None,
          won: bool = False) -> dict:
    return {
        "action_title": title,
        "action_line": line,
        "action_detail_line": "\n".join(x for x in detail if x) or None,
        "team_name": actor,
        "target_team_name": victim,
        "item_name": result.get("item_name"),
        "effect": result.get("effect"),
        "absorbed": bool(result.get("absorbed")),
        "absorbed_by": result.get("absorbed_by"),
        "next_task_label": next_task,
        "won": bool(won),
    }


def compose_item_use(result: dict, actor: str, victim: Optional[str] = None,
                     loc: str = "en") -> Optional[dict]:
    """The event_board_action payload for one item use, or None when there is
    nothing to announce (a refund, or a choose_task draw: that one is posted
    when the team makes its pick). ``loc`` is the language of the post (the
    event's group)."""
    result = result or {}
    if result.get("refunded"):
        return None
    effect = result.get("effect")
    item = _b(result.get("item_name") or tr("an item", loc))
    a = _b(actor)
    v = _b(victim or tr("a rival", loc))
    old = result.get("previous_task_label")
    new = result.get("task_label")
    new_task = _b(tr("New task", loc))
    finish_title = "\U0001F3C6 " + tr("{team} reached the finish!", loc, team=actor)

    if result.get("absorbed"):
        defense = result.get("absorbed_by") or tr("a defense", loc)
        return _data(title="\U0001F6E1️ " + tr("Attack blocked!", loc),
                     line=tr("{victim} blocked {actor}'s {item} with their {defense}!", loc,
                             victim=v, actor=a, item=item, defense=defense),
                     detail=[], actor=actor, victim=victim, result=result)

    if effect == "skip_task":
        roll = result.get("roll") or {}
        line = (tr("{actor} used {item} to skip {task}.", loc, actor=a, item=item, task=_b(old))
                if old else tr("{actor} used {item} to skip their task.", loc, actor=a, item=item))
        detail = (_move_lines(roll, rolled=True, loc=loc) if roll
                  else [tr("Roll the dice to move on.", loc)])
        return _data(title=(finish_title if roll.get("won")
                            else "⏭️ " + tr("Task skipped", loc)),
                     line=line, detail=detail, actor=actor, result=result,
                     next_task=roll.get("task_label"), won=bool(roll.get("won")))

    if effect == "reroll_task":
        line = (tr("{actor} used {item} to reroll {task}.", loc, actor=a, item=item, task=_b(old))
                if old else tr("{actor} used {item} to reroll their task.", loc, actor=a, item=item))
        return _data(title="\U0001F504 " + tr("Task rerolled", loc), line=line,
                     detail=[f"{new_task} {new}" if new else None],
                     actor=actor, result=result, next_task=new)

    if effect in ("advance", "reroll_move"):
        won = bool(result.get("won"))
        if effect == "advance":
            title = "✨ " + tr("Teleport", loc)
            line = (tr("{actor} used {item} to teleport ahead, leaving {task} behind.", loc,
                       actor=a, item=item, task=_b(old)) if old
                    else tr("{actor} used {item} to teleport ahead.", loc, actor=a, item=item))
        else:
            title = "\U0001F501 " + tr("Move rerolled", loc)
            line = (tr("{actor} used {item} to redo their last move, leaving {task} behind.",
                       loc, actor=a, item=item, task=_b(old)) if old
                    else tr("{actor} used {item} to redo their last move.", loc,
                            actor=a, item=item))
        if won:
            title = finish_title
        return _data(title=title, line=line,
                     detail=_move_lines(result, rolled=effect == "reroll_move", loc=loc),
                     actor=actor, result=result, next_task=new, won=won)

    if effect == "knockback":
        tiles = int(result.get("tiles") or 0)
        if old:
            line = tr("{actor} knocked {victim} back {tiles} with {item}, so {task} is gone.",
                      loc, actor=a, victim=v, tiles=_tiles(tiles, loc), item=item, task=_b(old))
        else:
            line = tr("{actor} knocked {victim} back {tiles} with {item}.",
                      loc, actor=a, victim=v, tiles=_tiles(tiles, loc), item=item)
        return _data(title="\U0001F4A5 " + tr("Knocked back", loc), line=line,
                     detail=_move_lines(result, whose=victim or tr("them", loc), loc=loc),
                     actor=actor, victim=victim, result=result, next_task=new)

    if effect == "reroll_opponent_task":
        line = (tr("{actor} used {item} to reroll {victim}'s task ({task}).", loc,
                   actor=a, item=item, victim=v, task=_b(old)) if old
                else tr("{actor} used {item} to reroll {victim}'s task.", loc,
                        actor=a, item=item, victim=v))
        label = tr("New task for {team}", loc, team=victim or tr("them", loc))
        return _data(title="\U0001F52E " + tr("Rival task rerolled", loc), line=line,
                     detail=[f"{_b(label)} {new}" if new else None],
                     actor=actor, victim=victim, result=result, next_task=new)

    if effect == "freeze_opponent":
        rolls = int(result.get("frozen_rolls") or 0)
        if rolls > 1:
            line = tr("{actor} froze {victim} for {rolls} rolls with {item}.", loc,
                      actor=a, victim=v, rolls=_b(rolls), item=item)
        elif rolls:
            line = tr("{actor} froze {victim} for their next roll with {item}.", loc,
                      actor=a, victim=v, item=item)
        else:
            line = tr("{actor} froze {victim} with {item}.", loc, actor=a, victim=v, item=item)
        return _data(title="❄️ " + tr("Frozen!", loc), line=line,
                     detail=[tr("-# Their dice still roll, but the piece stays put.", loc)],
                     actor=actor, victim=victim, result=result)

    if effect == "steal_item":
        stolen = result.get("stolen_item_name")
        line = tr("{actor} stole {stolen} from {victim} with {item}.", loc, actor=a,
                  stolen=_b(stolen) if stolen else tr("an item", loc), victim=v, item=item)
        return _data(title="\U0001F99D " + tr("Item stolen", loc), line=line, detail=[],
                     actor=actor, victim=victim, result=result)

    if effect == "roadblock":
        tile = result.get("roadblock_tile_idx")
        behavior = result.get("behavior") or {}
        stall = int(behavior.get("stall_turns") or 0)
        if stall:
            line = tr("{actor} placed {item} on tile `{tile}`. The next team to reach it "
                      "stops there and loses {turns}.", loc, actor=a, item=item, tile=tile,
                      turns=_turns(stall, loc))
        else:
            line = tr("{actor} placed {item} on tile `{tile}`. The next team to reach it "
                      "stops there.", loc, actor=a, item=item, tile=tile)
        return _data(title="\U0001F6A7 " + tr("Roadblock placed", loc), line=line, detail=[],
                     actor=actor, result=result)

    if effect == "boost_coins":
        mult = int(result.get("boost_multiplier") or 2)
        return _data(title="\U0001F4B0 " + tr("Coin boost", loc),
                     line=tr("{actor} used {item}: coins from their next finished task "
                             "are multiplied by {mult}.", loc, actor=a, item=item, mult=mult),
                     detail=[], actor=actor, result=result)

    if effect == "shield":
        return _data(title="\U0001F6E1️ " + tr("Shield up", loc),
                     line=tr("{actor} raised {item}. The next attack on them will be blocked.",
                             loc, actor=a, item=item),
                     detail=[], actor=actor, result=result)

    if effect == "ward":
        blocks = [b for b in (result.get("blocks") or []) if b]
        if not blocks or "offensive" in blocks:
            line = tr("{actor} used {item}. The next attack aimed at them will be blocked.",
                      loc, actor=a, item=item)
        else:
            what = tr(" or ", loc).join(
                tr(_ATTACK_NAMES[b], loc) if b in _ATTACK_NAMES else b for b in blocks)
            line = tr("{actor} used {item}. The next {what} aimed at them will be blocked.",
                      loc, actor=a, item=item, what=what)
        return _data(title="\U0001F6E1️ " + tr("Ward up", loc), line=line,
                     detail=[], actor=actor, result=result)

    if effect == "cleanse":
        freeze = "freeze_opponent" in (result.get("cleansed") or [])
        unblocked = bool(result.get("unblocked"))
        if freeze and unblocked:
            line = tr("{actor} used {item} and shook off a freeze and broke free of a "
                      "roadblock stall.", loc, actor=a, item=item)
        elif freeze:
            line = tr("{actor} used {item} and shook off a freeze.", loc, actor=a, item=item)
        elif unblocked:
            line = tr("{actor} used {item} and broke free of a roadblock stall.", loc,
                      actor=a, item=item)
        else:
            line = tr("{actor} used {item}, but had nothing to clear.", loc, actor=a, item=item)
        return _data(title="✨ " + tr("Cleansed", loc), line=line,
                     detail=[f"{new_task} {new}" if new else None],
                     actor=actor, result=result, next_task=new)

    if effect == "extra_dice":
        n = int(result.get("extra_dice") or 1)
        return _data(title="\U0001F3B2 " + tr("Extra dice", loc),
                     line=tr_plural(n, "{actor} used {item}: {count} extra die on their next roll.",
                                    "{actor} used {item}: {count} extra dice on their next roll.",
                                    loc, actor=a, item=item),
                     detail=[], actor=actor, result=result)

    if effect == "choose_roll":
        return _data(title="\U0001F3AF " + tr("Roll chosen", loc),
                     line=tr("{actor} used {item}: their next roll will be {roll}.", loc,
                             actor=a, item=item, roll=_b(result.get('chosen_roll'))),
                     detail=[], actor=actor, result=result)

    if effect == "coin_toll":
        per = int(result.get("coins_per_team") or 0)
        return _data(title="\U0001FA99 " + tr("Coin toll armed", loc),
                     line=tr("{actor} used {item}: on their next move, every team they "
                             "pass pays them {coins} coins.", loc, actor=a, item=item,
                             coins=_b(per)),
                     detail=[], actor=actor, result=result)

    if effect == "choose_task":
        return None  # announced by the pick (compose_task_choice)

    return _data(title="\U0001F381 " + tr("Item used", loc),
                 line=tr("{actor} used {item}.", loc, actor=a, item=item),
                 detail=[], actor=actor, result=result)


def compose_task_choice(result: dict, actor: str, loc: str = "en") -> dict:
    """The post for a choose_task pick: the team swapped its task for one of
    the drawn candidates."""
    result = result or {}
    old = result.get("previous_task_label")
    new = result.get("task_label")
    n = int(result.get("candidates") or 0)
    a = _b(actor)
    if n > 1 and old:
        line = tr("{actor} picked a new task from {count} choices, replacing {task}.", loc,
                  actor=a, count=n, task=_b(old))
    elif n > 1:
        line = tr("{actor} picked a new task from {count} choices.", loc, actor=a, count=n)
    elif old:
        line = tr("{actor} picked a new task, replacing {task}.", loc, actor=a, task=_b(old))
    else:
        line = tr("{actor} picked a new task.", loc, actor=a)
    return _data(title="\U0001F52E " + tr("Task chosen", loc), line=line,
                 detail=[f"{_b(tr('New task', loc))} {new}" if new else None],
                 actor=actor, result={"effect": "choose_task"}, next_task=new)


def compose_mercy(actor: str, task_label: Optional[str],
                  roll: Optional[dict], loc: str = "en") -> dict:
    """The post for the mercy rule: the team's task ran past its time limit
    and was skipped for no coins; auto games roll on at once."""
    roll = roll or {}
    if task_label:
        line = tr("{actor} ran out of time on {task}, so it was skipped (no coins).", loc,
                  actor=_b(actor), task=_b(task_label))
    else:
        line = tr("{actor} ran out of time on their task, so it was skipped (no coins).",
                  loc, actor=_b(actor))
    detail = (_move_lines(roll, rolled=True, loc=loc) if roll
              else [tr("Roll the dice to move on.", loc)])
    won = bool(roll.get("won"))
    return _data(title=("\U0001F3C6 " + tr("{team} reached the finish!", loc, team=actor) if won
                        else "⏳ " + tr("Time's up", loc)),
                 line=line, detail=detail, actor=actor,
                 result={"effect": "mercy"}, next_task=roll.get("task_label"),
                 won=won)


# --------------------------------------------------------------------------- #
# Enqueue wrappers (best-effort: a notification hiccup never fails the action)
# --------------------------------------------------------------------------- #
def _team_names(session, ids) -> dict:
    from db.models import EventTeam

    ids = [int(i) for i in ids if i is not None]
    if not ids:
        return {}
    return {t.id: t.name for t in
            session.query(EventTeam).filter(EventTeam.id.in_(ids)).all()}


def _enqueue(session, ev, team_id: int, data: Optional[dict],
             target_team_id=None) -> None:
    if not data:
        return
    from services import event_engine
    from services.event_lifecycle import _representative_player_id

    rep = _representative_player_id(session, ev.id)
    if rep is None:
        return
    payload = {"team_id": int(team_id), **data}
    if target_team_id is not None:
        payload["target_team_id"] = int(target_team_id)
    event_engine._enqueue_notification(
        session, "event_board_action", event_engine._event_to_dict(ev), rep,
        payload)


def announce_item_use(session, ev, team_id: int, result: dict) -> None:
    try:
        target = (result or {}).get("target_team_id")
        names = _team_names(session, [team_id, target])
        actor = names.get(int(team_id)) or f"Team {team_id}"
        victim = (names.get(int(target)) or f"Team {target}") if target else None
        # Posted to the event's channels: the host group's language.
        loc = group_locale(session, getattr(ev, "group_id", None))
        _enqueue(session, ev, team_id, compose_item_use(result, actor, victim, loc=loc),
                 target_team_id=target)
    except Exception:
        log.exception("board item announcement failed (event %s)",
                      getattr(ev, "id", None))


def announce_task_choice(session, ev, team_id: int, result: dict) -> None:
    try:
        actor = _team_names(session, [team_id]).get(int(team_id)) or f"Team {team_id}"
        loc = group_locale(session, getattr(ev, "group_id", None))
        _enqueue(session, ev, team_id, compose_task_choice(result, actor, loc=loc))
    except Exception:
        log.exception("board task-choice announcement failed (event %s)",
                      getattr(ev, "id", None))


def announce_mercy(session, ev, team_id: int, task_label: Optional[str],
                   roll: Optional[dict]) -> None:
    try:
        actor = _team_names(session, [team_id]).get(int(team_id)) or f"Team {team_id}"
        loc = group_locale(session, getattr(ev, "group_id", None))
        _enqueue(session, ev, team_id, compose_mercy(actor, task_label, roll, loc=loc))
    except Exception:
        log.exception("board mercy announcement failed (event %s)",
                      getattr(ev, "id", None))
