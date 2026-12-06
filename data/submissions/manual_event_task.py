"""
Player-submitted proof for fully manual event tasks (ticket #551).

A ``custom`` event task ("Custom (Manual)" in the task builder) is never
matched by the events engine: nothing a plugin sends can say "I gained 2M XP
in the skill my clan rolled for me". Until now the only way to credit one was
an organizer's manual award in the event manager, with the proof arriving by
DM. This module lets the *player* file the claim:

    /submit event-task task:<picked from their events> screenshot:<image>

The claim becomes a **pending** ``EventCompletion`` (``source_type='claim'``,
screenshot in ``proof_url``) — the same ledger row the engine writes when a
manual drop needs review — so it shows up everywhere pending rows already do:
the event manager's Review tab, the "awaiting review" Discord card with its
Approve/Reject buttons, the amber tile on the live board. An organizer's
confirm applies it exactly like any other completion (services/event_review).
Nothing here ever credits a task by itself.

Everything takes its session as an argument and the engine is imported lazily,
so the rules are unit-testable under the test stubs
(tests/unit/test_manual_event_task.py); the Discord command in
commands/submissions.py is a thin shell around :func:`eligible_tasks` and
:func:`file_claim`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterable, Optional

from utils.i18n import msg, tr

# Task types a player may claim. Only fully manual ones: anything the engine
# can match must come in through the normal submission path, or a claim would
# side-step the item/NPC checks that path applies.
CLAIMABLE_TASK_TYPES = ("custom",)

# EventCompletion.source_type for a player's claim. Not "manual": the web
# renders "manual" rows as an organizer's award ("admin award").
CLAIM_SOURCE_TYPE = "claim"

NOTE_MAX = 200
QUANTITY_MAX = 1_000_000

# Autocomplete values are "<event_id>:<task_id>:<player_id>"; Discord caps a
# choice value at 100 characters, which three ids never approach.
_CHOICE_SEP = ":"


class ClaimError(Exception):
    """A claim that can't be filed; ``str(e)`` is written for the player (in
    English); ``e.text(loc)`` is the same message in the player's language."""

    def __init__(self, english: str, **vars):
        self.english = english
        self.vars = vars
        super().__init__(tr(english, "en", **vars))

    def text(self, loc: str = "en") -> str:
        return tr(self.english, loc, **self.vars)


@dataclass(frozen=True)
class ClaimableTask:
    event_id: int
    event_name: str
    task_id: int
    task_label: str
    team_id: int
    team_name: str
    player_id: int
    player_name: str

    @property
    def value(self) -> str:
        return _CHOICE_SEP.join(str(x) for x in (self.event_id, self.task_id, self.player_id))

    def choice_name(self, show_player: bool) -> str:
        """Autocomplete label, ≤100 chars: task first (what they're looking
        for), then the event, then the account when they have several."""
        tail = f" — {self.event_name}"
        if show_player:
            tail += f" ({self.player_name})"
        label = self.task_label
        room = 100 - len(tail)
        if room < 20:  # very long event name: shorten it rather than the task
            tail = tail[:60] + "…" + (f" ({self.player_name})" if show_player else "")
            room = 100 - len(tail)
        if len(label) > room:
            label = label[: max(room - 1, 1)] + "…"
        return (label + tail)[:100]


def parse_choice(value: str) -> Optional[tuple[int, int, int]]:
    """``(event_id, task_id, player_id)`` from an autocomplete value, else None
    (the player typed free text instead of picking)."""
    parts = (value or "").strip().split(_CHOICE_SEP)
    if len(parts) != 3:
        return None
    try:
        return tuple(int(p) for p in parts)  # type: ignore[return-value]
    except ValueError:
        return None


def match_typed(tasks: list[ClaimableTask], typed: str) -> list[ClaimableTask]:
    """Free-text fallback when the player didn't pick a suggestion: an exact
    (case-insensitive) label match wins, else every label containing it."""
    needle = (typed or "").strip().lower()
    if not needle:
        return []
    exact = [t for t in tasks if t.task_label.strip().lower() == needle]
    if exact:
        return exact
    return [t for t in tasks if needle in t.task_label.lower()]


def filter_for_query(tasks: list[ClaimableTask], query: str) -> list[ClaimableTask]:
    """Autocomplete filter: task label or event name contains the query."""
    q = (query or "").strip().lower()
    if not q:
        return list(tasks)
    return [t for t in tasks
            if q in t.task_label.lower() or q in t.event_name.lower()]


def _parse_config(raw) -> dict:
    from services.event_engine import parse_task_config

    return parse_task_config(raw)


def eligible_tasks(s, player_ids: Iterable[int], loc: str = "en") -> list[ClaimableTask]:
    """Every manual task these players can claim right now.

    A task qualifies when its event is active, one of the players is on a team
    in that event, the event doesn't hide its tasks from participants, and the
    team hasn't completed it yet. On a board game only the team's current tile
    counts (claims on other tiles would credit a square the team isn't on)."""
    from db.models import (Event, EventBoardPosition, EventProgress, EventTask,
                           EventTeam, EventTeamMember, Player)

    player_ids = [int(p) for p in player_ids if p is not None]
    if not player_ids:
        return []
    memberships = (
        s.query(EventTeamMember.event_id, EventTeamMember.team_id,
                EventTeamMember.player_id, EventTeam.name, Event.name,
                Event.kind, Event.tasks_visibility, Player.player_name)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .join(Event, Event.id == EventTeamMember.event_id)
        .join(Player, Player.player_id == EventTeamMember.player_id)
        .filter(EventTeamMember.player_id.in_(player_ids),
                Event.status == "active")
        .all()
    )
    out: list[ClaimableTask] = []
    for event_id, team_id, player_id, team_name, event_name, kind, tasks_vis, pname in memberships:
        if (tasks_vis or "public") == "admins":
            continue  # hidden board: listing tasks would reveal it
        tasks = (s.query(EventTask)
                 .filter(EventTask.event_id == event_id,
                         EventTask.type.in_(CLAIMABLE_TASK_TYPES))
                 .order_by(EventTask.id)
                 .all())
        if not tasks:
            continue
        if (kind or "standard") == "board_game":
            pos = (s.query(EventBoardPosition)
                   .filter(EventBoardPosition.event_id == event_id,
                           EventBoardPosition.team_id == team_id)
                   .first())
            current = getattr(pos, "current_task_id", None)
            tasks = [t for t in tasks if t.id == current]
        else:
            tasks = [t for t in tasks
                     if not _parse_config(t.config).get("board_instance")]
        if not tasks:
            continue
        done = {
            row.task_id for row in (
                s.query(EventProgress.task_id)
                .filter(EventProgress.team_id == team_id,
                        EventProgress.task_id.in_([t.id for t in tasks]),
                        EventProgress.completed.is_(True))
                .all())
        }
        for t in tasks:
            if t.id in done:
                continue
            out.append(ClaimableTask(
                event_id=int(event_id),
                event_name=event_name or tr("Event {id}", loc, id=event_id),
                task_id=int(t.id), task_label=t.label or tr("Task {id}", loc, id=t.id),
                team_id=int(team_id), team_name=team_name or tr("Team {id}", loc, id=team_id),
                player_id=int(player_id), player_name=pname or str(player_id),
            ))
    out.sort(key=lambda c: (c.event_name.lower(), c.task_label.lower(), c.player_name.lower()))
    return out


def file_claim(s, claim: ClaimableTask, *, proof_url: str,
               quantity: int = 1, note: Optional[str] = None,
               actor_user_id: Optional[int] = None) -> int:
    """Write the pending ledger row for ``claim``, announce it to the
    reviewers, and commit. Returns the completion id.

    ``claim`` must come from :func:`eligible_tasks` for players the caller
    owns — that is the authorization. Re-checked here under the row lock
    order the award path uses, so two claims racing each other or an
    organizer's award can't both slip past "already complete"."""
    from db.models import Event, EventCompletion, EventProgress, EventTask
    from services import event_engine

    if not proof_url:
        raise ClaimError(msg("A screenshot is required for a manual event task."))
    quantity = max(1, min(int(quantity or 1), QUANTITY_MAX))
    note = (note or "").strip()[:NOTE_MAX] or None

    ev = s.query(Event).filter(Event.id == claim.event_id).first()
    task = (s.query(EventTask)
            .filter(EventTask.id == claim.task_id,
                    EventTask.event_id == claim.event_id)
            .first())
    if ev is None or task is None or ev.status != "active":
        raise ClaimError(msg("That event isn't running any more."))
    if task.type not in CLAIMABLE_TASK_TYPES:
        raise ClaimError(msg("That task tracks itself — submit the drop, kill or "
                             "level-up instead and it will count automatically."))

    progress = (s.query(EventProgress)
                .filter(EventProgress.task_id == task.id,
                        EventProgress.team_id == claim.team_id)
                .with_for_update()
                .first())
    if progress is not None and progress.completed:
        raise ClaimError(msg("**{team}** has already completed **{task}**."),
                         team=claim.team_name, task=claim.task_label)
    waiting = (s.query(EventCompletion.id)
               .filter(EventCompletion.task_id == task.id,
                       EventCompletion.team_id == claim.team_id,
                       EventCompletion.player_id == claim.player_id,
                       EventCompletion.status == "pending")
               .first())
    if waiting is not None:
        raise ClaimError(
            msg("You already have a submission for **{task}** waiting "
                "for an organizer to review — ask them to take a look."),
            task=claim.task_label)

    comp = EventCompletion(
        event_id=ev.id,
        task_id=task.id,
        team_id=claim.team_id,
        player_id=claim.player_id,
        status="pending",
        quantity=quantity,
        source_type=CLAIM_SOURCE_TYPE,
        # The unique (task, team, guid) index is the double-submit backstop.
        submission_guid=f"claim:{task.id}:{claim.team_id}:{claim.player_id}:{int(time.time()) // 10}",
        proof_url=str(proof_url)[:255],
        note=note,
        acted_by_user_id=None,
    )
    s.add(comp)
    try:
        s.flush()
    except Exception as e:
        s.rollback()
        from sqlalchemy.exc import IntegrityError

        if isinstance(e, IntegrityError):
            raise ClaimError(msg("That was just submitted — it's waiting for an "
                                 "organizer to review it.")) from e
        raise

    event_dict = event_engine._event_to_dict(ev)
    task_dict = event_engine._task_to_dict(task)
    event_engine._enqueue_notification(s, "event_pending", event_dict, claim.player_id, {
        "task_id": task.id,
        "task_label": task.label,
        "team_id": claim.team_id,
        "player_id": claim.player_id,
        "player_name": claim.player_name,
        "completion_id": comp.id,
        "source_type": CLAIM_SOURCE_TYPE,
        "proof_url": comp.proof_url,
        "note": note,
    })
    s.commit()

    # Live board: amber tint on the tile. Best-effort, after the commit.
    try:
        frame = {"kind": "pending", "event_id": ev.id, "task_id": task.id,
                 "team_id": claim.team_id, "player_id": claim.player_id,
                 "player_name": claim.player_name}
        proj = event_engine.pending_projection(s, task_dict, claim.team_id)
        if proj:
            frame["pending"] = proj["pending_count"]
            frame["pending_complete"] = proj["pending_complete"]
            frame["progress"] = proj["applied"]
        event_engine._publish(ev.id, frame)
    except Exception:
        pass
    return comp.id
