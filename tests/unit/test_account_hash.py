"""Hashes that name no real account never reach a player row.

Private-server clients that bundle our plugin report account hash 0 for every
character. All of them landed on the one player holding hash 0 ("Coins"):
805k drops, impossible PBs and slayer XP from at least seven characters.
"""
from types import SimpleNamespace

import pytest

from utils.account_hash import is_unusable_account_hash


class _NoQuery:
    """A session that fails the test if anything looks a player up."""

    def query(self, *a, **k):
        raise AssertionError("looked a player up by an unusable hash")


@pytest.mark.parametrize("value", ["0", 0, "-1", -1, " 0 "])
def test_unusable(value):
    assert is_unusable_account_hash(value)


@pytest.mark.parametrize("value", [None, "", "123456789", "-1001189945251224433",
                                   "4305697341755247198", "10", "manual_submission_x"])
def test_usable_or_not_judged(value):
    assert not is_unusable_account_hash(value)


@pytest.mark.parametrize("acc_hash", ["0", "-1"])
async def test_dispatch_refuses_before_any_processor(monkeypatch, acc_hash):
    from data.submissions import dispatch

    async def _boom(*a, **k):
        raise AssertionError("a processor ran for an unusable hash")

    monkeypatch.setattr(dispatch, "_run_processor", _boom)
    for world in ("main", "seasonal", "hardcore"):
        result = await dispatch.dispatch_submission(
            "drop", {"acc_hash": acc_hash, "player_name": "Coden"}, None, world_type=world)
        assert result is not None and result.success is False


async def test_dispatch_still_routes_real_hashes(monkeypatch):
    from data.submissions import dispatch

    seen = []

    async def _fake(submissions, norm_type, world, data, session):
        seen.append(norm_type)
        return "ok"

    monkeypatch.setattr(dispatch, "_run_processor", _fake)
    assert await dispatch.dispatch_submission(
        "npc", {"acc_hash": "4305697341755247198"}, None) == "ok"
    assert seen == ["drop"]


async def test_ensure_player_and_auth_never_resolves_hash_zero():
    from data.submissions import common

    assert await common.ensure_player_and_auth(_NoQuery(), "Coden", "0", "key") == (
        None, False, False)


def test_ensure_hardcore_player_never_creates_hash_zero():
    from data.submissions import common

    assert common.ensure_hardcore_player(_NoQuery(), "Coden", "0") is None


def test_state_sync_resolves_no_player_for_hash_zero():
    from api.routes import state_sync

    assert state_sync._resolve_player_id(_NoQuery(), "Coden", "0") is None
    assert state_sync._resolve_player_id(_NoQuery(), "Coden", "-1") is None
