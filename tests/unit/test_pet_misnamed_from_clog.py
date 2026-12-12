"""A plugin pet named after an earlier collection log item is corrected from
the player's recent collection log rows (Jar of sand -> Kalphite princess,
#questions 2026-12-12)."""
from __future__ import annotations

import asyncio

import data.submissions.pet as pet


def _run(coro):
    return asyncio.run(coro)


def test_the_newest_pet_in_the_log_wins():
    assert pet.pick_recent_pet(["Kalphite princess", "Jar of sand"]) == "Kalphite princess"


def test_non_pets_are_skipped():
    assert pet.pick_recent_pet(["Jar of sand", "Kq head", "Kalphite princess"]) == "Kalphite princess"


def test_no_pet_in_the_log_gives_none():
    assert pet.pick_recent_pet(["Jar of sand"]) is None
    assert pet.pick_recent_pet([]) is None
    assert pet.pick_recent_pet(None) is None


def test_a_real_pet_name_is_left_alone(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("must not query when the name is already a pet")

    monkeypatch.setattr(pet, "_recent_clog_item_names", boom)
    assert _run(pet.resolve_misnamed_pet(None, "Kalphite princess", 1, "main")) == "Kalphite princess"


def test_a_clog_item_name_is_replaced_by_the_logged_pet(monkeypatch):
    monkeypatch.setattr(pet, "_recent_clog_item_names",
                        lambda *_a: ["Kalphite princess", "Jar of sand"])
    assert _run(pet.resolve_misnamed_pet(None, "Jar of sand", 1, "main")) == "Kalphite princess"


def test_unknown_pet_is_named_from_the_log(monkeypatch):
    monkeypatch.setattr(pet, "_recent_clog_item_names", lambda *_a: ["Ikkle hydra"])
    assert _run(pet.resolve_misnamed_pet(None, "Unknown Pet", 1, "main")) == "Ikkle hydra"


def test_waits_once_for_a_late_clog_row(monkeypatch):
    calls = []

    def rows(*_a):
        calls.append(1)
        return [] if len(calls) == 1 else ["Kalphite princess"]

    class _S:
        def expire_all(self):
            pass

    monkeypatch.setattr(pet, "_recent_clog_item_names", rows)
    monkeypatch.setattr(pet, "_CLOG_RACE_WAIT_SECONDS", 0)
    assert _run(pet.resolve_misnamed_pet(_S(), "Jar of sand", 1, "main")) == "Kalphite princess"
    assert len(calls) == 2


def test_nothing_found_keeps_the_sent_name(monkeypatch):
    monkeypatch.setattr(pet, "_recent_clog_item_names", lambda *_a: [])
    assert _run(pet.resolve_misnamed_pet(None, "Jar of sand", 1, "main", wait=False)) == "Jar of sand"


def test_no_player_keeps_the_sent_name():
    assert _run(pet.resolve_misnamed_pet(None, "Jar of sand", None, "main")) == "Jar of sand"
