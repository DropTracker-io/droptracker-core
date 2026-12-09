"""Clan points from clan chat broadcasts (``points_from_clan_chat``, 2026-12-09).

Off by default: a group must opt in AND run points. The award is always the
subject's alone (a chat line carries no party roster), and the pet path keeps
the once-per-group / duplicate rules of pet_processor.
"""
from datetime import datetime
from types import SimpleNamespace

import data.submissions.clan_broadcast as cb
import data.submissions.common as common
import data.submissions.pet_points as pet_points
import data.submissions.point_awards as pa

SUBJECT = SimpleNamespace(player_id=7, player_name="Chatty")
STAMP = datetime(2026, 12, 9, 12, 0, 0)


def _patch(monkeypatch, *, opted_in=(10,), points_on=(10, 11, 12)):
    calls = []

    monkeypatch.setattr(
        pa, "group_flag_enabled",
        lambda gid, key, external_session=None: key == pa.CLAN_CHAT_POINTS_KEY and gid in opted_in,
    )
    monkeypatch.setattr(
        common, "check_group_point_system_active",
        lambda gid, external_session=None: gid in points_on,
    )

    async def fake_award(reason, gid, player_id, value, **kwargs):
        calls.append((reason, gid, player_id, value, kwargs))
        return {
            "receiver_points_awarded": 4,
            "receiver_current_points": 40,
            "total_points_awarded": 4,
            "awarded_members": [{"player_id": player_id, "points": 4}],
        }

    monkeypatch.setattr(pa, "check_and_award_points", fake_award)
    return calls


async def test_only_opted_in_groups_with_points_on_are_paid(monkeypatch):
    calls = _patch(monkeypatch, opted_in=(10, 13), points_on=(10, 11, 12))
    out = await cb._award_chat_points(
        None, "drop", [10, 11, 13], SUBJECT, 5_000_000, entry_id=1, guid="cc:x",
        stamp=STAMP, item_id=2, npc_id=3, quantity=1,
    )
    # 11: points on but not opted in. 13: opted in but points off.
    assert list(out) == [10]
    reason, gid, pid, value, kwargs = calls[0]
    assert (reason, gid, pid, value) == ("drop", 10, 7, 5_000_000)
    # Never split: a chat line names no party.
    assert kwargs["players_included"] is None
    assert kwargs["submission_timestamp"] == int(STAMP.timestamp())


async def test_default_off_pays_nothing(monkeypatch):
    calls = _patch(monkeypatch, opted_in=())
    assert await cb._award_chat_points(None, "pb", [10], SUBJECT, 1, stamp=STAMP) == {}
    assert calls == []


async def test_pet_duplicate_rules_apply(monkeypatch):
    calls = _patch(monkeypatch, opted_in=(10, 11))
    plans = {
        10: SimpleNamespace(award=False, duplicate=True, duplicate_award=None),
        11: SimpleNamespace(award=True, duplicate=True, duplicate_award=25),
    }
    monkeypatch.setattr(pet_points, "plan_live_pet", lambda s, gid, pid, name, iid: plans[gid])
    out = await cb._award_chat_points(
        None, "pet", [10, 11], SUBJECT, 1, item_id=99, stamp=STAMP,
        plan_pet=("Baby mole", 99),
    )
    assert list(out) == [11]
    kwargs = calls[0][4]
    assert kwargs["ledger_reason"] == pet_points.DUPLICATE_REASON
    assert kwargs["fixed_award"] == 25


async def test_a_failing_group_never_stops_the_others(monkeypatch):
    calls = _patch(monkeypatch, opted_in=(10, 11))
    real = pa.check_and_award_points

    async def flaky(reason, gid, *a, **kw):
        if gid == 10:
            raise RuntimeError("boom")
        return await real(reason, gid, *a, **kw)

    monkeypatch.setattr(pa, "check_and_award_points", flaky)
    out = await cb._award_chat_points(None, "clog", [10, 11], SUBJECT, 1, stamp=STAMP)
    assert list(out) == [11]


def test_points_fields_feed_the_notification():
    fields = cb._points_fields({
        "receiver_points_awarded": 4, "receiver_current_points": 40,
        "total_points_awarded": 4, "awarded_members": [{"player_id": 7}],
    })
    assert fields == {
        "group_points_awarded": 4, "group_points_receiver_total": 40,
        "group_points_member_count": 1, "group_points_members_awarded": [{"player_id": 7}],
    }
    assert cb._points_fields(None)["group_points_awarded"] == 0
