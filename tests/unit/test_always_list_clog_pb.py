"""The always-announce list also runs from the clog and PB processors (bug #282).

A fire cape is handed out, not dropped: it reaches us as a new collection log
slot and never as a drop, so a list checked only by drop.py could never match
it. The clog and PB processors now ask the same rule
(``db.notification_always_list.always_announce_reason``) when the group's own
settings would skip the post. As on the drop path, the list only ever *adds* a
post, and a lookup fault changes nothing.
"""

import asyncio
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import data.submissions.clog as clog
from tests.unit.test_pb_processor import _payload, _run as _run_pb, _spy_pb_models  # noqa: F401  (autouse fixture)

ALWAYS = "db.notification_always_list.always_announce_reason"


def _run_clog(*, clogs_on, always):
    """Drive clog_processor for a new Fire cape slot in group 7."""
    class _FakePlayer:
        player_id = 7583
        user_id = None
        user = None

    player = _FakePlayer()
    session = MagicMock()

    def _query(model, *a):
        # The player re-fetch finds the player; every other lookup (the slot
        # dedup above all) finds nothing, so this is a new slot.
        q = MagicMock()
        q.filter.return_value = q
        q.filter_by.return_value = q
        q.first.return_value = player if model is _FakePlayer else None
        q.scalar.return_value = None
        return q

    session.query.side_effect = _query

    group = MagicMock(group_id=7, group_name="Clan")
    item = MagicMock(item_id=6570)
    create_notification = AsyncMock()
    clog_data = {
        "player_name": "AvfcDom",
        "acc_hash": "-1",
        "item": "Fire cape",
        "guid": "guid-fire-cape",
        "source": "TzTok-Jad",
        "kc": 1,
        "p_v": "6.1.30",
    }
    with ExitStack() as stack:
        p = lambda name, **kw: stack.enter_context(patch.object(clog, name, **kw))
        p("select_session_and_flag", new=MagicMock(return_value=(session, True)))
        p("ensure_item_by_name", new=AsyncMock(return_value=item))
        p("ensure_can_create", new=AsyncMock(return_value=True))
        p("ensure_player_by_name_then_auth", new=AsyncMock(return_value=(player, True, True)))
        p("ensure_npc_id_for_player", new=AsyncMock(return_value=(3127, "TzTok-Jad")))
        p("get_player_groups_with_global", new=MagicMock(return_value=[group]))
        p("screenshot_required", new=AsyncMock(return_value=False))
        p("create_notification", new=create_notification)
        p("is_user_dm_enabled", new=MagicMock(return_value=False))
        p("get_config_prefix", new=MagicMock(return_value=""))
        stack.enter_context(patch("data.submissions.clog_drop_mirror.mirror_clog_as_drop", new=AsyncMock()))
        stack.enter_context(
            patch("data.submissions.common.check_group_point_system_active", return_value=False)
        )
        stack.enter_context(patch("utils.clog_collections.completed_page", return_value=None))
        stack.enter_context(patch("utils.group_config.get_bulk_effective", return_value={}))
        stack.enter_context(patch("utils.group_config.get_effective", return_value="1" if clogs_on else "0"))
        stack.enter_context(patch("utils.group_config.is_truthy", side_effect=lambda v: v == "1"))
        always_mock = stack.enter_context(patch(ALWAYS, **always))
        asyncio.run(clog.clog_processor(clog_data, external_session=session))
    return create_notification, always_mock


def _group_posts(notify, kind):
    return [c for c in notify.await_args_list if c.args and c.args[0] == kind]


class TestClog:
    def test_listed_item_posts_with_clogs_off(self):
        notify, always = _run_clog(clogs_on=False, always={"return_value": "always-announce item 'fire-cape'"})
        posts = _group_posts(notify, "clog")
        assert len(posts) == 1
        assert posts[0].args[2]["notify_reason"] == "always_list"
        assert always.call_args.kwargs == {"item_name": "Fire cape", "npc_name": "TzTok-Jad"}

    def test_unlisted_item_stays_quiet_with_clogs_off(self):
        notify, _ = _run_clog(clogs_on=False, always={"return_value": None})
        assert _group_posts(notify, "clog") == []

    def test_lookup_fault_changes_nothing(self):
        notify, _ = _run_clog(clogs_on=False, always={"side_effect": RuntimeError("db gone")})
        assert _group_posts(notify, "clog") == []

    def test_clogs_on_posts_once_without_asking_the_list(self):
        notify, always = _run_clog(clogs_on=True, always={"return_value": "always-announce item 'fire-cape'"})
        posts = _group_posts(notify, "clog")
        assert len(posts) == 1
        assert posts[0].args[2]["notify_reason"] == "config"
        always.assert_not_called()


# A boss filter of Zulrah only holds a Jad PB back (utils.pb_notify_filter).
ZULRAH_ONLY = {"pb_notify_bosses": "Zulrah"}
JAD = (3127, "TzTok-Jad")


def _run_pb_with(always, rules=ZULRAH_ONLY):
    with patch(ALWAYS, **always) as always_mock:
        _, notify = _run_pb(
            _payload(current_ms=2_000_000, pb_ms=0, is_pb=True, npc_name="TzTok-Jad", team_size="Solo"),
            npc=JAD, rules=rules,
        )
    return notify, always_mock


class TestPb:
    def test_listed_npc_posts_a_pb_the_filters_held_back(self):
        notify, always = _run_pb_with({"return_value": "always-announce NPC 'tztok-jad'"})
        posts = _group_posts(notify, "pb")
        assert len(posts) == 1
        assert posts[0].args[2]["notify_reason"] == "always_list"
        assert always.call_args.kwargs == {"npc_name": "TzTok-Jad"}

    def test_unlisted_npc_stays_held_back(self):
        notify, _ = _run_pb_with({"return_value": None})
        assert _group_posts(notify, "pb") == []

    def test_lookup_fault_changes_nothing(self):
        notify, _ = _run_pb_with({"side_effect": RuntimeError("db gone")})
        assert _group_posts(notify, "pb") == []

    def test_a_pb_that_posts_anyway_does_not_ask_the_list(self):
        notify, always = _run_pb_with({"return_value": "x"}, rules={})
        posts = _group_posts(notify, "pb")
        assert len(posts) == 1
        assert posts[0].args[2]["notify_reason"] == "config"
        always.assert_not_called()
