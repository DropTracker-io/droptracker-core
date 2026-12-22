"""Renames the plugin proves (utils/name_changes.py), and the roster sync that
must not undo them.

Before this, a rename seen on intake (same account hash, new name) was copied
over again by the next WOM roster sync, because WOM's record keeps the old name
until its own review approves the change. 75 accounts flipped between two
names, up to 62 times each, in 17 days; while a row sat on the old name the
roster's entry for the new one minted a second row.
"""
import asyncio
import types
from datetime import datetime, timedelta, timezone

import pytest

from tests.unit.test_wom_group_sync_ehb import (  # noqa: F401  (fixture)
    _membership, _read, _seed, _sync, wom_env,
)
from utils import name_changes as nc


class FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.strings = {}

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(str(field))

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[str(field)] = value

    def hsetnx(self, key, field, value):
        bucket = self.hashes.setdefault(key, {})
        if str(field) in bucket:
            return 0
        bucket[str(field)] = value
        return 1

    def hdel(self, key, field):
        self.hashes.get(key, {}).pop(str(field), None)

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def get(self, key):
        return self.strings.get(key)

    def setex(self, key, ttl, value):
        self.strings[key] = value


@pytest.fixture
def r(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(nc, "_redis", lambda r=None: r if r is not None else fake)
    return fake


def _player(name, player_id=7, account_hash="559025434"):
    return types.SimpleNamespace(player_id=player_id, player_name=name, account_hash=account_hash)


T0 = 1_800_000_000.0


def _at(seconds):
    return datetime.fromtimestamp(T0 + seconds, tz=timezone.utc)


# ── valid_rsn ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["Zezima", "GIM xipper", "0x786970", "lm_Brad", "1-19", "a"])
def test_real_names_are_valid(name):
    assert nc.valid_rsn(name)


@pytest.mark.parametrize("name", ["", " ", "unknown", "Unknown", "null", "thirteen chars", "bad!name", None, 5])
def test_placeholders_and_garbage_are_not_names(name):
    assert not nc.valid_rsn(name)


# ── the stale-name guard ─────────────────────────────────────────────────────

def test_wom_still_showing_the_name_we_left_is_stale(r):
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    assert nc.wom_name_is_stale(_player("nice bruv"), "ikbro", _at(-3600))
    # No timestamp from WOM is no evidence that it knows better.
    assert nc.wom_name_is_stale(_player("nice bruv"), "ikbro", None)


def test_wom_scraping_the_old_name_after_we_left_it_wins(r):
    """The hiscores only answer for a name somebody holds now, so a scrape
    after our rename means the account went back to it."""
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    assert not nc.wom_name_is_stale(_player("nice bruv"), "ikbro", _at(60))


def test_a_name_we_never_saw_is_not_stale(r):
    """Renamed again with the plugin off: WOM knows something we do not."""
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    assert not nc.wom_name_is_stale(_player("nice bruv"), "Iameye", _at(-3600))


def test_guard_only_covers_the_name_the_plugin_confirmed(r):
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    # The row moved on by some other route; the marker no longer describes it.
    assert not nc.wom_name_is_stale(_player("Someone Else"), "ikbro", _at(-3600))


def test_no_marker_means_wom_wins(r):
    assert not nc.wom_name_is_stale(_player("nice bruv"), "ikbro", _at(-3600))


def test_import_stubs_are_never_guarded(r):
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    stub = _player("nice bruv", account_hash="wom_temp_3455570")
    assert not nc.wom_name_is_stale(stub, "ikbro", _at(-3600))


def test_same_name_in_another_spelling_is_not_a_rename(r):
    assert not nc.note_plugin_rename(7, "Beast_Owned", "beast owned", now=T0)
    assert r.hashes == {}


def test_going_back_to_an_old_name_by_plugin_unmarks_it(r):
    nc.note_plugin_rename(7, "A name", "B name", now=T0)
    nc.note_plugin_rename(7, "B name", "A name", now=T0 + 100)
    assert nc.wom_name_is_stale(_player("A name"), "B name", _at(0))
    assert not nc.wom_name_is_stale(_player("A name"), "A name", _at(0))
    assert nc.name_left_by("A name") is None
    assert nc.name_left_by("b_name") == 7


def test_guard_fails_open_when_redis_is_away(monkeypatch):
    def boom(r=None):
        raise RuntimeError("redis down")

    monkeypatch.setattr(nc, "_redis", boom)
    assert not nc.wom_name_is_stale(_player("nice bruv"), "ikbro", None)
    assert nc.name_left_by("ikbro") is None
    assert not nc.note_plugin_rename(7, "ikbro", "nice bruv")
    assert not nc.unverified_rename_settled(7, "nice bruv")


def test_name_left_by_respects_a_later_wom_scrape(r):
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    assert nc.name_left_by("IKBRO", _at(-10)) == 7
    assert nc.name_left_by("ikbro", _at(10)) is None


# ── renames WOM cannot vouch for ─────────────────────────────────────────────

def test_unverified_rename_needs_the_name_to_keep_arriving(r):
    assert not nc.unverified_rename_settled(7, "nice bruv", now=T0)
    assert not nc.unverified_rename_settled(7, "nice bruv", now=T0 + 60)
    assert nc.unverified_rename_settled(7, "nice bruv", now=T0 + nc.UNVERIFIED_SETTLE_SECONDS)


def test_a_different_name_restarts_the_clock(r):
    nc.unverified_rename_settled(7, "nice bruv", now=T0)
    assert not nc.unverified_rename_settled(7, "Iameye", now=T0 + 3600)
    assert not nc.unverified_rename_settled(7, "Iameye", now=T0 + 3660)


def test_placeholder_names_never_settle(r):
    nc.unverified_rename_settled(7, "unknown", now=T0)
    assert not nc.unverified_rename_settled(7, "unknown", now=T0 + 86400)


# ── the queue to WOM ─────────────────────────────────────────────────────────

def _drain(submit, r, now):
    return asyncio.run(nc.drain_wom_queue(submit, r=r, now=now))


def test_a_proven_rename_is_queued_once_and_sent(r):
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0 + 5)
    sent = []

    async def submit(old, new):
        sent.append((old, new))
        return "ok"

    assert _drain(submit, r, T0 + 10)["sent"] == 1
    assert sent == [("ikbro", "nice bruv")]
    assert r.hgetall(nc.WOM_QUEUE_KEY) == {}
    # A week's memory: the same flip is not sent to WOM again.
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0 + 20)
    assert r.hgetall(nc.WOM_QUEUE_KEY) == {}


def test_mirrored_traffic_does_not_queue(r):
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0, report_to_wom=False)
    assert r.hgetall(nc.WOM_QUEUE_KEY) == {}
    assert nc.wom_name_is_stale(_player("nice bruv"), "ikbro", None)


def test_a_rejected_change_is_not_retried(r):
    nc.queue_for_wom("ikbro", "nice bruv", r=r, now=T0)

    async def submit(old, new):
        return "rejected"

    assert _drain(submit, r, T0)["rejected"] == 1
    assert r.hgetall(nc.WOM_QUEUE_KEY) == {}


def test_no_answer_backs_off_then_gives_up(r):
    nc.queue_for_wom("ikbro", "nice bruv", r=r, now=T0)
    calls = []

    async def submit(old, new):
        calls.append(1)
        raise RuntimeError("timeout")

    assert _drain(submit, r, T0)["retry"] == 1
    # Not due yet.
    assert _drain(submit, r, T0 + 60) == {"sent": 0, "rejected": 0, "retry": 0, "dropped": 0}
    now = T0
    for _ in range(20):
        now += 7200
        _drain(submit, r, now)
    assert r.hgetall(nc.WOM_QUEUE_KEY) == {}
    assert len(calls) == nc._MAX_ATTEMPTS


def test_drain_sends_a_few_at_a_time(r):
    for i in range(8):
        nc.queue_for_wom(f"old {i}", f"new {i}", r=r, now=T0)

    async def submit(old, new):
        return "ok"

    assert asyncio.run(nc.drain_wom_queue(submit, limit=3, r=r, now=T0))["sent"] == 3
    assert len(r.hgetall(nc.WOM_QUEUE_KEY)) == 5


# ── history as shown on a profile ────────────────────────────────────────────

def test_previous_names_fold_a_flapping_history():
    d = datetime(2026, 12, 8)
    rows = []
    for i in range(10):  # ikbro <-> nice bruv, as the old sync wrote it
        rows.append(("ikbro", "nice bruv", d + timedelta(hours=2 * i)))
        rows.append(("nice bruv", "ikbro", d + timedelta(hours=2 * i + 1)))
    rows.append(("ikbro", "Iameye", d + timedelta(days=7)))
    out = nc.previous_names(rows, "Iameye")
    assert [e["name"] for e in out] == ["ikbro", "nice bruv"]
    assert out[0]["last_changed_at"] == d + timedelta(days=7)


def test_previous_names_leave_out_the_current_one_in_any_spelling():
    d = datetime(2026, 12, 8)
    rows = [("Old One", "New_One", d), ("New One", "Old One", d + timedelta(hours=1)),
            ("Old One", "New One", d + timedelta(hours=2))]
    assert [e["name"] for e in nc.previous_names(rows, "new-one")] == ["Old One"]
    assert nc.previous_names([], "Anyone") == []


# ── the roster sync ──────────────────────────────────────────────────────────

def _member(wom_id, name, updated_at=None):
    m = _membership(wom_id, name, None)
    m.player.updated_at = updated_at
    return m


def test_sync_keeps_a_plugin_proven_name_wom_has_not_caught_up_with(wom_env, r):
    _seed(wom_env, player_id=7, wom_id=3455570, player_name="nice bruv", account_hash="559025434")
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    wom_env.memberships.append(_member(3455570, "ikbro", _at(-86400)))

    _sync(wom_env)

    assert _read(wom_env, 3455570).player_name == "nice bruv"


def test_sync_still_takes_a_name_wom_learned_after_us(wom_env, r):
    _seed(wom_env, player_id=7, wom_id=3455570, player_name="nice bruv", account_hash="559025434")
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    wom_env.memberships.append(_member(3455570, "Iameye", _at(86400)))

    _sync(wom_env)

    assert _read(wom_env, 3455570).player_name == "Iameye"


def test_sync_without_a_marker_behaves_as_before(wom_env, r):
    _seed(wom_env, player_id=7, wom_id=3455570, player_name="nice bruv", account_hash="559025434")
    wom_env.memberships.append(_member(3455570, "ikbro", _at(-86400)))

    _sync(wom_env)

    assert _read(wom_env, 3455570).player_name == "ikbro"


def test_second_wom_record_for_the_new_name_does_not_take_the_row(wom_env, r):
    """Both of WOM's records for one account are on the roster while the name
    change waits: the real one (old name) and the one minted for the new name.
    The row stays on its own record and no second row appears."""
    _seed(wom_env, player_id=7, wom_id=3455570, player_name="nice bruv", account_hash="559025434")
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    wom_env.memberships.extend([
        _member(3455570, "ikbro", _at(-86400)),
        _member(9999001, "nice bruv", _at(600)),
    ])

    _sync(wom_env, provision_missing=True)

    s = wom_env.Session()
    try:
        rows = s.query(wom_env.Player).all()
        assert [(p.player_id, p.wom_id, p.player_name) for p in rows] == [(7, 3455570, "nice bruv")]
    finally:
        s.close()


def test_no_stub_is_minted_for_a_name_a_tracked_account_left(wom_env, r):
    """The row already moved to WOM's new record; the old record is still on
    the roster under the old name. That entry is the same member."""
    _seed(wom_env, player_id=7, wom_id=9999001, player_name="nice bruv", account_hash="559025434")
    nc.note_plugin_rename(7, "ikbro", "nice bruv", now=T0)
    wom_env.memberships.extend([
        _member(3455570, "ikbro", _at(-86400)),
        _member(9999001, "nice bruv", _at(600)),
    ])

    _sync(wom_env, provision_missing=True)

    s = wom_env.Session()
    try:
        assert s.query(wom_env.Player).count() == 1
    finally:
        s.close()


def test_a_stranger_on_the_roster_is_still_provisioned(wom_env, r):
    wom_env.memberships.append(_member(424242, "Brand New", _at(0)))

    _sync(wom_env, provision_missing=True)

    assert _read(wom_env, 424242).account_hash == "wom_temp_424242"


# ── intake: the submission that proves the rename ────────────────────────────

class _SeqSession:
    """Answers ``query(...).filter(...).first()`` from a list, in order."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.commits = 0

    def query(self, *a, **k):
        return self

    def filter(self, *a, **k):
        return self

    def first(self):
        return self.answers.pop(0) if self.answers else None

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def flush(self):
        pass


def _hash_row(name="ikbro"):
    return types.SimpleNamespace(player_id=7, player_name=name, account_hash="559025434",
                                 wom_id=3455570, world="main", log_slots=0, total_level=0,
                                 ehb=None)


@pytest.fixture
def common(monkeypatch, r):
    import data.submissions.common as common_mod

    monkeypatch.setattr(common_mod, "player_list", {})
    monkeypatch.setattr("utils.mirror_context.is_mirrored_submission", lambda: False)
    return common_mod


def _auth(common_mod, session, name):
    return asyncio.run(common_mod.ensure_player_and_auth(session, name, "559025434", "key"))


def test_rename_wom_vouches_for_is_remembered_and_queued(common, r, monkeypatch):
    row = _hash_row("ikbro")

    async def wom_lookup(name):
        return {"total_level": 1500}, "nice bruv", 9999001, 0

    async def keeps(player_by_hash, resolved):
        return True  # the row's own WOM record is alive: keep it

    monkeypatch.setattr(common, "get_wom_user_cached", wom_lookup)
    monkeypatch.setattr(common, "_hash_row_keeps_its_wom_record", keeps)
    # by hash, by name, by wom id
    session = _SeqSession([row, None, row])

    player, authed, exists = _auth(common, session, "nice bruv")

    assert (player.player_id, authed, exists) == (7, True, True)
    assert row.player_name == "nice bruv" and row.wom_id == 3455570
    assert nc.wom_name_is_stale(row, "ikbro", None)
    assert list(r.hgetall(nc.WOM_QUEUE_KEY)) == ["ikbro\x1fnice bruv"]


def test_rename_wom_cannot_vouch_for_waits_then_lands(common, r, monkeypatch):
    row = _hash_row("ikbro")

    async def wom_down(name):
        return None, None, None, -1

    monkeypatch.setattr(common, "get_wom_user_cached", wom_down)
    clock = {"now": T0}
    monkeypatch.setattr(nc.time, "time", lambda: clock["now"])

    _auth(common, _SeqSession([row, None]), "nice bruv")
    assert row.player_name == "ikbro"      # one sighting renames nobody

    clock["now"] = T0 + nc.UNVERIFIED_SETTLE_SECONDS + 1
    player, authed, _ = _auth(common, _SeqSession([row, None]), "nice bruv")

    assert authed and row.player_name == "nice bruv"
    assert row.wom_id == 3455570           # identity is not touched
    assert nc.wom_name_is_stale(row, "ikbro", None)


def test_placeholder_name_never_renames_a_row(common, r, monkeypatch):
    row = _hash_row("ikbro")

    async def wom_down(name):
        return None, None, None, -1

    monkeypatch.setattr(common, "get_wom_user_cached", wom_down)
    clock = {"now": T0}
    monkeypatch.setattr(nc.time, "time", lambda: clock["now"])
    for _ in range(3):
        clock["now"] += 3600
        _auth(common, _SeqSession([row, None]), "unknown")

    assert row.player_name == "ikbro"
    assert r.hgetall(nc.CONFIRMED_KEY) == {}


def test_unchanged_name_takes_the_fast_path_and_notes_nothing(common, r, monkeypatch):
    row = _hash_row("ikbro")

    async def never(name):
        raise AssertionError("WOM must not be consulted on the fast path")

    monkeypatch.setattr(common, "get_wom_user_cached", never)

    player, authed, _ = _auth(common, _SeqSession([row, None]), "Ikbro")

    assert authed and r.hashes == {}


# ── cleaning the table the old sync wrote ────────────────────────────────────

def test_flap_repairs_collapse_undo_redo_pairs():
    rows = [(1, "ikbro", "nice bruv"), (2, "nice bruv", "ikbro"), (3, "ikbro", "nice bruv"),
            (4, "nice bruv", "ikbro"), (5, "ikbro", "nice bruv")]
    assert nc.flap_repairs(rows) == ([2, 3, 4, 5], {})


def test_flap_repairs_repoint_a_move_to_a_third_name():
    rows = [(1, "ikbro", "nice bruv"), (2, "nice bruv", "ikbro"), (3, "ikbro", "Iameye"),
            (4, "Iameye", "ikbro"), (5, "ikbro", "Iameye")]
    delete, rewrite = nc.flap_repairs(rows)
    assert delete == [2, 4, 5] and rewrite == {3: "nice bruv"}


def test_flap_repairs_leave_a_trailing_undo_and_real_history_alone():
    assert nc.flap_repairs([(1, "A one", "B two"), (2, "B two", "A one")]) == ([], {})
    assert nc.flap_repairs([(1, "A one", "B two"), (2, "B two", "C three")]) == ([], {})
    assert nc.flap_repairs([]) == ([], {})


def test_flap_repairs_are_idempotent():
    rows = [(1, "ikbro", "nice bruv"), (2, "nice bruv", "ikbro"), (3, "ikbro", "Iameye")]
    delete, rewrite = nc.flap_repairs(rows)
    after = [(i, rewrite.get(i, o), n) for i, o, n in rows if i not in set(delete)]
    assert after == [(1, "ikbro", "nice bruv"), (3, "nice bruv", "Iameye")]
    assert nc.flap_repairs(after) == ([], {})


def test_old_queue_entries_are_dropped_not_sent(r):
    nc.queue_for_wom("ikbro", "nice bruv", r=r, now=T0)

    async def submit(old, new):
        raise AssertionError("a stale rename must not be sent")

    assert _drain(submit, r, T0 + nc._MAX_QUEUE_AGE + 1)["dropped"] == 1
    assert r.hgetall(nc.WOM_QUEUE_KEY) == {}
