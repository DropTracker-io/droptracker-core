"""Repeat combat achievements credit events without touching the stored row.

A player who already has an achievement stored can turn on task repeat in game
and complete it again; an event task asking for it must see that completion.
"""

import asyncio
import sys
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import data.submissions.ca as ca


class _Player:
    player_id = 4137
    user_id = 99
    user = MagicMock()
    wom_id = 1


def _run(stored, world_type="main", **payload):
    session = MagicMock()

    def _query(_model):
        q = MagicMock()
        q.filter.return_value = q
        q.filter_by.return_value = q
        q.first.return_value = _Player() if _model is _Player else stored
        q.all.return_value = []
        return q

    session.query.side_effect = _query
    queue, notify = MagicMock(), AsyncMock()
    points = MagicMock()
    download = AsyncMock(return_value=("path", "https://img/new.png"))
    body = {"player_name": "Mel", "acc_hash": "-537678130437333791",
            "task": "Brutus Novice", "tier": "Easy", "guid": "second-guid",
            "points": 1, "total_points": 1200, "p_v": "6.1.30", **payload}
    with ExitStack() as stack:
        p = lambda name, new: stack.enter_context(patch.object(ca, name, new=new))
        p("select_session_and_flag", MagicMock(return_value=(session, True)))
        p("ensure_player_by_name_then_auth",
          AsyncMock(return_value=(_Player(), True, True)))
        p("ensure_can_create", AsyncMock(return_value=True))
        p("get_player_groups_with_global",
          MagicMock(return_value=[MagicMock(group_id=2)]))
        p("is_user_dm_enabled", MagicMock(return_value=True))
        p("award_points_to_player", points)
        p("create_notification", notify)
        p("_record_game_total", MagicMock())
        # `services` is a stub package: the processor's lazy import only finds
        # the engine if it is in sys.modules.
        stack.enter_context(patch.dict(
            sys.modules, {"services.event_engine": MagicMock(queue_submission=queue)}))
        stack.enter_context(patch("data.submissions.common.download_player_image",
                                  new=download, create=True))
        asyncio.run(ca.ca_processor(body, external_session=session,
                                    world_type=world_type))
    return queue, notify, points, session


def _stored():
    return MagicMock(id=7, unique_id="first-guid", image_url="https://img/old.png",
                     video_url=None)


def test_a_repeat_is_queued_with_its_own_screenshot():
    stored = _stored()
    queue, notify, points, session = _run(
        stored, attachment_url="https://cdn/x.png", attachment_type="image/png")
    queue.assert_called_once()
    kind, player_id, guid, data = queue.call_args.args
    assert (kind, player_id, guid) == ("ca", 4137, "second-guid")
    assert data["task_name"] == "Brutus Novice"
    assert data["image_url"] == "https://img/new.png"
    assert data["is_new_ca"] is False and data["source_id"] is None
    # The first completion keeps its own proof, and nothing is announced again.
    assert stored.image_url == "https://img/old.png"
    assert notify.await_count == 0 and not points.called
    assert not session.add.called


def test_a_repeat_without_a_screenshot_never_borrows_the_old_one():
    queue, *_ = _run(_stored())
    assert queue.call_args.args[3]["image_url"] is None


def test_the_api_paths_already_downloaded_image_is_used():
    queue, *_ = _run(_stored(), downloaded=True, image_url="https://img/api.png")
    assert queue.call_args.args[3]["image_url"] == "https://img/api.png"


def test_a_replay_of_the_stored_submission_is_not_a_repeat():
    queue, *_ = _run(_stored(), guid="first-guid")
    assert not queue.called


def test_side_worlds_never_queue_repeats():
    queue, *_ = _run(_stored(), world_type="seasonal")
    assert not queue.called


def test_a_first_completion_still_stores_its_screenshot():
    queue, _, _, session = _run(None, downloaded=True, image_url="https://img/api.png")
    assert session.add.call_args.args[0].image_url == "https://img/api.png"
    data = queue.call_args.args[3]
    assert data["is_new_ca"] is True and data["image_url"] == "https://img/api.png"
