"""Regression tests for the ensure_npc_id_for_player insert race.

With the concurrent webhook consumer (and the webhook bot alongside it), two
workers can both miss the npc_list cache/DB lookups for a brand-new NPC, both
resolve it via the semantic API (a long await), and both INSERT the same
npc_id. The loser's IntegrityError used to be swallowed by a bare
`except: pass` WITHOUT a rollback, leaving the shared entry session in a
pending-rollback state that poisoned every later commit in the batch
(observed 2026-08-01: 'Blood-starved venator' npc_id=15770 dead-lettered a
whole entry). The fix mirrors ensure_item_for_drop: roll back and use the
row the winner created.
"""

from unittest.mock import AsyncMock, MagicMock

from data.submissions import common


class _FakeSemanticClient:
    def __init__(self, npc_id):
        self._npc_id = npc_id
        self.semantic = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get_npc_id(self, npc_name):
        return self._npc_id


def _fresh_session(commit_exc=None, first_results=()):
    session = MagicMock()
    if commit_exc is not None:
        session.commit.side_effect = commit_exc
    # One shared .first() mock serves both the name lookup and the by-id
    # re-read; feed it results in call order.
    session.query.return_value.filter.return_value.first.side_effect = list(first_results)
    session.execute.return_value.first.return_value = None  # variant fallback misses
    return session


async def test_duplicate_insert_uses_winners_row(monkeypatch):
    monkeypatch.setattr(common, "npc_list", {})
    monkeypatch.setattr(common, "player_list", {"Tester": 123})
    monkeypatch.setattr(common.osrs_api, "create_client", lambda *a, **k: _FakeSemanticClient(15770))

    winner_row = MagicMock()
    winner_row.npc_name = "Blood-starved venator"
    session = _fresh_session(
        commit_exc=RuntimeError("(1062, \"Duplicate entry '15770' for key 'PRIMARY'\")"),
        # name lookup misses; no row for the id yet; by-id re-read hits
        first_results=[None, None, winner_row],
    )

    npc_id, name = await common.ensure_npc_id_for_player(
        session, "Blood-starved venator", 123, "Tester", True
    )

    assert npc_id == 15770
    assert name == "Blood-starved venator"
    session.rollback.assert_called()  # failed transaction cleared, session usable
    assert common.npc_list["Blood-starved venator"] == 15770


async def test_commit_failure_without_existing_row_falls_through_clean(monkeypatch):
    """A genuine insert failure still rolls back before the notification path."""
    monkeypatch.setattr(common, "npc_list", {})
    monkeypatch.setattr(common, "player_list", {"Tester": 123})
    monkeypatch.setattr(common.osrs_api, "create_client", lambda *a, **k: _FakeSemanticClient(15770))
    notify = AsyncMock()
    monkeypatch.setattr(common, "create_notification", notify)

    session = _fresh_session(
        commit_exc=RuntimeError("server has gone away"),
        first_results=[None, None, None],  # re-read finds nothing either
    )

    npc_id, name = await common.ensure_npc_id_for_player(
        session, "Blood-starved venator", 123, "Tester", True
    )

    assert npc_id is None
    assert name == "Blood-starved venator"
    session.rollback.assert_called()  # no pending-rollback state leaks out
    notify.assert_awaited_once()


async def test_successful_insert_unchanged(monkeypatch):
    monkeypatch.setattr(common, "npc_list", {})
    monkeypatch.setattr(common, "player_list", {"Tester": 123})
    monkeypatch.setattr(common.osrs_api, "create_client", lambda *a, **k: _FakeSemanticClient(15770))

    session = _fresh_session(first_results=[None, None])

    npc_id, name = await common.ensure_npc_id_for_player(
        session, "Blood-starved venator", 123, "Tester", True
    )

    assert npc_id == 15770
    assert name == "Blood-starved venator"
    session.commit.assert_called_once()
    assert common.npc_list["Blood-starved venator"] == 15770


async def test_unknown_npc_keeps_the_callers_player_id(monkeypatch):
    """A Hardcore Worlds character isn't in the main-game name cache. The
    new_npc notification used to take its player id from that cache, got
    None, and the NOT NULL insert dead-lettered the submission (2026-11-04,
    "Tiny port coin bag")."""
    monkeypatch.setattr(common, "npc_list", {})
    monkeypatch.setattr(common, "player_list", {})
    monkeypatch.setattr(common.osrs_api, "create_client", lambda *a, **k: _FakeSemanticClient(None))
    notify = AsyncMock()
    monkeypatch.setattr(common, "create_notification", notify)

    session = _fresh_session(first_results=[None])
    npc_id, name = await common.ensure_npc_id_for_player(
        session, "Tiny port coin bag", 5764999, "OneLifeJimmy", True
    )

    assert (npc_id, name) == (None, "Tiny port coin bag")
    notify.assert_awaited_once()
    assert notify.await_args.args[1] == 5764999
    assert notify.await_args.args[2]["player_id"] == 5764999


async def test_unknown_npc_without_any_player_id_is_a_plain_refusal(monkeypatch):
    monkeypatch.setattr(common, "npc_list", {})
    monkeypatch.setattr(common, "player_list", {})
    monkeypatch.setattr(common.osrs_api, "create_client", lambda *a, **k: _FakeSemanticClient(None))
    notify = AsyncMock()
    monkeypatch.setattr(common, "create_notification", notify)

    session = _fresh_session(first_results=[None])
    npc_id, _ = await common.ensure_npc_id_for_player(
        session, "Tiny port coin bag", None, "Nobody", True
    )

    assert npc_id is None
    notify.assert_not_awaited()


async def test_id_with_a_row_under_another_name_answers_with_the_rows_name(monkeypatch):
    """Ticket #615: the game names the Venator superior "Blood-starved
    venator" while npc_list row 15770 said "Superior venator". The drop was
    stored on the right id but carried the submitted name on to the event
    engine, where a task limited to "Superior venator" refused it."""
    monkeypatch.setattr(common, "npc_list", {})
    monkeypatch.setattr(common, "_npc_catalog_names", {})
    monkeypatch.setattr(common, "player_list", {"Tester": 123})
    monkeypatch.setattr(common.osrs_api, "create_client", lambda *a, **k: _FakeSemanticClient(15770))

    row = MagicMock()
    row.npc_name = "Superior venator"
    session = _fresh_session(first_results=[None, row])  # no row by name; one by id

    assert await common.ensure_npc_id_for_player(
        session, "Blood-starved venator", 123, "Tester", True
    ) == (15770, "Superior venator")
    session.add.assert_not_called()  # nothing minted for an id that has a row

    # The cached answer is the same one, without another lookup.
    session.query.reset_mock()
    assert await common.ensure_npc_id_for_player(
        session, "Blood-starved venator", 123, "Tester", True
    ) == (15770, "Superior venator")
    session.query.assert_not_called()


def test_renamed_npc_still_matches_a_task_saved_under_the_old_name():
    import importlib.util
    import os
    import sys

    from utils.npc_names import canonical_encounter_name

    # `services` is a stub package in the unit suite; load the engine by path.
    path = os.path.join(os.path.dirname(__file__), "..", "..", "services", "event_engine.py")
    spec = importlib.util.spec_from_file_location("_event_engine_ticket615", path)
    ee = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ee  # dataclasses resolve their module by name
    spec.loader.exec_module(ee)

    assert canonical_encounter_name("Superior venator") == "Blood-starved venator"
    assert ee._norm_npc_set(["Venator", "Superior venator"]) == frozenset(
        {"venator", "blood-starved venator"})
    task = {"id": 1, "type": "item_collection", "target": "Blood shard",
            "config": {"source_npcs": ["Venator", "Superior venator"]}}
    envelope = {"kind": "drop", "data": {"item_name": "Blood shard", "quantity": 1,
                                         "npc_name": "Blood-starved venator"}}
    assert ee.match_task(task, envelope) == {
        "mode": "count", "quantity": 1, "matched_target": "Blood shard"}
