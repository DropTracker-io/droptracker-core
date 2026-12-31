"""pb_processor update/sync/notify semantics (ticket #361).

The plugin reports two times on every kill message: the measured kill time
(current_ms) and, on non-PB kills, the game's standing personal best (pb_ms).
Live submissions can carry a kill time measured on a DIFFERENT metric than the
stored row (ToB "total completion time" vs the POH adventure-log's in-raid
time), so rows went stale forever and genuine PBs were silently discarded.

The contract these tests pin down:

- A kill faster than BOTH the stored row and the reported best is a real PB:
  row updated to the kill time, notification created.
- Any kill whose reported best (pb_ms) is faster than the stored row syncs the
  row down SILENTLY — no notification, no points, no ticker — even when the
  kill itself was slow or untimed. PBs self-heal on every kill.
- A kill that beats the stale stored row but NOT the game's reported best is a
  sync, not an announcement (the game did not call it a PB).
- Nothing faster than the stored row → row untouched.
"""

import asyncio
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import db


@pytest.fixture(autouse=True)
def _spy_pb_models(monkeypatch):
    """Record PersonalBestEntry / PersonalBestLoadout constructor calls while
    still building the real rows (pb.py imports both lazily, from db and
    db.models), so a kwarg that isn't a column fails here."""
    for name in ("PersonalBestEntry", "PersonalBestLoadout"):
        spy = MagicMock(wraps=getattr(db.models, name))
        monkeypatch.setattr(db, name, spy)
        monkeypatch.setattr(db.models, name, spy)


class _FakePlayer:
    player_id = 5751994
    user_id = 2010
    user = MagicMock()
    player_name = "Ashey"


def _session(rows=None):
    """Session double: queries routed by model, writes are no-ops."""
    rows = rows or {}
    session = MagicMock()

    def _query(model):
        q = MagicMock()
        q.filter.return_value = q
        q.filter_by.return_value = q
        q.order_by.return_value = q
        q.first.return_value = rows.get(model)
        q.all.return_value = []
        return q

    session.query.side_effect = _query
    session.flush.return_value = None
    return session


def _existing_row(personal_best):
    row = MagicMock()
    row.personal_best = personal_best
    row.kill_time = personal_best
    row.new_pb = True
    row.image_url = ""
    return row


def _payload(current_ms, pb_ms, is_pb, npc_name="Theatre of Blood", team_size="4"):
    return {
        "player_name": "Ashey",
        "acc_hash": "-5493473578450257792",
        "npc_name": npc_name,
        "current_time_ms": current_ms,
        "personal_best_ms": pb_ms,
        "team_size": team_size,
        "is_new_pb": "true" if is_pb else "false",
        "guid": "test-guid-1",
        "p_v": "5.4.0",
    }


def _run(payload, row=None, npc=(13699, "Theatre of Blood"), rules=None, clan_rank=None):
    import data.submissions.pb as pb

    player = _FakePlayer()
    rows = {_FakePlayer: player}
    if row is not None:
        rows[db.PersonalBestEntry] = row
    session = _session(rows)
    create_notification = AsyncMock()
    db.PersonalBestEntry.reset_mock()

    with ExitStack() as stack:
        p = lambda name, **kw: stack.enter_context(patch.object(pb, name, **kw))
        p("select_session_and_flag", new=MagicMock(return_value=(session, True)))
        p("ensure_can_create", new=AsyncMock(return_value=True))
        p("ensure_npc_id_for_player", new=AsyncMock(return_value=npc))
        p("ensure_player_by_name_then_auth",
          new=AsyncMock(return_value=(player, True, True)))
        p("get_player_groups_with_global",
          new=MagicMock(return_value=[MagicMock(group_id=2, group_name="G")]))
        p("screenshot_required", new=AsyncMock(return_value=False))
        p("create_notification", new=create_notification)
        p("is_user_dm_enabled", new=MagicMock(return_value=False))
        p("get_config_prefix", new=MagicMock(return_value=""))
        p("is_truthy_config", new=MagicMock(return_value=True))
        stack.enter_context(patch("utils.pb_blocklist.is_blocked", return_value=False))
        stack.enter_context(patch("utils.group_config.get_bulk",
                                  return_value={(2, "notify_pbs"): "true"}))
        stack.enter_context(patch("utils.pb_rank.pb_board_rank", return_value=None))
        from utils.pb_notify_filter import PbNotifyRules
        stack.enter_context(patch("utils.pb_notify_filter.load_rules", return_value={
            2: PbNotifyRules.from_config(rules or {})}))
        stack.enter_context(patch("utils.pb_rank.clan_rank", clan_rank or MagicMock(return_value=None)))
        stack.enter_context(
            patch("data.submissions.common.check_group_point_system_active",
                  return_value=False)
        )
        asyncio.run(pb.pb_processor(payload, external_session=session))
    return session, create_notification


class TestGenuinePb:
    def test_kill_faster_than_stored_and_no_reported_best_updates_and_notifies(self):
        """New-PB messages omit the "Personal best:" segment (pb_ms=0)."""
        row = _existing_row(904800)  # stored 15:04.8
        _, notify = _run(_payload(current_ms=888000, pb_ms=0, is_pb=True), row=row)
        assert row.personal_best == 888000
        assert row.kill_time == 888000
        assert row.new_pb is True
        assert notify.await_count > 0, "a genuine PB must announce"

    def test_first_row_genuine_pb_creates_and_notifies(self):
        _, notify = _run(_payload(current_ms=888000, pb_ms=0, is_pb=True), row=None)
        kwargs = db.PersonalBestEntry.call_args.kwargs
        assert kwargs["personal_best"] == 888000
        assert kwargs["new_pb"] is True
        assert notify.await_count > 0


class TestSilentSync:
    def test_slow_kill_with_faster_reported_best_syncs_without_notifying(self):
        """Ticket #361: ToB total-time kill vs POH in-raid stored row."""
        row = _existing_row(921600)  # stored 15:21.6
        _, notify = _run(_payload(current_ms=982800, pb_ms=855600, is_pb=False), row=row)
        assert row.personal_best == 855600
        assert row.kill_time == 855600
        assert row.new_pb is False
        assert notify.await_count == 0, "a sync must stay silent"

    def test_kill_beating_stale_row_but_not_reported_best_is_a_sync_not_a_pb(self):
        """The game did not call it a PB, so neither do we — but the row heals."""
        row = _existing_row(904800)
        _, notify = _run(_payload(current_ms=900000, pb_ms=889800, is_pb=False), row=row)
        assert row.personal_best == 889800
        assert row.new_pb is False
        assert notify.await_count == 0


class TestTeamSizeBracketing:
    """Suggestion #153: a client that truncated the game's bucket label must
    still land on the bucket's board, because that is where the clan-chat and
    adventure-log copies of the same raid go."""

    COX = (13696, "Chambers of Xeric")

    def test_truncated_bucket_label_lands_on_the_bracket_board(self):
        _run(_payload(current_ms=1_200_000, pb_ms=0, is_pb=True,
                      npc_name="Chambers of Xeric", team_size="16"),
             row=None, npc=self.COX)
        assert db.PersonalBestEntry.call_args.kwargs["team_size"] == "16-23"

    def test_correct_bucket_label_is_unchanged(self):
        _run(_payload(current_ms=1_200_000, pb_ms=0, is_pb=True,
                      npc_name="Chambers of Xeric", team_size="16-23"),
             row=None, npc=self.COX)
        assert db.PersonalBestEntry.call_args.kwargs["team_size"] == "16-23"

    def test_exact_sizes_below_the_first_bucket_stay_exact(self):
        _run(_payload(current_ms=1_200_000, pb_ms=0, is_pb=True,
                      npc_name="Chambers of Xeric", team_size="5"),
             row=None, npc=self.COX)
        assert db.PersonalBestEntry.call_args.kwargs["team_size"] == "5"

    def test_a_bucketless_boss_keeps_its_exact_team_size(self):
        _run(_payload(current_ms=888_000, pb_ms=0, is_pb=True, team_size="4"), row=None)
        assert db.PersonalBestEntry.call_args.kwargs["team_size"] == "4"


class TestTickSnapping:
    """Times arrive quantized two different ways depending on the client's
    precise-timing setting; intake puts both on the game's tick grid so one
    board never holds two quantizations (utils.pb_time)."""

    def test_whole_second_times_snap_up_to_the_slowest_consistent_tick(self):
        """Ticket #182: snapping to the *nearest* tick credited non-precise
        clients with times below the truth, so they out-ranked raid-mates they
        had not beaten."""
        _, _notify = _run(_payload(current_ms=890000, pb_ms=890000, is_pb=True), row=None)
        kwargs = db.PersonalBestEntry.call_args.kwargs
        assert kwargs["personal_best"] == 890400
        assert kwargs["kill_time"] == 890400

    def test_tick_aligned_times_are_untouched(self):
        """The safety property: a time a precise client could have produced
        must survive intake exactly as sent."""
        _, _notify = _run(_payload(current_ms=888000, pb_ms=888000, is_pb=True), row=None)
        kwargs = db.PersonalBestEntry.call_args.kwargs
        assert kwargs["personal_best"] == 888000
        assert kwargs["kill_time"] == 888000

    def test_untimed_kill_with_faster_reported_best_syncs(self):
        """current_ms == 0 ("N/A") must not block the reported-best heal."""
        row = _existing_row(921600)
        _, notify = _run(_payload(current_ms=0, pb_ms=855600, is_pb=False), row=row)
        assert row.personal_best == 855600
        assert notify.await_count == 0

    def test_first_row_from_slow_kill_stores_reported_best_without_notifying(self):
        """Poisoned is_pb=true (room-PB merge) with a contradicting reported
        best must create the row from the best time but never announce."""
        _, notify = _run(_payload(current_ms=982800, pb_ms=855600, is_pb=True), row=None)
        kwargs = db.PersonalBestEntry.call_args.kwargs
        assert kwargs["personal_best"] == 855600
        assert kwargs["new_pb"] is False
        assert notify.await_count == 0


class TestNoOp:
    def test_nothing_faster_leaves_row_untouched(self):
        row = _existing_row(900000)
        _, notify = _run(_payload(current_ms=982800, pb_ms=921600, is_pb=False), row=row)
        assert row.personal_best == 900000
        assert row.kill_time == 900000
        assert notify.await_count == 0

    def test_untimed_kill_with_slower_reported_best_is_a_no_op(self):
        row = _existing_row(900000)
        _, notify = _run(_payload(current_ms=0, pb_ms=921600, is_pb=True), row=row)
        assert row.personal_best == 900000
        assert notify.await_count == 0


class TestRaidMetricContract:
    """The ticket #361 report itself, and the two ways it has to keep working.

    Times below are the reporting player's real ones. Their stored ToB 5-scale
    row held 14:15.60, synced from the adventure log; the raid that earned them
    the Grandmaster speed achievement (challenge time under 14:15) therefore
    beat it by construction. Plugin 5.4.1 sends that in-raid time; older
    clients send the raid's wall-clock total instead.
    """

    STORED = 855600  # 14:15.60

    def test_the_pb_that_went_missing_now_announces(self):
        # "Theatre of Blood completion time: 13:58.20 (new personal best)" --
        # a new-PB line quotes no standing best, so pb_ms is 0.
        row = _existing_row(self.STORED)
        _, notify = _run(_payload(current_ms=838200, pb_ms=0, is_pb=True), row=row)
        assert row.personal_best == 838200
        assert row.new_pb is True
        assert notify.await_count > 0

    def test_a_pre_fix_client_still_cannot_clobber_a_good_row(self):
        # The same raid as seen by a pre-5.4.1 client: kill 24:40.20 against a
        # 20:45.00 "best", both wall-clock. Slower than the row on every count.
        row = _existing_row(self.STORED)
        _, notify = _run(_payload(current_ms=1480200, pb_ms=1245000, is_pb=False), row=row)
        assert row.personal_best == self.STORED
        assert notify.await_count == 0

    def test_a_row_already_holding_a_wall_clock_total_heals_silently(self):
        # Rows seeded by pre-5.4.1 clients are minutes too slow. The next kill
        # a fixed client reports carries the real standing best, which syncs the
        # row down -- a metric correction, not an achievement, so it stays quiet.
        row = _existing_row(1480200)
        _, notify = _run(_payload(current_ms=1020000, pb_ms=832800, is_pb=False), row=row)
        assert row.personal_best == 832800
        assert row.new_pb is False
        assert notify.await_count == 0


class TestTeamSizeCeiling:
    """Suggestion #140: the Hall of Fame grew "7 players" and "8 players"
    Theatre of Blood boards, and a member "randomly" gained a 6-man ToB PB.

    Plugin 6.0 (commit 9c259fc, 2026-08-04) started bracketing raid PBs by the
    accumulated ``NearbyPlayerTracker`` roster, which piles up names across
    runs — so intake has to refuse a team the raid cannot hold, whatever the
    client says. The plugin fix only reaches players who update; this one
    protects every board immediately.
    """

    def _stored_team_size(self, submitted):
        payload = _payload(current_ms=888000, pb_ms=0, is_pb=True)
        payload["team_size"] = submitted
        _run(payload, row=None)
        return db.PersonalBestEntry.call_args.kwargs["team_size"]

    def test_impossible_tob_team_is_clamped_to_five(self):
        for submitted in ("6", "7", "8", "9", 9):
            assert self._stored_team_size(submitted) == "5", submitted

    def test_real_tob_team_sizes_are_untouched(self):
        for submitted in ("Solo", "2", "3", "4", "5"):
            assert self._stored_team_size(submitted) == submitted


class TestLoadoutItemIds:
    """`_store_loadout` reports the items it stored so their icons can be cached.

    Worn gear is routinely an item nobody has ever submitted as a drop, so it
    never passes through the item-lookup path that fetches icons. Without these
    ids coming back out, those slots render as the placeholder on the website
    indefinitely — which is exactly what happened in production.
    """

    def _store(self, equipment, inventory):
        import data.submissions.pb as pb

        session = MagicMock()
        session.query.return_value.filter.return_value.first.return_value = None
        entry = MagicMock()
        entry.id = 7
        return pb._store_loadout(session, entry, equipment, inventory, True, True)

    def test_returns_every_item_id_across_gear_and_inventory(self):
        assert self._store("0-11802-1,3-995-100", "0-4151-1") == {11802, 995, 4151}

    def test_returns_empty_set_when_nothing_was_sent(self):
        assert self._store(None, None) == set()

    def test_reports_ids_even_from_a_partly_malformed_payload(self):
        # A bad slot must not cost us the icons for the good ones.
        assert 11802 in self._store("0-11802-1,garbage,2-4-1", None)


class TestLoadoutModel:
    """The character model a loadout is stored with (web110a).

    The plugin's own fingerprint describes the kill and is stored as exact;
    without one the outfit the server most recently held stands in, labelled
    ``recent``. Either way the model rides on the loadout row — no row, no
    model — so a player who opted out of sending gear shows neither.
    """

    def _store(self, sent, recent, existing_row=None):
        import data.submissions.pb as pb
        import db

        state_key = db.models.PlayerState.model_fingerprint
        session = MagicMock()
        queried = []

        def _query(model):
            queried.append(model)
            q = MagicMock()
            q.filter.return_value = q
            if model is state_key:
                q.first.return_value = (recent,) if recent else None
            else:
                q.first.return_value = existing_row
            return q

        session.query.side_effect = _query
        db.models.PersonalBestLoadout.reset_mock()
        entry = MagicMock()
        entry.id = 7
        pb._store_loadout(session, entry, "0-11802-1", None, True, True, sent, 5751994)
        return db.models.PersonalBestLoadout, state_key in queried

    def test_the_plugins_fingerprint_is_stored_as_exact_without_asking_the_server(self):
        loadout_cls, looked_up_state = self._store("2f3ab1c", "deadbeef")
        kwargs = loadout_cls.call_args.kwargs
        assert kwargs["model_fingerprint"] == "2f3ab1c"
        assert kwargs["model_source"] == "kill"
        assert not looked_up_state

    def test_an_old_client_gets_the_servers_recent_outfit_labelled_as_such(self):
        loadout_cls, looked_up_state = self._store(None, "deadbeef")
        kwargs = loadout_cls.call_args.kwargs
        assert (kwargs["model_fingerprint"], kwargs["model_source"]) == ("deadbeef", "recent")
        assert looked_up_state

    def test_no_outfit_anywhere_stores_no_model(self):
        loadout_cls, _ = self._store(None, None)
        kwargs = loadout_cls.call_args.kwargs
        assert (kwargs["model_fingerprint"], kwargs["model_source"]) == (None, None)

    def test_a_better_time_replaces_the_old_outfit_even_with_none(self):
        # The old outfit describes a time that no longer exists.
        row = MagicMock()
        row.model_fingerprint, row.model_source = "old", "kill"
        self._store(None, None, existing_row=row)
        assert (row.model_fingerprint, row.model_source) == (None, None)

    def test_the_fingerprint_field_reaches_the_loadout_store(self):
        # The hop from the submission payload to _store_loadout is the part
        # nothing else covers (cf. the envelope-key drop, 2026-08-02).
        import data.submissions.pb as pb

        payload = dict(_payload(900_000, 0, True), model_fingerprint="2f3ab1c")
        with patch.object(pb, "_store_loadout", return_value=set()) as store:
            _run(payload)
        assert store.call_args.args[6] == "2f3ab1c"
        assert store.call_args.args[7] == _FakePlayer.player_id


class TestLoadoutOnlyFromTheKillThatSetTheBest:
    """Gear is sent on every timed kill, but only the kill that set the stored
    best may write it (bug #236: a June Leviathan PB showed Ascension
    crossbows, released in October, from a later slow kill)."""

    def _flags(self, payload, row=None):
        import data.submissions.pb as pb

        # A boss without a pb_floors floor: these times are about gear, and a
        # one-minute Theatre of Blood would be refused as a room time.
        payload = dict(payload, equipment="0-11802-1", npc_name="The Leviathan", team_size="Solo")
        with patch.object(pb, "_store_loadout", return_value=set()) as store:
            _run(payload, row=row, npc=(12214, "The Leviathan"))
        return store.call_args.args[4], store.call_args.args[5]

    def test_a_new_best_writes_its_gear(self):
        assert self._flags(_payload(800_000, 0, True), _existing_row(904800)) == (True, True)

    def test_a_slower_kill_leaves_the_stored_gear_alone(self):
        # Stored 0:49.2, this kill 1:02.4, game reports the same best.
        assert self._flags(_payload(62_400, 49_200, False), _existing_row(49_200)) == (False, False)

    def test_a_silent_sync_does_not_write_this_kills_gear(self):
        # The row was stale; the game's standing best came from another kill.
        assert self._flags(_payload(62_400, 49_200, False), _existing_row(55_000)) == (False, True)

    def test_a_first_row_from_a_genuine_pb_writes_its_gear(self):
        assert self._flags(_payload(600_000, 0, True)) == (True, True)

    def test_a_first_row_from_a_slow_kill_does_not_write_its_gear(self):
        assert self._flags(_payload(62_400, 49_200, False)) == (False, True)

    def _store(self, kill_set_best, pb_row_changed, existing_row=None):
        import data.submissions.pb as pb

        session = MagicMock()
        q = session.query.return_value.filter.return_value
        q.first.return_value = existing_row
        db.models.PersonalBestLoadout.reset_mock()
        entry = MagicMock()
        entry.id = 7
        ids = pb._store_loadout(session, entry, "0-34681-1", None,
                                kill_set_best, pb_row_changed)
        return ids, q, db.models.PersonalBestLoadout

    def test_store_ignores_gear_from_a_kill_that_set_nothing(self):
        row = MagicMock()
        row.equipment = "old"
        ids, q, loadout_cls = self._store(False, False, existing_row=row)
        assert ids == set()
        assert row.equipment == "old"
        loadout_cls.assert_not_called()
        q.delete.assert_not_called()

    def test_store_clears_the_loadout_on_a_silent_sync(self):
        ids, q, loadout_cls = self._store(False, True)
        assert ids == set()
        q.delete.assert_called_once()
        loadout_cls.assert_not_called()


class TestPreciseTiming:
    """Each row records whether its time was measured (precise timing on) or a
    whole-second display rounded up, so boards can label and tie-break it."""

    def _formatted(self, kill, best, **extra):
        payload = _payload(current_ms=0, pb_ms=0, is_pb=True)
        del payload["current_time_ms"], payload["personal_best_ms"]
        payload.update(kill_time=kill, best_time=best, **extra)
        return payload

    def test_hundredths_mark_a_new_row_precise(self):
        _run(self._formatted("14:48.00", "14:48.00"), row=None)
        assert db.PersonalBestEntry.call_args.kwargs["precise_timing"] is True

    def test_whole_seconds_mark_a_new_row_approximate(self):
        _run(self._formatted("14:50", "14:50"), row=None)
        kwargs = db.PersonalBestEntry.call_args.kwargs
        assert kwargs["precise_timing"] is False
        assert kwargs["personal_best"] == 890400

    def test_the_plugin_flag_wins_over_the_format(self):
        _run(self._formatted("14:48.00", "14:48.00", precise_timing="false"), row=None)
        assert db.PersonalBestEntry.call_args.kwargs["precise_timing"] is False

    def test_raw_milliseconds_are_unknown(self):
        _run(_payload(current_ms=888000, pb_ms=888000, is_pb=True), row=None)
        assert db.PersonalBestEntry.call_args.kwargs["precise_timing"] is None

    def test_an_improved_row_takes_the_new_times_precision(self):
        row = _existing_row(900000)
        row.precise_timing = True
        _run(self._formatted("14:50", "N/A"), row=row)
        assert row.personal_best == 890400
        assert row.precise_timing is False

    def test_the_notification_carries_the_precision(self):
        _, notify = _run(self._formatted("14:50", "N/A"), row=None)
        data = notify.call_args.args[2]
        assert data["precise_timing"] is False


def test_chat_line_submissions_run_once_per_parsed_kill():
    """Plugins since 6.2 forward a kill's chat lines (data/submissions/pb_lines);
    each kill in them is processed as an ordinary kill time, seasonal too."""
    import json

    import data.submissions.pb as pb

    original = pb.pb_processor
    calls = []

    async def inner(data, external_session=None, world_type="main"):
        calls.append((data, world_type))
        return f"response-{len(calls)}"

    payload = {"player_name": "Ashey", "acc_hash": "1", "guid": "g", "precise_timing": "false",
               "chat_line_1": json.dumps({"m": "Delve level: 3 duration: 1:23.", "t": 1, "p": [0, 0, 0, 1]}),
               "chat_line_2": json.dumps({"m": "Delve level: 4 duration: 1:30.", "t": 1, "p": [0, 0, 0, 1]})}
    with patch.object(pb, "pb_processor", inner), patch("utils.redis.redis_client", MagicMock(
            client=MagicMock(get=MagicMock(return_value=None)))):
        result = asyncio.run(original(payload, external_session=None, world_type="seasonal"))
    assert result == "response-2"
    assert [(d["boss_name"], d["kill_time"], w) for d, w in calls] == [
        ("Doom of Mokhaiotl (Level:3)", "01:23", "seasonal"), ("Doom of Mokhaiotl (Level:4)", "01:30", "seasonal")]
    assert all("chat_line_1" not in d for d, _ in calls)


class TestPostFilters:
    """Suggestion #239: a group chooses which PBs it posts (utils.pb_notify_filter)."""

    def _pb(self, **kw):
        _, notify = _run(_payload(current_ms=888000, pb_ms=0, is_pb=True), row=_existing_row(904800), **kw)
        return notify

    def test_a_pb_outside_the_clan_top_is_recorded_but_not_posted(self):
        clan = MagicMock(return_value=4)
        notify = self._pb(rules={"pb_notify_top_ranks": "3"}, clan_rank=clan)
        assert notify.await_count == 0
        assert clan.call_args.args[1:] == (2, 13699, "4", _FakePlayer.player_id)

    def test_a_pb_inside_the_clan_top_is_posted(self):
        notify = self._pb(rules={"pb_notify_top_ranks": "3"}, clan_rank=MagicMock(return_value=3))
        assert notify.await_count == 1

    def test_no_rules_never_ranks(self):
        clan = MagicMock(return_value=99)
        assert self._pb(clan_rank=clan).await_count == 1
        clan.assert_not_called()

    def test_a_failed_rank_lookup_still_posts(self):
        notify = self._pb(rules={"pb_notify_top_ranks": "3"},
                          clan_rank=MagicMock(side_effect=RuntimeError("db hiccup")))
        assert notify.await_count == 1

    def test_the_improvement_limit_uses_the_previous_best(self):
        # 904.8s -> 888.0s is a 16.8s improvement.
        assert self._pb(rules={"pb_notify_min_improvement": "20"}).await_count == 0
        assert self._pb(rules={"pb_notify_min_improvement": "15"}).await_count == 1

    def test_the_speed_tier_rides_on_the_notification(self):
        # ToB 4-scale Grandmaster is under 15:00; 888.0s is 14:48.
        notify = self._pb()
        assert notify.await_args.args[2]["speed_tier"] == "grandmaster"


def test_post_filter_ranks_globally_once_for_every_group():
    import data.submissions.pb as pb
    from utils.pb_notify_filter import PbNotifyRules

    rules = {gid: PbNotifyRules.from_config({"pb_notify_global_top_ranks": "10"}) for gid in (2, 7, 9)}
    board = MagicMock(return_value=(12, 400))
    with patch("utils.pb_notify_filter.load_rules", return_value=rules), \
         patch("utils.pb_rank.pb_board_rank", board):
        withheld, tier = pb.pb_post_filter(
            MagicMock(), [2, 7, 9], npc_id=8061, npc_name="Vorkath", team_size="Solo",
            player_id=1, time_ms=53_400, old_time_ms=60_000,
        )
    assert set(withheld) == {2, 7, 9} and tier == "grandmaster"
    assert board.call_count == 1


class TestMilestoneImage:
    """A kill count milestone shows the kill it announces (ticket #622)."""

    def _image(self, row, **extra):
        payload = _payload(1_200_000, 900_000, False)
        payload.update(killcount="100", **extra)
        handle = AsyncMock()
        with patch("data.submissions.kc_milestones.handle_kill_count", handle):
            _run(payload, row=row)
        return handle.await_args.kwargs["image_url"]

    def test_an_ordinary_kills_own_screenshot_is_used_and_not_stored_on_the_pb(self):
        row = _existing_row(900_000)
        row.image_url = "https://cdn/old-pb.png"
        assert self._image(row, downloaded=True, image_url="https://cdn/kill-100.png") == "https://cdn/kill-100.png"
        assert row.image_url == "https://cdn/old-pb.png"

    def test_without_one_it_never_borrows_the_old_pb_screenshot(self):
        row = _existing_row(900_000)
        row.image_url = "https://cdn/old-pb.png"
        assert self._image(row) == ""
